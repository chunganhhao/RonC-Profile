"""Small editors: draft locally; commit only the chosen field on confirmation."""

import contextlib
import threading
from collections.abc import Callable
from typing import Any

import flet as ft

from ...core.strings import get_string
from ...models.profile import (
    DEFAULT_GROUPS,
    Profile,
    extract_backup_code_tokens,
    normalize_backup_codes,
)
from ...utils.proxy_parser import normalize_proxy
from ...utils.validation import (
    validate_locale,
    validate_profile_name,
    validate_proxy_format,
    validate_timezone,
)
from ..theme.colors import COLORS, FONT_DATA, FONT_SEMIBOLD
from ..theme.styles import ACCENT_STYLE, DLG_FIELD_KWARGS, OUTLINE_STYLE
from .modal import show_profile_editor
from .responsive import bind_responsive_dialog

FIELD_LABELS = {
    "display_order": "col_id",
    "name": "col_profile",
    "tags": "col_group",
    "proxy": "col_proxy",
    "recovery_email": "recovery_email_label",
    "backup_codes": "backup_codes_label",
    "notes": "notes_label",
}


def open_profile_field_dialog(
    page: ft.Page,
    profile: Profile,
    field: str,
    on_save: Callable[[object], str | None],
    *,
    row_index: int = 1,
    known_tags: list[str] | None = None,
    on_copy_code: Callable[[str], None] | None = None,
    proxy_service: Any = None,
    proxy_pool: Any = None,
    profile_manager: Any = None,
) -> None:
    if field not in FIELD_LABELS:
        raise ValueError("Unsupported profile field")
    label = get_string(FIELD_LABELS[field])
    tags = list(profile.tags or ([profile.group] if profile.group else []))
    if field == "display_order":
        value: object = profile.display_order or row_index
    elif field == "recovery_email":
        value = profile.effective_recovery_email
    elif field == "backup_codes":
        value = profile.backup_codes or ""
    elif field == "notes":
        value = profile.effective_notes
    else:
        value = getattr(profile, field)
    initial_backup_codes = (
        normalize_backup_codes(profile.backup_codes) if field == "backup_codes" else ""
    )
    is_multi = field in ("notes", "backup_codes")
    entry = ft.TextField(
        label=label,
        value="" if field == "tags" else str(value or ""),
        hint_text=(
            get_string("backup_codes_placeholder")
            if field == "backup_codes"
            else (get_string("proxy_format_hint") if field == "proxy" else None)
        ),
        autofocus=True,
        multiline=is_multi,
        min_lines=6 if field == "backup_codes" else (3 if field == "notes" else 1),
        max_lines=10 if field == "backup_codes" else (5 if field == "notes" else 1),
        text_style=ft.TextStyle(font_family=FONT_DATA, size=12.5)
        if field == "backup_codes"
        else None,
        **DLG_FIELD_KWARGS,
    )
    initial_proxy = (profile.proxy or "").strip() if field == "proxy" else ""
    initial_tz = (profile.timezone or "").strip() if field == "proxy" else ""
    initial_loc = (profile.locale or "").strip() if field == "proxy" else ""
    timezone_field = (
        ft.TextField(
            key="field_proxy_timezone",
            label=get_string("timezone_optional"),
            value=initial_tz,
            hint_text=get_string("timezone_hint"),
            **DLG_FIELD_KWARGS,
        )
        if field == "proxy"
        else None
    )
    locale_field = (
        ft.TextField(
            key="field_proxy_locale",
            label=get_string("locale_optional"),
            value=initial_loc,
            hint_text=get_string("locale_hint"),
            **DLG_FIELD_KWARGS,
        )
        if field == "proxy"
        else None
    )
    error = ft.Text("", color=COLORS["error"], size=12, visible=False)
    chips = ft.Row(wrap=True, spacing=6, run_spacing=6)

    def report(message: str) -> None:
        error.value, error.visible = message, True
        page.update()

    def remove(tag: str) -> None:
        tags.remove(tag)
        render_tags()
        page.update()

    def render_tags() -> None:
        chips.controls = [
            ft.Container(
                bgcolor=COLORS["accent_soft"],
                border_radius=6,
                padding=ft.Padding.only(left=10, right=2),
                content=ft.Row(
                    tight=True,
                    spacing=4,
                    controls=[
                        ft.Container(
                            max_width=350,
                            content=ft.Text(
                                tag,
                                color=COLORS["text_main"],
                                size=13,
                                no_wrap=True,
                                overflow=ft.TextOverflow.ELLIPSIS,
                                tooltip=tag,
                            ),
                        ),
                        ft.IconButton(
                            icon=ft.Icons.CLOSE,
                            icon_size=14,
                            width=28,
                            height=32,
                            tooltip=get_string("remove_tag", tag=tag),
                            on_click=lambda _, t=tag: remove(t),
                        ),
                    ],
                ),
            )
            for tag in tags
        ]

    def add(tag: str) -> bool:
        tag = tag.strip()
        if not tag:
            return True
        if len(tag) > 64 or (tag not in tags and len(tags) >= 20):
            report(get_string("tag_limit"))
            return False
        if tag not in tags:
            tags.append(tag)
        entry.value = ""
        render_tags()
        page.update()
        return True

    def submit(_: object = None) -> None:
        draft: object = (entry.value or "").strip()
        if field == "tags":
            if not add(str(draft)):
                return
            draft = list(tags)
        elif field == "display_order":
            if (
                not str(draft).isascii()
                or not str(draft).isdigit()
                or not 1 <= int(str(draft)) <= 1_000_000
            ):
                report(get_string("order_invalid"))
                return
            draft = int(str(draft))
            if draft == value:
                cancel()
                return
        elif field == "name":
            valid, message = validate_profile_name(
                str(draft), allow_reserved=(str(draft) == str(value))
            )
            if not valid:
                report(message)
                return
        elif field == "proxy":
            assert timezone_field is not None and locale_field is not None
            draft_proxy = str(draft)
            draft_tz = (timezone_field.value or "").strip()
            draft_loc = (locale_field.value or "").strip()
            for validate, val in (
                (validate_proxy_format, draft_proxy),
                (validate_timezone, draft_tz),
                (validate_locale, draft_loc),
            ):
                valid, message = validate(val)
                if not valid:
                    report(message)
                    return
            proxy_changed = draft_proxy != initial_proxy
            tz_changed = draft_tz != initial_tz
            loc_changed = draft_loc != initial_loc
            if not (proxy_changed or tz_changed or loc_changed):
                cancel()
                return
            if tz_changed or loc_changed:
                delta: dict[str, str] = {}
                if proxy_changed:
                    delta["proxy"] = draft_proxy
                if tz_changed:
                    delta["timezone"] = draft_tz
                if loc_changed:
                    delta["locale"] = draft_loc
                draft = delta
            else:
                draft = draft_proxy
        elif field == "backup_codes":
            try:
                draft = normalize_backup_codes(entry.value or "")
            except ValueError as exc:
                report(str(exc))
                return
            if draft == initial_backup_codes:
                cancel()
                return
        message = on_save(draft)
        if message:
            report(message)
            return
        cancel()

    invalidate_proxy_checks: Callable[..., None] | None = None

    def cancel(_: ft.ControlEvent | None = None) -> None:
        if invalidate_proxy_checks is not None:
            invalidate_proxy_checks(mark_closed=True, update_ui=False)
        if close is not None:
            close(None)

    entry.on_submit = (lambda _: add(entry.value or "")) if field == "tags" else submit
    if timezone_field is not None:
        timezone_field.on_submit = submit
    if locale_field is not None:
        locale_field.on_submit = submit
    controls: list[ft.Control] = []
    field_box = ft.Container(entry, padding=ft.Padding.only(top=8), expand=field == "tags")
    if field == "tags":
        render_tags()
        controls.extend(
            [
                chips,
                ft.Row(
                    [
                        field_box,
                        ft.IconButton(
                            icon=ft.Icons.ADD,
                            tooltip=get_string("add_tag"),
                            on_click=lambda _: add(entry.value or ""),
                        ),
                    ]
                ),
                ft.Row(
                    wrap=True,
                    controls=[
                        ft.TextButton(
                            tag,
                            on_click=lambda _, t=tag: add(t),
                        )
                        for tag in dict.fromkeys([*(known_tags or []), *DEFAULT_GROUPS])
                    ],
                ),
            ]
        )
    else:
        controls.append(field_box)
        if field == "proxy":
            assert timezone_field is not None and locale_field is not None
            from .profile import _do_ip_check, _format_pool_option, _sorted_pool_entries

            proxy_status = ft.Text("", size=12, color=COLORS["text_sub"], visible=False)
            geo_result = ft.Column(spacing=5, tight=True, visible=False)
            proxy_gen = {"v": 0, "closed": False}
            proxy_ui_lock = threading.RLock()
            _proxy_token = lambda: (proxy_gen["v"], proxy_gen["closed"])  # noqa: E731
            ip_btn: ft.OutlinedButton | None = None
            pool_dropdown: ft.Dropdown | None = None

            def _invalidate_proxy_checks(
                *, clear_status: bool = False, mark_closed: bool = False, update_ui: bool = True
            ) -> None:
                with proxy_ui_lock:
                    proxy_gen["v"] += 1
                    if mark_closed:
                        proxy_gen["closed"] = True
                    geo_result.controls = []
                    geo_result.visible = False
                    if clear_status:
                        proxy_status.value = ""
                        proxy_status.visible = False
                    if ip_btn is not None:
                        ip_btn.content = ft.Text(get_string("check_proxy_ip"))
                        ip_btn.disabled = False
                    if update_ui and not mark_closed:
                        with contextlib.suppress(Exception):
                            page.update()

            invalidate_proxy_checks = _invalidate_proxy_checks

            pool_entries, pool_counts = _sorted_pool_entries(proxy_pool, profile_manager)
            initial_norm = normalize_proxy(initial_proxy) if initial_proxy else ""
            matched_pool_id = next(
                (e.id for e in pool_entries if e.proxy == initial_norm),
                None,
            )

            def _on_proxy_change(_: object = None) -> None:
                live_entries, _ = (
                    _sorted_pool_entries(proxy_pool, profile_manager)
                    if pool_dropdown is not None
                    else ([], {})
                )
                with proxy_ui_lock:
                    error.visible = False
                    if pool_dropdown is not None:
                        typed = normalize_proxy((entry.value or "").strip())
                        matched = next((e.id for e in live_entries if e.proxy == typed), None)
                        pool_dropdown.value = matched
                    _invalidate_proxy_checks(clear_status=True, update_ui=True)

            entry.on_change = _on_proxy_change

            if pool_entries:

                def _on_pool_select(ev: ft.ControlEvent) -> None:
                    sel_id = getattr(ev.control, "value", None) or getattr(ev, "data", None)
                    live_entries, _ = _sorted_pool_entries(proxy_pool, profile_manager)
                    chosen = next((e for e in live_entries if e.id == sel_id), None)
                    if chosen is None:
                        return
                    with proxy_ui_lock:
                        _invalidate_proxy_checks(clear_status=False, update_ui=False)
                        entry.value = chosen.proxy
                        proxy_status.value = get_string("picked_pool_proxy", masked=chosen.masked)
                        proxy_status.color = COLORS["success"]
                        proxy_status.visible = True
                        error.visible = False
                        with contextlib.suppress(Exception):
                            page.update()

                pool_dropdown = ft.Dropdown(
                    key="field_proxy_pool_dropdown",
                    label=get_string("nav_proxy_pool"),
                    value=matched_pool_id,
                    bgcolor=COLORS["input_bg"],
                    color=COLORS["text_main"],
                    border_color=COLORS["rule_strong"],
                    focused_border_color=COLORS["accent"],
                    label_style=ft.TextStyle(color=COLORS["text_sub"]),
                    border_radius=8,
                    text_size=13,
                    options=[
                        ft.dropdown.Option(e.id, _format_pool_option(e, pool_counts.get(e.id, 0)))
                        for e in pool_entries
                    ],
                    on_select=_on_pool_select,
                )
                controls.append(pool_dropdown)

            action_buttons: list[ft.Control] = []
            ip_btn = ft.OutlinedButton(
                get_string("check_proxy_ip"),
                key="field_check_ip_btn",
                icon=ft.Icons.WIFI_FIND,
                height=34,
                style=OUTLINE_STYLE,
            )
            ip_btn.on_click = lambda _: _do_ip_check(
                page,
                entry,
                timezone_field,
                locale_field,
                geo_result,
                ip_btn,
                get_generation=_proxy_token,
                publish_lock=proxy_ui_lock,
            )
            action_buttons.append(ip_btn)

            pool_idx_state = {"idx": 0}

            def _on_pick_from_pool(_: object = None) -> None:
                live_entries, _ = _sorted_pool_entries(proxy_pool, profile_manager)
                candidates = [e for e in live_entries if e.status != "dead"] or live_entries
                if not candidates:
                    with proxy_ui_lock:
                        proxy_status.value = get_string("proxy_pool_empty_hint")
                        proxy_status.color = COLORS["warning"]
                        proxy_status.visible = True
                        with contextlib.suppress(Exception):
                            page.update()
                    return
                if (
                    pool_idx_state["idx"] == 0
                    and profile_manager is not None
                    and hasattr(proxy_pool, "pick_least_used")
                ):
                    chosen = proxy_pool.pick_least_used(profile_manager) or candidates[0]
                else:
                    chosen = candidates[pool_idx_state["idx"] % len(candidates)]
                pool_idx_state["idx"] += 1
                with proxy_ui_lock:
                    _invalidate_proxy_checks(clear_status=False, update_ui=False)
                    entry.value = chosen.proxy
                    if pool_dropdown is not None and any(
                        o.key == chosen.id for o in pool_dropdown.options
                    ):
                        pool_dropdown.value = chosen.id
                    proxy_status.value = get_string("picked_pool_proxy", masked=chosen.masked)
                    proxy_status.color = COLORS["success"]
                    proxy_status.visible = True
                    error.visible = False
                    with contextlib.suppress(Exception):
                        page.update()

            pick_pool_btn = ft.OutlinedButton(
                get_string("pick_pool_proxy_btn"),
                key="field_pick_pool_proxy_btn",
                icon=ft.Icons.STORAGE_OUTLINED,
                height=34,
                style=OUTLINE_STYLE,
                on_click=_on_pick_from_pool,
            )
            action_buttons.append(pick_pool_btn)
            controls.extend(
                [
                    ft.Row(spacing=8, run_spacing=8, wrap=True, controls=action_buttons),
                    proxy_status,
                    ft.Row(
                        spacing=10,
                        controls=[
                            ft.Container(timezone_field, expand=1),
                            ft.Container(locale_field, expand=1),
                        ],
                    ),
                    geo_result,
                ]
            )
        if field == "backup_codes":
            code_chips = ft.Row(wrap=True, spacing=6, run_spacing=6)

            def render_backup_chips(_: object = None) -> None:
                raw_text = (entry.value or "").strip()
                tokens = extract_backup_code_tokens(raw_text)
                chip_items: list[ft.Control] = [
                    ft.OutlinedButton(
                        f"{idx}. {tok}",
                        key=f"backup_code_chip_{idx}",
                        height=30,
                        style=OUTLINE_STYLE,
                        on_click=lambda _, code=tok: on_copy_code(code) if on_copy_code else None,
                    )
                    for idx, tok in enumerate(tokens, 1)
                ]
                if raw_text:
                    chip_items.append(
                        ft.OutlinedButton(
                            get_string("copy_backup_codes"),
                            key="copy_all_backup_codes_btn",
                            icon=ft.Icons.CONTENT_COPY_OUTLINED,
                            height=30,
                            style=OUTLINE_STYLE,
                            on_click=lambda _: on_copy_code(raw_text) if on_copy_code else None,
                        )
                    )
                code_chips.controls = chip_items

            def on_bkp_change(_: object = None) -> None:
                render_backup_chips()
                page.update()

            entry.on_change = on_bkp_change
            render_backup_chips()
            controls.append(code_chips)
    hint = {
        "name": "field_name_hint",
        "proxy": "field_proxy_hint",
        "display_order": "field_order_hint",
        "tags": "field_tags_hint",
        "recovery_email": "recovery_email_hint",
        "backup_codes": "backup_codes_hint",
        "notes": "field_notes_hint",
    }[field]
    controls.extend([ft.Text(get_string(hint), size=12, color=COLORS["text_sub"]), error])
    base_w = 540 if field == "proxy" else 480
    base_h = (
        340
        if field in ("backup_codes", "proxy")
        else 300
        if field == "tags"
        else 230
        if field == "notes"
        else 180
    )
    max_h = 560 if field == "proxy" else 420
    body_container = ft.Container(
        width=base_w,
        height=base_h,
        content=ft.Column(
            controls,
            tight=True,
            spacing=14,
            scroll=ft.ScrollMode.AUTO,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        ),
    )
    dlg = ft.AlertDialog(
        modal=True,
        bgcolor=COLORS["card_bg"],
        shape=ft.RoundedRectangleBorder(radius=12),
        title=ft.Text(get_string("edit_field", field=label), size=19, font_family=FONT_SEMIBOLD),
        content=body_container,
        on_dismiss=(
            (lambda _: invalidate_proxy_checks(mark_closed=True, update_ui=False))
            if invalidate_proxy_checks is not None
            else None
        ),
        actions=[
            ft.TextButton(get_string("cancel"), on_click=cancel),
            ft.Button(get_string("save_changes"), style=ACCENT_STYLE, on_click=submit),
        ],
    )

    def prepare_dialog() -> None:
        bind_responsive_dialog(
            page,
            dlg,
            body_container,
            base_width=base_w,
            base_height=base_h,
            width_ratio=0.58,
            height_ratio=0.56 if field == "proxy" else 0.50,
            min_width=360,
            max_width=640,
            min_height=base_h,
            max_height=max_h,
        )

    close = show_profile_editor(page, dlg, prepare_dialog)
