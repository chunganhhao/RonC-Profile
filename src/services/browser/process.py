import asyncio
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import uuid
import weakref
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from ...core.env import env_set
from ...core.logging import get_logger
from ...models.profile import Profile
from ...utils.proxy_parser import PROXY_IPC_MAX_BYTES, encode_proxy_ipc_payload, parse_proxy
from . import display
from .lease import LEASE_OWNER_ENV

logger = get_logger("browser.process")


_PROJECT_ROOT = str(pathlib.Path(__file__).parents[3])
_LAUNCHER_PIPE = "RONC_RUNNER_LAUNCHER_PIPE"
_PROXY_STDIN_ENV = "RONC_PROXY_STDIN"
_PROXY_IPC_SENTINEL = "__RONC_PROXY_IPC__"
_PROXY_IPC_MAX_BYTES = PROXY_IPC_MAX_BYTES
DOWNLOAD_DRAIN_SECONDS = 5.0
# Allow full download drain plus cleanup/browser teardown before force-kill.
STOP_TIMEOUT_SECONDS = int(DOWNLOAD_DRAIN_SECONDS) + 3
MIN_OPEN_FILES = 16384


def raise_open_file_limit(minimum: int = MIN_OPEN_FILES) -> int | None:
    """Raise the soft RLIMIT_NOFILE limit so ProxyBridge sockets do not hit macOS's 256 cap."""
    try:
        import resource
    except ImportError:
        return None
    limit_nofile = getattr(resource, "RLIMIT_NOFILE", None)
    if limit_nofile is None:
        return None
    try:
        soft, hard = resource.getrlimit(limit_nofile)
    except (OSError, ValueError):
        return None
    infinity = getattr(resource, "RLIM_INFINITY", -1)
    if soft == infinity or soft < 0 or soft >= minimum:
        return soft
    unlimited = hard == infinity or hard < 0
    desired = minimum if unlimited else min(minimum, hard)
    if desired <= soft:
        return soft
    candidates = [desired]
    if desired > 10240 > soft:
        candidates.append(10240)
    if desired > 4096 > soft:
        candidates.append(4096)
    for candidate in candidates:
        try:
            resource.setrlimit(limit_nofile, (candidate, hard))
            return candidate
        except (OSError, ValueError):
            continue
    logger.debug("Could not raise RLIMIT_NOFILE from %s (hard=%s)", soft, hard)
    return soft


def has_proxy_credentials(proxy: str | None) -> bool:
    """Return True if a proxy string carries authentication credentials (fail-safe on '@')."""
    if not proxy:
        return False
    raw = str(proxy).strip()
    if not raw or raw == "None":
        return False
    try:
        parsed = parse_proxy(raw)
    except Exception:
        return "@" in raw
    if not parsed:
        return "@" in raw
    return bool(parsed.get("username") or parsed.get("password"))


def read_runner_proxy_arg(argv_proxy: str) -> str:
    """Resolve the runner's proxy, reading credentialed URLs from private stdin IPC before watch_launcher."""
    if os.environ.pop(_PROXY_STDIN_ENV, None) == "1":
        fd = sys.stdin.fileno()
        buf = bytearray()
        saw_newline = False
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            kernel32, dup_handle = _open_win32_pipe_handle(fd)
            one = ctypes.create_string_buffer(1)
            avail = wintypes.DWORD(0)
            nread = wintypes.DWORD(0)
            deadline = time.monotonic() + 5.0
            try:
                while len(buf) <= _PROXY_IPC_MAX_BYTES and time.monotonic() < deadline:
                    if not kernel32.PeekNamedPipe(
                        dup_handle, None, 0, None, ctypes.byref(avail), None
                    ):
                        break
                    if avail.value == 0:
                        time.sleep(0.01)
                        continue
                    if (
                        not kernel32.ReadFile(dup_handle, one, 1, ctypes.byref(nread), None)
                        or nread.value == 0
                    ):
                        break
                    ch = one.raw
                    if ch == b"\n":
                        saw_newline = True
                        break
                    buf.extend(ch)
            finally:
                kernel32.CloseHandle(dup_handle)
        else:
            while len(buf) <= _PROXY_IPC_MAX_BYTES:
                chunk = os.read(fd, 1)
                if not chunk:
                    break
                if chunk == b"\n":
                    saw_newline = True
                    break
                buf.extend(chunk)
        if not saw_newline or not buf or len(buf) > _PROXY_IPC_MAX_BYTES:
            raise ValueError("Invalid proxy credentials IPC payload")
        try:
            payload = json.loads(buf.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError("Invalid proxy credentials IPC payload") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("proxy"), str):
            raise ValueError("Invalid proxy credentials IPC payload")
        return payload["proxy"]
    if argv_proxy == _PROXY_IPC_SENTINEL:
        raise ValueError("Missing proxy credentials IPC channel")
    return argv_proxy


def runner_command(profile: Profile) -> list[str]:
    """The runner for the profile's engine; both speak the same stdout protocol."""
    if profile.engine == "chrome":
        runner = ["-m", "chrome_engine.runner"]
    else:
        runner = [os.path.join(pathlib.Path(__file__).parent, "runner.py")]
    proxy_arg = _PROXY_IPC_SENTINEL if has_proxy_credentials(profile.proxy) else str(profile.proxy)
    command = [
        sys.executable,
        *runner,
        profile.name,
        proxy_arg,
        profile.os_type,
        profile.timezone or "",
        profile.locale or "",
    ]
    if profile.core_version:
        command.append(profile.core_version)
    return command


def host_supports_headed() -> bool:
    """Return whether this host can open visible desktop browser windows."""
    if sys.platform in ("darwin", "win32"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def spawn_browser(
    profile: Profile,
    *,
    headless: bool | None = None,
    control: bool = True,
) -> subprocess.Popen:
    """Spawn the browser subprocess for the given profile."""
    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = _PROJECT_ROOT + (
        os.pathsep + existing_pythonpath if existing_pythonpath else ""
    )
    env[_LAUNCHER_PIPE] = "1"
    use_proxy_ipc = has_proxy_credentials(profile.proxy)
    proxy_ipc_bytes: bytes | None = None
    if use_proxy_ipc:
        proxy_ipc_bytes = encode_proxy_ipc_payload(str(profile.proxy)) + b"\n"
        env[_PROXY_STDIN_ENV] = "1"
    else:
        env.pop(_PROXY_STDIN_ENV, None)
    lease_owner = uuid.uuid4().hex
    env[LEASE_OWNER_ENV] = lease_owner
    if headless is not None:
        env_set("HEADLESS", "true" if headless else "false", environ=env)
    if control is False:
        env["RONC_NO_CDP"] = "1"
    else:
        env.pop("RONC_NO_CDP", None)
    proc = subprocess.Popen(
        runner_command(profile),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        cwd=pathlib.Path.cwd(),
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    if (
        use_proxy_ipc
        and proxy_ipc_bytes is not None
        and proc is not None
        and getattr(proc, "stdin", None) is not None
    ):
        with suppress(BrokenPipeError, OSError):
            buf = getattr(proc.stdin, "buffer", None)
            if buf is not None:
                buf.write(proxy_ipc_bytes)
                buf.flush()
            else:
                proc.stdin.write(proxy_ipc_bytes.decode("utf-8"))
                proc.stdin.flush()
    if proc is not None:
        with suppress(AttributeError):
            proc._ronc_lease_owner = lease_owner  # type: ignore[attr-defined]
    return proc


def _open_win32_pipe_handle(fd: int):
    """Duplicate stdin's OS pipe handle synchronously for non-blocking polling.

    Blocking os.read(0) or ReadFile(dup) holds the Windows kernel synchronous
    FILE_OBJECT lock indefinitely, deadlocking when numpy/OpenBLAS DllMain probes
    fd 0 during runner import.
    """
    import ctypes
    import msvcrt
    from ctypes import wintypes

    raw_handle = msvcrt.get_osfhandle(fd)
    if raw_handle in (-1, -2):
        raise OSError("Invalid stdin OS handle")

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.DuplicateHandle.argtypes = [
        wintypes.HANDLE,
        wintypes.HANDLE,
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    kernel32.DuplicateHandle.restype = wintypes.BOOL
    kernel32.GetFileType.argtypes = [wintypes.HANDLE]
    kernel32.GetFileType.restype = wintypes.DWORD
    kernel32.PeekNamedPipe.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.PeekNamedPipe.restype = wintypes.BOOL
    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    kernel32.ReadFile.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    cur_proc = kernel32.GetCurrentProcess()
    dup_handle = wintypes.HANDLE()
    duplicate_same_access = 0x00000002
    ok = kernel32.DuplicateHandle(
        cur_proc,
        wintypes.HANDLE(raw_handle),
        cur_proc,
        ctypes.byref(dup_handle),
        0,
        False,
        duplicate_same_access,
    )
    if not ok or not dup_handle.value:
        raise ctypes.WinError(ctypes.get_last_error())
    file_type_pipe = 0x0003
    if kernel32.GetFileType(dup_handle) != file_type_pipe:
        kernel32.CloseHandle(dup_handle)
        raise OSError("Launcher stdin is not a pipe")
    return kernel32, dup_handle


def watch_launcher(shutdown: asyncio.Event) -> bool:
    """Use the launcher-owned pipe's EOF to detect even an uncatchable exit."""
    if os.environ.pop(_LAUNCHER_PIPE, None) != "1":
        return False
    loop = asyncio.get_running_loop()
    fd = sys.stdin.fileno()

    def _signal_shutdown() -> None:
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(shutdown.set)

    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        try:
            kernel32, dup_handle = _open_win32_pipe_handle(fd)
        except OSError:
            _signal_shutdown()
            return True

        def wait_for_eof_win32() -> None:
            buf = ctypes.create_string_buffer(4096)
            avail = wintypes.DWORD(0)
            nread = wintypes.DWORD(0)
            try:
                while kernel32.PeekNamedPipe(dup_handle, None, 0, None, ctypes.byref(avail), None):
                    if avail.value > 0:
                        to_read = min(4096, avail.value)
                        if (
                            not kernel32.ReadFile(
                                dup_handle, buf, to_read, ctypes.byref(nread), None
                            )
                            or nread.value == 0
                        ):
                            break
                        continue
                    time.sleep(0.05)
            finally:
                kernel32.CloseHandle(dup_handle)
                _signal_shutdown()

        try:
            threading.Thread(target=wait_for_eof_win32, daemon=True).start()
        except BaseException:
            kernel32.CloseHandle(dup_handle)
            raise
        return True

    def wait_for_eof() -> None:
        with suppress(OSError):
            while os.read(fd, 4096):
                pass
        _signal_shutdown()

    threading.Thread(target=wait_for_eof, daemon=True).start()
    return True


def terminate(proc: subprocess.Popen, name: str, timeout: float = STOP_TIMEOUT_SECONDS) -> None:
    """Gracefully terminate a browser process, force-kill on timeout."""
    budget = max(0.0, timeout)
    deadline = time.monotonic() + budget
    if proc.poll() is not None:
        try:
            cleanup(proc, deadline=deadline)
        except TypeError:
            cleanup(proc)
        return
    stdin = getattr(proc, "stdin", None)
    try:
        if sys.platform == "win32" and stdin is not None:
            # Close the launcher pipe first so watch_launcher triggers graceful shutdown (WM_CLOSE/Browser.close).
            with suppress(OSError):
                stdin.close()
            try:
                rc = proc.wait(timeout=budget)
                if rc in (0, None):
                    logger.info("Browser %s terminated gracefully via launcher pipe EOF", name)
                else:
                    logger.warning(
                        "Browser %s stopped with forced or non-clean exit (code %s)", name, rc
                    )
                return
            except subprocess.TimeoutExpired:
                logger.warning("Browser %s did not exit after pipe EOF; terminating", name)
        proc.terminate()
        if sys.platform == "win32" and stdin is not None:
            rem = max(0.0, deadline - time.monotonic())
            wait_budget: float = 1 if rem >= 1.0 else rem
        else:
            wait_budget = budget
        try:
            rc = proc.wait(timeout=wait_budget)
            if rc in (0, None):
                logger.info("Browser %s terminated gracefully", name)
            else:
                logger.warning(
                    "Browser %s stopped with forced or non-clean exit (code %s)", name, rc
                )
        except subprocess.TimeoutExpired:
            proc.kill()
            rem = max(0.0, deadline - time.monotonic())
            kill_wait: float = 1 if rem >= 1.0 else max(0.02, rem)
            proc.wait(timeout=kill_wait)
            logger.warning("Browser %s force killed after timeout", name)
    except Exception as e:
        logger.exception("Error terminating browser %s: %s", name, e)
    finally:
        try:
            cleanup(proc, deadline=deadline)
        except TypeError:
            cleanup(proc)


_PENDING_DISPLAY_CLEANUPS: dict[int, threading.Event] = {}
_DEFERRED_DISPLAY_CLEANUPS: dict[int, tuple[int, threading.Event]] = {}
_COMPLETED_DISPLAY_CLEANUPS: dict[int, weakref.ref[Any]] = {}
_PENDING_DISPLAY_LOCK = threading.Lock()


def _make_completed_drop(proc_key: int) -> Callable[[weakref.ref[Any]], None]:
    def _drop(ref: weakref.ref[Any]) -> None:
        if _COMPLETED_DISPLAY_CLEANUPS.get(proc_key) is ref:
            with suppress(KeyError):
                _COMPLETED_DISPLAY_CLEANUPS.pop(proc_key, None)

    return _drop


def _is_display_cleaned_locked(proc: Any) -> bool:
    ref = _COMPLETED_DISPLAY_CLEANUPS.get(id(proc))
    if ref is not None and ref() is proc:
        return True
    try:
        d = object.__getattribute__(proc, "__dict__")
    except AttributeError:
        return False
    return isinstance(d, dict) and d.get("_ronc_display_cleaned") is True


def _mark_display_cleaned_locked(proc: Any) -> None:
    proc_key = id(proc)
    try:
        _COMPLETED_DISPLAY_CLEANUPS[proc_key] = weakref.ref(proc, _make_completed_drop(proc_key))
        return
    except TypeError:
        pass
    try:
        d = object.__getattribute__(proc, "__dict__")
    except AttributeError:
        return
    if isinstance(d, dict):
        d["_ronc_display_cleaned"] = True


def is_display_cleaned(proc: subprocess.Popen) -> bool:
    """Return True iff display cleanup for `proc` has completed."""
    with _PENDING_DISPLAY_LOCK:
        return _is_display_cleaned_locked(proc)


def pending_cleanup_event(proc: subprocess.Popen) -> threading.Event | None:
    """Return an active display-cleanup completion event for `proc`, if still running."""
    with _PENDING_DISPLAY_LOCK:
        return _PENDING_DISPLAY_CLEANUPS.get(id(proc))


def has_deferred_cleanup(proc: subprocess.Popen) -> bool:
    """Return True if display teardown for `proc` was deferred after a thread-start error."""
    with _PENDING_DISPLAY_LOCK:
        return id(proc) in _DEFERRED_DISPLAY_CLEANUPS


def cleanup(proc: subprocess.Popen, *, deadline: float | None = None) -> bool:
    """Release the launcher pipe and any leftover Xvfb after runner exit.

    Shares one per-process completion event across exit-watcher and shutdown
    cleanup paths so duplicate display teardowns never run concurrently. When
    `deadline` is provided, display teardown runs on a daemon thread and is
    awaited only up to that absolute deadline; thread-start failures defer
    teardown while preserving the shared event so existing waiters are woken
    when a subsequent `cleanup()` completes.
    """
    if proc.poll() is None:
        return True
    proc_key = id(proc)
    pid: int | None = None
    with _PENDING_DISPLAY_LOCK:
        if _is_display_cleaned_locked(proc):
            return True
        existing = _PENDING_DISPLAY_CLEANUPS.get(proc_key)
        if existing is not None:
            owner = False
            done = existing
        else:
            deferred = _DEFERRED_DISPLAY_CLEANUPS.pop(proc_key, None)
            if deferred is not None:
                pid, done = deferred
                _PENDING_DISPLAY_CLEANUPS[proc_key] = done
                owner = True
            else:
                pid = getattr(proc, "pid", None)
                owner = True
                done = threading.Event()
                _PENDING_DISPLAY_CLEANUPS[proc_key] = done

    if owner:
        stdin = getattr(proc, "stdin", None)
        if stdin is not None:
            with suppress(OSError):
                stdin.close()
        if pid is None:
            with _PENDING_DISPLAY_LOCK:
                _mark_display_cleaned_locked(proc)
                if _PENDING_DISPLAY_CLEANUPS.get(proc_key) is done:
                    _PENDING_DISPLAY_CLEANUPS.pop(proc_key, None)
            done.set()
            return True

    def _run_display_stop() -> None:
        completed = False
        try:
            display.stop_for_runner(pid)
            completed = True
        finally:
            with _PENDING_DISPLAY_LOCK:
                if completed:
                    _mark_display_cleaned_locked(proc)
                if _PENDING_DISPLAY_CLEANUPS.get(proc_key) is done:
                    _PENDING_DISPLAY_CLEANUPS.pop(proc_key, None)
            done.set()

    if not owner:
        if deadline is None:
            done.wait()
            return True
        done.wait(timeout=max(0.0, deadline - time.monotonic()))
        return done.is_set()
    if deadline is None:
        _run_display_stop()
        return True
    try:
        threading.Thread(target=_run_display_stop, daemon=True).start()
    except RuntimeError:
        with _PENDING_DISPLAY_LOCK:
            if _PENDING_DISPLAY_CLEANUPS.get(proc_key) is done:
                _PENDING_DISPLAY_CLEANUPS.pop(proc_key, None)
            _DEFERRED_DISPLAY_CLEANUPS[proc_key] = (pid, done)
        return False
    done.wait(timeout=max(0.0, deadline - time.monotonic()))
    return done.is_set()


def wait_for_exit(
    proc: subprocess.Popen,
    name: str,
    notify_stopped: Callable[[], None],
) -> bool:
    """Block until the process exits, then fire the callback.

    Returns True when exit was confirmed and cleanup/notify ran, or False if
    proc.wait() raised while the process is still alive.
    """
    try:
        proc.wait()
    except Exception as e:
        logger.exception("Wait error for profile %s: %s", name, e)
    if proc.poll() is None:
        logger.warning(
            "Browser %s is still alive after wait error; retaining session ownership", name
        )
        return False
    # A runner that died on its own (crash, OOM kill) never ran its cleanup.
    cleanup(proc)
    notify_stopped()
    return True
