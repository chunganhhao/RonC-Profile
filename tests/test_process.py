import asyncio
import contextlib
import json
import os
import pathlib
import signal
import subprocess
import sys
import time
import types

import pytest

from src.models.profile import Profile
from src.services.browser import display, process, runner
from src.services.browser.lease import profile_lease, waiting_lease

linux_only = pytest.mark.skipif(
    not pathlib.Path("/proc/self/stat").exists(), reason="Xvfb records read /proc (Linux)"
)


# --- runner: owns the virtual display -------------------------------------------------


class FakeDisplay:
    instances: list["FakeDisplay"] = []
    fail_on_init = False

    def __init__(self, product=None):
        if FakeDisplay.fail_on_init:
            raise RuntimeError("bad CAMOUCAT_VIRTUAL_DISPLAY_SIZE")
        self.product = product
        self.killed = 0
        self.proc = types.SimpleNamespace(pid=4242)
        FakeDisplay.instances.append(self)

    def get(self):
        return ":99"

    def kill(self):
        self.killed += 1


def _patch_launch(monkeypatch, tmp_path, headless):
    import camoucore.virtdisplay

    FakeDisplay.instances.clear()
    FakeDisplay.fail_on_init = False
    seen = {"config": {}, "records": [], "exe": tmp_path / "camoucat"}
    seen["exe"].write_bytes(b"bin")

    def failing_camoucat(**config):
        seen["config"].update(config)
        raise RuntimeError("bad launch options")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, "HEADLESS", headless)
    monkeypatch.setattr(camoucore.virtdisplay, "VirtualDisplay", FakeDisplay)
    monkeypatch.setattr(runner, "_async_camoucat", failing_camoucat)
    monkeypatch.setattr(runner, "load_or_create", lambda *_, persist=True: {})
    monkeypatch.setattr(
        "src.services.browser.cores.resolve_camoufox_launch_target",
        lambda *_a, **_kw: (seen["exe"], False),
    )
    # No network or cold-cache MMDB lookups in non-geo fixtures.
    monkeypatch.setattr(runner, "exit_ip", lambda *_: "5.6.7.8", raising=False)
    monkeypatch.setattr(
        runner, "_stable_locale_with_region", lambda *_, persist=True: ("en-US", "US")
    )
    monkeypatch.setattr(runner, "pin_geoip_locale", lambda _: None)
    monkeypatch.setattr(runner.xvfb, "sweep_stale", lambda: seen["records"].append("sweep"))
    monkeypatch.setattr(
        runner.xvfb, "record", lambda pid, d: seen["records"].append(("record", pid, d))
    )
    monkeypatch.setattr(runner.xvfb, "clear", lambda: seen["records"].append("clear"))
    return seen


def test_virtual_display_is_stopped_when_the_launch_fails(monkeypatch, tmp_path, capsys):
    seen = _patch_launch(monkeypatch, tmp_path, "virtual")
    assert asyncio.run(runner.run_browser("p", "None", "windows")) == 1

    assert "LAUNCH_FAILED: RuntimeError: bad launch options" in capsys.readouterr().out
    assert seen["config"]["headless"] is False
    assert seen["config"]["virtual_display"] == ":99"
    assert seen["config"]["telemetry"] is False
    assert seen["config"]["executable_path"] == str(seen["exe"])
    assert [d.killed for d in FakeDisplay.instances] == [1]
    assert FakeDisplay.instances[0].product is not None
    assert seen["records"] == ["sweep", ("record", 4242, ":99"), "clear"]


def test_search_policy_is_repaired_before_browser_launch(monkeypatch, tmp_path):
    seen = _patch_launch(monkeypatch, tmp_path, True)

    def repair(executable=""):
        assert not seen["config"]
        assert executable == str(seen["exe"])
        seen["records"].append(("search repaired", executable))

    monkeypatch.setattr(runner, "ensure_google_search", repair)
    assert asyncio.run(runner.run_browser("p", "None", "windows")) == 1
    assert seen["records"] == [("search repaired", str(seen["exe"]))]
    assert seen["config"]["executable_path"] == str(seen["exe"])


def test_virtual_display_setup_error_reports_launch_failed(monkeypatch, tmp_path, capsys):
    _patch_launch(monkeypatch, tmp_path, "virtual")
    FakeDisplay.fail_on_init = True
    assert asyncio.run(runner.run_browser("p", "None", "windows")) == 1
    assert "LAUNCH_FAILED: RuntimeError: bad CAMOUCAT_VIRTUAL_DISPLAY_SIZE" in (
        capsys.readouterr().out
    )


def test_chrome_runner_imports_without_virtdisplay_modules():
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "sys.modules['camoufox.virtdisplay'] = None; "
                "sys.modules['camoucore.virtdisplay'] = None; "
                "import chrome_engine.runner"
            ),
        ],
        cwd=pathlib.Path(process.__file__).resolve().parents[3],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


def test_dead_proxy_fails_before_any_virtual_display(monkeypatch, tmp_path, capsys):
    seen = _patch_launch(monkeypatch, tmp_path, "virtual")

    def dead_proxy(*_):
        raise RuntimeError("Failed to get IP address")

    monkeypatch.setattr(runner, "exit_ip", dead_proxy)
    assert asyncio.run(runner.run_browser("p", "socks5://1.2.3.4:1080", "windows")) == 1
    assert "LAUNCH_FAILED: RuntimeError: Failed to get IP address" in capsys.readouterr().out
    assert FakeDisplay.instances == []
    assert seen["records"] == []


def test_no_virtual_display_outside_virtual_mode(monkeypatch, tmp_path):
    seen = _patch_launch(monkeypatch, tmp_path, True)
    asyncio.run(runner.run_browser("p", "None", "windows"))

    assert FakeDisplay.instances == []
    assert seen["config"]["headless"] is True
    assert "virtual_display" not in seen["config"]
    assert seen["records"] == []


def test_runners_share_the_launcher_session(monkeypatch):
    # A separate session would detach runners from the terminal: no Ctrl+C,
    # and closing the terminal would orphan their browsers.
    captured = {}
    monkeypatch.setattr(process.subprocess, "Popen", lambda args, **kw: captured.update(kw))
    process.spawn_browser(Profile(name="p"))
    assert not captured.get("start_new_session")


@pytest.mark.parametrize("engine", ["chrome", "camoufox"])
def test_runner_releases_profile_after_launcher_is_killed(tmp_path, engine):
    profile_dir = tmp_path / "Thử nghiệm 1"
    (tmp_path / "profiles.json").write_text(
        json.dumps({profile_dir.name: {"engine": engine, "os_type": "macos"}}),
        encoding="utf-8",
    )
    runner_pid_file = tmp_path / "runner.pid"
    ready = tmp_path / "ready"
    saved = tmp_path / "saved"
    child = f"""
import asyncio, sys
from pathlib import Path

if {engine!r} == "chrome":
    from chrome_engine import runner
    entry = lambda: runner._async_main(sys.argv[1:])
else:
    from src.services.browser import runner
    entry = runner._async_main

async def run_browser(*args):
    Path({str(ready)!r}).touch()
    await runner._shutdown.wait()
    Path({str(saved)!r}).write_text("saved session", encoding="utf-8")
    return 0

runner.run_browser = run_browser
sys.exit(asyncio.run(entry()))
"""
    parent_code = f"""
import sys, time
from pathlib import Path
from src.models.profile import Profile
from src.services.browser import process

profile = Profile({profile_dir.name!r}, engine={engine!r}, os_type="macos")
command = process.runner_command(profile)
process.runner_command = lambda _: [sys.executable, "-c", {child!r}, *command[-5:]]
runner = process.spawn_browser(profile)
Path({str(runner_pid_file)!r}).write_text(str(runner.pid), encoding="utf-8")
time.sleep(60)
"""
    parent = subprocess.Popen(
        [sys.executable, "-c", parent_code],
        cwd=pathlib.Path(process.__file__).resolve().parents[3],
        env={
            **os.environ,
            "FOXPROFILE_DATA_DIR": str(tmp_path),
            "FOXPROFILE_PROFILES_FILE": str(tmp_path / "profiles.json"),
        },
    )
    try:
        deadline = time.monotonic() + 15
        while not (ready.exists() and runner_pid_file.exists()) and time.monotonic() < deadline:
            assert parent.poll() is None
            time.sleep(0.01)
        assert ready.exists(), "runner did not start"
        with pytest.raises((BlockingIOError, PermissionError)), profile_lease(profile_dir):
            pass
        parent.kill()
        parent.wait(timeout=5)
        try:
            with waiting_lease(profile_dir, timeout=5):
                assert saved.read_text(encoding="utf-8") == "saved session"
        except (BlockingIOError, PermissionError):
            pytest.fail("runner still holds the profile lease after launcher death")
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=5)
        if not saved.exists() and runner_pid_file.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(runner_pid_file.read_text(encoding="utf-8")), signal.SIGTERM)


# --- display records: platform independent ---------------------------------------------


def test_records_are_a_no_op_without_proc(monkeypatch, tmp_path):
    monkeypatch.setattr(display, "_PROC", tmp_path / "no-proc")
    monkeypatch.setattr(display.tempfile, "gettempdir", lambda: str(tmp_path))
    display.record(os.getpid(), ":5")
    display.clear()
    assert display.stop_for_runner(12345) is False
    assert display.sweep_stale() == 0
    assert list(tmp_path.iterdir()) == []


def test_cleanup_waits_for_the_runner_to_exit(monkeypatch):
    called = []
    monkeypatch.setattr(process.display, "stop_for_runner", called.append)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        process.cleanup(proc)
        assert called == []
    finally:
        proc.kill()
        proc.wait()
    process.cleanup(proc)
    assert called == [proc.pid]


# --- display records: Linux ------------------------------------------------------------

# A stand-in for Xvfb: renames itself (comm) to "Xvfb" and optionally ignores SIGTERM.
_FAKE_XVFB = (
    "import ctypes, signal, sys, time\n"
    "ctypes.CDLL(None).prctl(15, b'Xvfb', 0, 0, 0)\n"
    "if sys.argv[1] == 'stubborn':\n"
    "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "print('ready', flush=True)\n"
    "time.sleep(60)\n"
)


def _spawn(kind="xvfb"):
    if kind == "plain":
        return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    proc = subprocess.Popen(
        [sys.executable, "-c", _FAKE_XVFB, kind], stdout=subprocess.PIPE, text=True
    )
    assert proc.stdout.readline().strip() == "ready"
    return proc


def _dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _write_record(run_dir, runner_pid, runner_start, xvfb_pid, xvfb_start, display_no=99):
    data = {
        "runner": [runner_pid, runner_start],
        "xvfb": [xvfb_pid, xvfb_start],
        "display": display_no,
    }
    path = run_dir / f"{runner_pid}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.fixture
def run_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(display.tempfile, "gettempdir", lambda: str(tmp_path))
    path = display._run_dir()
    assert path is not None
    return path


@pytest.fixture
def procs():
    started = []
    yield started
    for proc in started:
        proc.kill()
        proc.wait()


def _start(pid):
    return display._proc_stat(pid)[1]


def _gone(proc, timeout=5.0):
    deadline = time.monotonic() + timeout
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    return proc.poll() is not None


@linux_only
def test_stop_for_runner_stops_the_recorded_xvfb(run_dir, procs):
    xvfb = _spawn()
    procs.append(xvfb)
    runner_pid = _dead_pid()
    path = _write_record(run_dir, runner_pid, 1, xvfb.pid, _start(xvfb.pid))

    assert display.stop_for_runner(runner_pid) is True
    assert _gone(xvfb)
    assert not path.exists()


def _stubborn_kill(run_dir, procs, lock_pid_of):
    xvfb = _spawn("stubborn")
    procs.append(xvfb)
    runner_pid = _dead_pid()
    display_no = 90000 + os.getpid() % 9000
    lock = pathlib.Path(f"/tmp/.X{display_no}-lock")
    lock.write_text(f"{lock_pid_of(xvfb):10d}\n")
    try:
        _write_record(run_dir, runner_pid, 1, xvfb.pid, _start(xvfb.pid), display_no)
        assert display.stop_for_runner(runner_pid, grace=0.2) is True
        assert _gone(xvfb)
        return lock.exists()
    finally:
        lock.unlink(missing_ok=True)


@linux_only
def test_stubborn_xvfb_is_killed_and_its_display_files_removed(run_dir, procs):
    assert _stubborn_kill(run_dir, procs, lambda xvfb: xvfb.pid) is False


@linux_only
def test_display_files_another_xvfb_took_over_are_kept(run_dir, procs):
    # The number was reused by a new Xvfb between our kill and the cleanup.
    assert _stubborn_kill(run_dir, procs, lambda xvfb: os.getpid()) is True


@linux_only
def test_a_live_runner_keeps_its_xvfb(run_dir, procs):
    # A relaunch reusing the PID, or a cleanup racing a new runner: the record
    # belongs to a process that is still running, so nothing is touched.
    xvfb = _spawn()
    live_runner = _spawn("plain")
    procs += [xvfb, live_runner]
    path = _write_record(
        run_dir, live_runner.pid, _start(live_runner.pid), xvfb.pid, _start(xvfb.pid)
    )

    assert display.stop_for_runner(live_runner.pid) is False
    assert display.sweep_stale() == 0
    assert xvfb.poll() is None
    assert path.exists()


@linux_only
def test_a_reused_xvfb_pid_is_never_killed(run_dir, procs):
    # The recorded PID now belongs to another Xvfb (another profile's display):
    # its start time differs, so it is left alone and the stale record dropped.
    other_xvfb = _spawn()
    procs.append(other_xvfb)
    runner_pid = _dead_pid()
    path = _write_record(run_dir, runner_pid, 1, other_xvfb.pid, _start(other_xvfb.pid) - 1)

    assert display.stop_for_runner(runner_pid) is False
    assert other_xvfb.poll() is None
    assert not path.exists()


@linux_only
def test_a_process_that_is_not_xvfb_is_never_killed(run_dir, procs):
    plain = _spawn("plain")
    procs.append(plain)
    runner_pid = _dead_pid()
    _write_record(run_dir, runner_pid, 1, plain.pid, _start(plain.pid))

    assert display.stop_for_runner(runner_pid) is False
    assert plain.poll() is None


@linux_only
def test_sweep_stops_only_xvfbs_of_dead_runners(run_dir, procs):
    orphan, kept = _spawn(), _spawn()
    live_runner = _spawn("plain")
    procs += [orphan, kept, live_runner]
    _write_record(run_dir, _dead_pid(), 1, orphan.pid, _start(orphan.pid))
    _write_record(run_dir, live_runner.pid, _start(live_runner.pid), kept.pid, _start(kept.pid))
    (run_dir / "777.json").write_text("{broken", encoding="utf-8")
    (run_dir / f".{_dead_pid()}.tmp").write_text("{", encoding="utf-8")
    (run_dir / f".{live_runner.pid}.tmp").write_text("{", encoding="utf-8")

    assert display.sweep_stale() == 1
    assert _gone(orphan)
    assert kept.poll() is None
    assert sorted(p.name for p in run_dir.iterdir()) == [
        f".{live_runner.pid}.tmp",
        f"{live_runner.pid}.json",
    ]


@linux_only
def test_record_and_clear_round_trip(run_dir, procs):
    xvfb = _spawn()
    procs.append(xvfb)
    display.record(xvfb.pid, ":42")
    path = run_dir / f"{os.getpid()}.json"
    rec = display._load(path)
    assert rec["runner"] == (os.getpid(), _start(os.getpid()))
    assert rec["xvfb"] == (xvfb.pid, _start(xvfb.pid))
    assert rec["display"] == 42
    display.clear()
    assert not path.exists()


@linux_only
def test_a_run_dir_others_can_read_is_not_trusted(monkeypatch, tmp_path):
    monkeypatch.setattr(display.tempfile, "gettempdir", lambda: str(tmp_path))
    path = tmp_path / f"foxprofile-{os.getuid()}"
    path.mkdir(mode=0o755)
    path.chmod(0o755)
    assert display._run_dir() is None


def test_terminate_on_win32_closes_stdin_before_terminate(monkeypatch):
    events = []

    class FakeStdin:
        def close(self):
            events.append("stdin_close")

    class FakeProc:
        def __init__(self, *, timeout_on_eof=False):
            self.stdin = FakeStdin()
            self.pid = 4242
            self.timeout_on_eof = timeout_on_eof
            self._rc = None

        def poll(self):
            return self._rc

        def wait(self, timeout=None):
            events.append(("wait", timeout))
            if self.timeout_on_eof and "terminate" not in events:
                raise subprocess.TimeoutExpired("runner", timeout or 0)
            self._rc = 0
            return 0

        def terminate(self):
            events.append("terminate")

        def kill(self):
            events.append("kill")

    monkeypatch.setattr(process.sys, "platform", "win32")
    monkeypatch.setattr(process.display, "stop_for_runner", lambda _pid: False)

    clean = FakeProc(timeout_on_eof=False)
    process.terminate(clean, "win-clean", timeout=5)
    assert events == ["stdin_close", ("wait", 5), "stdin_close"]

    events.clear()
    hung = FakeProc(timeout_on_eof=True)
    process.terminate(hung, "win-hung", timeout=5)
    assert events == ["stdin_close", ("wait", 5), "terminate", ("wait", 1), "stdin_close"]


def test_windows_terminate_handles_proc_without_stdin(monkeypatch):
    events = []

    class NoStdinProc:
        pid = 4243

        def poll(self):
            return 0 if "terminated" in events else None

        def terminate(self):
            events.append("terminated")

        def wait(self, timeout=None):
            events.append(("wait", timeout))
            return 0

    monkeypatch.setattr(process.sys, "platform", "win32")
    monkeypatch.setattr(process.display, "stop_for_runner", lambda _pid: False)
    process.terminate(NoStdinProc(), "no-stdin", timeout=5)
    assert events == ["terminated", ("wait", 5)]


def test_profile_lease_maps_windows_permission_error_to_blocking_io(monkeypatch, tmp_path):
    import sys
    import types

    from src.services.browser import lease as lease_mod

    fake_msvcrt = types.SimpleNamespace(
        LK_NBLCK=1,
        LK_UNLCK=2,
        locking=lambda _fd, _mode, _nbytes: (_ for _ in ()).throw(
            PermissionError(13, "Permission denied")
        ),
    )
    lease_file = tmp_path / "leases" / "test.lock"
    lease_file.parent.mkdir()
    monkeypatch.setattr(lease_mod, "_lease_file", lambda _profile_dir: lease_file)
    monkeypatch.setattr(lease_mod.os, "name", "nt")
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    with pytest.raises(BlockingIOError), profile_lease(tmp_path / "prof"):
        pass


# --- raise_open_file_limit -------------------------------------------------------------


@pytest.mark.parametrize(
    ("hard", "infinity"),
    [
        (9223372036854775807, 9223372036854775807),
        (-1, -1),
    ],
)
def test_raise_open_file_limit_raises_from_256_when_hard_unlimited(monkeypatch, hard, infinity):
    calls = []
    fake = types.SimpleNamespace(
        RLIMIT_NOFILE=7,
        RLIM_INFINITY=infinity,
        getrlimit=lambda _res: (256, hard),
        setrlimit=lambda res, val: calls.append((res, val)),
    )
    monkeypatch.setitem(sys.modules, "resource", fake)

    assert process.raise_open_file_limit() == 16384
    assert calls == [(7, (16384, hard))]


def test_raise_open_file_limit_caps_at_hard_limit(monkeypatch):
    calls = []
    fake = types.SimpleNamespace(
        RLIMIT_NOFILE=7,
        RLIM_INFINITY=-1,
        getrlimit=lambda _res: (256, 4096),
        setrlimit=lambda res, val: calls.append((res, val)),
    )
    monkeypatch.setitem(sys.modules, "resource", fake)

    assert process.raise_open_file_limit() == 4096
    assert calls == [(7, (4096, 4096))]


@pytest.mark.parametrize(
    ("soft", "infinity"),
    [
        (65536, -1),
        (-1, -1),
        (9223372036854775807, 9223372036854775807),
    ],
)
def test_raise_open_file_limit_does_not_lower_high_or_unlimited_soft(monkeypatch, soft, infinity):
    calls = []
    fake = types.SimpleNamespace(
        RLIMIT_NOFILE=7,
        RLIM_INFINITY=infinity,
        getrlimit=lambda _res: (soft, infinity),
        setrlimit=lambda res, val: calls.append((res, val)),
    )
    monkeypatch.setitem(sys.modules, "resource", fake)

    assert process.raise_open_file_limit() == soft
    assert calls == []


def test_raise_open_file_limit_falls_back_on_value_error(monkeypatch):
    attempts = []

    def fake_setrlimit(res, val):
        attempts.append((res, val))
        if val[0] == 16384:
            raise ValueError("exceeds kernel cap")

    fake = types.SimpleNamespace(
        RLIMIT_NOFILE=7,
        RLIM_INFINITY=-1,
        getrlimit=lambda _res: (256, -1),
        setrlimit=fake_setrlimit,
    )
    monkeypatch.setitem(sys.modules, "resource", fake)

    assert process.raise_open_file_limit() == 10240
    assert attempts == [(7, (16384, -1)), (7, (10240, -1))]


def test_raise_open_file_limit_returns_soft_when_all_candidates_fail(monkeypatch):
    attempts = []

    def fake_setrlimit(_res, val):
        attempts.append(val[0])
        raise OSError("not permitted")

    fake = types.SimpleNamespace(
        RLIMIT_NOFILE=7,
        RLIM_INFINITY=-1,
        getrlimit=lambda _res: (256, -1),
        setrlimit=fake_setrlimit,
    )
    monkeypatch.setitem(sys.modules, "resource", fake)

    assert process.raise_open_file_limit() == 256
    assert attempts == [16384, 10240, 4096]


def test_raise_open_file_limit_returns_none_without_resource(monkeypatch):
    monkeypatch.setitem(sys.modules, "resource", None)
    assert process.raise_open_file_limit() is None


def test_raise_open_file_limit_returns_none_on_getrlimit_error(monkeypatch):
    def fake_getrlimit(_res):
        raise OSError("not permitted")

    fake = types.SimpleNamespace(
        RLIMIT_NOFILE=7,
        RLIM_INFINITY=-1,
        getrlimit=fake_getrlimit,
        setrlimit=lambda _res, _val: None,
    )
    monkeypatch.setitem(sys.modules, "resource", fake)

    assert process.raise_open_file_limit() is None


@pytest.mark.skipif(sys.platform == "win32", reason="RLIMIT_NOFILE is POSIX-only")
def test_raise_open_file_limit_raises_real_subprocess_limit():
    import resource

    script = "\n".join(
        [
            "import resource",
            "from src.services.browser.process import raise_open_file_limit",
            "soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)",
            "if soft > 256:",
            "    resource.setrlimit(resource.RLIMIT_NOFILE, (256, hard))",
            "got = raise_open_file_limit()",
            "after = resource.getrlimit(resource.RLIMIT_NOFILE)[0]",
            "print(f'{got}:{after}:{hard}')",
        ]
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=process._PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    got, after, hard = (int(part) for part in proc.stdout.strip().split(":"))
    assert got == after
    if hard in (resource.RLIM_INFINITY, -1) or hard >= 16384:
        assert after in (16384, 10240, 4096)
        assert after > 256
    else:
        assert after >= min(4096, hard)


# --- watch_launcher: win32 handle duplication ------------------------------------------


def test_watch_launcher_win32_uses_duplicated_handle_and_closes(monkeypatch):
    import ctypes

    events: list[str] = []
    peek_calls = 0

    class FakeKernel32:
        def PeekNamedPipe(self, handle, _buf, _size, _read, avail_ref, _left):
            nonlocal peek_calls
            assert handle == 987
            peek_calls += 1
            if peek_calls == 1:
                events.append("peek_idle")
                ctypes.cast(avail_ref, ctypes.POINTER(ctypes.c_uint32))[0] = 0
                return 1
            if peek_calls == 2:
                events.append("peek_avail")
                ctypes.cast(avail_ref, ctypes.POINTER(ctypes.c_uint32))[0] = 4
                return 1
            events.append("peek_eof")
            ctypes.cast(avail_ref, ctypes.POINTER(ctypes.c_uint32))[0] = 0
            return 0

        def ReadFile(self, handle, _buf, size, nread_ref, _overlapped):
            assert handle == 987
            assert size == 4
            events.append("read_chunk")
            ctypes.cast(nread_ref, ctypes.POINTER(ctypes.c_uint32))[0] = 4
            return 1

        def CloseHandle(self, handle):
            assert handle == 987
            events.append("close")
            return 1

    def fake_open(fd):
        assert fd == 0
        events.append("dup_sync")
        return FakeKernel32(), 987

    def forbid_os_read(*_args, **_kwargs):
        raise AssertionError("os.read must not be called on win32")

    monkeypatch.setenv(process._LAUNCHER_PIPE, "1")
    monkeypatch.setattr(process.sys, "platform", "win32")
    monkeypatch.setattr(process.sys, "stdin", types.SimpleNamespace(fileno=lambda: 0))
    monkeypatch.setattr(process, "_open_win32_pipe_handle", fake_open)
    monkeypatch.setattr(process.os, "read", forbid_os_read)

    async def _run():
        shutdown = asyncio.Event()
        assert process.watch_launcher(shutdown) is True
        # Handle duplication must happen synchronously before returning.
        assert events[0] == "dup_sync"
        await asyncio.wait_for(shutdown.wait(), timeout=2.0)

    asyncio.run(_run())
    assert events == ["dup_sync", "peek_idle", "peek_avail", "read_chunk", "peek_eof", "close"]


def test_watch_launcher_win32_open_error_sets_shutdown_without_os_read(monkeypatch):
    def fake_open(_fd):
        raise OSError("already closed")

    def forbid_os_read(*_args, **_kwargs):
        raise AssertionError("os.read must not be called on win32")

    monkeypatch.setenv(process._LAUNCHER_PIPE, "1")
    monkeypatch.setattr(process.sys, "platform", "win32")
    monkeypatch.setattr(process.sys, "stdin", types.SimpleNamespace(fileno=lambda: 0))
    monkeypatch.setattr(process, "_open_win32_pipe_handle", fake_open)
    monkeypatch.setattr(process.os, "read", forbid_os_read)

    async def _run():
        shutdown = asyncio.Event()
        assert process.watch_launcher(shutdown) is True
        await asyncio.wait_for(shutdown.wait(), timeout=2.0)

    asyncio.run(_run())
