import asyncio
import contextlib
import os
import sys
import threading
import time
from collections.abc import Callable

import flet as ft

from ..core.config import (
    DATA_DIR,
    PREFERENCES_FILE,
    PendingProfileDeleteError,
    StorageVolumeUnmountedError,
    require_data_dir_mounted,
    require_no_pending_delete,
)
from ..core.container import Container
from ..core.logging import get_logger
from ..core.strings import (
    ProfileStoreBusyMessage,
    current_language,
    get_string,
    localize_launch_error,
    set_language,
)
from ..interfaces.protocols import IBrowserLauncher, IProfileManager, IProxyService
from ..models.profile import Profile, split_recovery_and_notes
from ..services.browser import fingerprint
from ..services.profile.manager import profile_name_key
from ..services.proxy.geo_check import (
    format_proxy_geo_hint,
    lookup_proxy_geo_hint,
)
from ..utils.totp import generate_totp
from . import preferences
from .components import (
    build_content_area,
    build_empty_state,
    build_profile_card,
    build_sidebar,
    build_ui_refs,
    rebuild_bulk_bar,
)
from .components.bulk_bar import layout_bulk_bar
from .components.profile_card import (
    ProfileRow,
    build_header_row,
    effective_idle_timestamp,
    format_last_launched,
)
from .components.sidebar import build_filter_buttons
from .dialogs.appearance import open_appearance_dialog
from .dialogs.cores import open_core_manager
from .dialogs.extensions import open_extensions_dialog
from .dialogs.mcp_guide import open_mcp_guide
from .dialogs.profile import (
    _flush_reconnect_callbacks,
    _schedule_on_ui,
    _session_alive,
    _ui_page_loop,
)
from .dialogs.proxy_pool import open_proxy_pool_dialog
from .dialogs.totp_vault import open_totp_vault_dialog
from .dialogs.warming import open_warming_dialog
from .handlers import AppHandlers
from .refs import UIRefs
from .state import ITEMS_PER_PAGE, PAGE_SIZE_OPTIONS, AppState
from .theme import (
    COLORS,
    apply_page_theme,
    configure_page,
    current_accent_color,
    current_theme_mode,
    refresh_styles,
    set_accent_color,
    set_theme_mode,
)
from .theme.colors import FONT_DATA, FONT_SEMIBOLD
from .theme.page import ASSETS_DIR

logger = get_logger("app")

_ERROR_TOAST_TERMS = (
    "error",
    "lỗi",
    "failed",
    "thất bại",
    "timed out",
    "hết thời gian",
    "cannot ",
    "không thể",
    "could not",
    "không lưu",
    "not saved",
    "is busy",
    "đang bận",
    "unsupported",
    "không hỗ trợ",
    "invalid",
    "sai định dạng",
    "proxy returned status",
    "authentication failed",
    "not found",
    "already exists",
    "đã tồn tại",
    "không cập nhật được",
    "không còn trong danh sách",
    "offline",
    "ngoại tuyến",
)
_WARNING_TOAST_TERMS = (
    "skipped",
    "bỏ qua",
    "stop the browser",
    "hãy dừng",
    "stop '",
    "warning",
    "cảnh báo",
)
_INFO_TOAST_PREFIXES = (
    "launching ",
    "đang mở ",
    "stopping ",
    "đang dừng ",
    "starting ",
    "khởi động ",
    "checking ",
    "đang kiểm tra",
    "downloading ",
    "đang tải",
    "reading ",
    "đang đọc",
    "session ended:",
    "đã đóng:",
    "pruning",
    "scanning",
    "backing up",
)
_SUCCESS_TOAST_PREFIXES = (
    "created:",
    "đã tạo:",
    "deleted:",
    "đã xóa:",
    "updated:",
    "đã cập nhật:",
    "saved ",
    "đã lưu ",
    "copied ",
    "đã sao chép ",
    "exported ",
    "đã xuất ",
    "imported ",
    "đã nhập ",
)


def _infer_toast_level(message: str) -> str:
    if isinstance(message, ProfileStoreBusyMessage) or "LAUNCH_FAILED:" in message:
        return "error"
    body = message
    if body.startswith("[") and "] " in body:
        _, _, body = body[1:].partition("] ")
    low = body.casefold().strip()
    if low.startswith(_SUCCESS_TOAST_PREFIXES):
        return "success"
    if low.startswith(_INFO_TOAST_PREFIXES):
        return "info"
    if any(term in low for term in _ERROR_TOAST_TERMS):
        return "error"
    if any(term in low for term in _WARNING_TOAST_TERMS):
        return "warning"
    if "[warming]" in message.casefold():
        return "info"
    return "success"


class App:
    _SEARCH_DEBOUNCE_S = 0.15
    _WINDOW_SAVE_DELAY_S = 0.5

    def __init__(self, container: Container | None = None) -> None:
        c = container or Container()
        self.pm: IProfileManager = c.profile_manager
        self.bl: IBrowserLauncher = c.browser_launcher
        self.ps: IProxyService = c.proxy_service
        self.proxy_pool = c.proxy_pool
        self.extensions = c.extension_service
        self.warming = c.warming_scheduler
        try:
            self.totp_vault = getattr(c, "totp_vault", None)
        except Exception:
            self.totp_vault = None
        self.state = AppState()
        self.page: ft.Page | None = None
        self._empty_recovery_state: tuple[ft.Container, ft.Text, ft.Button] | None = None
        self._reconcile_started = False
        self._reconcile_task: object | None = None
        self._reconnect_nudge_task: object | None = None
        self.refs: UIRefs | None = None
        self.filter = "all"
        self.preferences_file = PREFERENCES_FILE
        self._saved_preferences = preferences.Preferences()
        self._window_save_seq = 0
        self._window_save_pending = False
        self._live_since: dict[str, str] = {}
        self._feedback_until: dict[tuple[str, str], float] = {}
        self._proxy_check_lock = threading.Lock()
        self._proxy_checks: dict[str, tuple[int, str, str, str]] = {}
        self._proxy_check_geo: dict[str, tuple[int, str, str, str, str, str, str]] = {}
        self._proxy_check_seq: dict[str, int] = {}
        self._last_reltime_tick: float = time.monotonic()
        self._toast_until: float = 0.0
        self._toast_message = ""
        self._toast_level: str = "success"
        self._toast_seq: int = 0
        self._toast_anim_task: object | None = None
        self._toast_icon = ft.Icon(ft.Icons.CHECK_CIRCLE_ROUNDED, size=14, color=COLORS["live"])
        self._toast_icon_wrap = ft.Container(content=self._toast_icon)
        self._toast_text = ft.Text("", size=12, font_family=FONT_SEMIBOLD)
        self._toast_dismiss_icon = ft.Icon(
            ft.Icons.CLOSE_ROUNDED, size=13, color=COLORS["live_ink"]
        )
        self._toast_dismiss_btn = ft.Container(content=self._toast_dismiss_icon)
        self._toast_banner = ft.Container(visible=False)
        self._filter_column = ft.Column(spacing=2)
        self._header_slot = ft.Container()
        self._profile_table_width: float | None = None
        self._refresh_warming_dialog: Callable[[], None] | None = None
        self._row_cache: dict[str, tuple[tuple, ProfileRow]] = {}
        self._header_cache_key: tuple | None = None
        self._filter_cache_key: tuple | None = None
        self._search_seq: int = 0
        self._sidebar_extension_badge = ft.Text("0")
        self._sidebar_totp_badge = ft.Text("0")
        self._total_count_text = ft.Text("", size=12, font_family=FONT_SEMIBOLD)
        self._footer_proxy_text = ft.Text("", size=11.5, font_family=FONT_DATA)
        self._footer_warming_text = ft.Text("", size=11.5, font_family=FONT_DATA)
        c.event_bus.subscribe(self.state.schedule_refresh)
        self.h = AppHandlers(
            pm=self.pm,
            bl=self.bl,
            ps=self.ps,
            state=self.state,
            get_page=lambda: self.page,
            get_refs=lambda: self.refs,
            log_fn=self._log,
            refresh_fn=self._refresh_profiles,
            get_page_profiles=self._get_page_profiles,
            proxy_pool=self.proxy_pool,
        )

    def run(self) -> None:
        if sys.platform == "darwin":
            os.environ.setdefault("FLET_NO_IMPELLER", "true")
        ft.run(self._main, assets_dir=ASSETS_DIR)

    def _stop_reconcile_task(self) -> None:
        task = getattr(self, "_reconcile_task", None)
        self._reconcile_task = None
        self._reconcile_started = False
        if task is not None and callable(getattr(task, "cancel", None)):
            with contextlib.suppress(Exception):
                task.cancel()

    def _stop_reconnect_nudge(self) -> None:
        task = getattr(self, "_reconnect_nudge_task", None)
        self._reconnect_nudge_task = None
        if task is not None and callable(getattr(task, "cancel", None)):
            with contextlib.suppress(Exception):
                task.cancel()

    def _stop_toast_anim_task(self) -> None:
        task = getattr(self, "_toast_anim_task", None)
        self._toast_anim_task = None
        if task is not None and callable(getattr(task, "cancel", None)):
            with contextlib.suppress(Exception):
                task.cancel()

    def _on_page_close(self, e: object = None) -> None:
        closed_page = getattr(e, "page", None) or getattr(e, "control", None)
        if closed_page is not None and self.page is not closed_page:
            return
        self._stop_reconcile_task()
        self._stop_reconnect_nudge()
        self._stop_toast_anim_task()
        self.page = None
        self._refresh_warming_dialog = None
        self._row_cache = {}
        self.refs = None
        self._file_picker = None
        self.clipboard = None

    def _main(self, page: ft.Page) -> None:
        self._stop_reconcile_task()
        self._stop_reconnect_nudge()
        self._stop_toast_anim_task()
        self._refresh_warming_dialog = None
        self._row_cache = {}
        self._header_cache_key = None
        self._filter_cache_key = None
        self._search_seq = 0
        self.page = page
        saved = self._apply_preferences()
        configure_page(page, saved.window)
        page.window.on_event = self._on_window_event
        page.on_connect = self._on_page_connect
        page.on_close = self._on_page_close
        fp = ft.FilePicker()
        page.services.append(fp)
        self.clipboard = ft.Clipboard()
        page.services.append(self.clipboard)
        self._file_picker = fp
        self.warming.start_daemon(
            self.pm,
            self.bl,
            log_fn=self._log,
            on_update=self.state.schedule_refresh,
        )
        self._build_ui()
        self.state._last_running_snapshot = self.bl.running_profile_names()
        self._reconcile_started = True
        self._reconcile_task = page.run_task(self._ui_reconcile_loop, page)

    def _build_ui(self) -> None:
        """(Re)build every control; strings and theme colors are read at build time."""
        assert self.page is not None
        self._row_cache = {}
        self._header_cache_key = None
        self._filter_cache_key = None
        self._empty_recovery_state = None
        self._search_seq = getattr(self, "_search_seq", 0) + 1
        refresh_styles()
        apply_page_theme(self.page)
        self.refs = build_ui_refs(
            pm=self.pm,
            on_change_page=self._change_page,
            file_picker=self._file_picker,
            on_search=self._on_search,
            on_go_page=self._go_to_page,
            on_change_page_size=self._on_change_page_size,
            on_toggle_running_filter=self._toggle_running_filter,
            initial_page_size=self.state.items_per_page,
        )
        if self.state.search_query:
            self.refs.search_field.value = self.state.search_query
        self._filter_column = ft.Column(spacing=2)
        self._header_slot = ft.Container()
        self._total_count_text = ft.Text(
            get_string("footer_total", count=len(self.pm.profiles)),
            size=12,
            font_family=FONT_SEMIBOLD,
            color=COLORS["text_main"],
        )
        proxy_count = len(self.proxy_pool.list_entries())
        warming_count = len(self.warming.list_tasks())
        self._sidebar_proxy_badge = ft.Text(str(proxy_count))
        self._sidebar_extension_badge = ft.Text(str(len(self.extensions.list_entries())))
        self._sidebar_totp_badge = ft.Text(self._totp_badge_label())
        self._sidebar_warming_badge = ft.Text(str(warming_count))
        self._footer_proxy_text = ft.Text(
            get_string("footer_proxy_pool", count=proxy_count),
            size=11.5,
            font_family=FONT_DATA,
            color=COLORS["text_sub"],
        )
        self._footer_warming_text = ft.Text(
            get_string("footer_warming_tasks", count=warming_count),
            size=11.5,
            font_family=FONT_DATA,
            color=COLORS["text_sub"],
        )
        self._recovery_hint_text = ft.Text(
            "",
            size=12.5,
            color=COLORS["text_sub"],
            expand=True,
            max_lines=2,
        )
        self._recovery_hint_btn = ft.OutlinedButton(
            "",
            key="recovery_search_toggle_btn",
            height=28,
            style=ft.ButtonStyle(
                shape=ft.RoundedRectangleBorder(radius=7),
                side=ft.BorderSide(1, COLORS["rule_strong"]),
                padding=ft.Padding.symmetric(horizontal=10, vertical=0),
                text_style=ft.TextStyle(font_family=FONT_SEMIBOLD, size=12),
                color=COLORS["text_main"],
            ),
            on_click=lambda _: self._toggle_recovery_search(),
        )
        self._recovery_hint_banner = ft.Container(
            key="recovery_search_hint_banner",
            visible=False,
            margin=ft.Margin.only(bottom=8),
            padding=ft.Padding.symmetric(horizontal=12, vertical=6),
            border_radius=8,
            bgcolor=COLORS["paper_sunk"],
            border=ft.Border.all(1, COLORS["card_border"]),
            content=ft.Row(
                spacing=8,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[
                    ft.Icon(ft.Icons.MARK_EMAIL_READ_OUTLINED, size=16, color=COLORS["accent"]),
                    self._recovery_hint_text,
                    self._recovery_hint_btn,
                ],
            ),
        )
        toast = self._display_toast()
        self._toast_icon = ft.Icon(ft.Icons.CHECK_CIRCLE_ROUNDED, size=14, color=COLORS["live"])
        self._toast_icon_wrap = ft.Container(
            width=22,
            height=22,
            border_radius=6,
            alignment=ft.Alignment(0, 0),
            content=self._toast_icon,
        )
        self._toast_text = ft.Text(
            toast,
            expand=True,
            expand_loose=True,
            size=12,
            font_family=FONT_SEMIBOLD,
            color=COLORS["live_ink"],
            max_lines=1,
            overflow=ft.TextOverflow.ELLIPSIS,
            tooltip=toast or None,
        )
        self._toast_dismiss_icon = ft.Icon(
            ft.Icons.CLOSE_ROUNDED, size=13, color=COLORS["live_ink"]
        )
        self._toast_dismiss_btn = ft.Container(
            key="action_toast_dismiss_btn",
            width=22,
            height=22,
            border_radius=6,
            alignment=ft.Alignment(0, 0),
            ink=True,
            tooltip=get_string("dismiss_notification"),
            on_click=lambda _: self._dismiss_toast(),
            content=self._toast_dismiss_icon,
        )
        self._toast_banner = ft.Container(
            key="action_toast_banner",
            padding=ft.Padding.only(left=8, right=6, top=4, bottom=4),
            border_radius=10,
            animate=ft.Animation(200, ft.AnimationCurve.EASE_OUT),
            animate_opacity=ft.Animation(220, ft.AnimationCurve.EASE_OUT_CUBIC),
            animate_offset=ft.Animation(240, ft.AnimationCurve.EASE_OUT_CUBIC),
            animate_scale=ft.Animation(220, ft.AnimationCurve.EASE_OUT_CUBIC),
            content=ft.Row(
                tight=True,
                spacing=8,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[
                    self._toast_icon_wrap,
                    self._toast_text,
                    self._toast_dismiss_btn,
                ],
            ),
        )
        self._apply_toast_style(getattr(self, "_toast_level", "success"))
        self._set_toast_visible(
            time.monotonic() < self._toast_until and bool(self._toast_text.value)
        )
        self.page.title = get_string("window_title")
        self.page.controls.clear()
        self.page.add(self._build_root_layout(self.refs))
        self._restore_log()
        self._refresh_profiles()

    def _restore_log(self) -> None:
        """Refill a freshly built log pane (flush_log only returns new lines)."""
        r = self.refs
        assert r is not None
        lines = self.state.get_all_log_lines()[-6:]
        r.log_text.value = "\n".join(lines)
        r.log_column.height = max(72, len(lines) * 18 + 20)
        r.log_column.visible = bool(lines) and not self.state.log_collapsed
        r.log_toggle_btn.icon = (
            ft.Icons.KEYBOARD_ARROW_RIGHT
            if self.state.log_collapsed
            else ft.Icons.KEYBOARD_ARROW_DOWN
        )

    def _apply_preferences(self) -> preferences.Preferences:
        saved = preferences.load(self.preferences_file)
        if saved.language:
            set_language(saved.language)
        if saved.theme:
            set_theme_mode(saved.theme)
        if saved.accent:
            set_accent_color(saved.accent)
        if saved.page_size:
            self.state.items_per_page = saved.page_size
        self._saved_preferences = saved
        return saved

    def _window_bounds(self) -> preferences.Bounds | None:
        window = self.page.window if self.page is not None else None
        if window is None or window.full_screen or window.maximized or window.minimized:
            return self._saved_preferences.window
        bounds = (window.left, window.top, window.width, window.height)
        return preferences.valid_bounds(bounds) or self._saved_preferences.window

    def _save_preferences(self) -> None:
        current = preferences.Preferences(
            language=current_language(),
            theme=current_theme_mode(),
            accent=current_accent_color(),
            page_size=self.state.items_per_page,
            window=self._window_bounds(),
        )
        if current != self._saved_preferences and preferences.save(self.preferences_file, current):
            self._saved_preferences = current

    def _on_window_event(self, e: ft.WindowEvent) -> None:
        if self.page is None or e.type not in (
            ft.WindowEventType.MOVED,
            ft.WindowEventType.RESIZED,
        ):
            return
        # The first event of a burst is written at once, so quitting right after a move keeps
        # it; the rest are coalesced into one write once the window settles.
        if not self._window_save_pending:
            self._save_preferences()
        self._window_save_pending = True
        self._window_save_seq += 1
        self.page.run_task(self._save_window_later, self._window_save_seq)

    async def _save_window_later(self, seq: int) -> None:
        await asyncio.sleep(self._WINDOW_SAVE_DELAY_S)
        if seq == self._window_save_seq:
            self._window_save_pending = False
            self._save_preferences()

    def _set_language(self, code: str) -> None:
        if code == current_language():
            return
        set_language(code)
        self.state.search_query = ""
        self.state.include_recovery_search = False
        self._save_preferences()
        self._build_ui()

    def _set_theme(self, mode: str) -> None:
        if mode == current_theme_mode():
            return
        set_theme_mode(mode)
        self._save_preferences()
        self._build_ui()

    def _set_accent(self, preset: str) -> None:
        if preset == current_accent_color():
            return
        set_accent_color(preset)
        self._save_preferences()
        self._build_ui()

    def _open_appearance(self, _: object = None) -> None:
        if not self.page:
            return
        open_appearance_dialog(
            self.page,
            on_language=self._set_language,
            on_theme=self._set_theme,
            on_accent=self._set_accent,
        )

    def _trigger_feedback(self, name: str, key: str, toast_msg: str) -> None:
        self._feedback_until[(name, key)] = time.monotonic() + 2.0
        self._log(toast_msg)
        self._refresh_profiles()

    def _active_feedback_for(self, name: str, now: float) -> set[str]:
        return {
            key
            for (prof_name, key), until in self._feedback_until.items()
            if prof_name == name and until > now
        }

    async def _nudge_after_reconnect(self, owner_page: ft.Page) -> None:
        for delay in (0.35, 0.75):
            await asyncio.sleep(delay)
            if self.page is not owner_page or not _session_alive(owner_page):
                return
            if _ui_page_loop(owner_page)[0]:
                self._safe_update()

    def _on_page_connect(self, _: object = None) -> None:
        page = self.page
        flushed = _flush_reconnect_callbacks(page) if page is not None else 0
        if self.refs is not None:
            self._refresh_profiles()
        if (
            flushed > 0
            and page is not None
            and getattr(page, "web", False)
            and callable(getattr(page, "run_task", None))
        ):
            self._stop_reconnect_nudge()
            with contextlib.suppress(Exception):
                self._reconnect_nudge_task = page.run_task(self._nudge_after_reconnect, page)

    def _reconcile_proxy_checks(self, profiles: list[Profile]) -> None:
        current_proxies = {p.name: (p.proxy or "").strip() for p in profiles}
        with self._proxy_check_lock:
            for name in list(self._proxy_checks):
                _, cached_proxy, _, _ = self._proxy_checks[name]
                if current_proxies.get(name, "") != cached_proxy:
                    self._proxy_checks.pop(name, None)
                    self._proxy_check_geo.pop(name, None)
                    self._proxy_check_seq[name] = self._proxy_check_seq.get(name, 0) + 1
            for name in list(self._proxy_check_geo):
                if current_proxies.get(name, "") != self._proxy_check_geo[name][1]:
                    self._proxy_check_geo.pop(name, None)

    def _proxy_check_state_for(self, profile: Profile) -> tuple[str, str] | None:
        proxy = (profile.proxy or "").strip()
        if not proxy:
            return None
        with self._proxy_check_lock:
            entry = self._proxy_checks.get(profile.name)
            if entry is None or entry[1] != proxy:
                return None
            return entry[2], entry[3]

    def _proxy_check_geo_for(self, profile: Profile) -> tuple[str, str] | None:
        proxy = (profile.proxy or "").strip()
        if not proxy:
            return None
        geo_cache = getattr(self, "_proxy_check_geo", None)
        if not isinstance(geo_cache, dict):
            return None
        with self._proxy_check_lock:
            entry = self._proxy_checks.get(profile.name)
            geo = geo_cache.get(profile.name)
            if (
                entry is None
                or entry[1] != proxy
                or entry[2] != "ok"
                or geo is None
                or geo[0] != entry[0]
                or geo[1] != proxy
            ):
                return None
            _, _, ip, country, timezone, locale, city = geo
        return format_proxy_geo_hint(ip, country, timezone, locale, city)

    def _on_check_profile_proxy(self, name: str) -> None:
        page = self.page
        proxy_service = getattr(self, "ps", None)
        if not page or proxy_service is None or not hasattr(proxy_service, "check_proxy_sync"):
            return
        profile = self.pm.profiles.get(name)
        proxy = (profile.proxy or "").strip() if profile else ""
        if not proxy:
            return
        geo_cache = getattr(self, "_proxy_check_geo", None)
        with self._proxy_check_lock:
            existing = self._proxy_checks.get(name)
            if existing is not None and existing[1] == proxy and existing[2] == "checking":
                return
            seq = self._proxy_check_seq.get(name, 0) + 1
            self._proxy_check_seq[name] = seq
            self._proxy_checks[name] = (seq, proxy, "checking", get_string("proxy_checking"))
            if isinstance(geo_cache, dict):
                geo_cache.pop(name, None)
        self._refresh_profiles()

        def _commit_result(
            ok: bool, msg: str, geo: tuple[str, str, str, str, str] | None = None
        ) -> str:
            with self._proxy_check_lock:
                existing = self._proxy_checks.get(name)
                if (
                    self._proxy_check_seq.get(name) != seq
                    or existing is None
                    or existing[0] != seq
                    or existing[2] != "checking"
                ):
                    return "stale"
                cur = self.pm.profiles.get(name)
                if cur is None or (cur.proxy or "").strip() != proxy:
                    self._proxy_checks.pop(name, None)
                    if isinstance(geo_cache, dict):
                        geo_cache.pop(name, None)
                    self._proxy_check_seq[name] = seq + 1
                    return "cleared"
                self._proxy_checks[name] = (seq, proxy, "ok" if ok else "fail", msg)
                if isinstance(geo_cache, dict):
                    if ok and geo is not None:
                        geo_cache[name] = (seq, proxy, *geo)
                    else:
                        geo_cache.pop(name, None)
                return "updated"

        def _worker() -> None:
            geo: tuple[str, str, str, str, str] | None = None
            try:
                ok, msg = proxy_service.check_proxy_sync(proxy)
                if ok:
                    with contextlib.suppress(Exception):
                        geo = lookup_proxy_geo_hint(msg)
            except Exception:
                ok, msg = False, get_string("proxy_check_unexpected")

            toast_text = f"[{name}] {msg}"
            if ok and geo is not None:
                geo_label, _ = format_proxy_geo_hint(*geo)
                if geo_label:
                    toast_text = f"{toast_text} · {geo_label}"

            def _finish() -> None:
                outcome = _commit_result(ok, msg, geo)
                if outcome == "stale":
                    return
                if outcome == "updated":
                    self._log(toast_text, level="success" if ok else "error")
                self._refresh_profiles()

            if not _schedule_on_ui(page, _finish):
                outcome = _commit_result(ok, msg, geo)
                if outcome == "updated":
                    self.state.add_log(toast_text)
                    self.state.schedule_refresh()
                elif outcome == "cleared":
                    self.state.schedule_refresh()

        threading.Thread(target=_worker, daemon=True).start()

    def _open_proxy_pool(self, _: object = None) -> None:
        if not self.page:
            return
        selected = sorted(self.state.selected_names())
        open_proxy_pool_dialog(
            self.page,
            self.proxy_pool,
            self.ps,
            self.pm,
            target_profile_names=selected or None,
            log_fn=self._log,
            refresh_fn=self._refresh_profiles,
        )

    def _open_warming(self, _: object = None) -> None:
        if not self.page:
            return
        selected = sorted(self.state.selected_names())

        def clear_dialog_refresh() -> None:
            if self._refresh_warming_dialog is refresh:
                self._refresh_warming_dialog = None

        refresh = open_warming_dialog(
            self.page,
            self.warming,
            self.pm,
            self.bl,
            target_profile_names=selected or None,
            log_fn=self._log,
            refresh_fn=self._refresh_profiles,
            on_dismiss=clear_dialog_refresh,
        )
        self._refresh_warming_dialog = refresh

    def _open_extensions(self, _: object = None) -> None:
        if not self.page:
            return
        open_extensions_dialog(
            self.page,
            self.extensions,
            self.pm,
            file_picker=getattr(self, "_file_picker", None),
            log_fn=self._log,
            refresh_fn=self._refresh_profiles_and_extensions,
        )

    def _totp_badge_label(self) -> str:
        if self.totp_vault is None:
            return "0"
        try:
            st = self.totp_vault.status()
            if st.get("corrupted"):
                return "!"
            return f"🔒 {st['entry_count']}" if st["locked"] else str(st["entry_count"])
        except Exception:
            return "!"

    def _open_totp_vault(self, _: object = None) -> None:
        if not self.page or self.totp_vault is None:
            return
        open_totp_vault_dialog(
            self.page,
            self.totp_vault,
            self.pm,
            self.bl,
            file_picker=getattr(self, "_file_picker", None),
            clipboard=getattr(self, "clipboard", None),
            log_fn=self._log,
            refresh_fn=self._refresh_profiles_and_extensions,
        )

    def _refresh_profiles_and_extensions(self) -> None:
        self._sidebar_extension_badge.value = str(len(self.extensions.list_entries()))
        if hasattr(self, "_sidebar_totp_badge"):
            self._sidebar_totp_badge.value = self._totp_badge_label()
        self._refresh_profiles()

    def _build_root_layout(self, r: UIRefs) -> ft.Row:
        sidebar = build_sidebar(
            r.stats_text,
            r.running_text,
            r.log_text,
            r.log_column,
            r.log_toggle_btn,
            on_new_profile=lambda _: self.h.open_add_dialog(),
            on_import=self.h.on_import,
            on_export=lambda _: self.h.on_export_open(),
            on_mcp=lambda _: open_mcp_guide(self.page, self.clipboard),
            on_open_cores=lambda _: open_core_manager(self.page, self.pm, self.bl),
            on_toggle_log=lambda _: self.h.toggle_log(),
            on_fullscreen_log=lambda _: self.h.open_log_fullscreen(),
            filter_column=self._filter_column,
            language=current_language(),
            on_language=self._set_language,
            on_open_proxy_pool=self._open_proxy_pool,
            on_open_extensions=self._open_extensions,
            on_open_totp_vault=self._open_totp_vault,
            on_open_warming=self._open_warming,
            on_toggle_theme=self._set_theme,
            proxy_pool_count=self._sidebar_proxy_badge,
            extension_count=self._sidebar_extension_badge,
            totp_vault_count=self._sidebar_totp_badge,
            warming_task_count=self._sidebar_warming_badge,
        )
        initial_table_width = self._profile_table_width
        if initial_table_width is None and self.page is not None:
            win_w = getattr(self.page, "width", None) or getattr(
                getattr(self.page, "window", None), "width", None
            )
            if isinstance(win_w, (int, float)) and win_w > 320:
                initial_table_width = max(600.0, float(win_w) - 252 - 48 - 2)
                self._profile_table_width = initial_table_width
        if initial_table_width is not None:
            layout_bulk_bar(r.bulk_bar, initial_table_width)
        content = build_content_area(
            r.content_subtitle,
            r.profile_list_area,
            r.prev_btn,
            r.next_btn,
            r.page_label,
            r.search_field,
            header_slot=self._header_slot,
            on_open_warming=self._open_warming,
            on_open_proxy_pool=self._open_proxy_pool,
            on_open_totp_vault=self._open_totp_vault,
            on_import=self.h.on_import,
            on_export=lambda _: self.h.on_export_open(),
            on_refresh=lambda _: self._refresh_profiles_and_extensions(),
            on_toggle_theme=self._set_theme,
            on_open_appearance=self._open_appearance,
            toast_banner=self._toast_banner,
            total_count_text=self._total_count_text,
            footer_proxy_text=self._footer_proxy_text,
            footer_warming_text=self._footer_warming_text,
            first_btn=r.first_btn,
            last_btn=r.last_btn,
            page_size_dropdown=r.page_size_dropdown,
            running_filter_btn=r.running_filter_btn,
            initial_table_width=initial_table_width,
            on_table_resize=self._remember_table_width,
            search_hint_banner=self._recovery_hint_banner,
        )
        return ft.Row(
            expand=True,
            spacing=0,
            controls=[
                sidebar,
                content,
            ],
        )

    def _remember_table_width(self, width: float) -> None:
        self._profile_table_width = width
        if self.refs is not None:
            layout_bulk_bar(self.refs.bulk_bar, width)

    def _on_search(self, query: str) -> None:
        cleaned = query.strip()
        if cleaned != self.state.search_query or not cleaned:
            self.state.include_recovery_search = False
            self.state.current_page = 1
        self.state.search_query = cleaned
        seq = getattr(self, "_search_seq", 0) + 1
        self._search_seq = seq
        if isinstance(self.page, ft.Page):
            ft.context.disable_auto_update()
            self.page.run_task(self._debounced_search, seq)
            return
        self._refresh_profiles()

    async def _debounced_search(self, seq: int) -> None:
        await asyncio.sleep(self._SEARCH_DEBOUNCE_S)
        if seq == getattr(self, "_search_seq", 0) and self.page:
            self._refresh_profiles()

    def _on_filter(self, fid: str, *, clear_search: bool = False) -> None:
        self.filter = fid
        self.state.current_page = 1
        # Primary sidebar filters clear stale search so the table matches the badge count;
        # the toolbar Running toggle keeps the active search query (parity with Web).
        if clear_search:
            if self.state.search_query:
                self.state.search_query = ""
            self.state.include_recovery_search = False
            if self.refs and self.refs.search_field is not None and self.refs.search_field.value:
                self.refs.search_field.value = ""
        self._search_seq = getattr(self, "_search_seq", 0) + 1
        self._refresh_profiles()

    def _toggle_recovery_search(self, value: bool | None = None) -> None:
        current = bool(getattr(self.state, "include_recovery_search", False))
        self.state.include_recovery_search = (not current) if value is None else bool(value)
        self.state.current_page = 1
        self._search_seq = getattr(self, "_search_seq", 0) + 1
        self._refresh_profiles()
        if isinstance(self.page, ft.Page):
            self.page.run_task(self._focus_recovery_search, self._search_seq)

    async def _focus_recovery_search(self, seq: int) -> None:
        if seq != self._search_seq or self.refs is None:
            return
        if self._recovery_hint_banner.visible:
            target = self._recovery_hint_btn
        elif self._empty_recovery_state is not None:
            _, _, target = self._empty_recovery_state
        else:
            target = self.refs.search_field
        if target is not None:
            await target.focus()

    def _toggle_running_filter(self) -> None:
        self._on_filter("all" if self.filter == "running" else "running", clear_search=False)

    def _on_change_page_size(self, size: int) -> None:
        if size not in PAGE_SIZE_OPTIONS or size == self.state.items_per_page:
            return
        self.state.items_per_page = size
        self.state.current_page = 1
        self._save_preferences()
        self._search_seq = getattr(self, "_search_seq", 0) + 1
        self._refresh_profiles()

    def _go_to_page(self, target: str) -> None:
        _, _, total = self._get_page_profiles()
        self.state.current_page = 1 if target == "first" else total
        self._search_seq = getattr(self, "_search_seq", 0) + 1
        self._refresh_profiles()

    def _filter_tests(self) -> dict:
        return {
            "all": lambda p: True,
            "running": lambda p: self.bl.is_running(p.name),
            "proxy": lambda p: bool(p.proxy),
            "direct": lambda p: not p.proxy,
            "chrome": lambda p: p.engine == "chrome",
        }

    def _drop_stale_tag_filter(self, profiles: list) -> None:
        if self.filter.startswith("group:"):
            tag = self.filter.split(":", 1)[1]
            if not any(tag in profile.effective_tags for profile in profiles):
                self.filter = "all"
                self.state.current_page = 1

    def _get_page_profiles(self, all_profiles: list | None = None) -> tuple[list, list, int]:
        all_profiles = self.pm.list_profiles() if all_profiles is None else list(all_profiles)
        if self.filter.startswith("group:"):
            target_group = self.filter.split(":", 1)[1]
            all_profiles = [p for p in all_profiles if target_group in p.effective_tags]
        else:
            test = self._filter_tests().get(self.filter, lambda p: True)
            all_profiles = [p for p in all_profiles if test(p)]
        if query := self.state.search_query:
            name_query = profile_name_key(query)
            q = query.lower()
            primary: list = []
            recovery_only: list = []
            for p in all_profiles:
                rec_email, clean_notes = split_recovery_and_notes(p.recovery_email, p.notes)
                is_primary = (
                    name_query in profile_name_key(p.name)
                    or q in (p.proxy or "").lower()
                    or any(q in tag.lower() for tag in p.effective_tags)
                    or q in (p.account_uid or "").lower()
                    or q in clean_notes.lower()
                )
                if is_primary:
                    primary.append(p)
                elif q in rec_email.lower():
                    recovery_only.append(p)
            include_recovery = bool(getattr(self.state, "include_recovery_search", False))
            all_profiles = [*primary, *recovery_only] if include_recovery else primary
            self._last_primary_match_count = len(primary)
            self._last_recovery_match_count = len(recovery_only)
        else:
            self._last_primary_match_count = len(all_profiles)
            self._last_recovery_match_count = 0
        page_size = max(1, int(getattr(self.state, "items_per_page", ITEMS_PER_PAGE)))
        total = max(1, (len(all_profiles) + page_size - 1) // page_size)
        self.state.current_page = max(1, min(self.state.current_page, total))
        start = (self.state.current_page - 1) * page_size
        return all_profiles, all_profiles[start : start + page_size], total

    def _on_edit_field(self, name: str, field: str, row_index: int = 1) -> None:
        from ..services.profile.manager import ProfileStoreChangedError
        from ..services.warming.scheduler import WarmingTargetSaveError
        from .dialogs.profile_field import open_profile_field_dialog

        profile = self.pm.profiles.get(name)
        if not profile or not self.page:
            return

        def save(value: object) -> str | None:
            if field == "name" and value != name and self.bl.is_running(name):
                return get_string("stop_before_rename")
            try:
                if field == "proxy":
                    delta = (
                        {
                            k: str(v)
                            for k, v in value.items()
                            if k in ("proxy", "timezone", "locale")
                        }
                        if isinstance(value, dict)
                        else {"proxy": str(value)}
                    )
                    ok = self.pm.patch_profile(name, **delta)
                else:
                    # Use the latest in-process values, never a stale dialog-wide snapshot.
                    current = self.pm.profiles.get(name)
                    if not current:
                        return get_string("update_failed")
                    extra = {field: value} if field != "name" else {}
                    ok = self.pm.update_profile(
                        name,
                        str(value) if field == "name" else name,
                        current.proxy or "",
                        current.os_type,
                        current.timezone,
                        current.locale,
                        **extra,
                    )
            except WarmingTargetSaveError:
                return get_string("warming_rename_save_error")
            except (ProfileStoreChangedError, OSError, ValueError) as exc:
                return str(exc) or get_string("update_failed")
            if not ok:
                return get_string("update_failed")
            target_name = str(value) if field == "name" else name
            field_label_key = {
                "display_order": "col_id",
                "name": "col_profile",
                "tags": "col_group",
                "proxy": "col_proxy",
                "recovery_email": "recovery_email_label",
                "backup_codes": "backup_codes_label",
                "notes": "notes_label",
            }.get(field, "col_profile")
            self._trigger_feedback(
                target_name,
                f"edit_{field}",
                get_string(
                    "field_saved_toast",
                    field=get_string(field_label_key),
                    name=target_name,
                ),
            )
            return None

        def copy_code(text: str) -> None:
            if not text or not self.page:
                return

            async def _copy() -> None:
                await self.clipboard.set(text)

            self.page.run_task(_copy)
            # Never log or toast raw single backup codes: logger persists to daily log files.
            self._trigger_feedback(
                name,
                "copy_backup_codes",
                get_string("copied_backup_codes_toast", name=name),
            )

        open_profile_field_dialog(
            self.page,
            profile,
            field,
            save,
            row_index=row_index,
            known_tags=sorted({tag for p in self.pm.list_profiles() for tag in p.effective_tags}),
            on_copy_code=copy_code,
            proxy_service=getattr(self, "ps", None),
            proxy_pool=getattr(self, "proxy_pool", None),
            profile_manager=self.pm,
        )

    def _on_copy_user(self, name: str) -> None:
        profile = self.pm.profiles.get(name)
        if not profile or not profile.account_uid or not self.page:
            return
        uid = profile.account_uid

        async def copy() -> None:
            await self.clipboard.set(uid)

        self.page.run_task(copy)
        self._trigger_feedback(
            name,
            "copy_user",
            get_string("copied_user_toast", name=name, uid=uid),
        )

    def _on_copy_recovery(self, name: str) -> None:
        profile = self.pm.profiles.get(name)
        if not profile or not profile.effective_recovery_email or not self.page:
            return
        email = profile.effective_recovery_email

        async def copy() -> None:
            await self.clipboard.set(email)

        self.page.run_task(copy)
        self._trigger_feedback(
            name,
            "copy_recovery",
            get_string("copied_recovery_toast", name=name, email=email),
        )

    def _on_copy_pass(self, name: str) -> None:
        profile = self.pm.profiles.get(name)
        if not profile or not profile.account_password or not self.page:
            return
        pw = profile.account_password

        async def _copy() -> None:
            await self.clipboard.set(pw)

        self.page.run_task(_copy)
        self._trigger_feedback(
            name,
            "copy_pass",
            get_string("copied_password", name=name),
        )

    def _on_copy_2fa(self, name: str) -> None:
        profile = self.pm.profiles.get(name)
        if not profile or not profile.two_fa_secret or not self.page:
            return
        res = generate_totp(profile.two_fa_secret)
        if not res:
            return
        code, rem = res

        async def _copy() -> None:
            await self.clipboard.set(code)

        self.page.run_task(_copy)
        self._trigger_feedback(
            name,
            "copy_2fa",
            get_string("copied_2fa", name=name, code=code, rem=rem),
        )

    def _refresh_profiles(self) -> None:
        r = self.refs
        assert r is not None
        everything = self.pm.list_profiles()
        self._reconcile_proxy_checks(everything)
        self._drop_stale_tag_filter(everything)
        self._update_stats()
        self._flush_log()
        all_profiles, page_profiles, total_pages = self._get_page_profiles(everything)
        self._sync_recovery_hint_banner()
        page_size = max(1, int(getattr(self.state, "items_per_page", ITEMS_PER_PAGE)))
        global_positions = {profile.name: index for index, profile in enumerate(everything, 1)}

        all_names = set(self.pm.profiles)
        for stale in self.state.selected_names() - all_names:
            self.state.toggle_selection(stale)

        running = self.bl.running_profile_names()
        for name in set(self.state.failed) - (all_names - running):
            self.state.failed.pop(name, None)
        for name in running - set(self._live_since):
            self._live_since[name] = time.strftime("%H:%M")
        for name in set(self._live_since) - running:
            del self._live_since[name]

        tests = self._filter_tests()
        group_counts: dict[str, int] = {}
        for p in everything:
            for tag in p.effective_tags:
                group_counts[tag] = group_counts.get(tag, 0) + 1
        if r.search_field is not None and isinstance(
            getattr(r.search_field, "suffix", None), ft.Control
        ):
            r.search_field.suffix.visible = bool(self.state.search_query)
        filter_counts = {fid: sum(1 for p in everything if test(p)) for fid, test in tests.items()}
        filter_key = (
            self.filter,
            tuple(sorted(filter_counts.items())),
            tuple(sorted(group_counts.items())),
        )
        if filter_key != getattr(self, "_filter_cache_key", None):
            self._filter_cache_key = filter_key
            self._filter_column.controls = build_filter_buttons(
                self.filter,
                filter_counts,
                lambda fid: self._on_filter(fid, clear_search=True),
                group_counts=group_counts,
            )

        dirty_rows: list[ProfileRow] = []
        now = time.monotonic()
        self._set_toast_visible(now < self._toast_until and bool(self._toast_text.value))
        prev_cache: dict[str, tuple[tuple, ProfileRow]] = getattr(self, "_row_cache", {})
        new_cache: dict[str, tuple[tuple, ProfileRow]] = {}
        if page_profiles:
            self._empty_recovery_state = None
            new_controls: list[ft.Control] = []
            for p in page_profiles:
                is_loading = self.state.is_loading(p.name)
                is_running = self.bl.is_running(p.name)
                is_selected = self.state.is_selected(p.name)
                is_stopping = self.state.is_stopping(p.name)
                device = self._device_label(p.name)
                since = self._live_since.get(p.name, "")
                failed = self.state.failed.get(p.name, "")
                row_index = global_positions[p.name]
                active_fb = self._active_feedback_for(p.name, now)
                proxy_check_state = self._proxy_check_state_for(p)
                proxy_geo = self._proxy_check_geo_for(p)
                if is_running or is_stopping:
                    last_launched_text, last_launched_tooltip = "", ""
                else:
                    idle_ts, tip_key = effective_idle_timestamp(p)
                    last_launched_text, last_launched_tooltip = format_last_launched(
                        idle_ts, tooltip_key=tip_key
                    )
                row_key = (
                    p.name,
                    p.proxy,
                    p.os_type,
                    p.timezone,
                    p.engine,
                    p.group,
                    tuple(p.tags or ()),
                    p.display_order,
                    p.account_uid,
                    bool(p.account_password),
                    bool(p.two_fa_secret),
                    p.recovery_email,
                    p.backup_codes,
                    p.notes,
                    is_loading,
                    is_running,
                    is_selected,
                    device,
                    since,
                    failed,
                    row_index,
                    frozenset(active_fb),
                    is_stopping,
                    proxy_check_state,
                    proxy_geo,
                    last_launched_text,
                    last_launched_tooltip,
                )
                cached = prev_cache.get(p.name)
                if cached is not None and cached[0] == row_key:
                    row = cached[1]
                    if self._profile_table_width is not None and row.set_layout_width(
                        self._profile_table_width
                    ):
                        dirty_rows.append(row)
                else:
                    row = build_profile_card(
                        p,
                        is_loading,
                        is_running,
                        self.h.on_launch,
                        self.h.on_edit,
                        self.h.on_delete,
                        is_selected=is_selected,
                        on_select=self.h.on_toggle_select,
                        on_cookies=self.h.on_cookies,
                        on_copy_user=self._on_copy_user,
                        on_copy_recovery=self._on_copy_recovery,
                        on_edit_field=self._on_edit_field,
                        on_copy_pass=self._on_copy_pass,
                        on_copy_2fa=self._on_copy_2fa,
                        device=device,
                        since=since,
                        failed=failed,
                        row_index=row_index,
                        active_feedback=active_fb,
                        layout_width=self._profile_table_width,
                        is_stopping=is_stopping,
                        on_check_proxy=self._on_check_profile_proxy,
                        proxy_check_state=proxy_check_state,
                        proxy_geo=proxy_geo,
                        last_launched_text=last_launched_text,
                        last_launched_tooltip=last_launched_tooltip,
                    )
                new_cache[p.name] = (row_key, row)
                new_controls.append(row)
        else:
            new_controls = [self._build_empty_or_no_results()]
        self._row_cache = new_cache
        old_controls = r.profile_list_area.controls
        if len(old_controls) != len(new_controls) or any(
            a is not b for a, b in zip(old_controls, new_controls, strict=True)
        ):
            r.profile_list_area.controls = new_controls
        rebuild_bulk_bar(
            r.bulk_bar,
            self.state,
            all_profiles,
            {
                "launch": self.h.on_bulk_launch,
                "stop": self.h.on_bulk_stop,
                "delete": self.h.on_bulk_delete,
                "select_page": self.h.on_select_all_page,
                "deselect_page": self.h.on_deselect_page,
                "clear": self.h.on_clear_selection,
            },
        )
        layout_bulk_bar(r.bulk_bar, self._profile_table_width)
        names = [p.name for p in page_profiles]
        all_sel = bool(names) and all(self.state.is_selected(n) for n in names)
        any_sel = any(self.state.is_selected(n) for n in names)
        bulk_visible = bool(r.bulk_bar.visible)
        header_key = (bool(page_profiles), all_sel, any_sel, bulk_visible)
        want_header = bool(page_profiles) or bulk_visible
        header_matches = header_key == getattr(self, "_header_cache_key", None) and (
            not want_header
            or (
                self._header_slot.content is not None
                and (
                    not isinstance(self._header_slot.content, ProfileRow)
                    if bulk_visible
                    else isinstance(self._header_slot.content, ProfileRow)
                )
            )
        )
        if header_matches:
            if (
                not bulk_visible
                and page_profiles
                and self._profile_table_width is not None
                and isinstance(self._header_slot.content, ProfileRow)
                and self._header_slot.content.set_layout_width(
                    self._profile_table_width, header=True
                )
            ):
                dirty_rows.append(self._header_slot.content)
        else:
            self._header_cache_key = header_key
            self._header_slot.content = (
                build_header_row(
                    all_sel,
                    any_sel,
                    (
                        lambda select: (
                            self.h.on_select_all_page() if select else self.h.on_deselect_page()
                        )
                    )
                    if page_profiles
                    else None,
                    layout_width=self._profile_table_width,
                    bulk_actions=r.bulk_bar if bulk_visible else None,
                )
                if want_header
                else None
            )
        self._set_subtitle(r.content_subtitle)
        self._total_count_text.value = get_string("footer_total", count=len(all_profiles))
        proxy_count = len(self.proxy_pool.list_entries())
        self._sidebar_proxy_badge.value = str(proxy_count)
        self._footer_proxy_text.value = get_string("footer_proxy_pool", count=proxy_count)
        warming_count = len(self.warming.list_tasks())
        self._sidebar_warming_badge.value = str(warming_count)
        self._footer_warming_text.value = get_string("footer_warming_tasks", count=warming_count)
        r.page_label.value = get_string(
            "page_of",
            current=self.state.current_page,
            total=total_pages,
        )
        at_first = self.state.current_page <= 1
        at_last = self.state.current_page >= total_pages
        r.prev_btn.disabled = at_first
        r.next_btn.disabled = at_last
        if r.first_btn is not None:
            r.first_btn.disabled = at_first
        if r.last_btn is not None:
            r.last_btn.disabled = at_last
        if r.page_size_dropdown is not None:
            r.page_size_dropdown.value = str(page_size)
        if r.running_filter_btn is not None:
            is_run_active = self.filter == "running"
            r.running_filter_btn.content = ft.Text(
                get_string("toolbar_running_filter", count=len(running)),
                size=13,
                font_family=FONT_SEMIBOLD if is_run_active else None,
                color=COLORS["live_ink"] if is_run_active else COLORS["text_main"],
            )
            r.running_filter_btn.icon = (
                ft.Icons.PLAY_CIRCLE_FILL_ROUNDED
                if is_run_active or running
                else ft.Icons.PLAY_CIRCLE_OUTLINE_ROUNDED
            )
            r.running_filter_btn.icon_color = (
                COLORS["live"] if is_run_active or running else COLORS["text_sub"]
            )
            r.running_filter_btn.style = ft.ButtonStyle(
                shape=ft.RoundedRectangleBorder(radius=8),
                side=ft.BorderSide(1, COLORS["live"] if is_run_active else COLORS["rule_strong"]),
                bgcolor=COLORS["live_tint"] if is_run_active else COLORS["card_bg"],
                color=COLORS["live_ink"] if is_run_active else COLORS["text_main"],
            )
        try:
            self._safe_update()
        finally:
            for row in dirty_rows:
                row.mark_layout_clean()

    @staticmethod
    def _device_label(name: str) -> str:
        profile_dir = os.path.join(DATA_DIR, name)
        try:
            require_data_dir_mounted(DATA_DIR)
            require_no_pending_delete(profile_dir)
        except StorageVolumeUnmountedError:
            return get_string("storage_offline_short")
        except PendingProfileDeleteError:
            return get_string("pending_delete_short")
        info = fingerprint.summary(profile_dir)
        if not info:
            return ""
        cpu = f"{info['hardware_concurrency']} CPU"
        return f"{info['screen']} · {cpu}" if info.get("screen") else cpu

    def _sync_recovery_hint_banner(self) -> None:
        banner = getattr(self, "_recovery_hint_banner", None)
        if banner is None:
            return
        query = self.state.search_query
        include_rec = bool(getattr(self.state, "include_recovery_search", False))
        primary_n = getattr(self, "_last_primary_match_count", 0)
        rec_n = getattr(self, "_last_recovery_match_count", 0)
        visible = bool(query) and rec_n > 0 and (include_rec or primary_n > 0)
        banner.visible = visible
        if not visible:
            return
        if include_rec:
            self._recovery_hint_text.value = get_string("search_recovery_hint_showing", count=rec_n)
            self._recovery_hint_btn.content = get_string("search_recovery_hide")
            banner.border = ft.Border.all(1, COLORS["accent"])
        else:
            self._recovery_hint_text.value = get_string("search_recovery_hint_more", count=rec_n)
            self._recovery_hint_btn.content = get_string("search_recovery_show", count=rec_n)
            banner.border = ft.Border.all(1, COLORS["card_border"])

    def _build_empty_or_no_results(self) -> ft.Control:
        if self.pm.profiles:
            rec_n = getattr(self, "_last_recovery_match_count", 0)
            include_rec = bool(getattr(self.state, "include_recovery_search", False))
            if self.state.search_query and rec_n > 0 and not include_rec:
                return self._recovery_empty_state(rec_n)
            message = (
                get_string("no_search_results", query=self.state.search_query)
                if self.state.search_query
                else get_string("no_filter_results")
            )
            self._empty_recovery_state = None
            return self._build_no_results(
                ft.Text(message, size=14, color=COLORS["text_sub"]),
                ft.OutlinedButton(
                    get_string("clear_filters"),
                    on_click=lambda _: self._clear_filters(),
                ),
            )
        self._empty_recovery_state = None
        return build_empty_state(lambda _: self.h.open_add_dialog())

    def _recovery_empty_state(self, count: int) -> ft.Container:
        message = get_string(
            "search_recovery_empty_hint",
            query=self.state.search_query,
            count=count,
        )
        label = get_string("search_recovery_show_only", count=count)
        if self._empty_recovery_state is not None:
            container, hint, reveal = self._empty_recovery_state
            hint.value = message
            reveal.content = label
            return container

        hint = ft.Text(message, size=14, color=COLORS["text_sub"])
        reveal = ft.Button(
            label,
            key="empty_show_recovery_btn",
            on_click=lambda _: self._toggle_recovery_search(True),
        )
        actions = ft.Row(
            tight=True,
            spacing=10,
            controls=[
                reveal,
                ft.OutlinedButton(
                    get_string("clear_filters"),
                    on_click=lambda _: self._clear_filters(),
                ),
            ],
        )
        container = self._build_no_results(hint, actions)
        self._empty_recovery_state = (container, hint, reveal)
        return container

    @staticmethod
    def _build_no_results(hint: ft.Text, actions: ft.Control) -> ft.Container:
        return ft.Container(
            padding=ft.Padding.symmetric(vertical=56, horizontal=24),
            alignment=ft.Alignment(0, 0),
            content=ft.Column(
                tight=True,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=12,
                controls=[hint, actions],
            ),
        )

    def _clear_filters(self) -> None:
        self.filter = "all"
        self.state.search_query = ""
        self.state.include_recovery_search = False
        self._search_seq = getattr(self, "_search_seq", 0) + 1
        if self.refs and self.refs.search_field is not None:
            self.refs.search_field.value = ""
        self._refresh_profiles()

    def _change_page(self, delta: int) -> None:
        self.state.current_page += delta
        self._refresh_profiles()

    def _set_subtitle(self, text: ft.Text) -> None:
        c, r = len(self.pm.profiles), self.bl.running_count()
        head = get_string("profiles_configured", count=c) + " · "
        text.value = None
        text.spans = (
            [
                ft.TextSpan(head),
                ft.TextSpan(str(r), ft.TextStyle(color=COLORS["live"], font_family=FONT_SEMIBOLD)),
                ft.TextSpan(" " + get_string("profiles_running_suffix")),
            ]
            if r
            else [ft.TextSpan(head + get_string("profiles_none_running"))]
        )

    def _update_stats(self) -> None:
        r = self.refs
        if r:
            cnt = self.bl.running_count()
            r.stats_text.value = get_string(
                "total_profiles",
                count=len(self.pm.profiles),
            )
            r.running_text.value = (
                get_string("browsers_running", count=cnt)
                if cnt
                else get_string("no_active_sessions")
            )

    def _apply_toast_style(self, level: str) -> None:
        is_dark = current_theme_mode() == "dark"
        if level == "error":
            bg = COLORS["error_tint"]
            border = COLORS["error_border"]
            fg = COLORS["error_ink"]
            icon = ft.Icons.ERROR_ROUNDED
            icon_color = COLORS["error"]
        elif level == "warning":
            bg = COLORS["warn_tint"]
            border = COLORS["warn_border"]
            fg = COLORS["warn_text"]
            icon = ft.Icons.WARNING_AMBER_ROUNDED
            icon_color = COLORS["warning"]
        elif level == "info":
            bg = COLORS["accent_soft"]
            border = COLORS["card_border"]
            fg = COLORS["text_main"]
            icon = ft.Icons.INFO_ROUNDED
            icon_color = COLORS["accent"]
        else:
            bg = COLORS["live_tint"]
            border = COLORS["live_border"]
            fg = COLORS["live_ink"]
            icon = ft.Icons.CHECK_CIRCLE_ROUNDED
            icon_color = COLORS["live"]

        banner = self._toast_banner
        banner.bgcolor = bg
        banner.border = ft.Border.all(1, border)
        banner.shadow = [
            ft.BoxShadow(
                blur_radius=12,
                spread_radius=0,
                color=ft.Colors.with_opacity(0.22 if is_dark else 0.14, icon_color),
                offset=ft.Offset(0, 3),
            )
        ]
        if hasattr(self, "_toast_icon"):
            self._toast_icon.name = icon
            self._toast_icon.color = icon_color
        if hasattr(self, "_toast_icon_wrap"):
            self._toast_icon_wrap.bgcolor = ft.Colors.with_opacity(
                0.16 if is_dark else 0.12, icon_color
            )
        if hasattr(self, "_toast_text"):
            self._toast_text.color = fg
        if hasattr(self, "_toast_dismiss_icon"):
            self._toast_dismiss_icon.color = fg

    async def _animate_toast_in(self, owner_page: ft.Page, seq: int) -> None:
        try:
            await asyncio.sleep(0.02)
            if (
                self.page is not owner_page
                or not _session_alive(owner_page)
                or seq != getattr(self, "_toast_seq", 0)
                or not self._toast_banner.visible
            ):
                return
            self._toast_banner.opacity = 1.0
            self._toast_banner.offset = ft.Offset(0, 0)
            self._toast_banner.scale = 1.0
            self._update_toast_only()
        finally:
            if getattr(self, "_toast_seq", 0) == seq:
                self._toast_anim_task = None

    def _set_toast_visible(self, visible: bool, *, animate_in: bool = False) -> None:
        if (
            visible
            and not animate_in
            and bool(self._toast_banner.visible)
            and (task := getattr(self, "_toast_anim_task", None)) is not None
            and not (callable(getattr(task, "done", None)) and task.done())
        ):
            if self.refs is not None:
                self.refs.content_subtitle.visible = False
            return
        if hasattr(self, "_toast_anim_task"):
            self._stop_toast_anim_task()
        self._toast_banner.visible = visible
        if self.refs is not None:
            self.refs.content_subtitle.visible = not visible
        if not visible:
            self._toast_banner.opacity = 0.0
            self._toast_banner.offset = ft.Offset(-0.03, 0)
            self._toast_banner.scale = 0.98
            return
        page = getattr(self, "page", None)
        if (
            animate_in
            and isinstance(page, ft.Page)
            and _session_alive(page)
            and callable(getattr(page, "run_task", None))
        ):
            seq = getattr(self, "_toast_seq", 0) + 1
            self._toast_seq = seq
            self._toast_banner.opacity = 0.0
            self._toast_banner.offset = ft.Offset(-0.04, 0)
            self._toast_banner.scale = 0.97
            with contextlib.suppress(Exception):
                self._toast_anim_task = page.run_task(self._animate_toast_in, page, seq)
            return
        self._toast_banner.opacity = 1.0
        self._toast_banner.offset = ft.Offset(0, 0)
        self._toast_banner.scale = 1.0

    def _dismiss_toast(self) -> None:
        self._toast_until = 0.0
        self._set_toast_visible(False)
        self._update_toast_only()

    def _display_toast(self) -> str:
        message = self._toast_message
        return localize_launch_error(message) if "LAUNCH_FAILED:" in message else message

    def _log(self, message: str, *, level: str | None = None) -> None:
        logger.info(message)
        if self.refs is not None:
            was_visible = bool(self._toast_banner.visible)
            resolved_level = (
                level
                if level in ("success", "error", "warning", "info")
                else _infer_toast_level(message)
            )
            self._toast_level = resolved_level
            self._toast_message = message
            visible_message = self._display_toast()
            self._toast_until = time.monotonic() + (5.0 if resolved_level == "error" else 3.5)
            self._toast_text.value = visible_message
            self._toast_text.tooltip = visible_message
            self._apply_toast_style(resolved_level)
            self._set_toast_visible(True, animate_in=not was_visible)
            for prefix in ("Updated:", "Đã cập nhật:", "Updated profile:", "Đã cập nhật hồ sơ:"):
                if message.startswith(prefix):
                    if "->" in message:
                        target = message.split("->")[-1].strip()
                    elif "→" in message:
                        target = message.split("→")[-1].strip()
                    else:
                        target = message[len(prefix) :].strip()
                    if target:
                        self._feedback_until[(target, "edit_profile")] = time.monotonic() + 2.0
        if self.state.add_log(message):
            self.state.schedule_refresh()

    def _flush_log(self) -> bool:
        text = self.state.flush_log()
        if text is not None and self.refs:
            lines = text.split("\n")
            sidebar_lines = lines[-6:]
            self.refs.log_text.value = "\n".join(sidebar_lines)
            self.refs.log_column.height = max(72, len(sidebar_lines) * 18 + 20)
            self.refs.log_column.visible = bool(sidebar_lines) and not self.state.log_collapsed
            return True
        return False

    def _safe_update(self) -> None:
        if not self.page:
            return
        try:
            with self.state._ui_update_lock:
                self.page.update()
        except Exception as e:
            logger.error("Error updating UI: %s", e)

    def _update_toast_only(self) -> None:
        if not self.page:
            return
        if (
            isinstance(self.page, ft.Page)
            and getattr(self._toast_banner, "_parent", None) is not None
        ):
            try:
                with self.state._ui_update_lock:
                    self._toast_banner.update()
                    if (
                        self.refs is not None
                        and getattr(self.refs.content_subtitle, "_parent", None) is not None
                    ):
                        self.refs.content_subtitle.update()
                return
            except Exception:
                pass
        self._safe_update()

    async def _ui_reconcile_loop(self, owner_page: ft.Page | None = None) -> None:
        while self.page and (
            owner_page is None or (self.page is owner_page and _session_alive(owner_page))
        ):
            try:
                now = time.monotonic()
                expired_keys = [k for k, until in self._feedback_until.items() if until <= now]
                for k in expired_keys:
                    del self._feedback_until[k]
                toast_expired = self._toast_banner.visible and now >= self._toast_until
                if toast_expired:
                    self._set_toast_visible(False)
                running_now = self.bl.running_profile_names()
                changed = running_now != self.state._last_running_snapshot
                if changed:
                    self.state._last_running_snapshot = running_now
                refresh_requested = self.state.consume_refresh()
                last_rel_tick = getattr(self, "_last_reltime_tick", now)
                reltime_due = now - last_rel_tick >= 60.0 and any(
                    (p.last_stopped_at is not None or p.last_launched_at is not None)
                    and p.name not in running_now
                    for p in self.pm.profiles.values()
                )
                if refresh_requested:
                    self._last_reltime_tick = now
                    if self._refresh_warming_dialog is not None:
                        self._refresh_warming_dialog()
                    self._refresh_profiles_and_extensions()
                elif changed or expired_keys or reltime_due:
                    if reltime_due:
                        self._last_reltime_tick = now
                    self._refresh_profiles()
                elif self._flush_log():
                    self._safe_update()
                elif toast_expired:
                    self._update_toast_only()
            except Exception as e:
                logger.error("Error in UI reconcile loop: %s", e)
            await asyncio.sleep(0.12)
