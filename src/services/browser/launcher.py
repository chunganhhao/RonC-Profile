import atexit
import contextlib
import dataclasses
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterator
from typing import Any

from ...core.logging import get_logger
from ...core.strings import (
    LAUNCH_STORE_BUSY_CODE,
    ProfileStoreBusyMessage,
    get_string,
    localize_launch_error,
)
from ...models.profile import Profile
from .control import TOKEN_HEADER
from .lease import StoreLeaseTimeout
from .process import (
    STOP_TIMEOUT_SECONDS,
    cleanup,
    has_deferred_cleanup,
    is_display_cleaned,
    pending_cleanup_event,
    spawn_browser,
    terminate,
    wait_for_exit,
)

logger = get_logger("browser.launcher")

# The control channel is loopback only: never route it (and its token) through
# a proxy taken from the environment or the system settings.
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _timestamp_timeout(pm: Any) -> float:
    raw = getattr(pm, "timestamp_lock_timeout", 2.0)
    return max(0.0, float(raw)) if isinstance(raw, (int, float)) else 2.0


def create_session_timestamp_hooks(
    pm: Any,
    bl: Any,
    name: str,
    *,
    log: Any = logger,
) -> tuple[Callable[..., None], Callable[[], None], Callable[[float], None]]:
    """Build non-blocking ready/stop timestamp callbacks for one launch."""
    get_owner = getattr(pm, "current_lease_owner", None)
    prior_lease_owner = get_owner(name) if callable(get_owner) else None
    get_instance = getattr(pm, "current_profile_instance_id", None)
    has_instance_id = callable(get_instance)
    profile_instance_id = get_instance(name) if has_instance_id else None
    source_id = getattr(bl, "_launcher_id", None) or str(id(bl))

    launch_lock = threading.Lock()
    launch_ts: float | None = None
    launch_seq: int | None = None
    session_token: int | None = None
    active_attempt: list[Any] | None = None
    fatal_error: BaseException | None = None

    def _on_session_ready(
        started_at: float,
        launcher_session_id: int | None = None,
        owner_token: str | None = None,
    ) -> None:
        nonlocal launch_ts, launch_seq
        with launch_lock:
            launch_ts = started_at
            launch_seq = launcher_session_id
        note = getattr(pm, "note_launcher_session", None)
        if callable(note) and launcher_session_id is not None:
            note_kwargs: dict[str, Any] = {
                "source_id": source_id,
                "source_seq": launcher_session_id,
                "lease_owner": owner_token,
                "prior_lease_owner": prior_lease_owner,
            }
            if has_instance_id:
                note_kwargs["profile_instance_id"] = profile_instance_id
            note(name, **note_kwargs)

    def _deadline_ctx(deadline: float):
        ctx = getattr(pm, "timestamp_deadline", None)
        return ctx(deadline) if callable(ctx) else contextlib.nullcontext()

    def _run_claim(attempt: list[Any], claim_seq: int | None, claim_deadline: float) -> None:
        nonlocal session_token, active_attempt, fatal_error
        claim = getattr(pm, "claim_timestamp_session", None)
        try:
            with _deadline_ctx(claim_deadline):
                tok = (
                    claim(name, source_id=source_id, source_seq=claim_seq)
                    if claim_seq is not None
                    else claim(name)
                )
            with launch_lock:
                if session_token is None:
                    session_token = tok
        except BaseException as exc:
            with launch_lock:
                attempt[1] = exc
                if not isinstance(exc, StoreLeaseTimeout):
                    fatal_error = exc
        finally:
            with launch_lock:
                if active_attempt is attempt:
                    active_attempt = None
            attempt[0].set()

    def _ensure_session_token(deadline: float, *, allow_inline: bool) -> int | None:
        nonlocal active_attempt
        claim = getattr(pm, "claim_timestamp_session", None)
        if not callable(claim):
            return None
        for _ in range(2):
            start_now = False
            seq: int | None = None
            with launch_lock:
                if session_token is not None:
                    return session_token
                if fatal_error is not None:
                    raise fatal_error
                if active_attempt is None:
                    attempt = [threading.Event(), None]
                    active_attempt = attempt
                    seq = launch_seq
                    start_now = True
                else:
                    attempt = active_attempt
            if start_now:
                if allow_inline:
                    _run_claim(attempt, seq, deadline)
                else:
                    threading.Thread(
                        target=_run_claim,
                        args=(attempt, seq, deadline),
                        name=f"ronc-claim-{name}",
                        daemon=True,
                    ).start()
            done_event = attempt[0]
            if not done_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not done_event.wait(timeout=remaining):
                    raise StoreLeaseTimeout(
                        f"Timed out waiting to claim timestamp session for {name}"
                    )
            with launch_lock:
                if session_token is not None:
                    return session_token
                err = attempt[1]
            if err is None:
                return None
            if not start_now and isinstance(err, StoreLeaseTimeout) and time.monotonic() < deadline:
                continue
            raise err
        raise StoreLeaseTimeout(f"Timed out waiting to claim timestamp session for {name}")

    def record_launch_ready() -> None:
        nonlocal launch_ts
        with launch_lock:
            ts = launch_ts if launch_ts is not None else time.time()
            launch_ts = ts
        rec = getattr(pm, "record_launch", None)
        if not callable(rec):
            return
        deadline = time.monotonic() + _timestamp_timeout(pm)
        try:
            with _deadline_ctx(deadline):
                tok = _ensure_session_token(deadline, allow_inline=True)
                if tok is not None:
                    rec(name, timestamp=ts, session_id=tok)
                else:
                    rec(name, timestamp=ts)
        except Exception as exc:
            log.warning("Failed to record launch timestamp for %s: %s", name, exc)

    def record_session_stop(stopped_at: float) -> None:
        with launch_lock:
            started_at = launch_ts
        if started_at is None:
            return
        rec_stop = getattr(pm, "record_stop", None)
        if not callable(rec_stop):
            return
        deadline = time.monotonic() + _timestamp_timeout(pm)
        try:
            with _deadline_ctx(deadline):
                tok = _ensure_session_token(deadline, allow_inline=False)
                if tok is not None:
                    rec_stop(name, timestamp=stopped_at, launched_at=started_at, session_id=tok)
                else:
                    rec_stop(name, timestamp=stopped_at, launched_at=started_at)
        except Exception as exc:
            log.warning("Failed to record stop timestamp for %s: %s", name, exc)

    return _on_session_ready, record_launch_ready, record_session_stop


_STOPPED_BEFORE_READY = "Browser was stopped before it was ready"

_NOISY_PREFIXES = (
    "- [pid=",
    "console.error:",
    "Crash Annotation",
    "JavaScript error:",
    "WARNING: At least one completion condition",
)


class _LaunchResult:
    """Outcome of one launch, settled once the browser is ready or has failed."""

    def __init__(self, session_id: int | None = None) -> None:
        self.session_id = session_id
        self.settled = threading.Event()
        self.ok = False
        self.error: str | None = None
        self._lock = threading.Lock()

    def settle(self, ok: bool, error: str | None = None) -> None:
        with self._lock:
            if self.settled.is_set():
                return
            self.ok = ok
            self.error = error
            self.settled.set()


class ProfileBusyError(Exception):
    """The profile's browser is running or another operation holds its data dir."""


class StaleLaunchProfileError(RuntimeError):
    """Profile was removed, renamed, or modified between snapshot and launch reservation."""


def snapshot_launch_profile(pm: Any, name: str) -> tuple[Any, Callable[[], None]] | None:
    """Capture a profile's launch fields and instance ID with a post-reservation verifier."""
    get_instance_id = getattr(pm, "current_profile_instance_id", None)
    pm_lock = getattr(pm, "_lock", None) or contextlib.nullcontext()
    with pm_lock:
        prof = pm.get_profile(name)
        if prof is None:
            return None
        profile = dataclasses.replace(prof) if dataclasses.is_dataclass(prof) else prof
        initial_instance_id = get_instance_id(name) if callable(get_instance_id) else None

    def verify_launch_snapshot() -> None:
        with pm_lock:
            current = pm.get_profile(name)
            current_instance_id = get_instance_id(name) if callable(get_instance_id) else None
            if (
                current is None
                or current.name != name
                or current_instance_id != initial_instance_id
                or getattr(current, "engine", None) != getattr(profile, "engine", None)
                or getattr(current, "proxy", None) != getattr(profile, "proxy", None)
                or getattr(current, "tunnel_id", None) != getattr(profile, "tunnel_id", None)
                or getattr(current, "core_version", None) != getattr(profile, "core_version", None)
            ):
                raise StaleLaunchProfileError("Profile changed while starting; retry launch")

    return profile, verify_launch_snapshot


class BrowserControlError(Exception):
    """A page action failed or the profile has no controllable browser."""

    def __init__(
        self,
        message: str,
        status: int = 400,
        *,
        error_code: str | None = None,
        unknown_state: bool | None = None,
        page_id: str | None = None,
        settled: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.error_code = error_code
        self.unknown_state = (
            bool(unknown_state) if unknown_state is not None else status in (409, 503, 504)
        )
        self.page_id = page_id
        self.settled = settled


def _norm_opt_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


@dataclasses.dataclass(frozen=True)
class LaunchRouteMetadata:
    """Immutable routing configuration captured when a browser session is launched."""

    engine: str | None = None
    proxy: str | None = None
    tunnel_id: str | None = None
    core_version: str | None = None

    @classmethod
    def from_profile(cls, profile: Any) -> "LaunchRouteMetadata":
        return cls(
            engine=_norm_opt_str(getattr(profile, "engine", None)),
            proxy=_norm_opt_str(getattr(profile, "proxy", None)),
            tunnel_id=_norm_opt_str(getattr(profile, "tunnel_id", None)),
            core_version=_norm_opt_str(getattr(profile, "core_version", None)),
        )


@dataclasses.dataclass
class _TerminatingSession:
    profile_name: str
    proc: subprocess.Popen
    done: threading.Event
    tunnel_releaser: Callable[[], None] | None = None
    finalizer: Callable[[float], None] | None = None
    has_tunnel: bool = False
    session_id: int | None = None


class BrowserLauncher:
    def __init__(self, tunnel_manager: Any = None) -> None:
        self._tunnel_manager = tunnel_manager
        self._lock = threading.Lock()
        self._active_sessions: dict[str, subprocess.Popen] = {}
        self._session_tokens: dict[str, tuple[Any, int]] = {}
        self._session_routes: dict[str, tuple[int, LaunchRouteMetadata]] = {}
        self._stop_notifiers: dict[str, threading.Event] = {}
        self._launch_results: dict[str, _LaunchResult] = {}
        self._busy: set[str] = set()
        self._controls: dict[str, tuple[int, str]] = {}
        self._no_control: set[str] = set()
        self._session_seq = 0
        self._launcher_id = uuid.uuid4().hex
        self._latest_ready_session_id: dict[str, int] = {}
        self._stop_finalizers: dict[str, Callable[..., None]] = {}
        self._stop_cancellers: dict[str, Callable[[], None]] = {}
        self._tunnel_releasers: dict[str, Callable[[], None]] = {}
        self._shutdown_epoch = 0
        self._shutting_down = False
        self._permanently_closed = False
        self._inflight_launches: dict[int, tuple[str, threading.Event]] = {}
        self._terminating_sessions: dict[int, _TerminatingSession] = {}
        atexit.register(self.shutdown_all)

    def _has_blocking_terminating_locked(self, profile_name: str) -> bool:
        return any(
            entry.profile_name == profile_name and (entry.proc.poll() is None or entry.has_tunnel)
            for entry in self._terminating_sessions.values()
        )

    def _pop_active_state_locked(
        self, profile_name: str
    ) -> tuple[
        subprocess.Popen | None,
        int | None,
        threading.Event | None,
        Callable[..., None] | None,
        Callable[[], None] | None,
        Callable[[], None] | None,
    ]:
        proc = self._active_sessions.pop(profile_name, None)
        tok = self._session_tokens.pop(profile_name, None)
        sid = tok[1] if (tok is not None and tok[0] is proc) else None
        self._session_routes.pop(profile_name, None)
        notifier = self._stop_notifiers.pop(profile_name, None)
        finalizer = self._stop_finalizers.pop(profile_name, None)
        canceller = self._stop_cancellers.pop(profile_name, None)
        releaser = self._tunnel_releasers.pop(profile_name, None)
        self._controls.pop(profile_name, None)
        self._no_control.discard(profile_name)
        return proc, sid, notifier, finalizer, canceller, releaser

    def _pop_exited_active_locked(self, profile_name: str) -> Callable[[], None] | None:
        proc, sid_val, _notifier, finalizer, _canceller, releaser = self._pop_active_state_locked(
            profile_name
        )
        if proc is None:
            return None
        has_callbacks = releaser is not None or finalizer is not None
        if not has_callbacks and is_display_cleaned(proc):
            return None
        tid = sid_val
        if tid is None:
            self._session_seq += 1
            tid = self._session_seq
        # The runner is dead: allow rename/relaunch (owner_token isolates any
        # replacement tunnel lease), but keep shutdown ownership until this exact
        # session's callbacks and display teardown have finished.
        entry = _TerminatingSession(
            profile_name, proc, threading.Event(), releaser, finalizer, session_id=sid_val
        )
        self._terminating_sessions[tid] = entry
        if not has_callbacks:
            entry.done.set()
            return None
        return lambda: self._finish_terminating(tid, entry, clean_display=False)

    def _finish_terminating(
        self, tid: int, entry: _TerminatingSession, *, clean_display: bool = True
    ) -> None:
        try:
            if entry.tunnel_releaser is not None:
                entry.tunnel_releaser()
            if entry.finalizer is not None:
                entry.finalizer(time.time())
            if clean_display and not is_display_cleaned(entry.proc):
                cleanup(entry.proc, deadline=None)
        finally:
            with self._lock:
                if is_display_cleaned(entry.proc):
                    self._terminating_sessions.pop(tid, None)
                else:
                    entry.tunnel_releaser = None
                    entry.finalizer = None
                    entry.has_tunnel = False
                entry.done.set()

    def _reap_terminating(
        self, *, only_proc: subprocess.Popen | None = None
    ) -> threading.Event | None:
        """Claim cleanup or return the current owner's event for a specific runner."""
        claimed: list[tuple[int, _TerminatingSession]] = []
        with self._lock:
            for tid, entry in list(self._terminating_sessions.items()):
                if only_proc is not None and entry.proc is not only_proc:
                    continue
                if not entry.done.is_set():
                    if only_proc is not None:
                        return entry.done
                    continue
                if entry.proc.poll() is None:
                    continue
                ev = pending_cleanup_event(entry.proc)
                if ev is not None and not ev.is_set():
                    continue
                needs_cleanup = (
                    entry.tunnel_releaser is not None
                    or entry.finalizer is not None
                    or not is_display_cleaned(entry.proc)
                )
                if not needs_cleanup:
                    self._terminating_sessions.pop(tid, None)
                    continue
                entry.done = threading.Event()
                claimed.append((tid, entry))
        for tid, entry in claimed:
            self._finish_terminating(tid, entry)
        return None

    def _reap_terminating_sessions(self) -> None:
        self._reap_terminating()

    reap_terminating_sessions = _reap_terminating_sessions

    def _reap_terminating_proc(
        self, proc: subprocess.Popen, *, wait_for_owner: bool = False
    ) -> None:
        # Finalizers need both locks. Wait outside them, then recheck: a late
        # exit can transfer cleanup to a poller with a new completion event.
        while (done := self._reap_terminating(only_proc=proc)) is not None and wait_for_owner:
            done.wait()

    def has_live_terminating(self, profile_name: str) -> bool:
        """Return True if the profile has a terminating session whose process is still alive."""
        self._reap_terminating_sessions()
        with self._lock:
            return any(
                entry.profile_name == profile_name and entry.proc.poll() is None
                for entry in self._terminating_sessions.values()
            )

    def _start_bounded_cleanup(self, term_id: int, entry: _TerminatingSession) -> None:
        try:
            threading.Thread(
                target=self._finish_terminating, args=(term_id, entry), daemon=True
            ).start()
        except RuntimeError:
            # Leave the entry available for a later reaper; never block shutdown inline.
            entry.done.set()

    def pending_tunnel_profiles(self) -> set[str]:
        """Return a non-blocking snapshot of profiles that may still hold a tunnel lease."""
        late_cleanups: list[tuple[int, _TerminatingSession]] = []
        with self._lock:
            for tid, entry in list(self._terminating_sessions.items()):
                if entry.done.is_set() and entry.proc.poll() is not None:
                    needs_cleanup = (
                        entry.tunnel_releaser is not None
                        or entry.finalizer is not None
                        or not is_display_cleaned(entry.proc)
                    )
                    if not needs_cleanup:
                        self._terminating_sessions.pop(tid, None)
                    else:
                        entry.done = threading.Event()
                        late_cleanups.append((tid, entry))
            names = set(self._active_sessions.keys())
            names.update(name for name, _ev in self._inflight_launches.values())
            names.update(entry.profile_name for entry in self._terminating_sessions.values())
        for tid, entry in late_cleanups:
            self._start_bounded_cleanup(tid, entry)
        return names

    @contextlib.contextmanager
    def exclusive(self, profile_name: str) -> Iterator[None]:
        """Hold a stopped profile's data dir; launches are refused meanwhile."""
        self._reap_terminating_sessions()
        with self._lock:
            if profile_name in self._busy or self._has_blocking_terminating_locked(profile_name):
                raise ProfileBusyError(profile_name)
            proc = self._active_sessions.get(profile_name)
            if proc is not None and proc.poll() is None:
                raise ProfileBusyError(profile_name)
            self._busy.add(profile_name)
        try:
            yield
        finally:
            with self._lock:
                self._busy.discard(profile_name)

    def _session_token_locked(self, profile_name: str) -> int | None:
        proc = self._active_sessions.get(profile_name)
        if proc is None:
            self._session_tokens.pop(profile_name, None)
            return None
        entry = self._session_tokens.get(profile_name)
        if entry is not None and entry[0] is proc:
            return entry[1]
        self._session_seq += 1
        seq = self._session_seq
        self._session_tokens[profile_name] = (proc, seq)
        return seq

    def active_session_id(self, profile_name: str) -> int | None:
        """Return the active launcher session ID for a running profile, or None."""
        self._reap_terminating_sessions()
        releaser: Callable[[], None] | None = None
        with self._lock:
            proc = self._active_sessions.get(profile_name)
            if proc is None:
                self._session_tokens.pop(profile_name, None)
                self._session_routes.pop(profile_name, None)
                return None
            if proc.poll() is None:
                return self._session_token_locked(profile_name)
            releaser = self._pop_exited_active_locked(profile_name)
        if releaser is not None:
            releaser()
        return None

    def active_session_route(
        self,
        profile_name: str,
        *,
        expected_session_id: int | None = None,
    ) -> LaunchRouteMetadata | None:
        """Return the immutable routing metadata bound to the running session, or None."""
        releaser: Callable[[], None] | None = None
        with self._lock:
            proc = self._active_sessions.get(profile_name)
            if proc is None:
                self._session_tokens.pop(profile_name, None)
                self._session_routes.pop(profile_name, None)
                return None
            if proc.poll() is not None:
                releaser = self._pop_exited_active_locked(profile_name)
            else:
                sid = self._session_token_locked(profile_name)
                if expected_session_id is not None and sid != expected_session_id:
                    return None
                entry = self._session_routes.get(profile_name)
                return entry[1] if (entry is not None and entry[0] == sid) else None
        if releaser is not None:
            releaser()
        return None

    def begin_shutdown(self) -> None:
        """Permanently fence new browser launches and invalidate pending reservations."""
        with self._lock:
            self._permanently_closed = True
            self._shutdown_epoch += 1

    def wait_for_launch(
        self,
        profile_name: str,
        timeout: float,
        *,
        expected_session_id: int | None = None,
    ) -> tuple[bool, str | None]:
        """Block until the latest launch of a profile is ready or has failed.

        Returns (ok, error). A launch still pending after `timeout` reports
        (False, "timeout") while the browser keeps starting in the background.
        """
        with self._lock:
            result = self._launch_results.get(profile_name)
        if result is None:
            return False, "No launch in progress"
        if expected_session_id is not None and result.session_id != expected_session_id:
            return False, "Browser session changed before launch completed"
        if not result.settled.wait(timeout):
            return False, "timeout"
        error = result.error
        return result.ok, localize_launch_error(error) if isinstance(
            error, ProfileStoreBusyMessage
        ) else error

    def shutdown_all(self, *, timeout: float | None = None) -> bool:
        effective_timeout = (STOP_TIMEOUT_SECONDS + 4.0) if timeout is None else max(0.0, timeout)
        deadline = time.monotonic() + effective_timeout
        ready_to_clean: list[tuple[int, _TerminatingSession]] = []
        with self._lock:
            self._shutting_down = True
            self._shutdown_epoch += 1
            for tid, entry in list(self._terminating_sessions.items()):
                if entry.done.is_set() and entry.proc.poll() is not None:
                    needs_cleanup = (
                        entry.tunnel_releaser is not None
                        or entry.finalizer is not None
                        or not is_display_cleaned(entry.proc)
                    )
                    if not needs_cleanup:
                        self._terminating_sessions.pop(tid, None)
                    else:
                        entry.done = threading.Event()
                        ready_to_clean.append((tid, entry))
            sessions = []
            for name, proc in self._active_sessions.items():
                self._session_seq += 1
                term_id = self._session_seq
                term_done = threading.Event()
                sid = self._session_token_locked(name)
                notifier = self._stop_notifiers.pop(name, None)
                finalizer = self._stop_finalizers.pop(name, None)
                canceller = self._stop_cancellers.pop(name, None)
                tunnel_releaser = self._tunnel_releasers.pop(name, None)
                if notifier is not None:
                    notifier.set()
                entry = _TerminatingSession(
                    profile_name=name,
                    proc=proc,
                    done=term_done,
                    tunnel_releaser=tunnel_releaser,
                    finalizer=finalizer,
                    has_tunnel=tunnel_releaser is not None,
                    session_id=sid,
                )
                self._terminating_sessions[term_id] = entry
                sessions.append((term_id, entry, notifier, canceller))
            self._active_sessions.clear()
            self._session_tokens.clear()
            self._session_routes.clear()
            self._controls.clear()
            self._no_control.clear()

        def _terminate_and_clean_session(
            term_id: int,
            entry: _TerminatingSession,
            notifier: threading.Event | None,
            canceller: Callable[[], None] | None,
        ) -> None:
            done_ev = entry.done
            try:
                if canceller:
                    canceller()
                elif notifier:
                    notifier.set()
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    terminate(entry.proc, entry.profile_name, timeout=remaining)
                elif entry.proc.poll() is None:
                    with contextlib.suppress(Exception):
                        entry.proc.kill()
                if entry.proc.poll() is not None:
                    if (
                        not is_display_cleaned(entry.proc)
                        and pending_cleanup_event(entry.proc) is None
                        and not has_deferred_cleanup(entry.proc)
                    ):
                        cleanup(entry.proc, deadline=deadline)
                    if has_deferred_cleanup(entry.proc):
                        return
                    if entry.tunnel_releaser is not None:
                        entry.tunnel_releaser()
                    if entry.finalizer is not None:
                        entry.finalizer(time.time())
                    display_ev = pending_cleanup_event(entry.proc)
                    if display_ev is not None:
                        display_ev.wait()
                    with self._lock:
                        if is_display_cleaned(entry.proc):
                            self._terminating_sessions.pop(term_id, None)
                        else:
                            entry.tunnel_releaser = None
                            entry.finalizer = None
                            entry.has_tunnel = False
            finally:
                done_ev.set()

        try:
            for tid, entry in ready_to_clean:
                self._start_bounded_cleanup(tid, entry)
            fallback_sessions: list[
                tuple[
                    int,
                    _TerminatingSession,
                    threading.Event | None,
                    Callable[[], None] | None,
                ]
            ] = []
            for term_id, entry, notifier, canceller in sessions:
                try:
                    threading.Thread(
                        target=_terminate_and_clean_session,
                        args=(term_id, entry, notifier, canceller),
                        daemon=True,
                    ).start()
                except RuntimeError:
                    fallback_sessions.append((term_id, entry, notifier, canceller))
            if fallback_sessions:
                # Pass 1: notify & send graceful termination signal to every fallback browser upfront.
                for _term_id, entry, notifier, _canceller in fallback_sessions:
                    if notifier:
                        notifier.set()
                    if entry.session_id is not None:
                        with self._lock:
                            pending_res = self._launch_results.get(entry.profile_name)
                        if pending_res is not None and pending_res.session_id == entry.session_id:
                            pending_res.settle(False, _STOPPED_BEFORE_READY)
                    if entry.proc.poll() is not None:
                        continue
                    with contextlib.suppress(Exception):
                        stdin = getattr(entry.proc, "stdin", None)
                        if sys.platform == "win32" and stdin is not None:
                            stdin.close()
                        else:
                            entry.proc.terminate()
                # Pass 2: poll all fallback browsers against the single shared deadline.
                while time.monotonic() < deadline:
                    if all(e.proc.poll() is not None for _tid, e, _n, _c in fallback_sessions):
                        break
                    time.sleep(0.02)
                # Pass 3: force-kill only browsers still alive at deadline expiry.
                for term_id, entry, _notifier, _canceller in fallback_sessions:
                    if entry.proc.poll() is None:
                        with contextlib.suppress(Exception):
                            entry.proc.kill()
                    if entry.proc.poll() is not None:
                        needs_cleanup = (
                            entry.tunnel_releaser is not None
                            or entry.finalizer is not None
                            or not is_display_cleaned(entry.proc)
                        )
                        if not needs_cleanup:
                            with self._lock:
                                self._terminating_sessions.pop(term_id, None)
                    entry.done.set()
            while True:
                with self._lock:
                    events = [ev for _, ev in self._inflight_launches.values()] + [
                        entry.done
                        for entry in self._terminating_sessions.values()
                        if not entry.done.is_set()
                    ]
                pending_ev = next((ev for ev in events if not ev.is_set()), None)
                if pending_ev is None:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                pending_ev.wait(timeout=remaining)
            with self._lock:
                stuck_terms = list(self._terminating_sessions.values())
                for entry in stuck_terms:
                    if entry.proc.poll() is None:
                        with contextlib.suppress(Exception):
                            entry.proc.kill()
                drop_ids = []
                for tid, entry in self._terminating_sessions.items():
                    if entry.done.is_set() and entry.proc.poll() is not None:
                        needs_cleanup = (
                            entry.tunnel_releaser is not None
                            or entry.finalizer is not None
                            or not is_display_cleaned(entry.proc)
                        )
                        if not needs_cleanup:
                            drop_ids.append(tid)
                for tid in drop_ids:
                    self._terminating_sessions.pop(tid, None)
                clean = (
                    not self._active_sessions
                    and not self._inflight_launches
                    and not self._terminating_sessions
                )
            logger.info("All browser sessions terminated (clean=%s)", clean)
            return clean
        finally:
            with self._lock:
                if not self._permanently_closed:
                    self._shutting_down = False

    def start_thread(
        self,
        profile: Profile,
        log_callback: Callable[[str], None],
        on_start: Callable[[], None] | None = None,
        on_ready: Callable[[], None] | None = None,
        on_stop: Callable[[], None] | None = None,
        *,
        headless: bool | None = None,
        control: bool = True,
        on_session_ready: Callable[..., None] | None = None,
        on_session_stop: Callable[[float], None] | None = None,
        on_session_assigned: Callable[[int], None] | None = None,
    ) -> bool:
        """Launch a profile's browser in the background.

        Returns False, without calling any callback, when the profile already
        has a browser. Otherwise returns True and later calls on_ready or
        on_stop, also when spawning fails. Raises ProfileBusyError while
        another launch or a stopped-profile operation holds the profile.
        """
        launch_name = profile.name
        profile_snapshot = (
            dataclasses.replace(profile, name=launch_name)
            if dataclasses.is_dataclass(profile)
            else profile
        )
        launch_route = LaunchRouteMetadata.from_profile(profile_snapshot)
        self._reap_terminating_sessions()
        inflight_done = threading.Event()
        with self._lock:
            if self._shutting_down or self._permanently_closed:
                raise ProfileBusyError("Browser launcher is shutting down")
            if launch_name in self._active_sessions:
                return False
            if launch_name in self._busy or self._has_blocking_terminating_locked(launch_name):
                raise ProfileBusyError(launch_name)
            # Reserve the profile until the process is registered, so two
            # concurrent launches cannot both spawn a browser.
            self._busy.add(launch_name)
            self._session_seq += 1
            session_id = self._session_seq
            start_epoch = self._shutdown_epoch
            self._inflight_launches[session_id] = (launch_name, inflight_done)

        def _is_shutdown_invalidated_locked() -> bool:
            return (
                self._shutdown_epoch != start_epoch
                or self._shutting_down
                or self._permanently_closed
            )

        stop_event = threading.Event()
        notify_lock = threading.Lock()
        session_started_at: float | None = None
        lease_owner: str | None = None
        stop_recorded = False
        on_stop_called = False
        result = _LaunchResult(session_id)

        def _call_on_stop_once() -> None:
            nonlocal on_stop_called
            if not on_stop:
                return
            with notify_lock:
                if on_stop_called:
                    return
                on_stop_called = True
            on_stop()

        def on_browser_started() -> bool:
            nonlocal session_started_at
            with notify_lock:
                with self._lock:
                    # Stop may have claimed the session before its canceller runs.
                    # Only that owner may publish the pending cancellation.
                    if stop_event.is_set():
                        return False
                    active = self._active_sessions.get(launch_name)
                    latest = self._latest_ready_session_id.get(launch_name, 0)
                    if active is not proc_spawned or session_id <= latest:
                        result.settle(False, "Browser exited before it was ready")
                        return False
                    started_at = time.time()
                    self._latest_ready_session_id[launch_name] = session_id
                    session_started_at = started_at
                if on_session_ready is not None:
                    try:
                        on_session_ready(started_at, session_id, lease_owner)
                    except TypeError:
                        try:
                            on_session_ready(started_at, session_id)
                        except Exception as exc:
                            logger.warning(
                                "Failed to bind launch timestamp for %s: %s", launch_name, exc
                            )
                    except Exception as exc:
                        logger.warning(
                            "Failed to bind launch timestamp for %s: %s", launch_name, exc
                        )
                result.settle(True)
                if not result.ok:
                    # Thread exhaustion can cancel without taking notify_lock.
                    session_started_at = None
                    return False
            if on_ready:
                on_ready()
            return True

        def record_stop_once(stopped_at: float) -> None:
            nonlocal stop_recorded
            if on_session_stop is None:
                return
            with notify_lock:
                if stop_recorded or session_started_at is None:
                    return
                with self._lock:
                    if self._latest_ready_session_id.get(launch_name) != session_id:
                        return
                stop_recorded = True
                started_at = session_started_at
            try:
                on_session_stop(max(stopped_at, started_at))
            except Exception as exc:
                logger.warning("Failed to record stop timestamp for %s: %s", launch_name, exc)

        def cancel_before_ready() -> None:
            with notify_lock:
                stop_event.set()
                result.settle(False, _STOPPED_BEFORE_READY)

        owner_token = f"{self._launcher_id}:{session_id}"
        tunnel_release_lock = threading.Lock()
        tunnel_released = False
        tunnel_acquired = False

        def release_tunnel_once() -> None:
            nonlocal tunnel_released
            with tunnel_release_lock:
                if tunnel_released or not tunnel_acquired or self._tunnel_manager is None:
                    return
                tunnel_released = True
            with contextlib.suppress(Exception):
                self._tunnel_manager.release_for_profile(launch_name, owner_token=owner_token)

        def notify_stopped() -> None:
            if proc_spawned is not None and proc_spawned.poll() is None:
                logger.warning(
                    "Ignoring stop notification for %s while process is still alive", launch_name
                )
                return
            finish_exit = None
            with notify_lock, self._lock:
                already_stopped = stop_event.is_set()
                if not already_stopped:
                    stop_event.set()
                    result.settle(False, "Browser exited before it was ready")
                    if self._stop_notifiers.get(launch_name) is stop_event:
                        finish_exit = self._pop_exited_active_locked(launch_name)
            if finish_exit is not None:
                finish_exit()
            elif proc_spawned is not None:
                self._reap_terminating_proc(proc_spawned, wait_for_owner=not already_stopped)
            if already_stopped:
                return
            log_callback(get_string("session_ended", name=launch_name))
            logger.info(f"Session ended for profile: {launch_name}")
            _call_on_stop_once()

        registered = False
        proc_spawned: subprocess.Popen | None = None
        try:
            # Run pre-spawn guards (e.g. stale profile snapshot check) while
            # _busy is held, before publishing launch_results or logging start.
            if on_start:
                on_start()
            with self._lock:
                if _is_shutdown_invalidated_locked():
                    raise RuntimeError("Browser launcher is shutting down")
            if on_session_assigned:
                on_session_assigned(session_id)
            with self._lock:
                if _is_shutdown_invalidated_locked():
                    raise RuntimeError("Browser launcher is shutting down")
                self._launch_results[launch_name] = result
            log_callback(
                get_string("starting_profile", name=launch_name, os=profile_snapshot.os_type)
            )
            logger.info(f"Starting browser for profile: {launch_name}")

            try:
                spawn_profile = profile_snapshot
                if profile_snapshot.tunnel_id:
                    if self._tunnel_manager is None:
                        raise RuntimeError("VPN tunnel manager is not configured")
                    effective_proxy = self._tunnel_manager.acquire_for_profile(
                        launch_name, profile_snapshot.tunnel_id, owner_token=owner_token
                    )
                    tunnel_acquired = True
                    spawn_profile = dataclasses.replace(profile_snapshot, proxy=effective_proxy)
                with self._lock:
                    if _is_shutdown_invalidated_locked():
                        raise RuntimeError("Browser launcher is shutting down")
                spawn_kwargs: dict[str, Any] = {}
                if headless is not None:
                    spawn_kwargs["headless"] = headless
                if control is False:
                    spawn_kwargs["control"] = False
                proc = spawn_browser(spawn_profile, **spawn_kwargs)
                proc_spawned = proc
                lease_owner = getattr(proc, "_ronc_lease_owner", None)
                with self._lock:
                    if _is_shutdown_invalidated_locked():
                        raise RuntimeError("Browser launcher is shutting down")
                    self._controls.pop(launch_name, None)
                    self._no_control.discard(launch_name)
                    self._active_sessions[launch_name] = proc
                    self._session_tokens[launch_name] = (proc, session_id)
                    self._session_routes[launch_name] = (session_id, launch_route)
                    self._stop_notifiers[launch_name] = stop_event
                    self._stop_finalizers[launch_name] = record_stop_once
                    self._stop_cancellers[launch_name] = cancel_before_ready
                    if tunnel_acquired:
                        self._tunnel_releasers[launch_name] = release_tunnel_once
                    self._busy.discard(launch_name)
                    registered = True

                monitors_ready = threading.Event()
                threading.Thread(
                    target=self._monitor_process,
                    args=(
                        proc,
                        launch_name,
                        log_callback,
                        on_ready,
                        notify_stopped,
                        result,
                        on_browser_started,
                        monitors_ready,
                        stop_event,
                    ),
                    daemon=True,
                ).start()

                def _watch_exit() -> None:
                    if wait_for_exit(proc, launch_name, notify_stopped) is False:
                        while proc.poll() is None:
                            time.sleep(0.05)
                        cleanup(proc)
                        notify_stopped()

                threading.Thread(
                    target=_watch_exit,
                    daemon=True,
                ).start()
                monitors_ready.set()
            except Exception as e:
                with notify_lock:
                    with self._lock:
                        already_stopped = stop_event.is_set()
                        stop_event.set()
                        # Never take the process back from stop, shutdown or an exit poll.
                        rollback = proc_spawned is not None and (
                            not registered or self._active_sessions.get(launch_name) is proc_spawned
                        )
                        if rollback:
                            term_done = threading.Event()
                            if registered:
                                self._pop_active_state_locked(launch_name)
                            self._session_seq += 1
                            term_id = self._session_seq
                            self._terminating_sessions[term_id] = _TerminatingSession(
                                profile_name=launch_name,
                                proc=proc_spawned,
                                done=term_done,
                                tunnel_releaser=release_tunnel_once if tunnel_acquired else None,
                                finalizer=None,
                                has_tunnel=tunnel_acquired,
                                session_id=session_id,
                            )
                    if not already_stopped:
                        result.settle(False, str(e))
                monitors_ready.set() if "monitors_ready" in locals() else None
                if rollback:
                    exited = False
                    try:
                        terminate(proc_spawned, launch_name)
                        exited = proc_spawned.poll() is not None
                        if (
                            exited
                            and not is_display_cleaned(proc_spawned)
                            and pending_cleanup_event(proc_spawned) is None
                            and not has_deferred_cleanup(proc_spawned)
                        ):
                            cleanup(
                                proc_spawned,
                                deadline=time.monotonic() + STOP_TIMEOUT_SECONDS,
                            )
                        if exited:
                            release_tunnel_once()
                    finally:
                        if exited:
                            with self._lock:
                                if is_display_cleaned(proc_spawned):
                                    self._terminating_sessions.pop(term_id, None)
                                elif (kept := self._terminating_sessions.get(term_id)) is not None:
                                    kept.tunnel_releaser = None
                                    kept.has_tunnel = False
                        term_done.set()
                elif proc_spawned is None:
                    release_tunnel_once()
                elif not already_stopped and proc_spawned.poll() is not None:
                    # Startup failed before the watcher could publish this polled exit.
                    self._reap_terminating_proc(proc_spawned, wait_for_owner=True)
                else:
                    return True
                logger.exception(f"Error starting browser for {launch_name}: {e}")
                log_callback(get_string("error_starting", error=e))
                _call_on_stop_once()
        finally:
            # Never keep the reservation when a callback raised before the
            # process was registered; the profile would stay busy for good.
            with self._lock:
                self._inflight_launches.pop(session_id, None)
                if not registered:
                    self._busy.discard(launch_name)
            inflight_done.set()
        return True

    def stop_profile(
        self,
        profile_name: str,
        timeout: int = STOP_TIMEOUT_SECONDS,
        *,
        expected_session_id: int | None = None,
    ) -> bool:
        self._reap_terminating_sessions()
        retry_entry: _TerminatingSession | None = None
        term_id: int | None = None
        with self._lock:
            if profile_name in self._active_sessions:
                sid = self._session_token_locked(profile_name)
                if expected_session_id is not None and sid != expected_session_id:
                    return False
                proc, _sid, notifier, finalizer, canceller, tunnel_releaser = (
                    self._pop_active_state_locked(profile_name)
                )
                assert proc is not None
                if notifier is not None:
                    notifier.set()
                self._session_seq += 1
                term_id = self._session_seq
                term_done = threading.Event()
                self._terminating_sessions[term_id] = _TerminatingSession(
                    profile_name=profile_name,
                    proc=proc,
                    done=term_done,
                    tunnel_releaser=tunnel_releaser,
                    finalizer=finalizer,
                    has_tunnel=tunnel_releaser is not None,
                    session_id=sid,
                )
            else:
                for tid, entry in self._terminating_sessions.items():
                    if (
                        entry.profile_name == profile_name
                        and entry.done.is_set()
                        and entry.proc.poll() is None
                        and (expected_session_id is None or entry.session_id == expected_session_id)
                    ):
                        term_id = tid
                        retry_entry = entry
                        entry.done.clear()
                        break
                if retry_entry is None or term_id is None:
                    return False
                proc = retry_entry.proc
                term_done = retry_entry.done
                notifier = None
                canceller = None
                finalizer = retry_entry.finalizer
                tunnel_releaser = retry_entry.tunnel_releaser
        exited = False
        try:
            if canceller:
                # Run under notify_lock so stop cannot override an in-flight ready publish.
                canceller()
            elif notifier:
                notifier.set()
            terminate(proc, profile_name, timeout)
            exited = proc.poll() is not None
            if (
                exited
                and not is_display_cleaned(proc)
                and pending_cleanup_event(proc) is None
                and not has_deferred_cleanup(proc)
            ):
                cleanup(proc, deadline=time.monotonic() + max(0.0, timeout))
            if exited:
                if tunnel_releaser is not None:
                    tunnel_releaser()
                stopped_at = time.time()
                if finalizer:
                    finalizer(stopped_at)
        finally:
            if exited:
                with self._lock:
                    if is_display_cleaned(proc):
                        self._terminating_sessions.pop(term_id, None)
                    elif (kept := self._terminating_sessions.get(term_id)) is not None:
                        kept.tunnel_releaser = None
                        kept.finalizer = None
                        kept.has_tunnel = False
            term_done.set()
        if not exited:
            logger.warning(
                "Browser for profile %s did not exit after stop attempt; retaining session",
                profile_name,
            )
            return False
        logger.info("Stopped browser for profile: %s", profile_name)
        return True

    def control_endpoint(self, profile_name: str) -> tuple[int, str]:
        """Return (port, token) for a running profile's loopback control server."""
        running = False
        endpoint: tuple[int, str] | None = None
        no_control = False
        releaser: Callable[[], None] | None = None
        with self._lock:
            proc = self._active_sessions.get(profile_name)
            if proc is None:
                self._session_tokens.pop(profile_name, None)
            elif proc.poll() is not None:
                releaser = self._pop_exited_active_locked(profile_name)
            else:
                running = True
                endpoint = self._controls.get(profile_name)
                no_control = profile_name in self._no_control
        if releaser is not None:
            releaser()
        if not running:
            raise BrowserControlError("Browser is not running", status=409)
        if endpoint is None:
            if no_control:
                raise BrowserControlError(
                    "Browser was launched in no-CDP manual mode (page control disabled). "
                    "Stop and relaunch via automation/API to control pages.",
                    status=409,
                    error_code="no_cdp_mode",
                )
            raise BrowserControlError("Browser is still starting", status=503)
        return endpoint

    def control(
        self,
        profile_name: str,
        action: str,
        params: dict[str, Any] | None = None,
        timeout: float = 60,
        *,
        require_current: bool = False,
        target_page_id: str | None = None,
        return_page_id: bool = False,
        expected_session_id: int | None = None,
    ) -> Any:
        """Run a page action in a running profile's browser and return its result."""
        running = False
        current_session_id: int | None = None
        endpoint: tuple[int, str] | None = None
        no_control = False
        releaser: Callable[[], None] | None = None
        with self._lock:
            proc = self._active_sessions.get(profile_name)
            if proc is None:
                self._session_tokens.pop(profile_name, None)
            elif proc.poll() is not None:
                releaser = self._pop_exited_active_locked(profile_name)
            else:
                running = True
                current_session_id = self._session_token_locked(profile_name)
                endpoint = self._controls.get(profile_name)
                no_control = profile_name in self._no_control
        if releaser is not None:
            releaser()
        if not running:
            raise BrowserControlError("Browser is not running", status=409)
        if expected_session_id is not None and current_session_id != expected_session_id:
            raise BrowserControlError(
                "Browser session changed",
                status=409,
                error_code="session_changed",
                unknown_state=True,
            )
        if endpoint is None:
            if no_control:
                raise BrowserControlError(
                    "Browser was launched in no-CDP manual mode (page control disabled). "
                    "Stop and relaunch via automation/API to control pages.",
                    status=409,
                    error_code="no_cdp_mode",
                )
            # Process is up but has not announced its control channel yet.
            raise BrowserControlError("Browser is still starting", status=503)
        port, token = endpoint
        payload: dict[str, Any] = {"action": action, "params": params or {}}
        if require_current is not False:
            payload["require_current"] = require_current
        if target_page_id is not None:
            payload["target_page_id"] = target_page_id
        socket_timeout = timeout
        if timeout is not None and timeout > 0:
            payload["timeout_ms"] = max(1, int(timeout * 1000))
            socket_timeout = timeout + min(2.0, max(0.3, timeout * 0.35))
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/action",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", TOKEN_HEADER: token},
            method="POST",
        )
        try:
            with _LOOPBACK_OPENER.open(request, timeout=socket_timeout) as response:
                body = json.loads(response.read())
        except urllib.error.HTTPError as e:
            raw_err = e.read() or b"{}"
            try:
                body = json.loads(raw_err)
            except ValueError:
                body = {}
            raise BrowserControlError(
                body.get("error", f"HTTP {e.code}"),
                status=e.code,
                error_code=body.get("error_code"),
                unknown_state=body.get("unknown_state"),
                page_id=body.get("page_id"),
                settled=body.get("settled"),
            ) from e
        except (urllib.error.URLError, TimeoutError) as e:
            raise BrowserControlError(
                f"Browser did not respond: {e}",
                status=504,
                error_code="transport_timeout",
                unknown_state=True,
            ) from e
        if return_page_id:
            return body["result"], body.get("page_id")
        return body["result"]

    def running_profile_names(self) -> set[str]:
        self._reap_terminating_sessions()
        releasers: list[Callable[[], None]] = []
        with self._lock:
            stale = [n for n, p in self._active_sessions.items() if p.poll() is not None]
            for n in stale:
                rel = self._pop_exited_active_locked(n)
                if rel is not None:
                    releasers.append(rel)
            running = set(self._active_sessions.keys())
            running.update(
                entry.profile_name
                for entry in self._terminating_sessions.values()
                if entry.proc.poll() is None
            )
        for rel in releasers:
            rel()
        return running

    def running_count(self) -> int:
        return len(self.running_profile_names())

    def is_running(self, profile_name: str) -> bool:
        return self.active_session_id(profile_name) is not None or self.has_live_terminating(
            profile_name
        )

    def _terminate_from_monitor(
        self,
        proc: subprocess.Popen,
        name: str,
        notify_stopped: Callable[[], None],
    ) -> None:
        term_done = threading.Event()
        with self._lock:
            if self._active_sessions.get(name) is not proc:
                return
            sid = self._session_token_locked(name)
            _proc, _sid, _notifier, finalizer, _canceller, tunnel_releaser = (
                self._pop_active_state_locked(name)
            )
            self._session_seq += 1
            term_id = self._session_seq
            self._terminating_sessions[term_id] = _TerminatingSession(
                profile_name=name,
                proc=proc,
                done=term_done,
                tunnel_releaser=tunnel_releaser,
                finalizer=finalizer,
                has_tunnel=tunnel_releaser is not None,
                session_id=sid,
            )
        exited = False
        try:
            terminate(proc, name, timeout=1)
            exited = proc.poll() is not None
            if (
                exited
                and not is_display_cleaned(proc)
                and pending_cleanup_event(proc) is None
                and not has_deferred_cleanup(proc)
            ):
                cleanup(proc, deadline=time.monotonic() + 1.0)
            if exited:
                if tunnel_releaser is not None:
                    tunnel_releaser()
                stopped_at = time.time()
                if finalizer is not None:
                    finalizer(stopped_at)
        finally:
            if exited:
                with self._lock:
                    if is_display_cleaned(proc):
                        self._terminating_sessions.pop(term_id, None)
                    elif (kept := self._terminating_sessions.get(term_id)) is not None:
                        kept.tunnel_releaser = None
                        kept.finalizer = None
                        kept.has_tunnel = False
            term_done.set()
        if exited:
            notify_stopped()

    def _monitor_process(
        self,
        proc: subprocess.Popen,
        name: str,
        log_callback: Callable[[str], None],
        on_ready: Callable[[], None] | None,
        notify_stopped: Callable[[], None],
        result: _LaunchResult,
        on_browser_started: Callable[[], bool] | None = None,
        monitors_ready: threading.Event | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        ready_notified = False
        try:
            if monitors_ready is not None:
                monitors_ready.wait()
            if stop_event is not None and stop_event.is_set():
                return
            if proc.stdout is None:
                return
            for line in iter(proc.stdout.readline, ""):
                msg = line.strip()
                if not msg:
                    continue
                if msg == "CONTROL:NONE":
                    with self._lock:
                        if self._active_sessions.get(name) is proc:
                            self._controls.pop(name, None)
                            self._no_control.add(name)
                    continue
                if msg.startswith("CONTROL:"):
                    # Holds the control token: never log this line.
                    _, port, token = msg.split(":", 2)
                    with self._lock:
                        if self._active_sessions.get(name) is proc:
                            self._no_control.discard(name)
                            self._controls[name] = (int(port), token)
                    continue
                if msg == "BROWSER_STARTED":
                    if not ready_notified:
                        if on_browser_started is not None:
                            if not on_browser_started():
                                continue
                            ready_notified = True
                        else:
                            result.settle(True)
                            if not result.ok:
                                continue
                            ready_notified = True
                            if on_ready:
                                on_ready()
                    else:
                        result.settle(True)
                    log_callback(get_string("browser_started"))
                    logger.info("Browser started for profile: %s", name)
                    continue
                if msg == "BROWSER_CLOSED":
                    logger.info("Browser close detected for profile: %s", name)
                    self._terminate_from_monitor(proc, name, notify_stopped)
                    continue
                if msg.startswith("LAUNCH_FAILED:") or msg == "LAUNCH_CANCELLED":
                    reason = msg.removeprefix("LAUNCH_FAILED:").strip()
                    busy = reason == LAUNCH_STORE_BUSY_CODE
                    with self._lock:
                        if stop_event is None or not stop_event.is_set():
                            result.settle(False, ProfileStoreBusyMessage() if busy else reason)
                    # A natural exit may settle first; still deliver the runner's diagnostic.
                    if busy:
                        log_callback(ProfileStoreBusyMessage(f"[{name}] LAUNCH_FAILED: "))
                    else:
                        log_callback(f"[{name}] {msg}")
                    logger.warning("Launch failed for profile %s: %s", name, msg)
                    self._terminate_from_monitor(proc, name, notify_stopped)
                    break
                if msg.startswith(_NOISY_PREFIXES):
                    logger.debug("[%s] %s", name, msg)
                    continue
                if len(msg) > 400:
                    msg = msg[:400] + "..."
                log_callback(f"[{name}] {msg}")
                logger.debug("[%s] %s", name, msg)
        except Exception as e:
            logger.exception("Monitor error for profile %s: %s", name, e)
            log_callback(f"[{name}] Monitor error: {e}")
        finally:
            if proc.stdout is not None:
                with contextlib.suppress(Exception):
                    proc.stdout.close()
