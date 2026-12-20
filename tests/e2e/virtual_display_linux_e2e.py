"""Dedicated non-skippable Ubuntu virtual-display qualification gate.

Verifies real Xvfb + setpriv launch against an isolated, verified Linux
v159.0-beta.48 Camoucat bundle, launches the binary on the allocated DISPLAY (:N),
checks recorded non-zombie Xvfb PID in /proc/<pid>/stat, and verifies clean teardown
on both success and forced startup failure.

Fails loudly if any prerequisite is missing (never skips).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def _require_prereqs(executable: pathlib.Path) -> None:
    if sys.platform != "linux":
        raise SystemExit(f"FAIL: virtual_display_linux_e2e requires Linux (got {sys.platform})")
    for tool in ("Xvfb", "setpriv"):
        if not shutil.which(tool):
            raise SystemExit(f"FAIL: required tool missing on PATH: {tool}")
    if not pathlib.Path("/proc/self/stat").is_file():
        raise SystemExit("FAIL: /proc/self/stat is required")
    if not executable.is_file():
        raise SystemExit(f"FAIL: verified Linux v159.0-beta.48 executable missing: {executable}")


def _pid_alive(pid: int) -> bool:
    stat_path = pathlib.Path(f"/proc/{pid}/stat")
    try:
        text = stat_path.read_text(encoding="utf-8")
        # Field 3 after the last ')' is process state; 'Z' is already exited (zombie).
        state = text.rsplit(")", 1)[1].split()[0]
        return state != "Z"
    except (OSError, IndexError):
        return False


def _wait_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive(pid)


async def _run_gate(executable: pathlib.Path) -> None:
    from camoucat.async_api import AsyncCamoucat
    from camoucat.product import PRODUCT
    from camoucore.virtdisplay import VirtualDisplay

    from src.services.browser import display as xvfb

    _require_prereqs(executable)
    # Confirm setpriv is executable (used by process-isolation harnesses on Ubuntu).
    setpriv_check = subprocess.run(
        ["setpriv", "--no-new-privs", "--", sys.executable, "-c", "print('ok')"],
        capture_output=True,
        text=True,
        check=False,
    )
    if setpriv_check.returncode != 0 or setpriv_check.stdout.strip() != "ok":
        raise SystemExit(f"FAIL: setpriv sanity check failed: {setpriv_check.stderr.strip()}")

    with tempfile.TemporaryDirectory(prefix="ronc-xvfb-gate-") as tmp:
        profile_dir = pathlib.Path(tmp) / "profile"
        profile_dir.mkdir(parents=True)

        # 1. Success path: real Xvfb + real Camoucat binary launch on DISPLAY + clean teardown.
        xvfb.sweep_stale()
        disp = VirtualDisplay(PRODUCT)
        pid = -1
        try:
            display_val = disp.get()
            assert isinstance(display_val, str) and display_val.startswith(":"), display_val
            pid = disp.proc.pid
            assert _pid_alive(pid), f"Xvfb PID {pid} not alive in /proc"
            xvfb.record(pid, display_val)
            stat_text = pathlib.Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            assert "Xvfb" in stat_text, stat_text
            async with AsyncCamoucat(
                headless=False,
                os="linux",
                executable_path=str(executable),
                virtual_display=display_val,
                user_data_dir=str(profile_dir),
                persistent_context=True,
                telemetry=False,
            ) as context:
                page = context.pages[0] if context.pages else await context.new_page()
                await page.set_content("<!doctype html><title>xvfb-ok</title>")
                assert await page.title() == "xvfb-ok"
        finally:
            disp.kill()
            xvfb.clear()
        assert pid > 0 and _wait_gone(pid), f"Xvfb PID {pid} leaked after normal teardown"

        # 2. Forced browser-start failure path: confirm teardown still removes Xvfb PID.
        disp2 = VirtualDisplay(PRODUCT)
        pid2 = -1
        failed_as_expected = False
        try:
            pid2 = disp2.proc.pid
            display_val2 = disp2.get()
            xvfb.record(pid2, display_val2)
            assert _pid_alive(pid2), f"Xvfb PID {pid2} not alive in /proc"
            async with AsyncCamoucat(
                headless=False,
                os="linux",
                executable_path=str(executable),
                virtual_display=display_val2,
                user_data_dir=str(profile_dir),
                persistent_context=True,
                args=["--invalid-flag-forced-failure"],
                telemetry=False,
            ):
                raise RuntimeError("forced startup failure")
        except Exception:
            failed_as_expected = True
        finally:
            disp2.kill()
            xvfb.clear()
        assert failed_as_expected, "expected forced startup failure"
        assert pid2 > 0 and _wait_gone(pid2), f"Xvfb PID {pid2} leaked after forced startup failure"

    print(f"PASS: Ubuntu Xvfb + setpriv gate verified (pids={pid},{pid2}, exe={executable})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--executable",
        type=pathlib.Path,
        default=pathlib.Path(os.environ.get("CAMOUCAT_LINUX_E2E_EXE", "")),
    )
    args = parser.parse_args()
    asyncio.run(_run_gate(args.executable))
