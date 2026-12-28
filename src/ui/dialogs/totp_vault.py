"""Flet Desktop dialog for the built-in 2FA Authenticator Vault."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import flet as ft

from ...core.strings import get_string
from ...services.totp.vault import (
    VaultCorruptionError,
    VaultLockedError,
    VaultPairingError,
    VaultPassphraseError,
)
from ...services.vault.crypto import (
    TOTP_BACKUP_MAX_WIRE_BYTES,
    VaultConflictError,
    VaultThrottleError,
)
from ...utils.qr_decode import (
    MAX_QR_IMAGE_BYTES,
    QRDecodeError,
    decode_qr_from_clipboard_macos,
    decode_qr_image_bytes,
)
from ...utils.totp import (
    OTP_ALGORITHMS,
    format_otp_code,
    generate_otp,
    parse_otpauth_uri,
)
from ..theme.colors import COLORS, FONT_BOLD, FONT_DATA, FONT_MEDIUM, FONT_SEMIBOLD
from ..theme.styles import (
    ACCENT_STYLE,
    DANGER_ICON_STYLE,
    DLG_FIELD_KWARGS,
    ICON_STYLE,
    OUTLINE_STYLE,
    field_border,
)
from .modal import show_modal_dialog
from .profile import _schedule_on_ui
from .responsive import bind_responsive_dialog

if TYPE_CHECKING:
    from ...interfaces.protocols import IBrowserLauncher, IProfileManager
    from ...services.totp.vault import TotpVaultService

_DATA_STYLE = ft.TextStyle(font_family=FONT_DATA, size=12.5)
_CODE_SIZE = 20


def _field_label(text: str) -> ft.Text:
    return ft.Text(text, size=12, font_family=FONT_SEMIBOLD, color=COLORS["text_sub"])


def open_totp_vault_dialog(
    page: ft.Page,
    vault: TotpVaultService,
    pm: IProfileManager,
    bl: IBrowserLauncher,
    *,
    file_picker: ft.FilePicker | None = None,
    clipboard: ft.Clipboard | None = None,
    log_fn: Callable[[str], None] | None = None,
    refresh_fn: Callable[[], None] | None = None,
) -> Callable[[], None]:
    """Open the 2FA Authenticator Vault modal with Codes, Add/Import, and Security tabs."""
    log = log_fn or (lambda _: None)

    state: dict[str, Any] = {
        "active": True,
        "is_locked": False,
        "lock_epoch": 0,
        "tab": "codes",  # "codes" | "add" | "security"
        "scope": "all",  # "all" | "favorites" | "linked" | "standalone" | "group:<name>"
        "search": "",
        "edit_id": None,
        "edit_uri_touched": set(),
        "edit_orig_profile": "",
        "syncing_uri": False,
        "adv_open": False,
        "delete_confirm_id": None,
        "delete_confirm_version": None,
        "delete_confirm_state_token": None,
        "last_groups": [],
        "copied_id": None,
        "copied_code": None,
        "copied_until": 0.0,
        "autofill_pick_entry": None,  # (entry_id, issuer, running_profiles, linked_profile)
        "tick_task": None,
        "row_live": {},  # entry_id -> {code, rem, bar, otp_type, period, last_key}
    }
    row_live_lock = threading.Lock()

    def _safe_update(ctrl: ft.Control | None = None) -> None:
        if not state["active"]:
            return
        with contextlib.suppress(Exception):
            if (
                ctrl is not None
                and isinstance(page, ft.Page)
                and getattr(ctrl, "_parent", None) is not None
            ):
                ctrl.update()
            else:
                page.update()

    def _get_picker() -> ft.FilePicker | None:
        if file_picker is not None:
            return file_picker
        return next(
            (s for s in getattr(page, "services", None) or [] if isinstance(s, ft.FilePicker)),
            None,
        )

    def _get_clipboard() -> ft.Clipboard | None:
        if clipboard is not None:
            return clipboard
        return next(
            (s for s in getattr(page, "services", None) or [] if isinstance(s, ft.Clipboard)),
            None,
        )

    async def _copy_text(text: str) -> bool:
        cb = _get_clipboard()
        if cb is None:
            return False
        try:
            await cb.set(text)
            return True
        except Exception:
            return False

    def _notify_app() -> None:
        if refresh_fn is not None:
            with contextlib.suppress(Exception):
                refresh_fn()

    # --- Shared header & feedback ---
    subtitle_text = ft.Text("", size=12.5, color=COLORS["text_sub"])
    feedback_text = ft.Text("", size=12, color=COLORS["success"], visible=False)
    body_host = ft.Container(expand=True)
    header_actions_row = ft.Row(spacing=6, tight=True)
    tab_bar_row = ft.Row(spacing=16, tight=True)
    tab_bar_wrap = ft.Container(
        border=ft.Border.only(bottom=ft.BorderSide(1, COLORS["card_border"])),
        padding=ft.Padding.only(bottom=0),
        content=tab_bar_row,
    )

    def _show_feedback(msg: str, *, error: bool = False, persist_log: bool = True) -> None:
        if not state["active"] or state["is_locked"]:
            return
        feedback_text.value = msg
        feedback_text.color = COLORS["error"] if error else COLORS["success"]
        feedback_text.visible = bool(msg)
        if msg and persist_log:
            log(msg)
        _safe_update(feedback_text)

    def _clear_feedback() -> None:
        feedback_text.value = ""
        feedback_text.visible = False

    def _enter_locked_state() -> None:
        state["lock_epoch"] += 1
        state["is_locked"] = True
        with row_live_lock:
            state["row_live"] = {}
        state["autofill_pick_entry"] = None
        state["copied_id"] = None
        state["copied_code"] = None
        state["copied_until"] = 0.0
        state["delete_confirm_id"] = None
        state["delete_confirm_version"] = None
        state["delete_confirm_state_token"] = None
        codes_list.controls = []
        filters_row.controls = []
        autofill_picker_bar.visible = False
        autofill_picker_bar.content = None
        _reset_add_form()
        import_box.value = ""
        cur_pw_field.value = ""
        new_pw_field.value = ""
        confirm_pw_field.value = ""
        backup_pw_field.value = ""
        _clear_feedback()
        unlock_pw_field.value = ""
        unlock_err.value = ""
        unlock_err.visible = False

    # --- Lock screen controls ---
    unlock_pw_field = ft.TextField(
        password=True,
        can_reveal_password=True,
        hint_text=get_string("totp_password_label"),
        **DLG_FIELD_KWARGS,
    )
    unlock_err = ft.Text("", size=12, color=COLORS["error"], visible=False)

    def _do_unlock(_: object = None) -> None:
        pw = unlock_pw_field.value or ""
        if not pw:
            unlock_err.value = get_string("totp_unlock_failed")
            unlock_err.visible = True
            _safe_update(unlock_err)
            return
        try:
            vault.unlock(pw)
        except (VaultThrottleError, VaultPairingError, VaultConflictError) as exc:
            unlock_err.value = str(exc)
            unlock_err.visible = True
            _safe_update(unlock_err)
            return
        except (VaultPassphraseError, VaultCorruptionError, ValueError):
            unlock_err.value = get_string("totp_unlock_failed")
            unlock_err.visible = True
            _safe_update(unlock_err)
            return
        unlock_pw_field.value = ""
        unlock_err.visible = False
        state["is_locked"] = False
        state["tab"] = "codes"
        _clear_feedback()
        _notify_app()
        _render_shell(notify=True)

    unlock_pw_field.on_submit = _do_unlock

    def _build_locked_view() -> ft.Control:
        return ft.Container(
            expand=True,
            alignment=ft.Alignment(0, 0),
            padding=ft.Padding.all(24),
            content=ft.Container(
                width=420,
                padding=ft.Padding.all(24),
                border_radius=12,
                bgcolor=COLORS["paper_sunk"],
                border=ft.Border.all(1, COLORS["card_border"]),
                content=ft.Column(
                    tight=True,
                    spacing=12,
                    horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        ft.Container(
                            width=48,
                            height=48,
                            border_radius=12,
                            bgcolor=COLORS["accent_soft"],
                            alignment=ft.Alignment(0, 0),
                            content=ft.Icon(
                                ft.Icons.LOCK_OUTLINE_ROUNDED,
                                size=24,
                                color=COLORS["accent"],
                            ),
                        ),
                        ft.Text(
                            get_string("totp_locked_title"),
                            size=17,
                            font_family=FONT_BOLD,
                            color=COLORS["text_main"],
                        ),
                        ft.Text(
                            get_string("totp_locked_hint"),
                            size=12.5,
                            color=COLORS["text_sub"],
                            text_align=ft.TextAlign.CENTER,
                        ),
                        unlock_pw_field,
                        unlock_err,
                        ft.Button(
                            get_string("totp_unlock_btn"),
                            icon=ft.Icons.LOCK_OPEN_ROUNDED,
                            width=220,
                            height=38,
                            style=ACCENT_STYLE,
                            on_click=_do_unlock,
                        ),
                    ],
                ),
            ),
        )

    def _build_corrupted_view(error_msg: str) -> ft.Control:
        return ft.Container(
            expand=True,
            alignment=ft.Alignment(0, 0),
            padding=ft.Padding.all(24),
            content=ft.Container(
                width=480,
                padding=ft.Padding.all(24),
                border_radius=12,
                bgcolor=COLORS["paper_sunk"],
                border=ft.Border.all(1, COLORS["error"]),
                content=ft.Column(
                    tight=True,
                    spacing=10,
                    horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        ft.Icon(
                            ft.Icons.ERROR_OUTLINE_ROUNDED,
                            size=32,
                            color=COLORS["error"],
                        ),
                        ft.Text(
                            get_string("totp_corrupted_title"),
                            size=17,
                            font_family=FONT_BOLD,
                            color=COLORS["error"],
                        ),
                        ft.Text(
                            get_string("totp_corrupted_hint", error=error_msg),
                            size=12.5,
                            color=COLORS["text_sub"],
                            text_align=ft.TextAlign.CENTER,
                        ),
                    ],
                ),
            ),
        )

    # --- Tab 1: Codes ---
    search_field = ft.TextField(
        hint_text=get_string("totp_search_hint"),
        prefix_icon=ft.Icons.SEARCH,
        expand=True,
        dense=True,
        content_padding=ft.Padding.symmetric(horizontal=10, vertical=8),
        border=field_border(COLORS["rule_strong"], COLORS["accent"]),
        bgcolor=COLORS["input_bg"],
        text_size=13,
    )
    filters_row = ft.Row(spacing=6, wrap=True, run_spacing=6)
    autofill_picker_bar = ft.Container(visible=False)
    codes_list = ft.Column(spacing=6, scroll=ft.ScrollMode.AUTO, expand=True)

    def _on_search_change(_: object = None) -> None:
        state["search"] = (search_field.value or "").strip()
        _rebuild_codes_list(notify=True)

    search_field.on_change = _on_search_change

    def _do_sync_profiles(_: object = None) -> None:
        try:
            res = vault.import_from_profiles(pm)
        except VaultLockedError:
            _render_shell(notify=True)
            return
        except Exception as exc:
            _show_feedback(str(exc), error=True)
            return
        _show_feedback(
            get_string(
                "totp_synced_toast",
                imported=res["imported"],
                skipped=res["skipped"],
            )
        )
        _notify_app()
        _render_shell(notify=True)

    def _do_lock(_: object = None) -> None:
        try:
            vault.lock()
        except (ValueError, VaultCorruptionError) as exc:
            _show_feedback(str(exc), error=True)
            return
        _enter_locked_state()
        _notify_app()
        _render_shell(notify=True)

    def _run_autofill(entry_id: str, issuer: str, profile_name: str) -> None:
        epoch = state["lock_epoch"]

        def _worker() -> None:
            err_msg: str | None = None
            try:
                code, _rem = vault.get_entry_code(entry_id)
                bl.control(profile_name, "fill_otp", {"code": code, "submit": False})
            except Exception as exc:
                err_msg = get_string("totp_autofill_failed", error=str(exc))

            def _finish() -> None:
                if not state["active"] or state["is_locked"] or state["lock_epoch"] != epoch:
                    return
                if err_msg is not None:
                    _show_feedback(err_msg, error=True)
                    return
                state["autofill_pick_entry"] = None
                _show_feedback(
                    get_string("totp_autofill_done", issuer=issuer, profile=profile_name)
                )
                _rebuild_codes_list(notify=True)

            if not _schedule_on_ui(page, _finish):
                _finish()

        threading.Thread(target=_worker, daemon=True).start()

    def _trigger_autofill(item: dict[str, Any]) -> None:
        running = sorted(bl.running_profile_names())
        if not running:
            _show_feedback(get_string("totp_autofill_no_running"), error=True)
            return
        linked = (item.get("profile_name") or "").strip()
        if linked and linked in running:
            _run_autofill(item["id"], item["issuer"], linked)
            return
        if not linked and len(running) == 1:
            _run_autofill(item["id"], item["issuer"], running[0])
            return
        state["autofill_pick_entry"] = (item["id"], item["issuer"], running, linked)
        _rebuild_autofill_picker(notify=True)

    def _rebuild_autofill_picker(notify: bool = False) -> None:
        pick = state["autofill_pick_entry"]
        if not pick:
            autofill_picker_bar.visible = False
            autofill_picker_bar.content = None
            if notify:
                _safe_update(autofill_picker_bar)
            return
        eid, issuer, running = pick[0], pick[1], pick[2]
        linked = pick[3] if len(pick) > 3 else ""
        prompt = (
            get_string("totp_autofill_linked_stopped", linked=linked, issuer=issuer)
            if linked
            else f"{get_string('totp_autofill_choose_title')} ({issuer}):"
        )
        btns: list[ft.Control] = [
            ft.Text(
                prompt,
                size=12,
                font_family=FONT_SEMIBOLD,
                color=COLORS["text_main"],
            )
        ]
        for pname in running:
            btns.append(
                ft.OutlinedButton(
                    pname,
                    height=28,
                    style=OUTLINE_STYLE,
                    on_click=lambda _, e=eid, i=issuer, p=pname: _run_autofill(e, i, p),
                )
            )
        btns.append(
            ft.TextButton(
                get_string("cancel"),
                on_click=lambda _: (
                    state.__setitem__("autofill_pick_entry", None),
                    _rebuild_autofill_picker(notify=True),
                ),
            )
        )
        autofill_picker_bar.bgcolor = COLORS["accent_soft"]
        autofill_picker_bar.border = ft.Border.all(1, COLORS["accent"])
        autofill_picker_bar.border_radius = 8
        autofill_picker_bar.padding = ft.Padding.symmetric(horizontal=10, vertical=8)
        autofill_picker_bar.content = ft.Row(
            spacing=8,
            wrap=True,
            run_spacing=6,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            controls=btns,
        )
        autofill_picker_bar.visible = True
        if notify:
            _safe_update(autofill_picker_bar)

    def _filter_chip(scope_id: str, label: str) -> ft.Container:
        active = state["scope"] == scope_id
        return ft.Container(
            padding=ft.Padding.symmetric(horizontal=10, vertical=5),
            border_radius=7,
            bgcolor=COLORS["accent"] if active else COLORS["paper_sunk"],
            border=ft.Border.all(1, COLORS["accent"] if active else COLORS["card_border"]),
            ink=True,
            on_click=lambda _, s=scope_id: _select_scope(s),
            content=ft.Text(
                label,
                size=11.5,
                font_family=FONT_SEMIBOLD if active else FONT_MEDIUM,
                color=COLORS["primary_cta_fg"] if active else COLORS["text_sub"],
                no_wrap=True,
            ),
        )

    def _select_scope(scope_id: str) -> None:
        state["scope"] = scope_id
        _rebuild_codes_list(notify=True)

    def _current_filter_kwargs() -> dict[str, Any]:
        scope = state["scope"]
        kwargs: dict[str, Any] = {"query": state["search"] or None}
        if scope == "favorites":
            kwargs["favorites_only"] = True
        elif scope == "linked":
            kwargs["linked_only"] = True
        elif scope == "standalone":
            kwargs["standalone_only"] = True
        elif scope.startswith("group:"):
            kwargs["group"] = scope.split(":", 1)[1]
        return kwargs

    def _rebuild_codes_list(notify: bool = False) -> None:
        if not state["active"]:
            return
        try:
            st = vault.status()
            if st.get("corrupted") or st["locked"]:
                _render_shell(notify=notify)
                return
            groups = list(st.get("groups") or [])
            if (
                state["scope"].startswith("group:")
                and state["scope"].split(":", 1)[1] not in groups
            ):
                state["scope"] = "all"
            cur_state_tok = vault.paired_state_token()
            entries = vault.list_entries(**_current_filter_kwargs(), include_version=True)
        except (VaultLockedError, VaultCorruptionError):
            _render_shell(notify=notify)
            return

        state["last_groups"] = groups
        new_subtitle = get_string("totp_subtitle", count=st["entry_count"])
        subtitle_changed = subtitle_text.value != new_subtitle
        subtitle_text.value = new_subtitle

        if state["delete_confirm_id"] is not None:
            armed = next((e for e in entries if e["id"] == state["delete_confirm_id"]), None)
            if (
                armed is None
                or armed.get("row_version") != state["delete_confirm_version"]
                or state["delete_confirm_state_token"] != cur_state_tok
            ):
                state["delete_confirm_id"] = None
                state["delete_confirm_version"] = None
                state["delete_confirm_state_token"] = None

        running_set = bl.running_profile_names()
        chip_controls: list[ft.Control] = [
            _filter_chip("all", get_string("totp_scope_all")),
            _filter_chip("favorites", get_string("totp_scope_favorites")),
            _filter_chip("linked", get_string("totp_scope_linked")),
            _filter_chip("standalone", get_string("totp_scope_standalone")),
        ]
        for g in groups:
            chip_controls.append(_filter_chip(f"group:{g}", g))
        filters_row.controls = chip_controls

        _rebuild_autofill_picker(notify=False)
        row_live: dict[str, dict[str, Any]] = {}
        rows: list[ft.Control] = []

        if not entries:
            empty_msg = (
                get_string("totp_no_matches")
                if (state["search"] or state["scope"] != "all")
                else get_string("totp_empty_hint")
            )
            rows.append(
                ft.Container(
                    padding=ft.Padding.symmetric(vertical=48, horizontal=20),
                    alignment=ft.Alignment(0, 0),
                    content=ft.Text(empty_msg, size=13, color=COLORS["text_dim"]),
                )
            )
        else:
            now_mono = time.monotonic()
            for item in entries:
                eid = item["id"]
                badge = item["badge"]
                issuer = item["issuer"]
                account = item["account"]
                otp_type = item["otp_type"]
                period = int(item["period"] or 30)
                rem = item["remaining"]
                code_fmt = item["formatted_code"]
                is_fav = bool(item["favorite"])
                linked_prof = item.get("profile_name") or ""
                is_prof_live = bool(linked_prof and linked_prof in running_set)
                copied_active = (
                    state["copied_id"] == eid
                    and state["copied_code"] == item["code"]
                    and now_mono < state["copied_until"]
                )
                confirm_del = (
                    state["delete_confirm_id"] == eid
                    and state["delete_confirm_version"] == item.get("row_version")
                    and state["delete_confirm_state_token"] == cur_state_tok
                )

                meta_pills: list[ft.Control] = []
                if item.get("group"):
                    meta_pills.append(
                        ft.Container(
                            padding=ft.Padding.symmetric(horizontal=6, vertical=1),
                            border_radius=4,
                            bgcolor=COLORS["paper_sunk"],
                            border=ft.Border.all(1, COLORS["card_border"]),
                            content=ft.Text(
                                item["group"],
                                size=10.5,
                                color=COLORS["text_sub"],
                                no_wrap=True,
                            ),
                        )
                    )
                if linked_prof:
                    meta_pills.append(
                        ft.Container(
                            padding=ft.Padding.symmetric(horizontal=6, vertical=1),
                            border_radius=4,
                            bgcolor=COLORS["live_tint"] if is_prof_live else COLORS["paper_sunk"],
                            border=ft.Border.all(
                                1, COLORS["live_border"] if is_prof_live else COLORS["card_border"]
                            ),
                            content=ft.Row(
                                tight=True,
                                spacing=4,
                                controls=[
                                    ft.Container(
                                        width=6,
                                        height=6,
                                        border_radius=3,
                                        bgcolor=COLORS["live"]
                                        if is_prof_live
                                        else COLORS["text_dim"],
                                    ),
                                    ft.Text(
                                        linked_prof,
                                        size=10.5,
                                        font_family=FONT_DATA,
                                        color=COLORS["live_ink"]
                                        if is_prof_live
                                        else COLORS["text_sub"],
                                        no_wrap=True,
                                    ),
                                ],
                            ),
                        )
                    )
                else:
                    meta_pills.append(
                        ft.Text(
                            get_string("totp_standalone"),
                            size=10.5,
                            color=COLORS["text_dim"],
                        )
                    )
                if otp_type == "hotp" or item.get("algorithm") != "SHA1" or item.get("digits") != 6:
                    spec = (
                        f"HOTP #{item['counter']}"
                        if otp_type == "hotp"
                        else f"{item['algorithm']} · {item['digits']}d"
                    )
                    meta_pills.append(
                        ft.Text(spec, size=10.5, font_family=FONT_DATA, color=COLORS["text_dim"])
                    )

                urgent = rem is not None and rem <= 5
                code_ctrl = ft.Text(
                    code_fmt,
                    size=_CODE_SIZE,
                    font_family=FONT_DATA,
                    weight=ft.FontWeight.W_700,
                    color=COLORS["error"] if urgent else COLORS["text_main"],
                    no_wrap=True,
                )
                rem_ctrl = ft.Text(
                    get_string("totp_remaining_s", rem=rem) if rem is not None else "HOTP",
                    size=11,
                    font_family=FONT_DATA,
                    color=COLORS["error"] if urgent else COLORS["text_dim"],
                    no_wrap=True,
                )
                bar_ctrl = ft.ProgressBar(
                    value=(max(0.0, min(1.0, rem / period)) if rem is not None else 1.0),
                    width=88,
                    height=3,
                    color=COLORS["error"] if urgent else COLORS["accent"],
                    bgcolor=COLORS["paper_sunk"],
                    border_radius=2,
                )
                row_live[eid] = {
                    "code": code_ctrl,
                    "rem": rem_ctrl,
                    "bar": bar_ctrl,
                    "otp_type": otp_type,
                    "period": period,
                    "row_version": item.get("row_version"),
                    "last_key": (item["code"], rem),
                }

                def _make_copy(entry_item: dict[str, Any]):
                    async def _on_click(_: object = None) -> None:
                        epoch = state["lock_epoch"]
                        if not state["active"] or state["is_locked"]:
                            return
                        try:
                            live_code, _ = vault.get_entry_code(entry_item["id"])
                        except VaultLockedError:
                            _render_shell(notify=True)
                            return
                        except Exception as exc:
                            _show_feedback(str(exc), error=True)
                            return
                        ok = await _copy_text(live_code)
                        if (
                            not state["active"]
                            or state["is_locked"]
                            or state["lock_epoch"] != epoch
                        ):
                            return
                        if not ok:
                            if state["copied_id"] == entry_item["id"]:
                                state["copied_id"] = None
                                state["copied_code"] = None
                                state["copied_until"] = 0.0
                                _rebuild_codes_list(notify=True)
                            _show_feedback(
                                get_string("totp_copy_failed"),
                                error=True,
                                persist_log=False,
                            )
                            return
                        state["copied_id"] = entry_item["id"]
                        state["copied_code"] = live_code
                        state["copied_until"] = time.monotonic() + 2.0
                        _show_feedback(
                            get_string("totp_copied_toast", issuer=entry_item["issuer"]),
                            persist_log=False,
                        )
                        _rebuild_codes_list(notify=True)

                    return _on_click

                def _make_toggle_fav(entry_item: dict[str, Any]):
                    def _on_click(_: object = None) -> None:
                        try:
                            vault.update_entry(
                                entry_item["id"], favorite=not bool(entry_item["favorite"])
                            )
                        except VaultLockedError:
                            _render_shell(notify=True)
                            return
                        except Exception as exc:
                            _show_feedback(str(exc), error=True)
                            return
                        _rebuild_codes_list(notify=True)

                    return _on_click

                def _make_edit(entry_item: dict[str, Any]):
                    def _on_click(_: object = None) -> None:
                        _load_entry_for_edit(entry_item)

                    return _on_click

                def _make_delete(entry_item: dict[str, Any]):
                    rendered_state_tok = cur_state_tok

                    def _on_click(_: object = None) -> None:
                        item_ver = entry_item.get("row_version")
                        if (
                            state["delete_confirm_id"] != entry_item["id"]
                            or state["delete_confirm_version"] != item_ver
                            or state["delete_confirm_state_token"] != rendered_state_tok
                        ):
                            state["delete_confirm_id"] = entry_item["id"]
                            state["delete_confirm_version"] = item_ver
                            state["delete_confirm_state_token"] = rendered_state_tok
                            _rebuild_codes_list(notify=True)
                            return
                        state["delete_confirm_id"] = None
                        state["delete_confirm_version"] = None
                        state["delete_confirm_state_token"] = None
                        try:
                            deleted = vault.delete_entry(
                                entry_item["id"],
                                expected_version=item_ver,
                                expected_state_token=rendered_state_tok,
                            )
                        except VaultLockedError:
                            _render_shell(notify=True)
                            if not state["is_locked"]:
                                _show_feedback(
                                    get_string("totp_delete_unlock_full_vault"), error=True
                                )
                            return
                        except VaultConflictError as exc:
                            _render_shell(notify=True)
                            if not state["is_locked"]:
                                msg = (
                                    get_string(
                                        "totp_delete_changed_toast", issuer=entry_item["issuer"]
                                    )
                                    if exc.code == "entry_changed"
                                    else str(exc)
                                )
                                _show_feedback(msg, error=True)
                            return
                        except Exception as exc:
                            _show_feedback(str(exc), error=True)
                            return
                        if not deleted:
                            _render_shell(notify=True)
                            _show_feedback(
                                get_string(
                                    "totp_already_deleted_toast", issuer=entry_item["issuer"]
                                ),
                                error=True,
                            )
                            return
                        _show_feedback(
                            get_string("totp_deleted_toast", issuer=entry_item["issuer"])
                        )
                        _notify_app()
                        _render_shell(notify=True)

                    return _on_click

                def _make_hotp_next(entry_item: dict[str, Any]):
                    def _on_click(_: object = None) -> None:
                        try:
                            vault.increment_hotp(entry_item["id"])
                        except VaultLockedError:
                            _render_shell(notify=True)
                            return
                        except Exception as exc:
                            _show_feedback(str(exc), error=True)
                            return
                        if state["copied_id"] == entry_item["id"]:
                            state["copied_id"] = None
                            state["copied_code"] = None
                            state["copied_until"] = 0.0
                        _rebuild_codes_list(notify=True)

                    return _on_click

                copy_btn = ft.IconButton(
                    icon=ft.Icons.CHECK_ROUNDED if copied_active else ft.Icons.COPY_ROUNDED,
                    icon_size=16,
                    icon_color=COLORS["success"] if copied_active else COLORS["text_main"],
                    tooltip=get_string("totp_copy_btn"),
                    style=ICON_STYLE,
                    on_click=_make_copy(item),
                )
                row_live[eid]["copy_btn"] = copy_btn

                right_actions: list[ft.Control] = []
                if otp_type == "hotp":
                    right_actions.append(
                        ft.OutlinedButton(
                            get_string("totp_hotp_next"),
                            height=30,
                            style=OUTLINE_STYLE,
                            on_click=_make_hotp_next(item),
                        )
                    )
                right_actions.extend(
                    [
                        copy_btn,
                        ft.IconButton(
                            icon=ft.Icons.BOLT_ROUNDED,
                            icon_size=17,
                            icon_color=COLORS["accent"] if running_set else COLORS["text_dim"],
                            tooltip=get_string("totp_autofill_btn"),
                            style=ICON_STYLE,
                            disabled=not running_set,
                            on_click=lambda _, it=item: _trigger_autofill(it),
                        ),
                        ft.IconButton(
                            icon=ft.Icons.STAR_ROUNDED if is_fav else ft.Icons.STAR_BORDER_ROUNDED,
                            icon_size=17,
                            icon_color=COLORS["warning"] if is_fav else COLORS["text_dim"],
                            tooltip=get_string("totp_favorite_tooltip"),
                            style=ICON_STYLE,
                            on_click=_make_toggle_fav(item),
                        ),
                        ft.IconButton(
                            icon=ft.Icons.EDIT_OUTLINED,
                            icon_size=16,
                            icon_color=COLORS["text_sub"],
                            tooltip=get_string("totp_edit_tooltip"),
                            style=ICON_STYLE,
                            on_click=_make_edit(item),
                        ),
                        ft.IconButton(
                            icon=ft.Icons.CHECK_CIRCLE_ROUNDED
                            if confirm_del
                            else ft.Icons.DELETE_OUTLINE_ROUNDED,
                            icon_size=16,
                            icon_color=COLORS["error"] if confirm_del else COLORS["text_sub"],
                            tooltip=get_string(
                                "totp_delete_confirm", issuer=issuer, account=account
                            )
                            if confirm_del
                            else get_string("totp_delete_tooltip"),
                            style=DANGER_ICON_STYLE,
                            on_click=_make_delete(item),
                        ),
                    ]
                )

                rows.append(
                    ft.Container(
                        padding=ft.Padding.symmetric(horizontal=12, vertical=9),
                        border_radius=9,
                        bgcolor=COLORS["card_bg"],
                        border=ft.Border.all(
                            1,
                            COLORS["error"] if confirm_del else COLORS["card_border"],
                        ),
                        content=ft.Row(
                            spacing=12,
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                            controls=[
                                ft.Container(
                                    width=36,
                                    height=36,
                                    border_radius=8,
                                    bgcolor=badge["bg"],
                                    alignment=ft.Alignment(0, 0),
                                    content=ft.Text(
                                        badge["glyph"],
                                        size=13,
                                        font_family=FONT_BOLD,
                                        color=badge["fg"],
                                        no_wrap=True,
                                    ),
                                ),
                                ft.Column(
                                    expand=True,
                                    spacing=2,
                                    tight=True,
                                    controls=[
                                        ft.Row(
                                            spacing=8,
                                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                                            controls=[
                                                ft.Text(
                                                    issuer,
                                                    size=13.5,
                                                    font_family=FONT_SEMIBOLD,
                                                    color=COLORS["text_main"],
                                                    no_wrap=True,
                                                    overflow=ft.TextOverflow.ELLIPSIS,
                                                ),
                                                *meta_pills,
                                            ],
                                        ),
                                        ft.Text(
                                            account or "—",
                                            size=11.5,
                                            color=COLORS["text_sub"],
                                            no_wrap=True,
                                            overflow=ft.TextOverflow.ELLIPSIS,
                                        ),
                                    ],
                                ),
                                ft.Container(
                                    ink=True,
                                    border_radius=6,
                                    padding=ft.Padding.symmetric(horizontal=6, vertical=2),
                                    tooltip=get_string("totp_copy_btn"),
                                    on_click=_make_copy(item),
                                    content=ft.Column(
                                        tight=True,
                                        spacing=2,
                                        horizontal_alignment=ft.CrossAxisAlignment.END,
                                        controls=[
                                            ft.Row(
                                                tight=True,
                                                spacing=6,
                                                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                                                controls=[code_ctrl, rem_ctrl],
                                            ),
                                            bar_ctrl,
                                        ],
                                    ),
                                ),
                                ft.Row(spacing=2, tight=True, controls=right_actions),
                            ],
                        ),
                    )
                )

        with row_live_lock:
            state["row_live"] = row_live
        codes_list.controls = rows
        if notify:
            if subtitle_changed:
                _safe_update(subtitle_text)
            _safe_update(filters_row)
            _safe_update(codes_list)

    def _build_codes_tab() -> ft.Control:
        _rebuild_codes_list(notify=False)
        unsynced = vault.count_unsynced_profiles(pm)
        sync_label = (
            get_string("totp_sync_profiles", count=unsynced)
            if unsynced > 0
            else get_string("totp_sync_profiles_short")
        )
        return ft.Column(
            expand=True,
            spacing=8,
            controls=[
                ft.Row(
                    spacing=8,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        search_field,
                        ft.OutlinedButton(
                            sync_label,
                            icon=ft.Icons.SYNC_ROUNDED,
                            height=36,
                            style=OUTLINE_STYLE,
                            on_click=_do_sync_profiles,
                        ),
                    ],
                ),
                filters_row,
                autofill_picker_bar,
                codes_list,
            ],
        )

    # --- Tab 2: Add / Import ---
    add_heading = ft.Text(
        get_string("totp_manual_title"),
        size=14,
        font_family=FONT_SEMIBOLD,
        color=COLORS["text_main"],
    )
    issuer_field = ft.TextField(hint_text=get_string("totp_issuer_hint"), **DLG_FIELD_KWARGS)
    account_field = ft.TextField(hint_text=get_string("totp_account_hint"), **DLG_FIELD_KWARGS)
    secret_field = ft.TextField(
        hint_text=get_string("totp_secret_hint"),
        text_style=_DATA_STYLE,
        **DLG_FIELD_KWARGS,
    )
    preview_text = ft.Text(
        "", size=12, font_family=FONT_DATA, color=COLORS["live_ink"], visible=False
    )
    preview_icon = ft.Icon(ft.Icons.VERIFIED_OUTLINED, size=15, color=COLORS["live_ink"])
    preview_wrap = ft.Container(
        visible=False,
        padding=ft.Padding.symmetric(horizontal=10, vertical=6),
        border_radius=8,
        bgcolor=COLORS["live_tint"],
        border=ft.Border.all(1, COLORS["live_border"]),
        content=ft.Row(
            tight=True,
            spacing=6,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            controls=[preview_icon, preview_text],
        ),
    )
    type_dd = ft.Dropdown(
        value="totp",
        options=[
            ft.dropdown.Option("totp", get_string("totp_type_totp_opt")),
            ft.dropdown.Option("hotp", get_string("totp_type_hotp_opt")),
        ],
        dense=True,
        text_size=13,
        color=COLORS["text_main"],
        expanded_insets=ft.Padding.all(0),
        border=field_border(COLORS["rule_strong"], COLORS["accent"]),
        bgcolor=COLORS["input_bg"],
    )
    algo_dd = ft.Dropdown(
        value="SHA1",
        options=[
            ft.dropdown.Option(a, get_string("totp_algo_default_opt") if a == "SHA1" else a)
            for a in OTP_ALGORITHMS
        ],
        dense=True,
        text_size=13,
        color=COLORS["text_main"],
        expanded_insets=ft.Padding.all(0),
        border=field_border(COLORS["rule_strong"], COLORS["accent"]),
        bgcolor=COLORS["input_bg"],
    )
    digits_dd = ft.Dropdown(
        value="6",
        options=[
            ft.dropdown.Option("6", get_string("totp_digits_6_opt")),
            ft.dropdown.Option("8", get_string("totp_digits_8_opt")),
        ],
        dense=True,
        text_size=13,
        color=COLORS["text_main"],
        expanded_insets=ft.Padding.all(0),
        border=field_border(COLORS["rule_strong"], COLORS["accent"]),
        bgcolor=COLORS["input_bg"],
    )
    period_field = ft.TextField(value="30", text_style=_DATA_STYLE, **DLG_FIELD_KWARGS)
    group_field = ft.TextField(hint_text=get_string("totp_group_hint"), **DLG_FIELD_KWARGS)
    profile_dd = ft.Dropdown(
        value="",
        dense=True,
        text_size=13,
        color=COLORS["text_main"],
        expanded_insets=ft.Padding.all(0),
        border=field_border(COLORS["rule_strong"], COLORS["accent"]),
        bgcolor=COLORS["input_bg"],
    )
    notes_field = ft.TextField(multiline=True, min_lines=1, max_lines=2, **DLG_FIELD_KWARGS)
    import_box = ft.TextField(
        multiline=True,
        min_lines=3,
        max_lines=5,
        hint_text=get_string("totp_import_hint"),
        text_style=_DATA_STYLE,
        **DLG_FIELD_KWARGS,
    )

    def _is_non_default_otp(
        otp_type: str | None, algo: str | None, digits: Any, period: Any
    ) -> bool:
        try:
            d = int(digits or 6)
        except (TypeError, ValueError):
            d = 6
        raw_p = "" if period is None else str(period).strip()
        try:
            p = int(raw_p) if raw_p else 30
        except (TypeError, ValueError):
            p = 30
        return (
            (otp_type or "totp").lower() != "totp"
            or (algo or "SHA1").upper() != "SHA1"
            or d != 6
            or p != 30
        )

    def _format_adv_summary() -> str:
        otp_type = (type_dd.value or "totp").lower()
        algo = (algo_dd.value or "SHA1").upper()
        try:
            digits = int(digits_dd.value or "6")
        except (TypeError, ValueError):
            digits = 6
        raw_p = (period_field.value or "").strip()
        try:
            period = int(raw_p) if raw_p else 30
        except ValueError:
            period = 30
        if not _is_non_default_otp(otp_type, algo, digits, period):
            return get_string("totp_adv_default_summary")
        parts = [otp_type.upper()]
        if algo != "SHA1":
            parts.append(algo)
        parts.append(get_string("totp_digits_short", n=digits))
        if otp_type == "totp" and period != 30:
            parts.append(f"{period}s")
        return ", ".join(parts)

    adv_chevron = ft.Icon(ft.Icons.CHEVRON_RIGHT_ROUNDED, size=18, color=COLORS["text_sub"])
    adv_summary_text = ft.Text(
        get_string("totp_adv_default_summary"),
        size=11.5,
        font_family=FONT_DATA,
        color=COLORS["text_dim"],
    )
    adv_panel = ft.Column(
        key="totp_adv_panel",
        visible=False,
        tight=True,
        spacing=10,
        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        controls=[
            ft.Text(get_string("totp_adv_hint"), size=12, color=COLORS["text_sub"]),
            ft.Row(
                spacing=10,
                controls=[
                    ft.Column(
                        expand=True,
                        spacing=4,
                        tight=True,
                        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                        controls=[
                            _field_label(get_string("totp_type_label")),
                            type_dd,
                        ],
                    ),
                    ft.Column(
                        expand=True,
                        spacing=4,
                        tight=True,
                        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                        controls=[
                            _field_label(get_string("totp_algo_label")),
                            algo_dd,
                        ],
                    ),
                ],
            ),
            ft.Row(
                spacing=10,
                controls=[
                    ft.Column(
                        expand=True,
                        spacing=4,
                        tight=True,
                        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                        controls=[
                            _field_label(get_string("totp_digits_label")),
                            digits_dd,
                        ],
                    ),
                    ft.Column(
                        expand=True,
                        spacing=4,
                        tight=True,
                        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                        controls=[
                            _field_label(get_string("totp_period_label")),
                            period_field,
                        ],
                    ),
                ],
            ),
        ],
    )

    def _sync_adv_ui(notify: bool = False) -> None:
        is_open = bool(state["adv_open"])
        adv_panel.visible = is_open
        adv_chevron.icon = (
            ft.Icons.EXPAND_MORE_ROUNDED if is_open else ft.Icons.CHEVRON_RIGHT_ROUNDED
        )
        adv_chevron.color = COLORS["text_main"] if is_open else COLORS["text_sub"]
        adv_summary_text.value = _format_adv_summary()
        if notify:
            for ctrl in (adv_chevron, adv_summary_text, adv_panel):
                _safe_update(ctrl)

    def _toggle_adv(_: object = None) -> None:
        state["adv_open"] = not state["adv_open"]
        _sync_adv_ui(notify=True)

    adv_toggle = ft.Container(
        key="totp_adv_toggle",
        padding=ft.Padding.symmetric(horizontal=4, vertical=6),
        border_radius=6,
        ink=True,
        on_click=_toggle_adv,
        content=ft.Row(
            spacing=6,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            controls=[
                adv_chevron,
                ft.Text(
                    get_string("totp_adv_title"),
                    size=12.5,
                    font_family=FONT_SEMIBOLD,
                    color=COLORS["text_sub"],
                ),
                ft.Container(expand=True),
                adv_summary_text,
            ],
        ),
    )

    def _set_preview_style(is_error: bool) -> None:
        preview_text.color = COLORS["error_ink"] if is_error else COLORS["live_ink"]
        preview_icon.icon = (
            ft.Icons.ERROR_OUTLINE_ROUNDED if is_error else ft.Icons.VERIFIED_OUTLINED
        )
        preview_icon.color = COLORS["error_ink"] if is_error else COLORS["live_ink"]
        preview_wrap.bgcolor = COLORS["error_tint"] if is_error else COLORS["live_tint"]
        preview_wrap.border = ft.Border.all(
            1, COLORS["error_border"] if is_error else COLORS["live_border"]
        )

    def _refresh_profile_options() -> None:
        profiles = pm.list_profiles()
        names = {p.name for p in profiles}
        opts = [ft.dropdown.Option("", f"— {get_string('totp_standalone')} —")]
        for p in profiles:
            opts.append(ft.dropdown.Option(p.name, p.name))
        orig = state["edit_orig_profile"] if state["edit_id"] else ""
        if orig and orig not in names:
            opts.append(ft.dropdown.Option(orig, f"{orig} (unavailable)"))
        profile_dd.options = opts

    def _mark_uri_touched(field_name: str) -> None:
        if not state["syncing_uri"]:
            state["edit_uri_touched"].add(field_name)

    def _render_preview() -> None:
        raw = (secret_field.value or "").strip()
        if not raw:
            preview_text.visible = False
            preview_wrap.visible = False
            _safe_update(preview_wrap)
            return
        try:
            per = int((period_field.value or "30").strip())
        except ValueError:
            per = 30
        if raw.lower().startswith("otpauth://"):
            parsed = parse_otpauth_uri(raw)
            if parsed is None:
                preview_text.value = get_string("totp_invalid_secret")
                _set_preview_style(is_error=True)
                preview_text.visible = True
                preview_wrap.visible = True
                _safe_update(preview_wrap)
                return
            res = generate_otp(
                parsed.secret,
                otp_type=type_dd.value or parsed.otp_type,
                algorithm=algo_dd.value or parsed.algorithm,
                digits=int(digits_dd.value or str(parsed.digits)),
                period=per,
                counter=parsed.counter,
            )
        else:
            res = generate_otp(
                raw,
                otp_type=type_dd.value or "totp",
                algorithm=algo_dd.value or "SHA1",
                digits=int(digits_dd.value or "6"),
                period=per,
            )
        if not res:
            preview_text.value = get_string("totp_invalid_secret")
            _set_preview_style(is_error=True)
        elif res[1] is None:
            preview_text.value = get_string("totp_live_preview_hotp", code=format_otp_code(res[0]))
            _set_preview_style(is_error=False)
        else:
            preview_text.value = get_string(
                "totp_live_preview", code=format_otp_code(res[0]), rem=res[1]
            )
            _set_preview_style(is_error=False)
        preview_text.visible = True
        preview_wrap.visible = True
        _safe_update(preview_wrap)

    def _on_secret_change(_: object = None) -> None:
        raw = (secret_field.value or "").strip()
        if raw.lower().startswith("otpauth://"):
            parsed = parse_otpauth_uri(raw)
            if parsed is not None:
                state["syncing_uri"] = True
                try:
                    type_dd.value = parsed.otp_type
                    algo_dd.value = parsed.algorithm
                    digits_dd.value = str(parsed.digits)
                    period_field.value = str(parsed.period)
                    for k in ("otp_type", "algorithm", "digits", "period"):
                        state["edit_uri_touched"].discard(k)
                    if _is_non_default_otp(
                        parsed.otp_type, parsed.algorithm, parsed.digits, parsed.period
                    ):
                        state["adv_open"] = True
                    if (
                        not state["edit_id"] or not (issuer_field.value or "").strip()
                    ) and parsed.issuer:
                        issuer_field.value = parsed.issuer
                        state["edit_uri_touched"].discard("issuer")
                    if (
                        not state["edit_id"] or not (account_field.value or "").strip()
                    ) and parsed.account:
                        account_field.value = parsed.account
                        state["edit_uri_touched"].discard("account")
                finally:
                    state["syncing_uri"] = False
                for ctrl in (
                    type_dd,
                    algo_dd,
                    digits_dd,
                    period_field,
                    issuer_field,
                    account_field,
                ):
                    _safe_update(ctrl)
                _sync_adv_ui(notify=True)
        _render_preview()

    def _on_param_change(field_name: str) -> None:
        _mark_uri_touched(field_name)
        _sync_adv_ui(notify=True)
        _render_preview()

    secret_field.on_change = _on_secret_change
    type_dd.on_select = lambda _: _on_param_change("otp_type")
    algo_dd.on_select = lambda _: _on_param_change("algorithm")
    digits_dd.on_select = lambda _: _on_param_change("digits")
    period_field.on_change = lambda _: _on_param_change("period")
    issuer_field.on_change = lambda _: _mark_uri_touched("issuer")
    account_field.on_change = lambda _: _mark_uri_touched("account")

    def _reset_add_form() -> None:
        state["edit_id"] = None
        state["edit_uri_touched"].clear()
        state["edit_orig_profile"] = ""
        state["adv_open"] = False
        state["syncing_uri"] = True
        try:
            add_heading.value = get_string("totp_manual_title")
            issuer_field.value = ""
            account_field.value = ""
            secret_field.value = ""
            secret_field.hint_text = get_string("totp_secret_hint")
            type_dd.value = "totp"
            algo_dd.value = "SHA1"
            digits_dd.value = "6"
            period_field.value = "30"
            group_field.value = ""
            profile_dd.value = ""
            notes_field.value = ""
            preview_text.visible = False
            preview_wrap.visible = False
        finally:
            state["syncing_uri"] = False
        _sync_adv_ui(notify=False)

    def _load_entry_for_edit(item: dict[str, Any]) -> None:
        state["edit_id"] = item["id"]
        state["edit_orig_profile"] = item.get("profile_name") or ""
        _refresh_profile_options()
        state["edit_uri_touched"].clear()
        state["syncing_uri"] = True
        try:
            add_heading.value = get_string("totp_edit_title")
            issuer_field.value = item.get("issuer") or ""
            account_field.value = item.get("account") or ""
            secret_field.value = ""
            secret_field.hint_text = get_string("totp_secret_keep_hint")
            type_dd.value = item.get("otp_type") or "totp"
            algo_dd.value = item.get("algorithm") or "SHA1"
            digits_dd.value = str(item.get("digits") or 6)
            period_field.value = str(item.get("period") or 30)
            state["adv_open"] = _is_non_default_otp(
                type_dd.value, algo_dd.value, digits_dd.value, period_field.value
            )
            group_field.value = item.get("group") or ""
            profile_dd.value = item.get("profile_name") or ""
            notes_field.value = item.get("notes") or ""
            preview_text.visible = False
            preview_wrap.visible = False
        finally:
            state["syncing_uri"] = False
        _sync_adv_ui(notify=False)
        state["tab"] = "add"
        _clear_feedback()
        _render_shell(notify=True)

    def _save_manual_entry(_: object = None) -> None:
        issuer = (issuer_field.value or "").strip()
        account = (account_field.value or "").strip()
        secret = (secret_field.value or "").strip()
        group = (group_field.value or "").strip()
        prof = (profile_dd.value or "").strip() or None
        notes = (notes_field.value or "").strip()
        try:
            period = int((period_field.value or "30").strip())
        except ValueError:
            _show_feedback("Period must be a number (15–300).", error=True)
            return

        edit_id = state["edit_id"]
        try:
            if edit_id:
                kwargs: dict[str, Any] = {
                    "group": group,
                    "profile_name": prof,
                    "notes": notes,
                }
                if secret:
                    kwargs["secret"] = secret
                if secret and secret.lower().startswith("otpauth://"):
                    touched = state["edit_uri_touched"]
                    if "issuer" in touched:
                        kwargs["issuer"] = issuer
                    if "account" in touched:
                        kwargs["account"] = account
                    if "otp_type" in touched:
                        kwargs["otp_type"] = type_dd.value or "totp"
                    if "algorithm" in touched:
                        kwargs["algorithm"] = algo_dd.value or "SHA1"
                    if "digits" in touched:
                        kwargs["digits"] = int(digits_dd.value or "6")
                    if "period" in touched:
                        kwargs["period"] = period
                else:
                    kwargs.update(
                        {
                            "issuer": issuer,
                            "account": account,
                            "otp_type": type_dd.value or "totp",
                            "algorithm": algo_dd.value or "SHA1",
                            "digits": int(digits_dd.value or "6"),
                            "period": period,
                        }
                    )
                saved = vault.update_entry(edit_id, **kwargs)
                _show_feedback(get_string("totp_updated_toast", issuer=saved.issuer))
            else:
                if not secret:
                    _show_feedback(get_string("totp_invalid_secret"), error=True)
                    return
                if secret.lower().startswith("otpauth://"):
                    create_kwargs: dict[str, Any] = {
                        "secret": secret,
                        "group": group,
                        "profile_name": prof,
                        "notes": notes,
                    }
                    touched = state["edit_uri_touched"]
                    if "issuer" in touched:
                        create_kwargs["issuer"] = issuer
                    if "account" in touched:
                        create_kwargs["account"] = account
                    if "otp_type" in touched:
                        create_kwargs["otp_type"] = type_dd.value or "totp"
                    if "algorithm" in touched:
                        create_kwargs["algorithm"] = algo_dd.value or "SHA1"
                    if "digits" in touched:
                        create_kwargs["digits"] = int(digits_dd.value or "6")
                    if "period" in touched:
                        create_kwargs["period"] = period
                    saved = vault.add_entry(**create_kwargs)
                else:
                    saved = vault.add_entry(
                        secret=secret,
                        issuer=issuer,
                        account=account,
                        otp_type=type_dd.value or "totp",
                        algorithm=algo_dd.value or "SHA1",
                        digits=int(digits_dd.value or "6"),
                        period=period,
                        group=group,
                        profile_name=prof,
                        notes=notes,
                    )
                _show_feedback(get_string("totp_saved_toast", issuer=saved.issuer))
        except Exception as exc:
            _show_feedback(str(exc), error=True)
            return

        _reset_add_form()
        state["tab"] = "codes"
        _notify_app()
        _render_shell(notify=True)

    def _do_import_text(_: object = None) -> None:
        raw = (import_box.value or "").strip()
        if not raw:
            _show_feedback(get_string("totp_import_none", error="Empty input"), error=True)
            return
        try:
            res = vault.import_text(
                raw,
                group=(group_field.value or "").strip(),
                profile_name=(profile_dd.value or "").strip() or None,
            )
        except Exception as exc:
            _show_feedback(str(exc), error=True)
            return
        if res["imported"] == 0 and res["skipped"] == 0:
            err = "; ".join(res["errors"][:2]) if res["errors"] else ""
            _show_feedback(get_string("totp_import_none", error=err), error=True)
            return
        import_box.value = ""
        _show_feedback(
            get_string(
                "totp_import_done",
                imported=res["imported"],
                skipped=res["skipped"],
            )
        )
        state["tab"] = "codes"
        _notify_app()
        _render_shell(notify=True)

    def _read_picked_file_bytes(
        picked: Any, *, max_bytes: int, limit_label: str = "Image"
    ) -> bytes | None:
        if max_bytes % (1024 * 1024) == 0:
            limit_str = f"{max_bytes // (1024 * 1024)} MB"
        elif max_bytes >= 1024 * 1024:
            limit_str = f"{max_bytes / (1024 * 1024):.1f} MB"
        else:
            limit_str = f"{max_bytes} bytes"
        raw = getattr(picked, "bytes", None)
        if isinstance(raw, (bytes, bytearray)):
            if len(raw) > max_bytes:
                raise ValueError(f"{limit_label} exceeds {limit_str} limit")
            return bytes(raw)
        path = getattr(picked, "path", None)
        if not path:
            return None
        with open(path, "rb") as fp:
            data = fp.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"{limit_label} exceeds {limit_str} limit")
        return data

    async def _do_import_qr_image(_: object = None) -> None:
        picker = _get_picker()
        if picker is None:
            _show_feedback(get_string("totp_qr_failed", error="FilePicker unavailable"), error=True)
            return
        files = await picker.pick_files(
            allow_multiple=True,
            file_type=ft.FilePickerFileType.CUSTOM,
            allowed_extensions=["png", "jpg", "jpeg", "webp", "bmp", "tif", "tiff"],
            dialog_title=get_string("totp_import_qr_btn"),
            with_data=True,
        )
        if not files:
            return
        payloads: list[str] = []
        last_err = ""
        for f in files:
            try:
                data = _read_picked_file_bytes(f, max_bytes=MAX_QR_IMAGE_BYTES, limit_label="Image")
                if data is None:
                    continue
                payloads.extend(decode_qr_image_bytes(data))
            except PermissionError:
                last_err = get_string("totp_qr_permission_err")
            except (OSError, ValueError, QRDecodeError) as exc:
                last_err = str(exc)
        if not payloads:
            _show_feedback(
                get_string("totp_qr_failed", error=last_err or "No QR found"), error=True
            )
            return
        raw_text = "\n".join(payloads)
        existing = (import_box.value or "").strip()
        import_box.value = f"{existing}\n{raw_text}".strip() if existing else raw_text
        try:
            res = vault.import_text(
                raw_text,
                group=(group_field.value or "").strip(),
                profile_name=(profile_dd.value or "").strip() or None,
            )
            if res["imported"] > 0 or res["skipped"] > 0:
                import_box.value = ""
                _show_feedback(
                    get_string(
                        "totp_import_done",
                        imported=res["imported"],
                        skipped=res["skipped"],
                    )
                )
                state["tab"] = "codes"
                _notify_app()
                _render_shell(notify=True)
                return
        except Exception as exc:
            _show_feedback(str(exc), error=True)
            return
        _show_feedback(get_string("totp_qr_found", count=len(payloads)))
        _safe_update(import_box)

    async def _do_import_clipboard(_: object = None) -> None:
        payloads: list[str] = []
        if sys.platform == "darwin":
            try:
                payloads, _kind = decode_qr_from_clipboard_macos()
            except ValueError as exc:
                _show_feedback(get_string("totp_qr_failed", error=str(exc)), error=True)
                return
            except QRDecodeError:
                payloads = []
        if not payloads:
            cb = _get_clipboard()
            if cb is not None:
                with contextlib.suppress(Exception):
                    txt = await cb.get()
                    if txt and txt.strip():
                        payloads = [txt.strip()]
        if not payloads:
            _show_feedback(
                get_string("totp_qr_failed", error="Clipboard is empty or has no QR/URI"),
                error=True,
            )
            return
        existing = (import_box.value or "").strip()
        joined = "\n".join(payloads)
        import_box.value = f"{existing}\n{joined}".strip() if existing else joined
        _show_feedback(get_string("totp_qr_found", count=len(payloads)))
        _safe_update(import_box)

    def _build_add_tab() -> ft.Control:
        _refresh_profile_options()
        is_edit = bool(state["edit_id"])
        btn_row: list[ft.Control] = [
            ft.Button(
                get_string("totp_update_btn") if is_edit else get_string("totp_save_btn"),
                icon=ft.Icons.SAVE_OUTLINED,
                height=36,
                style=ACCENT_STYLE,
                on_click=_save_manual_entry,
            )
        ]
        if is_edit:
            btn_row.append(
                ft.OutlinedButton(
                    get_string("totp_cancel_edit_btn"),
                    height=36,
                    style=OUTLINE_STYLE,
                    on_click=lambda _: (_reset_add_form(), _render_shell(notify=True)),
                )
            )
        _sync_adv_ui(notify=False)
        return ft.Column(
            expand=True,
            spacing=12,
            scroll=ft.ScrollMode.AUTO,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
            controls=[
                ft.Container(
                    padding=ft.Padding.all(16),
                    border_radius=10,
                    bgcolor=COLORS["paper_sunk"],
                    border=ft.Border.all(1, COLORS["card_border"]),
                    content=ft.Column(
                        tight=True,
                        spacing=10,
                        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                        controls=[
                            ft.Column(
                                tight=True,
                                spacing=2,
                                controls=[
                                    add_heading,
                                    ft.Text(
                                        get_string("totp_manual_subtitle"),
                                        size=12,
                                        color=COLORS["text_sub"],
                                    ),
                                ],
                            ),
                            ft.Row(
                                spacing=10,
                                controls=[
                                    ft.Column(
                                        expand=True,
                                        spacing=4,
                                        tight=True,
                                        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                                        controls=[
                                            _field_label(get_string("totp_issuer_label")),
                                            issuer_field,
                                        ],
                                    ),
                                    ft.Column(
                                        expand=True,
                                        spacing=4,
                                        tight=True,
                                        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                                        controls=[
                                            _field_label(get_string("totp_account_label")),
                                            account_field,
                                        ],
                                    ),
                                ],
                            ),
                            ft.Column(
                                tight=True,
                                spacing=4,
                                horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                                controls=[
                                    _field_label(get_string("totp_secret_label")),
                                    secret_field,
                                ],
                            ),
                            preview_wrap,
                            ft.Row(
                                spacing=10,
                                controls=[
                                    ft.Column(
                                        expand=True,
                                        spacing=4,
                                        tight=True,
                                        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                                        controls=[
                                            _field_label(get_string("totp_group_label")),
                                            group_field,
                                        ],
                                    ),
                                    ft.Column(
                                        expand=True,
                                        spacing=4,
                                        tight=True,
                                        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                                        controls=[
                                            _field_label(get_string("totp_profile_label")),
                                            profile_dd,
                                        ],
                                    ),
                                ],
                            ),
                            ft.Column(
                                tight=True,
                                spacing=4,
                                horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                                controls=[
                                    _field_label(get_string("totp_notes_label")),
                                    notes_field,
                                ],
                            ),
                            ft.Divider(height=1, thickness=1, color=COLORS["card_border"]),
                            adv_toggle,
                            adv_panel,
                            ft.Row(spacing=8, controls=btn_row),
                        ],
                    ),
                ),
                ft.Container(
                    padding=ft.Padding.all(16),
                    border_radius=10,
                    bgcolor=COLORS["paper_sunk"],
                    border=ft.Border.all(1, COLORS["card_border"]),
                    content=ft.Column(
                        tight=True,
                        spacing=10,
                        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                        controls=[
                            ft.Column(
                                tight=True,
                                spacing=2,
                                controls=[
                                    ft.Text(
                                        get_string("totp_import_title"),
                                        size=14,
                                        font_family=FONT_SEMIBOLD,
                                        color=COLORS["text_main"],
                                    ),
                                    ft.Text(
                                        get_string("totp_import_subtitle"),
                                        size=12,
                                        color=COLORS["text_sub"],
                                    ),
                                ],
                            ),
                            import_box,
                            ft.Row(
                                spacing=8,
                                wrap=True,
                                run_spacing=6,
                                controls=[
                                    ft.Button(
                                        get_string("totp_import_text_btn"),
                                        icon=ft.Icons.PLAYLIST_ADD_ROUNDED,
                                        height=36,
                                        style=ACCENT_STYLE,
                                        on_click=_do_import_text,
                                    ),
                                    ft.OutlinedButton(
                                        get_string("totp_import_qr_btn"),
                                        icon=ft.Icons.QR_CODE_SCANNER_ROUNDED,
                                        height=36,
                                        style=OUTLINE_STYLE,
                                        on_click=_do_import_qr_image,
                                    ),
                                    ft.OutlinedButton(
                                        get_string("totp_import_clip_btn"),
                                        icon=ft.Icons.CONTENT_PASTE_GO_ROUNDED,
                                        height=36,
                                        style=OUTLINE_STYLE,
                                        on_click=_do_import_clipboard,
                                    ),
                                    ft.OutlinedButton(
                                        get_string("totp_sync_profiles_short"),
                                        icon=ft.Icons.SYNC_ROUNDED,
                                        height=36,
                                        style=OUTLINE_STYLE,
                                        on_click=_do_sync_profiles,
                                    ),
                                ],
                            ),
                        ],
                    ),
                ),
            ],
        )

    # --- Tab 3: Security & Backup ---
    cur_pw_field = ft.TextField(password=True, can_reveal_password=True, **DLG_FIELD_KWARGS)
    new_pw_field = ft.TextField(password=True, can_reveal_password=True, **DLG_FIELD_KWARGS)
    confirm_pw_field = ft.TextField(password=True, can_reveal_password=True, **DLG_FIELD_KWARGS)
    backup_pw_field = ft.TextField(password=True, can_reveal_password=True, **DLG_FIELD_KWARGS)

    def _do_set_password(_: object = None) -> None:
        st = vault.status()
        new_pw = new_pw_field.value or ""
        confirm_pw = confirm_pw_field.value or ""
        cur_pw = cur_pw_field.value or ""
        if len(new_pw) < 6:
            _show_feedback(get_string("totp_password_short"), error=True)
            return
        if new_pw != confirm_pw:
            _show_feedback(get_string("totp_password_mismatch"), error=True)
            return
        try:
            vault.set_master_password(new_pw, current_password=cur_pw if st["encrypted"] else None)
        except Exception as exc:
            _show_feedback(str(exc), error=True)
            return
        cur_pw_field.value = ""
        new_pw_field.value = ""
        confirm_pw_field.value = ""
        _show_feedback(get_string("totp_password_saved"))
        _notify_app()
        _render_shell(notify=True)

    def _do_remove_password(_: object = None) -> None:
        cur_pw = cur_pw_field.value or ""
        try:
            vault.remove_master_password(cur_pw)
        except Exception as exc:
            _show_feedback(str(exc), error=True)
            return
        cur_pw_field.value = ""
        new_pw_field.value = ""
        confirm_pw_field.value = ""
        _show_feedback(get_string("totp_password_removed"))
        _notify_app()
        _render_shell(notify=True)

    async def _do_export_backup(_: object = None) -> None:
        pw = backup_pw_field.value or ""
        if len(pw) < 8:
            _show_feedback(get_string("totp_backup_short"), error=True)
            return
        try:
            backup = vault.export_encrypted_backup(pw)
        except Exception as exc:
            _show_feedback(get_string("totp_backup_failed", error=str(exc)), error=True)
            return
        payload = json.dumps(backup, indent=2, ensure_ascii=False).encode("utf-8")
        default_name = f"ronc-2fa-backup-{time.strftime('%Y%m%d-%H%M%S')}.ronc2fa.json"
        picker = _get_picker()
        saved_path: str | None = None
        if picker is not None:
            saved_path = await picker.save_file(
                dialog_title=get_string("totp_backup_export_btn"),
                file_name=default_name,
                allowed_extensions=["json"],
                src_bytes=payload,
            )
            if not saved_path:
                return
            if not os.path.exists(saved_path):
                fd = os.open(saved_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as fp:
                    fp.write(payload)
        else:
            saved_path = os.path.abspath(default_name)
            fd = os.open(saved_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fp:
                fp.write(payload)
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(saved_path, 0o600)
        _show_feedback(
            get_string(
                "totp_backup_exported",
                count=backup["entry_count"],
                path=saved_path,
            )
        )

    async def _do_import_backup(_: object = None) -> None:
        pw = backup_pw_field.value or ""
        if not pw:
            _show_feedback(get_string("totp_backup_short"), error=True)
            return
        picker = _get_picker()
        if picker is None:
            _show_feedback(
                get_string("totp_backup_failed", error="FilePicker unavailable"),
                error=True,
            )
            return
        files = await picker.pick_files(
            allow_multiple=False,
            file_type=ft.FilePickerFileType.CUSTOM,
            allowed_extensions=["json"],
            dialog_title=get_string("totp_backup_import_btn"),
            with_data=True,
        )
        if not files:
            return
        try:
            raw = _read_picked_file_bytes(
                files[0], max_bytes=TOTP_BACKUP_MAX_WIRE_BYTES, limit_label="Backup"
            )
            if raw is None:
                return
            res = vault.import_encrypted_backup(raw, pw)
        except PermissionError:
            _show_feedback(
                get_string("totp_backup_failed", error=get_string("totp_qr_permission_err")),
                error=True,
            )
            return
        except Exception as exc:
            _show_feedback(get_string("totp_backup_failed", error=str(exc)), error=True)
            return
        _show_feedback(
            get_string(
                "totp_backup_imported",
                imported=res["imported"],
                skipped=res["skipped"],
            )
        )
        _notify_app()
        _render_shell(notify=True)

    def _build_security_tab() -> ft.Control:
        st = vault.status()
        is_enc = bool(st["encrypted"])
        sec_controls: list[ft.Control] = [
            ft.Row(
                spacing=8,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[
                    ft.Icon(
                        ft.Icons.VERIFIED_USER_OUTLINED if is_enc else ft.Icons.SHIELD_OUTLINED,
                        size=18,
                        color=COLORS["success"] if is_enc else COLORS["warning"],
                    ),
                    ft.Text(
                        get_string("totp_security_title"),
                        size=14,
                        font_family=FONT_SEMIBOLD,
                        color=COLORS["text_main"],
                    ),
                ],
            ),
            ft.Text(
                get_string("totp_security_on" if is_enc else "totp_security_off"),
                size=12.5,
                color=COLORS["text_sub"],
            ),
        ]
        if is_enc:
            sec_controls.extend(
                [_field_label(get_string("totp_current_password_label")), cur_pw_field]
            )
        sec_controls.extend(
            [
                ft.Row(
                    spacing=10,
                    controls=[
                        ft.Column(
                            expand=True,
                            spacing=4,
                            tight=True,
                            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                            controls=[
                                _field_label(get_string("totp_new_password_label")),
                                new_pw_field,
                            ],
                        ),
                        ft.Column(
                            expand=True,
                            spacing=4,
                            tight=True,
                            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                            controls=[
                                _field_label(get_string("totp_confirm_password_label")),
                                confirm_pw_field,
                            ],
                        ),
                    ],
                ),
                ft.Row(
                    spacing=8,
                    wrap=True,
                    controls=[
                        ft.Button(
                            get_string("totp_set_password_btn"),
                            icon=ft.Icons.LOCK_OUTLINE_ROUNDED,
                            height=36,
                            style=ACCENT_STYLE,
                            on_click=_do_set_password,
                        ),
                        *(
                            [
                                ft.OutlinedButton(
                                    get_string("totp_remove_password_btn"),
                                    icon=ft.Icons.NO_ENCRYPTION_OUTLINED,
                                    height=36,
                                    style=OUTLINE_STYLE,
                                    on_click=_do_remove_password,
                                ),
                                ft.OutlinedButton(
                                    get_string("totp_lock_btn"),
                                    icon=ft.Icons.LOCK_ROUNDED,
                                    height=36,
                                    style=OUTLINE_STYLE,
                                    on_click=_do_lock,
                                ),
                            ]
                            if is_enc
                            else []
                        ),
                    ],
                ),
            ]
        )

        return ft.Column(
            expand=True,
            spacing=12,
            scroll=ft.ScrollMode.AUTO,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
            controls=[
                ft.Container(
                    padding=ft.Padding.all(16),
                    border_radius=10,
                    bgcolor=COLORS["paper_sunk"],
                    border=ft.Border.all(1, COLORS["card_border"]),
                    content=ft.Column(
                        tight=True,
                        spacing=10,
                        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                        controls=sec_controls,
                    ),
                ),
                ft.Container(
                    padding=ft.Padding.all(16),
                    border_radius=10,
                    bgcolor=COLORS["paper_sunk"],
                    border=ft.Border.all(1, COLORS["card_border"]),
                    content=ft.Column(
                        tight=True,
                        spacing=10,
                        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                        controls=[
                            ft.Text(
                                get_string("totp_backup_title"),
                                size=14,
                                font_family=FONT_SEMIBOLD,
                                color=COLORS["text_main"],
                            ),
                            ft.Text(
                                get_string("totp_backup_hint"),
                                size=12.5,
                                color=COLORS["text_sub"],
                            ),
                            _field_label(get_string("totp_backup_pass_label")),
                            backup_pw_field,
                            ft.Row(
                                spacing=8,
                                wrap=True,
                                controls=[
                                    ft.Button(
                                        get_string("totp_backup_export_btn"),
                                        icon=ft.Icons.FILE_UPLOAD_OUTLINED,
                                        height=36,
                                        style=ACCENT_STYLE,
                                        on_click=_do_export_backup,
                                    ),
                                    ft.OutlinedButton(
                                        get_string("totp_backup_import_btn"),
                                        icon=ft.Icons.FILE_DOWNLOAD_OUTLINED,
                                        height=36,
                                        style=OUTLINE_STYLE,
                                        on_click=_do_import_backup,
                                    ),
                                ],
                            ),
                        ],
                    ),
                ),
            ],
        )

    # --- Shell / Tabs ---
    def _tab_btn(tab_id: str, label: str) -> ft.Container:
        active = state["tab"] == tab_id
        return ft.Container(
            padding=ft.Padding.only(left=2, right=2, top=6, bottom=8),
            border=ft.Border.only(
                bottom=ft.BorderSide(2, COLORS["accent"] if active else ft.Colors.TRANSPARENT)
            ),
            ink=True,
            on_click=lambda _, t=tab_id: _switch_tab(t),
            content=ft.Text(
                label,
                size=13,
                font_family=FONT_SEMIBOLD if active else FONT_MEDIUM,
                color=COLORS["text_main"] if active else COLORS["text_sub"],
            ),
        )

    def _switch_tab(tab_id: str) -> None:
        state["tab"] = tab_id
        if tab_id != "add":
            state["delete_confirm_id"] = None
            state["delete_confirm_version"] = None
            state["delete_confirm_state_token"] = None
        _clear_feedback()
        _render_shell(notify=True)

    def _render_shell(notify: bool = False) -> None:
        st = vault.status()
        if st.get("corrupted"):
            _enter_locked_state()
            subtitle_text.value = get_string("totp_corrupted_title")
            header_actions_row.controls = []
            tab_bar_wrap.visible = False
            body_host.content = _build_corrupted_view(str(st.get("error") or "Invalid vault file"))
        elif st["locked"]:
            _enter_locked_state()
            subtitle_text.value = get_string("totp_subtitle_locked", count=st["entry_count"])
            header_actions_row.controls = []
            tab_bar_wrap.visible = False
            body_host.content = _build_locked_view()
        else:
            state["is_locked"] = False
            unlock_pw_field.value = ""
            unlock_err.value = ""
            unlock_err.visible = False
            subtitle_text.value = get_string("totp_subtitle", count=st["entry_count"])
            header_actions_row.controls = (
                [
                    ft.OutlinedButton(
                        get_string("totp_lock_btn"),
                        icon=ft.Icons.LOCK_ROUNDED,
                        height=32,
                        style=OUTLINE_STYLE,
                        on_click=_do_lock,
                    )
                ]
                if st["encrypted"]
                else []
            )
            tab_bar_wrap.visible = True
            tab_bar_row.controls = [
                _tab_btn("codes", get_string("totp_tab_codes")),
                _tab_btn("add", get_string("totp_tab_add")),
                _tab_btn("security", get_string("totp_tab_security")),
            ]
            if state["tab"] == "add":
                body_host.content = _build_add_tab()
            elif state["tab"] == "security":
                body_host.content = _build_security_tab()
            else:
                codes_tab = _build_codes_tab()
                if not state["is_locked"]:
                    body_host.content = codes_tab

        if notify:
            _safe_update(container)

    # --- Live 1s OTP refresh loop ---
    async def _tick_loop() -> None:
        try:
            while state["active"]:
                await asyncio.sleep(1.0)
                if not state["active"]:
                    break
                st = vault.status()
                if st.get("corrupted") or st["locked"]:
                    expected_locked_sub = (
                        get_string("totp_corrupted_title")
                        if st.get("corrupted")
                        else get_string("totp_subtitle_locked", count=st["entry_count"])
                    )
                    if not state["is_locked"] or subtitle_text.value != expected_locked_sub:
                        _render_shell(notify=True)
                    continue
                if state["is_locked"]:
                    _render_shell(notify=True)
                    continue
                if state["tab"] != "codes":
                    continue
                with row_live_lock:
                    row_live = dict(state["row_live"])
                armed_delete = state["delete_confirm_id"] is not None
                try:
                    entries = vault.list_entries(**_current_filter_kwargs(), include_version=True)
                    cur_state_tok = vault.paired_state_token() if armed_delete else None
                except (VaultLockedError, VaultCorruptionError):
                    _render_shell(notify=True)
                    continue
                if not state["active"]:
                    break
                expected_subtitle = get_string("totp_subtitle", count=st["entry_count"])
                if subtitle_text.value != expected_subtitle:
                    subtitle_text.value = expected_subtitle
                    _safe_update(subtitle_text)
                by_id = {e["id"]: e for e in entries}
                needs_rebuild = (
                    set(by_id.keys()) != set(row_live.keys())
                    or any(
                        by_id[eid].get("row_version") != widgets.get("row_version")
                        for eid, widgets in row_live.items()
                    )
                    or (
                        armed_delete
                        and state["delete_confirm_id"] is not None
                        and cur_state_tok != state["delete_confirm_state_token"]
                    )
                    or list(st.get("groups") or []) != state["last_groups"]
                )
                if needs_rebuild:
                    _rebuild_codes_list(notify=True)
                    continue
                if not row_live:
                    continue
                changed_any = False
                now_mono = time.monotonic()
                with row_live_lock:
                    for eid, widgets in list(row_live.items()):
                        if state["row_live"].get(eid) is not widgets:
                            continue
                        item = by_id.get(eid)
                        if item is None:
                            continue
                        key = (item["code"], item["remaining"])
                        if key != widgets["last_key"]:
                            widgets["last_key"] = key
                            rem = item["remaining"]
                            period = widgets["period"]
                            urgent = rem is not None and rem <= 5
                            widgets["code"].value = item["formatted_code"]
                            widgets["code"].color = (
                                COLORS["error"] if urgent else COLORS["text_main"]
                            )
                            widgets["rem"].value = (
                                get_string("totp_remaining_s", rem=rem)
                                if rem is not None
                                else "HOTP"
                            )
                            widgets["rem"].color = COLORS["error"] if urgent else COLORS["text_dim"]
                            widgets["bar"].value = (
                                max(0.0, min(1.0, rem / period)) if rem is not None else 1.0
                            )
                            widgets["bar"].color = COLORS["error"] if urgent else COLORS["accent"]
                            changed_any = True
                        copy_btn = widgets.get("copy_btn")
                        if copy_btn is not None and copy_btn.icon == ft.Icons.CHECK_ROUNDED:
                            still_copied = (
                                state["copied_id"] == eid
                                and state["copied_code"] == item["code"]
                                and now_mono < state["copied_until"]
                            )
                            if not still_copied:
                                copy_btn.icon = ft.Icons.COPY_ROUNDED
                                copy_btn.icon_color = COLORS["text_main"]
                                if state["copied_id"] == eid:
                                    state["copied_id"] = None
                                    state["copied_code"] = None
                                    state["copied_until"] = 0.0
                                changed_any = True
                if changed_any and state["active"]:
                    _safe_update(codes_list)
        except asyncio.CancelledError:
            return

    def _stop_loop() -> None:
        state["active"] = False
        task = state.get("tick_task")
        state["tick_task"] = None
        if task is not None and callable(getattr(task, "cancel", None)):
            with contextlib.suppress(Exception):
                task.cancel()

    def _on_dismiss(_: object = None) -> None:
        _stop_loop()

    container = ft.Container(
        width=940,
        height=660,
        content=ft.Column(
            expand=True,
            spacing=10,
            controls=[
                ft.Row(
                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        ft.Column(
                            spacing=2,
                            tight=True,
                            controls=[
                                ft.Text(
                                    get_string("totp_title"),
                                    size=19,
                                    font_family=FONT_BOLD,
                                    color=COLORS["text_main"],
                                ),
                                subtitle_text,
                            ],
                        ),
                        header_actions_row,
                    ],
                ),
                tab_bar_wrap,
                feedback_text,
                body_host,
            ],
        ),
    )

    _render_shell(notify=False)

    dlg = ft.AlertDialog(
        modal=True,
        bgcolor=COLORS["card_bg"],
        shape=ft.RoundedRectangleBorder(radius=12),
        content_padding=ft.Padding.only(left=20, right=20, top=16, bottom=12),
        content=container,
        actions=[
            ft.OutlinedButton(
                get_string("close_btn"),
                height=34,
                style=OUTLINE_STYLE,
                on_click=lambda _: close(),
            )
        ],
        on_dismiss=_on_dismiss,
    )
    bind_responsive_dialog(page, dlg, container, base_width=940, base_height=660)
    close = show_modal_dialog(page, dlg, escape_on_release=True)

    if isinstance(page, ft.Page) and callable(getattr(page, "run_task", None)):
        with contextlib.suppress(Exception):
            state["tick_task"] = page.run_task(_tick_loop)

    return _stop_loop
