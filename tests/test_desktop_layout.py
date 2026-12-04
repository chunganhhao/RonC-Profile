"""Resizing keeps real controls and their actions instead of hiding profile data."""

import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import flet as ft
import pytest

from src.models.profile import Profile
from src.ui.components.content_area import build_content_area
from src.ui.components.profile_card import build_header_row, build_profile_card
from src.ui.theme import page as page_theme


@pytest.mark.parametrize(
    ("probe_output", "probe_error"),
    [(b"[]", None), (None, FileNotFoundError()), (None, subprocess.TimeoutExpired("osascript", 2))],
    ids=["no-display", "unavailable", "timeout"],
)
def test_macos_startup_without_appkit_or_work_area_probe(monkeypatch, probe_output, probe_error):
    monkeypatch.setitem(sys.modules, "AppKit", None)
    monkeypatch.setattr(page_theme, "sys", SimpleNamespace(platform="darwin"))
    page = SimpleNamespace(window=ft.Window())
    with patch("subprocess.check_output", return_value=probe_output, side_effect=probe_error):
        page_theme.configure_page(page)
    window = page.window
    assert (window.left, window.top) == (None, None)
    assert (window.width, window.height, window.min_width, window.min_height) == (
        1440,
        880,
        900,
        600,
    )


@pytest.mark.parametrize(
    ("work_area", "expected"),
    [
        ([[0, 30, 1600, 1088]], (80, 134, 1440, 880, 900, 600)),
        ([[72, 30, 800, 530]], (72, 30, 800, 530, 800, 530)),
    ],
    ids=["center", "clamp"],
)
def test_macos_startup_window_fits_the_work_area(monkeypatch, work_area, expected):
    monkeypatch.setitem(sys.modules, "AppKit", None)
    monkeypatch.setattr(page_theme, "sys", SimpleNamespace(platform="darwin"))
    page = SimpleNamespace(window=ft.Window())
    with patch("subprocess.check_output", return_value=json.dumps(work_area).encode()):
        page_theme.configure_page(page)
    window = page.window
    assert (
        window.left,
        window.top,
        window.width,
        window.height,
        window.min_width,
        window.min_height,
    ) == expected


def walk(control):
    yield control
    for child in getattr(control, "controls", []) or []:
        yield from walk(child)
    content = getattr(control, "content", None)
    if isinstance(content, ft.Control):
        yield from walk(content)


@pytest.mark.parametrize("width", [610, 890, 1150, 1359])
def test_resize_preserves_fields_selection_and_actions(width):
    clicked = []
    card = build_profile_card(
        Profile("Demo", engine="chrome", notes="Keep this note"),
        False,
        False,
        clicked.append,
        clicked.append,
        clicked.append,
        is_selected=True,
        on_select=clicked.append,
        on_edit_field=lambda *args: clicked.append(args),
    )
    ledger = card.content
    original = {id(c) for c in walk(ledger)}
    with patch.object(ft.Container, "update"):
        card.set_layout_width(width)
        assert (original - {id(ledger)}).issubset({id(c) for c in walk(card)})
        checkbox = next(c for c in walk(card) if isinstance(c, ft.Checkbox))
        assert checkbox.value
        checkbox.on_change(None)
        assert clicked == ["Demo"]
        identity, actions = card.content.controls[0].controls
        assert identity.col == (7 if width >= 820 else 12)
        assert actions.col == (5 if width >= 820 else 12)
        compact = card.content
        card.set_layout_width(width - 1)
        assert card.content is compact
        card.set_layout_width(1700)
        assert card.content is ledger
        assert {id(c) for c in walk(ledger)} == original


def test_compact_header_keeps_select_all():
    clicked = []
    header = build_header_row(False, False, clicked.append)
    ledger = header.content
    with patch.object(ft.Container, "update"):
        header.set_layout_width(610, header=True)
        next(c for c in walk(header) if isinstance(c, ft.Checkbox)).on_change(None)
        assert clicked == [True]
        header.set_layout_width(1700, header=True)
        assert header.content is ledger


def test_refreshed_rows_start_in_measured_layout_without_a_ledger_flash():
    with patch.object(ft.Container, "update") as update:
        card = build_profile_card(
            Profile("Demo", engine="chrome"),
            False,
            False,
            lambda _: None,
            lambda _: None,
            lambda _: None,
            layout_width=610,
        )
        assert isinstance(card.content, ft.Column)
        compact = card.content
        update.assert_not_called()
        card.set_layout_width(610)
        assert card.content is compact
        update.assert_not_called()


def test_workspace_fits_viewport_instead_of_forcing_horizontal_scroll():
    area = build_content_area(ft.Text(""), ft.Column(), ft.IconButton(), ft.IconButton(), ft.Text())
    controls = {getattr(c, "key", None): c for c in walk(area)}
    table = controls["profiles_table_container"]
    with patch.object(ft.Container, "update"):
        for width in (610, 890, 1150, 1700, 890):
            controls["profiles_sheet_container"].on_size_change(SimpleNamespace(width=width))
            assert table.width == width - 2


def test_sheet_batches_responsive_changes_for_200_rows():
    def noop(_):
        pass

    cards = [
        build_profile_card(
            Profile(f"Demo {i}", engine="chrome"),
            False,
            False,
            noop,
            noop,
            noop,
            layout_width=610,
        )
        for i in range(200)
    ]
    header = build_header_row(False, False, noop, layout_width=610)
    measured_widths = []
    area = build_content_area(
        ft.Text(""),
        ft.Column(controls=cards),
        ft.IconButton(),
        ft.IconButton(),
        ft.Text(),
        header_slot=ft.Container(content=header),
        initial_table_width=610,
        on_table_resize=measured_widths.append,
    )
    controls = {getattr(c, "key", None): c for c in walk(area)}
    table = controls["profiles_table_container"]
    sheet = controls["profiles_sheet_container"]
    assert all(row.on_size_change is None for row in [header, *cards])

    compact = [card.content for card in cards]
    compact_header = header.content
    with patch.object(ft.Container, "update", autospec=True) as update:
        sheet.on_size_change(SimpleNamespace(width=652))
        update.assert_called_once_with(table)
        assert all(card.content is layout for card, layout in zip(cards, compact, strict=True))
        update.reset_mock()

        sheet.on_size_change(SimpleNamespace(width=652))
        update.assert_not_called()
        assert measured_widths == [650, 650]

        sheet.on_size_change(SimpleNamespace(width=1092))
        update.assert_called_once_with(table)
        assert header.content is compact_header
        assert all(card.content.controls[1].controls[0].col == 3 for card in cards)
        update.reset_mock()

        sheet.on_size_change(SimpleNamespace(width=1402))
        update.assert_called_once_with(table)
        assert all(isinstance(row.content, ft.Row) for row in [header, *cards])


def test_profile_dialog_reflows_without_losing_draft():
    from src.ui.dialogs.profile import open_profile_dialog

    page = SimpleNamespace(width=900, height=600, on_resize=None, update=lambda: None)
    shown = []
    page.show_dialog = shown.append
    open_profile_dialog(page, None, lambda *args, **kwargs: None)
    dialog = shown[0]
    field = next(c for c in walk(dialog.content) if isinstance(c, ft.TextField))
    field.value = "Unsaved layout draft"
    original_fields = [id(c) for c in walk(dialog.content) if isinstance(c, ft.TextField)]
    for width in (1440, 900, 1180, 900):
        page.width = width
        page.on_resize(None)
        assert [
            id(c) for c in walk(dialog.content) if isinstance(c, ft.TextField)
        ] == original_fields
        assert field.value == "Unsaved layout draft"


def test_tag_colors_adapt_to_theme_mode():
    from src.ui.components.profile_card import _tag_colors
    from src.ui.theme.colors import current_theme_mode, set_theme_mode
    from src.ui.theme.styles import refresh_styles

    orig = current_theme_mode()
    try:
        set_theme_mode("dark")
        refresh_styles()
        dark_pair = _tag_colors("Gmail")
        set_theme_mode("light")
        refresh_styles()
        light_pair = _tag_colors("Gmail")
        assert len(dark_pair) == 3 and len(light_pair) == 3
        assert dark_pair != light_pair
    finally:
        set_theme_mode(orig)
        refresh_styles()


def test_profile_row_accent_borders_for_running_and_selected():
    from src.ui.theme.colors import COLORS

    running_row = build_profile_card(
        Profile("Run", engine="chrome"),
        False,
        True,
        lambda _: None,
        lambda _: None,
        lambda _: None,
    )
    assert running_row.bgcolor == COLORS["live_tint"]
    assert running_row.border.left.width == 3
    assert running_row.border.left.color == COLORS["live"]

    selected_row = build_profile_card(
        Profile("Sel", engine="camoufox"),
        False,
        False,
        lambda _: None,
        lambda _: None,
        lambda _: None,
        is_selected=True,
    )
    assert selected_row.bgcolor == COLORS["card_selected_bg"]
    assert selected_row.border.left.width == 3
    assert selected_row.border.left.color == COLORS["card_selected_border"]


def test_content_area_has_single_refresh_button():
    area = build_content_area(
        ft.Text(""),
        ft.Column(),
        ft.IconButton(),
        ft.IconButton(),
        ft.Text("1 / 1"),
        on_refresh=lambda _: None,
    )
    controls = list(walk(area))
    header_refresh = [c for c in controls if getattr(c, "key", None) == "header_refresh_btn"]
    assert len(header_refresh) == 1
    toolbar = next(c for c in controls if getattr(c, "key", None) == "profiles_toolbar")
    toolbar_refresh = [
        c
        for c in walk(toolbar)
        if isinstance(c, ft.IconButton) and c.icon == ft.Icons.REFRESH_ROUNDED
    ]
    assert toolbar_refresh == []


def test_redesigned_launch_button_zero_phantom_style_ops():
    import msgpack
    from flet.controls.object_patch import ObjectPatch
    from flet.messaging.protocol import configure_encode_object_for_msgpack

    from src.ui.components.launch_button import build_launch_button
    from src.ui.theme.styles import StableButton

    enc = configure_encode_object_for_msgpack(ft.BaseControl)
    for loading, running in ((False, False), (False, True)):
        btn = build_launch_button("Demo", loading, running, lambda _: None)
        assert isinstance(btn, StableButton)
        p0, _, _ = ObjectPatch.from_diff(None, btn, control_cls=ft.BaseControl)
        msgpack.packb(p0.to_message(), default=enc)
        btn.before_update()
        patch, _, _ = ObjectPatch.from_diff(btn, btn, control_cls=ft.BaseControl)
        assert patch.patch == []


def test_launch_button_wcag_aa_contrast_all_presets_and_states():
    from src.ui.components.launch_button import build_launch_button
    from src.ui.theme.colors import (
        ACCENT_PRESETS,
        current_accent_color,
        current_theme_mode,
        set_accent_color,
        set_theme_mode,
    )
    from src.ui.theme.styles import StableButton, refresh_styles

    def _rel_luminance(hex_color: str) -> float:
        h = hex_color.lstrip("#")
        channels = [int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
        linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    def _contrast(fg: str, bg: str) -> float:
        l1, l2 = sorted((_rel_luminance(fg), _rel_luminance(bg)), reverse=True)
        return (l1 + 0.05) / (l2 + 0.05)

    orig_mode, orig_accent = current_theme_mode(), current_accent_color()
    try:
        for preset, modes in ACCENT_PRESETS.items():
            for mode in ("light", "dark"):
                tokens = modes[mode]
                default_cr = _contrast(tokens["launch_fg"], tokens["launch_bg"])
                hover_cr = _contrast(tokens["launch_hover_fg"], tokens["launch_hover_bg"])
                assert default_cr >= 4.5, f"{preset}/{mode} default contrast {default_cr:.2f} < 4.5"
                assert hover_cr >= 4.5, f"{preset}/{mode} hover contrast {hover_cr:.2f} < 4.5"

                set_theme_mode(mode)
                set_accent_color(preset)
                refresh_styles()
                btn = build_launch_button("ContrastDemo", False, False, lambda _: None)
                assert isinstance(btn, StableButton)
                assert btn.style.bgcolor[ft.ControlState.HOVERED] == tokens["launch_hover_bg"]
                assert btn.style.color[ft.ControlState.HOVERED] == tokens["launch_hover_fg"]
    finally:
        set_theme_mode(orig_mode)
        set_accent_color(orig_accent)
        refresh_styles()


def test_header_toast_banner_is_compact_animated_and_semantic(tmp_path, monkeypatch):
    from src.core import config as app_config
    from src.core.container import Container
    from src.services.profile import manager as pm_mod
    from src.ui.app import App, _infer_toast_level
    from src.ui.theme.colors import (
        COLORS,
        current_theme_mode,
        set_theme_mode,
    )
    from src.ui.theme.styles import refresh_styles

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "PROXY_POOL_FILE", str(tmp_path / "proxies.json"))
    monkeypatch.setattr(app_config, "WARMING_FILE", str(tmp_path / "warming.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_FILE", str(tmp_path / "extensions.json"))
    monkeypatch.setattr(app_config, "EXTENSIONS_DIR", str(tmp_path / "extensions"))
    monkeypatch.setattr(app_config, "PREFERENCES_FILE", str(tmp_path / "preferences.json"))

    def _rel_luminance(hex_color: str) -> float:
        h = hex_color.lstrip("#")
        channels = [int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
        linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    def _contrast(fg: str, bg: str) -> float:
        l1, l2 = sorted((_rel_luminance(fg), _rel_luminance(bg)), reverse=True)
        return (l1 + 0.05) / (l2 + 0.05)

    orig_mode = current_theme_mode()
    try:
        for mode in ("dark", "light"):
            set_theme_mode(mode)
            refresh_styles()
            assert _contrast(COLORS["error_ink"], COLORS["error_tint"]) >= 4.5
            assert _contrast(COLORS["live_ink"], COLORS["live_tint"]) >= 4.5
            assert _contrast(COLORS["warn_text"], COLORS["warn_tint"]) >= 4.5
            assert _contrast(COLORS["text_sub"], COLORS["card_bg"]) >= 4.5

        set_theme_mode("dark")
        refresh_styles()
        app = App(Container())
        app.preferences_file = str(tmp_path / "preferences.json")
        page = SimpleNamespace(
            controls=[],
            services=[],
            window=SimpleNamespace(full_screen=False, maximized=False, minimized=False),
            update=lambda: None,
            run_task=lambda *a, **kw: None,
        )
        page.add = page.controls.append
        app.page = page
        app._file_picker = None
        app._build_ui()

        stack = next(
            c
            for c in walk(page.controls[0])
            if isinstance(c, ft.Stack) and app._toast_banner in walk(c)
        )
        positioned = stack.controls[1]
        assert positioned.left == positioned.right == 0
        assert positioned.alignment == ft.Alignment.CENTER_LEFT
        assert app._toast_text.expand is True
        assert app._toast_text.expand_loose is True
        assert app._toast_text.max_lines == 1
        assert app._toast_banner.animate_opacity is not None
        assert app._toast_banner.animate_offset is not None
        assert app._toast_banner.animate_scale is not None

        assert (
            _infer_toast_level(
                "[Notion] Proxy authentication failed (407) for http://1.2.3.4:50100"
            )
            == "error"
        )
        assert _infer_toast_level("[chunganhao] Proxy working. IP: 199.7.142.171") == "success"
        assert (
            _infer_toast_level("Skipped 2 running profile(s); stop them before deleting")
            == "warning"
        )
        assert _infer_toast_level("Launching Demo...") == "info"
        assert _infer_toast_level("Launching ErrorProfile...") == "info"
        assert _infer_toast_level("Stopping ErrorProfile...") == "info"
        assert _infer_toast_level("Session ended: ErrorProfile") == "info"
        assert _infer_toast_level("[warming] failed to start") == "error"
        assert _infer_toast_level("[ErrorProfile] LAUNCH_FAILED: boom") == "error"
        assert _infer_toast_level("Created: ErrorProfile") == "success"

        app._log("[Notion] Proxy authentication failed (407) for http://66.93.164.242:50100")
        assert app._toast_banner.visible is True
        assert app.refs.content_subtitle.visible is False
        assert app._toast_banner.bgcolor == COLORS["error_tint"]
        assert app._toast_text.color == COLORS["error_ink"]
        assert app._toast_icon.name == ft.Icons.ERROR_ROUNDED
        assert app._toast_icon.color == COLORS["error"]

        dismiss_btn = next(
            c
            for c in walk(app._toast_banner)
            if getattr(c, "key", None) == "action_toast_dismiss_btn"
        )
        dismiss_btn.on_click(None)
        assert app._toast_banner.visible is False
        assert app.refs.content_subtitle.visible is True
    finally:
        set_theme_mode(orig_mode)
        refresh_styles()


def test_status_cell_hides_ago_while_running_and_shows_aligned_stopped_timer():
    import time

    from src.ui.theme.colors import COLORS, FONT_MEDIUM

    prof = Profile("TimerProf", engine="chrome", last_launched_at=time.time() - 3600)
    running_card = build_profile_card(
        prof,
        False,
        True,
        lambda _: None,
        lambda _: None,
        lambda _: None,
        since="20:16",
    )
    assert not any(
        getattr(c, "key", None) == "status_last_launched_TimerProf" for c in walk(running_card)
    )
    since_text = next(
        c for c in walk(running_card) if isinstance(c, ft.Text) and c.value == "20:16"
    )
    assert since_text.color == COLORS["live_ink"]

    stopping_card = build_profile_card(
        prof,
        False,
        True,
        lambda _: None,
        lambda _: None,
        lambda _: None,
        is_stopping=True,
    )
    assert not any(
        getattr(c, "key", None) == "status_last_launched_TimerProf" for c in walk(stopping_card)
    )

    stopped_prof = Profile(
        "TimerProf",
        engine="chrome",
        last_launched_at=time.time() - 7200,
        last_stopped_at=time.time() - 20,
    )
    stopped_card = build_profile_card(
        stopped_prof,
        False,
        False,
        lambda _: None,
        lambda _: None,
        lambda _: None,
    )
    sub = next(
        c for c in walk(stopped_card) if getattr(c, "key", None) == "status_last_launched_TimerProf"
    )
    assert sub.font_family == FONT_MEDIUM
    assert sub.color == COLORS["text_sub"]
    assert (
        "last_stopped" in (sub.tooltip or "").lower()
        or "20" in (sub.tooltip or "")
        or ":" in (sub.tooltip or "")
    )


def test_proxy_badge_shows_geo_hint_only_when_live_ok():
    prof = Profile("GeoProf", proxy="http://user:pass@199.7.142.171:8080", engine="chrome")
    ok_card = build_profile_card(
        prof,
        False,
        False,
        lambda _: None,
        lambda _: None,
        lambda _: None,
        on_check_proxy=lambda _: None,
        proxy_check_state=("ok", "Proxy working. IP: 199.7.142.171"),
        proxy_geo=(
            "US · en-US",
            "Exit IP: 199.7.142.171 · Location: US · Timezone: America/Los_Angeles · Language: en-US",
        ),
    )
    geo_hint = next(c for c in walk(ok_card) if getattr(c, "key", None) == "proxy_geo_hint_GeoProf")
    geo_text = next(c for c in walk(geo_hint) if isinstance(c, ft.Text))
    assert geo_text.value == "US · en-US"
    assert "user" not in geo_text.value and "pass" not in geo_text.value

    fail_card = build_profile_card(
        prof,
        False,
        False,
        lambda _: None,
        lambda _: None,
        lambda _: None,
        on_check_proxy=lambda _: None,
        proxy_check_state=("fail", "Proxy authentication failed (407)"),
        proxy_geo=("US · en-US", "ignored"),
    )
    assert not any(getattr(c, "key", None) == "proxy_geo_hint_GeoProf" for c in walk(fail_card))
