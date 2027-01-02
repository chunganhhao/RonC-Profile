import asyncio
import contextlib
import ctypes
import errno
import functools
import itertools
import json
import math
import os
import pathlib
import re
import signal
import sys
import tempfile
import uuid
import zlib
from collections.abc import Callable
from time import perf_counter
from typing import Any

sys.path.insert(
    0,
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
)

from chrome_engine.fury import headed_window_scale, headed_window_size
from src.core.config import (
    DATA_DIR,
    HEADLESS,
    PROFILES_FILE,
    RESTORE_TABS,
    PendingProfileDeleteError,
    PinnedStorageRoot,
    StorageVolumeUnmountedError,
    ensure_data_dir,
    require_data_dir_mounted,
    require_no_pending_delete,
    storage_root_identity,
)
from src.core.strings import LAUNCH_STORE_BUSY_CODE
from src.services.browser import control, session
from src.services.browser import display as xvfb
from src.services.browser.camoucat_loader import ensure_camoucat_ready
from src.services.browser.fingerprint import (
    available_gpus,
    fingerprint_path,
    load_or_create,
    save_fingerprint,
)
from src.services.browser.lease import (
    has_profile_lease,
    is_profile_lease_held,
    pin_profile_lease_dir,
    profile_lease,
    publish_ready_lease_owner,
    verify_profile_lease_dir,
)
from src.services.browser.process import (
    DOWNLOAD_DRAIN_SECONDS,
    raise_open_file_limit,
    read_runner_proxy_arg,
    watch_launcher,
)
from src.services.browser.search import ensure_google_search
from src.services.browser.timing import launch_stage, report_timing
from src.services.proxy.geo_check import requests_proxy_url
from src.utils.proxy_parser import parse_proxy, require_proxy
from src.utils.validation import normalize_start_url

_shutdown = asyncio.Event()

# How often the open tabs are snapshotted. The browser is stopped by killing
# this process, so whatever was saved last is what the next launch reopens.
TAB_SNAPSHOT_SECONDS = 2.0

_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def _default_downloads_dir() -> pathlib.Path:
    return pathlib.Path.home() / "Downloads"


def _truncate_download_name(name: str, max_len: int = 200) -> str:
    if len(name) <= max_len:
        return name
    p = pathlib.Path(name)
    suffix = p.suffix if 0 < len(p.suffix) <= 32 else ""
    stem = name[: len(name) - len(suffix)] if suffix else name
    max_stem = max(1, max_len - len(suffix))
    truncated_stem = stem[:max_stem].rstrip(". ") or "download"
    return f"{truncated_stem}{suffix}"


def _safe_download_name(suggested: str | None) -> str:
    """Sanitize a browser-suggested filename into a safe single-segment basename."""
    cleaned = re.sub(r"[\x00-\x1f\x7f]", "", suggested or "")
    parts = [part for part in re.split(r"[/\\]+", cleaned) if part]
    if not parts:
        return "download"
    candidate = re.sub(r"^[A-Za-z]:", "", parts[-1]).replace(":", "_")
    name = candidate.strip().rstrip(". ")
    if not name or name in {".", ".."} or not name.strip("."):
        return "download"
    name = _truncate_download_name(name)
    base = name.split(".", 1)[0].rstrip(" ").upper()
    if base in _WINDOWS_RESERVED_NAMES:
        name = _truncate_download_name(f"_{name}")
    return name


_PUBLISH_UNSUPPORTED_ERRNOS = frozenset(
    {
        errno.EPERM,
        errno.EOPNOTSUPP,
        errno.ENOTSUP,
        errno.EXDEV,
        errno.EMLINK,
        errno.EACCES,
        errno.ENOSYS,
        errno.EINVAL,
    }
)
_DARWIN_RENAME_EXCL = 0x00000004
_LINUX_AT_FDCWD = -100
_LINUX_RENAME_NOREPLACE = 1


@functools.lru_cache(maxsize=1)
def _darwin_renamex_np() -> Callable[[bytes, bytes, int], int] | None:
    try:
        libc = ctypes.CDLL("libSystem.B.dylib", use_errno=True)
    except OSError:
        return None
    fn = getattr(libc, "renamex_np", None)
    if fn is None:
        return None
    fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    return fn


@functools.lru_cache(maxsize=1)
def _linux_renameat2() -> Callable[[int, bytes, int, bytes, int], int] | None:
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError:
        return None
    fn = getattr(libc, "renameat2", None)
    if fn is None:
        return None
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    return fn


def _rename_noreplace(src: pathlib.Path, dest: pathlib.Path) -> None:
    """Atomically move `src` to `dest` without replacing an existing target."""
    if os.name == "nt":
        os.rename(src, dest)
        return
    if sys.platform == "darwin":
        fn = _darwin_renamex_np()
        if fn is None:
            raise NotImplementedError("renamex_np is unavailable on this macOS runtime")
        ctypes.set_errno(0)
        rc = fn(os.fsencode(src), os.fsencode(dest), _DARWIN_RENAME_EXCL)
    elif sys.platform.startswith("linux"):
        fn = _linux_renameat2()
        if fn is None:
            raise NotImplementedError("renameat2 is unavailable on this Linux runtime")
        ctypes.set_errno(0)
        rc = fn(
            _LINUX_AT_FDCWD,
            os.fsencode(src),
            _LINUX_AT_FDCWD,
            os.fsencode(dest),
            _LINUX_RENAME_NOREPLACE,
        )
    else:
        raise NotImplementedError("atomic no-replace rename is not available on this platform")
    if rc != 0:
        err = ctypes.get_errno() or errno.EIO
        raise OSError(err, os.strerror(err), str(src), None, str(dest))


def _publish_download(
    staged_path: pathlib.Path, downloads_dir: pathlib.Path, filename: str
) -> tuple[pathlib.Path, bool]:
    """Atomically publish `staged_path` into `downloads_dir` without overwriting.

    Returns `(published_path, preserved_recovery_path)`.
    """
    downloads_dir.mkdir(parents=True, exist_ok=True)
    root = downloads_dir.resolve()
    p = pathlib.Path(filename)
    stem, suffix = (
        (filename, "") if filename.startswith(".") and not p.suffix else (p.stem, p.suffix)
    )
    candidates = itertools.chain(
        (filename,),
        (f"{stem} ({idx}){suffix}" for idx in range(1, 10_000)),
        (f"{stem} ({uuid.uuid4().hex[:8]}){suffix}" for _ in range(1000)),
    )
    allow_hardlink = True
    for candidate_name in candidates:
        dest = downloads_dir / candidate_name
        if dest.parent.resolve() != root or dest.name != candidate_name:
            continue
        if allow_hardlink:
            try:
                os.link(staged_path, dest)
                return dest, False
            except FileExistsError:
                continue
            except NotImplementedError:
                allow_hardlink = False
            except OSError as exc:
                if exc.errno not in _PUBLISH_UNSUPPORTED_ERRNOS:
                    raise
                allow_hardlink = False
        try:
            _rename_noreplace(staged_path, dest)
            return dest, False
        except FileExistsError:
            continue
        except NotImplementedError:
            return staged_path, True
        except OSError as exc:
            if exc.errno in _PUBLISH_UNSUPPORTED_ERRNOS:
                return staged_path, True
            raise
    raise OSError(f"Could not publish download destination for {filename!r} in {downloads_dir}")


async def _persist_download(
    download: object,
    downloads_dir: pathlib.Path | None = None,
) -> pathlib.Path | None:
    """Persist a Playwright Firefox/Camoufox download to `downloads_dir` before context exit."""
    # shortcut: Playwright Python does not expose Firefox's internal-browser-default Juggler option, so persist Camoufox downloads via page.on("download") -> save_as.
    name = _safe_download_name(getattr(download, "suggested_filename", None))
    staged_path: pathlib.Path | None = None
    staged_complete = False
    published_dest: pathlib.Path | None = None
    try:
        failure_fn = getattr(download, "failure", None)
        if callable(failure_fn) and await failure_fn():
            return None
        target_dir = downloads_dir if downloads_dir is not None else _default_downloads_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=target_dir, prefix=".ronc-download-", suffix=".part", delete=False
        ) as tmp:
            staged_path = pathlib.Path(tmp.name)
        await download.save_as(str(staged_path))
        staged_complete = True
        published, preserved = _publish_download(staged_path, target_dir, name)
        if preserved:
            _safe_print(f"Download saved at recovery path ({name}): {published}")
            return published
        published_dest = published
        return published
    except Exception as exc:
        if staged_complete and staged_path is not None and staged_path.exists():
            _safe_print(
                f"Download publish failed ({name}: {_compact_error(exc, 160)}); "
                f"kept recovery file: {staged_path}"
            )
            return staged_path
        _safe_print(f"Download save failed ({name}): {_compact_error(exc, 160)}")
        return None
    finally:
        if staged_path is not None and (not staged_complete or published_dest is not None):
            with contextlib.suppress(OSError):
                staged_path.unlink(missing_ok=True)


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _safe_print(message: str) -> None:
    with contextlib.suppress(BrokenPipeError):
        try:
            print(message, flush=True)
        except UnicodeEncodeError:
            fallback = (message + "\n").encode("utf-8", errors="replace")
            sys.stdout.buffer.write(fallback)
            sys.stdout.flush()


def _compact_error(exc: Exception, limit: int = 700) -> str:
    text = " ".join(str(exc).split())
    if "Call log:" in text:
        text = text.split("Call log:", 1)[0].strip()
    if len(text) > limit:
        return text[:limit] + "..."
    return text


def _setup_signals(loop: asyncio.AbstractEventLoop) -> None:
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, _shutdown.set)
    except NotImplementedError:
        pass


def _open_urls(context: object) -> list[str]:
    return [p.url for p in context.pages if not p.is_closed()]


async def restore_tabs(
    context: object,
    urls: list[str],
    *,
    on_page: Callable[[object], None] | None = None,
) -> int:
    """Reopen saved tabs: the first in the existing blank tab, the rest in new ones.

    Waits only for navigation to commit, so a slow site does not hold up the
    launch; a tab that fails to load stays open on whatever it reached.
    """
    if not urls:
        return 0
    first = context.pages[0] if context.pages else await context.new_page()
    pages = [first] + [await context.new_page() for _ in urls[1:]]
    if on_page is not None:
        for page in pages:
            on_page(page)

    async def go(page: object, url: str) -> bool:
        try:
            await page.goto(url, wait_until="commit", timeout=15_000)
            return True
        except Exception as e:
            _safe_print(f"Could not restore tab {url}: {_compact_error(e, 120)}")
            return False

    loaded = await asyncio.gather(*(go(p, u) for p, u in zip(pages, urls, strict=True)))
    await pages[0].bring_to_front()
    return sum(loaded)


async def snapshot_tabs(context: object, profile_dir: str, stop: asyncio.Event) -> None:
    """Save the open tabs whenever they change, until `stop` is set."""
    last: list[str] = []
    while not stop.is_set():
        # asyncio.TimeoutError, not the builtin: they only became one in 3.11.
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=TAB_SNAPSHOT_SECONDS)
        if stop.is_set():
            # The last tab closing ends the session; keep the previous snapshot
            # instead of saving the now-empty window.
            return
        urls = session.restorable(_open_urls(context))
        if urls and urls != last and session.save(profile_dir, urls):
            last = urls


def geo_overrides(timezone: str, locale: str) -> dict:
    """Launch options that pin the timezone / locale instead of following the IP.

    Camoufox's geoip only fills in the timezone and locale when they are unset
    (setdefault for the config key, and `locale=` is applied after geoip), so the
    pinned values win while geolocation and the WebRTC IP still follow the proxy.
    """
    options: dict = {}
    if timezone:
        options["config"] = {"timezone": timezone}
    if locale:
        options["locale"] = locale
    return options


def _read_profile_extra(profile_name: str) -> dict:
    """Read optional hardware/startup settings from profiles.json if available."""
    try:
        path = pathlib.Path(PROFILES_FILE)
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data.get(profile_name), dict):
                return data[profile_name]
    except Exception:
        pass
    return {}


def _async_camoucat(**kwargs: Any) -> Any:
    ensure_camoucat_ready()
    from camoucat.async_api import AsyncCamoucat

    return AsyncCamoucat(**kwargs)


def exit_ip(proxy_str: str) -> str:
    """The exit IP Camoucat's geoip should use, looked up with DNS through the proxy.

    With `geoip=True` Camoucat looks it up itself, and for a socks5:// or
    socks4:// proxy that resolves the lookup hosts with the machine's own
    resolver at every launch.
    """
    from camoucore.ip import public_ip

    try:
        return public_ip(requests_proxy_url(proxy_str))
    except Exception as e:
        # The raw error is a urllib3 retry chain (class names, object addresses,
        # the lookup host); log it, but report something a user can act on.
        if not proxy_str or proxy_str == "None":
            raise
        _safe_print(f"Exit IP lookup failed: {_compact_error(e, 300)}")
        parsed = parse_proxy(proxy_str)
        server = parsed["server"].split("://", 1)[-1] if parsed else "the proxy"
        raise ProxyUnreachable(f"no internet connection through proxy {server}") from e


class ProxyUnreachable(RuntimeError):
    pass


def _stable_locale_with_region(
    profile_dir: str, ip: str, *, persist: bool = True
) -> tuple[str, str | None]:
    from camoucore.geolocation import get_geolocation

    from chrome_engine.geo import remembered_locale

    locale = get_geolocation(ip).locale
    chosen = remembered_locale(profile_dir, locale.region, locale.as_string, persist=persist)
    return chosen, locale.region


def stable_locale(profile_dir: str, ip: str, *, persist: bool = True) -> str:
    """The locale for `ip`, kept per profile while the IP stays in one country.

    Left to geoip, Camoucat would pick a new locale for the country on every launch.
    """
    chosen, _ = _stable_locale_with_region(profile_dir, ip, persist=persist)
    return chosen


def pin_geoip_locale(locale: str) -> None:
    """Make Camoucat's geoip draw `locale` instead of a random one for the IP's country.

    Passing `locale=` is not enough: geoip still draws at random and fills the
    locale keys with setdefault, and `locale=` only overwrites the script when
    its own locale has one. Keeping zh-HK after a draw of en-Latn-HK would
    present zh-Latn-HK. This runner is one process per profile, so the patch
    only affects this launch.
    """
    from camoucore.locales import SELECTOR, normalize_locale

    pinned = normalize_locale(locale)
    SELECTOR.from_region = lambda region: pinned


def _is_plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _camoufox_host_os_key() -> str:
    if sys.platform == "darwin":
        return "mac"
    if sys.platform == "win32":
        return "win"
    return "lin"


def _plausible_cross_os_dpr(
    drawn_dpr: Any,
    target_os: str,
    plausible_dpr: dict[str, tuple[int | float, ...]],
) -> int | float | None:
    """Return a plausible DPR for a cross-OS profile so the host display scale does not leak."""
    allowed = plausible_dpr.get(target_os)
    if not allowed:
        return None
    if (
        isinstance(drawn_dpr, (int, float))
        and not isinstance(drawn_dpr, bool)
        and math.isfinite(drawn_dpr)
        and drawn_dpr > 0
    ):
        if float(drawn_dpr) in {float(v) for v in allowed}:
            return drawn_dpr
        return None
    return allowed[0]


def _parse_positive_dpr(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if math.isfinite(parsed) and parsed > 0:
        return parsed
    return None


def _dpr_values_match(saved: Any, pinned: str) -> bool:
    saved_num = _parse_positive_dpr(saved)
    pinned_num = _parse_positive_dpr(pinned)
    if saved_num is None or pinned_num is None:
        return False
    return math.isclose(saved_num, pinned_num, rel_tol=0.0, abs_tol=1e-6)


def _read_pinned_dpr(profile_dir: str | os.PathLike[str] | None) -> str | None:
    if not profile_dir:
        return None
    path = pathlib.Path(profile_dir) / session.LAUNCHER_DPR_FILE
    try:
        if path.is_symlink() or not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    val = data.get("devPixelsPerPx")
    if isinstance(val, str) and _parse_positive_dpr(val) is not None:
        return val.strip()
    return None


def _write_pinned_dpr(profile_dir: str | os.PathLike[str] | None, value: str | None) -> None:
    if not profile_dir:
        return
    parent = pathlib.Path(profile_dir)
    path = parent / session.LAUNCHER_DPR_FILE
    tmp: pathlib.Path | None = None
    try:
        if parent.is_symlink() or path.is_symlink():
            return
        if value is None:
            path.unlink(missing_ok=True)
            return
        if not parent.is_dir():
            return
        tmp = path.with_suffix(".json.tmp")
        if tmp.is_symlink():
            return
        tmp.write_text(json.dumps({"devPixelsPerPx": value}), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        if tmp is not None and not tmp.is_symlink():
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
        return


def _apply_cross_os_dpr_pref(
    launch_config: dict[str, Any],
    fp: dict[str, Any],
    os_type: str,
    *,
    compact_pinned_dpr: str | None = None,
    persist: bool = True,
) -> str | None:
    """Pin devPixelsPerPx for cross-OS non-compact launches without setting config keys.

    Returns a non-empty scale string to record as launcher-managed, ``""`` to clear
    a previous record, or ``None`` to leave the record unchanged.
    """
    if not isinstance(fp, dict) or not fp:
        return None
    user_data_dir = launch_config.get("user_data_dir")
    if compact_pinned_dpr and _parse_positive_dpr(compact_pinned_dpr) is not None:
        if persist:
            _write_pinned_dpr(user_data_dir, compact_pinned_dpr)
        return compact_pinned_dpr
    cfg_dpr = (launch_config.get("config") or {}).get("window.devicePixelRatio")
    if _parse_positive_dpr(cfg_dpr) is not None or "layout.css.devPixelsPerPx" in (
        launch_config.get("firefox_user_prefs") or {}
    ):
        if persist:
            _write_pinned_dpr(user_data_dir, None)
        return ""
    ensure_camoucat_ready()
    from camoucat import coherence
    from camoucat.utils import saved_pref

    target_os = {"windows": "win", "macos": "mac", "linux": "lin"}.get(os_type, "win")
    drawn_dpr = (fp.get("window") or {}).get("devicePixelRatio")
    # Return before touching prefs so upstream zoom repair runs, but record
    # the effective repaired scale so a later fingerprint reset can clear it.
    if coherence.is_zoomed_ratio(drawn_dpr, target_os):
        probe: dict[str, Any] = {"window.devicePixelRatio": drawn_dpr}
        coherence.repair_device_pixel_ratio(probe, target_os)
        repaired_dpr = _parse_positive_dpr(probe.get("window.devicePixelRatio"))
        if repaired_dpr is not None:
            pinned_str = f"{repaired_dpr:g}"
            if persist:
                _write_pinned_dpr(user_data_dir, pinned_str)
            return pinned_str
        return None
    host_os = _camoufox_host_os_key()
    # On headful Linux full-scale launches (no config["window.devicePixelRatio"]),
    # camoucat clamps with _physical_scale(config) before checking outer size with
    # _physical_scale(config, prefs), so setting devPixelsPerPx alone would raise ValueError.
    if target_os != host_os and not (host_os == "lin" and launch_config.get("headless") is False):
        cross_dpr = _plausible_cross_os_dpr(drawn_dpr, target_os, coherence.PLAUSIBLE_DPR)
        if cross_dpr is not None:
            pinned_str = f"{float(cross_dpr):g}"
            launch_config.setdefault("firefox_user_prefs", {})["layout.css.devPixelsPerPx"] = (
                pinned_str
            )
            if persist:
                _write_pinned_dpr(user_data_dir, pinned_str)
            return pinned_str
    # Clear a scale pinned by an earlier cross-OS launch only if it still matches our record.
    recorded = _read_pinned_dpr(user_data_dir)
    if recorded is None:
        return None
    saved = saved_pref(user_data_dir, "layout.css.devPixelsPerPx")
    if _dpr_values_match(saved, recorded):
        launch_config.setdefault("firefox_user_prefs", {})["layout.css.devPixelsPerPx"] = "-1.0"
    if persist:
        _write_pinned_dpr(user_data_dir, None)
    return ""


def _apply_compact_camoufox_window(
    launch_config: dict[str, Any],
    fp: dict[str, Any],
    profile_name: str,
) -> str | None:
    """Override Camoufox headed window geometry via config without mutating fp."""
    if headed_window_scale() >= 0.99:
        return None

    ensure_camoucat_ready()
    from camoucat import coherence
    from camoucat.fingerprints import (
        clamp_screen_to_display,
        clamp_window_dimensions,
        clamp_window_position,
        fix_hardware_concurrency,
        fix_navigator_arch,
        follow_baseline_protection,
        from_fpgen,
        raise_screen_to_modern_floor,
    )
    from camoucat.utils import _physical_scale, get_screen_cons, get_target_os, has_display

    proj = from_fpgen(fp)
    existing_cfg = launch_config.get("config")
    has_caller_nav = isinstance(existing_cfg, dict) and any(
        k.startswith("navigator.") for k in existing_cfg
    )
    has_caller_dpr = isinstance(existing_cfg, dict) and "window.devicePixelRatio" in existing_cfg
    if isinstance(existing_cfg, dict):
        proj.update(existing_cfg)
    target_os = get_target_os(proj)

    # Mirror camoucore/camoucat/utils.py DPR zoom repair before compact sizing,
    # and pin plausible cross-OS DPR so HiDPI hosts do not leak their own scale.
    prefs = launch_config.get("firefox_user_prefs") or {}
    has_caller_scale = "layout.css.devPixelsPerPx" in prefs
    try:
        parsed_scale = float(prefs.get("layout.css.devPixelsPerPx") or -1)
    except (TypeError, ValueError):
        parsed_scale = -1.0
    caller_scale = parsed_scale if math.isfinite(parsed_scale) and parsed_scale > 0 else None
    drawn_dpr = (fp.get("window") or {}).get("devicePixelRatio")
    dpr_pinned = False
    if not has_caller_dpr and coherence.is_zoomed_ratio(drawn_dpr, target_os):
        proj["window.devicePixelRatio"] = drawn_dpr
        coherence.repair_device_pixel_ratio(proj, target_os, caller_scale)
        dpr_pinned = True
    elif not has_caller_dpr and not has_caller_scale and target_os != _camoufox_host_os_key():
        cross_dpr = _plausible_cross_os_dpr(drawn_dpr, target_os, coherence.PLAUSIBLE_DPR)
        if cross_dpr is not None:
            proj["window.devicePixelRatio"] = cross_dpr
            dpr_pinned = True

    if coherence.screen_is_implausible(proj):
        coherence.repair_screen_orientation(proj)
        raise_screen_to_modern_floor(proj)
    raise_screen_to_modern_floor(proj)

    screen_cons = get_screen_cons(False) if has_display(os.environ) else None
    if screen_cons:
        fit = _physical_scale(proj)
        max_w = screen_cons.max_width and int(screen_cons.max_width / fit)
        max_h = screen_cons.max_height and int(screen_cons.max_height / fit)
        clamp_screen_to_display(proj, max_w, max_h)

    orig_mtp = proj.get("navigator.maxTouchPoints")
    follow_baseline_protection(proj, target_os)
    mtp_changed = (
        "navigator.maxTouchPoints" in proj and proj["navigator.maxTouchPoints"] != orig_mtp
    )
    clamp_window_dimensions(proj)
    clamp_window_position(proj)

    sw = proj.get("screen.width")
    sh = proj.get("screen.height")
    if not (_is_plain_int(sw) and _is_plain_int(sh)) or sw < 1 or sh < 1:
        return

    raw_aw = proj.get("screen.availWidth")
    raw_ah = proj.get("screen.availHeight")
    avail_w = min(sw, raw_aw if (_is_plain_int(raw_aw) and raw_aw > 0) else sw)
    avail_h = min(sh, raw_ah if (_is_plain_int(raw_ah) and raw_ah > 0) else sh)

    ow_orig = (
        proj.get("window.outerWidth") if _is_plain_int(proj.get("window.outerWidth")) else avail_w
    )
    oh_orig = (
        proj.get("window.outerHeight") if _is_plain_int(proj.get("window.outerHeight")) else avail_h
    )
    iw_orig = (
        proj.get("window.innerWidth") if _is_plain_int(proj.get("window.innerWidth")) else ow_orig
    )
    ih_orig = (
        proj.get("window.innerHeight")
        if _is_plain_int(proj.get("window.innerHeight"))
        else max(1, oh_orig - coherence.BROWSER_CHROME_HEIGHT)
    )
    chrome_w = max(0, min(64, ow_orig - iw_orig))
    chrome_h = max(coherence.BROWSER_CHROME_HEIGHT, min(180, oh_orig - ih_orig))

    seed = zlib.crc32(profile_name.encode("utf-8")) & 0xFFFFFFFF
    target_ow, target_oh = headed_window_size(sw, sh, avail_h, seed=seed)
    target_ow = min(avail_w, target_ow)
    target_oh = min(avail_h, target_oh)
    target_iw = max(1, target_ow - chrome_w)
    target_ih = max(1, target_oh - chrome_h)

    orig_x = proj.get("window.screenX") if _is_plain_int(proj.get("window.screenX")) else 0
    orig_y = proj.get("window.screenY") if _is_plain_int(proj.get("window.screenY")) else 0
    screen_x = max(0, min(orig_x, max(0, sw - target_ow)))
    screen_y = max(0, min(orig_y, max(0, sh - target_oh)))

    avail_left = (
        proj.get("screen.availLeft") if _is_plain_int(proj.get("screen.availLeft")) else None
    )
    avail_top = proj.get("screen.availTop") if _is_plain_int(proj.get("screen.availTop")) else None
    if avail_left is not None:
        if 0 <= avail_left < sw:
            avail_w = min(avail_w, sw - avail_left)
        else:
            avail_left = 0
    if avail_top is not None:
        if 0 <= avail_top < sh:
            avail_h = min(avail_h, sh - avail_top)
        else:
            avail_top = 0

    cfg_override = launch_config.setdefault("config", {})
    cfg_override["screen.width"] = sw
    cfg_override["screen.height"] = sh
    cfg_override["screen.availWidth"] = avail_w
    cfg_override["screen.availHeight"] = avail_h
    if avail_left is not None:
        cfg_override["screen.availLeft"] = avail_left
    if avail_top is not None:
        cfg_override["screen.availTop"] = avail_top
    if dpr_pinned and proj.get("window.devicePixelRatio") is not None:
        cfg_override["window.devicePixelRatio"] = proj["window.devicePixelRatio"]
    if mtp_changed:
        cfg_override["navigator.maxTouchPoints"] = proj["navigator.maxTouchPoints"]
        if not has_caller_nav:
            fix_navigator_arch(proj, target_os)
            fix_hardware_concurrency(proj, can_pin=False)
            for nav_key in (
                "navigator.platform",
                "navigator.oscpu",
                "navigator.hardwareConcurrency",
            ):
                if nav_key in proj:
                    cfg_override[nav_key] = proj[nav_key]
    cfg_override["window.outerWidth"] = target_ow
    cfg_override["window.outerHeight"] = target_oh
    cfg_override["window.innerWidth"] = target_iw
    cfg_override["window.innerHeight"] = target_ih
    cfg_override["window.screenX"] = screen_x
    cfg_override["window.screenY"] = screen_y
    launch_config["i_know_what_im_doing"] = True
    if dpr_pinned and not has_caller_scale and proj.get("window.devicePixelRatio") is not None:
        return f"{float(proj['window.devicePixelRatio']):g}"
    return None


async def run_browser(
    profile_name: str,
    proxy_str: str,
    os_type: str,
    timezone: str = "",
    locale: str = "",
    core_version: str = "",
) -> int:
    launch_started = perf_counter()
    try:
        proxy_config = require_proxy(proxy_str)
    except ValueError as exc:
        _safe_print(f"LAUNCH_FAILED: {exc}")
        return 1
    profile_dir = os.path.join(os.getcwd(), DATA_DIR, profile_name)
    try:
        require_data_dir_mounted(DATA_DIR)
        require_no_pending_delete(profile_dir, profiles_file=PROFILES_FILE)
    except (StorageVolumeUnmountedError, PendingProfileDeleteError, OSError) as exc:
        _safe_print(f"LAUNCH_FAILED: {_compact_error(exc, 220)}")
        return 1
    with launch_stage("profile_metadata"):
        extra = _read_profile_extra(profile_name)
    executable = None
    pending_migration = False
    had_lease = is_profile_lease_held(profile_dir)
    try:
        from src.services.browser.cores import (
            ensure_pinned_new_profile_dir,
            resolve_camoufox_launch_target,
            verify_profile_ready_for_camoufox,
        )

        with launch_stage("core_resolve"):
            executable, pending_migration = resolve_camoufox_launch_target(
                profile_name, pathlib.Path(profile_dir), core_version
            )
    except (ValueError, OSError, RuntimeError) as exc:
        _safe_print(f"LAUNCH_FAILED: {_compact_error(exc, 220)}")
        return 1
    try:
        require_no_pending_delete(profile_dir, profiles_file=PROFILES_FILE)
        data_root = ensure_data_dir(DATA_DIR)
        with PinnedStorageRoot(
            data_root,
            mount_check=require_data_dir_mounted,
            identity_fn=storage_root_identity,
        ) as pinned:
            pinned.clear_resolved_import_journals(
                (profile_name,), profiles_file=PROFILES_FILE, strict=True
            )
    except (StorageVolumeUnmountedError, PendingProfileDeleteError, OSError) as exc:
        _safe_print(f"LAUNCH_FAILED: {_compact_error(exc, 220)}")
        return 1
    try:
        verify_profile_ready_for_camoufox(pathlib.Path(profile_dir), require_lease=had_lease)
        if had_lease and not pending_migration:
            ensure_pinned_new_profile_dir(pathlib.Path(profile_dir), require_lease=True)
        had_fp = pathlib.Path(fingerprint_path(profile_dir)).exists()
        with launch_stage("fingerprint"):
            fp = load_or_create(profile_dir, os_type, persist=not pending_migration)
        pin_profile_lease_dir(profile_dir)
    except (ValueError, OSError, RuntimeError) as exc:
        _safe_print(f"LAUNCH_FAILED: {_compact_error(exc, 220)}")
        return 1

    launch_config = {
        "headless": HEADLESS,
        "os": os_type,
        "fingerprint": fp,
        "humanize": True,
        "block_images": False,
        "user_data_dir": profile_dir,
        "persistent_context": True,
        "telemetry": False,
        **geo_overrides(timezone, locale),
    }

    canvas_mode = extra.get("canvas_mode") or "auto"

    # Apply explicitly pinned hardware concurrency & GPU from the saved fingerprint if customized
    if isinstance(fp, dict) and fp:
        nav = fp.get("navigator") or {}
        scr = fp.get("screen") or {}
        if fp.get("_custom_cores") and isinstance(nav.get("hardwareConcurrency"), int):
            cfg_override = launch_config.setdefault("config", {})
            cfg_override["navigator.hardwareConcurrency"] = int(nav["hardwareConcurrency"])
            if os_type == "linux":
                try:
                    ensure_camoucat_ready()
                    from camoucat.fingerprints import fix_navigator_arch

                    tmp_nav = {
                        "navigator.userAgent": nav.get("userAgent") or "",
                        "navigator.platform": nav.get("platform") or "",
                        "navigator.oscpu": nav.get("oscpu") or "",
                    }
                    fix_navigator_arch(tmp_nav, "lin")
                    if tmp_nav.get("navigator.platform"):
                        cfg_override["navigator.platform"] = tmp_nav["navigator.platform"]
                    if tmp_nav.get("navigator.oscpu"):
                        cfg_override["navigator.oscpu"] = tmp_nav["navigator.oscpu"]
                except Exception:
                    pass
            launch_config["i_know_what_im_doing"] = True

        webgl = fp.get("webgl") or {}
        vendor, renderer = webgl.get("vendor"), webgl.get("renderer")
        if (
            (fp.get("_custom_gpu") or canvas_mode != "auto")
            and vendor
            and renderer
            and (vendor, renderer) in available_gpus(os_type)
        ):
            try:
                ensure_camoucat_ready()
                from camoucat import coherence

                target_os = {"windows": "win", "macos": "mac", "linux": "lin"}.get(os_type, "win")
                fits = coherence.gpu_fits_machine(
                    renderer,
                    target_os,
                    nav.get("hardwareConcurrency"),
                    scr.get("width"),
                    scr.get("height"),
                )
            except Exception:
                fits = True
            if fits:
                launch_config["webgl_config"] = (vendor, renderer)
                launch_config["i_know_what_im_doing"] = True

    compact_pinned_dpr: str | None = None
    if HEADLESS is False and isinstance(fp, dict) and fp:
        compact_pinned_dpr = _apply_compact_camoufox_window(launch_config, fp, profile_name)
    dpr_pin_action: str | None = None
    if isinstance(fp, dict) and fp:
        dpr_pin_action = _apply_cross_os_dpr_pref(
            launch_config,
            fp,
            os_type,
            compact_pinned_dpr=compact_pinned_dpr,
            persist=False,
        )

    if extra.get("webrtc_mode") == "disable":
        launch_config["block_webrtc"] = True
    if canvas_mode == "noise":
        launch_config["canvas_noise"] = True
        launch_config["i_know_what_im_doing"] = True
    elif canvas_mode == "native":
        launch_config["canvas_noise"] = False
        launch_config["i_know_what_im_doing"] = True

    if proxy_config:
        launch_config["proxy"] = proxy_config

    _safe_print(f"Starting browser for {profile_name}...")

    # Camoufox's own headless="virtual" starts Xvfb before it builds the launch
    # options and stops it only when the browser closes, so every failed launch
    # left an Xvfb behind. Own the display here and stop it however we exit; the
    # record lets the launcher stop it if this process is killed instead.
    display = None
    pending_locale_region: str | None = None
    browser_launch_attempted = False
    try:
        launch_config["executable_path"] = str(executable)
        # Blocking (up to ~30 s over a slow proxy), so off the event loop; inside
        # the try so a dead proxy reports LAUNCH_FAILED like any launch error.
        with launch_stage("exit_ip"):
            ip = await asyncio.to_thread(exit_ip, proxy_str)
        launch_config["geoip"] = ip
        with launch_stage("geo_locale"):
            if not locale:
                chosen_locale, pending_locale_region = await asyncio.to_thread(
                    _stable_locale_with_region, profile_dir, ip, persist=False
                )
                launch_config["locale"] = chosen_locale
                if not pending_migration and pending_locale_region:
                    from chrome_engine.geo import remembered_locale

                    verify_profile_ready_for_camoufox(
                        pathlib.Path(profile_dir), require_lease=had_lease
                    )
                    remembered_locale(
                        profile_dir, pending_locale_region, chosen_locale, persist=True
                    )
            pin_geoip_locale(launch_config["locale"])
        with launch_stage("search_policy"):
            await asyncio.to_thread(ensure_google_search, str(executable))
        with launch_stage("virtual_display"):
            if HEADLESS == "virtual":
                ensure_camoucat_ready()
                from camoucat.product import PRODUCT
                from camoucore.virtdisplay import VirtualDisplay

                await asyncio.to_thread(xvfb.sweep_stale)
                display = VirtualDisplay(PRODUCT)
                launch_config["headless"] = False
                launch_config["virtual_display"] = display.get()
                xvfb.record(display.proc.pid, launch_config["virtual_display"])
        async with contextlib.AsyncExitStack() as stack:
            # Time entry only: the browser context stays open for the session.
            with launch_stage("browser_start"):
                verify_profile_ready_for_camoufox(
                    pathlib.Path(profile_dir), require_lease=had_lease
                )
                browser_launch_attempted = True
                context = await stack.enter_async_context(_async_camoucat(**launch_config))
                pin_profile_lease_dir(profile_dir)
                verify_profile_lease_dir(profile_dir, require_lease=had_lease)
            if dpr_pin_action is not None:
                _write_pinned_dpr(profile_dir, dpr_pin_action or None)
            verify_profile_lease_dir(profile_dir, require_lease=had_lease)
            if pending_migration:
                if not had_fp and isinstance(fp, dict):
                    save_fingerprint(profile_dir, os_type, fp, expect_absent=True)
                if not locale and pending_locale_region:
                    from chrome_engine.geo import remembered_locale

                    verify_profile_lease_dir(profile_dir, require_lease=had_lease)
                    remembered_locale(
                        profile_dir, pending_locale_region, launch_config["locale"], persist=True
                    )

            close_event = asyncio.Event()
            download_tasks: set[asyncio.Task[object]] = set()
            download_watched: list[object] = []
            control_runner = None
            snapshot_task = None
            pending: set[asyncio.Task[object]] = set()
            try:

                def on_download(download: object) -> None:
                    task = asyncio.create_task(_persist_download(download))
                    download_tasks.add(task)
                    task.add_done_callback(download_tasks.discard)

                def _forget_watched(page: object) -> None:
                    for idx, existing in enumerate(download_watched):
                        if existing is page:
                            del download_watched[idx]
                            break

                def watch_downloads(page: object) -> None:
                    if (callable(getattr(page, "is_closed", None)) and page.is_closed()) or any(
                        existing is page for existing in download_watched
                    ):
                        return
                    download_watched.append(page)
                    page.on("download", on_download)
                    page.on("close", lambda *_a, _p=page: _forget_watched(_p))

                for page in context.pages:
                    watch_downloads(page)
                context.on("page", watch_downloads)

                with launch_stage("restore_tabs"):
                    if not context.pages:
                        watch_downloads(await context.new_page())
                    restored = 0
                    saved_urls = []
                    if RESTORE_TABS:
                        saved_urls = session.load(profile_dir)
                        restored = await restore_tabs(context, saved_urls, on_page=watch_downloads)
                        if restored:
                            _safe_print(f"Restored {restored} tab(s)")
                    start_url = normalize_start_url(extra.get("start_url"))
                    if not restored and start_url:
                        if saved_urls:
                            failed_pages = list(context.pages)
                            watch_downloads(await context.new_page())
                            for page in failed_pages:
                                await page.close()
                        await restore_tabs(
                            context, session.restorable([start_url]), on_page=watch_downloads
                        )

                def on_page_close(_page: object) -> None:
                    # The session ends when the last tab closes, not the first one.
                    if not [p for p in context.pages if not p.is_closed()]:
                        close_event.set()

                for page in context.pages:
                    page.on("close", on_page_close)
                context.on("page", lambda page: page.on("close", on_page_close))
                context.on("close", lambda: close_event.set())

                with launch_stage("control_ready"):
                    control_runner, port, token = await control.serve(context)
                verify_profile_lease_dir(profile_dir, require_lease=had_lease)
                publish_ready_lease_owner(profile_dir)
                # CONTROL must precede BROWSER_STARTED: the launcher reports the
                # profile ready on BROWSER_STARTED and callers may control it at once.
                _safe_print(f"CONTROL:{port}:{token}")
                report_timing("launch_ready_total", launch_started)
                _safe_print("BROWSER_STARTED")

                snapshot_task = (
                    asyncio.create_task(snapshot_tabs(context, profile_dir, close_event))
                    if RESTORE_TABS
                    else None
                )
                close_task = asyncio.create_task(close_event.wait())
                shutdown_task = asyncio.create_task(_shutdown.wait())

                done, pending = await asyncio.wait(
                    [close_task, shutdown_task],
                    return_when=asyncio.FIRST_COMPLETED,
                )

                if close_task not in done and RESTORE_TABS:
                    # Graceful shutdown (signal): the tabs are still open, save them.
                    session.save(profile_dir, _open_urls(context))
                if download_tasks:
                    _, still_pending = await asyncio.wait(
                        list(download_tasks), timeout=DOWNLOAD_DRAIN_SECONDS
                    )
                    for task in still_pending:
                        task.cancel()
                    if still_pending:
                        await asyncio.gather(*still_pending, return_exceptions=True)
                if close_task in done:
                    _safe_print("BROWSER_CLOSED")

                return 0
            finally:
                for task in list(download_tasks):
                    task.cancel()
                if download_tasks:
                    await asyncio.gather(*list(download_tasks), return_exceptions=True)
                if snapshot_task:
                    snapshot_task.cancel()
                if control_runner is not None:
                    await control_runner.cleanup()
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

    except asyncio.CancelledError:
        _safe_print("LAUNCH_CANCELLED")
        return 1
    except Exception as e:
        _safe_print(f"LAUNCH_FAILED: {type(e).__name__}: {_compact_error(e, 220)}")
        return 1
    finally:
        if display:
            display.kill()
            xvfb.clear()
        if browser_launch_attempted and has_profile_lease(profile_dir):
            from src.services.browser.cores import CoreError, cleanup_stale_transient_lockfiles

            with contextlib.suppress(OSError, CoreError):
                cleanup_stale_transient_lockfiles(pathlib.Path(profile_dir))


async def _async_main() -> int:
    loop = asyncio.get_running_loop()
    _setup_signals(loop)
    args = sys.argv[1:6]
    args += [""] * (5 - len(args))
    try:
        args[1] = read_runner_proxy_arg(args[1])
    except ValueError as exc:
        _safe_print(f"LAUNCH_FAILED: {_compact_error(exc, 220)}")
        return 1
    managed = watch_launcher(_shutdown)
    from src.services.browser.cores import ProfileStoreBusyError, launch_binding
    from src.services.browser.gpu_probe import install_headless_gpu_probe

    with contextlib.ExitStack() as lease_stack:
        try:
            lease_stack.enter_context(
                profile_lease(os.path.join(os.getcwd(), DATA_DIR, sys.argv[1]), session_owner="")
            )
        except BlockingIOError:
            _safe_print("LAUNCH_FAILED: Profile is already running or busy in another process")
            return 1
        except (OSError, RuntimeError) as exc:
            _safe_print(f"LAUNCH_FAILED: {_compact_error(exc, 220)}")
            return 1
        try:
            with launch_stage("launch_binding"):
                version = launch_binding(
                    args[0],
                    "camoufox",
                    sys.argv[6] if len(sys.argv) > 6 else "",
                    require_store=bool(managed),
                )
        except ProfileStoreBusyError as exc:
            _safe_print(f"LAUNCH_FAILED: {LAUNCH_STORE_BUSY_CODE if managed else exc}")
            return 1
        except (ValueError, OSError, RuntimeError) as exc:
            _safe_print(f"LAUNCH_FAILED: {_compact_error(exc, 220)}")
            return 1
        with launch_stage("probe_adapter"):
            install_headless_gpu_probe()
        return await run_browser(*args, version)


if __name__ == "__main__":
    _configure_stdio()
    raise_open_file_limit()

    if len(sys.argv) < 4:
        _safe_print("Usage: python runner.py <name> <proxy> <os> [timezone] [locale]")
        sys.exit(1)

    exit_code = 1
    try:
        exit_code = asyncio.run(_async_main())
    except KeyboardInterrupt:
        _safe_print("Interrupted by user")
        exit_code = 130

    sys.exit(exit_code)
