"""Native desktop window launcher using pywebview + local FastAPI panel.

    python -m src.webview_app [--port 0]

Runs the exact same web UI (`src/web/index.html`) inside the OS WebView
(WKWebView on macOS, WebView2 on Windows, WebKitGTK on Linux) in a single
Python process. Flet desktop (`src/main.py`) remains untouched.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_DARK_BG = "#09090B"
_LIGHT_BG = "#FAFAFA"


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _initial_theme(prefs_path: str | Path) -> str:
    """Return saved UI theme ('dark' or 'light')."""
    try:
        data = json.loads(Path(prefs_path).read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("theme") == "dark":
            return "dark"
    except (OSError, ValueError, TypeError):
        pass
    return "light"


def _initial_bg_color(prefs_path: str | Path) -> str:
    """Match the saved theme before WKWebView paints to avoid a startup flash."""
    return _DARK_BG if _initial_theme(prefs_path) == "dark" else _LIGHT_BG


def _hex_to_rgb(color_hex: str) -> tuple[float, float, float]:
    raw = color_hex.lstrip("#")
    return (
        int(raw[0:2], 16) / 255.0,
        int(raw[2:4], 16) / 255.0,
        int(raw[4:6], 16) / 255.0,
    )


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


class _DesktopBridge:
    """Small pywebview js_api bridge for syncing native macOS window chrome with UI theme."""

    def __init__(self) -> None:
        self._window: Any = None
        self._lock = threading.Lock()

    def bind(self, window: Any) -> None:
        with self._lock:
            self._window = window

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


def main() -> None:
    parser = argparse.ArgumentParser(description="RonC Profile native window (pywebview)")
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="Loopback port (default: 0 for an automatic free port)",
    )
    args = parser.parse_args()

    try:
        import webview
    except ImportError as exc:
        print(
            "pywebview is not installed. Install it with: uv pip install pywebview",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc

    # Respect an explicit FOXPROFILE_HEADLESS in .env; otherwise show browser windows.
    if os.getenv("FOXPROFILE_IGNORE_DOTENV") != "1":
        from dotenv import load_dotenv

        load_dotenv()
    os.environ.setdefault("FOXPROFILE_HEADLESS", "false")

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
    app = create_app(container, self_url=base_url)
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
    try:
        _wait_for_server(f"{base_url}/", server_thread)
        logger.info("RonC Profile pywebview window on %s", base_url)
        initial_theme = _initial_theme(PREFERENCES_FILE)
        bg = _DARK_BG if initial_theme == "dark" else _LIGHT_BG
        bridge = _DesktopBridge()
        win = webview.create_window(
            "RonC Profile",
            url=panel_url,
            js_api=bridge,
            width=1360,
            height=860,
            min_size=(960, 620),
            background_color=bg,
        )
        bridge.bind(win)
        if win is not None and sys.platform == "darwin":
            if hasattr(win.events, "before_show"):
                win.events.before_show += lambda: bridge.set_theme(initial_theme)
            win.events.shown += lambda: bridge.set_theme(initial_theme)
        # macOS requires webview.start() on the main thread.
        webview.start(private_mode=False)
    finally:
        server.should_exit = True
        server_thread.join(timeout=3.0)
        container.browser_launcher.shutdown_all()


if __name__ == "__main__":
    main()
