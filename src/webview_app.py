"""Native desktop window launcher using pywebview + local FastAPI panel.

    python -m src.webview_app [--port 0]

Runs the exact same web UI (`src/web/index.html`) inside the OS WebView
(WKWebView on macOS, WebView2 on Windows, WebKitGTK on Linux) in a single
Python process. When pywebview or Windows Edge WebView2 is unavailable (or
`--browser` is passed), falls back cleanly to a Chromium `--app` window or
the default system browser.
"""

from __future__ import annotations

import argparse
import contextlib
import inspect
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
from collections.abc import Iterator
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_DARK_BG = "#09090B"
_LIGHT_BG = "#FAFAFA"
_LINUX_APP_ID = "ronc-profile"


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _initial_theme(prefs_path: str | Path) -> str:
    """Return saved UI theme ('dark' or 'light')."""
    from src.core import preferences

    return preferences.load(prefs_path).theme or "light"


def _initial_bg_color(prefs_path: str | Path) -> str:
    """Match the saved theme before WKWebView paints to avoid a startup flash."""
    return _DARK_BG if _initial_theme(prefs_path) == "dark" else _LIGHT_BG


def _desktop_icon_path(platform: str | None = None) -> str | None:
    """Return the platform-appropriate RonC app icon path if present."""
    plat = sys.platform if platform is None else platform
    filename = "icon.ico" if plat == "win32" else "icon.png"
    path = Path(__file__).resolve().parent / "assets" / filename
    return str(path) if path.is_file() else None


def _hex_to_rgb(color_hex: str) -> tuple[float, float, float]:
    raw = color_hex.lstrip("#")
    return (
        int(raw[0:2], 16) / 255.0,
        int(raw[2:4], 16) / 255.0,
        int(raw[4:6], 16) / 255.0,
    )


def _apply_macos_bundle_name(app_name: str = "RonC Profile", *, _appkit: Any = None) -> bool:
    """Set macOS NSBundle display/menu name before Cocoa initializes."""
    appkit = _appkit
    if appkit is None:
        if sys.platform != "darwin":
            return False
        try:
            import AppKit as appkit
        except ImportError:
            return False
    try:
        bundle = appkit.NSBundle.mainBundle()
        info = bundle.localizedInfoDictionary() or bundle.infoDictionary()
        if info is None:
            return False
        info["CFBundleName"] = app_name
        info["CFBundleDisplayName"] = app_name
        return True
    except Exception:
        return False


def _apply_linux_app_id(app_id: str = _LINUX_APP_ID, *, _glib: Any = None) -> bool:
    """Set GTK/GLib prgname so X11 WM_CLASS and Wayland app_id match ronc-profile.desktop."""
    glib = _glib
    if glib is None:
        if not sys.platform.startswith("linux"):
            return False
        try:
            from gi.repository import GLib as glib
        except (ImportError, ValueError, AttributeError):
            return False
    try:
        if hasattr(glib, "set_prgname"):
            glib.set_prgname(app_id)
        if hasattr(glib, "set_application_name"):
            glib.set_application_name("RonC Profile")
        return True
    except Exception:
        return False


def _apply_macos_chrome(ns_window: Any, theme_name: str, *, _appkit: Any = None) -> bool:
    """Replace macOS's default gray titlebar with a transparent full-size content view."""
    if ns_window is None:
        return False
    appkit = _appkit
    if appkit is None:
        if sys.platform != "darwin":
            return False
        try:
            import AppKit as appkit
        except ImportError:
            return False

    is_dark = theme_name == "dark"
    bg_hex = _DARK_BG if is_dark else _LIGHT_BG
    full_size_mask = getattr(appkit, "NSWindowStyleMaskFullSizeContentView", 1 << 15)
    title_hidden = getattr(appkit, "NSWindowTitleHidden", 1)

    try:
        mask = ns_window.styleMask()
        ns_window.setStyleMask_(mask | full_size_mask)
        ns_window.setTitlebarAppearsTransparent_(True)
        ns_window.setTitleVisibility_(title_hidden)
        if hasattr(ns_window, "setToolbarStyle_") and hasattr(
            appkit, "NSWindowToolbarStyleUnified"
        ):
            ns_window.setToolbarStyle_(appkit.NSWindowToolbarStyleUnified)

        appearance_name = (
            appkit.NSAppearanceNameDarkAqua if is_dark else appkit.NSAppearanceNameAqua
        )
        appearance = appkit.NSAppearance.appearanceNamed_(appearance_name)
        if appearance is not None:
            ns_window.setAppearance_(appearance)

        r, g, b = _hex_to_rgb(bg_hex)
        ns_color = appkit.NSColor.colorWithSRGBRed_green_blue_alpha_(r, g, b, 1.0)
        ns_window.setBackgroundColor_(ns_color)

        # Clear pywebview's hardcoded NSColor.windowBackgroundColor() on the titlebar container.
        content_view = ns_window.contentView()
        superview = content_view.superview() if content_view is not None else None
        if superview is not None:
            clear_color = appkit.NSColor.clearColor()
            for subview in superview.subviews():
                if subview is content_view:
                    continue
                cls_name = type(subview).__name__
                if "Titlebar" in cls_name and hasattr(subview, "setBackgroundColor_"):
                    subview.setBackgroundColor_(clear_color)
        return True
    except Exception:
        return False


def _sanitize_download_filename(filename: Any) -> str:
    raw = Path(str(filename or "")).name
    cleaned = "".join(ch for ch in raw if ord(ch) >= 32 and ord(ch) != 127)
    return "export.json" if cleaned in ("", ".", "..") else cleaned


_MACOS_SECRET_PASTEBOARD_MARKERS = (
    "org.nspasteboard.ConcealedType",
    "org.nspasteboard.TransientType",
)


def _gtk_picker_confirms_overwrite(gui: Any) -> bool:
    """Return True when the installed pywebview GTK backend enables overwrite confirmation (#1912)."""
    browser_view = getattr(gui, "BrowserView", None)
    method = getattr(browser_view, "create_file_dialog", None)
    if method is None:
        return False
    try:
        return "set_do_overwrite_confirmation" in inspect.getsource(method)
    except (OSError, TypeError):
        return False


class _DesktopBridge:
    """Small pywebview js_api bridge for native chrome, atomic saves, and macOS clipboard."""

    def __init__(self, *, _appkit: Any = None, _pasteboard_factory: Any = None) -> None:
        self._window: Any = None
        self._lock = threading.Lock()
        self._save_lock = threading.Lock()
        self._clipboard_lock = threading.Lock()
        self._closed = False
        self._last_secret: str | None = None
        self._appkit = _appkit
        self._pasteboard_factory = _pasteboard_factory

    def _bind(self, window: Any) -> None:
        with self._lock:
            self._window = window

    def save_file(self, filename: str, content: str) -> dict[str, Any]:
        """Prompt with the OS Save dialog and atomically replace the destination file."""
        if not self._save_lock.acquire(blocking=False):
            return {"saved": False, "cancelled": True, "busy": True}
        try:
            if not isinstance(content, str):
                return {"saved": False, "cancelled": False, "error": "Invalid file content."}
            with self._lock:
                win = self._window
            if win is None:
                return {
                    "saved": False,
                    "cancelled": False,
                    "error": "Desktop window is unavailable.",
                }
            import webview

            save_type = getattr(
                getattr(webview, "FileDialog", None),
                "SAVE",
                getattr(webview, "SAVE_DIALOG", 30),
            )
            downloads = Path.home() / "Downloads"
            directory = str(downloads) if downloads.is_dir() else ""
            safe_name = _sanitize_download_filename(filename)
            selected = win.create_file_dialog(
                save_type,
                directory=directory,
                save_filename=safe_name,
            )
            if isinstance(selected, (tuple, list)):
                dest_str = str(selected[0]) if selected and selected[0] else ""
            elif isinstance(selected, str):
                dest_str = selected
            else:
                dest_str = ""
            if not dest_str:
                return {"saved": False, "cancelled": True}

            dest = Path(dest_str)
            # shortcut: pywebview 6.2.1 GTK FileChooser lacks do-overwrite-confirmation (fixed upstream in r0x0r/pywebview#1912); auto-disables once min pywebview includes #1912.
            gui = getattr(win, "gui", None)
            if (
                getattr(gui, "renderer", None) == "gtkwebkit2"
                and not _gtk_picker_confirms_overwrite(gui)
                and os.path.lexists(dest)
                and not dest.is_dir()
            ):
                confirm = getattr(win, "create_confirmation_dialog", None)
                if not callable(confirm):
                    return {"saved": False, "cancelled": True}
                try:
                    confirmed = confirm(
                        "Overwrite file?",
                        f'"{dest.name}" already exists. Replace it?',
                    )
                except Exception as exc:
                    return {
                        "saved": False,
                        "cancelled": False,
                        "error": str(exc) or type(exc).__name__,
                    }
                if confirmed is False:
                    return {"saved": False, "cancelled": True}
                if confirmed is not True:
                    return {
                        "saved": False,
                        "cancelled": False,
                        "error": "Could not confirm file overwrite.",
                    }
            tmp_path: str | None = None
            try:
                data = content.encode("utf-8")
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=str(dest.parent),
                    prefix=f".{dest.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as tmp:
                    tmp_path = tmp.name
                    tmp.write(data)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                os.replace(tmp_path, dest)
                tmp_path = None
                return {"saved": True, "cancelled": False, "filename": dest.name}
            except Exception as exc:
                if tmp_path is not None:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp_path)
                return {
                    "saved": False,
                    "cancelled": False,
                    "error": str(exc) or type(exc).__name__,
                }
        finally:
            self._save_lock.release()

    def _get_macos_pasteboard(self) -> tuple[Any, Any] | None:
        if self._pasteboard_factory is not None:
            str_type = getattr(self._appkit, "NSPasteboardTypeString", None)
            if str_type is None:
                try:
                    import AppKit

                    str_type = AppKit.NSPasteboardTypeString
                except ImportError:
                    str_type = "public.utf8-plain-text"
            return (self._pasteboard_factory(), str_type)
        if sys.platform != "darwin":
            return None
        appkit = self._appkit
        if appkit is None:
            try:
                import AppKit as appkit
            except ImportError:
                return None
        return (appkit.NSPasteboard.generalPasteboard(), appkit.NSPasteboardTypeString)

    def _mark_macos_pasteboard_secret(self, pb: Any) -> None:
        set_data = getattr(pb, "setData_forType_", None)
        if not callable(set_data):
            return
        ns_data = getattr(self._appkit, "NSData", None)
        if ns_data is None and sys.platform == "darwin":
            try:
                import Foundation

                ns_data = Foundation.NSData
            except ImportError:
                ns_data = None
        if ns_data is not None:
            empty = ns_data.data()
        elif self._pasteboard_factory is not None:
            empty = b""
        else:
            return
        for marker in _MACOS_SECRET_PASTEBOARD_MARKERS:
            with contextlib.suppress(Exception):
                set_data(empty, marker)

    def clipboard_write(self, text: str, secret: bool = True) -> dict[str, Any]:
        """Write text to macOS NSPasteboard; conceal and track for cleanup when secret."""
        val = str(text)
        is_secret = secret is not False
        with self._clipboard_lock:
            if self._closed:
                return {"supported": True, "ok": False}
            pair = self._get_macos_pasteboard()
            if pair is None:
                return {"supported": False, "ok": False}
            pb, str_type = pair
            try:
                pb.clearContents()
                ok = bool(pb.setString_forType_(val, str_type))
                if ok:
                    if is_secret:
                        self._mark_macos_pasteboard_secret(pb)
                        self._last_secret = val
                    else:
                        self._last_secret = None
                return {"supported": True, "ok": ok}
            except Exception:
                return {"supported": True, "ok": False}

    def clipboard_clear_if_matches(self, expected: str) -> dict[str, Any]:
        """Clear macOS NSPasteboard only if its string content matches expected verbatim."""
        exp = str(expected)
        with self._clipboard_lock:
            if self._closed:
                return {"supported": True, "ok": False, "cleared": False}
            pair = self._get_macos_pasteboard()
            if pair is None:
                return {"supported": False, "ok": False, "cleared": False}
            pb, str_type = pair
            try:
                cur = pb.stringForType_(str_type)
                cleared = False
                if cur == exp:
                    pb.clearContents()
                    cleared = True
                if self._last_secret == exp:
                    self._last_secret = None
                return {"supported": True, "ok": True, "cleared": cleared}
            except Exception:
                return {"supported": True, "ok": False, "cleared": False}

    def _cleanup_clipboard(self) -> None:
        with self._clipboard_lock:
            self._closed = True
            exp = self._last_secret
            if exp is None:
                return
            self._last_secret = None
            pair = self._get_macos_pasteboard()
            if pair is None:
                return
            pb, str_type = pair
            try:
                if pb.stringForType_(str_type) == exp:
                    pb.clearContents()
            except Exception:
                pass

    def set_theme(self, theme_name: str) -> None:
        normalized = "dark" if str(theme_name) == "dark" else "light"
        with self._lock:
            win = self._window
        if win is None or sys.platform != "darwin":
            return
        ns_window = getattr(win, "native", None)
        if ns_window is None:
            return
        try:
            from PyObjCTools import AppHelper

            AppHelper.callAfter(_apply_macos_chrome, ns_window, normalized)
        except Exception:
            if threading.current_thread() is threading.main_thread():
                _apply_macos_chrome(ns_window, normalized)

    def toggle_zoom(self) -> None:
        """Toggle native macOS window zoom (double-click titlebar behavior)."""
        with self._lock:
            win = self._window
        if win is None or sys.platform != "darwin":
            return
        ns_window = getattr(win, "native", None)
        if ns_window is None or not hasattr(ns_window, "zoom_"):
            return
        try:
            from PyObjCTools import AppHelper

            AppHelper.callAfter(ns_window.zoom_, None)
        except Exception:
            if threading.current_thread() is threading.main_thread():
                ns_window.zoom_(None)


def _wait_for_server(url: str, thread: threading.Thread, timeout: float = 10.0) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not thread.is_alive():
            raise RuntimeError("Local API server exited unexpectedly during startup")
        try:
            with opener.open(url, timeout=1.0) as resp:
                if resp.status < 500:
                    return
        except Exception:
            time.sleep(0.08)
    raise RuntimeError(f"Timed out waiting for local panel at {url}")


def _has_windows_webview2() -> bool:
    """Return False when Windows lacks Edge WebView2 so pywebview never falls back to IE11 MSHTML."""
    if sys.platform != "win32":
        return True
    try:
        from webview.platforms import winforms

        return bool(winforms._is_chromium())
    except Exception:
        return False


def _find_app_mode_browser() -> str | None:
    """Locate a Chromium-family binary that supports standalone `--app=<url>` windows."""
    for name in ("google-chrome", "chrome", "chromium", "msedge", "brave"):
        found = shutil.which(name)
        if found:
            return found
    candidates: list[Path] = []
    if sys.platform == "win32":
        for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.getenv(env_key)
            if not base:
                continue
            root = Path(base)
            candidates.extend(
                [
                    root / "Google" / "Chrome" / "Application" / "chrome.exe",
                    root / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                    root / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
                ]
            )
    elif sys.platform == "darwin":
        candidates.extend(
            [
                Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
                Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
                Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
            ]
        )
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def _open_browser_fallback(url: str) -> str:
    """Open the local panel in a Chromium `--app` window, or the OS default browser."""
    exe = _find_app_mode_browser()
    if exe:
        try:
            subprocess.Popen(
                [exe, f"--app={url}"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return "chrome-app"
        except OSError:
            pass
    webbrowser.open(url)
    return "default-browser"


def _run_browser_server_loop(
    url: str, logger: Any, server_thread: threading.Thread | None = None
) -> None:
    """Keep the loopback panel server alive until interrupted when running in browser mode."""
    stop_event = threading.Event()
    prev_handlers: dict[int, Any] = {}
    is_main = threading.current_thread() is threading.main_thread()
    if is_main:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, lambda *_args: stop_event.set())
            except (OSError, ValueError):
                pass
    try:
        if server_thread is not None and not server_thread.is_alive():
            return
        mode = _open_browser_fallback(url)
        logger.info("RonC Profile browser fallback (%s) on %s — press Ctrl+C to stop", mode, url)
        while (server_thread is None or server_thread.is_alive()) and not stop_event.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        for sig, handler in prev_handlers.items():
            with contextlib.suppress(OSError, ValueError):
                signal.signal(sig, handler)


@contextlib.contextmanager
def _native_signal_shutdown(win: Any) -> Iterator[None]:
    """Route termination signals to `win.destroy()` so pywebview exits cleanly and runs cleanup."""
    if win is None or threading.current_thread() is not threading.main_thread():
        yield
        return

    stop_requested = threading.Event()
    done_event = threading.Event()
    events = getattr(win, "events", None)
    shown_event = getattr(events, "shown", None) if events is not None else None

    def _destroy_window() -> None:
        destroy = getattr(win, "destroy", None)
        if callable(destroy):
            with contextlib.suppress(Exception):
                destroy()

    def _request_destroy() -> None:
        # Window.destroy() waits up to 20s for events.shown; never block the GUI loop before show.
        is_shown = getattr(shown_event, "is_set", None)
        if not callable(is_shown) or is_shown():
            _destroy_window()

    def _restore_signal_handlers(handlers: dict[int, Any]) -> None:
        for sig, handler in handlers.items():
            if handler is not None:
                with contextlib.suppress(OSError, ValueError, TypeError):
                    signal.signal(sig, handler)

    def _on_shown(*_args: Any) -> None:
        if stop_requested.is_set() and not done_event.is_set():
            _destroy_window()

    shown_subscribed = False
    if shown_event is not None:
        with contextlib.suppress(Exception):
            shown_event += _on_shown
            shown_subscribed = True

    def _unsubscribe_shown() -> None:
        nonlocal shown_event
        if shown_subscribed and shown_event is not None:
            with contextlib.suppress(Exception):
                shown_event -= _on_shown

    if sys.platform.startswith("linux"):
        glib = None
        with contextlib.suppress(ImportError):
            from gi.repository import GLib as glib
        if glib is not None and hasattr(glib, "unix_signal_add"):
            prev_handlers: dict[int, Any] = {}
            source_ids: dict[int, int] = {}
            fired: set[int] = set()
            source_remove = getattr(glib, "SOURCE_REMOVE", False)
            priority = getattr(glib, "PRIORITY_DEFAULT", 0)

            def _make_cb(sig: int):
                def _cb() -> Any:
                    fired.add(sig)
                    stop_requested.set()
                    if not done_event.is_set():
                        _request_destroy()
                    return source_remove

                return _cb

            for sig in (signal.SIGTERM, signal.SIGINT):
                with contextlib.suppress(OSError, ValueError):
                    prev_handlers[sig] = signal.getsignal(sig)
                with contextlib.suppress(Exception):
                    source_ids[sig] = glib.unix_signal_add(priority, sig, _make_cb(sig))
            try:
                yield
            finally:
                done_event.set()
                _unsubscribe_shown()
                for sig, source_id in source_ids.items():
                    if sig not in fired:
                        with contextlib.suppress(Exception):
                            glib.source_remove(source_id)
                _restore_signal_handlers(prev_handlers)
            return

    if sys.platform == "darwin":
        mach_signals = None
        with contextlib.suppress(ImportError):
            from PyObjCTools import MachSignals as mach_signals
        if mach_signals is not None:
            prev_term = None
            with contextlib.suppress(OSError, ValueError):
                prev_term = signal.getsignal(signal.SIGTERM)
            prev_mach = mach_signals.getsignal(signal.SIGTERM)

            def _on_mach_signal(_signum: int) -> None:
                stop_requested.set()
                if not done_event.is_set():
                    _request_destroy()

            mach_signals.signal(signal.SIGTERM, _on_mach_signal)
            try:
                yield
            finally:
                done_event.set()
                _unsubscribe_shown()
                if prev_mach is not None:
                    with contextlib.suppress(Exception):
                        mach_signals.signal(signal.SIGTERM, prev_mach)
                else:
                    with contextlib.suppress(Exception):
                        from objc import _machsignals

                        _machsignals._signalmapping.pop(signal.SIGTERM, None)
                    _restore_signal_handlers({signal.SIGTERM: prev_term})
            return

    sigs = (signal.SIGTERM,) if sys.platform == "win32" else (signal.SIGTERM, signal.SIGINT)
    prev_handlers = {}
    wake_event = threading.Event()

    def _on_py_signal(_signum: int, _frame: Any) -> None:
        stop_requested.set()
        wake_event.set()

    for sig in sigs:
        try:
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _on_py_signal)
        except (OSError, ValueError):
            pass

    def _watch_signal() -> None:
        wake_event.wait()
        if stop_requested.is_set() and not done_event.is_set():
            _request_destroy()

    watcher = threading.Thread(target=_watch_signal, daemon=True, name="ronc-webview-signal")
    watcher.start()
    try:
        yield
    finally:
        done_event.set()
        _unsubscribe_shown()
        _restore_signal_handlers(prev_handlers)
        wake_event.set()
        watcher.join(timeout=1.0)


def main() -> None:
    parser = argparse.ArgumentParser(description="RonC Profile desktop window (pywebview)")
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="Loopback port (default: 0 for an automatic free port)",
    )
    parser.add_argument(
        "--browser",
        action="store_true",
        help="Open in a Chromium --app window or default browser instead of pywebview",
    )
    # Accept legacy --webview flag so existing Windows shortcuts keep working.
    parser.add_argument("--webview", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    from src.core.env import env_get, env_setdefault

    # Respect an explicit RONCPROFILE_HEADLESS / legacy FOXPROFILE_HEADLESS in .env; otherwise show browser windows.
    if env_get("IGNORE_DOTENV") != "1":
        from dotenv import load_dotenv

        load_dotenv()
    env_setdefault("HEADLESS", "false")

    import uvicorn

    from src.api.app import create_app
    from src.core.config import PREFERENCES_FILE
    from src.core.container import Container
    from src.core.logging import get_logger
    from src.services.browser.process import raise_open_file_limit

    raise_open_file_limit()
    if args.port < 0 or args.port > 65535:
        parser.error("--port must be 0 or between 1 and 65535")
    port = args.port if args.port > 0 else _pick_free_port()
    base_url = f"http://127.0.0.1:{port}"
    panel_url = f"{base_url}/?shell=macos" if sys.platform == "darwin" else f"{base_url}/"

    container = Container()
    app = create_app(container, self_url=base_url, preferences_file=PREFERENCES_FILE)
    server = uvicorn.Server(
        uvicorn.Config(
            app=app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            access_log=False,
        )
    )
    server_thread = threading.Thread(target=server.run, daemon=True, name="ronc-webview-api")
    server_thread.start()

    logger = get_logger("webview")
    bridge = _DesktopBridge()
    try:
        _wait_for_server(f"{base_url}/", server_thread)
        webview = None
        use_webview = not args.browser
        if use_webview:
            if sys.platform == "darwin":
                _apply_macos_bundle_name()
            elif sys.platform.startswith("linux"):
                _apply_linux_app_id()
            try:
                import webview as _webview
            except ImportError:
                logger.warning("pywebview is not installed; falling back to browser window.")
                use_webview = False
            else:
                if sys.platform == "win32" and not _has_windows_webview2():
                    logger.warning(
                        "Microsoft Edge WebView2 is unavailable; falling back to browser window "
                        "(avoiding legacy IE11 MSHTML)."
                    )
                    use_webview = False
                else:
                    webview = _webview

        if use_webview and webview is not None:
            logger.info("RonC Profile pywebview window on %s", base_url)
            initial_theme = _initial_theme(PREFERENCES_FILE)
            bg = _DARK_BG if initial_theme == "dark" else _LIGHT_BG
            try:
                win = webview.create_window(
                    "RonC Profile",
                    url=panel_url,
                    js_api=bridge,
                    width=1360,
                    height=860,
                    min_size=(960, 620),
                    background_color=bg,
                )
                bridge._bind(win)
                if win is not None and hasattr(getattr(win, "events", None), "closed"):
                    win.events.closed += lambda *_: bridge._cleanup_clipboard()
                if win is not None and sys.platform == "darwin":
                    if hasattr(win.events, "before_show"):
                        win.events.before_show += lambda: bridge.set_theme(initial_theme)
                    win.events.shown += lambda: bridge.set_theme(initial_theme)
                # Enable native Save dialogs for fallback <a download> links on all desktop OSes.
                webview.settings["ALLOW_DOWNLOADS"] = True
                start_kwargs: dict[str, Any] = {"private_mode": False}
                if sys.platform == "win32":
                    start_kwargs["gui"] = "edgechromium"
                icon_path = _desktop_icon_path()
                if icon_path:
                    start_kwargs["icon"] = icon_path
                # macOS requires webview.start() on the main thread.
                with _native_signal_shutdown(win):
                    webview.start(**start_kwargs)
            except Exception as exc:
                logger.warning(
                    "pywebview failed to start (%s); falling back to browser window.", exc
                )
                _run_browser_server_loop(f"{base_url}/", logger, server_thread)
        else:
            _run_browser_server_loop(f"{base_url}/", logger, server_thread)
    finally:
        bridge._cleanup_clipboard()
        server.should_exit = True
        server_thread.join(timeout=3.0)
        container.browser_launcher.shutdown_all()


if __name__ == "__main__":
    main()
