import inspect
import sys
import threading

# Minimal in-test state + launcher harness (retained after removing Flet src/ui).
import time
from collections.abc import Callable

import pytest

from src.core.logging import get_logger
from src.core.strings import ProfileStoreBusyMessage, get_string, localize_launch_error
from src.interfaces.protocols import IBrowserLauncher, IProfileManager
from src.models.profile import Profile, valid_timestamp
from src.services.browser import launcher as launcher_mod
from src.services.browser.launcher import (
    BrowserLauncher,
    ProfileBusyError,
    create_session_timestamp_hooks,
)

PAGE_SIZE_OPTIONS: tuple[int, ...] = (5, 10, 20, 50, 100, 200)
ITEMS_PER_PAGE = 20
_LOG_FLUSH_INTERVAL = 0.15


def _display_log_line(message: str) -> str:
    if "LAUNCH_FAILED:" in message:
        message = localize_launch_error(message)
    return f"> {message}"


class AppState:
    def __init__(self) -> None:
        self.current_page: int = 1
        self.items_per_page: int = ITEMS_PER_PAGE
        self.search_query: str = ""
        self.include_recovery_search: bool = False
        self.log_collapsed: bool = False

        self._log_lines: list[str] = []
        self._loading_profiles: set[str] = set()
        self._stopping_profiles: set[str] = set()
        # Profiles whose last launch exited before it was ready.
        self.failed: dict[str, str] = {}
        self._loading_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._last_log_ui_update: float = 0.0
        self._log_flush_at: float | None = None
        self._refresh_requested = threading.Event()
        self._last_running_snapshot: set[str] = set()
        self._ui_update_lock = threading.Lock()
        self._selected_profiles: set[str] = set()
        self._selection_lock = threading.Lock()

    def is_loading(self, name: str) -> bool:
        with self._loading_lock:
            return name in self._loading_profiles

    def set_loading(self, name: str, value: bool) -> None:
        with self._loading_lock:
            if value:
                self._loading_profiles.add(name)
            else:
                self._loading_profiles.discard(name)

    def is_stopping(self, name: str) -> bool:
        with self._loading_lock:
            return name in self._stopping_profiles

    def set_stopping(self, name: str, value: bool) -> None:
        with self._loading_lock:
            if value:
                self._stopping_profiles.add(name)
            else:
                self._stopping_profiles.discard(name)

    def schedule_refresh(self) -> None:
        self._refresh_requested.set()

    def consume_refresh(self) -> bool:
        if self._refresh_requested.is_set():
            self._refresh_requested.clear()
            return True
        return False

    def add_log(self, message: str) -> bool:
        force = (
            message == get_string("browser_started")
            or message.startswith(get_string("session_ended", name=""))
            or "LAUNCH_FAILED:" in message
            or "Error" in message
        )
        now = time.monotonic()
        with self._log_lock:
            self._log_lines.append(message)
            if force or now - self._last_log_ui_update >= _LOG_FLUSH_INTERVAL:
                self._log_flush_at = now
                return True
            if self._log_flush_at is None:
                self._log_flush_at = self._last_log_ui_update + _LOG_FLUSH_INTERVAL
        return False

    def flush_log(self) -> str | None:
        with self._log_lock:
            now = time.monotonic()
            if self._log_flush_at is None or now < self._log_flush_at:
                return None
            self._log_flush_at = None
            self._last_log_ui_update = now
            return "\n".join(_display_log_line(message) for message in self._log_lines[-50:])

    def get_all_log_lines(self) -> list[str]:
        with self._log_lock:
            return [_display_log_line(message) for message in self._log_lines]

    def toggle_selection(self, name: str) -> None:
        with self._selection_lock:
            if name in self._selected_profiles:
                self._selected_profiles.discard(name)
            else:
                self._selected_profiles.add(name)

    def is_selected(self, name: str) -> bool:
        with self._selection_lock:
            return name in self._selected_profiles

    def selected_names(self) -> set[str]:
        with self._selection_lock:
            return set(self._selected_profiles)

    def clear_selection(self) -> None:
        with self._selection_lock:
            self._selected_profiles.clear()

    def select_all(self, names: list[str]) -> None:
        with self._selection_lock:
            self._selected_profiles.update(names)


logger = get_logger("test.launcher.harness")


def effective_idle_timestamp(profile: Profile) -> tuple[float | None, str]:
    """Return (timestamp, tooltip_key) preferring the latest stop time over launch time."""
    stopped_ts = valid_timestamp(getattr(profile, "last_stopped_at", None))
    launched_ts = valid_timestamp(getattr(profile, "last_launched_at", None))
    if stopped_ts is not None and (launched_ts is None or stopped_ts >= launched_ts):
        return stopped_ts, "last_stopped_tooltip"
    return launched_ts, "last_launched_tooltip"


def _supports_control_param(bl: IBrowserLauncher) -> bool:
    start_fn = getattr(bl, "start_thread", None)
    if not callable(start_fn):
        return False
    try:
        sig = inspect.signature(start_fn)
    except (TypeError, ValueError):
        return False
    return "control" in sig.parameters or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def launch_or_stop(
    name: str,
    pm: IProfileManager,
    bl: IBrowserLauncher,
    state: AppState,
    log: Callable[[str], None],
) -> None:
    profile = pm.profiles.get(name)
    if not profile or state.is_stopping(name):
        return

    if bl.is_running(name):
        state.set_stopping(name, True)

        def do_stop() -> None:
            try:
                bl.stop_profile(name)
            finally:
                state.failed.pop(name, None)
                state.set_loading(name, False)
                state.set_stopping(name, False)
                state.schedule_refresh()

        try:
            log(get_string("stopping_profile", name=name))
            state.schedule_refresh()
            threading.Thread(target=do_stop, daemon=True).start()
        except Exception:
            state.set_stopping(name, False)
            state.schedule_refresh()
            raise
        return

    try:
        on_session_ready, record_launch_ready, record_session_stop = create_session_timestamp_hooks(
            pm, bl, name, log=logger
        )
    except Exception as exc:
        logger.warning("Failed to prepare launch hooks for %s: %s", name, exc)
        state.failed[name] = str(exc) or get_string("stamp_failed")
        log(get_string("error_starting", error=exc))
        state.schedule_refresh()
        return

    state.set_loading(name, True)
    state.failed.pop(name, None)
    log(get_string("launching_profile", name=name))
    state.schedule_refresh()
    ready = threading.Event()

    def _on_ready() -> None:
        ready.set()
        state.failed.pop(name, None)
        state.set_loading(name, False)
        record_launch_ready()
        state.schedule_refresh()

    def _on_stop() -> None:
        if not ready.is_set() and not state.is_stopping(name):
            state.failed.setdefault(name, get_string("stamp_failed"))
        state.set_loading(name, False)
        state.schedule_refresh()

    def _launch_log(message: str) -> None:
        if "LAUNCH_FAILED:" in message and not state.is_stopping(name):
            reason = (
                ProfileStoreBusyMessage()
                if isinstance(message, ProfileStoreBusyMessage)
                else message.split("LAUNCH_FAILED:", 1)[1].strip()
            )
            state.failed[name] = reason or get_string("stamp_failed")
        log(message)

    try:
        start_kwargs: dict[str, object] = {
            "on_ready": _on_ready,
            "on_stop": _on_stop,
            "on_session_ready": on_session_ready,
            "on_session_stop": record_session_stop,
        }
        if _supports_control_param(bl):
            start_kwargs["control"] = False
        started = bl.start_thread(
            profile,
            _launch_log,
            None,
            **start_kwargs,
        )
    except ProfileBusyError:
        state.set_loading(name, False)
        log(get_string("profile_busy", name=name))
        state.schedule_refresh()
        return
    if not started:
        # Launched elsewhere (API, MCP) since the check above; none of the
        # callbacks will fire for this click.
        state.set_loading(name, False)
        state.schedule_refresh()


class FakeProc:
    def poll(self):
        return None


@pytest.mark.parametrize(
    "blocked_log",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="chmod cannot make a directory unwritable"
            ),
        ),
    ],
)
@pytest.mark.parametrize("error_type", ["EngineError", "RuntimeError"])
def test_chrome_traceback_stays_in_file_not_launcher_callback(
    monkeypatch, tmp_path, error_type, blocked_log
):
    from src.services.browser import process

    monkeypatch.chdir(tmp_path)
    if blocked_log:
        (tmp_path / "logs").mkdir()
        (tmp_path / "logs").chmod(0o500)
    monkeypatch.setenv("FOXPROFILE_LOG_DIR", str(tmp_path / "logs"))
    script = f"""
import sys
from chrome_engine import runner
from chrome_engine.engine import EngineError

class Engine:
    def __init__(self, *args, **kwargs):
        pass
    async def start(self):
        raise {error_type}("fixture launch failure")
    async def stop(self):
        pass

runner.ChromeEngine = Engine
runner._read_profile_extra = lambda _: {{}}
async def installed():
    pass
runner.ensure_installed = installed
runner._async_main = lambda _: runner.run_browser("shop-01", "None", "windows")
sys.argv = ["runner", "shop-01", "None", "windows"]
sys.exit(runner.main())
"""
    monkeypatch.setattr(process, "runner_command", lambda _: [sys.executable, "-c", script])
    proc = process.spawn_browser(Profile("shop-01", engine="chrome"))
    messages = []
    launcher = BrowserLauncher()
    result = launcher_mod._LaunchResult()
    try:
        launcher._monitor_process(proc, "shop-01", messages.append, None, lambda: None, result)
    finally:
        process.terminate(proc, "shop-01")
    assert result.error == (
        "fixture launch failure"
        if error_type == "EngineError"
        else "RuntimeError: fixture launch failure"
    )
    assert any("LAUNCH_FAILED:" in message for message in messages)
    assert not any("Traceback" in message or 'File "' in message for message in messages), messages
    logs = list((tmp_path / "logs").glob("foxprofile_*.log"))
    if blocked_log:
        assert logs == []
        return
    assert len(logs) == 1
    text = logs[0].read_text(encoding="utf-8")
    assert "Chrome launch failed\nTraceback (most recent call last):" in text
    assert f"{error_type}: fixture launch failure" in text


def test_chrome_unwritable_log_does_not_block_launch(monkeypatch, tmp_path):
    from src.services.browser import process

    monkeypatch.chdir(tmp_path)
    log_dir = tmp_path / "logs"
    log_dir.mkdir(mode=0o500)
    monkeypatch.setenv("FOXPROFILE_LOG_DIR", str(log_dir))
    script = """
import sys
from chrome_engine import runner
async def ready(_):
    print("BROWSER_STARTED", flush=True)
    return 0
runner._async_main = ready
sys.argv = ["runner", "shop-01", "None", "linux"]
sys.exit(runner.main())
"""
    monkeypatch.setattr(process, "runner_command", lambda _: [sys.executable, "-c", script])
    proc = process.spawn_browser(Profile("shop-01", engine="chrome"))
    output, _ = proc.communicate(timeout=20)
    assert proc.returncode == 0, output
    assert output == "BROWSER_STARTED\n"


def test_store_busy_failure_uses_current_language_after_spawn(monkeypatch):
    from src.core import strings
    from src.services.browser import process

    monkeypatch.setattr(strings, "_ACTIVE", strings.STRINGS["en"])
    script = (
        "import asyncio;"
        "from chrome_engine import runner;"
        "from src.services.browser import lease;"
        "lease.store_lease = lambda *a, **kw: (_ for _ in ()).throw(lease.StoreLeaseTimeout());"
        "raise SystemExit(asyncio.run(runner._async_main(['qa', 'None', 'macos'])))"
    )
    monkeypatch.setattr(process, "runner_command", lambda _: [sys.executable, "-c", script])
    proc = process.spawn_browser(Profile("qa", engine="chrome"))
    strings.set_language("vi")
    launcher = BrowserLauncher()
    messages = []
    result = launcher_mod._LaunchResult()
    try:
        launcher._monitor_process(proc, "qa", messages.append, None, lambda: None, result)
    finally:
        process.terminate(proc, "qa")
    assert result.error == "Kho profile đang bận. Hãy thử lại sau giây lát."
    assert messages[-1] == f"[qa] LAUNCH_FAILED: {result.error}"
    state = AppState()
    assert state.add_log(messages[-1])
    launcher._launch_results["qa"] = result
    strings.set_language("en")
    assert launcher.wait_for_launch("qa", 0) == (
        False,
        "The profile store is busy. Try again in a moment.",
    )
    assert strings.localize_launch_error(messages[-1]) == (
        "[qa] LAUNCH_FAILED: The profile store is busy. Try again in a moment."
    )
    assert (
        state.flush_log()
        == "> [qa] LAUNCH_FAILED: The profile store is busy. Try again in a moment."
    )


@pytest.fixture
def bl(monkeypatch):
    spawned = []

    def spawn(profile):
        spawned.append(profile.name)
        return FakeProc()

    monkeypatch.setattr(launcher_mod, "spawn_browser", spawn)
    monkeypatch.setattr(launcher_mod, "wait_for_exit", lambda *a: None)
    b = BrowserLauncher()
    monkeypatch.setattr(b, "_monitor_process", lambda *a: None)
    b.spawned = spawned
    yield b
    # Fake processes must not reach terminate() at interpreter exit.
    b._active_sessions.clear()


def test_second_launch_returns_false_without_callbacks(bl):
    calls = []
    assert bl.start_thread(Profile(name="p"), lambda m: None) is True
    started = bl.start_thread(
        Profile(name="p"),
        lambda m: None,
        on_start=lambda: calls.append("start"),
        on_stop=lambda: calls.append("stop"),
    )
    assert started is False
    assert calls == []
    assert bl.spawned == ["p"]


def test_concurrent_launches_spawn_one_browser(bl, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def slow_spawn(profile):
        entered.set()
        release.wait(5)
        bl.spawned.append(profile.name)
        return FakeProc()

    monkeypatch.setattr(launcher_mod, "spawn_browser", slow_spawn)
    first = threading.Thread(target=bl.start_thread, args=(Profile(name="p"), lambda m: None))
    first.start()
    assert entered.wait(5)
    try:
        with pytest.raises(ProfileBusyError):
            bl.start_thread(Profile(name="p"), lambda m: None)
    finally:
        release.set()
        first.join(5)
    assert bl.spawned == ["p"]
    assert bl.is_running("p")


def test_failed_spawn_releases_the_profile(bl, monkeypatch):
    def broken(profile):
        raise OSError("no runner")

    monkeypatch.setattr(launcher_mod, "spawn_browser", broken)
    stopped = []
    assert bl.start_thread(Profile(name="p"), lambda m: None, on_stop=lambda: stopped.append(1))
    assert stopped == [1]
    with bl.exclusive("p"):
        pass


class _Profiles:
    def __init__(self, *names):
        self.profiles = {n: Profile(name=n) for n in names}


def test_ui_keeps_launch_failure_and_clears_on_success():
    from types import SimpleNamespace

    state = AppState()
    logs = []

    def start(profile, log, _, on_ready, on_stop, **_kwargs):
        log("[demo] LAUNCH_FAILED: Could not start browser")
        on_stop()
        return True

    browser = SimpleNamespace(is_running=lambda _: False, start_thread=start)
    launch_or_stop("demo", _Profiles("demo"), browser, state, logs.append)
    assert state.failed["demo"] == "Could not start browser"
    assert logs == [
        get_string("launching_profile", name="demo"),
        "[demo] LAUNCH_FAILED: Could not start browser",
    ]

    def ready(profile, log, _, on_ready, on_stop, **_kwargs):
        assert "demo" not in state.failed
        on_ready()
        on_stop()
        return True

    browser.start_thread = ready
    launch_or_stop("demo", _Profiles("demo"), browser, state, logs.append)
    assert "demo" not in state.failed


def test_ui_failure_without_protocol_has_fallback():
    from types import SimpleNamespace

    state = AppState()

    def start(profile, log, _, on_ready, on_stop, **_kwargs):
        on_stop()
        return True

    browser = SimpleNamespace(is_running=lambda _: False, start_thread=start)
    launch_or_stop("demo", _Profiles("demo"), browser, state, lambda _: None)
    assert state.failed["demo"] == get_string("stamp_failed")


def test_ui_click_does_not_stay_loading_when_launched_elsewhere(bl, monkeypatch):
    state = AppState()
    # The API launched the profile between the UI's is_running check and its
    # start_thread call.
    monkeypatch.setattr(bl, "is_running", lambda name: False)
    bl.start_thread(Profile(name="p"), lambda m: None)

    launch_or_stop("p", _Profiles("p"), bl, state, lambda m: None)

    assert not state.is_loading("p")
    assert "p" not in state.failed
    assert bl.spawned == ["p"]


def test_a_raising_callback_does_not_leave_the_profile_busy(bl):
    def boom():
        raise RuntimeError("UI gone")

    with pytest.raises(RuntimeError):
        bl.start_thread(Profile(name="p"), lambda m: None, on_start=boom)
    with bl.exclusive("p"):
        pass
    assert bl.spawned == []


def test_an_old_session_ending_keeps_the_newer_launch(bl, monkeypatch):
    exits = []
    monkeypatch.setattr(
        launcher_mod, "wait_for_exit", lambda proc, name, notify: exits.append(notify)
    )
    bl.start_thread(Profile(name="p"), lambda m: None)
    # The first browser is gone but its exit callback has not run yet.
    bl._active_sessions.clear()
    bl._stop_notifiers.clear()
    bl.start_thread(Profile(name="p"), lambda m: None)

    exits[0]()

    assert bl.is_running("p")
    assert bl.spawned == ["p", "p"]


@pytest.mark.parametrize("stop", ["stop_profile", "shutdown_all"])
def test_stop_before_ready_answers_the_waiting_launch(monkeypatch, stop):
    from src.services.browser import process

    silent = [sys.executable, "-c", "import time; time.sleep(60)"]
    monkeypatch.setattr(process, "runner_command", lambda _: silent)
    launcher = BrowserLauncher()
    assert launcher.start_thread(Profile(name="p"), lambda m: None)

    if stop == "stop_profile":
        assert launcher.stop_profile("p", timeout=2)
    else:
        launcher.shutdown_all()

    # Used to stay unsettled: the API held the request for the whole launch timeout.
    assert launcher.wait_for_launch("p", 0.5) == (False, "Browser was stopped before it was ready")


def test_stop_profile_while_ready_publishing_does_not_override_success(monkeypatch):
    from src.services.browser import process

    ready_child = [
        sys.executable,
        "-c",
        "import time; print('BROWSER_STARTED', flush=True); time.sleep(60)",
    ]
    monkeypatch.setattr(process, "runner_command", lambda _: ready_child)
    launcher = BrowserLauncher()
    ready_entered = threading.Event()
    release_ready = threading.Event()

    def gated_ready(*_args):
        ready_entered.set()
        assert release_ready.wait(5)

    assert launcher.start_thread(Profile(name="p"), lambda m: None, on_session_ready=gated_ready)
    assert ready_entered.wait(5)

    stop_done: list[bool] = []
    stopper = threading.Thread(
        target=lambda: stop_done.append(launcher.stop_profile("p", timeout=2)),
        daemon=True,
    )
    try:
        stopper.start()
        stopper.join(timeout=0.2)
        assert stopper.is_alive(), (
            "stop_profile bypassed notify_lock while ready publish was active"
        )
    finally:
        release_ready.set()
        stopper.join(timeout=5)

    assert stop_done == [True]
    assert launcher.wait_for_launch("p", 1.0) == (True, None)


def test_control_never_goes_through_an_environment_proxy(monkeypatch):
    import http.server
    import json

    proxied = []

    class Control(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps({"result": {"ok": True}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    class Proxy(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            proxied.append(self.path)
            self.send_response(502)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    servers = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), h) for h in (Control, Proxy)]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    control, proxy = servers
    for key in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(key, f"http://127.0.0.1:{proxy.server_address[1]}")
    for key in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(key, raising=False)
    launcher = BrowserLauncher()
    launcher._active_sessions["p"] = FakeProc()
    launcher._controls["p"] = (control.server_address[1], "token")
    try:
        assert launcher.control("p", "tabs", timeout=5) == {"ok": True}
        assert proxied == []
    finally:
        launcher._active_sessions.clear()
        for server in servers:
            server.shutdown()
            server.server_close()


def test_api_launch_answers_409_when_the_browser_appeared_meanwhile(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.core.container import Container

    monkeypatch.chdir(tmp_path)
    container = Container()
    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    assert client.post("/api/v1/profiles", json={"name": "p"}).status_code in (200, 201)
    monkeypatch.setattr(container.browser_launcher, "is_running", lambda name: False)
    monkeypatch.setattr(container.browser_launcher, "start_thread", lambda *a, **k: False)

    r = client.post("/api/v1/browser/p/launch")

    assert r.status_code == 409
    assert r.json()["detail"] == "Browser already running"


@pytest.mark.skipif(sys.platform == "win32", reason="Fake runner stops via a POSIX SIGTERM handler")
def test_session_scoped_stop_handles_shutdown_all_pre_ready_and_stale_stop_race(
    tmp_path, monkeypatch
):
    import time

    from src.api.routes import browser as browser_routes
    from src.services.browser import process
    from src.services.profile import manager as pm_mod

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    assert pm.add_profile("RaceProf", "", "macos", engine="chrome")
    assert pm.add_profile("PreReady", "", "macos", engine="chrome")

    ready_child = (
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "print('BROWSER_STARTED', flush=True)\n"
        "while True:\n"
        "    time.sleep(0.05)\n"
    )
    pre_ready_child = (
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "while True:\n"
        "    time.sleep(0.05)\n"
    )
    monkeypatch.setattr(
        process,
        "runner_command",
        lambda p: [
            sys.executable,
            "-c",
            pre_ready_child if p.name == "PreReady" else ready_child,
        ],
    )

    bl = BrowserLauncher()
    bus = type("Bus", (), {"emit": staticmethod(lambda: None)})()
    state = AppState()

    try:
        # 1. Pre-ready stop/shutdown does not record last_stopped_at.
        launch_or_stop("PreReady", pm, bl, state, lambda _: None)
        deadline = time.monotonic() + 5
        while not bl.is_running("PreReady") and time.monotonic() < deadline:
            time.sleep(0.01)
        assert bl.is_running("PreReady")
        bl.shutdown_all()
        reloaded0 = pm_mod.ProfileManager()
        assert reloaded0.profiles["PreReady"].last_stopped_at is None

        # 2. Ready -> shutdown_all persists last_stopped_at >= last_launched_at.
        r = browser_routes.launch_browser(
            "RaceProf",
            type("Resp", (), {"status_code": 200})(),
            wait=True,
            pm=pm,
            bl=bl,
            bus=bus,
        )
        assert r.success is True
        bl.shutdown_all()
        reloaded1 = pm_mod.ProfileManager()
        prof1 = reloaded1.profiles["RaceProf"]
        assert prof1.last_launched_at is not None
        assert prof1.last_stopped_at is not None
        assert prof1.last_stopped_at >= prof1.last_launched_at
        assert effective_idle_timestamp(prof1)[1] == "last_stopped_tooltip"

        # 3. Gate Stop A after child A exits -> Launch & Ready B -> release Stop A.
        pm2 = pm_mod.ProfileManager()
        r_a = browser_routes.launch_browser(
            "RaceProf",
            type("Resp", (), {"status_code": 200})(),
            wait=True,
            pm=pm2,
            bl=bl,
            bus=bus,
        )
        assert r_a.success is True
        deadline = time.monotonic() + 2
        while pm2.profiles["RaceProf"].last_launched_at is None and time.monotonic() < deadline:
            time.sleep(0.01)
        launched_a = pm2.profiles["RaceProf"].last_launched_at
        assert launched_a is not None

        orig_terminate = launcher_mod.terminate
        stop_a_entered = threading.Event()
        release_stop_a = threading.Event()
        gate_once = True

        def gated_terminate(proc, name, timeout=8):
            nonlocal gate_once
            orig_terminate(proc, name, timeout)
            if gate_once and name == "RaceProf":
                gate_once = False
                stop_a_entered.set()
                release_stop_a.wait(5)

        monkeypatch.setattr(launcher_mod, "terminate", gated_terminate)
        stop_thread = threading.Thread(
            target=browser_routes.stop_browser,
            args=("RaceProf",),
            kwargs={"pm": pm2, "bl": bl, "bus": bus},
            daemon=True,
        )
        stop_thread.start()
        assert stop_a_entered.wait(5)

        time.sleep(0.02)
        r_b = browser_routes.launch_browser(
            "RaceProf",
            type("Resp", (), {"status_code": 200})(),
            wait=True,
            pm=pm2,
            bl=bl,
            bus=bus,
        )
        assert r_b.success is True
        deadline = time.monotonic() + 2
        while (
            pm2.profiles["RaceProf"].last_launched_at in (None, launched_a)
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        launched_b = pm2.profiles["RaceProf"].last_launched_at
        assert launched_b is not None and launched_b > launched_a

        release_stop_a.set()
        stop_thread.join(timeout=5)

        reloaded2 = pm_mod.ProfileManager()
        prof2 = reloaded2.profiles["RaceProf"]
        assert bl.is_running("RaceProf")
        assert prof2.last_launched_at == launched_b
        assert prof2.last_stopped_at is None or prof2.last_stopped_at < launched_b
        assert effective_idle_timestamp(prof2) == (launched_b, "last_launched_tooltip")
    finally:
        bl.shutdown_all()


def test_exit_during_on_ready_keeps_http_200_and_persists_stop_timestamp(tmp_path, monkeypatch):
    import time

    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.core.container import Container
    from src.services.browser import process
    from src.services.profile import manager as pm_mod

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))

    container = Container()
    pm = container.profile_manager
    bl = container.browser_launcher
    assert pm.add_profile("GateReady", "", "macos", engine="chrome")
    assert pm.add_profile("EarlyFail", "", "macos", engine="chrome")

    exit_flag = tmp_path / "allow_exit"
    ready_then_exit_child = (
        "import pathlib, time\n"
        "print('BROWSER_STARTED', flush=True)\n"
        f"flag = pathlib.Path({str(exit_flag)!r})\n"
        "while not flag.exists():\n"
        "    time.sleep(0.01)\n"
    )
    early_fail_child = "import sys; sys.exit(1)\n"
    monkeypatch.setattr(
        process,
        "runner_command",
        lambda p: [
            sys.executable,
            "-c",
            early_fail_child if p.name == "EarlyFail" else ready_then_exit_child,
        ],
    )

    entered_ready_gate = threading.Event()
    release_ready_gate = threading.Event()
    orig_record_launch = pm.record_launch

    def gated_record_launch(name, timestamp=None, **kwargs):
        ok = orig_record_launch(name, timestamp=timestamp, **kwargs)
        if name == "GateReady":
            entered_ready_gate.set()
            release_ready_gate.wait(5)
        return ok

    monkeypatch.setattr(pm, "record_launch", gated_record_launch)

    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    launch_result: list[object] = []

    def call_launch():
        launch_result.append(client.post("/api/v1/browser/GateReady/launch"))

    try:
        t = threading.Thread(target=call_launch, daemon=True)
        t.start()
        assert entered_ready_gate.wait(5)

        # Let the child exit naturally while record_launch is still paused after JSON write.
        exit_flag.write_text("go", encoding="utf-8")
        deadline = time.monotonic() + 5
        while bl.is_running("GateReady") and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not bl.is_running("GateReady")

        release_ready_gate.set()
        t.join(timeout=5)
        assert len(launch_result) == 1
        assert launch_result[0].status_code == 200
        assert launch_result[0].json()["success"] is True

        deadline = time.monotonic() + 5
        while (
            pm_mod.ProfileManager().profiles["GateReady"].last_stopped_at is None
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)

        reloaded = pm_mod.ProfileManager().profiles["GateReady"]
        assert reloaded.last_launched_at is not None
        assert reloaded.last_stopped_at is not None
        assert reloaded.last_stopped_at >= reloaded.last_launched_at
        assert effective_idle_timestamp(reloaded)[1] == "last_stopped_tooltip"

        # Real early-fail before BROWSER_STARTED still returns 502 and records no stop.
        r_fail = client.post("/api/v1/browser/EarlyFail/launch")
        assert r_fail.status_code == 502
        assert r_fail.json()["success"] is False
        assert pm_mod.ProfileManager().profiles["EarlyFail"].last_stopped_at is None
    finally:
        release_ready_gate.set()
        bl.shutdown_all()


@pytest.mark.skipif(sys.platform == "win32", reason="Fake runner stops via a POSIX SIGTERM handler")
def test_failed_relaunch_does_not_cancel_valid_stop_of_previous_session(tmp_path, monkeypatch):
    import time

    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.core.container import Container
    from src.services.browser import process
    from src.services.profile import manager as pm_mod

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))

    container = Container()
    pm = container.profile_manager
    bl = container.browser_launcher
    assert pm.add_profile("FailB", "", "macos", engine="chrome")

    ready_child = (
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "print('BROWSER_STARTED', flush=True)\n"
        "while True:\n"
        "    time.sleep(0.05)\n"
    )
    monkeypatch.setattr(process, "runner_command", lambda _p: [sys.executable, "-c", ready_child])

    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    orig_terminate = launcher_mod.terminate
    orig_spawn = launcher_mod.spawn_browser

    try:
        r_a = client.post("/api/v1/browser/FailB/launch")
        assert r_a.status_code == 200
        deadline = time.monotonic() + 2
        while pm.profiles["FailB"].last_launched_at is None and time.monotonic() < deadline:
            time.sleep(0.01)
        launched_a = pm.profiles["FailB"].last_launched_at
        assert launched_a is not None

        stop_entered = threading.Event()
        release_stop = threading.Event()

        def gated_terminate(proc, name, timeout=8):
            orig_terminate(proc, name, timeout)
            if name == "FailB":
                stop_entered.set()
                release_stop.wait(5)

        monkeypatch.setattr(launcher_mod, "terminate", gated_terminate)
        stop_responses: list[object] = []
        stop_thread = threading.Thread(
            target=lambda: stop_responses.append(client.post("/api/v1/browser/FailB/stop")),
            daemon=True,
        )
        stop_thread.start()
        assert stop_entered.wait(5)

        def fail_spawn(*_a, **_kw):
            raise OSError("synthetic spawn failure")

        monkeypatch.setattr(launcher_mod, "spawn_browser", fail_spawn)
        r_b = client.post("/api/v1/browser/FailB/launch")
        assert r_b.status_code == 502
        assert r_b.json()["success"] is False

        release_stop.set()
        stop_thread.join(timeout=5)
        assert len(stop_responses) == 1
        assert stop_responses[0].status_code == 200

        reloaded = pm_mod.ProfileManager().profiles["FailB"]
        assert not bl.is_running("FailB")
        assert reloaded.last_launched_at == launched_a
        assert reloaded.last_stopped_at is not None
        assert reloaded.last_stopped_at >= launched_a
        assert effective_idle_timestamp(reloaded)[1] == "last_stopped_tooltip"
    finally:
        monkeypatch.setattr(launcher_mod, "spawn_browser", orig_spawn)
        monkeypatch.setattr(launcher_mod, "terminate", orig_terminate)
        bl.shutdown_all()


@pytest.mark.skipif(sys.platform == "win32", reason="Fake runner stops via a POSIX SIGTERM handler")
@pytest.mark.parametrize("engine", ["chrome", "camoufox"])
def test_relaunch_failing_inside_runner_lease_keeps_previous_stop(tmp_path, monkeypatch, engine):
    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.core.container import Container
    from src.services.browser import process
    from src.services.browser.lease import read_lease_owner
    from src.services.profile import manager as pm_mod

    profile = "FailedRelaunch"
    data_dir = tmp_path / "data"
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(data_dir))
    monkeypatch.setenv("FOXPROFILE_DATA_DIR", str(data_dir))
    monkeypatch.setenv("FOXPROFILE_IGNORE_DOTENV", "1")
    container = Container()
    pm = container.profile_manager
    bl = container.browser_launcher
    assert pm.add_profile(profile, "", "macos", engine=engine)

    ready_child = (
        "import sys, time\n"
        "from src.services.browser.lease import profile_lease\n"
        "with profile_lease(sys.argv[1]):\n"
        "    print('BROWSER_STARTED', flush=True)\n"
        "    while True:\n"
        "        time.sleep(0.05)\n"
    )
    module = "chrome_engine.runner" if engine == "chrome" else "src.services.browser.runner"
    failed_child = (
        "import runpy, sys\n"
        "from src.services.browser import cores\n"
        "def fail_binding(*args, **kwargs):\n"
        "    raise ValueError('intentional launch binding failure')\n"
        "cores.launch_binding = fail_binding\n"
        "module = sys.argv.pop(1)\n"
        "runpy.run_module(module, run_name='__main__')\n"
    )
    monkeypatch.setattr(
        process,
        "runner_command",
        lambda _: [sys.executable, "-c", ready_child, str(data_dir / profile)],
    )

    stop_entered = threading.Event()
    release_stop = threading.Event()
    stopped: list[float] = []
    record_stop = pm.record_stop

    def gated_record_stop(name, timestamp=None, **kwargs):
        stopped.append(timestamp)
        stop_entered.set()
        assert release_stop.wait(15)
        return record_stop(name, timestamp=timestamp, **kwargs)

    monkeypatch.setattr(pm, "record_stop", gated_record_stop)
    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    route = f"/api/v1/browser/{profile}"
    try:
        assert client.post(f"{route}/launch").status_code == 200
        owner_a = read_lease_owner(data_dir / profile)
        assert owner_a is not None
        stop_thread = threading.Thread(target=client.post, args=(f"{route}/stop",), daemon=True)
        stop_thread.start()
        assert stop_entered.wait(5)

        monkeypatch.setattr(
            process,
            "runner_command",
            lambda _: [sys.executable, "-c", failed_child, module, profile, "None", "macos"],
        )
        response = client.post(f"{route}/launch")
        assert response.status_code == 502
        assert "intentional launch binding failure" in response.json()["message"]

        release_stop.set()
        stop_thread.join(5)
        assert not stop_thread.is_alive()
        assert pm_mod.ProfileManager().profiles[profile].last_stopped_at == stopped[0]
        assert read_lease_owner(data_dir / profile) == owner_a
    finally:
        release_stop.set()
        bl.shutdown_all()


def test_late_ready_from_dead_session_cannot_reclaim_ownership_from_newer_session(
    tmp_path, monkeypatch
):
    import time

    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.api.routes import browser as browser_routes
    from src.core.container import Container
    from src.services.browser import process
    from src.services.profile import manager as pm_mod

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))

    container = Container()
    pm = container.profile_manager
    bl = container.browser_launcher
    assert pm.add_profile("LateReady", "", "macos", engine="chrome")

    exit_a_flag = tmp_path / "exit_a"
    a_flushed_flag = tmp_path / "a_flushed"
    child_a = (
        "import pathlib, time\n"
        "print('HOLD_LOG', flush=True)\n"
        "print('BROWSER_STARTED', flush=True)\n"
        f"pathlib.Path({str(a_flushed_flag)!r}).write_text('1', encoding='utf-8')\n"
        f"flag = pathlib.Path({str(exit_a_flag)!r})\n"
        "while not flag.exists():\n"
        "    time.sleep(0.01)\n"
    )
    child_b = (
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "print('BROWSER_STARTED', flush=True)\n"
        "while True:\n"
        "    time.sleep(0.05)\n"
    )
    spawn_idx = 0

    def _runner_cmd(_p):
        nonlocal spawn_idx
        spawn_idx += 1
        return [sys.executable, "-c", child_a if spawn_idx == 1 else child_b]

    monkeypatch.setattr(process, "runner_command", _runner_cmd)

    hold_entered = threading.Event()
    release_hold = threading.Event()
    orig_api_log = browser_routes._api_log

    def gated_api_log(msg: str) -> None:
        if "HOLD_LOG" in msg:
            hold_entered.set()
            release_hold.wait(5)
        orig_api_log(msg)

    monkeypatch.setattr(browser_routes, "_api_log", gated_api_log)

    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    launch_a_results: list[object] = []

    try:
        t_a = threading.Thread(
            target=lambda: launch_a_results.append(client.post("/api/v1/browser/LateReady/launch")),
            daemon=True,
        )
        t_a.start()
        assert hold_entered.wait(5)
        deadline = time.monotonic() + 2
        while not a_flushed_flag.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert a_flushed_flag.exists()

        # Kill child A before monitor A ever reads its buffered BROWSER_STARTED line.
        exit_a_flag.write_text("go", encoding="utf-8")
        t_a.join(timeout=5)
        assert len(launch_a_results) == 1
        assert launch_a_results[0].status_code == 502
        assert not bl.is_running("LateReady")

        # Launch healthy session B -> becomes ready owner #2.
        r_b = client.post("/api/v1/browser/LateReady/launch")
        assert r_b.status_code == 200
        deadline = time.monotonic() + 2
        while pm.profiles["LateReady"].last_launched_at is None and time.monotonic() < deadline:
            time.sleep(0.01)
        launched_b = pm.profiles["LateReady"].last_launched_at
        assert launched_b is not None
        owner_before = bl._latest_ready_session_id.get("LateReady")
        assert owner_before == 2

        # Unblock monitor A so it reads dead A's buffered BROWSER_STARTED line.
        release_hold.set()
        time.sleep(0.1)
        assert pm.record_launch("LateReady", timestamp=launched_b - 5.0) is False
        assert bl._latest_ready_session_id.get("LateReady") == owner_before
        assert bl.is_running("LateReady")

        # Stopping B must persist B's stop timestamp cleanly.
        r_stop = client.post("/api/v1/browser/LateReady/stop")
        assert r_stop.status_code == 200

        reloaded = pm_mod.ProfileManager().profiles["LateReady"]
        assert reloaded.last_launched_at == launched_b
        assert reloaded.last_stopped_at is not None
        assert reloaded.last_stopped_at >= launched_b
        assert effective_idle_timestamp(reloaded) == (
            reloaded.last_stopped_at,
            "last_stopped_tooltip",
        )
    finally:
        release_hold.set()
        bl.shutdown_all()


@pytest.mark.skipif(sys.platform == "win32", reason="os.kill(pid, 0) liveness probe is POSIX-only")
def test_clean_process_exit_atexit_persists_stop_when_on_ready_is_slow(tmp_path):
    import os
    import subprocess

    from src.services.profile import manager as pm_mod

    profiles_file = tmp_path / "profiles.json"
    data_dir = tmp_path / "data"
    pid_file = tmp_path / "child.pid"

    script = f"""
import atexit, os, sys, time
from fastapi.testclient import TestClient
from src.api.app import create_app
from src.core.container import Container
from src.services.browser import process
from src.services.profile import manager as pm_mod

pm_mod.PROFILES_FILE = {str(profiles_file)!r}
pm_mod.DATA_DIR = {str(data_dir)!r}

atexit.register(lambda: print(f"ATEXIT_DONE {{time.monotonic():.4f}}", flush=True))

container = Container()
pm = container.profile_manager
assert pm.add_profile("ExitSlow", "", "macos", engine="chrome")

child_code = (
    "import os, pathlib, signal, sys, time\\n"
    "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\\n"
    f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\\n"
    "print('BROWSER_STARTED', flush=True)\\n"
    "while True:\\n"
    "    time.sleep(0.05)\\n"
)
process.runner_command = lambda _p: [sys.executable, "-c", child_code]

orig_record_launch = pm.record_launch
def slow_record_launch(name, timestamp=None, **kwargs):
    ok = orig_record_launch(name, timestamp=timestamp, **kwargs)
    if name == "ExitSlow":
        time.sleep(2.4)
    return ok

pm.record_launch = slow_record_launch

client = TestClient(create_app(container), base_url="http://127.0.0.1")
resp = client.post("/api/v1/browser/ExitSlow/launch")
assert resp.status_code == 200, resp.text
deadline = time.monotonic() + 2
while pm.profiles["ExitSlow"].last_launched_at is None and time.monotonic() < deadline:
    time.sleep(0.01)
assert pm.profiles["ExitSlow"].last_launched_at is not None
print(f"ATEXIT_BEGIN {{time.monotonic():.4f}}", flush=True)
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    begin_line = next(ln for ln in proc.stdout.splitlines() if ln.startswith("ATEXIT_BEGIN "))
    done_line = next(ln for ln in proc.stdout.splitlines() if ln.startswith("ATEXIT_DONE "))
    atexit_elapsed = float(done_line.split()[1]) - float(begin_line.split()[1])
    assert atexit_elapsed < 1.8, f"atexit waited on slow daemon on_ready ({atexit_elapsed:.3f}s)"

    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)

    old_file, old_data = pm_mod.PROFILES_FILE, pm_mod.DATA_DIR
    try:
        pm_mod.PROFILES_FILE = str(profiles_file)
        pm_mod.DATA_DIR = str(data_dir)
        reloaded = pm_mod.ProfileManager().profiles["ExitSlow"]
    finally:
        pm_mod.PROFILES_FILE = old_file
        pm_mod.DATA_DIR = old_data

    assert reloaded.last_launched_at is not None
    assert reloaded.last_stopped_at is not None
    assert reloaded.last_stopped_at >= reloaded.last_launched_at
    assert effective_idle_timestamp(reloaded)[1] == "last_stopped_tooltip"


@pytest.mark.skipif(sys.platform == "win32", reason="os.kill(pid, 0) liveness probe is POSIX-only")
def test_ready_publish_and_exit_race_never_returns_502_after_owner_bound(tmp_path, monkeypatch):
    import os
    import time

    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.core.container import Container
    from src.services.browser import launcher as launcher_mod
    from src.services.browser import process
    from src.services.profile import manager as pm_mod

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))

    container = Container()
    pm = container.profile_manager
    bl = container.browser_launcher
    assert pm.add_profile("PublishRace", "", "macos", engine="chrome")
    assert pm.add_profile("EarlyExitBeforeReady", "", "macos", engine="chrome")

    exit_flag = tmp_path / "exit_publish"
    pid_file = tmp_path / "publish_child.pid"
    ready_child = (
        "import os, pathlib, sys, time\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
        "print('BROWSER_STARTED', flush=True)\n"
        f"flag = pathlib.Path({str(exit_flag)!r})\n"
        "while not flag.exists():\n"
        "    time.sleep(0.01)\n"
        "sys.exit(0)\n"
    )
    early_exit_child = "import sys\nsys.exit(1)\n"
    monkeypatch.setattr(
        process,
        "runner_command",
        lambda p: [
            sys.executable,
            "-c",
            early_exit_child if p.name == "EarlyExitBeforeReady" else ready_child,
        ],
    )

    publish_entered = threading.Event()
    release_publish = threading.Event()
    orig_settle = launcher_mod._LaunchResult.settle
    gated_once = False

    def gated_settle(self, ok: bool, error: str | None = None) -> None:
        nonlocal gated_once
        if ok and not gated_once:
            gated_once = True
            publish_entered.set()
            release_publish.wait(5)
        orig_settle(self, ok, error)

    monkeypatch.setattr(launcher_mod._LaunchResult, "settle", gated_settle)

    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    launch_responses: list[object] = []

    try:
        t = threading.Thread(
            target=lambda: launch_responses.append(
                client.post("/api/v1/browser/PublishRace/launch")
            ),
            daemon=True,
        )
        t.start()
        assert publish_entered.wait(5)
        assert bl._latest_ready_session_id.get("PublishRace") == 1

        # Let the child exit naturally while settle(True) is paused inside notify_lock.
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        exit_flag.write_text("go", encoding="utf-8")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.01)
        time.sleep(0.05)

        release_publish.set()
        t.join(timeout=5)
        assert len(launch_responses) == 1
        assert launch_responses[0].status_code == 200
        assert launch_responses[0].json()["success"] is True

        # get_profile takes the manager lock, so it only returns committed timestamps;
        # pm.profiles is updated before the file is written.
        deadline = time.monotonic() + 5
        while pm.get_profile("PublishRace").last_stopped_at is None and time.monotonic() < deadline:
            time.sleep(0.01)

        reloaded = pm_mod.ProfileManager().profiles["PublishRace"]
        assert reloaded.last_launched_at is not None
        assert reloaded.last_stopped_at is not None
        assert reloaded.last_stopped_at >= reloaded.last_launched_at
        assert effective_idle_timestamp(reloaded)[1] == "last_stopped_tooltip"

        # Genuine pre-ready exit still returns HTTP 502 with no persisted launch/stop.
        r_fail = client.post("/api/v1/browser/EarlyExitBeforeReady/launch")
        assert r_fail.status_code == 502
        assert r_fail.json()["success"] is False
        assert "Browser exited before it was ready" in r_fail.json()["message"]
        early_reloaded = pm_mod.ProfileManager().profiles["EarlyExitBeforeReady"]
        assert early_reloaded.last_launched_at is None
        assert early_reloaded.last_stopped_at is None
    finally:
        release_publish.set()
        bl.shutdown_all()


def test_locked_reader_waits_for_stop_timestamp_to_reach_the_store(tmp_path, monkeypatch):
    import json

    from src.services.profile import manager as pm_mod

    profiles_file = tmp_path / "profiles.json"
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))

    pm = pm_mod.ProfileManager()
    assert pm.add_profile("DurableStop", "", "macos", engine="chrome")

    write_entered = threading.Event()
    release_write = threading.Event()
    orig_replace = pm_mod._replace

    def gated_replace(src, dst, *args, **kwargs):
        write_entered.set()
        assert release_write.wait(5)
        orig_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(pm_mod, "_replace", gated_replace)

    stop_results: list[bool] = []
    writer = threading.Thread(
        target=lambda: stop_results.append(
            pm.record_stop("DurableStop", timestamp=200.0, launched_at=100.0)
        ),
        daemon=True,
    )
    seen: list[Profile | None] = []
    reader = threading.Thread(
        target=lambda: seen.append(pm.get_profile("DurableStop")), daemon=True
    )
    try:
        writer.start()
        assert write_entered.wait(5)

        # The write is paused just before the atomic rename: nothing is on disk yet.
        on_disk = json.loads(profiles_file.read_text(encoding="utf-8"))["DurableStop"]
        assert on_disk.get("last_launched_at") is None
        assert on_disk.get("last_stopped_at") is None

        reader.start()
        reader.join(timeout=0.2)
        assert reader.is_alive(), "get_profile returned while the stop write was still pending"
        assert seen == []
    finally:
        release_write.set()
        writer.join(timeout=5)
        if reader.ident is not None:
            reader.join(timeout=5)

    assert stop_results == [True]
    assert len(seen) == 1 and seen[0] is not None
    assert (seen[0].last_launched_at, seen[0].last_stopped_at) == (100.0, 200.0)
    reloaded = pm_mod.ProfileManager().profiles["DurableStop"]
    assert (reloaded.last_launched_at, reloaded.last_stopped_at) == (100.0, 200.0)


def test_clock_rollback_and_future_zip_timestamps_update_on_new_session(tmp_path, monkeypatch):
    import json
    import time
    import zipfile

    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.core.container import Container
    from src.services.browser import process
    from src.services.profile import manager as pm_mod

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))

    pm1 = pm_mod.ProfileManager()
    assert pm1.add_profile("ClockBack", "", "macos", engine="chrome")
    future = time.time() + 3600.0
    assert pm1.record_launch("ClockBack", timestamp=future)

    zip_path = tmp_path / "future_zip.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(
            "profile.json",
            json.dumps(
                {
                    "name": "ZipFuture",
                    "os_type": "macos",
                    "engine": "chrome",
                    "last_launched_at": future,
                    "last_stopped_at": future + 60.0,
                }
            ),
        )
    ok_imp, msg_imp = pm1.import_profile(str(zip_path))
    assert ok_imp, msg_imp

    # Simulated app restart: fresh Container / ProfileManager / BrowserLauncher.
    container2 = Container()
    pm2 = container2.profile_manager
    bl2 = container2.browser_launcher

    # Stale session_id is still fenced even with a far-future timestamp.
    tok_old = pm2.claim_timestamp_session("ClockBack")
    tok_new = pm2.claim_timestamp_session("ClockBack")
    assert tok_new > tok_old
    assert pm2.record_launch("ClockBack", timestamp=future + 7200.0, session_id=tok_old) is False
    assert (
        pm2.record_stop(
            "ClockBack",
            timestamp=future + 7300.0,
            launched_at=future + 7200.0,
            session_id=tok_old,
        )
        is False
    )

    ready_child = (
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "print('BROWSER_STARTED', flush=True)\n"
        "while True:\n"
        "    time.sleep(0.05)\n"
    )
    monkeypatch.setattr(process, "runner_command", lambda _p: [sys.executable, "-c", ready_child])

    client = TestClient(create_app(container2), base_url="http://127.0.0.1")
    try:
        for pname in ("ZipFuture", "ClockBack"):
            r_launch = client.post(f"/api/v1/browser/{pname}/launch")
            assert r_launch.status_code == 200
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                prof = pm2.profiles[pname]
                if prof.last_launched_at is not None and prof.last_launched_at < future - 1800.0:
                    break
                time.sleep(0.01)
            assert pm2.profiles[pname].last_launched_at < future - 1800.0
            # Stale future stop on ZipFuture must be cleared while running.
            assert pm2.profiles[pname].last_stopped_at is None

            r_stop = client.post(f"/api/v1/browser/{pname}/stop")
            assert r_stop.status_code == 200

        reloaded = pm_mod.ProfileManager()
        for pname in ("ZipFuture", "ClockBack"):
            prof = reloaded.profiles[pname]
            assert prof.last_launched_at is not None
            assert prof.last_launched_at < future - 1800.0
            assert prof.last_stopped_at is not None
            assert prof.last_stopped_at >= prof.last_launched_at
            assert effective_idle_timestamp(prof)[1] == "last_stopped_tooltip"
    finally:
        bl2.shutdown_all()


@pytest.mark.skipif(sys.platform == "win32", reason="os.kill(pid, 0) liveness probe is POSIX-only")
def test_atexit_bounds_wait_when_manager_rlock_held_by_slow_fsync(tmp_path, monkeypatch):
    import json
    import os
    import subprocess
    import time

    from src.services.browser.lease import StoreLeaseTimeout
    from src.services.profile import manager as pm_mod

    # 1. Direct in-process RLock contention respects bounded timeout without bypassing lock.
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "contend_profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "contend_data"))
    pm_local = pm_mod.ProfileManager()
    assert pm_local.add_profile("Contend", "", "macos", engine="chrome")
    monkeypatch.setattr(pm_mod, "_TIMESTAMP_LOCK_TIMEOUT", 0.15)

    lock_held = threading.Event()
    release_lock = threading.Event()

    def hold_rlock():
        with pm_local._lock:
            lock_held.set()
            release_lock.wait(5)

    holder = threading.Thread(target=hold_rlock, daemon=True)
    holder.start()
    assert lock_held.wait(5)
    try:
        t_start = time.monotonic()
        with pytest.raises(StoreLeaseTimeout):
            pm_local.record_stop("Contend", timestamp=time.time(), launched_at=time.time() - 1.0)
        assert time.monotonic() - t_start < 0.8
    finally:
        release_lock.set()
        holder.join(timeout=5)

    # 2. Real exiting interpreter with 3.4s os.fsync inside monitor record_launch bounds atexit wait.
    profiles_file = tmp_path / "profiles.json"
    data_dir = tmp_path / "data"
    pid_file = tmp_path / "child.pid"
    fsync_entered_flag = tmp_path / "fsync_entered"

    script = f"""
import atexit, os, pathlib, sys, time
from fastapi.testclient import TestClient
from src.api.app import create_app
from src.core.container import Container
from src.services.browser import process
from src.services.profile import manager as pm_mod

pm_mod.PROFILES_FILE = {str(profiles_file)!r}
pm_mod.DATA_DIR = {str(data_dir)!r}

atexit.register(lambda: print(f"ATEXIT_DONE {{time.monotonic():.4f}}", flush=True))

container = Container()
pm = container.profile_manager
assert pm.add_profile("SlowFsync", "", "macos", engine="chrome")

child_code = (
    "import os, pathlib, signal, sys, time\\n"
    "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\\n"
    f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\\n"
    "print('BROWSER_STARTED', flush=True)\\n"
    "while True:\\n"
    "    time.sleep(0.05)\\n"
)
process.runner_command = lambda _p: [sys.executable, "-c", child_code]

orig_fsync = os.fsync
fsync_armed = False
orig_record_launch = pm.record_launch

def armed_record_launch(name, timestamp=None, **kwargs):
    global fsync_armed
    fsync_armed = True
    try:
        return orig_record_launch(name, timestamp=timestamp, **kwargs)
    finally:
        fsync_armed = False

pm.record_launch = armed_record_launch

def slow_fsync(fd):
    orig_fsync(fd)
    if fsync_armed:
        pathlib.Path({str(fsync_entered_flag)!r}).write_text("1", encoding="utf-8")
        time.sleep(3.4)

os.fsync = slow_fsync

client = TestClient(create_app(container), base_url="http://127.0.0.1")
resp = client.post("/api/v1/browser/SlowFsync/launch")
assert resp.status_code == 200, resp.text

deadline = time.monotonic() + 3.0
flag_path = pathlib.Path({str(fsync_entered_flag)!r})
while not flag_path.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
assert flag_path.exists(), "monitor did not enter os.fsync"
print(f"ATEXIT_BEGIN {{time.monotonic():.4f}}", flush=True)
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    begin_line = next(ln for ln in proc.stdout.splitlines() if ln.startswith("ATEXIT_BEGIN "))
    done_line = next(ln for ln in proc.stdout.splitlines() if ln.startswith("ATEXIT_DONE "))
    atexit_elapsed = float(done_line.split()[1]) - float(begin_line.split()[1])
    assert atexit_elapsed < 2.9, f"atexit waited past bounded lock deadline ({atexit_elapsed:.3f}s)"
    assert "Failed to record stop timestamp for SlowFsync" in proc.stderr

    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)

    parsed = json.loads(profiles_file.read_text(encoding="utf-8"))
    assert "SlowFsync" in parsed


@pytest.mark.skipif(sys.platform == "win32", reason="os.kill(pid, 0) liveness probe is POSIX-only")
def test_same_launcher_session_order_never_inverts_when_claim_gated(tmp_path, monkeypatch):
    import os
    import time

    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.core.container import Container
    from src.services.browser import process
    from src.services.profile import manager as pm_mod

    profiles_file = tmp_path / "profiles.json"
    data_dir = tmp_path / "data"
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(data_dir))

    container = Container()
    pm = container.profile_manager
    bl = container.browser_launcher
    assert pm.add_profile("OrderInv", "", "macos", engine="chrome")

    run_counter = {"n": 0}
    pid_a_file = tmp_path / "child_a.pid"
    exit_a_flag = tmp_path / "exit_a"
    exit_b_flag = tmp_path / "exit_b"
    profile_dir = str(data_dir / "OrderInv")

    def make_child_cmd(_profile):
        run_counter["n"] += 1
        idx = run_counter["n"]
        exit_flag = exit_a_flag if idx == 1 else exit_b_flag
        pid_target = pid_a_file if idx == 1 else (tmp_path / "child_b.pid")
        child_code = (
            "import os, pathlib, signal, sys, time\n"
            "from src.services.browser.lease import profile_lease\n"
            f"with profile_lease({profile_dir!r}):\n"
            f"    pathlib.Path({str(pid_target)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
            "    exit_now = [False]\n"
            "    signal.signal(signal.SIGTERM, lambda *_: exit_now.__setitem__(0, True))\n"
            "    print('BROWSER_STARTED', flush=True)\n"
            f"    flag = pathlib.Path({str(exit_flag)!r})\n"
            "    while not exit_now[0] and not flag.exists():\n"
            "        time.sleep(0.01)\n"
        )
        return [sys.executable, "-c", child_code]

    monkeypatch.setattr(process, "runner_command", make_child_cmd)

    claim_entered = threading.Event()
    release_claim = threading.Event()
    claimed_results: list[tuple[int | None, int]] = []
    launch_results: list[tuple[int | None, bool]] = []
    stop_results: list[tuple[int | None, bool]] = []

    orig_claim = pm.claim_timestamp_session
    orig_record_launch = pm.record_launch
    orig_record_stop = pm.record_stop

    def gated_claim(name, *, source_id=None, source_seq=None):
        if source_seq == 1:
            claim_entered.set()
            release_claim.wait(5)
        tok = orig_claim(name, source_id=source_id, source_seq=source_seq)
        claimed_results.append((source_seq, tok))
        return tok

    def traced_launch(name, timestamp=None, *, session_id=None):
        ok = orig_record_launch(name, timestamp=timestamp, session_id=session_id)
        launch_results.append((session_id, ok))
        return ok

    def traced_stop(name, timestamp=None, *, launched_at=None, session_id=None):
        ok = orig_record_stop(
            name, timestamp=timestamp, launched_at=launched_at, session_id=session_id
        )
        stop_results.append((session_id, ok))
        return ok

    monkeypatch.setattr(pm, "claim_timestamp_session", gated_claim)
    monkeypatch.setattr(pm, "record_launch", traced_launch)
    monkeypatch.setattr(pm, "record_stop", traced_stop)

    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    resp_a_holder: list[object] = []

    try:
        t_a = threading.Thread(
            target=lambda: resp_a_holder.append(client.post("/api/v1/browser/OrderInv/launch")),
            daemon=True,
        )
        t_a.start()
        assert claim_entered.wait(5)
        assert bl._latest_ready_session_id.get("OrderInv") == 1

        # Child A exits and releases its profile lease while session A is still gated in claim.
        pid_a = int(pid_a_file.read_text(encoding="utf-8").strip())
        exit_a_flag.write_text("go", encoding="utf-8")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid_a, 0)
            except ProcessLookupError:
                break
            time.sleep(0.01)
        deadline = time.monotonic() + 5
        while bl.is_running("OrderInv") and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not bl.is_running("OrderInv")

        # Launch session B before session A's claim is released.
        resp_b = client.post("/api/v1/browser/OrderInv/launch")
        assert resp_b.status_code == 200
        assert bl._latest_ready_session_id.get("OrderInv") == 2

        deadline = time.monotonic() + 3
        while pm.profiles["OrderInv"].last_launched_at is None and time.monotonic() < deadline:
            time.sleep(0.01)
        launch_b = pm.profiles["OrderInv"].last_launched_at
        assert launch_b is not None

        # Release A's delayed claim and verify it cannot invert manager order or overwrite B.
        release_claim.set()
        t_a.join(timeout=5)
        assert len(resp_a_holder) == 1
        assert resp_a_holder[0].status_code == 200
        deadline = time.monotonic() + 2.0
        while (
            (1, 0) not in claimed_results or (0, False) not in launch_results
        ) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert (1, 0) in claimed_results
        assert (0, False) in launch_results

        resp_stop_b = client.post("/api/v1/browser/OrderInv/stop")
        assert resp_stop_b.status_code == 200
        assert any(sid and sid > 0 and ok for sid, ok in stop_results)

        reloaded = pm_mod.ProfileManager().profiles["OrderInv"]
        assert reloaded.last_launched_at == launch_b
        assert reloaded.last_stopped_at is not None
        assert reloaded.last_stopped_at >= launch_b
        assert effective_idle_timestamp(reloaded)[1] == "last_stopped_tooltip"
    finally:
        release_claim.set()
        exit_a_flag.write_text("go", encoding="utf-8")
        exit_b_flag.write_text("go", encoding="utf-8")
        bl.shutdown_all()


@pytest.mark.skipif(sys.platform == "win32", reason="Fake runner stops via a POSIX SIGTERM handler")
def test_cross_process_delayed_stop_never_overwrites_newer_session_and_zip_cannot_forge_gen(
    tmp_path, monkeypatch
):
    import json
    import subprocess
    import time
    import zipfile

    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.core.container import Container
    from src.services.browser import process
    from src.services.browser.lease import profile_lease
    from src.services.profile import manager as pm_mod

    profiles_file = tmp_path / "profiles.json"
    data_dir = tmp_path / "data"
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(data_dir))

    pm_init = pm_mod.ProfileManager()
    assert pm_init.add_profile("CrossProc", "", "macos", engine="chrome")

    stop_entered_flag = tmp_path / "a_stop_entered"
    stop_release_flag = tmp_path / "a_stop_release"
    profile_dir = str(data_dir / "CrossProc")

    proc_a_script = f"""
import pathlib, sys, time
from fastapi.testclient import TestClient
from src.api.app import create_app
from src.core.container import Container
from src.services.browser import process
from src.services.profile import manager as pm_mod

pm_mod.PROFILES_FILE = {str(profiles_file)!r}
pm_mod.DATA_DIR = {str(data_dir)!r}

child_code = (
    "import signal, sys, time\\n"
    "from src.services.browser.lease import profile_lease\\n"
    f"with profile_lease({profile_dir!r}):\\n"
    "    stop_flag = [False]\\n"
    "    signal.signal(signal.SIGTERM, lambda *_: stop_flag.__setitem__(0, True))\\n"
    "    print('BROWSER_STARTED', flush=True)\\n"
    "    while not stop_flag[0]:\\n"
    "        time.sleep(0.01)\\n"
)
process.runner_command = lambda _p: [sys.executable, "-c", child_code]

container = Container()
pm = container.profile_manager
orig_record_stop = pm.record_stop
stop_results = []

def gated_record_stop(name, timestamp=None, *, launched_at=None, session_id=None):
    pathlib.Path({str(stop_entered_flag)!r}).write_text("1", encoding="utf-8")
    rel = pathlib.Path({str(stop_release_flag)!r})
    deadline = time.monotonic() + 10.0
    while not rel.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    ok = orig_record_stop(name, timestamp=timestamp, launched_at=launched_at, session_id=session_id)
    stop_results.append(ok)
    return ok

pm.record_stop = gated_record_stop
client = TestClient(create_app(container), base_url="http://127.0.0.1")
r_launch = client.post("/api/v1/browser/CrossProc/launch")
assert r_launch.status_code == 200, r_launch.text
deadline = time.monotonic() + 3.0
while pm.profiles["CrossProc"].last_launched_at is None and time.monotonic() < deadline:
    time.sleep(0.01)
assert pm.profiles["CrossProc"].last_launched_at is not None
print(f"A_LAUNCHED {{pm.profiles['CrossProc'].last_launched_at}}", flush=True)

r_stop = client.post("/api/v1/browser/CrossProc/stop")
assert r_stop.status_code == 200, r_stop.text
print(f"A_STOP_DONE {{stop_results}}", flush=True)
"""

    proc_b_script = f"""
import sys, time
from fastapi.testclient import TestClient
from src.api.app import create_app
from src.core.container import Container
from src.services.browser import process
from src.services.profile import manager as pm_mod

pm_mod.PROFILES_FILE = {str(profiles_file)!r}
pm_mod.DATA_DIR = {str(data_dir)!r}

child_code = (
    "import signal, sys, time\\n"
    "from src.services.browser.lease import profile_lease\\n"
    f"with profile_lease({profile_dir!r}):\\n"
    "    stop_flag = [False]\\n"
    "    signal.signal(signal.SIGTERM, lambda *_: stop_flag.__setitem__(0, True))\\n"
    "    print('BROWSER_STARTED', flush=True)\\n"
    "    while not stop_flag[0]:\\n"
    "        time.sleep(0.01)\\n"
)
process.runner_command = lambda _p: [sys.executable, "-c", child_code]

container = Container()
pm = container.profile_manager
client = TestClient(create_app(container), base_url="http://127.0.0.1")
r_launch = client.post("/api/v1/browser/CrossProc/launch")
assert r_launch.status_code == 200, r_launch.text
deadline = time.monotonic() + 3.0
while pm.profiles["CrossProc"].last_launched_at is None and time.monotonic() < deadline:
    time.sleep(0.01)
r_stop = client.post("/api/v1/browser/CrossProc/stop")
assert r_stop.status_code == 200, r_stop.text
reloaded = pm_mod.ProfileManager().profiles["CrossProc"]
assert reloaded.last_launched_at is not None and reloaded.last_stopped_at is not None
print(f"B_DONE {{reloaded.last_launched_at}} {{reloaded.last_stopped_at}}", flush=True)
"""

    proc_a = subprocess.Popen(
        [sys.executable, "-c", proc_a_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while not stop_entered_flag.exists() and time.monotonic() < deadline:
            if proc_a.poll() is not None:
                out_a, err_a = proc_a.communicate()
                raise AssertionError(f"proc_a exited early: {out_a}\n{err_a}")
            time.sleep(0.01)
        assert stop_entered_flag.exists(), "proc_a never entered gated record_stop"

        # Child A has terminated and released its profile lease before B starts.
        with profile_lease(profile_dir):
            pass

        proc_b = subprocess.run(
            [sys.executable, "-c", proc_b_script],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc_b.returncode == 0, proc_b.stderr
        b_lines = [ln for ln in proc_b.stdout.splitlines() if ln.startswith("B_DONE ")]
        assert b_lines, proc_b.stdout
        _, b_launched_s, b_stopped_s = b_lines[0].split()
        b_launched, b_stopped = float(b_launched_s), float(b_stopped_s)
        assert b_stopped >= b_launched
    finally:
        stop_release_flag.write_text("go", encoding="utf-8")

    out_a, err_a = proc_a.communicate(timeout=15)
    assert proc_a.returncode == 0, err_a
    assert "A_STOP_DONE [False]" in out_a, out_a

    # Reloaded store must preserve Process B's launch/stop pair without regression to Process A.
    pm_check = pm_mod.ProfileManager()
    cross_prof = pm_check.profiles["CrossProc"]
    assert cross_prof.last_launched_at == b_launched
    assert cross_prof.last_stopped_at == b_stopped
    assert effective_idle_timestamp(cross_prof)[1] == "last_stopped_tooltip"

    # Exported ZIP must not leak internal session-generation metadata.
    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    ok_exp, zip_out = pm_check.export_profile("CrossProc", str(export_dir), include_data=False)
    assert ok_exp, zip_out
    with zipfile.ZipFile(zip_out, "r") as zf:
        exported_meta = json.loads(zf.read("profile.json"))
    assert "_session_gen" not in exported_meta
    assert "_session_stopped" not in exported_meta
    assert exported_meta["last_launched_at"] == b_launched

    # Crafted ZIP cannot forge _session_gen or lock out subsequent real sessions.
    future = time.time() + 3600.0
    forged_new_zip = tmp_path / "forged_new.zip"
    forged_over_zip = tmp_path / "forged_over.zip"
    for target_zip, pname in ((forged_new_zip, "ForgedNew"), (forged_over_zip, "CrossProc")):
        with zipfile.ZipFile(target_zip, "w") as zf:
            zf.writestr(
                "profile.json",
                json.dumps(
                    {
                        "name": pname,
                        "os_type": "macos",
                        "engine": "chrome",
                        "last_launched_at": future,
                        "last_stopped_at": future + 60.0,
                        "_session_gen": 999999,
                        "_session_stopped": False,
                    }
                ),
            )
    stale_pm = pm_mod.ProfileManager()
    ok_new, msg_new = pm_check.import_profile(str(forged_new_zip), overwrite=False)
    assert ok_new, msg_new
    ok_over, msg_over = pm_check.import_profile(str(forged_over_zip), overwrite=True)
    assert ok_over, msg_over

    raw_after_zip = json.loads(profiles_file.read_text(encoding="utf-8"))
    assert "_session_gen" not in raw_after_zip["ForgedNew"]
    assert "_session_stopped" not in raw_after_zip["ForgedNew"]
    assert raw_after_zip["CrossProc"]["_session_gen"] != 999999
    assert raw_after_zip["CrossProc"]["_session_stopped"] is True

    # Pre-existing process with stale RAM _max_persisted_gen must still allocate past fenced_gen.
    stale_tok = stale_pm.claim_timestamp_session("CrossProc")
    assert stale_tok > raw_after_zip["CrossProc"]["_session_gen"]
    now_ts = time.time()
    assert stale_pm.record_launch("CrossProc", timestamp=now_ts, session_id=stale_tok) is True
    assert (
        stale_pm.record_stop(
            "CrossProc", timestamp=now_ts + 1.0, launched_at=now_ts, session_id=stale_tok
        )
        is True
    )

    # Real Launch + Stop on both profiles cleanly updates timestamps past future ZIP values.
    ready_child = (
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "print('BROWSER_STARTED', flush=True)\n"
        "while True:\n"
        "    time.sleep(0.05)\n"
    )
    monkeypatch.setattr(process, "runner_command", lambda _p: [sys.executable, "-c", ready_child])
    container2 = Container()
    client2 = TestClient(create_app(container2), base_url="http://127.0.0.1")
    try:
        for pname in ("ForgedNew", "CrossProc"):
            r_l = client2.post(f"/api/v1/browser/{pname}/launch")
            assert r_l.status_code == 200
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                prof = container2.profile_manager.profiles[pname]
                if prof.last_launched_at is not None and prof.last_launched_at < future - 1800.0:
                    break
                time.sleep(0.01)
            r_s = client2.post(f"/api/v1/browser/{pname}/stop")
            assert r_s.status_code == 200
        reloaded2 = pm_mod.ProfileManager()
        for pname in ("ForgedNew", "CrossProc"):
            prof = reloaded2.profiles[pname]
            assert prof.last_launched_at is not None and prof.last_launched_at < future - 1800.0
            assert (
                prof.last_stopped_at is not None and prof.last_stopped_at >= prof.last_launched_at
            )
            assert effective_idle_timestamp(prof)[1] == "last_stopped_tooltip"
    finally:
        container2.browser_launcher.shutdown_all()


@pytest.mark.skipif(sys.platform == "win32", reason="os.kill(pid, 0) liveness probe is POSIX-only")
def test_cross_process_delayed_claim_never_overwrites_newer_session_after_lease_loss(
    tmp_path, monkeypatch
):
    import json
    import os
    import subprocess
    import time

    from src.services.browser.lease import profile_lease, read_lease_owner
    from src.services.profile import manager as pm_mod

    profiles_file = tmp_path / "profiles.json"
    data_dir = tmp_path / "data"
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(data_dir))

    pm_init = pm_mod.ProfileManager()
    assert pm_init.add_profile("CrossClaim", "", "macos", engine="chrome")

    claim_entered_flag = tmp_path / "a_claim_entered"
    claim_release_flag = tmp_path / "a_claim_release"
    pid_a_file = tmp_path / "child_a.pid"
    profile_dir = str(data_dir / "CrossClaim")

    proc_a_script = f"""
import os, pathlib, sys, time
from fastapi.testclient import TestClient
from src.api.app import create_app
from src.core.container import Container
from src.services.browser import process
from src.services.profile import manager as pm_mod

pm_mod.PROFILES_FILE = {str(profiles_file)!r}
pm_mod.DATA_DIR = {str(data_dir)!r}
pm_mod._TIMESTAMP_LOCK_TIMEOUT = 15.0

child_code = (
    "import os, pathlib, signal, sys, time\\n"
    "from src.services.browser.lease import profile_lease\\n"
    f"with profile_lease({profile_dir!r}):\\n"
    f"    pathlib.Path({str(pid_a_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\\n"
    "    stop_flag = [False]\\n"
    "    signal.signal(signal.SIGTERM, lambda *_: stop_flag.__setitem__(0, True))\\n"
    "    print('BROWSER_STARTED', flush=True)\\n"
    "    while not stop_flag[0]:\\n"
    "        time.sleep(0.01)\\n"
)
process.runner_command = lambda _p: [sys.executable, "-c", child_code]

container = Container()
pm = container.profile_manager
orig_claim = pm.claim_timestamp_session
orig_launch = pm.record_launch
orig_stop = pm.record_stop
claim_results = []
launch_results = []
stop_results = []

def gated_claim(name, *, source_id=None, source_seq=None):
    pathlib.Path({str(claim_entered_flag)!r}).write_text("1", encoding="utf-8")
    rel = pathlib.Path({str(claim_release_flag)!r})
    deadline = time.monotonic() + 10.0
    while not rel.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    tok = orig_claim(name, source_id=source_id, source_seq=source_seq)
    claim_results.append(tok)
    return tok

def traced_launch(name, timestamp=None, *, session_id=None):
    ok = orig_launch(name, timestamp=timestamp, session_id=session_id)
    launch_results.append((session_id, ok))
    return ok

def traced_stop(name, timestamp=None, *, launched_at=None, session_id=None):
    ok = orig_stop(name, timestamp=timestamp, launched_at=launched_at, session_id=session_id)
    stop_results.append((session_id, ok))
    return ok

pm.claim_timestamp_session = gated_claim
pm.record_launch = traced_launch
pm.record_stop = traced_stop

client = TestClient(create_app(container), base_url="http://127.0.0.1")
r_launch = client.post("/api/v1/browser/CrossClaim/launch")
assert r_launch.status_code == 200, r_launch.text

deadline = time.monotonic() + 10.0
rel = pathlib.Path({str(claim_release_flag)!r})
while not rel.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
deadline = time.monotonic() + 5.0
while (not launch_results or not stop_results) and time.monotonic() < deadline:
    time.sleep(0.01)
print(f"A_DONE claim={{claim_results}} launch={{launch_results}} stop={{stop_results}}", flush=True)
"""

    proc_b_script = f"""
import sys, time
from fastapi.testclient import TestClient
from src.api.app import create_app
from src.core.container import Container
from src.services.browser import process
from src.services.profile import manager as pm_mod

pm_mod.PROFILES_FILE = {str(profiles_file)!r}
pm_mod.DATA_DIR = {str(data_dir)!r}

child_code = (
    "import signal, sys, time\\n"
    "from src.services.browser.lease import profile_lease\\n"
    f"with profile_lease({profile_dir!r}):\\n"
    "    stop_flag = [False]\\n"
    "    signal.signal(signal.SIGTERM, lambda *_: stop_flag.__setitem__(0, True))\\n"
    "    print('BROWSER_STARTED', flush=True)\\n"
    "    while not stop_flag[0]:\\n"
    "        time.sleep(0.01)\\n"
)
process.runner_command = lambda _p: [sys.executable, "-c", child_code]

container = Container()
pm = container.profile_manager
client = TestClient(create_app(container), base_url="http://127.0.0.1")
r_launch = client.post("/api/v1/browser/CrossClaim/launch")
assert r_launch.status_code == 200, r_launch.text
deadline = time.monotonic() + 3.0
while pm.profiles["CrossClaim"].last_launched_at is None and time.monotonic() < deadline:
    time.sleep(0.01)
r_stop = client.post("/api/v1/browser/CrossClaim/stop")
assert r_stop.status_code == 200, r_stop.text
reloaded = pm_mod.ProfileManager().profiles["CrossClaim"]
assert reloaded.last_launched_at is not None and reloaded.last_stopped_at is not None
print(f"B_DONE {{reloaded.last_launched_at}} {{reloaded.last_stopped_at}}", flush=True)
"""

    proc_a = subprocess.Popen(
        [sys.executable, "-c", proc_a_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while (
            not (claim_entered_flag.exists() and pid_a_file.exists())
            and time.monotonic() < deadline
        ):
            if proc_a.poll() is not None:
                out_a, err_a = proc_a.communicate()
                raise AssertionError(f"proc_a exited early: {out_a}\n{err_a}")
            time.sleep(0.01)
        assert claim_entered_flag.exists(), "proc_a never entered gated claim_timestamp_session"
        owner_a = read_lease_owner(profile_dir)
        assert owner_a is not None

        # Terminate Child A and confirm its PID and profile_lease are gone before B launches.
        pid_a = int(pid_a_file.read_text(encoding="utf-8").strip())
        os.kill(pid_a, 15)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                os.kill(pid_a, 0)
            except ProcessLookupError:
                break
            time.sleep(0.01)
        with profile_lease(profile_dir):
            pass
        assert read_lease_owner(profile_dir) == owner_a

        proc_b = subprocess.run(
            [sys.executable, "-c", proc_b_script],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc_b.returncode == 0, proc_b.stderr
        assert read_lease_owner(profile_dir) != owner_a
        b_lines = [ln for ln in proc_b.stdout.splitlines() if ln.startswith("B_DONE ")]
        assert b_lines, proc_b.stdout
        _, b_launched_s, b_stopped_s = b_lines[0].split()
        b_launched, b_stopped = float(b_launched_s), float(b_stopped_s)
    finally:
        claim_release_flag.write_text("go", encoding="utf-8")

    out_a, err_a = proc_a.communicate(timeout=15)
    assert proc_a.returncode == 0, err_a
    assert "A_DONE claim=[0] launch=[(0, False)] stop=[(0, False)]" in out_a, out_a

    raw = json.loads(profiles_file.read_text(encoding="utf-8"))
    assert raw["CrossClaim"]["_session_gen"] == 1
    assert raw["CrossClaim"]["_session_stopped"] is True
    reloaded = pm_mod.ProfileManager().profiles["CrossClaim"]
    assert reloaded.last_launched_at == b_launched
    assert reloaded.last_stopped_at == b_stopped
    assert effective_idle_timestamp(reloaded)[1] == "last_stopped_tooltip"


@pytest.mark.skipif(sys.platform == "win32", reason="os.kill(pid, 0) liveness probe is POSIX-only")
def test_atexit_bounds_wait_when_seq_generation_write_stalls(tmp_path):
    import json
    import os
    import subprocess

    profiles_file = tmp_path / "profiles.json"
    data_dir = tmp_path / "data"
    pid_file = tmp_path / "slow_seq_child.pid"
    seq_write_flag = tmp_path / "seq_write_entered"

    script = f"""
import atexit, os, pathlib, sys, time
from fastapi.testclient import TestClient
from src.api.app import create_app
from src.core.container import Container
from src.services.browser import process
from src.services.profile import manager as pm_mod

pm_mod.PROFILES_FILE = {str(profiles_file)!r}
pm_mod.DATA_DIR = {str(data_dir)!r}

atexit.register(lambda: print(f"ATEXIT_DONE {{time.monotonic():.4f}}", flush=True))

container = Container()
pm = container.profile_manager
assert pm.add_profile("FastOther", "", "macos", engine="chrome")
assert pm.add_profile("SlowSeq", "", "macos", engine="chrome")

def make_cmd(profile):
    pid_line = (
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\\n"
        if profile.name == "SlowSeq"
        else ""
    )
    child_code = (
        "import os, pathlib, signal, sys, time\\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\\n"
        + pid_line +
        "print('BROWSER_STARTED', flush=True)\\n"
        "while True:\\n"
        "    time.sleep(0.05)\\n"
    )
    return [sys.executable, "-c", child_code]

process.runner_command = make_cmd
client = TestClient(create_app(container), base_url="http://127.0.0.1")

# Launch FastOther before stalling .seq write so its token is already claimed.
r_fast_launch = client.post("/api/v1/browser/FastOther/launch")
assert r_fast_launch.status_code == 200, r_fast_launch.text
deadline = time.monotonic() + 3.0
while pm.profiles["FastOther"].last_launched_at is None and time.monotonic() < deadline:
    time.sleep(0.01)

orig_open = os.open
orig_write = os.write
seq_fds = set()
stall_armed = True

def tracked_open(path, flags, mode=0o777):
    fd = orig_open(path, flags, mode)
    if stall_armed and str(path).endswith(".seq"):
        seq_fds.add(fd)
    return fd

def slow_seq_write(fd, data):
    if fd in seq_fds:
        seq_fds.discard(fd)
        pathlib.Path({str(seq_write_flag)!r}).write_text("1", encoding="utf-8")
        time.sleep(3.4)
    return orig_write(fd, data)

os.open = tracked_open
os.write = slow_seq_write

r_slow = client.post("/api/v1/browser/SlowSeq/launch?wait=false")
assert r_slow.status_code == 202, r_slow.text

deadline = time.monotonic() + 3.0
flag_path = pathlib.Path({str(seq_write_flag)!r})
while not (flag_path.exists() and pathlib.Path({str(pid_file)!r}).exists()) and time.monotonic() < deadline:
    time.sleep(0.01)
assert flag_path.exists(), "monitor did not enter stalled .seq os.write"

# Stopping FastOther must stay unblocked while SlowSeq's generation I/O is stalled.
t_fast_stop = time.monotonic()
r_fast_stop = client.post("/api/v1/browser/FastOther/stop")
fast_stop_elapsed = time.monotonic() - t_fast_stop
assert r_fast_stop.status_code == 200, r_fast_stop.text
assert fast_stop_elapsed < 0.8, f"FastOther stop stalled: {{fast_stop_elapsed:.3f}}s"
print(f"FAST_STOP_OK {{fast_stop_elapsed:.4f}}", flush=True)
print(f"ATEXIT_BEGIN {{time.monotonic():.4f}}", flush=True)
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert "FAST_STOP_OK " in proc.stdout, proc.stdout
    begin_line = next(ln for ln in proc.stdout.splitlines() if ln.startswith("ATEXIT_BEGIN "))
    done_line = next(ln for ln in proc.stdout.splitlines() if ln.startswith("ATEXIT_DONE "))
    atexit_elapsed = float(done_line.split()[1]) - float(begin_line.split()[1])
    assert atexit_elapsed < 2.9, f"atexit waited past bounded deadline ({atexit_elapsed:.3f}s)"
    assert "Failed to record stop timestamp for SlowSeq" in proc.stderr

    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)

    parsed = json.loads(profiles_file.read_text(encoding="utf-8"))
    assert parsed["SlowSeq"].get("last_stopped_at") is None
    assert parsed["FastOther"].get("last_launched_at") is not None
    assert parsed["FastOther"].get("last_stopped_at") is not None


@pytest.mark.skipif(sys.platform == "win32", reason="os.kill(pid, 0) liveness probe is POSIX-only")
def test_atexit_stop_first_bounds_wait_when_seq_write_stalls_and_backfills_when_fast(tmp_path):
    import json
    import os
    import subprocess

    # 1. Slow .seq os.write (3.4s) when atexit finalizer arrives before monitor claim:
    #    MainThread must NOT run .seq I/O synchronously and must exit within bounded deadline.
    slow_profiles = tmp_path / "slow_profiles.json"
    slow_data = tmp_path / "slow_data"
    slow_pid_file = tmp_path / "slow_stop_first_child.pid"
    slow_ready_flag = tmp_path / "slow_ready_paused"
    slow_release_flag = tmp_path / "slow_ready_release"
    slow_seq_flag = tmp_path / "slow_seq_entered"
    slow_thread_file = tmp_path / "slow_seq_thread"

    slow_script = f"""
import atexit, os, pathlib, sys, threading, time
from fastapi.testclient import TestClient
from src.api.app import create_app
from src.core.container import Container
from src.services.browser import process
from src.services.profile import manager as pm_mod

pm_mod.PROFILES_FILE = {str(slow_profiles)!r}
pm_mod.DATA_DIR = {str(slow_data)!r}

atexit.register(lambda: print(f"ATEXIT_DONE {{time.monotonic():.4f}}", flush=True))

container = Container()
pm = container.profile_manager
bl = container.browser_launcher
assert pm.add_profile("StopFirstSlow", "", "macos", engine="chrome")

profile_dir = {str(slow_data / "StopFirstSlow")!r}
child_code = (
    "import os, pathlib, signal, sys, time\\n"
    "from src.services.browser.lease import profile_lease\\n"
    f"with profile_lease({{profile_dir!r}}):\\n"
    f"    pathlib.Path({str(slow_pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\\n"
    "    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\\n"
    "    print('BROWSER_STARTED', flush=True)\\n"
    "    while True:\\n"
    "        time.sleep(0.05)\\n"
)
process.runner_command = lambda _p: [sys.executable, "-c", child_code]

orig_start = bl.start_thread
def gated_start(profile, log_cb, on_start=None, on_ready=None, on_stop=None, *, headless=None, on_session_ready=None, on_session_stop=None):
    def paused_ready():
        pathlib.Path({str(slow_ready_flag)!r}).write_text("1", encoding="utf-8")
        rel = pathlib.Path({str(slow_release_flag)!r})
        dl = time.monotonic() + 10.0
        while not rel.exists() and time.monotonic() < dl:
            time.sleep(0.01)
        if on_ready:
            on_ready()
    return orig_start(
        profile,
        log_cb,
        on_start=on_start,
        on_ready=paused_ready,
        on_stop=on_stop,
        headless=headless,
        on_session_ready=on_session_ready,
        on_session_stop=on_session_stop,
    )

bl.start_thread = gated_start

orig_open = os.open
orig_write = os.write
seq_fds = set()

def tracked_open(path, flags, mode=0o777):
    fd = orig_open(path, flags, mode)
    if str(path).endswith(".seq"):
        seq_fds.add(fd)
    return fd

def slow_seq_write(fd, data):
    if fd in seq_fds:
        seq_fds.discard(fd)
        pathlib.Path({str(slow_thread_file)!r}).write_text(
            threading.current_thread().name, encoding="utf-8"
        )
        pathlib.Path({str(slow_seq_flag)!r}).write_text("1", encoding="utf-8")
        time.sleep(3.4)
    return orig_write(fd, data)

os.open = tracked_open
os.write = slow_seq_write

client = TestClient(create_app(container), base_url="http://127.0.0.1")
resp = client.post("/api/v1/browser/StopFirstSlow/launch")
assert resp.status_code == 200, resp.text

dl = time.monotonic() + 3.0
while not (pathlib.Path({str(slow_ready_flag)!r}).exists() and pathlib.Path({str(slow_pid_file)!r}).exists()) and time.monotonic() < dl:
    time.sleep(0.01)
assert pathlib.Path({str(slow_ready_flag)!r}).exists()
print(f"ATEXIT_BEGIN {{time.monotonic():.4f}}", flush=True)
"""

    slow_proc = subprocess.run(
        [sys.executable, "-c", slow_script],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert slow_proc.returncode == 0, slow_proc.stderr
    assert slow_seq_flag.exists(), "atexit background claim never entered .seq os.write"
    writer_thread = slow_thread_file.read_text(encoding="utf-8").strip()
    assert writer_thread != "MainThread" and writer_thread.startswith("ronc-claim-"), writer_thread

    begin_line = next(ln for ln in slow_proc.stdout.splitlines() if ln.startswith("ATEXIT_BEGIN "))
    done_line = next(ln for ln in slow_proc.stdout.splitlines() if ln.startswith("ATEXIT_DONE "))
    slow_elapsed = float(done_line.split()[1]) - float(begin_line.split()[1])
    assert slow_elapsed < 2.9, f"atexit blocked on MainThread ({slow_elapsed:.3f}s)"
    assert "Failed to record stop timestamp for StopFirstSlow" in slow_proc.stderr

    slow_pid = int(slow_pid_file.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(slow_pid, 0)
    slow_parsed = json.loads(slow_profiles.read_text(encoding="utf-8"))
    assert slow_parsed["StopFirstSlow"].get("last_stopped_at") is None

    # 2. Fast .seq I/O when atexit finalizer arrives before monitor claim:
    #    atexit backfills both launch and stop timestamps cleanly.
    fast_profiles = tmp_path / "fast_profiles.json"
    fast_data = tmp_path / "fast_data"
    fast_pid_file = tmp_path / "fast_stop_first_child.pid"
    fast_ready_flag = tmp_path / "fast_ready_paused"
    fast_release_flag = tmp_path / "fast_ready_release"

    fast_script = f"""
import atexit, os, pathlib, sys, time
from fastapi.testclient import TestClient
from src.api.app import create_app
from src.core.container import Container
from src.services.browser import process
from src.services.profile import manager as pm_mod

pm_mod.PROFILES_FILE = {str(fast_profiles)!r}
pm_mod.DATA_DIR = {str(fast_data)!r}

atexit.register(lambda: print(f"ATEXIT_DONE {{time.monotonic():.4f}}", flush=True))

container = Container()
pm = container.profile_manager
bl = container.browser_launcher
assert pm.add_profile("StopFirstFast", "", "macos", engine="chrome")

profile_dir = {str(fast_data / "StopFirstFast")!r}
child_code = (
    "import os, pathlib, signal, sys, time\\n"
    "from src.services.browser.lease import profile_lease\\n"
    f"with profile_lease({{profile_dir!r}}):\\n"
    f"    pathlib.Path({str(fast_pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\\n"
    "    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\\n"
    "    print('BROWSER_STARTED', flush=True)\\n"
    "    while True:\\n"
    "        time.sleep(0.05)\\n"
)
process.runner_command = lambda _p: [sys.executable, "-c", child_code]

orig_start = bl.start_thread
def gated_start(profile, log_cb, on_start=None, on_ready=None, on_stop=None, *, headless=None, on_session_ready=None, on_session_stop=None):
    def paused_ready():
        pathlib.Path({str(fast_ready_flag)!r}).write_text("1", encoding="utf-8")
        rel = pathlib.Path({str(fast_release_flag)!r})
        dl = time.monotonic() + 10.0
        while not rel.exists() and time.monotonic() < dl:
            time.sleep(0.01)
        if on_ready:
            on_ready()
    return orig_start(
        profile,
        log_cb,
        on_start=on_start,
        on_ready=paused_ready,
        on_stop=on_stop,
        headless=headless,
        on_session_ready=on_session_ready,
        on_session_stop=on_session_stop,
    )

bl.start_thread = gated_start

client = TestClient(create_app(container), base_url="http://127.0.0.1")
resp = client.post("/api/v1/browser/StopFirstFast/launch")
assert resp.status_code == 200, resp.text

dl = time.monotonic() + 3.0
while not (pathlib.Path({str(fast_ready_flag)!r}).exists() and pathlib.Path({str(fast_pid_file)!r}).exists()) and time.monotonic() < dl:
    time.sleep(0.01)
assert pathlib.Path({str(fast_ready_flag)!r}).exists()
print(f"ATEXIT_BEGIN {{time.monotonic():.4f}}", flush=True)
"""

    fast_proc = subprocess.run(
        [sys.executable, "-c", fast_script],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert fast_proc.returncode == 0, fast_proc.stderr
    b_line = next(ln for ln in fast_proc.stdout.splitlines() if ln.startswith("ATEXIT_BEGIN "))
    d_line = next(ln for ln in fast_proc.stdout.splitlines() if ln.startswith("ATEXIT_DONE "))
    fast_elapsed = float(d_line.split()[1]) - float(b_line.split()[1])
    assert fast_elapsed < 1.5, f"fast atexit backfill took too long ({fast_elapsed:.3f}s)"

    fast_pid = int(fast_pid_file.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(fast_pid, 0)
    fast_parsed = json.loads(fast_profiles.read_text(encoding="utf-8"))
    row = fast_parsed["StopFirstFast"]
    assert row["_session_gen"] == 1
    assert row["_session_stopped"] is True
    assert row["last_launched_at"] is not None
    assert row["last_stopped_at"] is not None
    assert row["last_stopped_at"] >= row["last_launched_at"]


@pytest.mark.skipif(sys.platform == "win32", reason="Fake runner stops via a POSIX SIGTERM handler")
def test_readonly_cookie_export_between_child_exit_and_stop_preserves_stop_timestamp(
    tmp_path, monkeypatch
):
    import json
    import time
    import zipfile

    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.core.container import Container
    from src.services.browser import cookies, process
    from src.services.browser.lease import read_lease_owner
    from src.services.profile import manager as pm_mod

    profiles_file = tmp_path / "profiles.json"
    data_dir = tmp_path / "data"
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(data_dir))
    monkeypatch.setenv("FOXPROFILE_PROFILES_FILE", str(profiles_file))
    monkeypatch.setenv("FOXPROFILE_DATA_DIR", str(data_dir))

    # Real subprocess wrapper invoking cookie_tool._run (real profile_lease + PinnedStorageRoot)
    # with only _open substituted to return 0 cookies without opening a real Chrome engine.
    cookie_tool_fixture = tmp_path / "cookie_tool_fixture.py"
    cookie_tool_fixture.write_text(
        "import asyncio, contextlib, json, sys\n"
        "from src.services.browser import cookie_tool\n"
        "class _Ctx:\n"
        "    async def cookies(self):\n"
        "        return []\n"
        "@contextlib.asynccontextmanager\n"
        "async def _fake_open(_dir, _os, _eng):\n"
        "    yield _Ctx()\n"
        "cookie_tool._open = _fake_open\n"
        "res = asyncio.run(cookie_tool._run(sys.argv[1], sys.argv[2], sys.argv[3], [], sys.argv[4]))\n"
        "print('RESULT:' + json.dumps(res), flush=True)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cookies, "_TOOL", str(cookie_tool_fixture))

    container = Container()
    pm = container.profile_manager
    bl = container.browser_launcher
    assert pm.add_profile("CookieExportRace", "", "macos", engine="chrome")

    profile_dir = str(data_dir / "CookieExportRace")
    child_code = (
        "import signal, sys, time\n"
        "from src.services.browser.lease import profile_lease\n"
        f"with profile_lease({profile_dir!r}):\n"
        "    stop_flag = [False]\n"
        "    signal.signal(signal.SIGTERM, lambda *_: stop_flag.__setitem__(0, True))\n"
        "    print('BROWSER_STARTED', flush=True)\n"
        "    while not stop_flag[0]:\n"
        "        time.sleep(0.01)\n"
    )
    monkeypatch.setattr(process, "runner_command", lambda _p: [sys.executable, "-c", child_code])

    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    try:
        r_launch = client.post("/api/v1/browser/CookieExportRace/launch")
        assert r_launch.status_code == 200, r_launch.text

        dl = time.monotonic() + 3.0
        while pm.profiles["CookieExportRace"].last_launched_at is None and time.monotonic() < dl:
            time.sleep(0.01)
        launch_ts = pm.profiles["CookieExportRace"].last_launched_at
        assert launch_ts is not None
        owner_a = read_lease_owner(profile_dir)
        assert owner_a is not None

        stop_entered = threading.Event()
        release_stop = threading.Event()
        stop_results: list[bool] = []
        orig_record_stop = pm.record_stop

        def gated_record_stop(name, timestamp=None, *, launched_at=None, session_id=None):
            stop_entered.set()
            release_stop.wait(5.0)
            ok = orig_record_stop(
                name, timestamp=timestamp, launched_at=launched_at, session_id=session_id
            )
            stop_results.append(ok)
            return ok

        monkeypatch.setattr(pm, "record_stop", gated_record_stop)

        stop_resp_holder: list[object] = []
        t_stop = threading.Thread(
            target=lambda: stop_resp_holder.append(
                client.post("/api/v1/browser/CookieExportRace/stop")
            ),
            daemon=True,
        )
        t_stop.start()
        assert stop_entered.wait(5.0)

        # Child A has terminated and released its profile_lease; read-only cookie export acquires
        # the real exclusive lease in a separate subprocess without altering .owner.
        r_export = client.get("/api/v1/profiles/CookieExportRace/cookies")
        assert r_export.status_code == 200, r_export.text
        assert r_export.headers.get("X-Cookie-Count") == "0"
        assert read_lease_owner(profile_dir) == owner_a

        release_stop.set()
        t_stop.join(timeout=5.0)
        assert len(stop_resp_holder) == 1
        assert stop_resp_holder[0].status_code == 200
        assert stop_results == [True]

        raw = json.loads(profiles_file.read_text(encoding="utf-8"))
        assert raw["CookieExportRace"]["_session_gen"] == 1
        assert raw["CookieExportRace"]["_session_stopped"] is True
        reloaded = pm_mod.ProfileManager().profiles["CookieExportRace"]
        assert reloaded.last_launched_at == launch_ts
        assert reloaded.last_stopped_at is not None and reloaded.last_stopped_at >= launch_ts
        assert effective_idle_timestamp(reloaded)[1] == "last_stopped_tooltip"

        # Overwrite import rotates _instance_id in profiles.json without touching .owner.
        orig_inst = raw["CookieExportRace"]["_instance_id"]
        overwrite_zip = tmp_path / "overwrite_cookie_race.zip"
        with zipfile.ZipFile(overwrite_zip, "w") as zf:
            zf.writestr(
                "profile.json",
                json.dumps(
                    {
                        "name": "CookieExportRace",
                        "os_type": "macos",
                        "engine": "chrome",
                    }
                ),
            )
        ok_imp, msg_imp = pm_mod.ProfileManager().import_profile(str(overwrite_zip), overwrite=True)
        assert ok_imp, msg_imp
        raw_after = json.loads(profiles_file.read_text(encoding="utf-8"))
        assert raw_after["CookieExportRace"]["_instance_id"] != orig_inst
        assert read_lease_owner(profile_dir) == owner_a
    finally:
        bl.shutdown_all()


def test_transient_claim_timeout_on_launch_recovers_on_stop_after_seq_lease_release(
    tmp_path, monkeypatch
):
    import json
    import subprocess
    import threading
    import time

    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.core.container import Container
    from src.services.browser import process
    from src.services.browser.lease import _lease_file, profile_lease
    from src.services.profile import manager as pm_mod

    profiles_file = tmp_path / "profiles.json"
    data_dir = tmp_path / "data"
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(pm_mod, "_TIMESTAMP_LOCK_TIMEOUT", 0.35)

    container = Container()
    pm = container.profile_manager
    bl = container.browser_launcher
    assert pm.add_profile("SeqRecover", "", "macos", engine="chrome")

    profile_dir = str(data_dir / "SeqRecover")
    seq_path = _lease_file(profiles_file).with_suffix(".seq")
    seq_locked_flag = tmp_path / "seq_locked"

    seq_holder_code = (
        "import pathlib, signal, sys, time\n"
        "from src.services.browser.lease import profile_lease\n"
        f"with profile_lease({str(seq_path)!r}):\n"
        f"    pathlib.Path({str(seq_locked_flag)!r}).write_text('1', encoding='utf-8')\n"
        "    stop = [False]\n"
        "    signal.signal(signal.SIGTERM, lambda *_: stop.__setitem__(0, True))\n"
        "    while not stop[0]:\n"
        "        time.sleep(0.01)\n"
    )
    child_code = (
        "import signal, sys, time\n"
        "from src.services.browser.lease import profile_lease\n"
        f"with profile_lease({profile_dir!r}):\n"
        "    stop = [False]\n"
        "    signal.signal(signal.SIGTERM, lambda *_: stop.__setitem__(0, True))\n"
        "    print('BROWSER_STARTED', flush=True)\n"
        "    while not stop[0]:\n"
        "        time.sleep(0.01)\n"
    )
    monkeypatch.setattr(process, "runner_command", lambda _p: [sys.executable, "-c", child_code])

    claim_threads: list[str] = []
    claim_done_event = threading.Event()
    orig_claim = pm.claim_timestamp_session

    def tracked_claim(name, *, source_id=None, source_seq=None):
        claim_threads.append(threading.current_thread().name)
        try:
            return orig_claim(name, source_id=source_id, source_seq=source_seq)
        finally:
            claim_done_event.set()

    monkeypatch.setattr(pm, "claim_timestamp_session", tracked_claim)

    seq_holder = subprocess.Popen([sys.executable, "-c", seq_holder_code])
    try:
        dl = time.monotonic() + 5.0
        while not seq_locked_flag.exists() and time.monotonic() < dl:
            time.sleep(0.01)
        assert seq_locked_flag.exists(), "seq lease holder did not acquire lease"

        client = TestClient(create_app(container), base_url="http://127.0.0.1")
        r_launch = client.post("/api/v1/browser/SeqRecover/launch")
        assert r_launch.status_code == 200, r_launch.text
        assert claim_done_event.wait(3.0), "monitor claim did not complete timeout attempt"

        mid = pm_mod.ProfileManager().profiles["SeqRecover"]
        assert mid.last_launched_at is None and mid.last_stopped_at is None
        assert len(claim_threads) == 1

        seq_holder.terminate()
        seq_holder.wait(timeout=5.0)
        with profile_lease(seq_path):
            pass

        r_stop = client.post("/api/v1/browser/SeqRecover/stop")
        assert r_stop.status_code == 200, r_stop.text
        assert len(claim_threads) == 2
        assert claim_threads[1].startswith("ronc-claim-")

        raw = json.loads(profiles_file.read_text(encoding="utf-8"))["SeqRecover"]
        assert raw["_session_gen"] == 1
        assert raw["_session_stopped"] is True
        reloaded = pm_mod.ProfileManager().profiles["SeqRecover"]
        assert reloaded.last_launched_at is not None
        assert reloaded.last_stopped_at is not None
        assert reloaded.last_stopped_at >= reloaded.last_launched_at
        assert effective_idle_timestamp(reloaded)[1] == "last_stopped_tooltip"

        # Definitive token=0 remains non-retryable and is never re-claimed on Stop.
        assert pm.add_profile("TokenZeroStay", "", "macos", engine="chrome")
        zero_calls: list[int] = []

        class _ZeroPm:
            timestamp_lock_timeout = 0.35

            def claim_timestamp_session(self, name, *, source_id=None, source_seq=None):
                zero_calls.append(1)
                return 0

            def record_launch(self, name, timestamp=None, *, session_id=None):
                zero_calls.append(2)
                return False

            def record_stop(self, name, timestamp=None, *, launched_at=None, session_id=None):
                zero_calls.append(3)
                return False

        from src.services.browser.launcher import create_session_timestamp_hooks

        on_r, rec_l, rec_s = create_session_timestamp_hooks(_ZeroPm(), bl, "TokenZeroStay")
        on_r(time.time(), 1)
        rec_l()
        rec_s(time.time())
        assert zero_calls.count(1) == 1
    finally:
        if seq_holder.poll() is None:
            seq_holder.kill()
            seq_holder.wait(timeout=5.0)
        bl.shutdown_all()


@pytest.mark.skipif(sys.platform == "win32", reason="os.kill(pid, 0) liveness probe is POSIX-only")
def test_rename_or_delete_and_name_reuse_blocks_stale_unclaimed_and_claimed_callbacks(
    tmp_path, monkeypatch
):
    import json
    import os
    import threading
    import time

    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.core.container import Container
    from src.services.browser import process
    from src.services.browser.lease import profile_lease
    from src.services.profile import manager as pm_mod

    monkeypatch.setattr("src.api.routes.profiles.chrome_prefetch.start", lambda: None)

    profiles_file = tmp_path / "profiles.json"
    data_dir = tmp_path / "data"
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(data_dir))

    container = Container()
    pm = container.profile_manager
    bl = container.browser_launcher
    assert pm.add_profile("FixtureA", "", "macos", engine="chrome")
    assert pm.add_profile("FixtureB", "", "macos", engine="chrome")
    assert pm.add_profile("FixtureC", "", "macos", engine="chrome")
    orig_inst_a = json.loads(profiles_file.read_text(encoding="utf-8"))["FixtureA"]["_instance_id"]

    pid_files = {
        "FixtureA": tmp_path / "child_a.pid",
        "FixtureB": tmp_path / "child_b.pid",
        "FixtureC": tmp_path / "child_c.pid",
    }
    phase_b = {"allow_live": True}

    def make_cmd(profile):
        pfile = pid_files.get(profile.name)
        pid_line = (
            f"    pathlib.Path({str(pfile)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
            if pfile is not None
            else ""
        )
        child_code = (
            "import os, pathlib, signal, sys, time\n"
            "from src.services.browser.lease import profile_lease\n"
            f"with profile_lease({str(data_dir / profile.name)!r}):\n"
            f"{pid_line}"
            "    stop = [False]\n"
            "    signal.signal(signal.SIGTERM, lambda *_: stop.__setitem__(0, True))\n"
            "    print('BROWSER_STARTED', flush=True)\n"
            "    while not stop[0]:\n"
            "        time.sleep(0.01)\n"
        )
        return [sys.executable, "-c", child_code]

    monkeypatch.setattr(process, "runner_command", make_cmd)

    # Gates for Case A (before claim) and Cases B/C (after Launch, before record_stop)
    claim_a_entered = threading.Event()
    claim_a_release = threading.Event()
    claim_a_results: list[int] = []
    launch_a_results: list[bool] = []
    stop_b_entered = threading.Event()
    stop_b_release = threading.Event()
    stop_b_results: list[bool] = []
    stop_c_entered = threading.Event()
    stop_c_release = threading.Event()
    stop_c_results: list[bool] = []

    orig_claim = pm.claim_timestamp_session
    orig_launch = pm.record_launch
    orig_stop = pm.record_stop

    def wrapped_claim(name, *, source_id=None, source_seq=None):
        if name == "FixtureA" and not claim_a_release.is_set():
            claim_a_entered.set()
            claim_a_release.wait(10.0)
            tok = orig_claim(name, source_id=source_id, source_seq=source_seq)
            claim_a_results.append(tok)
            return tok
        return orig_claim(name, source_id=source_id, source_seq=source_seq)

    def wrapped_launch(name, timestamp=None, *, session_id=None):
        ok = orig_launch(name, timestamp=timestamp, session_id=session_id)
        if name == "FixtureA" and not claim_a_results:
            pass
        elif name == "FixtureA" and len(launch_a_results) == 0:
            launch_a_results.append(ok)
        return ok

    def wrapped_stop(name, timestamp=None, *, launched_at=None, session_id=None):
        if name == "FixtureB" and phase_b["allow_live"] and not stop_b_release.is_set():
            stop_b_entered.set()
            stop_b_release.wait(10.0)
            ok = orig_stop(
                name, timestamp=timestamp, launched_at=launched_at, session_id=session_id
            )
            stop_b_results.append(ok)
            return ok
        if name == "FixtureC" and not stop_c_release.is_set():
            stop_c_entered.set()
            stop_c_release.wait(10.0)
            ok = orig_stop(
                name, timestamp=timestamp, launched_at=launched_at, session_id=session_id
            )
            stop_c_results.append(ok)
            return ok
        return orig_stop(name, timestamp=timestamp, launched_at=launched_at, session_id=session_id)

    monkeypatch.setattr(pm, "claim_timestamp_session", wrapped_claim)
    monkeypatch.setattr(pm, "record_launch", wrapped_launch)
    monkeypatch.setattr(pm, "record_stop", wrapped_stop)

    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    try:
        # Case A: Unclaimed callback A -> dead child -> PATCH FixtureA -> RenamedA -> POST FixtureA
        assert client.post("/api/v1/browser/FixtureA/launch").status_code == 200
        assert claim_a_entered.wait(5.0)
        pid_a = int(pid_files["FixtureA"].read_text(encoding="utf-8").strip())
        os.kill(pid_a, 15)
        dl = time.monotonic() + 5.0
        while time.monotonic() < dl:
            try:
                os.kill(pid_a, 0)
            except ProcessLookupError:
                break
            time.sleep(0.01)
        while bl.is_running("FixtureA") and time.monotonic() < dl:
            time.sleep(0.01)
        with profile_lease(str(data_dir / "FixtureA")):
            pass

        r_ren_a = client.patch("/api/v1/profiles/FixtureA", json={"name": "RenamedA"})
        assert r_ren_a.status_code == 200, r_ren_a.text
        r_new_a = client.post(
            "/api/v1/profiles",
            json={"name": "FixtureA", "os_type": "macos", "engine": "chrome", "notes": "fresh A"},
        )
        assert r_new_a.status_code == 201, r_new_a.text

        claim_a_release.set()
        dl = time.monotonic() + 5.0
        while not claim_a_results and time.monotonic() < dl:
            time.sleep(0.01)
        assert claim_a_results == [0]
        assert (
            json.loads(profiles_file.read_text(encoding="utf-8"))["FixtureA"]["_instance_id"]
            != orig_inst_a
        )

        reloaded_a = pm_mod.ProfileManager().profiles["FixtureA"]
        assert reloaded_a.notes == "fresh A"
        assert reloaded_a.last_launched_at is None
        assert reloaded_a.last_stopped_at is None

        # Case B: Claimed Launch A -> gated before record_stop -> PATCH FixtureB -> RenamedB -> POST FixtureB
        assert client.post("/api/v1/browser/FixtureB/launch").status_code == 200
        dl = time.monotonic() + 3.0
        while (
            pm_mod.ProfileManager().profiles["FixtureB"].last_launched_at is None
            and time.monotonic() < dl
        ):
            time.sleep(0.01)
        orig_launch_b = pm_mod.ProfileManager().profiles["FixtureB"].last_launched_at
        assert orig_launch_b is not None

        t_stop_b = threading.Thread(
            target=lambda: client.post("/api/v1/browser/FixtureB/stop"), daemon=True
        )
        t_stop_b.start()
        assert stop_b_entered.wait(5.0)
        dl = time.monotonic() + 5.0
        while bl.is_running("FixtureB") and time.monotonic() < dl:
            time.sleep(0.01)
        with profile_lease(str(data_dir / "FixtureB")):
            pass

        assert (
            client.patch("/api/v1/profiles/FixtureB", json={"name": "RenamedB"}).status_code == 200
        )
        assert (
            client.post(
                "/api/v1/profiles",
                json={
                    "name": "FixtureB",
                    "os_type": "macos",
                    "engine": "chrome",
                    "notes": "fresh B",
                },
            ).status_code
            == 201
        )
        stop_b_release.set()
        t_stop_b.join(timeout=5.0)
        assert stop_b_results == [False]

        reloaded_after_b = pm_mod.ProfileManager()
        assert reloaded_after_b.profiles["FixtureB"].notes == "fresh B"
        assert reloaded_after_b.profiles["FixtureB"].last_launched_at is None
        assert reloaded_after_b.profiles["FixtureB"].last_stopped_at is None
        assert reloaded_after_b.profiles["RenamedB"].last_launched_at == orig_launch_b

        # Case C: Claimed Launch A -> gated before record_stop -> DELETE FixtureC -> POST FixtureC
        assert client.post("/api/v1/browser/FixtureC/launch").status_code == 200
        dl = time.monotonic() + 3.0
        while (
            pm_mod.ProfileManager().profiles["FixtureC"].last_launched_at is None
            and time.monotonic() < dl
        ):
            time.sleep(0.01)
        t_stop_c = threading.Thread(
            target=lambda: client.post("/api/v1/browser/FixtureC/stop"), daemon=True
        )
        t_stop_c.start()
        assert stop_c_entered.wait(5.0)
        dl = time.monotonic() + 5.0
        while bl.is_running("FixtureC") and time.monotonic() < dl:
            time.sleep(0.01)
        with profile_lease(str(data_dir / "FixtureC")):
            pass

        assert client.delete("/api/v1/profiles/FixtureC").status_code == 200
        assert (
            client.post(
                "/api/v1/profiles",
                json={
                    "name": "FixtureC",
                    "os_type": "macos",
                    "engine": "chrome",
                    "notes": "fresh C",
                },
            ).status_code
            == 201
        )
        stop_c_release.set()
        t_stop_c.join(timeout=5.0)
        assert stop_c_results == [False]

        reloaded_after_c = pm_mod.ProfileManager().profiles["FixtureC"]
        assert reloaded_after_c.notes == "fresh C"
        assert reloaded_after_c.last_launched_at is None
        assert reloaded_after_c.last_stopped_at is None

        # Case D: Positive control — fresh session on recreated FixtureA and FixtureB persists cleanly
        phase_b["allow_live"] = False
        for pname in ("FixtureA", "FixtureB"):
            assert client.post(f"/api/v1/browser/{pname}/launch").status_code == 200
            dl = time.monotonic() + 3.0
            while (
                pm_mod.ProfileManager().profiles[pname].last_launched_at is None
                and time.monotonic() < dl
            ):
                time.sleep(0.01)
            assert client.post(f"/api/v1/browser/{pname}/stop").status_code == 200
            fresh_prof = pm_mod.ProfileManager().profiles[pname]
            assert fresh_prof.last_launched_at is not None
            assert fresh_prof.last_stopped_at is not None
            assert fresh_prof.last_stopped_at >= fresh_prof.last_launched_at
            assert effective_idle_timestamp(fresh_prof)[1] == "last_stopped_tooltip"
    finally:
        claim_a_release.set()
        stop_b_release.set()
        stop_c_release.set()
        bl.shutdown_all()


def test_owner_marker_write_failure_rolls_back_rename_delete_and_import_and_save_failure_restores_owner(
    tmp_path, monkeypatch
):
    import errno
    import json
    import zipfile
    from pathlib import Path

    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.core.config import find_pending_delete_entries
    from src.core.container import Container
    from src.services.browser import lease as lease_mod
    from src.services.browser.lease import read_lease_owner, write_lease_owner
    from src.services.profile import manager as pm_mod

    monkeypatch.setattr("src.api.routes.profiles.chrome_prefetch.start", lambda: None)

    profiles_file = tmp_path / "profiles.json"
    data_dir = tmp_path / "data"
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(data_dir))

    container = Container()
    pm = container.profile_manager
    bl = container.browser_launcher

    assert pm.add_profile("RenErr", "", "macos", engine="chrome")
    assert pm.add_profile("DelErr", "", "macos", engine="chrome")
    assert pm.add_profile("ImpErr", "", "macos", engine="chrome", notes="orig imp note")
    assert pm.add_profile("DelNoneOwner", "", "macos", engine="chrome")

    for pname in ("RenErr", "DelErr", "ImpErr", "DelNoneOwner"):
        sample = data_dir / pname / "sample.txt"
        sample.write_text(f"data-{pname}", encoding="utf-8")

    orig_ren_owner = "orig-ren-owner"
    orig_del_owner = "orig-del-owner"
    orig_imp_owner = "orig-imp-owner"
    write_lease_owner(str(data_dir / "RenErr"), orig_ren_owner)
    write_lease_owner(str(data_dir / "DelErr"), orig_del_owner)
    write_lease_owner(str(data_dir / "ImpErr"), orig_imp_owner)
    assert read_lease_owner(str(data_dir / "DelNoneOwner")) is None

    initial_raw = json.loads(profiles_file.read_text(encoding="utf-8"))
    orig_inst = {
        pname: initial_raw[pname]["_instance_id"]
        for pname in ("RenErr", "DelErr", "ImpErr", "DelNoneOwner")
    }

    imp_zip = tmp_path / "imp_err_overwrite.zip"
    with zipfile.ZipFile(imp_zip, "w") as zf:
        zf.writestr(
            "profile.json",
            json.dumps(
                {
                    "name": "ImpErr",
                    "os_type": "macos",
                    "engine": "chrome",
                    "notes": "archive new note",
                }
            ),
        )
        zf.writestr("data/sample.txt", "archive-sample")

    # Poison BOTH save_profiles and write_lease_owner with ENOSPC; mutations must never call write_lease_owner.
    fail_enospc = [True]
    write_owner_calls: list[tuple[str, str]] = []
    orig_write_owner = lease_mod.write_lease_owner
    orig_save = pm.save_profiles

    def failing_write_owner(profile_dir, owner):
        write_owner_calls.append((str(profile_dir), str(owner)))
        if fail_enospc[0]:
            raise OSError(errno.ENOSPC, "No space left on device")
        return orig_write_owner(profile_dir, owner)

    def failing_save(*, strict=False):
        if fail_enospc[0]:
            raise OSError(errno.ENOSPC, "disk full")
        return orig_save(strict=strict)

    monkeypatch.setattr(lease_mod, "write_lease_owner", failing_write_owner)
    monkeypatch.setattr(pm, "save_profiles", failing_save)

    client = TestClient(
        create_app(container), base_url="http://127.0.0.1", raise_server_exceptions=False
    )
    try:
        # Part 1A: Rename fails on double ENOSPC -> HTTP 500, JSON + dir + _instance_id + .owner stay rolled back
        r_ren_fail = client.patch("/api/v1/profiles/RenErr", json={"name": "RenErrNew"})
        assert r_ren_fail.status_code == 500
        reloaded = pm_mod.ProfileManager()
        assert "RenErr" in reloaded.profiles and "RenErrNew" not in reloaded.profiles
        assert (data_dir / "RenErr" / "sample.txt").read_text(encoding="utf-8") == "data-RenErr"
        assert not (data_dir / "RenErrNew").exists()
        assert read_lease_owner(str(data_dir / "RenErr")) == orig_ren_owner
        assert (
            json.loads(profiles_file.read_text(encoding="utf-8"))["RenErr"]["_instance_id"]
            == orig_inst["RenErr"]
        )

        # Part 1B: Delete fails on double ENOSPC -> HTTP 500, JSON + data dir + .owner (and None owner) intact, no staged pending delete
        r_del_fail = client.delete("/api/v1/profiles/DelErr")
        assert r_del_fail.status_code == 500
        reloaded = pm_mod.ProfileManager()
        assert "DelErr" in reloaded.profiles
        assert (data_dir / "DelErr" / "sample.txt").read_text(encoding="utf-8") == "data-DelErr"
        assert (
            find_pending_delete_entries(
                Path(data_dir),
                "DelErr",
                known_profiles=tuple(reloaded.profiles.keys()),
                profiles_file=str(profiles_file),
            )
            == []
        )
        assert read_lease_owner(str(data_dir / "DelErr")) == orig_del_owner

        assert client.delete("/api/v1/profiles/DelNoneOwner").status_code == 500
        assert read_lease_owner(str(data_dir / "DelNoneOwner")) is None
        assert (data_dir / "DelNoneOwner" / "sample.txt").read_text(
            encoding="utf-8"
        ) == "data-DelNoneOwner"

        # Part 1C: Import overwrite fails on double ENOSPC -> HTTP 500, notes + sample dir + .owner intact
        r_imp_fail = client.post(
            "/api/v1/profiles/import",
            json={"zip_path": str(imp_zip), "overwrite": True},
        )
        assert r_imp_fail.status_code == 500
        reloaded = pm_mod.ProfileManager()
        assert reloaded.profiles["ImpErr"].notes == "orig imp note"
        assert (data_dir / "ImpErr" / "sample.txt").read_text(encoding="utf-8") == "data-ImpErr"
        assert read_lease_owner(str(data_dir / "ImpErr")) == orig_imp_owner
        assert write_owner_calls == []

        # Clear ENOSPC fault and confirm all retries return 200, rotate _instance_id, and leave .owner untouched
        fail_enospc[0] = False
        assert (
            client.patch("/api/v1/profiles/RenErr", json={"name": "RenErrNew"}).status_code == 200
        )
        assert client.delete("/api/v1/profiles/DelErr").status_code == 200
        assert client.delete("/api/v1/profiles/DelNoneOwner").status_code == 200
        r_imp_ok = client.post(
            "/api/v1/profiles/import",
            json={"zip_path": str(imp_zip), "overwrite": True},
        )
        assert r_imp_ok.status_code == 200 and r_imp_ok.json()["success"] is True

        raw_ok = json.loads(profiles_file.read_text(encoding="utf-8"))
        reloaded_ok = pm_mod.ProfileManager()
        assert "RenErrNew" in reloaded_ok.profiles and "RenErr" not in reloaded_ok.profiles
        assert raw_ok["RenErrNew"]["_instance_id"] != orig_inst["RenErr"]
        assert read_lease_owner(str(data_dir / "RenErr")) == orig_ren_owner
        assert "DelErr" not in reloaded_ok.profiles and not (data_dir / "DelErr").exists()
        assert "DelNoneOwner" not in reloaded_ok.profiles
        assert (
            find_pending_delete_entries(
                Path(data_dir),
                "DelErr",
                known_profiles=tuple(reloaded_ok.profiles.keys()),
                profiles_file=str(profiles_file),
            )
            == []
        )
        assert read_lease_owner(str(data_dir / "DelErr")) == orig_del_owner
        assert read_lease_owner(str(data_dir / "DelNoneOwner")) is None
        assert reloaded_ok.profiles["ImpErr"].notes == "archive new note"
        assert (data_dir / "ImpErr" / "sample.txt").read_text(encoding="utf-8") == "archive-sample"
        assert raw_ok["ImpErr"]["_instance_id"] != orig_inst["ImpErr"]
        assert read_lease_owner(str(data_dir / "ImpErr")) == orig_imp_owner
        assert write_owner_calls == []
    finally:
        bl.shutdown_all()


@pytest.mark.skipif(sys.platform == "win32", reason="os.kill(pid, 0) liveness probe is POSIX-only")
def test_cross_process_owner_write_enospc_rolls_back_and_retry_blocks_stale_callback(
    tmp_path, monkeypatch
):
    import json
    import os
    import subprocess
    import sys
    import time
    import zipfile
    from pathlib import Path

    from src.core.config import find_pending_delete_entries
    from src.services.browser.lease import profile_lease, read_lease_owner
    from src.services.profile import manager as pm_mod

    profiles_file = tmp_path / "profiles.json"
    data_dir = tmp_path / "data"
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(data_dir))

    pm_init = pm_mod.ProfileManager()
    assert pm_init.add_profile("CrossRen", "", "macos", engine="chrome")
    assert pm_init.add_profile("CrossImp", "", "macos", engine="chrome", notes="orig-imp-note")
    assert pm_init.add_profile("CrossDel", "", "macos", engine="chrome")

    target_names = ("CrossRen", "CrossImp", "CrossDel")
    for pname in target_names:
        (data_dir / pname / "sample.txt").write_text(f"data-{pname}", encoding="utf-8")

    imp_zip = tmp_path / "cross_imp_overwrite.zip"
    with zipfile.ZipFile(imp_zip, "w") as zf:
        zf.writestr(
            "profile.json",
            json.dumps(
                {
                    "name": "CrossImp",
                    "os_type": "macos",
                    "engine": "chrome",
                    "notes": "archive-new-note",
                }
            ),
        )
        zf.writestr("data/sample.txt", "archive-sample")

    claim_release_flag = tmp_path / "a_claim_release"

    proc_a_script = f"""
import json, pathlib, sys, threading, time
from fastapi.testclient import TestClient
from src.api.app import create_app
from src.api.routes import profiles as prof_routes
from src.core.container import Container
from src.services.browser import process
from src.services.profile import manager as pm_mod

pm_mod.PROFILES_FILE = {str(profiles_file)!r}
pm_mod.DATA_DIR = {str(data_dir)!r}
pm_mod._TIMESTAMP_LOCK_TIMEOUT = 15.0
prof_routes.chrome_prefetch.start = lambda: None

def _runner_cmd(profile):
    pdir = str(pathlib.Path({str(data_dir)!r}) / profile.name)
    pid_path = str(pathlib.Path({str(tmp_path)!r}) / f"child_{{profile.name}}.pid")
    child_code = (
        "import os, pathlib, signal, sys, time\\n"
        "from src.services.browser.lease import profile_lease\\n"
        f"with profile_lease({{pdir!r}}):\\n"
        f"    pathlib.Path({{pid_path!r}}).write_text(str(os.getpid()), encoding='utf-8')\\n"
        "    stop_flag = [False]\\n"
        "    signal.signal(signal.SIGTERM, lambda *_: stop_flag.__setitem__(0, True))\\n"
        "    print('BROWSER_STARTED', flush=True)\\n"
        "    while not stop_flag[0]:\\n"
        "        time.sleep(0.01)\\n"
    )
    return [sys.executable, "-c", child_code]

process.runner_command = _runner_cmd

container = Container()
pm = container.profile_manager
orig_claim = pm.claim_timestamp_session
orig_launch = pm.record_launch
orig_stop = pm.record_stop
state_lock = threading.Lock()
targets = {list(target_names)!r}
claim_results = {{name: [] for name in targets}}
launch_results = {{name: [] for name in targets}}
stop_results = {{name: [] for name in targets}}

def gated_claim(name, *, source_id=None, source_seq=None):
    (pathlib.Path({str(tmp_path)!r}) / f"entered_{{name}}").write_text("1", encoding="utf-8")
    rel = pathlib.Path({str(claim_release_flag)!r})
    deadline = time.monotonic() + 15.0
    while not rel.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    tok = orig_claim(name, source_id=source_id, source_seq=source_seq)
    with state_lock:
        claim_results[name].append(tok)
    return tok

def traced_launch(name, timestamp=None, *, session_id=None):
    ok = orig_launch(name, timestamp=timestamp, session_id=session_id)
    with state_lock:
        launch_results[name].append([session_id, ok])
    return ok

def traced_stop(name, timestamp=None, *, launched_at=None, session_id=None):
    ok = orig_stop(name, timestamp=timestamp, launched_at=launched_at, session_id=session_id)
    with state_lock:
        stop_results[name].append([session_id, ok])
    return ok

pm.claim_timestamp_session = gated_claim
pm.record_launch = traced_launch
pm.record_stop = traced_stop

client = TestClient(create_app(container), base_url="http://127.0.0.1")
for pname in targets:
    r = client.post(f"/api/v1/browser/{{pname}}/launch")
    assert r.status_code == 200, r.text

rel = pathlib.Path({str(claim_release_flag)!r})
deadline = time.monotonic() + 15.0
while not rel.exists() and time.monotonic() < deadline:
    time.sleep(0.01)

deadline = time.monotonic() + 10.0
while time.monotonic() < deadline:
    with state_lock:
        done = all(
            claim_results[n] and launch_results[n] and stop_results[n]
            for n in targets
        )
    if done:
        break
    time.sleep(0.01)

with state_lock:
    payload = {{"claim": claim_results, "launch": launch_results, "stop": stop_results}}
print("A_JSON " + json.dumps(payload), flush=True)
"""

    proc_b_script = f"""
import errno, json, pathlib
from fastapi.testclient import TestClient
from src.api.app import create_app
from src.api.routes import profiles as prof_routes
from src.core.config import find_pending_delete_entries
from src.core.container import Container
from src.services.browser import lease as lease_mod
from src.services.browser.lease import read_lease_owner
from src.services.profile import manager as pm_mod

pm_mod.PROFILES_FILE = {str(profiles_file)!r}
pm_mod.DATA_DIR = {str(data_dir)!r}
prof_routes.chrome_prefetch.start = lambda: None

data_root = pathlib.Path({str(data_dir)!r})
owner_before = {{
    name: read_lease_owner(str(data_root / name))
    for name in {list(target_names)!r}
}}
raw_before = json.loads(pathlib.Path({str(profiles_file)!r}).read_text(encoding="utf-8"))
inst_before = {{name: raw_before[name]["_instance_id"] for name in {list(target_names)!r}}}

fail_enabled = [True]
write_owner_calls = []
orig_write_owner = lease_mod.write_lease_owner

def gated_write_owner(profile_dir, owner):
    write_owner_calls.append((str(profile_dir), str(owner)))
    if fail_enabled[0]:
        raise OSError(errno.ENOSPC, "No space left on device")
    return orig_write_owner(profile_dir, owner)

lease_mod.write_lease_owner = gated_write_owner

container = Container()
pm = container.profile_manager
orig_save = pm.save_profiles

def gated_save(*, strict=False):
    if fail_enabled[0]:
        raise OSError(errno.ENOSPC, "No space left on device")
    return orig_save(strict=strict)

pm.save_profiles = gated_save

bl = container.browser_launcher
client = TestClient(
    create_app(container), base_url="http://127.0.0.1", raise_server_exceptions=False
)
try:
    # Phase 1: Double ENOSPC (save_profiles + write_lease_owner) -> 500 + full rollback
    assert client.patch("/api/v1/profiles/CrossRen", json={{"name": "CrossRenNew"}}).status_code == 500
    reloaded = pm_mod.ProfileManager()
    assert "CrossRen" in reloaded.profiles and "CrossRenNew" not in reloaded.profiles
    assert read_lease_owner(str(data_root / "CrossRen")) == owner_before["CrossRen"]
    assert (
        json.loads(pathlib.Path({str(profiles_file)!r}).read_text(encoding="utf-8"))["CrossRen"][
            "_instance_id"
        ]
        == inst_before["CrossRen"]
    )
    assert (
        client.post(
            "/api/v1/profiles",
            json={{"name": "CrossRen", "os_type": "macos", "engine": "chrome"}},
        ).status_code
        == 409
    )

    assert (
        client.post(
            "/api/v1/profiles/import",
            json={{"zip_path": {str(imp_zip)!r}, "overwrite": True}},
        ).status_code
        == 500
    )
    reloaded = pm_mod.ProfileManager()
    assert reloaded.profiles["CrossImp"].notes == "orig-imp-note"
    assert (data_root / "CrossImp" / "sample.txt").read_text(encoding="utf-8") == "data-CrossImp"
    assert read_lease_owner(str(data_root / "CrossImp")) == owner_before["CrossImp"]

    assert client.delete("/api/v1/profiles/CrossDel").status_code == 500
    reloaded = pm_mod.ProfileManager()
    assert "CrossDel" in reloaded.profiles
    assert (data_root / "CrossDel" / "sample.txt").read_text(encoding="utf-8") == "data-CrossDel"
    assert (
        find_pending_delete_entries(
            data_root,
            "CrossDel",
            known_profiles=tuple(reloaded.profiles.keys()),
            profiles_file={str(profiles_file)!r},
        )
        == []
    )
    assert read_lease_owner(str(data_root / "CrossDel")) == owner_before["CrossDel"]
    assert write_owner_calls == []

    # Phase 2: Clear ENOSPC -> retries succeed (200/201), rotate _instance_id, keep .owner intact
    fail_enabled[0] = False

    assert client.patch("/api/v1/profiles/CrossRen", json={{"name": "CrossRenNew"}}).status_code == 200
    assert read_lease_owner(str(data_root / "CrossRen")) == owner_before["CrossRen"]
    assert (
        client.post(
            "/api/v1/profiles",
            json={{
                "name": "CrossRen",
                "os_type": "macos",
                "engine": "chrome",
                "notes": "fresh-ren",
            }},
        ).status_code
        == 201
    )

    r_imp_ok = client.post(
        "/api/v1/profiles/import",
        json={{"zip_path": {str(imp_zip)!r}, "overwrite": True}},
    )
    assert r_imp_ok.status_code == 200 and r_imp_ok.json()["success"] is True
    assert read_lease_owner(str(data_root / "CrossImp")) == owner_before["CrossImp"]

    assert client.delete("/api/v1/profiles/CrossDel").status_code == 200
    assert read_lease_owner(str(data_root / "CrossDel")) == owner_before["CrossDel"]
    reloaded_del = pm_mod.ProfileManager()
    assert (
        find_pending_delete_entries(
            data_root,
            "CrossDel",
            known_profiles=tuple(reloaded_del.profiles.keys()),
            profiles_file={str(profiles_file)!r},
        )
        == []
    )
    assert (
        client.post(
            "/api/v1/profiles",
            json={{
                "name": "CrossDel",
                "os_type": "macos",
                "engine": "chrome",
                "notes": "fresh-del",
            }},
        ).status_code
        == 201
    )
    raw_after = json.loads(pathlib.Path({str(profiles_file)!r}).read_text(encoding="utf-8"))
    assert raw_after["CrossRenNew"]["_instance_id"] != inst_before["CrossRen"]
    assert raw_after["CrossRen"]["_instance_id"] != inst_before["CrossRen"]
    assert raw_after["CrossImp"]["_instance_id"] != inst_before["CrossImp"]
    assert raw_after["CrossDel"]["_instance_id"] != inst_before["CrossDel"]
    assert write_owner_calls == []
    print("B_OK", flush=True)
finally:
    bl.shutdown_all()
"""

    proc_a = subprocess.Popen(
        [sys.executable, "-c", proc_a_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if all(
                (tmp_path / f"entered_{n}").exists() and (tmp_path / f"child_{n}.pid").exists()
                for n in target_names
            ):
                break
            if proc_a.poll() is not None:
                out_a, err_a = proc_a.communicate()
                raise AssertionError(f"proc_a exited early: {out_a}\n{err_a}")
            time.sleep(0.01)
        for pname in target_names:
            assert (tmp_path / f"entered_{pname}").exists(), f"{pname} never entered gated_claim"
            assert (tmp_path / f"child_{pname}.pid").exists(), f"{pname} never wrote pid"

        owner_a = {pname: read_lease_owner(str(data_dir / pname)) for pname in target_names}
        assert all(owner_a.values()), owner_a

        for pname in target_names:
            pid_a = int((tmp_path / f"child_{pname}.pid").read_text(encoding="utf-8").strip())
            os.kill(pid_a, 15)
            pid_deadline = time.monotonic() + 5.0
            while time.monotonic() < pid_deadline:
                try:
                    os.kill(pid_a, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.01)
            with profile_lease(str(data_dir / pname)):
                pass
            assert read_lease_owner(str(data_dir / pname)) == owner_a[pname]

        proc_b = subprocess.run(
            [sys.executable, "-c", proc_b_script],
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert proc_b.returncode == 0, f"proc_b failed:\n{proc_b.stdout}\n{proc_b.stderr}"
        assert "B_OK" in proc_b.stdout, proc_b.stdout
    finally:
        claim_release_flag.write_text("go", encoding="utf-8")

    out_a, err_a = proc_a.communicate(timeout=20)
    assert proc_a.returncode == 0, err_a
    a_lines = [ln for ln in out_a.splitlines() if ln.startswith("A_JSON ")]
    assert a_lines, out_a
    a_data = json.loads(a_lines[0].split(" ", 1)[1])
    for pname in target_names:
        assert a_data["claim"][pname] == [0], (pname, a_data)
        assert a_data["launch"][pname] == [[0, False]], (pname, a_data)
        assert a_data["stop"][pname] == [[0, False]], (pname, a_data)

    raw = json.loads(profiles_file.read_text(encoding="utf-8"))
    reloaded_final = pm_mod.ProfileManager()
    assert reloaded_final.profiles["CrossRen"].notes == "fresh-ren"
    assert reloaded_final.profiles["CrossImp"].notes == "archive-new-note"
    assert (data_dir / "CrossImp" / "sample.txt").read_text(encoding="utf-8") == "archive-sample"
    assert reloaded_final.profiles["CrossDel"].notes == "fresh-del"
    assert "CrossRenNew" in reloaded_final.profiles

    for pname in (*target_names, "CrossRenNew"):
        prof = reloaded_final.profiles[pname]
        assert prof.last_launched_at is None
        assert prof.last_stopped_at is None
        assert "_session_stopped" not in raw[pname]

    assert (
        find_pending_delete_entries(
            Path(data_dir),
            "CrossDel",
            known_profiles=tuple(reloaded_final.profiles.keys()),
            profiles_file=str(profiles_file),
        )
        == []
    )


@pytest.mark.skipif(sys.platform == "win32", reason="os.kill(pid, 0) liveness probe is POSIX-only")
def test_mid_rename_callback_survives_enospc_rollback_and_double_enospc_and_blocks_on_commit(
    tmp_path, monkeypatch
):
    import json
    import os
    import subprocess
    import sys
    import time

    from src.services.browser.lease import profile_lease, read_lease_owner
    from src.services.profile import manager as pm_mod

    profiles_file = tmp_path / "profiles.json"
    data_dir = tmp_path / "data"
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(data_dir))

    pm_init = pm_mod.ProfileManager()
    assert pm_init.add_profile("MidRoll", "", "macos", engine="chrome", notes="orig-mid-roll")
    assert pm_init.add_profile("MidCommit", "", "macos", engine="chrome", notes="orig-mid-commit")
    assert pm_init.add_profile("PostRoll", "", "macos", engine="chrome", notes="orig-post-roll")
    for pname in ("MidRoll", "MidCommit", "PostRoll"):
        (data_dir / pname / "sample.txt").write_text(f"data-{pname}", encoding="utf-8")

    def _spawn_proc_a(target_name: str, gate_dir):
        gate_dir.mkdir(parents=True, exist_ok=True)
        pdir = str(data_dir / target_name)
        pid_path = str(gate_dir / "child.pid")
        entered_path = str(gate_dir / "claim_entered")
        done_path = str(gate_dir / "claim_done")
        release_path = str(gate_dir / "claim_release")
        script = f"""
import json, pathlib, sys, time
from fastapi.testclient import TestClient
from src.api.app import create_app
from src.api.routes import profiles as prof_routes
from src.core.container import Container
from src.services.browser import process
from src.services.profile import manager as pm_mod

pm_mod.PROFILES_FILE = {str(profiles_file)!r}
pm_mod.DATA_DIR = {str(data_dir)!r}
pm_mod._TIMESTAMP_LOCK_TIMEOUT = 15.0
prof_routes.chrome_prefetch.start = lambda: None

child_code = (
    "import os, pathlib, signal, sys, time\\n"
    "from src.services.browser.lease import profile_lease\\n"
    f"with profile_lease({pdir!r}):\\n"
    f"    pathlib.Path({pid_path!r}).write_text(str(os.getpid()), encoding='utf-8')\\n"
    "    stop_flag = [False]\\n"
    "    signal.signal(signal.SIGTERM, lambda *_: stop_flag.__setitem__(0, True))\\n"
    "    print('BROWSER_STARTED', flush=True)\\n"
    "    while not stop_flag[0]:\\n"
    "        time.sleep(0.01)\\n"
)
process.runner_command = lambda _p: [sys.executable, "-c", child_code]

container = Container()
pm = container.profile_manager
orig_claim = pm.claim_timestamp_session
orig_launch = pm.record_launch
orig_stop = pm.record_stop
claim_results = []
launch_results = []
stop_results = []

def gated_claim(name, *, source_id=None, source_seq=None):
    pathlib.Path({entered_path!r}).write_text("1", encoding="utf-8")
    rel = pathlib.Path({release_path!r})
    dl = time.monotonic() + 15.0
    while not rel.exists() and time.monotonic() < dl:
        time.sleep(0.01)
    tok = orig_claim(name, source_id=source_id, source_seq=source_seq)
    claim_results.append(tok)
    pathlib.Path({done_path!r}).write_text(str(tok), encoding="utf-8")
    return tok

def traced_launch(name, timestamp=None, *, session_id=None):
    ok = orig_launch(name, timestamp=timestamp, session_id=session_id)
    launch_results.append([session_id, ok])
    return ok

def traced_stop(name, timestamp=None, *, launched_at=None, session_id=None):
    ok = orig_stop(name, timestamp=timestamp, launched_at=launched_at, session_id=session_id)
    stop_results.append([session_id, ok])
    return ok

pm.claim_timestamp_session = gated_claim
pm.record_launch = traced_launch
pm.record_stop = traced_stop

client = TestClient(create_app(container), base_url="http://127.0.0.1")
assert client.post("/api/v1/browser/{target_name}/launch").status_code == 200

dl = time.monotonic() + 15.0
while (not launch_results or not stop_results) and time.monotonic() < dl:
    time.sleep(0.01)
print(
    "A_JSON " + json.dumps({{"claim": claim_results, "launch": launch_results, "stop": stop_results}}),
    flush=True,
)
"""
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        dl = time.monotonic() + 15.0
        while not ((gate_dir / "claim_entered").exists() and (gate_dir / "child.pid").exists()):
            if proc.poll() is not None:
                out, err = proc.communicate()
                raise AssertionError(f"proc_a({target_name}) exited early: {out}\n{err}")
            assert time.monotonic() < dl, f"proc_a({target_name}) timed out waiting for gate"
            time.sleep(0.01)
        owner = read_lease_owner(pdir)
        assert owner is not None
        pid = int((gate_dir / "child.pid").read_text(encoding="utf-8").strip())
        os.kill(pid, 15)
        pdl = time.monotonic() + 5.0
        while time.monotonic() < pdl:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.01)
        with profile_lease(pdir):
            pass
        assert read_lease_owner(pdir) == owner
        return proc, owner, gate_dir / "claim_release", gate_dir / "claim_done"

    def _spawn_mid_rename_proc_b(
        src_name: str,
        dst_name: str,
        gate_dir,
        *,
        fail_save_enospc: bool,
        recreate_note: str | None = None,
    ):
        gate_dir.mkdir(parents=True, exist_ok=True)
        paused_path = str(gate_dir / "b_paused")
        release_path = str(gate_dir / "b_release")
        script = f"""
import errno, json, pathlib, time
from fastapi.testclient import TestClient
from src.api.app import create_app
from src.api.routes import profiles as prof_routes
from src.core.container import Container
from src.services.browser import lease as lease_mod
from src.services.profile import manager as pm_mod

pm_mod.PROFILES_FILE = {str(profiles_file)!r}
pm_mod.DATA_DIR = {str(data_dir)!r}
prof_routes.chrome_prefetch.start = lambda: None

write_owner_calls = []
orig_write_owner = lease_mod.write_lease_owner

def guarded_write_owner(profile_dir, owner):
    write_owner_calls.append((str(profile_dir), str(owner)))
    if {fail_save_enospc!r}:
        raise OSError(errno.ENOSPC, "No space left on device")
    return orig_write_owner(profile_dir, owner)

lease_mod.write_lease_owner = guarded_write_owner

container = Container()
pm = container.profile_manager
orig_save = pm.save_profiles
paused_once = [False]

def paused_save(*, strict=False):
    if not paused_once[0]:
        paused_once[0] = True
        pathlib.Path({paused_path!r}).write_text("1", encoding="utf-8")
        rel = pathlib.Path({release_path!r})
        dl = time.monotonic() + 15.0
        while not rel.exists() and time.monotonic() < dl:
            time.sleep(0.01)
        if {fail_save_enospc!r}:
            raise OSError(errno.ENOSPC, "No space left on device")
    return orig_save(strict=strict)

pm.save_profiles = paused_save
bl = container.browser_launcher
client = TestClient(
    create_app(container), base_url="http://127.0.0.1", raise_server_exceptions=False
)
try:
    r = client.patch("/api/v1/profiles/{src_name}", json={{"name": "{dst_name}"}})
    recreate_status = None
    recreate_detail = None
    if not {fail_save_enospc!r} and {recreate_note is not None!r}:
        recreate_dl = time.monotonic() + 2.0
        while True:
            r2 = client.post(
                "/api/v1/profiles",
                json={{
                    "name": "{src_name}",
                    "os_type": "macos",
                    "engine": "chrome",
                    "notes": {recreate_note!r},
                }},
            )
            recreate_status = r2.status_code
            recreate_detail = r2.text
            if (
                recreate_status != 409
                or "Profile/store is busy" not in recreate_detail
                or time.monotonic() >= recreate_dl
            ):
                break
            time.sleep(0.01)
    print(
        "B_JSON "
        + json.dumps(
            {{
                "status": r.status_code,
                "recreate_status": recreate_status,
                "recreate_detail": recreate_detail,
                "write_owner_calls": write_owner_calls,
            }}
        ),
        flush=True,
    )
finally:
    bl.shutdown_all()
"""
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        dl = time.monotonic() + 15.0
        while not (gate_dir / "b_paused").exists():
            if proc.poll() is not None:
                out, err = proc.communicate()
                raise AssertionError(f"proc_b({src_name}) exited early: {out}\n{err}")
            assert time.monotonic() < dl, f"proc_b({src_name}) never paused before save"
            time.sleep(0.01)
        return proc, gate_dir / "b_release"

    # Case 1 (§25.1 #1 + #2): Mid-Rename paused before save_profiles -> callback released -> double ENOSPC rollback -> both timestamps persist
    proc_a1, owner_a1, rel_a1, done_a1 = _spawn_proc_a("MidRoll", tmp_path / "case1_a")
    proc_b1 = None
    rel_b1 = None
    try:
        proc_b1, rel_b1 = _spawn_mid_rename_proc_b(
            "MidRoll", "MidRollNew", tmp_path / "case1_b", fail_save_enospc=True
        )
        rel_a1.write_text("go", encoding="utf-8")
        dl = time.monotonic() + 10.0
        while not done_a1.exists() and time.monotonic() < dl:
            time.sleep(0.01)
        assert done_a1.exists(), "Case 1 Process A never finished claim mid-rename"
        time.sleep(0.05)  # Let record_launch enter store_lease wait before B rolls back.
    finally:
        rel_a1.write_text("go", encoding="utf-8")
        if rel_b1 is not None:
            rel_b1.write_text("go", encoding="utf-8")

    out_b1, err_b1 = proc_b1.communicate(timeout=20)
    assert proc_b1.returncode == 0, err_b1
    b1_data = json.loads(
        [ln for ln in out_b1.splitlines() if ln.startswith("B_JSON ")][0].split(" ", 1)[1]
    )
    assert b1_data["status"] == 500
    assert b1_data["write_owner_calls"] == []

    out_a1, err_a1 = proc_a1.communicate(timeout=20)
    assert proc_a1.returncode == 0, err_a1
    a1_data = json.loads(
        [ln for ln in out_a1.splitlines() if ln.startswith("A_JSON ")][0].split(" ", 1)[1]
    )
    assert a1_data["claim"] == [1]
    assert a1_data["launch"] in ([[1, True]], [[1, False]]), a1_data
    assert a1_data["stop"] == [[1, True]], a1_data

    reloaded_c1 = pm_mod.ProfileManager()
    assert "MidRoll" in reloaded_c1.profiles and "MidRollNew" not in reloaded_c1.profiles
    assert (data_dir / "MidRoll" / "sample.txt").read_text(encoding="utf-8") == "data-MidRoll"
    assert read_lease_owner(str(data_dir / "MidRoll")) == owner_a1
    assert reloaded_c1.profiles["MidRoll"].last_launched_at is not None
    assert reloaded_c1.profiles["MidRoll"].last_stopped_at is not None

    # Case 2 (§25.1 #1 commit control): Mid-Rename paused -> callback claims -> B commits + recreates -> A writes blocked (False/False)
    proc_a2, owner_a2, rel_a2, done_a2 = _spawn_proc_a("MidCommit", tmp_path / "case2_a")
    proc_b2 = None
    rel_b2 = None
    try:
        proc_b2, rel_b2 = _spawn_mid_rename_proc_b(
            "MidCommit",
            "MidCommitNew",
            tmp_path / "case2_b",
            fail_save_enospc=False,
            recreate_note="fresh-commit",
        )
        rel_a2.write_text("go", encoding="utf-8")
        dl = time.monotonic() + 10.0
        while not done_a2.exists() and time.monotonic() < dl:
            time.sleep(0.01)
        assert done_a2.exists(), "Case 2 Process A never finished claim mid-rename"
        time.sleep(0.05)
    finally:
        rel_a2.write_text("go", encoding="utf-8")
        if rel_b2 is not None:
            rel_b2.write_text("go", encoding="utf-8")

    out_b2, err_b2 = proc_b2.communicate(timeout=20)
    assert proc_b2.returncode == 0, err_b2
    b2_data = json.loads(
        [ln for ln in out_b2.splitlines() if ln.startswith("B_JSON ")][0].split(" ", 1)[1]
    )
    assert b2_data["status"] == 200
    assert b2_data["recreate_status"] == 201, b2_data
    assert b2_data["write_owner_calls"] == []

    out_a2, err_a2 = proc_a2.communicate(timeout=20)
    assert proc_a2.returncode == 0, err_a2
    a2_data = json.loads(
        [ln for ln in out_a2.splitlines() if ln.startswith("A_JSON ")][0].split(" ", 1)[1]
    )
    assert all(not ok for _, ok in a2_data["launch"]), a2_data
    assert all(not ok for _, ok in a2_data["stop"]), a2_data

    raw_c2 = json.loads(profiles_file.read_text(encoding="utf-8"))
    reloaded_c2 = pm_mod.ProfileManager()
    assert reloaded_c2.profiles["MidCommit"].notes == "fresh-commit"
    assert reloaded_c2.profiles["MidCommit"].last_launched_at is None
    assert reloaded_c2.profiles["MidCommit"].last_stopped_at is None
    assert "_session_stopped" not in raw_c2["MidCommit"]
    assert read_lease_owner(str(data_dir / "MidCommit")) == owner_a2

    # Case 3 (§25.1 #2 post-rollback callback): Double ENOSPC rollback finishes BEFORE A3 is released -> A3 persists both timestamps
    proc_a3, owner_a3, rel_a3, _done_a3 = _spawn_proc_a("PostRoll", tmp_path / "case3_a")
    proc_b3 = None
    rel_b3 = None
    try:
        proc_b3, rel_b3 = _spawn_mid_rename_proc_b(
            "PostRoll", "PostRollNew", tmp_path / "case3_b", fail_save_enospc=True
        )
        rel_b3.write_text("go", encoding="utf-8")
        out_b3, err_b3 = proc_b3.communicate(timeout=20)
        assert proc_b3.returncode == 0, err_b3
        b3_data = json.loads(
            [ln for ln in out_b3.splitlines() if ln.startswith("B_JSON ")][0].split(" ", 1)[1]
        )
        assert b3_data["status"] == 500
        assert b3_data["write_owner_calls"] == []
    finally:
        if rel_b3 is not None:
            rel_b3.write_text("go", encoding="utf-8")
        rel_a3.write_text("go", encoding="utf-8")

    out_a3, err_a3 = proc_a3.communicate(timeout=20)
    assert proc_a3.returncode == 0, err_a3
    a3_data = json.loads(
        [ln for ln in out_a3.splitlines() if ln.startswith("A_JSON ")][0].split(" ", 1)[1]
    )
    assert a3_data["claim"] and all(tok > 0 for tok in a3_data["claim"]), a3_data
    assert a3_data["launch"] and all(tok > 0 for tok, _ in a3_data["launch"]), a3_data
    assert all(ok for _, ok in a3_data["stop"]), a3_data

    reloaded_c3 = pm_mod.ProfileManager()
    assert "PostRoll" in reloaded_c3.profiles and "PostRollNew" not in reloaded_c3.profiles
    assert (data_dir / "PostRoll" / "sample.txt").read_text(encoding="utf-8") == "data-PostRoll"
    assert read_lease_owner(str(data_dir / "PostRoll")) == owner_a3
    assert reloaded_c3.profiles["PostRoll"].last_launched_at is not None
    assert reloaded_c3.profiles["PostRoll"].last_stopped_at is not None


def test_launcher_nocdp_control_none_and_cleanup(monkeypatch):
    from src.services.browser import process
    from src.services.browser.launcher import BrowserControlError

    bl = BrowserLauncher()
    captured_envs: list[dict[str, str]] = []

    class _FakePopen:
        def __init__(self, stdout_lines=None):
            import io

            self.pid = 999999
            self.stdin = None
            self.stdout = io.StringIO("".join(f"{ln}\n" for ln in (stdout_lines or [])))
            self._rc = None

        def poll(self):
            return self._rc

        def terminate(self):
            self._rc = 0

        def wait(self, timeout=None):
            self._rc = 0
            return 0

    def _fake_popen(_cmd, **kwargs):
        captured_envs.append(dict(kwargs["env"]))
        return _FakePopen()

    monkeypatch.setenv("RONC_NO_CDP", "1")
    monkeypatch.setattr(process.subprocess, "Popen", _fake_popen)
    process.spawn_browser(Profile(name="p1", engine="chrome"), control=True)
    assert "RONC_NO_CDP" not in captured_envs[-1]
    process.spawn_browser(Profile(name="p1", engine="chrome"), control=False)
    assert captured_envs[-1]["RONC_NO_CDP"] == "1"

    # Monitor handles CONTROL:NONE -> 409 no_cdp_mode -> cleans up on stop_profile.
    proc = _FakePopen(["CONTROL:NONE", "BROWSER_STARTED"])
    bl._active_sessions["manual"] = proc
    result = launcher_mod._LaunchResult()
    bl._monitor_process(proc, "manual", lambda _m: None, None, lambda: None, result)
    assert result.settled.is_set() and result.ok is True
    with pytest.raises(BrowserControlError) as exc_info:
        bl.control("manual", "tabs")
    assert exc_info.value.status == 409
    assert exc_info.value.error_code == "no_cdp_mode"
    assert bl.stop_profile("manual") is True
    assert "manual" not in bl._no_control


def test_ui_launch_or_stop_passes_control_false_when_supported(tmp_path):
    from unittest.mock import MagicMock

    pm = MagicMock()
    pm.profiles = {"p": Profile(name="p", engine="chrome")}
    pm.get_data_path.return_value = str(tmp_path / "p")
    state = AppState()

    seen_control: list[object] = []

    class _ModernBL:
        def is_running(self, _n):
            return False

        def start_thread(
            self,
            profile,
            log_callback,
            on_start=None,
            on_ready=None,
            on_stop=None,
            *,
            headless=None,
            control=True,
            on_session_ready=None,
            on_session_stop=None,
        ):
            seen_control.append(control)
            return True

    launch_or_stop("p", pm, _ModernBL(), state, lambda _m: None)
    assert seen_control == [False]

    # Legacy stub without `control` parameter still works.
    seen_legacy: list[str] = []

    class _LegacyBL:
        def is_running(self, _n):
            return False

        def start_thread(
            self,
            profile,
            log_callback,
            on_start=None,
            on_ready=None,
            on_stop=None,
            *,
            on_session_ready=None,
            on_session_stop=None,
        ):
            seen_legacy.append(profile.name)
            return True

    launch_or_stop("p", pm, _LegacyBL(), AppState(), lambda _m: None)
    assert seen_legacy == ["p"]


def test_launcher_ignores_stale_runner_control_after_relaunch():
    import queue
    import threading

    from src.services.browser.launcher import BrowserControlError

    class _StreamFake:
        def __init__(self, q: "queue.Queue[str]"):
            self._q = q
            self.closed = False

        def readline(self) -> str:
            return self._q.get()

        def close(self) -> None:
            self.closed = True

    class _DelayedProc:
        def __init__(self, q: "queue.Queue[str]", pid: int):
            self.pid = pid
            self.stdin = None
            self.stdout = _StreamFake(q)
            self._rc = None

        def poll(self):
            return self._rc

        def terminate(self):
            self._rc = 0

        def wait(self, timeout=None):
            self._rc = 0
            return 0

    bl = BrowserLauncher()

    # Case A: Replacement announces CONTROL:<port>:<token>, then old runner emits CONTROL:NONE.
    q_old_a: queue.Queue[str] = queue.Queue()
    q_new_a: queue.Queue[str] = queue.Queue()
    proc_old_a = _DelayedProc(q_old_a, 1001)
    proc_new_a = _DelayedProc(q_new_a, 1002)

    bl._active_sessions["p1"] = proc_old_a
    t_old_a = threading.Thread(
        target=bl._monitor_process,
        args=(proc_old_a, "p1", lambda _m: None, None, lambda: None, launcher_mod._LaunchResult()),
        daemon=True,
    )
    t_old_a.start()

    assert bl.stop_profile("p1") is True
    bl._active_sessions["p1"] = proc_new_a
    res_new_a = launcher_mod._LaunchResult()
    t_new_a = threading.Thread(
        target=bl._monitor_process,
        args=(proc_new_a, "p1", lambda _m: None, None, lambda: None, res_new_a),
        daemon=True,
    )
    t_new_a.start()
    q_new_a.put("CONTROL:22222:new-tok\n")
    q_new_a.put("BROWSER_STARTED\n")
    q_new_a.put("")
    assert res_new_a.settled.wait(timeout=2.0) and res_new_a.ok is True
    t_new_a.join(timeout=2.0)

    # Deliver stale CONTROL:NONE from the terminated old runner after replacement is live.
    q_old_a.put("CONTROL:NONE\n")
    q_old_a.put("")
    t_old_a.join(timeout=2.0)

    assert bl._controls.get("p1") == (22222, "new-tok")
    assert "p1" not in bl._no_control

    # Case B: Replacement announces CONTROL:NONE, then old runner emits CONTROL:<port>:<token>.
    q_old_b: queue.Queue[str] = queue.Queue()
    q_new_b: queue.Queue[str] = queue.Queue()
    proc_old_b = _DelayedProc(q_old_b, 2001)
    proc_new_b = _DelayedProc(q_new_b, 2002)

    bl.stop_profile("p1")
    bl._active_sessions["p1"] = proc_old_b
    t_old_b = threading.Thread(
        target=bl._monitor_process,
        args=(proc_old_b, "p1", lambda _m: None, None, lambda: None, launcher_mod._LaunchResult()),
        daemon=True,
    )
    t_old_b.start()

    assert bl.stop_profile("p1") is True
    bl._active_sessions["p1"] = proc_new_b
    res_new_b = launcher_mod._LaunchResult()
    t_new_b = threading.Thread(
        target=bl._monitor_process,
        args=(proc_new_b, "p1", lambda _m: None, None, lambda: None, res_new_b),
        daemon=True,
    )
    t_new_b.start()
    q_new_b.put("CONTROL:NONE\n")
    q_new_b.put("BROWSER_STARTED\n")
    q_new_b.put("")
    assert res_new_b.settled.wait(timeout=2.0) and res_new_b.ok is True
    t_new_b.join(timeout=2.0)

    # Deliver stale CONTROL:<port>:<token> from old runner after replacement declared no-CDP.
    q_old_b.put("CONTROL:11111:old-tok\n")
    q_old_b.put("")
    t_old_b.join(timeout=2.0)

    assert "p1" in bl._no_control
    assert "p1" not in bl._controls
    with pytest.raises(BrowserControlError) as exc_info:
        bl.control("p1", "tabs")
    assert exc_info.value.status == 409
    assert exc_info.value.error_code == "no_cdp_mode"


def test_api_launch_forwards_control_query_param(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from chrome_engine.release import FURY_158_VERSION, LEGACY_148_VERSION
    from src.api.app import create_app
    from src.api.routes import browser as browser_route
    from src.core.container import Container

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("RONCPROFILE_HEADLESS", raising=False)
    monkeypatch.setenv("FOXPROFILE_HEADLESS", "false")
    monkeypatch.setattr("src.api.routes.profiles.chrome_prefetch.start", lambda: None)
    monkeypatch.setattr("src.api.routes.profiles.chrome_prefetch.unsupported_reason", lambda: None)
    monkeypatch.setattr(browser_route, "host_platform", lambda: "macos")
    container = Container()
    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    assert client.post("/api/v1/profiles", json={"name": "p", "engine": "chrome"}).status_code in (
        200,
        201,
    )
    assert client.post(
        "/api/v1/profiles", json={"name": "cfx", "engine": "camoufox"}
    ).status_code in (200, 201)
    assert client.post(
        "/api/v1/profiles",
        json={"name": "c148", "engine": "chrome"},
    ).status_code in (200, 201)
    container.profile_manager.profiles["p"].core_version = FURY_158_VERSION
    container.profile_manager.profiles["c148"].core_version = LEGACY_148_VERSION

    seen_controls: list[object] = []

    def _fake_start(profile, _log, **kwargs):
        seen_controls.append(kwargs.get("control"))
        return True

    monkeypatch.setattr(container.browser_launcher, "is_running", lambda _n: False)
    monkeypatch.setattr(container.browser_launcher, "start_thread", _fake_start)
    monkeypatch.setattr(container.browser_launcher, "wait_for_launch", lambda _n, _t: (True, None))

    r_default = client.post("/api/v1/browser/p/launch")
    assert r_default.status_code == 200
    r_manual = client.post("/api/v1/browser/p/launch?control=false")
    assert r_manual.status_code == 200
    assert seen_controls == [None, False]

    # Unsupported No-CDP combinations must fail closed with 400 without calling start_thread,
    # while default control=true / omitted remains allowed.
    for env_headless in ("true", "virtual"):
        monkeypatch.setenv("FOXPROFILE_HEADLESS", env_headless)
        before = len(seen_controls)
        r_bad = client.post("/api/v1/browser/p/launch?control=false")
        assert r_bad.status_code == 400, r_bad.text
        assert len(seen_controls) == before
        assert client.post("/api/v1/browser/p/launch").status_code == 200
        assert client.post("/api/v1/browser/p/launch?control=true").status_code == 200

    monkeypatch.setenv("FOXPROFILE_HEADLESS", "false")
    for unsupported in ("cfx", "c148"):
        before = len(seen_controls)
        r_bad = client.post(f"/api/v1/browser/{unsupported}/launch?control=false")
        assert r_bad.status_code == 400, r_bad.text
        assert len(seen_controls) == before
        assert client.post(f"/api/v1/browser/{unsupported}/launch").status_code == 200

    monkeypatch.setattr(browser_route, "host_platform", lambda: "linux-x64")
    before = len(seen_controls)
    r_non_mac = client.post("/api/v1/browser/p/launch?control=false")
    assert r_non_mac.status_code == 400, r_non_mac.text
    assert len(seen_controls) == before
