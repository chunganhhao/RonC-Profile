import os
import socket
from collections.abc import Callable

import flet as ft

from ...core.strings import get_string
from ..theme.colors import (
    COLORS,
    FONT_BOLD,
    FONT_DATA,
    FONT_MEDIUM,
    FONT_SEMIBOLD,
    current_theme_mode,
)
from ..theme.styles import OUTLINE_STYLE
from .profile_card import ProfileRow


def _host_ram_gb() -> int:
    try:
        if hasattr(os, "sysconf"):
            pages = os.sysconf("SC_PHYS_PAGES")
            page_size = os.sysconf("SC_PAGE_SIZE")
            if pages > 0 and page_size > 0:
                return max(1, round((pages * page_size) / (1024**3)))
    except Exception:
        pass
    return 16


def _host_summary() -> tuple[int, int, str]:
    cores = os.cpu_count() or 8
    ram = _host_ram_gb()
    try:
        host = socket.gethostname() or "localhost"
    except Exception:
        host = "localhost"
    return ram, cores, host


_RAM_GB, _CPU_CORES, _HOSTNAME = _host_summary()


def _toolbar_btn(
    label: str,
    icon: str,
    on_click: Callable | None,
) -> ft.OutlinedButton:
    return ft.OutlinedButton(
        label,
        icon=icon,
        height=34,
        style=OUTLINE_STYLE,
        on_click=on_click,
    )


def build_content_area(
    subtitle: ft.Text,
    profile_list: ft.Column | ft.ListView,
    prev_btn: ft.IconButton,
    next_btn: ft.IconButton,
    page_label: ft.Text,
    search_field: ft.Control | None = None,
    header_slot: ft.Container | None = None,
    on_open_warming: Callable | None = None,
    on_open_proxy_pool: Callable | None = None,
    on_open_totp_vault: Callable | None = None,
    on_import: Callable | None = None,
    on_export: Callable | None = None,
    on_refresh: Callable | None = None,
    on_toggle_theme: Callable[[str], None] | None = None,
    on_open_appearance: Callable | None = None,
    toast_banner: ft.Control | None = None,
    total_count_text: ft.Text | None = None,
    footer_proxy_text: ft.Text | None = None,
    footer_warming_text: ft.Text | None = None,
    first_btn: ft.IconButton | None = None,
    last_btn: ft.IconButton | None = None,
    page_size_dropdown: ft.Dropdown | None = None,
    running_filter_btn: ft.Control | None = None,
    initial_table_width: float | None = None,
    on_table_resize: Callable[[float], None] | None = None,
    search_hint_banner: ft.Control | None = None,
) -> ft.Container:
    """Main workspace: Top header, Action toolbar, Data table, Pagination & Status bar."""
    is_dark = current_theme_mode() == "dark"
    # Rows switch to labelled cards below the ledger breakpoint.
    table = ft.Container(
        key="profiles_table_container",
        width=initial_table_width or 1,
        content=ft.Column(
            spacing=0,
            expand=True,
            controls=[
                *([] if header_slot is None else [header_slot]),
                profile_list,
            ],
        ),
    )

    def resize_table(event: ft.LayoutSizeChangeEvent) -> None:
        ft.context.disable_auto_update()
        width = max(1, event.width - 2)
        if on_table_resize is not None:
            on_table_resize(width)
        if table.width != width:
            dirty_rows: list[ProfileRow] = []
            if (
                header_slot is not None
                and isinstance(header_slot.content, ProfileRow)
                and header_slot.content.set_layout_width(width, header=True)
            ):
                dirty_rows.append(header_slot.content)
            for row in profile_list.controls:
                if isinstance(row, ProfileRow) and row.set_layout_width(width):
                    dirty_rows.append(row)
            table.width = width
            try:
                table.update()
            finally:
                for row in dirty_rows:
                    row.mark_layout_clean()

    sheet = ft.Container(
        key="profiles_sheet_container",
        expand=True,
        bgcolor=COLORS["card_bg"],
        border=ft.Border.all(1, COLORS["card_border"]),
        border_radius=10,
        clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
        size_change_interval=80,
        on_size_change=resize_table,
        content=ft.Row(
            key="profiles_horizontal_scroll_row",
            spacing=0,
            expand=True,
            scroll=ft.ScrollMode.AUTO,
            vertical_alignment=ft.CrossAxisAlignment.STRETCH,
            controls=[table],
        ),
    )

    toolbar_left: list[ft.Control] = []
    if on_open_warming is not None:
        toolbar_left.append(
            _toolbar_btn(
                get_string("toolbar_warming"),
                ft.Icons.AUTO_MODE_OUTLINED,
                on_open_warming,
            )
        )
    if on_open_proxy_pool is not None:
        toolbar_left.append(
            _toolbar_btn(
                get_string("toolbar_proxy_pool"),
                ft.Icons.WIFI_FIND_OUTLINED,
                on_open_proxy_pool,
            )
        )
    if on_open_totp_vault is not None:
        toolbar_left.append(
            _toolbar_btn(
                get_string("toolbar_totp_vault"),
                ft.Icons.VERIFIED_USER_OUTLINED,
                on_open_totp_vault,
            )
        )
    if on_export is not None:
        toolbar_left.append(
            _toolbar_btn(
                get_string("export"),
                ft.Icons.FILE_UPLOAD_OUTLINED,
                on_export,
            )
        )
    if on_import is not None:
        toolbar_left.append(
            _toolbar_btn(
                get_string("import"),
                ft.Icons.FILE_DOWNLOAD_OUTLINED,
                on_import,
            )
        )
    if running_filter_btn is not None:
        toolbar_left.append(running_filter_btn)

    toolbar_right: list[ft.Control] = []
    if search_field is not None:
        toolbar_right.append(search_field)

    top_right_controls: list[ft.Control] = []
    if on_refresh is not None:
        top_right_controls.append(
            ft.Container(
                key="header_refresh_btn",
                width=36,
                height=36,
                border_radius=9,
                bgcolor=COLORS["paper_sunk"],
                border=ft.Border.all(1, COLORS["card_border"]),
                alignment=ft.Alignment(0, 0),
                ink=True,
                tooltip=get_string("toolbar_sync"),
                on_click=on_refresh,
                content=ft.Icon(
                    ft.Icons.SYNC_ROUNDED,
                    size=18,
                    color=COLORS["text_main"],
                ),
            )
        )
    if on_open_appearance is not None or on_toggle_theme is not None:
        next_mode = "light" if is_dark else "dark"
        prefs_handler = (
            on_open_appearance
            if on_open_appearance is not None
            else (lambda _: on_toggle_theme(next_mode) if on_toggle_theme else None)
        )
        top_right_controls.append(
            ft.Container(
                key="open_appearance_btn",
                width=38,
                height=36,
                border_radius=9,
                bgcolor=COLORS["paper_sunk"],
                border=ft.Border.all(1, COLORS["card_border"]),
                alignment=ft.Alignment(0, 0),
                ink=True,
                tooltip=get_string("prefs_tooltip"),
                on_click=prefs_handler,
                content=ft.Icon(
                    ft.Icons.TUNE_ROUNDED,
                    size=18,
                    color=COLORS["text_main"],
                ),
            )
        )

    def _status_sep() -> ft.Container:
        return ft.Container(width=1, height=13, bgcolor=COLORS["card_border"])

    status_bar = ft.Container(
        padding=ft.Padding.symmetric(horizontal=18, vertical=7),
        bgcolor=COLORS["status_bar_bg"],
        border=ft.Border.only(top=ft.BorderSide(1, COLORS["card_border"])),
        content=ft.Row(
            spacing=14,
            run_spacing=6,
            wrap=True,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            controls=[
                ft.Row(
                    spacing=6,
                    tight=True,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        ft.Container(
                            width=7,
                            height=7,
                            border_radius=4,
                            bgcolor=COLORS["live"],
                        ),
                        ft.Text(
                            get_string("footer_connection_ok"),
                            size=11.5,
                            font_family=FONT_MEDIUM,
                            color=COLORS["live_ink"],
                        ),
                    ],
                ),
                _status_sep(),
                ft.Text(
                    get_string("footer_ram", gb=_RAM_GB),
                    size=11.5,
                    font_family=FONT_DATA,
                    color=COLORS["text_sub"],
                ),
                _status_sep(),
                ft.Text(
                    get_string("footer_cpu", cores=_CPU_CORES),
                    size=11.5,
                    font_family=FONT_DATA,
                    color=COLORS["text_sub"],
                ),
                _status_sep(),
                ft.Text(
                    get_string("footer_device", host=_HOSTNAME),
                    size=11.5,
                    font_family=FONT_DATA,
                    color=COLORS["text_sub"],
                ),
                *([_status_sep(), footer_proxy_text] if footer_proxy_text is not None else []),
                *([_status_sep(), footer_warming_text] if footer_warming_text is not None else []),
                ft.Text(
                    get_string("footer_version"),
                    size=11.5,
                    font_family=FONT_DATA,
                    color=COLORS["text_dim"],
                ),
            ],
        ),
    )

    header_status = ft.Stack(
        expand=True,
        height=36,
        alignment=ft.Alignment.CENTER_LEFT,
        clip_behavior=ft.ClipBehavior.NONE,
        controls=[
            subtitle,
            *(
                [
                    ft.Container(
                        left=0,
                        right=0,
                        alignment=ft.Alignment.CENTER_LEFT,
                        content=toast_banner,
                    )
                ]
                if toast_banner is not None
                else []
            ),
        ],
    )
    main_body = ft.Container(
        expand=True,
        padding=ft.Padding.only(left=24, right=24, top=18, bottom=10),
        content=ft.Column(
            spacing=0,
            expand=True,
            controls=[
                ft.Row(
                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        ft.Row(
                            expand=True,
                            spacing=12,
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                            controls=[
                                ft.Text(
                                    get_string("your_profiles"),
                                    size=22,
                                    font_family=FONT_BOLD,
                                    color=COLORS["text_main"],
                                ),
                                header_status,
                            ],
                        ),
                        ft.Row(spacing=8, controls=top_right_controls),
                    ],
                ),
                ft.Container(height=12),
                ft.Row(
                    key="profiles_toolbar",
                    wrap=True,
                    run_spacing=8,
                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        *toolbar_left,
                        *toolbar_right,
                    ],
                ),
                ft.Container(height=10),
                *([search_hint_banner] if search_hint_banner is not None else []),
                sheet,
                ft.Container(height=8),
                ft.Row(
                    wrap=True,
                    run_spacing=8,
                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        ft.Container(
                            padding=ft.Padding.symmetric(horizontal=10, vertical=4),
                            border_radius=6,
                            bgcolor=COLORS["paper_sunk"],
                            border=ft.Border.all(1, COLORS["card_border"]),
                            content=total_count_text
                            or ft.Text(
                                get_string("footer_total", count=0),
                                size=12,
                                font_family=FONT_SEMIBOLD,
                                color=COLORS["text_main"],
                            ),
                        ),
                        ft.Row(
                            spacing=6,
                            tight=True,
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                            controls=[
                                *(
                                    [
                                        page_size_dropdown,
                                        ft.Text(
                                            get_string("rows_per_page_label"),
                                            size=12,
                                            font_family=FONT_MEDIUM,
                                            color=COLORS["text_sub"],
                                        ),
                                        ft.Container(width=4),
                                    ]
                                    if page_size_dropdown is not None
                                    else []
                                ),
                                ft.Container(
                                    key="pagination_bar",
                                    padding=ft.Padding.symmetric(horizontal=6, vertical=2),
                                    border_radius=8,
                                    bgcolor=COLORS["paper_sunk"],
                                    border=ft.Border.all(1, COLORS["card_border"]),
                                    content=ft.Row(
                                        spacing=2,
                                        tight=True,
                                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                                        controls=[
                                            *([first_btn] if first_btn is not None else []),
                                            prev_btn,
                                            ft.Container(
                                                padding=ft.Padding.symmetric(horizontal=8),
                                                content=page_label,
                                            ),
                                            next_btn,
                                            *([last_btn] if last_btn is not None else []),
                                        ],
                                    ),
                                ),
                            ],
                        ),
                    ],
                ),
            ],
        ),
    )

    return ft.Container(
        expand=True,
        bgcolor=COLORS["bg"],
        content=ft.Column(
            spacing=0,
            expand=True,
            controls=[
                main_body,
                status_bar,
            ],
        ),
    )
