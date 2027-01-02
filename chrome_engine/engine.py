"""Launch a fingerprint-chromium profile as a Playwright BrowserContext.

    async with ChromeEngine("data/alice", proxy="socks5://u:p@host:1080") as context:
        page = context.pages[0]
        await page.goto("https://example.com")

What the engine adds on top of a bare `launch_persistent_context`:

- a persistent persona (seed, OS, brand, cores) per profile directory;
- proxies with credentials, through a loopback bridge (proxy_bridge.py);
- timezone / locale from the proxy's exit IP unless the persona pins them,
  with the locale kept per profile while the exit IP stays in one country;
- Playwright's automation switches removed where a page can observe them;
- native browser downloads restored to the profile/OS Downloads folder instead of Playwright's temporary artifacts directory;
- a refusal to present an OS the host cannot fake consistently.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import os
import re
import signal
import sys
import tempfile
from collections import deque
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.core.env import env_get
from src.services.browser.timing import launch_stage

from . import fetch
from . import persona as personas
from .fury import (
    FuryLaunchWrapper,
    _validate_startup_url,
    build_fury_args,
    build_fury_config,
    build_native_fury_args,
    build_windows_cdp_fury_args,
    common_chromium_args,
    detect_cookie_key_mode,
    forget_unclean_exit,
    has_native_session,
    has_visible_window,
    headed_window_scale,
    is_verified_fury_bundle,
    open_windows_fury_carrier,
    post_close_windows,
    prepare_fury_launch,
    resolve_fury_disable_features,
    stage_widevine_into_profile,
    verify_release_executable,
)
from .geo import ExitGeo, lookup, remembered_locale
from .native_bundle import bundle_sha256
from .proxy_bridge import ProxyBridge, Upstream
from .release import (
    active_subprofile_name,
    get_release,
    host_os,
    infer_unbound_chrome_version,
    is_guest_launch,
    parse_chromium_switch,
    requested_subprofiles,
    validate_subprofile_name,
)
from .stealth import build_anti_cdp_init_script

# Playwright defaults a page can observe, or that make the browser behave
# unlike a person's Chrome. Everything else Playwright passes is kept, except
# its --disable-features list (see playwright_disabled_features_arg).
IGNORED_DEFAULT_ARGS = (
    "--enable-automation",
    "--disable-blink-features=AutomationControlled",
    "--disable-popup-blocking",
    "--disable-extensions",
    "--disable-component-extensions-with-background-pages",
    "--disable-default-apps",
    "--disable-back-forward-cache",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-ipc-flooding-protection",
    "--force-color-profile=srgb",
    "--hide-scrollbars",
    "--disable-sync",
    "--no-sandbox",
    "--enable-unsafe-swiftshader",
)
_NATIVE_FURY_READY_TIMEOUT = 15.0
_NATIVE_FURY_GRACEFUL_STOP_TIMEOUT = 5.0
_NATIVE_FURY_FORCE_TERM_TIMEOUT = 1.0
_NATIVE_FURY_FORCE_KILL_TIMEOUT = 1.0

# Native realm capability only, not release/anonymity approval. Pin the complete
# Run #12, Run #14, Run #15, Run #17, Run #19, Run #21, and Run 45260495371 (029) payloads so existing profiles keep manifest parity.
NATIVE_REALM_BUNDLES = frozenset(
    {
        "800c76d9926cf68e1f6ad5c4e9f226a3f5cdba1a096c66fba38f5ec0761069b7",
        "8c77f73214266f9774b0e1c51a1c763b3714539d6e9e8c69b4140580304725e0",
        "0d7f8e262baa074bf7ded9cd8409995281ff29c5a2ae50804258e75a8d064f8b",
        "539e83e54a45d6607ca048f4d1b64591ead7af60a8be991542dc9eff4d276f6d",
        "2d74250932a67ea51341005ef78db8434e16376c2bd4e267eb2d29e11ddae8a7",
        "f3b0f3218788c444c0ce9665cbc438cce904a763211542b6eac3f534bac34862",
        "c3944e94fff0473c494c866b2295390c7521f114435b5a30cfd4a506f7fa469a",
    }
)
# Verified Chromium bundles containing 026 Apple Silicon coherence + WebGL extension gating.
APPLE_SILICON_COHERENCE_BUNDLES: frozenset[str] = frozenset(
    {
        "f3b0f3218788c444c0ce9665cbc438cce904a763211542b6eac3f534bac34862",
        "c3944e94fff0473c494c866b2295390c7521f114435b5a30cfd4a506f7fa469a",
    }
)
# Verified Chromium bundles containing 027 native locale, speech voices, and font-access filtering.
# shortcut: Run 45260495371 (c3944e94...) pinned under IPv4-only proxy egress + local dual-stack STUN scope; verify routable WAN IPv6 proxy egress before dual-stack WAN promotion.
LOCALE_SPEECH_FONT_027_BUNDLES: frozenset[str] = frozenset(
    {
        "c3944e94fff0473c494c866b2295390c7521f114435b5a30cfd4a506f7fa469a",
    }
)

_FEATURES_BLOCK = re.compile(r"disabledFeatures = \[(.*?)\]\.filter\(Boolean\)", re.S)


@functools.lru_cache(maxsize=1)
def playwright_disabled_features_arg() -> str | None:
    """Playwright's own --disable-features switch, exactly as it passes it.

    It turns off third-party storage partitioning, HTTPS upgrades, paint
    holding and more, and ignore_default_args only drops exact matches, so the
    string is read from the installed Playwright driver. None when it cannot be
    reproduced; test_browser.py::test_automation_switches_are_gone notices.
    """
    try:
        from playwright._impl._driver import compute_driver_executable

        driver = compute_driver_executable()
        cli = Path(driver[-1] if isinstance(driver, tuple) else driver)
        lib = cli.parent / "lib"
        for path in (lib / "coreBundle.js", lib / "server" / "chromium" / "chromiumSwitches.js"):
            if not path.is_file():
                continue
            match = _FEATURES_BLOCK.search(path.read_text(encoding="utf-8", errors="replace"))
            if not match:
                continue
            body = re.sub(r"//[^\n]*", "", match.group(1))
            if "?" in body:  # an entry depends on the environment
                return None
            return "--disable-features=" + ",".join(re.findall(r'"([^"]+)"', body))
    except Exception:
        return None
    return None


# fingerprint-chromium ignores Chrome's --force-webrtc-ip-handling-policy and it
# does not hide LAN addresses behind mDNS names, so the policy is set through
# the profile's preferences on every launch:
# - behind a proxy, no UDP at all: no candidate can reveal the real IP;
# - without one, only the public address (the one sites already see) and never
#   a LAN address. Fully blocked WebRTC is itself unusual.
WEBRTC_POLICY_PROXY = "disable_non_proxied_udp"
WEBRTC_POLICY_DIRECT = "default_public_interface_only"


class EngineError(RuntimeError):
    pass


class EngineNotInstalled(EngineError):
    pass


def _preserve_corrupt_preferences(path: Path, raw: bytes) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    for idx in range(1000):
        suffix = f".{idx}" if idx else ""
        backup = path.with_name(f"{path.name}.corrupt.{stamp}{suffix}.bak")
        try:
            fd = os.open(backup, flags, 0o600)
        except FileExistsError:
            continue
        try:
            try:
                handle = os.fdopen(fd, "wb")
            except BaseException:
                os.close(fd)
                raise
            with handle:
                if hasattr(os, "fchmod"):
                    os.fchmod(handle.fileno(), 0o600)
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            with contextlib.suppress(OSError):
                backup.unlink(missing_ok=True)
            raise
        return backup
    raise EngineError(f"Could not allocate unique backup name for corrupt Preferences: {path}")


def _load_preferences(path: Path, *, recover_corrupt: bool = False) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError as exc:
        if os.path.lexists(path):
            raise EngineError(f"Profile Preferences is an unreadable symlink: {path}") from exc
        return {}
    except OSError as exc:
        raise EngineError(f"Could not read profile Preferences ({path}): {exc}") from exc

    try:
        prefs = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        if not recover_corrupt:
            raise EngineError(
                f"Profile Preferences is corrupt ({path}); "
                "refusing to overwrite without explicit recovery"
            ) from exc
        _preserve_corrupt_preferences(path, raw)
        return {}

    if not isinstance(prefs, dict):
        if not recover_corrupt:
            raise EngineError(
                f"Profile Preferences root must be a JSON object ({path}); "
                "refusing to overwrite without explicit recovery"
            )
        _preserve_corrupt_preferences(path, raw)
        return {}

    return prefs


def _write_preferences(path: Path, prefs: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix="Preferences.foxprofile-",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(json.dumps(prefs))
            tmp.flush()
            os.fsync(tmp.fileno())
        tmp_path.replace(path)
    except BaseException:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        raise


def set_webrtc_policy(profile_dir: Path, policy: str, *, recover_corrupt: bool = False) -> None:
    """Write webrtc.ip_handling_policy into the profile's Default/Preferences."""
    path = profile_dir / "Default" / "Preferences"
    prefs = _load_preferences(path, recover_corrupt=recover_corrupt)
    webrtc = prefs.get("webrtc")
    if not isinstance(webrtc, dict):
        webrtc = prefs["webrtc"] = {}
    if webrtc.get("ip_handling_policy") == policy:
        return
    webrtc["ip_handling_policy"] = policy
    _write_preferences(path, prefs)


def set_extension_pins(
    profile_dir: Path,
    pinned_ids: tuple[str, ...] | list[str] = (),
    unpinned_ids: tuple[str, ...] | list[str] = (),
    *,
    recover_corrupt: bool = False,
) -> None:
    """Apply toolbar pin/unpin rules in Default/Preferences without clobbering custom pins."""
    if not pinned_ids and not unpinned_ids:
        return
    path = profile_dir / "Default" / "Preferences"
    prefs = _load_preferences(path, recover_corrupt=recover_corrupt)
    ext_cfg = prefs.get("extensions")
    if not isinstance(ext_cfg, dict):
        ext_cfg = prefs["extensions"] = {}
    current_raw = ext_cfg.get("pinned_extensions")
    current: list[str] = (
        [str(x) for x in current_raw if isinstance(x, str)] if isinstance(current_raw, list) else []
    )
    unpin_set = {str(x) for x in unpinned_ids if x}
    updated = [ext_id for ext_id in current if ext_id not in unpin_set]
    for ext_id in pinned_ids:
        if ext_id and ext_id not in unpin_set and ext_id not in updated:
            updated.append(str(ext_id))
    if current_raw == updated:
        return
    ext_cfg["pinned_extensions"] = updated
    _write_preferences(path, prefs)


def set_default_download_preferences(profile_dir: Path, *, recover_corrupt: bool = False) -> None:
    """Seed download.prompt_for_download=False only when unset so native downloads save automatically."""
    path = profile_dir / "Default" / "Preferences"
    prefs = _load_preferences(path, recover_corrupt=recover_corrupt)
    download = prefs.get("download")
    if isinstance(download, dict) and isinstance(download.get("prompt_for_download"), bool):
        return
    if not isinstance(download, dict):
        download = prefs["download"] = {}
    download["prompt_for_download"] = False
    _write_preferences(path, prefs)


def _is_plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _extract_window_size(args: list[str] | tuple[str, ...]) -> tuple[int, int] | None:
    """Parse the last --window-size=<w>,<h> switch from Chromium CLI args."""
    for arg in reversed(args):
        if not isinstance(arg, str) or not arg.startswith("--window-size="):
            continue
        raw = arg.split("=", 1)[1].strip()
        parts = raw.split(",", 1)
        if len(parts) != 2:
            continue
        try:
            w, h = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if w > 0 and h > 0:
            return (w, h)
    return None


def _clamp_axis_origin(
    origin: int,
    size: int,
    work_min: int,
    work_max: int,
    offset: int,
) -> int:
    max_origin = max(work_min, work_max - size)
    if work_min <= origin <= max_origin:
        return origin
    return min(max_origin, work_min + offset)


def clamp_default_window_placement(
    profile_dir: Path,
    target_width: int,
    target_height: int,
    *,
    max_screen_width: int | None = None,
    max_screen_height: int | None = None,
    subprofile: str = "Default",
    seed: int = 0,
    recover_corrupt: bool = False,
) -> None:
    """Shrink oversized or maximized saved window_placement so Chromium opens compact."""
    if target_width <= 0 or target_height <= 0:
        return
    subprofile = validate_subprofile_name(subprofile)
    sub_dir = profile_dir / subprofile
    path = sub_dir / "Preferences"
    if sub_dir.is_symlink() or path.is_symlink() or not path.exists():
        return
    prefs = _load_preferences(path, recover_corrupt=recover_corrupt)
    browser = prefs.get("browser")
    wp = browser.get("window_placement") if isinstance(browser, dict) else None
    if not isinstance(wp, dict):
        return
    left, top = wp.get("left"), wp.get("top")
    right, bottom = wp.get("right"), wp.get("bottom")
    if not (
        _is_plain_int(left)
        and _is_plain_int(top)
        and _is_plain_int(right)
        and _is_plain_int(bottom)
    ):
        return

    saved_w = right - left
    saved_h = bottom - top
    maximized = bool(wp.get("maximized", False))

    max_w = (
        min(target_width, max_screen_width)
        if (_is_plain_int(max_screen_width) and max_screen_width > 0)
        else target_width
    )
    max_h = (
        min(target_height, max_screen_height)
        if (_is_plain_int(max_screen_height) and max_screen_height > 0)
        else target_height
    )

    wl, wr = wp.get("work_area_left"), wp.get("work_area_right")
    has_work_x = _is_plain_int(wl) and _is_plain_int(wr) and wr > wl
    wt, wb = wp.get("work_area_top"), wp.get("work_area_bottom")
    has_work_y = _is_plain_int(wt) and _is_plain_int(wb) and wb > wt
    if has_work_x:
        max_w = min(max_w, wr - wl)
    if has_work_y:
        max_h = min(max_h, wb - wt)

    size_ok = (400 <= saved_w <= max_w) and (300 <= saved_h <= max_h)
    x_ok = (wl <= left and right <= wr) if has_work_x else True
    y_ok = (wt <= top and bottom <= wb) if has_work_y else True
    if not maximized and size_ok and x_ok and y_ok:
        return

    new_w = min(saved_w, max_w) if saved_w >= 400 else max_w
    new_h = min(saved_h, max_h) if saved_h >= 300 else max_h
    new_left = _clamp_axis_origin(left, new_w, wl, wr, (seed % 9) * 24) if has_work_x else left
    new_top = _clamp_axis_origin(top, new_h, wt, wb, (seed % 7) * 20) if has_work_y else top

    wp["maximized"] = False
    wp["left"] = new_left
    wp["top"] = new_top
    wp["right"] = new_left + new_w
    wp["bottom"] = new_top + new_h
    _write_preferences(path, prefs)


_LINUX_APPARMOR_USERNS_PATH = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
_LINUX_UNPRIV_USERNS_PATH = Path("/proc/sys/kernel/unprivileged_userns_clone")


def _read_linux_sysctl_flag(path: Path) -> str | None:
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None


_LINUX_SANDBOX_CRASH_MARKERS = (
    "chromium sandboxing failed",
    "no usable sandbox",
    "crbug.com/638180",
    "crbug.com/357670",
)


def _sandbox_env_override() -> bool | None:
    override = env_get("CHROME_SANDBOX", "").strip().lower()
    if override in ("0", "false", "no", "off"):
        return False
    if override in ("1", "true", "yes", "on"):
        return True
    return None


def _linux_userns_restriction_reason() -> str | None:
    if not sys.platform.startswith("linux"):
        return None
    if _read_linux_sysctl_flag(_LINUX_APPARMOR_USERNS_PATH) == "1":
        return "kernel.apparmor_restrict_unprivileged_userns=1"
    if _read_linux_sysctl_flag(_LINUX_UNPRIV_USERNS_PATH) == "0":
        return "kernel.unprivileged_userns_clone=0"
    return None


def linux_userns_sandbox_restricted() -> bool:
    return _linux_userns_restriction_reason() is not None


def _is_linux_sandbox_crash(exc: BaseException) -> bool:
    if not sys.platform.startswith("linux"):
        return False
    text = str(exc).lower()
    return any(marker in text for marker in _LINUX_SANDBOX_CRASH_MARKERS)


def default_sandbox() -> bool:
    override = _sandbox_env_override()
    if override is not None:
        return override
    if sys.platform.startswith("linux"):
        # Chromium refuses to run sandboxed as root on Linux.
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            return False
        if linux_userns_sandbox_restricted():
            return False
    return True


def _drain_future_exception(fut: Any) -> None:
    if isinstance(fut, asyncio.Future) and fut.done() and not fut.cancelled():
        with contextlib.suppress(BaseException):
            fut.exception()


def _signal_proc(proc: Any, signaled: set[int], *, force: bool) -> bool:
    if proc is None or getattr(proc, "returncode", None) is not None:
        return False
    stdin = getattr(proc, "stdin", None)
    if stdin is not None:
        with contextlib.suppress(BaseException):
            stdin.close()
    if id(proc) not in signaled:
        signaled.add(id(proc))
        with contextlib.suppress(BaseException):
            proc.terminate()
    if force:
        with contextlib.suppress(BaseException):
            proc.kill()
    return True


def _task_belongs_to_connection(task: asyncio.Task[Any], conn: Any, transport: Any) -> bool:
    if task.done():
        return False
    if task is getattr(conn, "_init_task", None):
        return True
    coro = task.get_coro()
    code = getattr(coro, "cr_code", None)
    if code is not None and code.co_name in {"run", "init", "_connect_pipes"}:
        frame = getattr(coro, "cr_frame", None)
        if frame is not None:
            for val in frame.f_locals.values():
                if val is conn or val is transport:
                    return True
    return False


def _collect_connection_tasks(
    pw_mgr: Any,
    before_tasks: set[asyncio.Task[Any]],
    current: asyncio.Task[Any] | None,
) -> set[asyncio.Task[Any]]:
    conn = getattr(pw_mgr, "_connection", None)
    transport = getattr(conn, "_transport", None) if conn is not None else None
    found = {
        t
        for t in (asyncio.all_tasks() - before_tasks)
        if t is not current and _task_belongs_to_connection(t, conn, transport)
    }
    init_task = getattr(conn, "_init_task", None) if conn is not None else None
    if isinstance(init_task, asyncio.Task) and init_task is not current:
        found.add(init_task)
    return found


async def _cleanup_stalled_playwright(
    pw_mgr: Any,
    pw_task: asyncio.Task[Any],
    before_tasks: set[asyncio.Task[Any]],
    *,
    tracked_tasks: set[asyncio.Task[Any]] | None = None,
    step_timeout: float = 0.5,
) -> None:
    current = asyncio.current_task()
    tracked = set(tracked_tasks) if tracked_tasks else set()
    tracked.update(_collect_connection_tasks(pw_mgr, before_tasks, current))
    if not pw_task.done():
        pw_task.cancel()
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(pw_task, timeout=step_timeout)
    _drain_future_exception(pw_task)
    tracked.update(_collect_connection_tasks(pw_mgr, before_tasks, current))
    conn = getattr(pw_mgr, "_connection", None)
    if conn is not None:
        transport = getattr(conn, "_transport", None)
        signaled_procs: set[int] = set()
        if transport is not None:
            for method_name in ("request_stop", "dispose"):
                method = getattr(transport, method_name, None)
                if callable(method):
                    with contextlib.suppress(BaseException):
                        method()
            _signal_proc(getattr(transport, "_proc", None), signaled_procs, force=False)
        init_task = getattr(conn, "_init_task", None)
        if init_task is not None and not init_task.done():
            init_task.cancel()
        cleanup = getattr(conn, "cleanup", None)
        if callable(cleanup):
            with contextlib.suppress(BaseException):
                cleanup("Playwright startup cancelled")
        if transport is not None and isinstance(
            getattr(transport, "_stopped_future", None), asyncio.Future
        ):
            wait_stop = getattr(transport, "wait_until_stopped", None)
            if callable(wait_stop):
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(wait_stop(), timeout=step_timeout)
        for _ in range(2):
            tracked.update(_collect_connection_tasks(pw_mgr, before_tasks, current))
            pending_owned = [t for t in tracked if not t.done()]
            for t in pending_owned:
                t.cancel()
            if tracked:
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(
                        asyncio.gather(*tracked, return_exceptions=True), timeout=step_timeout
                    )
                for t in tracked:
                    _drain_future_exception(t)
            for fut in (
                getattr(conn, "_init_task", None),
                getattr(conn, "playwright_future", None),
                getattr(transport, "on_error_future", None) if transport is not None else None,
            ):
                _drain_future_exception(fut)
            proc = getattr(transport, "_proc", None) if transport is not None else None
            if transport is not None and proc is not None and id(proc) not in signaled_procs:
                for method_name in ("request_stop", "dispose"):
                    method = getattr(transport, method_name, None)
                    if callable(method):
                        with contextlib.suppress(BaseException):
                            method()
            if _signal_proc(proc, signaled_procs, force=True):
                wait_proc = getattr(proc, "wait", None)
                if callable(wait_proc):
                    with contextlib.suppress(BaseException):
                        await asyncio.wait_for(wait_proc(), timeout=step_timeout)
            still_running = [
                t for t in _collect_connection_tasks(pw_mgr, before_tasks, current) if not t.done()
            ]
            latest_proc = getattr(transport, "_proc", None) if transport is not None else None
            if not still_running and (
                latest_proc is None or getattr(latest_proc, "returncode", None) is not None
            ):
                break
        return
    for t in tracked:
        _drain_future_exception(t)
    exit_fn = getattr(pw_mgr, "__aexit__", None)
    if callable(exit_fn):
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(exit_fn(None, None, None), timeout=step_timeout)


def _is_stock_playwright_manager(pw_mgr: Any) -> bool:
    try:
        from playwright.async_api import _context_manager as pw_cm
    except Exception:
        return False
    required = (
        "PlaywrightContextManager",
        "Connection",
        "create_remote_object",
        "PipeTransport",
        "AsyncPlaywright",
    )
    if not all(hasattr(pw_cm, name) for name in required):
        return False
    cls = type(pw_mgr)
    inst_dict = getattr(pw_mgr, "__dict__", {})
    return (
        isinstance(pw_mgr, pw_cm.PlaywrightContextManager)
        and cls.start is pw_cm.PlaywrightContextManager.start
        and cls.__aenter__ is pw_cm.PlaywrightContextManager.__aenter__
        and "start" not in inst_dict
        and "__aenter__" not in inst_dict
    )


async def _start_pw_context_manager(pw_mgr: Any, tracked_tasks: set[asyncio.Task[Any]]) -> Any:
    from playwright.async_api import _context_manager as pw_cm

    loop = asyncio.get_running_loop()
    pw_mgr._connection = pw_cm.Connection(
        None,
        pw_cm.create_remote_object,
        pw_cm.PipeTransport(loop),
        loop,
    )
    # shortcut: Playwright 1.62 discards loop.create_task(Connection.run()); drop once upstream stores it.
    tracked_tasks.add(loop.create_task(pw_mgr._connection.run()))
    playwright_future = pw_mgr._connection.playwright_future

    done, _ = await asyncio.wait(
        {pw_mgr._connection._transport.on_error_future, playwright_future},
        return_when=asyncio.FIRST_COMPLETED,
    )
    if not playwright_future.done():
        playwright_future.cancel()
    playwright = pw_cm.AsyncPlaywright(next(iter(done)).result())
    playwright.stop = pw_mgr.__aexit__  # type: ignore[method-assign]
    return playwright


async def _start_playwright(
    factory: Callable[[], Any],
    *,
    start_timeout: float = 30.0,
    shutdown_timeout: float = 2.0,
) -> Any:
    """Start Playwright while ensuring cancelled/stalled driver handshakes clean up completely."""
    pw_mgr = factory()
    before_tasks = set(asyncio.all_tasks())
    tracked_tasks: set[asyncio.Task[Any]] = set()
    start_coro = (
        _start_pw_context_manager(pw_mgr, tracked_tasks)
        if _is_stock_playwright_manager(pw_mgr)
        else pw_mgr.start()
    )
    pw_task = asyncio.create_task(start_coro)
    try:
        return await asyncio.wait_for(asyncio.shield(pw_task), timeout=start_timeout)
    except BaseException as exc:
        tracked_tasks.update(
            _collect_connection_tasks(pw_mgr, before_tasks, asyncio.current_task())
        )
        pw = None
        if pw_task.done() and not pw_task.cancelled() and pw_task.exception() is None:
            pw = pw_task.result()
        elif not isinstance(exc, TimeoutError):
            with contextlib.suppress(BaseException):
                pw = await asyncio.wait_for(asyncio.shield(pw_task), timeout=shutdown_timeout)
        stopped = False
        if pw is not None:
            try:
                await asyncio.wait_for(pw.stop(), timeout=shutdown_timeout)
                stopped = True
            except BaseException:
                stopped = False
        if not stopped:
            step_timeout = min(0.5, max(0.05, shutdown_timeout))
            await _cleanup_stalled_playwright(
                pw_mgr,
                pw_task,
                before_tasks,
                tracked_tasks=tracked_tasks,
                step_timeout=step_timeout,
            )
        else:
            for t in tracked_tasks:
                _drain_future_exception(t)
        raise


def _read_verified_bundle_manifest(
    executable: Path,
    target_platform: str | None,
    *,
    require_bundle_field: bool = False,
    cache: dict[tuple[Path, str | None], tuple[dict[str, Any], str] | None] | None = None,
) -> tuple[dict[str, Any], str] | None:
    """Return `(manifest, actual_bundle_sha256)` when `executable` matches its bundle manifest."""
    if target_platform != "macos":
        return None
    cache_key = (executable, target_platform)
    if cache is not None and cache_key in cache:
        cached = cache[cache_key]
    else:
        cached = None
        try:
            resolved = executable.resolve()
            if len(resolved.parents) > 3 and resolved.parts[-4:-1] == (
                "Chromium.app",
                "Contents",
                "MacOS",
            ):
                manifest_path = resolved.parents[3] / "native-acceptance.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if (
                    isinstance(manifest, dict)
                    and manifest.get("acceptance") == "NATIVE_MATRIX_PASSED_NO_RELEASE_APPROVAL"
                    and isinstance(manifest.get("cases"), dict)
                    and all(
                        isinstance(manifest["cases"].get(k), dict) for k in ("macos:2", "macos:3")
                    )
                ):
                    expected_sha = manifest.get("binary_sha256")
                    if isinstance(expected_sha, str) and len(expected_sha) == 64:
                        actual_sha = hashlib.sha256(resolved.read_bytes()).hexdigest()
                        if actual_sha == expected_sha.lower():
                            actual_bundle = bundle_sha256(resolved.parents[2])
                            declared_bundle = manifest.get("bundle_sha256", actual_bundle)
                            if (
                                isinstance(declared_bundle, str)
                                and declared_bundle == actual_bundle
                            ):
                                cached = (manifest, actual_bundle)
        except (OSError, ValueError, TypeError, RuntimeError):
            cached = None
        if cache is not None:
            cache[cache_key] = cached
    if cached is None:
        return None
    if require_bundle_field and not isinstance(cached[0].get("bundle_sha256"), str):
        return None
    return cached


def _has_verified_native_realms(
    executable: Path,
    persona: personas.Persona,
    *,
    cache: dict[tuple[Path, str | None], tuple[dict[str, Any], str] | None] | None = None,
    fury_cache: dict[Path, str | None] | None = None,
) -> bool:
    """True when `executable` sits inside a verified native-realms Chromium.app or Fury.app bundle."""
    platform_name = getattr(persona, "platform", None)
    if platform_name in ("macos", "windows") and is_verified_fury_bundle(
        executable, cache=fury_cache
    ):
        return True
    verified = _read_verified_bundle_manifest(executable, platform_name, cache=cache)
    return verified is not None and verified[1] in NATIVE_REALM_BUNDLES


def _has_verified_apple_silicon_026(
    executable: Path,
    target: personas.Persona | str,
    *,
    cache: dict[tuple[Path, str | None], tuple[dict[str, Any], str] | None] | None = None,
    fury_cache: dict[Path, str | None] | None = None,
) -> bool:
    """True when `executable` sits inside a pinned bundle verified for Apple Silicon coherence."""
    platform_name = target if isinstance(target, str) else getattr(target, "platform", None)
    if platform_name == "macos" and is_verified_fury_bundle(executable, cache=fury_cache):
        return True
    verified = _read_verified_bundle_manifest(
        executable, platform_name, require_bundle_field=True, cache=cache
    )
    if verified is None:
        return False
    manifest, actual_bundle = verified
    cases = manifest["cases"]
    return actual_bundle in APPLE_SILICON_COHERENCE_BUNDLES and all(
        isinstance(cases.get(k), dict)
        for k in ("apple_silicon_m3_laptop", "apple_silicon_m2_max_desktop")
    )


_PIXELSCAN_RED_BOX_DIGEST = "bf9da7959d914298f9ce9e41a480fd66f76fac5c6f5e0a9b5a99b18cfc6fd997"
_EXPECTED_027_LANGS = ["de-DE", "de", "en-US", "en"]
_EXPECTED_027_REALM = {
    "dtf": "de-DE",
    "nf": "de-DE",
    "num": "123.456,789",
    "langs": _EXPECTED_027_LANGS,
}
_EXPECTED_027_POPUP_FIRST = {
    "lang": "de-DE",
    "langs": _EXPECTED_027_LANGS,
    "dtf": "de-DE",
    "nf": "de-DE",
    "num": "123.456,789",
}


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_zero_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value == 0


def _has_verified_locale_speech_font_027(
    executable: Path,
    target: personas.Persona | str,
    *,
    cache: dict[tuple[Path, str | None], tuple[dict[str, Any], str] | None] | None = None,
    fury_cache: dict[Path, str | None] | None = None,
) -> bool:
    """True when `executable` sits inside a pinned bundle with verified 027+028 acceptance."""
    platform_name = target if isinstance(target, str) else getattr(target, "platform", None)
    if platform_name in ("macos", "windows") and is_verified_fury_bundle(
        executable, cache=fury_cache
    ):
        return True
    verified = _read_verified_bundle_manifest(
        executable, platform_name, require_bundle_field=True, cache=cache
    )
    if verified is None:
        return False
    manifest, actual_bundle = verified
    if actual_bundle not in LOCALE_SPEECH_FONT_027_BUNDLES:
        return False
    cases = manifest["cases"]
    for seed_key in ("macos:2", "macos:3"):
        seed_case = cases.get(seed_key)
        if (
            not isinstance(seed_case, dict)
            or not _is_zero_int(seed_case.get("flatMonochromeChanged"))
            or seed_case.get("webglRedBoxDigest") != _PIXELSCAN_RED_BOX_DIGEST
        ):
            return False
    locale_case = cases.get("locale_speech_font_de")
    if not isinstance(locale_case, dict):
        return False
    if "host_local_voice_count" not in locale_case:
        return False
    host_local_voice_count = locale_case["host_local_voice_count"]
    if host_local_voice_count is not None and not _is_positive_int(host_local_voice_count):
        return False
    if (
        locale_case.get("speech_voice_gate") != "enforced"
        or not _is_zero_int(locale_case.get("google_voice_count"))
        or not _is_positive_int(locale_case.get("local_voice_count"))
        or not _is_positive_int(locale_case.get("local_voice_count_3006"))
        or not _is_zero_int(locale_case.get("core_font_missing_count"))
        or not _is_positive_int(locale_case.get("installed_protected_font_count"))
        or not _is_positive_int(locale_case.get("seed_3003_font_count"))
        or not _is_positive_int(locale_case.get("seed_3006_font_count"))
        or not _is_positive_int(locale_case.get("hidden_case_checked"))
    ):
        return False
    for realm in ("window", "worker", "shared", "service"):
        row = locale_case.get(realm)
        if not isinstance(row, dict) or any(
            row.get(key) != expected for key, expected in _EXPECTED_027_REALM.items()
        ):
            return False
    for popup_key, require_same_origin_opener, require_opener_closed in (
        ("noopener_popup", False, False),
        ("same_origin_cross_nav_popup", True, False),
        ("same_origin_close_popup", True, True),
    ):
        popup = locale_case.get(popup_key)
        if not isinstance(popup, dict) or popup.get("seen") != ["de-DE"]:
            return False
        first = popup.get("first")
        if not isinstance(first, dict) or any(
            first.get(key) != expected for key, expected in _EXPECTED_027_POPUP_FIRST.items()
        ):
            return False
        if require_same_origin_opener and popup.get("hadSameOriginOpener") is not True:
            return False
        if require_opener_closed and popup.get("openerClosed") is not True:
            return False
    return True


def build_args(
    persona: personas.Persona,
    proxy_url: str | None = None,
    headless: bool | str = False,
    extra_args: tuple[str, ...] | list[str] = (),
    extensions: tuple[str | Path, ...] | list[str | Path] = (),
    *,
    include_display_profile: bool = True,
) -> list[str]:
    """Command-line switches for a launch (Playwright adds its own before these).

    Note: `--enable-automation` is already stripped in `IGNORED_DEFAULT_ARGS`, so
    Blink's `AutomationControlled` feature is never activated (`navigator.webdriver`
    remains `false`). Do NOT pass `--disable-blink-features=AutomationControlled`,
    as Chromium's `bad_flags_prompt.cc` shows an unsupported-flag infobar that
    shrinks `window.innerHeight` and exposes the flag in `chrome://version`.
    """
    args = persona.to_args(include_display_profile=include_display_profile)
    args += common_chromium_args(
        persona,
        proxy_url=proxy_url,
        headless=headless,
        extra_args=extra_args,
        extensions=extensions,
        include_display_profile=include_display_profile,
    )
    return args


def _symlink_signature(path: Path) -> tuple[int, int, int, str] | None:
    with contextlib.suppress(OSError):
        if path.is_symlink():
            st = path.lstat()
            return (st.st_ino, st.st_ctime_ns, st.st_mtime_ns, os.readlink(path))
    return None


class ChromeEngine:
    """One running fingerprint-chromium profile. Use as an async context manager."""

    def __init__(
        self,
        profile_dir: str | Path,
        *,
        platform: str | None = None,
        persona: personas.Persona | None = None,
        proxy: str | None = None,
        headless: bool | str = False,
        geoip: bool = True,
        timezone: str | None = None,
        locale: str | None = None,
        executable: str | Path | None = None,
        version: str | None = None,
        extra_args: tuple[str, ...] | list[str] = (),
        allow_unsupported: bool = False,
        sandbox: bool | None = None,
        block_webrtc: bool = False,
        stealth_js: bool = True,
        extensions: tuple[str | Path, ...] | list[str | Path] = (),
        pinned_extension_ids: tuple[str, ...] | list[str] = (),
        unpinned_extension_ids: tuple[str, ...] | list[str] = (),
        control: bool = True,
        startup_urls: tuple[str, ...] | list[str] = (),
        restore_last_session: bool = False,
    ) -> None:
        if headless not in (True, False, "offscreen"):
            raise ValueError("headless must be True, False or 'offscreen'")
        self.profile_dir = Path(profile_dir)
        self._platform = platform
        self._persona = persona
        self._proxy = proxy
        self.headless = headless
        self.geoip = geoip
        self._timezone = timezone
        self._locale = locale
        self._executable = executable
        self._version = version
        self._extra_args = tuple(extra_args)
        self._allow_unsupported = allow_unsupported
        self.sandbox = default_sandbox() if sandbox is None else sandbox
        self.block_webrtc = bool(block_webrtc)
        self.stealth_js = bool(stealth_js)
        self._extensions = tuple(extensions)
        self._pinned_extension_ids = tuple(pinned_extension_ids)
        self._unpinned_extension_ids = tuple(unpinned_extension_ids)
        self.control = bool(control)
        self._startup_urls = tuple(startup_urls)
        self._restore_last_session = bool(restore_last_session)

        self.persona: personas.Persona | None = None
        self.geo: ExitGeo | None = None
        self.bridge: ProxyBridge | None = None
        self.args: list[str] = []
        self.warnings: list[str] = []
        if (
            sandbox is None
            and not self.sandbox
            and sys.platform.startswith("linux")
            and not (hasattr(os, "geteuid") and os.geteuid() == 0)
            and _sandbox_env_override() is None
            and linux_userns_sandbox_restricted()
        ):
            self.warnings.append(
                "Chromium sandbox disabled automatically because Linux restricts unprivileged "
                "user namespaces (set RONCPROFILE_CHROME_SANDBOX=1 with an AppArmor userns profile "
                "to re-enable)"
            )
        self.crashes: list[str] = []
        self.context: Any = None
        self._playwright: Any = None
        self._cdp_browser: Any = None
        self._cdp_browser_proc: asyncio.subprocess.Process | None = None
        self._cdp_color_scheme: str | None = None
        self._native_proc: asyncio.subprocess.Process | None = None
        self._native_stop_forced: bool = False
        self._native_exit_code: int | None = None
        self._native_stderr_task: asyncio.Task[None] | None = None
        self._native_stderr_tail: deque[str] = deque(maxlen=30)
        self._selected_executable: Path | None = None
        self._verified_bundle_cache: dict[
            tuple[Path, str | None], tuple[dict[str, Any], str] | None
        ] = {}
        self._fury_bundle_cache: dict[Path, str | None] = {}
        self._fury_launch: FuryLaunchWrapper | None = None
        self._before_profile_access: Callable[[], None] | None = None
        self._cdp_locale_override: str | None = None
        self._locale_sessions: dict[Any, Any] = {}
        self._locale_pending: set[Any] = set()
        self._locale_reschedule: set[Any] = set()
        self._locale_tasks: set[asyncio.Task[Any]] = set()

    @property
    def native_process(self) -> asyncio.subprocess.Process | None:
        return self._native_proc

    @property
    def native_stop_forced(self) -> bool:
        return self._native_stop_forced

    @property
    def native_exit_code(self) -> int | None:
        return self._native_exit_code

    # --- lifecycle --------------------------------------------------------

    def _cleanup_fury_launch(self) -> None:
        if self._fury_launch is not None:
            self._fury_launch.cleanup()
            self._fury_launch = None

    async def __aenter__(self) -> Any:
        return await self.start()

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    async def start(self) -> Any:
        if (
            self.context is not None
            or self._cdp_browser is not None
            or self._cdp_browser_proc is not None
            or self._native_proc is not None
            or self.bridge is not None
        ):
            raise EngineError("The engine is already running; stop() it first")
        try:
            return await self._start()
        except BaseException:
            await self.stop()
            raise

    async def _start(self) -> Any:
        self._native_stop_forced = False
        self._native_exit_code = None
        self._verified_bundle_cache.clear()
        self._fury_bundle_cache.clear()
        with launch_stage("chrome_core_resolve"):
            executable, digest = self.resolve_verified_executable()
            is_fury = digest is not None
        use_native_fury = is_fury and not self.control and self.headless is False
        if self._before_profile_access is not None:
            self._before_profile_access()
        fury_preflight: tuple[bool, list[str], list[str]] | None = None
        if is_fury:
            try:
                cookie_key_mode = detect_cookie_key_mode(
                    self.profile_dir, extra_args=self._extra_args
                )
                disable_keychain = (sys.platform == "darwin") and (cookie_key_mode == "v10")
                disabled_features, filtered_extra = resolve_fury_disable_features(
                    self._extra_args,
                    disable_keychain_udir_protection=disable_keychain,
                )
                if use_native_fury:
                    for url in self._startup_urls:
                        _validate_startup_url(url)
                fury_preflight = (disable_keychain, disabled_features, filtered_extra)
            except ValueError as exc:
                raise EngineError(str(exc)) from exc
        search_pending = self.profile_dir / ".search-bootstrap-pending"
        # shortcut: No-CDP mode has no Playwright page for chrome://settings/searchEngines bootstrap; users rely on Fury's default or set it manually.
        initialize_profile_search = not use_native_fury and (
            search_pending.exists() or not (self.profile_dir / "Default" / "Web Data").exists()
        )
        _load_preferences(self.profile_dir / "Default" / "Preferences")
        with launch_stage("chrome_persona"):
            persona = self._resolve_persona()
        with launch_stage("chrome_native_integrity"):
            native_realms = _has_verified_native_realms(
                executable,
                persona,
                cache=self._verified_bundle_cache,
                fury_cache=self._fury_bundle_cache,
            )
            native_026 = (
                _has_verified_apple_silicon_026(
                    executable,
                    persona,
                    cache=self._verified_bundle_cache,
                    fury_cache=self._fury_bundle_cache,
                )
                if getattr(persona, "platform", None) == "macos"
                else False
            )
            native_027 = (
                _has_verified_locale_speech_font_027(
                    executable,
                    persona,
                    cache=self._verified_bundle_cache,
                    fury_cache=self._fury_bundle_cache,
                )
                if getattr(persona, "platform", None) == "macos"
                else False
            )
            if getattr(persona, "requires_apple_silicon_026", False) and not native_026:
                msg = (
                    "macOS Apple Silicon device/display persona requires a verified 026+ "
                    "Chromium bundle (active binary lacks 026 capability)"
                )
                if not self._allow_unsupported:
                    raise EngineError(msg)
                self.warnings.append(msg)

        with launch_stage("chrome_proxy_bridge"):
            upstream = Upstream.parse(self._proxy) if self._proxy else None
            if upstream:
                self.bridge = await ProxyBridge(upstream).start()

        with launch_stage("chrome_geo_locale"):
            if upstream and self.geoip and not (persona.timezone and persona.locale):
                self.geo = await self._lookup_geo()
                if not persona.locale:
                    locale = remembered_locale(self.profile_dir, self.geo.country, self.geo.locale)
                    self.geo = replace(self.geo, locale=locale)
                persona = persona.with_geo(self.geo.timezone, self.geo.locale)
        self.persona = persona
        self._cdp_locale_override = (
            persona.locale
            if (
                getattr(persona, "platform", None) == "macos"
                and getattr(persona, "locale", None)
                and not native_027
            )
            else None
        )

        webrtc_policy = (
            WEBRTC_POLICY_PROXY if (self.bridge or self.block_webrtc) else WEBRTC_POLICY_DIRECT
        )
        fury_cfg: dict[str, Any] | None = None
        target_subprofile: str | None = None
        restore_session = False
        if use_native_fury:
            assert fury_preflight is not None
            try:
                target_subprofile = active_subprofile_name(self.profile_dir, self._extra_args)
                restore_session = bool(
                    self._restore_last_session
                    and target_subprofile is not None
                    and has_native_session(self.profile_dir, subprofile=target_subprofile)
                )
                effective_urls = (
                    () if (target_subprofile is None or restore_session) else self._startup_urls
                )
                self.args = build_native_fury_args(
                    persona,
                    self.profile_dir,
                    proxy_url=self.bridge.url if self.bridge else None,
                    extra_args=self._extra_args,
                    extensions=self._extensions,
                    sandbox=self.sandbox,
                    restore_last_session=restore_session,
                    startup_urls=effective_urls,
                    disable_keychain_udir_protection=fury_preflight[0],
                    prevalidated_features=fury_preflight,
                )
                fury_cfg = build_fury_config(
                    persona,
                    webrtc_policy=webrtc_policy,
                    geo=self.geo,
                    chrome_version=self._target_version(),
                )
            except ValueError as exc:
                raise EngineError(str(exc)) from exc
        elif is_fury:
            assert fury_preflight is not None
            try:
                if sys.platform == "win32":
                    self.args = build_windows_cdp_fury_args(
                        persona,
                        self.profile_dir,
                        proxy_url=self.bridge.url if self.bridge else None,
                        headless=self.headless,
                        extra_args=self._extra_args,
                        extensions=self._extensions,
                        sandbox=self.sandbox,
                        disable_keychain_udir_protection=fury_preflight[0],
                        prevalidated_features=fury_preflight,
                    )
                else:
                    self.args = build_fury_args(
                        persona,
                        proxy_url=self.bridge.url if self.bridge else None,
                        headless=self.headless,
                        extra_args=self._extra_args,
                        extensions=self._extensions,
                        disable_keychain_udir_protection=fury_preflight[0],
                        prevalidated_features=fury_preflight,
                    )
                fury_cfg = build_fury_config(
                    persona,
                    webrtc_policy=webrtc_policy,
                    geo=self.geo,
                    chrome_version=self._target_version(),
                )
            except ValueError as exc:
                raise EngineError(str(exc)) from exc
        else:
            self.args = build_args(
                persona,
                proxy_url=self.bridge.url if self.bridge else None,
                headless=self.headless,
                extra_args=self._extra_args,
                extensions=self._extensions,
                include_display_profile=native_026,
            )

        if not use_native_fury:
            from playwright.async_api import async_playwright

            with launch_stage("chrome_driver"):
                self._playwright = await _start_playwright(async_playwright)
        with launch_stage("chrome_preferences"):
            # Always keep Default/Preferences restrictive as defense-in-depth behind proxies.
            set_webrtc_policy(self.profile_dir, webrtc_policy)
            set_extension_pins(
                self.profile_dir,
                pinned_ids=self._pinned_extension_ids,
                unpinned_ids=self._unpinned_extension_ids,
            )
            set_default_download_preferences(self.profile_dir)
            if self.headless is False and headed_window_scale() < 0.99:
                ws = _extract_window_size(self.args)
                if not use_native_fury:
                    target_subprofile = active_subprofile_name(self.profile_dir, self._extra_args)
                if ws is not None and target_subprofile is not None:
                    if is_fury and fury_cfg is not None:
                        max_sw = fury_cfg["screen"]["width"]
                        max_sh = fury_cfg["screen"]["height"]
                    elif native_026 and persona.screen_width and persona.screen_height:
                        max_sw = persona.screen_width
                        max_sh = persona.screen_height
                    else:
                        max_sw = None
                        max_sh = None
                    clamp_default_window_placement(
                        self.profile_dir,
                        ws[0],
                        ws[1],
                        max_screen_width=max_sw,
                        max_screen_height=max_sh,
                        subprofile=target_subprofile,
                        seed=persona.seed,
                    )
            if use_native_fury and restore_session and target_subprofile is not None:
                forget_unclean_exit(self.profile_dir, subprofile=target_subprofile)
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            if is_fury:
                try:
                    staged_wv = stage_widevine_into_profile(
                        self.profile_dir, chrome_version=self._target_version()
                    )
                except ValueError as exc:
                    raise EngineError(str(exc)) from exc
                except OSError as exc:
                    self.warnings.append(f"Could not stage Widevine CDM: {exc}")
                else:
                    if staged_wv is None and sys.platform in ("darwin", "win32"):
                        self.warnings.append(
                            "Widevine CDM not found in local Google Chrome; DRM/EME checks may fail"
                        )
            if initialize_profile_search:
                # Browser startup creates Web Data even if the native editor later fails.
                search_pending.touch(exist_ok=True)
        if use_native_fury:
            assert fury_cfg is not None
            # shortcut: No-CDP manual Fury inherits host OS prefers-color-scheme (FD-5 v0.7.5 has no colorScheme key); upgrade when upstream adds FD-5 colorScheme.
            with launch_stage("chrome_context_start"):
                await self._start_native_fury(executable, fury_cfg, self.args)
            return None
        with launch_stage("chrome_context_start"):
            launch_color_scheme = (
                persona.color_scheme
                if is_fury and persona.color_scheme in ("light", "dark")
                else "null"
            )
            if is_fury and sys.platform == "win32":
                assert fury_cfg is not None
                self._cdp_color_scheme = (
                    persona.color_scheme if persona.color_scheme in ("light", "dark") else None
                )
                self.context = await self._start_windows_cdp_fury(executable, fury_cfg, self.args)
            else:
                launch_exe = executable
                if is_fury:
                    assert fury_cfg is not None
                    self._fury_launch = prepare_fury_launch(executable, fury_cfg)
                    launch_exe = self._fury_launch.script_path
                ignored_default_args = self._ignored_default_args()
                if (
                    is_fury
                    and sys.platform == "darwin"
                    and "--disable-component-update" not in ignored_default_args
                ):
                    ignored_default_args = [*ignored_default_args, "--disable-component-update"]
                try:
                    self.context = await self._playwright.chromium.launch_persistent_context(
                        str(self.profile_dir),
                        executable_path=str(launch_exe),
                        headless=self.headless is True,
                        args=self.args,
                        ignore_default_args=ignored_default_args,
                        no_viewport=True,
                        color_scheme=launch_color_scheme,
                        chromium_sandbox=self.sandbox,
                        accept_downloads=True,
                    )
                except Exception as exc:
                    if self.sandbox and sys.platform.startswith("linux"):
                        reason = _linux_userns_restriction_reason()
                        if _is_linux_sandbox_crash(exc):
                            if reason is not None:
                                raise EngineError(
                                    "Chromium failed to start because Linux restricts unprivileged "
                                    f"user namespaces ({reason}). "
                                    "Launch with sandbox=False (or set RONCPROFILE_CHROME_SANDBOX=0), "
                                    "or configure an AppArmor userns profile for the Chrome binary. "
                                    f"Details: {exc}"
                                ) from exc
                            raise EngineError(
                                "Chromium failed to start due to a Linux sandbox error. "
                                "Launch with sandbox=False (or set RONCPROFILE_CHROME_SANDBOX=0), "
                                "or configure your environment to support Chromium sandboxing. "
                                f"Details: {exc}"
                            ) from exc
                        if reason is not None and "sigabrt" in str(exc).lower():
                            raise EngineError(
                                f"{exc} (Hint: Linux restricts unprivileged user namespaces "
                                f"({reason}); if this abort is sandbox-related, launch with "
                                "sandbox=False or set RONCPROFILE_CHROME_SANDBOX=0, or configure "
                                "an AppArmor userns profile.)"
                            ) from exc
                    raise
                finally:
                    self._cleanup_fury_launch()
            await self._restore_default_downloads()
        # Neither a version/asset flag nor a sibling manifest can grant native capability.
        if self.stealth_js and not native_realms and hasattr(self.context, "add_init_script"):
            await self.context.add_init_script(build_anti_cdp_init_script(persona))
        if initialize_profile_search:
            from .search import initialize_search

            with launch_stage("chrome_search"):
                await initialize_search(self.context)
                search_pending.unlink()
        if self.geo and self.geo.latitude is not None and self.geo.longitude is not None:
            # Only the position is emulated; sites still have to ask for permission.
            await self.context.set_geolocation(
                {"latitude": self.geo.latitude, "longitude": self.geo.longitude, "accuracy": 50}
            )
        for page in self.context.pages:
            self._watch(page, apply_locale=False, apply_color_scheme=False)
            if self._cdp_color_scheme and hasattr(page, "emulate_media"):
                with contextlib.suppress(Exception):
                    await page.emulate_media(color_scheme=self._cdp_color_scheme)
            if self._cdp_locale_override:
                await self._apply_page_locale(page)
        self.context.on("page", self._watch)
        return self.context

    async def _drain_native_stderr(self, stream: asyncio.StreamReader | None) -> None:
        if stream is None:
            return
        try:
            while True:
                line = await stream.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    self._native_stderr_tail.append(text[:300])
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _start_windows_cdp_fury(
        self,
        executable: Path,
        fury_cfg: dict[str, Any],
        cdp_args: list[str],
    ) -> Any:
        """Spawn Windows Fury with an inheritable config HANDLE and attach Playwright over CDP."""
        self._native_stderr_tail.clear()
        user_data_dir = self.profile_dir
        for arg in cdp_args:
            parsed = parse_chromium_switch(arg)
            if parsed is not None and parsed[1] == "user-data-dir" and parsed[2] and parsed[3]:
                user_data_dir = Path(parsed[3])
        port_file = user_data_dir / "DevToolsActivePort"
        if port_file.is_symlink():
            raise EngineError(f"Refusing symlinked DevToolsActivePort: {port_file}")
        with contextlib.suppress(OSError):
            port_file.unlink(missing_ok=True)

        with open_windows_fury_carrier(fury_cfg) as carrier:
            proc = await asyncio.create_subprocess_exec(
                str(executable),
                carrier.switch,
                *cdp_args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                startupinfo=carrier.startupinfo(),
            )
        self._cdp_browser_proc = proc
        self._native_stderr_task = asyncio.create_task(self._drain_native_stderr(proc.stderr))

        loop = asyncio.get_running_loop()
        ready_deadline = loop.time() + _NATIVE_FURY_READY_TIMEOUT
        cdp_port: int | None = None
        while cdp_port is None:
            if proc.returncode is not None:
                if self._native_stderr_task is not None:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(self._native_stderr_task, timeout=0.5)
                    self._native_stderr_task = None
                tail = " | ".join(self._native_stderr_tail)
                raise EngineError(
                    f"Windows Fury exited during CDP startup (code {proc.returncode})"
                    + (f": {tail}" if tail else "")
                )
            with contextlib.suppress(OSError, ValueError):
                if port_file.is_symlink():
                    raise EngineError(f"Refusing symlinked DevToolsActivePort: {port_file}")
                if port_file.is_file():
                    lines = port_file.read_text(encoding="utf-8").splitlines()
                    if lines:
                        candidate = int(lines[0].strip())
                        if 1 <= candidate <= 65535:
                            cdp_port = candidate
                            break
            if loop.time() >= ready_deadline:
                tail = " | ".join(self._native_stderr_tail)
                raise EngineError(
                    f"Windows Fury did not publish DevToolsActivePort within "
                    f"{_NATIVE_FURY_READY_TIMEOUT:.1f}s" + (f": {tail}" if tail else "")
                )
            await asyncio.sleep(0.02)

        self._cdp_browser = await self._playwright.chromium.connect_over_cdp(
            f"http://127.0.0.1:{cdp_port}"
        )
        contexts = getattr(self._cdp_browser, "contexts", ())
        if not contexts:
            raise EngineError("Windows Fury CDP endpoint exposed no default browser context")
        return contexts[0]

    async def _start_native_fury(
        self,
        executable: Path,
        fury_cfg: dict[str, Any],
        native_args: list[str],
    ) -> None:
        self._native_stderr_tail.clear()
        if sys.platform == "win32":
            with open_windows_fury_carrier(fury_cfg) as carrier:
                proc = await asyncio.create_subprocess_exec(
                    str(executable),
                    carrier.switch,
                    *native_args,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                    startupinfo=carrier.startupinfo(),
                )
            self._native_proc = proc
            self._native_stderr_task = asyncio.create_task(self._drain_native_stderr(proc.stderr))
            loop = asyncio.get_running_loop()
            ready_deadline = loop.time() + _NATIVE_FURY_READY_TIMEOUT
            while True:
                if proc.returncode is not None:
                    if self._native_stderr_task is not None:
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(self._native_stderr_task, timeout=0.5)
                        self._native_stderr_task = None
                    tail = " | ".join(self._native_stderr_tail)
                    raise EngineError(
                        f"Fury exited during startup (code {proc.returncode})"
                        + (f": {tail}" if tail else "")
                    )
                if has_visible_window(proc.pid):
                    break
                if loop.time() >= ready_deadline:
                    tail = " | ".join(self._native_stderr_tail)
                    raise EngineError(
                        f"Fury did not open a visible window within {_NATIVE_FURY_READY_TIMEOUT:.1f}s"
                        + (f": {tail}" if tail else "")
                    )
                await asyncio.sleep(0.02)
            return

        user_data_dir = self.profile_dir
        for arg in native_args:
            parsed = parse_chromium_switch(arg)
            if parsed is not None and parsed[1] == "user-data-dir" and parsed[2] and parsed[3]:
                user_data_dir = Path(parsed[3])
        lock_path = user_data_dir / "SingletonLock"
        version_path = user_data_dir / "RunningChromeVersion"
        prior_version_sig = _symlink_signature(version_path)

        with tempfile.TemporaryFile(mode="w+b") as cfg_file:
            cfg_file.write(json.dumps(fury_cfg).encode("utf-8"))
            cfg_file.flush()
            cfg_file.seek(0)
            fd = cfg_file.fileno()
            proc = await asyncio.create_subprocess_exec(
                str(executable),
                f"--fury-fp-fd={fd}",
                *native_args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                pass_fds=(fd,),
            )

        self._native_proc = proc
        self._native_stderr_task = asyncio.create_task(self._drain_native_stderr(proc.stderr))

        loop = asyncio.get_running_loop()
        ready_deadline = loop.time() + _NATIVE_FURY_READY_TIMEOUT
        lock_acquired = False
        while True:
            if proc.returncode is not None:
                if self._native_stderr_task is not None:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(self._native_stderr_task, timeout=0.5)
                    self._native_stderr_task = None
                tail = " | ".join(self._native_stderr_tail)
                raise EngineError(
                    f"Fury exited during startup (code {proc.returncode})"
                    + (f": {tail}" if tail else "")
                )
            with contextlib.suppress(OSError):
                if lock_path.is_symlink() and os.readlink(lock_path).endswith(f"-{proc.pid}"):
                    lock_acquired = True
                    # Chromium creates SingletonLock before installing its SIGINT handler;
                    # RunningChromeVersion appears after PostCreateMainMessageLoop().
                    cur_ver_sig = _symlink_signature(version_path)
                    if cur_ver_sig is not None and cur_ver_sig != prior_version_sig:
                        break
            if loop.time() >= ready_deadline:
                tail = " | ".join(self._native_stderr_tail)
                reason = (
                    "Fury acquired profile lock but did not refresh RunningChromeVersion"
                    if lock_acquired
                    else "Fury did not acquire profile lock"
                )
                raise EngineError(
                    f"{reason} within {_NATIVE_FURY_READY_TIMEOUT:.1f}s"
                    + (f": {tail}" if tail else "")
                )
            await asyncio.sleep(0.02)

    async def stop(self) -> None:
        self._cleanup_fury_launch()
        self._cdp_locale_override = None
        self._cdp_color_scheme = None
        self._locale_pending.clear()
        self._locale_reschedule.clear()
        for task in list(self._locale_tasks):
            task.cancel()
        for task in list(self._locale_tasks):
            with contextlib.suppress(BaseException):
                await task
        self._locale_tasks.clear()
        for cdp in list(self._locale_sessions.values()):
            with contextlib.suppress(Exception):
                await cdp.detach()
        self._locale_sessions.clear()
        if self._native_proc is not None:
            proc = self._native_proc
            self._native_proc = None
            if proc.returncode is None:
                # Chromium maps SIGTERM to SessionEnding() on macOS/Linux (skips cookie flush);
                # SIGINT runs AttemptExit() on POSIX and WM_CLOSE runs graceful shutdown on Windows.
                signaled = False
                if sys.platform != "win32":
                    try:
                        proc.send_signal(signal.SIGINT)
                        signaled = True
                    except ProcessLookupError:
                        pass
                else:
                    signaled = post_close_windows(proc.pid)
                if signaled:
                    try:
                        await asyncio.wait_for(
                            proc.wait(), timeout=_NATIVE_FURY_GRACEFUL_STOP_TIMEOUT
                        )
                    except asyncio.TimeoutError:
                        self._native_stop_forced = True
                        with contextlib.suppress(ProcessLookupError):
                            proc.terminate()
                        try:
                            await asyncio.wait_for(
                                proc.wait(), timeout=_NATIVE_FURY_FORCE_TERM_TIMEOUT
                            )
                        except asyncio.TimeoutError:
                            with contextlib.suppress(ProcessLookupError):
                                proc.kill()
                            with contextlib.suppress(asyncio.TimeoutError, Exception):
                                await asyncio.wait_for(
                                    proc.wait(), timeout=_NATIVE_FURY_FORCE_KILL_TIMEOUT
                                )
                    else:
                        if proc.returncode not in (0, None):
                            self._native_stop_forced = True
                elif proc.returncode is None:
                    self._native_stop_forced = True
                    with contextlib.suppress(ProcessLookupError):
                        proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=_NATIVE_FURY_FORCE_TERM_TIMEOUT)
                    except asyncio.TimeoutError:
                        with contextlib.suppress(ProcessLookupError):
                            proc.kill()
                        with contextlib.suppress(asyncio.TimeoutError, Exception):
                            await asyncio.wait_for(
                                proc.wait(), timeout=_NATIVE_FURY_FORCE_KILL_TIMEOUT
                            )
            self._native_exit_code = proc.returncode
        browser_close_sent = False
        if self._cdp_browser is not None:
            cdp_browser = self._cdp_browser
            self._cdp_browser = None
            new_cdp = getattr(cdp_browser, "new_browser_cdp_session", None)
            if callable(new_cdp):
                session = None
                with contextlib.suppress(Exception):
                    session = await new_cdp()
                    await session.send("Browser.close")
                    browser_close_sent = True
                if session is not None:
                    with contextlib.suppress(Exception):
                        await session.detach()
            with contextlib.suppress(Exception):
                await cdp_browser.close()
            self.context = None
        if self._cdp_browser_proc is not None:
            proc = self._cdp_browser_proc
            self._cdp_browser_proc = None
            if proc.returncode is None:
                if browser_close_sent:
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(
                            proc.wait(), timeout=_NATIVE_FURY_GRACEFUL_STOP_TIMEOUT
                        )
                if proc.returncode is None:
                    if sys.platform == "win32":
                        post_close_windows(proc.pid)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=_NATIVE_FURY_FORCE_TERM_TIMEOUT)
                    except asyncio.TimeoutError:
                        with contextlib.suppress(ProcessLookupError):
                            proc.terminate()
                        try:
                            await asyncio.wait_for(
                                proc.wait(), timeout=_NATIVE_FURY_FORCE_TERM_TIMEOUT
                            )
                        except asyncio.TimeoutError:
                            with contextlib.suppress(ProcessLookupError):
                                proc.kill()
                            with contextlib.suppress(asyncio.TimeoutError, Exception):
                                await asyncio.wait_for(
                                    proc.wait(), timeout=_NATIVE_FURY_FORCE_KILL_TIMEOUT
                                )
        if self._native_stderr_task is not None:
            task = self._native_stderr_task
            self._native_stderr_task = None
            if not task.done():
                task.cancel()
            with contextlib.suppress(BaseException):
                await task
        if self.context is not None:
            with contextlib.suppress(Exception):
                await self.context.close()
            self.context = None
        if self._playwright is not None:
            with contextlib.suppress(Exception):
                await self._playwright.stop()
            self._playwright = None
        if self.bridge is not None:
            await self.bridge.stop()
            self.bridge = None

    # --- helpers ----------------------------------------------------------

    def _target_version(self) -> str:
        if self._version:
            return self._version
        try:
            return infer_unbound_chrome_version(self.profile_dir, extra_args=self._extra_args)
        except ValueError as exc:
            raise EngineError(str(exc)) from exc

    def resolve_verified_executable(self) -> tuple[Path, str | None]:
        """Resolve the Chrome executable and verify it against the selected release."""
        try:
            requested_subprofiles(self._extra_args)
            is_guest_launch(self._extra_args)
        except ValueError as exc:
            raise EngineError(str(exc)) from exc
        target_version = self._target_version()
        executable = self._resolve_executable(target_version)
        self._selected_executable = executable
        try:
            selected_release = get_release(target_version)
            digest = verify_release_executable(
                selected_release,
                executable,
                cache=self._fury_bundle_cache,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            raise EngineError(str(exc)) from exc
        return executable, digest

    def _resolve_executable(self, version: str | None = None) -> Path:
        if self._executable:
            path = Path(self._executable)
            if not path.is_file():
                raise EngineNotInstalled(f"Browser executable not found: {path}")
            return path
        target_version = version or self._target_version()
        installed = fetch.installed_executable(target_version)
        if not installed:
            raise EngineNotInstalled(
                "fingerprint-chromium is not installed; run: python -m chrome_engine fetch"
            )
        return installed

    def _resolve_persona(self) -> personas.Persona:
        target_platform = (
            self._persona.platform if self._persona is not None else self._platform or host_os()
        )
        # shortcut: fail closed until native WebGPU covers service/cross-realm workers.
        if target_platform != host_os() and not self._allow_unsupported:
            raise EngineError(
                f"A {target_platform} persona cannot be presented consistently on a "
                f"{host_os()} host: native worker WebGPU can reveal the host GPU; "
                "use a same-OS profile until a verified native core is available"
            )
        if self._persona is not None:
            pinned = {
                k: v or None
                for k, v in (("timezone", self._timezone), ("locale", self._locale))
                if v is not None
            }
            persona = replace(self._persona, **pinned)
        else:
            if target_platform == "macos" and self._selected_executable is not None:
                has_026 = _has_verified_apple_silicon_026(
                    self._selected_executable,
                    target_platform,
                    cache=self._verified_bundle_cache,
                    fury_cache=self._fury_bundle_cache,
                )
            elif target_platform == "windows" and self._selected_executable is not None:
                has_026 = is_verified_fury_bundle(
                    self._selected_executable,
                    cache=self._fury_bundle_cache,
                )
            else:
                has_026 = True
            if self._selected_executable is not None and target_platform == "macos":
                existing = personas.load(self.profile_dir)
                if (
                    existing is not None
                    and existing.platform == target_platform
                    and existing.requires_apple_silicon_026
                    and not has_026
                    and not self._allow_unsupported
                ):
                    raise EngineError(
                        "macOS Apple Silicon device/display persona requires a verified 026+ "
                        "Chromium bundle (active binary lacks 026 capability)"
                    )
            persona = personas.load_or_create(
                self.profile_dir,
                self._platform or host_os(),
                coherence_026=has_026,
                timezone=self._timezone,
                locale=self._locale,
            )
        level, reason = personas.compatibility(host_os(), persona.platform)
        if level == personas.UNSUPPORTED and not self._allow_unsupported:
            raise EngineError(
                f"A {persona.platform} persona cannot be presented consistently on a "
                f"{host_os()} host: {reason}"
            )
        if level != personas.OK:
            self.warnings.append(f"{persona.platform} persona on {host_os()}: {reason}")
        return persona

    async def _lookup_geo(self) -> ExitGeo:
        assert self.bridge is not None
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(None, lookup, self.bridge.url)
        except Exception as e:
            # Launching anyway would show the host's timezone behind the proxy.
            raise EngineError(
                f"Could not place the proxy's exit IP ({type(e).__name__}: {e}); "
                "pin a timezone and locale or pass geoip=False"
            ) from e

    def _ignored_default_args(self) -> list[str]:
        ignored = [arg for arg in IGNORED_DEFAULT_ARGS if self.sandbox or arg != "--no-sandbox"]
        features = playwright_disabled_features_arg()
        if features:
            ignored.append(features)
        else:
            self.warnings.append(
                "Playwright's --disable-features list could not be removed: third-party "
                "storage partitioning and HTTPS upgrades stay off"
            )
        return ignored

    async def _restore_default_downloads(self) -> None:
        """Reset Playwright's temp-UUID download override back to native Chrome downloads."""
        browser = getattr(self.context, "browser", None)
        new_cdp = getattr(browser, "new_browser_cdp_session", None)
        if not callable(new_cdp):
            return
        cdp = None
        try:
            cdp = await new_cdp()
            await cdp.send(
                "Browser.setDownloadBehavior",
                {"behavior": "default", "eventsEnabled": False},
            )
        except Exception as exc:
            self.warnings.append(
                f"Could not restore browser default download behavior ({type(exc).__name__}: {exc})"
            )
        finally:
            if cdp is not None:
                with contextlib.suppress(Exception):
                    await cdp.detach()

    def _spawn_locale_task(self, coro: Any) -> None:
        try:
            task = asyncio.create_task(coro)
        except RuntimeError:
            coro.close()
            return
        self._locale_tasks.add(task)
        task.add_done_callback(self._locale_tasks.discard)

    def _schedule_page_locale(self, page: Any) -> None:
        if (
            not self._cdp_locale_override
            or page in self._locale_sessions
            or (hasattr(page, "is_closed") and page.is_closed())
        ):
            return
        if page in self._locale_pending:
            self._locale_reschedule.add(page)
            return
        self._spawn_locale_task(self._apply_page_locale(page))

    async def _refresh_locale_session(self, page: Any, cdp: Any) -> None:
        locale = self._cdp_locale_override
        if not locale or (hasattr(page, "is_closed") and page.is_closed()):
            return
        with contextlib.suppress(Exception):
            await cdp.send("Emulation.setLocaleOverride", {"locale": locale})

    def _reconcile_page_locales(self) -> None:
        if not self._cdp_locale_override or self.context is None:
            return
        for p in list(getattr(self.context, "pages", ())):
            self._schedule_page_locale(p)
        for p, cdp in list(self._locale_sessions.items()):
            self._spawn_locale_task(self._refresh_locale_session(p, cdp))

    def _on_page_closed(self, page: Any) -> None:
        self._locale_sessions.pop(page, None)
        self._locale_pending.discard(page)
        self._locale_reschedule.discard(page)
        self._reconcile_page_locales()

    def _on_frame_navigated(self, page: Any, frame: Any) -> None:
        if not hasattr(page, "main_frame") or frame == page.main_frame:
            self._reconcile_page_locales()

    async def _apply_page_locale(self, page: Any) -> None:
        # shortcut: pre-027 CDP Emulation.setLocaleOverride gives eventual recovery (~5-20ms en-US window on renderer-singleton owner swap or cross-origin noopener boot); native 027 LocaleController::Init() gives continuous zero-gap locale and retires this path via LOCALE_SPEECH_FONT_027_BUNDLES.
        locale = self._cdp_locale_override
        if (
            not locale
            or page in self._locale_sessions
            or page in self._locale_pending
            or self.context is None
            or not hasattr(self.context, "new_cdp_session")
            or (hasattr(page, "is_closed") and page.is_closed())
        ):
            return
        self._locale_pending.add(page)
        self._locale_reschedule.discard(page)
        try:
            with contextlib.suppress(Exception):
                cdp = await self.context.new_cdp_session(page)
                retry_delays = (0.01, 0.025, 0.05, 0.1)
                for attempt in range(len(retry_delays) + 1):
                    try:
                        await cdp.send("Emulation.setLocaleOverride", {"locale": locale})
                        break
                    except Exception as exc:
                        # Sibling close/navigation may still be tearing down Mojo ownership in the same renderer.
                        if attempt < len(retry_delays) and "Another locale override" in str(exc):
                            await asyncio.sleep(retry_delays[attempt])
                            if self._cdp_locale_override and not (
                                hasattr(page, "is_closed") and page.is_closed()
                            ):
                                continue
                        with contextlib.suppress(Exception):
                            await cdp.detach()
                        return
                    except BaseException:
                        with contextlib.suppress(Exception):
                            await cdp.detach()
                        raise
                if not self._cdp_locale_override or (
                    hasattr(page, "is_closed") and page.is_closed()
                ):
                    with contextlib.suppress(Exception):
                        await cdp.detach()
                    return
                self._locale_sessions[page] = cdp
                if page in self._locale_reschedule:
                    self._locale_reschedule.discard(page)
                    self._spawn_locale_task(self._refresh_locale_session(page, cdp))
        finally:
            self._locale_pending.discard(page)
            if (
                page in self._locale_reschedule
                and page not in self._locale_sessions
                and self._cdp_locale_override
                and not (hasattr(page, "is_closed") and page.is_closed())
            ):
                self._locale_reschedule.discard(page)
                self._schedule_page_locale(page)

    def _watch(
        self, page: Any, *, apply_locale: bool = True, apply_color_scheme: bool = True
    ) -> None:
        page.on("crash", lambda p: self.crashes.append(p.url))
        if apply_color_scheme and self._cdp_color_scheme and hasattr(page, "emulate_media"):
            self._spawn_locale_task(self._apply_page_color_scheme(page))
        if self._cdp_locale_override and hasattr(page, "on"):
            page.on("close", lambda *_: self._on_page_closed(page))
            page.on("framenavigated", lambda frame: self._on_frame_navigated(page, frame))
        if apply_locale:
            self._schedule_page_locale(page)

    async def _apply_page_color_scheme(self, page: Any) -> None:
        scheme = self._cdp_color_scheme
        if not scheme or (hasattr(page, "is_closed") and page.is_closed()):
            return
        with contextlib.suppress(Exception):
            await page.emulate_media(color_scheme=scheme)
