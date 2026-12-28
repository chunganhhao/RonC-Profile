import asyncio
import os
import pathlib
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import suppress

from ...core.logging import get_logger
from ...models.profile import Profile
from . import display
from .lease import LEASE_OWNER_ENV

logger = get_logger("browser.process")


_PROJECT_ROOT = str(pathlib.Path(__file__).parents[3])
_LAUNCHER_PIPE = "RONC_RUNNER_LAUNCHER_PIPE"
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


def runner_command(profile: Profile) -> list[str]:
    """The runner for the profile's engine; both speak the same stdout protocol."""
    if profile.engine == "chrome":
        runner = ["-m", "chrome_engine.runner"]
    else:
        runner = [os.path.join(pathlib.Path(__file__).parent, "runner.py")]
    command = [
        sys.executable,
        *runner,
        profile.name,
        str(profile.proxy),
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
    lease_owner = uuid.uuid4().hex
    env[LEASE_OWNER_ENV] = lease_owner
    if headless is not None:
        env["FOXPROFILE_HEADLESS"] = "true" if headless else "false"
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


def terminate(proc: subprocess.Popen, name: str, timeout: int = STOP_TIMEOUT_SECONDS) -> None:
    """Gracefully terminate a browser process, force-kill on timeout."""
    if proc.poll() is not None:
        return
    stdin = getattr(proc, "stdin", None)
    try:
        if sys.platform == "win32" and stdin is not None:
            # Close the launcher pipe first so watch_launcher triggers graceful shutdown (WM_CLOSE/Browser.close).
            with suppress(OSError):
                stdin.close()
            try:
                rc = proc.wait(timeout=timeout)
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
        try:
            rc = proc.wait(timeout=1 if sys.platform == "win32" and stdin is not None else timeout)
            if rc in (0, None):
                logger.info("Browser %s terminated gracefully", name)
            else:
                logger.warning(
                    "Browser %s stopped with forced or non-clean exit (code %s)", name, rc
                )
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1)
            logger.warning("Browser %s force killed after timeout", name)
    except Exception as e:
        logger.exception("Error terminating browser %s: %s", name, e)
    finally:
        cleanup(proc)


def cleanup(proc: subprocess.Popen) -> None:
    """Release the launcher pipe and any leftover Xvfb after runner exit."""
    if proc.poll() is not None:
        stdin = getattr(proc, "stdin", None)
        if stdin is not None:
            with suppress(OSError):
                stdin.close()
        display.stop_for_runner(proc.pid)


def wait_for_exit(
    proc: subprocess.Popen,
    name: str,
    notify_stopped: Callable[[], None],
) -> None:
    """Block until the process exits, then fire the callback."""
    try:
        proc.wait()
    except Exception as e:
        logger.exception("Wait error for profile %s: %s", name, e)
    finally:
        # A runner that died on its own (crash, OOM kill) never ran its cleanup.
        cleanup(proc)
        notify_stopped()
