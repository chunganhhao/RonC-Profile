"""Field-specific native editors use local drafts and the existing commit callback."""

import unicodedata
from types import SimpleNamespace
from weakref import ref

import flet as ft
import pytest

from src.models.profile import Profile
from src.ui.components.profile_card import build_profile_card
from src.ui.dialogs.profile_field import open_profile_field_dialog


class Page:
    def __init__(self):
        self.dialog = None
        self.closed = False

    def show_dialog(self, dialog):
        dialog.open = True
        self.dialog = dialog
        self.dialog_stack = ft.Column(controls=[dialog])
        dialog._parent = ref(self.dialog_stack)

    def pop_dialog(self):
        self.dialog.open = False
        self.closed = True

    def update(self):
        pass


@pytest.mark.parametrize("field_editor", [False, True])
def test_rename_warming_save_error_is_localized(monkeypatch, field_editor):
    from src.core.strings import get_string
    from src.services.warming.scheduler import WarmingTargetSaveError
    from src.ui.actions import profile as profile_actions
    from src.ui.app import App
    from src.ui.dialogs import profile_field

    def reject(*_args, **_kwargs):
        raise WarmingTargetSaveError("read-only warming store")

    profile = Profile(name="Before")
    pm = SimpleNamespace(
        profiles={profile.name: profile},
        update_profile=reject,
        patch_profile=reject,
        list_profiles=lambda: [profile],
    )
    bl = SimpleNamespace(is_running=lambda _: False)
    callbacks = []
    if field_editor:

        def capture(_page, _profile, _field, save, **_kwargs):
            callbacks.append(save)

        monkeypatch.setattr(profile_field, "open_profile_field_dialog", capture)
        App._on_edit_field(SimpleNamespace(pm=pm, bl=bl, page=Page()), profile.name, "name")
        error = callbacks[0]("After")
    else:

        def capture(_page, _ps, save, *_args, **_kwargs):
            callbacks.append(save)

        monkeypatch.setattr(profile_actions, "open_profile_dialog", capture)
        profile_actions.edit_profile(Page(), profile.name, pm, bl, None, None, None)
        error = callbacks[0]("After", "", "linux", "", "", "chrome")
    assert error == get_string("warming_rename_save_error")


@pytest.mark.parametrize("editor", ["create", "full", "inline"])
def test_unicode_name_conflict_keeps_desktop_editor_open(tmp_path, monkeypatch, editor):
    from src.core.strings import get_string
    from src.services.profile import manager
    from src.ui.actions import profile as profile_actions
    from src.ui.app import App
    from src.ui.dialogs import profile_field

    monkeypatch.setattr(manager, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(manager, "DATA_DIR", str(tmp_path / "data"))
    pm = manager.ProfileManager()
    assert pm.add_profile("Mẫu", "", "macos", engine="chrome")
    if editor != "create":
        assert pm.add_profile("Other", "", "macos", engine="chrome")
    alias = unicodedata.normalize("NFD", "Mẫu")
    before = list(pm.profiles)
    bl = SimpleNamespace(is_running=lambda _: False)
    errors = []
    page = Page()

    def capture(_page, _ps, save, *_args, **_kwargs):
        errors.append(save(alias, "", "macos", "", "", "chrome"))

    def capture_inline(_page, _profile, _field, save, **_kwargs):
        errors.append(save(alias))

    monkeypatch.setattr(profile_actions, "open_profile_dialog", capture)
    monkeypatch.setattr(profile_actions.chrome_prefetch, "unsupported_reason", lambda: None)
    monkeypatch.setattr(profile_actions.chrome_prefetch, "start", lambda *_: None)
    monkeypatch.setattr(profile_field, "open_profile_field_dialog", capture_inline)
    if editor == "create":
        profile_actions.add_profile(page, pm, None, lambda _: None, lambda: None)
    elif editor == "full":
        profile_actions.edit_profile(page, "Other", pm, bl, None, lambda _: None, lambda: None)
    else:
        stub = SimpleNamespace(pm=pm, bl=bl, page=page)
        App._on_edit_field(stub, "Other", "name")

    assert errors == [get_string("profile_exists" if editor == "create" else "update_failed")]
    assert list(pm.profiles) == before


def walk(control):
    yield control
    for child in getattr(control, "controls", []) or []:
        yield from walk(child)
    content = getattr(control, "content", None)
    if content is not None and not isinstance(content, str):
        yield from walk(content)


def test_full_editor_preserves_peer_recovery_email_and_permits_clearing(tmp_path, monkeypatch):
    from src.core.strings import get_string
    from src.services.profile import manager
    from src.ui.actions.profile import edit_profile

    monkeypatch.setattr(manager, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(manager, "DATA_DIR", str(tmp_path / "data"))
    pm = manager.ProfileManager()
    assert pm.add_profile(
        "Fixture", "", "macos", engine="chrome", recovery_email="before@example.test"
    )
    peer = manager.ProfileManager()
    page = Page()
    bl = SimpleNamespace(is_running=lambda _: False)

    def open_editor():
        edit_profile(page, "Fixture", pm, bl, None, lambda _: None, lambda: None)

    def field(hint):
        return next(c for c in walk(page.dialog) if getattr(c, "hint_text", None) == hint)

    def save():
        name = next(c for c in walk(page.dialog) if getattr(c, "value", None) == "Fixture")
        name.on_submit(None)
        assert page.closed

    open_editor()
    assert peer.patch_profile("Fixture", recovery_email="peer@example.test")
    assert pm.list_profiles()[0].recovery_email == "peer@example.test"
    field(get_string("notes_hint")).value = "Edited notes"
    save()
    assert pm.profiles["Fixture"].notes == "Edited notes"
    assert pm.profiles["Fixture"].recovery_email == "peer@example.test"

    page.closed = False
    open_editor()
    field(get_string("recovery_email_hint")).value = ""
    save()
    assert pm.profiles["Fixture"].recovery_email is None


def test_full_editor_preserves_peer_webrtc_and_permits_toggling(tmp_path, monkeypatch):
    from src.core.strings import get_string
    from src.services.profile import manager
    from src.ui.actions.profile import edit_profile

    monkeypatch.setattr(manager, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(manager, "DATA_DIR", str(tmp_path / "data"))
    pm = manager.ProfileManager()
    assert pm.add_profile("Fixture", "", "macos", engine="chrome")
    peer = manager.ProfileManager()
    page = Page()
    bl = SimpleNamespace(is_running=lambda _: False)

    def open_editor():
        edit_profile(page, "Fixture", pm, bl, None, lambda _: None, lambda: None)

    def field(hint):
        return next(c for c in walk(page.dialog) if getattr(c, "hint_text", None) == hint)

    def webrtc_control():
        return next(
            c
            for c in walk(page.dialog)
            if isinstance(c, ft.Dropdown) and {o.key for o in c.options} == {"proxy", "disable"}
        )

    def save():
        name = next(c for c in walk(page.dialog) if getattr(c, "value", None) == "Fixture")
        name.on_submit(None)
        assert page.closed

    open_editor()
    assert peer.patch_profile("Fixture", webrtc_mode="disable")
    assert pm.list_profiles()[0].webrtc_mode == "disable"
    field(get_string("notes_hint")).value = "Edited notes"
    save()
    assert pm.profiles["Fixture"].notes == "Edited notes"
    assert pm.profiles["Fixture"].webrtc_mode == "disable"

    page.closed = False
    open_editor()
    webrtc = webrtc_control()
    assert webrtc.value == "disable"
    webrtc.value = "proxy"
    save()
    assert pm.profiles["Fixture"].webrtc_mode == "proxy"


def test_full_editor_saves_fingerprint_with_its_os(tmp_path, monkeypatch):
    from src.services.browser.fingerprint import load_saved_fingerprint
    from src.services.profile import manager
    from src.ui.actions.profile import edit_profile
    from src.ui.dialogs import profile as dialog

    data_dir = tmp_path / "data"
    monkeypatch.setattr(manager, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(manager, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(dialog, "DATA_DIR", str(data_dir))
    pm = manager.ProfileManager()
    assert pm.add_profile("Fixture", "", "macos")
    profile_dir = str(data_dir / "Fixture")
    assert load_saved_fingerprint(profile_dir) is None
    peer = manager.ProfileManager()
    page = Page()
    bl = SimpleNamespace(is_running=lambda _: False)
    edit_profile(page, "Fixture", pm, bl, None, lambda _: None, lambda: None)
    assert peer.patch_profile("Fixture", os_type="linux")
    assert pm.list_profiles()[0].os_type == "linux"

    name = next(c for c in walk(page.dialog) if getattr(c, "value", None) == "Fixture")
    name.on_submit(None)
    assert page.closed
    saved_os, fingerprint = load_saved_fingerprint(profile_dir)
    assert (pm.profiles["Fixture"].os_type, saved_os, fingerprint["navigator"]["platform"]) == (
        "macos",
        "macos",
        "MacIntel",
    )


@pytest.mark.parametrize("quick_paste", [False, True])
def test_full_editor_only_quick_paste_replacement_clears_peer_credentials(
    tmp_path, monkeypatch, quick_paste
):
    from src.services.profile import manager
    from src.ui.actions.profile import edit_profile

    monkeypatch.setattr(manager, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(manager, "DATA_DIR", str(tmp_path / "data"))
    pm = manager.ProfileManager()
    assert pm.add_profile("Fixture", "", "macos", engine="chrome", account_uid="old@example.test")
    peer = manager.ProfileManager()
    page = Page()
    bl = SimpleNamespace(is_running=lambda _: False)
    edit_profile(page, "Fixture", pm, bl, None, lambda _: None, lambda: None)
    assert peer.patch_profile(
        "Fixture",
        account_password="fixture-password",
        two_fa_secret="JBSWY3DPEHPK3PXP",
        recovery_email="old-recovery@example.test",
        backup_codes="1111 0001",
    )
    assert pm.list_profiles()[0].account_password == "fixture-password"

    hint = "uid|password|2FA_SECRET|note" if quick_paste else "user@gmail.com / 100089..."
    account_field = next(c for c in walk(page.dialog) if getattr(c, "hint_text", None) == hint)
    account_field.value = "new@example.test"
    if quick_paste:
        account_field.on_submit(None)
    name = next(c for c in walk(page.dialog) if getattr(c, "value", None) == "Fixture")
    name.on_submit(None)
    assert page.closed
    saved = pm.profiles["Fixture"]
    assert saved.account_uid == "new@example.test"
    expected = (
        (None, None, None, None)
        if quick_paste
        else ("fixture-password", "JBSWY3DPEHPK3PXP", "old-recovery@example.test", "1111 0001")
    )
    assert (
        saved.account_password,
        saved.two_fa_secret,
        saved.recovery_email,
        saved.backup_codes,
    ) == expected


@pytest.mark.parametrize("initial,target", [("light", "dark"), ("dark", "light")])
def test_chromium_warning_uses_current_theme(initial, target):
    from src.core.strings import get_string
    from src.ui.dialogs.profile import open_profile_dialog
    from src.ui.theme.colors import COLORS, current_theme_mode, set_theme_mode
    from src.ui.theme.styles import refresh_styles

    previous = current_theme_mode()
    try:
        set_theme_mode(initial)
        refresh_styles()
        set_theme_mode(target)
        refresh_styles()
        page = Page()
        open_profile_dialog(page, None, lambda *args, **kwargs: None)
        warning = next(
            c
            for c in walk(page.dialog.content)
            if c.__class__.__name__ == "Container"
            and any(
                getattr(child, "value", None) == get_string("engine_chrome_note")
                for child in getattr(getattr(c, "content", None), "controls", [])
            )
        )
        assert warning.bgcolor == COLORS["warn_tint"]
    finally:
        set_theme_mode(previous)
        refresh_styles()


def test_chrome_m2_desktop_cpu_picker_uses_chip_options(monkeypatch):
    from chrome_engine.persona import generate
    from src.services.browser import fingerprint
    from src.ui.dialogs.profile import open_profile_dialog

    persona = generate("macos", seed=495, coherence_026=True).to_json()
    persona["hardware_concurrency"] = 14
    monkeypatch.setattr(fingerprint, "load_saved_chrome_persona", lambda _: persona)
    page = Page()
    open_profile_dialog(
        page, None, lambda *_args: None, Profile("m2", engine="chrome", os_type="macos")
    )
    cpu = next(
        control
        for control in walk(page.dialog)
        if isinstance(control, ft.Dropdown) and any(option.key == "8" for option in control.options)
    )
    assert [option.key for option in cpu.options] == ["8"]
    assert cpu.value == "8"


def test_chrome_windows_desktop_cpu_picker_scopes_to_slot(monkeypatch):
    from chrome_engine.persona import generate, windows_cpu_counts_for_seed
    from src.services.browser import fingerprint
    from src.ui.dialogs.profile import open_profile_dialog

    # Seed 6 -> slot 6 (Intel UHD 620: allowed cores [4, 8])
    persona = generate("windows", seed=6, coherence_026=True).to_json()
    persona["hardware_concurrency"] = 20
    monkeypatch.setattr(fingerprint, "load_saved_chrome_persona", lambda _: persona)
    page = Page()
    open_profile_dialog(
        page, None, lambda *_args: None, Profile("win-uhd", engine="chrome", os_type="windows")
    )
    expected = [str(c) for c in windows_cpu_counts_for_seed(6)]
    cpu = next(
        control
        for control in walk(page.dialog)
        if isinstance(control, ft.Dropdown)
        and any(option.key == expected[0] for option in control.options)
    )
    assert [option.key for option in cpu.options] == expected
    assert "override" in (cpu.tooltip or "").lower()


def test_chrome_m4_desktop_cpu_picker_scopes_to_device_model(monkeypatch):
    from chrome_engine.persona import generate
    from src.services.browser import fingerprint
    from src.ui.dialogs.profile import open_profile_dialog

    # Seed 39 maps to slot [0] Apple M4 (slot cores: 8, 10).
    # MacBook Pro 14 (M4) supports only 10 cores; iMac 24 (M4) supports 8 and 10.
    mbp = generate("macos", seed=39, coherence_026=True).to_json()
    mbp["device_model"] = "MacBook Pro 14 (M4)"
    mbp["hardware_concurrency"] = 10
    monkeypatch.setattr(fingerprint, "load_saved_chrome_persona", lambda _: mbp)
    page1 = Page()
    open_profile_dialog(
        page1, None, lambda *_args: None, Profile("m4-mbp", engine="chrome", os_type="macos")
    )
    cpu1 = next(
        control
        for control in walk(page1.dialog)
        if isinstance(control, ft.Dropdown) and any(o.key == "10" for o in control.options)
    )
    assert [o.key for o in cpu1.options] == ["10"]

    imac = dict(mbp)
    imac["device_model"] = "iMac 24 (M4)"
    monkeypatch.setattr(fingerprint, "load_saved_chrome_persona", lambda _: imac)
    page2 = Page()
    open_profile_dialog(
        page2, None, lambda *_args: None, Profile("m4-imac", engine="chrome", os_type="macos")
    )
    cpu2 = next(
        control
        for control in walk(page2.dialog)
        if isinstance(control, ft.Dropdown) and any(o.key == "10" for o in control.options)
    )
    assert [o.key for o in cpu2.options] == ["8", "10"]

    # Legacy out-of-model saved override on MacBook Pro 14 (M4): picker keeps only ["10"],
    # while summary + tooltip clearly surface the saved override and untouched Save preserves it.
    mbp_override = dict(mbp)
    mbp_override["hardware_concurrency"] = 8
    monkeypatch.setattr(fingerprint, "load_saved_chrome_persona", lambda _: mbp_override)
    page3 = Page()
    saved_calls: list[dict] = []
    open_profile_dialog(
        page3,
        None,
        lambda *_args, **kwargs: saved_calls.append(kwargs),
        Profile("m4-mbp-ovr", engine="chrome", os_type="macos"),
    )
    cpu3 = next(
        control
        for control in walk(page3.dialog)
        if isinstance(control, ft.Dropdown) and any(o.key == "10" for o in control.options)
    )
    assert [o.key for o in cpu3.options] == ["10"]
    assert cpu3.value == "10"
    assert cpu3.tooltip and "Saved override: 8 Cores" in cpu3.tooltip
    texts3 = [
        c.value for c in walk(page3.dialog) if isinstance(c, ft.Text) and isinstance(c.value, str)
    ]
    assert any("8 Cores (saved override; picker applies 10 if edited)" in t for t in texts3), texts3

    save_btn3 = next(c for c in walk(page3.dialog.actions[-1]) if isinstance(c, ft.Button))
    save_btn3.on_click(None)
    assert len(saved_calls) == 1
    assert saved_calls[0]["initial_fingerprint"] is None


def test_native_field_dialog_changes_name_not_account():
    page, saved = Page(), []
    profile = Profile("old", account_uid="fixed@example.test")
    open_profile_field_dialog(page, profile, "name", lambda value: saved.append(value))
    field = next(c for c in walk(page.dialog.content) if c.__class__.__name__ == "TextField")
    field.value = "new"
    page.dialog.actions[-1].on_click(None)
    assert saved == ["new"] and page.closed
    assert profile.name == "old" and profile.account_uid == "fixed@example.test"


def test_cancel_and_save_error_preserve_draft():
    page = Page()
    profile = Profile("fixture", notes="before")
    open_profile_field_dialog(page, profile, "notes", lambda _: "Store busy")
    field = next(c for c in walk(page.dialog.content) if c.__class__.__name__ == "TextField")
    field.value = "after"
    page.dialog.actions[-1].on_click(None)
    assert not page.closed and profile.notes == "before"
    assert any(getattr(c, "value", None) == "Store busy" for c in walk(page.dialog.content))
    page.dialog.actions[0].on_click(None)
    assert page.closed and profile.notes == "before"


@pytest.mark.parametrize("value", ["", "0", "-1", "1.5", "1000001"])
def test_order_rejects_invalid_values(value):
    page, saved = Page(), []
    open_profile_field_dialog(page, Profile("fixture"), "display_order", saved.append)
    field = next(c for c in walk(page.dialog.content) if c.__class__.__name__ == "TextField")
    field.value = value
    page.dialog.actions[-1].on_click(None)
    assert not page.closed and saved == []


@pytest.mark.parametrize(
    ("row_index", "display_order", "draft", "expected"),
    [
        (1, None, "1", []),
        (5, 5, "5", []),
        (3, 5, "5", []),
        (3, 5, "05", []),
        (1, None, "2", [2]),
    ],
    ids=[
        "fallback-id-unchanged",
        "explicit-id-in-position",
        "explicit-id-out-of-position",
        "normalized-id-unchanged",
        "id-changed",
    ],
)
def test_order_submission_only_saves_a_changed_id(row_index, display_order, draft, expected):
    page, saved = Page(), []
    profile = Profile("Bravo", engine="chrome", display_order=display_order)
    open_profile_field_dialog(page, profile, "display_order", saved.append, row_index=row_index)
    field = next(c for c in walk(page.dialog.content) if c.__class__.__name__ == "TextField")
    assert field.value == str(display_order or row_index)
    field.value = draft
    page.dialog.actions[-1].on_click(None)
    assert page.closed and saved == expected


def test_tags_are_local_and_removable():
    page, saved = Page(), []
    p = Profile("fixture", group="Gmail")
    open_profile_field_dialog(page, p, "tags", saved.append)
    controls = list(walk(page.dialog.content))
    field = next(c for c in controls if c.__class__.__name__ == "TextField")
    field.value = "AGY"
    field.on_submit(None)
    remove = next(
        c for c in walk(page.dialog.content) if getattr(c, "tooltip", None) == "Remove Gmail"
    )
    remove.on_click(None)
    assert p.group == "Gmail" and not p.tags
    page.dialog.actions[-1].on_click(None)
    assert saved == [["AGY"]]


def test_card_exposes_copy_and_five_field_editors():
    clicked = []
    p = Profile("fixture", account_uid="user@example.test")
    card = build_profile_card(
        p,
        False,
        False,
        lambda _: None,
        lambda _: None,
        lambda _: None,
        on_copy_user=lambda n: clicked.append(n),
        on_edit_field=lambda n, f, i: clicked.append((n, f, i)),
    )
    buttons = [c for c in walk(card) if c.__class__.__name__ == "IconButton"]
    edits = [
        c
        for c in buttons
        if getattr(c, "icon_size", None) == 14 and c.width == 28 and c.height == 36
    ]
    assert len(edits) == 5
    for button in edits:
        button.on_click(SimpleNamespace())
    assert {v[1] for v in clicked} == {"name", "display_order", "tags", "proxy", "notes"}
    copy = next(c for c in buttons if c.height == 28)
    copy.on_click(None)
    assert clicked[-1] == "fixture"


@pytest.mark.parametrize(("engine", "label"), [("camoufox", "Camoufox"), ("chrome", "Chrome")])
def test_card_engine_badge_does_not_wrap(engine, label):
    card = build_profile_card(
        Profile("fixture", engine=engine),
        False,
        False,
        lambda _: None,
        lambda _: None,
        lambda _: None,
        on_edit_field=lambda *_: None,
    )
    engine_badge = next(c for c in walk(card) if getattr(c, "value", None) == label)
    assert engine_badge.no_wrap


def test_card_active_feedback_renders_checkmarks():
    import flet as ft

    from src.ui.theme.colors import COLORS

    p = Profile(
        "fixture",
        account_uid="user@example.test",
        account_password="pw",
        two_fa_secret="JBSWY3DPEHPK3PXP",
    )
    card = build_profile_card(
        p,
        False,
        False,
        lambda _: None,
        lambda _: None,
        lambda _: None,
        on_copy_user=lambda _: None,
        on_copy_pass=lambda _: None,
        on_copy_2fa=lambda _: None,
        on_edit_field=lambda *_: None,
        active_feedback={"copy_user", "copy_pass", "copy_2fa", "edit_name", "edit_profile"},
    )
    buttons = [c for c in walk(card) if c.__class__.__name__ == "IconButton"]
    checked = [
        b for b in buttons if b.icon == ft.Icons.CHECK_ROUNDED and b.icon_color == COLORS["live"]
    ]
    assert len(checked) == 5


def test_appearance_dialog_switches_language_theme_and_hallmark_accent():
    from src.core.strings import current_language, set_language
    from src.ui.dialogs.appearance import open_appearance_dialog
    from src.ui.theme.colors import (
        COLORS,
        current_accent_color,
        current_theme_mode,
        set_accent_color,
        set_theme_mode,
    )

    prev_lang = current_language()
    prev_theme = current_theme_mode()
    prev_accent = current_accent_color()
    page = Page()
    try:
        open_appearance_dialog(
            page,
            on_language=set_language,
            on_theme=set_theme_mode,
            on_accent=set_accent_color,
        )
        by_key = {
            getattr(c, "key", None): c for c in walk(page.dialog.content) if getattr(c, "key", None)
        }
        assert {
            "appearance_lang_select",
            "appearance_theme_light",
            "appearance_theme_dark",
            "appearance_color_slate",
            "appearance_color_blue",
            "appearance_color_green",
            "appearance_color_orange",
        }.issubset(by_key)

        by_key["appearance_lang_select"].on_click(None)
        by_key = {
            getattr(c, "key", None): c for c in walk(page.dialog.content) if getattr(c, "key", None)
        }
        by_key["appearance_lang_vi"].on_click(None)
        assert current_language() == "vi"

        by_key = {
            getattr(c, "key", None): c for c in walk(page.dialog.content) if getattr(c, "key", None)
        }
        by_key["appearance_theme_light"].on_click(None)
        assert current_theme_mode() == "light"

        for preset, expected_cta in (
            ("slate", "#0F172A"),
            ("blue", "#2563EB"),
            ("green", "#059669"),
            ("orange", "#EA580C"),
        ):
            by_key = {
                getattr(c, "key", None): c
                for c in walk(page.dialog.content)
                if getattr(c, "key", None)
            }
            by_key[f"appearance_color_{preset}"].on_click(None)
            assert current_accent_color() == preset
            assert COLORS["primary_cta_bg"] == expected_cta
    finally:
        set_language(prev_lang)
        set_accent_color(prev_accent)
        set_theme_mode(prev_theme)


def test_flet_all_tags_scrollable_notes_backup_codes_pagination_and_running_filter(
    tmp_path, monkeypatch
):
    import asyncio
    import logging

    from src.core import logging as log_mod
    from src.services.profile import manager as pm_mod
    from src.ui.app import App
    from src.ui.components.content_area import build_content_area
    from src.ui.components.factory import build_ui_refs
    from src.ui.dialogs.export import open_export_dialog
    from src.ui.dialogs.profile import open_profile_dialog
    from src.ui.state import PAGE_SIZE_OPTIONS

    # 1. All tags render without "+1/+2" truncation, notes row scrolls horizontally, and backup codes button works
    bkp_clicked = []
    canary = "1111 0001"
    sheet_a = f"1. {canary}\n2. 1111 0002"
    sheet_b = "1. 2222 0001\n2. 2222 0002"
    long_note = "Fam AGY Pixel fixture-long@example.test full note without ellipsis cutoff"
    p = Profile(
        "multi-tag-prof",
        tags=["Gmail", "Gemini Pixel Fam", "Antigravity", "Muse"],
        notes=long_note,
        backup_codes=sheet_a,
    )
    card = build_profile_card(
        p,
        False,
        False,
        lambda _: None,
        lambda _: None,
        lambda _: None,
        on_edit_field=lambda n, f, i: bkp_clicked.append((n, f, i)),
        row_index=3,
    )
    texts = [
        getattr(c, "value", "")
        for c in walk(card)
        if c.__class__.__name__ == "Text" and getattr(c, "value", None)
    ]
    for expected_tag in ("Gmail", "Gemini Pixel Fam", "Antigravity", "Muse"):
        assert expected_tag in texts
    assert not any(t.startswith("+") and t[1:].isdigit() for t in texts)
    assert long_note in texts

    by_key = {getattr(c, "key", None): c for c in walk(card) if getattr(c, "key", None)}
    assert "notes_scroll_multi-tag-prof" in by_key
    assert "backup_codes_btn_multi-tag-prof" in by_key
    by_key["backup_codes_btn_multi-tag-prof"].on_click(None)
    assert bkp_clicked == [("multi-tag-prof", "backup_codes", 3)]

    # 2. Backup codes quick dialog renders extracted code chips, Copy All button, and commits edit
    page, saved, copied = Page(), [], []
    open_profile_field_dialog(
        page,
        p,
        "backup_codes",
        lambda val: saved.append(val),
        on_copy_code=lambda code: copied.append(code),
    )
    dlg_by_key = {
        getattr(c, "key", None): c for c in walk(page.dialog.content) if getattr(c, "key", None)
    }
    assert "backup_code_chip_1" in dlg_by_key
    assert "backup_code_chip_2" in dlg_by_key
    assert "copy_all_backup_codes_btn" in dlg_by_key
    dlg_by_key["backup_code_chip_1"].on_click(None)
    assert copied == [canary]
    dlg_by_key["copy_all_backup_codes_btn"].on_click(None)
    assert copied[-1] == sheet_a

    field = next(c for c in walk(page.dialog.content) if c.__class__.__name__ == "TextField")
    field.value = "1. 1111 0003\n2. 1111 0004\n3. 1111 0005"
    field.on_change(None)
    dlg_by_key = {
        getattr(c, "key", None): c for c in walk(page.dialog.content) if getattr(c, "key", None)
    }
    assert "backup_code_chip_3" in dlg_by_key
    page.dialog.actions[-1].on_click(None)
    assert saved == ["1. 1111 0003\n2. 1111 0004\n3. 1111 0005"] and page.closed

    # 3. Single-code & full-sheet copy must NEVER leak codes into UI log, toast, or disk log file
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    assert pm.add_profile("canary-prof", "", "macos", backup_codes=sheet_a, notes="initial-note")

    root_log = logging.getLogger("foxprofile")
    saved_handlers = list(root_log.handlers)
    for handler in saved_handlers:
        root_log.removeHandler(handler)
    log_dir = tmp_path / "logs"
    log_mod.setup_logging(str(log_dir))
    try:

        class StubClipboard:
            def __init__(self):
                self.value = None

            async def set(self, val):
                self.value = val

        class StubPage(Page):
            def __init__(self):
                super().__init__()
                self.on_resize = None
                self.width = 1280
                self.height = 800

            def run_task(self, fn):
                asyncio.run(fn())

        container = SimpleNamespace(
            profile_manager=pm,
            browser_launcher=SimpleNamespace(
                is_running=lambda _: False,
                running_profile_names=lambda: set(),
                running_count=lambda: 0,
            ),
            proxy_service=SimpleNamespace(),
            proxy_pool=SimpleNamespace(list_entries=lambda: []),
            extension_service=SimpleNamespace(list_entries=lambda: []),
            warming_scheduler=SimpleNamespace(list_tasks=lambda: []),
            event_bus=SimpleNamespace(subscribe=lambda *_: None),
        )
        gui = App(container)
        gui.page = StubPage()
        gui.clipboard = StubClipboard()
        gui.refs = build_ui_refs(
            pm=pm,
            on_change_page=lambda _: None,
            file_picker=None,
            on_search=lambda _: None,
        )
        gui._refresh_profiles = lambda: None
        gui._on_edit_field("canary-prof", "backup_codes", 1)
        chip_btn = next(
            c
            for c in walk(gui.page.dialog.content)
            if getattr(c, "key", None) == "backup_code_chip_1"
        )
        chip_btn.on_click(None)
        assert gui.clipboard.value == canary
        copy_all_btn = next(
            c
            for c in walk(gui.page.dialog.content)
            if getattr(c, "key", None) == "copy_all_backup_codes_btn"
        )
        copy_all_btn.on_click(None)
        assert gui.clipboard.value == sheet_a
        for handler in root_log.handlers:
            handler.flush()
        disk_logs = "".join(p.read_text(encoding="utf-8") for p in log_dir.glob("*.log"))
        assert canary not in (gui._toast_text.value or "")
        assert not any(canary in line for line in gui.state.get_all_log_lines())
        assert canary not in disk_logs

        # 3b. Quick editor no-op Save (including edit-then-revert with CRLF/whitespace) skips write and preserves concurrent sheet B
        assert pm.update_profile("canary-prof", "canary-prof", "", "macos", backup_codes=sheet_b)
        bkp_entry = next(
            c for c in walk(gui.page.dialog.content) if c.__class__.__name__ == "TextField"
        )
        bkp_entry.value = "1. 9999 0001"
        bkp_entry.on_change(None)
        bkp_entry.value = f"  {sheet_a.replace(chr(10), chr(13) + chr(10))}  \n"
        bkp_entry.on_change(None)
        gui.page.dialog.actions[-1].on_click(None)
        assert gui.page.closed is True
        assert pm.profiles["canary-prof"].backup_codes == sheet_b
        assert ("canary-prof", "edit_backup_codes") not in gui._feedback_until

        # 3c. Quick editor real edit and intentional clear still persist via callback + ProfileManager
        sheet_c = "1. 3333 0001\n2. 3333 0002"
        gui.page.closed = False
        gui._on_edit_field("canary-prof", "backup_codes", 1)
        bkp_entry = next(
            c for c in walk(gui.page.dialog.content) if c.__class__.__name__ == "TextField"
        )
        bkp_entry.value = sheet_c
        gui.page.dialog.actions[-1].on_click(None)
        assert gui.page.closed is True
        assert pm.profiles["canary-prof"].backup_codes == sheet_c

        gui.page.closed = False
        gui._on_edit_field("canary-prof", "backup_codes", 1)
        bkp_entry = next(
            c for c in walk(gui.page.dialog.content) if c.__class__.__name__ == "TextField"
        )
        bkp_entry.value = "   "
        gui.page.dialog.actions[-1].on_click(None)
        assert gui.page.closed is True
        assert pm.profiles["canary-prof"].backup_codes is None
        assert pm.update_profile("canary-prof", "canary-prof", "", "macos", backup_codes=sheet_a)
    finally:
        for handler in list(root_log.handlers):
            root_log.removeHandler(handler)
            handler.close()
        for handler in saved_handlers:
            root_log.addHandler(handler)

    # 4. Flet full dialog notes-only edit omits unchanged backup_codes & preserves concurrent sheet B
    edit_page = Page()
    captured_extra = {}

    def on_full_save(name, proxy, os_type, tz, loc, _eng, **extra):
        captured_extra.clear()
        captured_extra.update(extra)
        pm.update_profile("canary-prof", name, proxy, os_type, tz, loc, **extra)
        return None

    open_profile_dialog(
        edit_page, None, on_full_save, pm.profiles["canary-prof"], profile_manager=pm
    )
    assert pm.update_profile("canary-prof", "canary-prof", "", "macos", backup_codes=sheet_b)
    notes_box = next(
        c for c in walk(edit_page.dialog.content) if getattr(c, "value", None) == "initial-note"
    )
    notes_box.value = "notes-only-update"
    edit_page.dialog.actions[-1].content.on_click(None)
    assert "backup_codes" not in captured_extra
    assert pm.profiles["canary-prof"].notes == "notes-only-update"
    assert pm.profiles["canary-prof"].backup_codes == sheet_b
    edit_page.dialog.on_dismiss(None)

    # Explicit clear via Flet full dialog clears backup_codes
    clear_page = Page()
    open_profile_dialog(
        clear_page, None, on_full_save, pm.profiles["canary-prof"], profile_manager=pm
    )
    bkp_box = next(
        c
        for c in walk(clear_page.dialog.content)
        if getattr(c, "key", None) == "dialog_backup_codes_field"
    )
    bkp_box.value = ""
    clear_page.dialog.actions[-1].content.on_click(None)
    assert captured_extra["backup_codes"] == ""
    assert pm.profiles["canary-prof"].backup_codes is None
    clear_page.dialog.on_dismiss(None)

    # 5. Export dialog surfaces ZIP credential warning even when browser data is unchecked
    exp_page = Page()
    open_export_dialog(exp_page, None, [p], lambda *_: None)
    assert any(
        getattr(c, "key", None) == "export_credentials_warning"
        for c in walk(exp_page.dialog.content)
    )

    # 6. Content area exposes horizontal scroll row, rows-per-page dropdown (5..200), first/last page, and running filter button
    sizes, pages_nav, run_toggled = [], [], []
    refs = build_ui_refs(
        pm=SimpleNamespace(profiles={"a": p}),
        on_change_page=lambda d: pages_nav.append(d),
        file_picker=None,
        on_search=lambda _: None,
        on_go_page=lambda target: pages_nav.append(target),
        on_change_page_size=lambda s: sizes.append(s),
        on_toggle_running_filter=lambda: run_toggled.append(True),
    )
    area = build_content_area(
        refs.content_subtitle,
        refs.profile_list_area,
        refs.prev_btn,
        refs.next_btn,
        refs.page_label,
        refs.search_field,
        first_btn=refs.first_btn,
        last_btn=refs.last_btn,
        page_size_dropdown=refs.page_size_dropdown,
        running_filter_btn=refs.running_filter_btn,
    )
    area_keys = {getattr(c, "key", None): c for c in walk(area) if getattr(c, "key", None)}
    assert {
        "profiles_horizontal_scroll_row",
        "page_size_dropdown",
        "page_first_btn",
        "page_last_btn",
        "toolbar_running_filter_btn",
    }.issubset(area_keys)
    assert area_keys["page_size_dropdown"].width == 100
    assert [int(opt.key) for opt in refs.page_size_dropdown.options] == list(PAGE_SIZE_OPTIONS)
    refs.page_size_dropdown.value = "50"
    refs.page_size_dropdown.on_select(SimpleNamespace(control=refs.page_size_dropdown))
    assert sizes == [50]
    refs.running_filter_btn.on_click(None)
    assert run_toggled == [True]
    refs.first_btn.on_click(None)
    refs.last_btn.on_click(None)
    assert pages_nav == ["first", "last"]


def test_proxy_field_dialog_pool_dropdown_pick_and_no_credential_leak(tmp_path, monkeypatch):
    from src.core.strings import get_string
    from src.services.profile import manager as pm_mod
    from src.services.proxy.pool import ProxyPoolService

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    assert pm.add_profile("P1", "http://user:secretpass@198.51.100.10:8080", "macos")
    assert pm.add_profile("P2", "", "macos")

    pool = ProxyPoolService(file_path=str(tmp_path / "proxies.json"))
    entry_us = pool.add_proxy("http://user:secretpass@198.51.100.10:8080", label="US-Resi")
    entry_vn = pool.add_proxy("socks5://203.0.113.20:1080", label="VN-4G")
    assert entry_us is not None and entry_vn is not None

    page, saved = Page(), []
    open_profile_field_dialog(
        page,
        pm.profiles["P2"],
        "proxy",
        saved.append,
        proxy_pool=pool,
        profile_manager=pm,
    )
    by_key = {
        getattr(c, "key", None): c for c in walk(page.dialog.content) if getattr(c, "key", None)
    }
    dropdown = by_key["field_proxy_pool_dropdown"]
    assert {opt.key for opt in dropdown.options} == {entry_us.id, entry_vn.id}
    assert all("secretpass" not in (opt.text or "") for opt in dropdown.options)

    proxy_entry = next(c for c in walk(page.dialog.content) if c.__class__.__name__ == "TextField")
    # Selecting an entry from dropdown fills proxy field and displays masked status only.
    dropdown.value = entry_us.id
    dropdown.on_select(SimpleNamespace(control=dropdown, data=entry_us.id))
    assert proxy_entry.value == entry_us.proxy
    assert any(
        getattr(c, "value", "") == get_string("picked_pool_proxy", masked=entry_us.masked)
        for c in walk(page.dialog.content)
    )
    assert all(
        "secretpass" not in (getattr(c, "value", "") or "")
        for c in walk(page.dialog.content)
        if c is not proxy_entry
    )

    # Pick from Pool prefers the unused entry (VN-4G) and syncs dropdown.
    by_key["field_pick_pool_proxy_btn"].on_click(None)
    assert proxy_entry.value == entry_vn.proxy
    assert dropdown.value == entry_vn.id

    # Empty pool shows warning hint instead of failing.
    empty_pool = ProxyPoolService(file_path=str(tmp_path / "empty_proxies.json"))
    empty_page = Page()
    open_profile_field_dialog(
        empty_page,
        pm.profiles["P2"],
        "proxy",
        saved.append,
        proxy_pool=empty_pool,
        profile_manager=pm,
    )
    empty_keys = {
        getattr(c, "key", None): c
        for c in walk(empty_page.dialog.content)
        if getattr(c, "key", None)
    }
    assert "field_proxy_pool_dropdown" not in empty_keys
    empty_keys["field_pick_pool_proxy_btn"].on_click(None)
    assert any(
        getattr(c, "value", "") == get_string("proxy_pool_empty_hint")
        for c in walk(empty_page.dialog.content)
    )


def test_proxy_field_dialog_check_ip_sync_and_end_to_end_save(tmp_path, monkeypatch):
    from src.core.strings import get_string
    from src.services.profile import manager as pm_mod
    from src.services.proxy.geo_check import GeoCheckResult, SourceResult
    from src.services.proxy.pool import ProxyPoolService
    from src.ui.app import App
    from src.ui.dialogs import profile as profile_dlg

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    assert pm.add_profile("ProxyDemo", "", "macos", engine="chrome")

    pool = ProxyPoolService(file_path=str(tmp_path / "proxies.json"))
    entry = pool.add_proxy("socks5://203.0.113.20:1080", label="JP-Resi")
    assert entry is not None

    monkeypatch.setattr(
        profile_dlg,
        "threading",
        SimpleNamespace(Thread=lambda target, daemon=True: SimpleNamespace(start=target)),
    )
    monkeypatch.setattr(
        profile_dlg,
        "check_geo",
        lambda proxy, tz, loc: GeoCheckResult(
            exit_ip="203.0.113.20",
            country="JP",
            auto_timezone="Asia/Tokyo",
            suggested_locale="ja-JP",
            timezone="Asia/Tokyo",
            timezone_pinned=False,
            locale="ja-JP",
            locale_pinned=False,
            sources=[SourceResult("stub", ip="203.0.113.20", country="JP", timezone="Asia/Tokyo")],
            warnings=[],
        ),
    )

    page = Page()
    toasts = []
    app_stub = SimpleNamespace(
        pm=pm,
        bl=SimpleNamespace(is_running=lambda _: False),
        ps=SimpleNamespace(check_proxy_sync=lambda p: (True, f"OK {p}")),
        proxy_pool=pool,
        page=page,
        clipboard=None,
        _trigger_feedback=lambda *args: toasts.append(args),
    )
    App._on_edit_field(app_stub, "ProxyDemo", "proxy", 1)
    by_key = {
        getattr(c, "key", None): c for c in walk(page.dialog.content) if getattr(c, "key", None)
    }
    assert "field_check_proxy_btn" not in by_key
    assert "field_check_ip_btn" in by_key
    chk_content = by_key["field_check_ip_btn"].content
    assert (getattr(chk_content, "value", None) or chk_content) == get_string("check_proxy_ip")
    by_key["field_pick_pool_proxy_btn"].on_click(None)

    by_key["field_check_ip_btn"].on_click(None)
    sync_both_btn = next(
        c
        for c in walk(page.dialog.content)
        if isinstance(c, ft.Button)
        and getattr(c, "text", getattr(c, "content", None))
        == get_string("geo_use_both", tz="Asia/Tokyo", loc="ja-JP")
    )
    sync_both_btn.on_click(None)
    assert by_key["field_proxy_timezone"].value == "Asia/Tokyo"
    assert by_key["field_proxy_locale"].value == "ja-JP"

    page.dialog.actions[-1].on_click(None)
    assert page.closed
    saved_profile = pm.profiles["ProxyDemo"]
    assert saved_profile.proxy == entry.proxy
    assert saved_profile.timezone == "Asia/Tokyo"
    assert saved_profile.locale == "ja-JP"
    assert toasts and toasts[0][1] == "edit_proxy"


def test_proxy_field_dialog_delta_save_concurrency_and_validation(tmp_path, monkeypatch):
    from src.services.profile import manager as pm_mod
    from src.ui.app import App

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    assert pm.add_profile(
        "Delta",
        "http://198.51.100.1:8080",
        "macos",
        timezone="America/New_York",
        locale="en-US",
    )

    # 1. Invalid timezone/locale blocks save without closing or calling on_save.
    page, calls = Page(), []
    open_profile_field_dialog(page, pm.profiles["Delta"], "proxy", calls.append)
    keys = {
        getattr(c, "key", None): c for c in walk(page.dialog.content) if getattr(c, "key", None)
    }
    assert "field_check_proxy_btn" not in keys
    keys["field_proxy_timezone"].value = "Invalid/Zone"
    page.dialog.actions[-1].on_click(None)
    assert not page.closed and calls == []

    # 2. No-op save skips write and preserves concurrent peer updates.
    page = Page()
    app_stub = SimpleNamespace(
        pm=pm,
        bl=SimpleNamespace(is_running=lambda _: False),
        page=page,
        clipboard=None,
        _trigger_feedback=lambda *_: None,
    )
    App._on_edit_field(app_stub, "Delta", "proxy", 1)
    assert pm.patch_profile("Delta", timezone="Europe/London")
    page.dialog.actions[-1].on_click(None)
    assert page.closed and pm.profiles["Delta"].timezone == "Europe/London"

    # 3. Proxy-only edit preserves concurrent peer timezone/locale updates.
    page = Page()
    app_stub.page = page
    App._on_edit_field(app_stub, "Delta", "proxy", 1)
    assert pm.patch_profile("Delta", locale="en-GB")
    proxy_entry = next(c for c in walk(page.dialog.content) if c.__class__.__name__ == "TextField")
    proxy_entry.value = "socks5://203.0.113.5:1080"
    page.dialog.actions[-1].on_click(None)
    assert page.closed
    assert pm.profiles["Delta"].proxy == "socks5://203.0.113.5:1080"
    assert pm.profiles["Delta"].timezone == "Europe/London"
    assert pm.profiles["Delta"].locale == "en-GB"

    # 4. Timezone-only sync preserves concurrent peer proxy/locale updates, and clearing persists None.
    page = Page()
    app_stub.page = page
    App._on_edit_field(app_stub, "Delta", "proxy", 1)
    assert pm.patch_profile("Delta", proxy="http://198.51.100.99:8080")
    keys = {
        getattr(c, "key", None): c for c in walk(page.dialog.content) if getattr(c, "key", None)
    }
    keys["field_proxy_timezone"].value = ""
    page.dialog.actions[-1].on_click(None)
    assert page.closed
    assert pm.profiles["Delta"].proxy == "http://198.51.100.99:8080"
    assert pm.profiles["Delta"].timezone is None
    assert pm.profiles["Delta"].locale == "en-GB"


def test_dashboard_row_proxy_timeout_is_localized_in_tooltip_and_log(monkeypatch):
    import threading

    from src.core.strings import current_language, set_language
    from src.services.proxy.service import ProxyService
    from src.ui import app as app_mod
    from src.utils import proxy_checker

    class TimeoutSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        def get(self, *_args, **_kwargs):
            raise TimeoutError

    monkeypatch.setattr(proxy_checker.aiohttp, "ClientSession", lambda **_: TimeoutSession())
    profile = Profile(name="Proxy Test", proxy="http://user:pass@192.0.2.10:8080")
    gui = app_mod.App(
        SimpleNamespace(
            profile_manager=SimpleNamespace(profiles={profile.name: profile}),
            browser_launcher=SimpleNamespace(),
            proxy_service=ProxyService(),
            proxy_pool=None,
            extension_service=None,
            warming_scheduler=None,
            event_bus=SimpleNamespace(subscribe=lambda *_: None),
        )
    )
    gui.page = Page()
    done = threading.Event()
    logged = []
    monkeypatch.setattr(gui, "_refresh_profiles", lambda: None)

    def log(message, *, level=None):
        logged.append((message, level))
        done.set()

    monkeypatch.setattr(gui, "_log", log)
    monkeypatch.setattr(app_mod, "_schedule_on_ui", lambda _, callback: callback() or True)
    old_language = current_language()
    try:
        set_language("vi")
        gui._on_check_profile_proxy(profile.name)
        assert done.wait(3)
        expected = "Đã hết thời gian chờ kết nối proxy."
        card = build_profile_card(
            profile,
            False,
            False,
            lambda _: None,
            lambda _: None,
            lambda _: None,
            on_check_proxy=gui._on_check_profile_proxy,
            proxy_check_state=gui._proxy_check_state_for(profile),
        )
        button = next(
            c for c in walk(card) if getattr(c, "key", "") == "row_check_proxy_btn_Proxy Test"
        )
        assert (button.tooltip, logged) == (expected, [(f"[{profile.name}] {expected}", "error")])
    finally:
        set_language(old_language)


def test_proxy_checker_masks_credentials_on_http_407_and_connect_errors(monkeypatch):
    import socket
    import threading

    from src.services.proxy.service import ProxyService
    from src.utils import proxy_checker

    def _start_407_proxy():
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        port = srv.getsockname()[1]

        def _serve():
            while True:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    break
                with conn:
                    conn.recv(4096)
                    conn.sendall(
                        b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                        b'Proxy-Authenticate: Basic realm="test"\r\n'
                        b"Content-Length: 0\r\n\r\n"
                    )

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        return srv, port

    monkeypatch.setattr(proxy_checker, "_CHECK_URL", "http://proxy-test.invalid/ip")
    srv, port = _start_407_proxy()
    try:
        ok, msg = ProxyService().check_proxy_sync(
            f"http://alice_secret:p4ss_w0rd_99@127.0.0.1:{port}", timeout=3
        )
        assert not ok
        assert "407" in msg
        assert f"127.0.0.1:{port}" in msg
        assert "alice_secret" not in msg
        assert "p4ss_w0rd_99" not in msg
    finally:
        srv.close()

    # Closed loopback port must also never leak credentials.
    closed_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    closed_sock.bind(("127.0.0.1", 0))
    closed_port = closed_sock.getsockname()[1]
    closed_sock.close()
    ok2, msg2 = ProxyService().check_proxy_sync(
        f"http://bob_secret:sup3r_s3cr3t@127.0.0.1:{closed_port}", timeout=3
    )
    assert not ok2
    assert "bob_secret" not in msg2
    assert "sup3r_s3cr3t" not in msg2
    assert f"127.0.0.1:{closed_port}" in msg2


def test_proxy_checker_uses_socks5h_protocol_and_masks_auth_errors(monkeypatch):
    import socket
    import struct
    import threading

    from src.services.proxy.service import ProxyService
    from src.utils import proxy_checker

    def _run_socks5_server(*, reject_auth: bool):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        port = srv.getsockname()[1]
        captured = {"greetings": [], "atyp": None, "host": None}

        def _recv_exact(conn, n):
            buf = bytearray()
            while len(buf) < n:
                chunk = conn.recv(n - len(buf))
                if not chunk:
                    raise EOFError
                buf.extend(chunk)
            return bytes(buf)

        def _serve():
            while True:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    break
                with conn:
                    try:
                        ver, nmethods = _recv_exact(conn, 2)
                        methods = _recv_exact(conn, nmethods)
                        captured["greetings"].append((ver, methods))
                        if 0x02 in methods:
                            conn.sendall(b"\x05\x02")
                            _auth_ver = _recv_exact(conn, 1)
                            ulen = _recv_exact(conn, 1)[0]
                            _recv_exact(conn, ulen)
                            plen = _recv_exact(conn, 1)[0]
                            _recv_exact(conn, plen)
                            if reject_auth:
                                conn.sendall(b"\x01\x01")
                                continue
                            conn.sendall(b"\x01\x00")
                        else:
                            conn.sendall(b"\x05\x00")
                        req = _recv_exact(conn, 4)
                        atyp = req[3]
                        captured["atyp"] = atyp
                        if atyp == 0x03:
                            hlen = _recv_exact(conn, 1)[0]
                            captured["host"] = _recv_exact(conn, hlen).decode()
                        elif atyp == 0x01:
                            _recv_exact(conn, 4)
                        _recv_exact(conn, 2)  # port
                        conn.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01" + struct.pack("!H", 80))
                        _http_req = conn.recv(4096)
                        body = b'{"origin": "203.0.113.55"}'
                        conn.sendall(
                            b"HTTP/1.1 200 OK\r\n"
                            b"Content-Type: application/json\r\n"
                            + f"Content-Length: {len(body)}\r\n".encode()
                            + b"Connection: close\r\n\r\n"
                            + body
                        )
                    except Exception:
                        pass

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        return srv, port, captured

    monkeypatch.setattr(proxy_checker, "_CHECK_URL", "http://socks-test.invalid/ip")
    srv_ok, port_ok, cap_ok = _run_socks5_server(reject_auth=False)
    try:
        ok, msg = ProxyService().check_proxy_sync(
            f"socks5://s5user:s5pass@127.0.0.1:{port_ok}", timeout=3
        )
        assert ok, msg
        assert "203.0.113.55" in msg
        assert cap_ok["greetings"] and cap_ok["greetings"][0][0] == 0x05
        assert cap_ok["atyp"] == 0x03
        assert cap_ok["host"] == "socks-test.invalid"
    finally:
        srv_ok.close()

    srv_bad, port_bad, cap_bad = _run_socks5_server(reject_auth=True)
    try:
        ok2, msg2 = ProxyService().check_proxy_sync(
            f"socks5://s5user_bad:s5pass_bad@127.0.0.1:{port_bad}", timeout=3
        )
        assert not ok2
        assert cap_bad["greetings"] and cap_bad["greetings"][0][0] == 0x05
        assert "s5user_bad" not in msg2
        assert "s5pass_bad" not in msg2
        assert f"127.0.0.1:{port_bad}" in msg2
    finally:
        srv_bad.close()


def test_proxy_field_dialog_discards_stale_inflight_checks_and_sync_callbacks(
    tmp_path, monkeypatch
):
    import threading

    from src.core.strings import get_string
    from src.services.profile import manager as pm_mod
    from src.services.proxy.geo_check import GeoCheckResult, SourceResult
    from src.services.proxy.pool import ProxyPoolService
    from src.ui.app import App
    from src.ui.dialogs import profile as profile_dlg

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    assert pm.add_profile("RaceGeo", "", "macos", engine="chrome")

    pool = ProxyPoolService(file_path=str(tmp_path / "proxies.json"))
    entry_a = pool.add_proxy("http://198.51.100.10:8080", label="FR-A")
    entry_b = pool.add_proxy("http://203.0.113.20:8080", label="JP-B")
    assert entry_a is not None and entry_b is not None

    gate_a_started = threading.Event()
    gate_a_release = threading.Event()
    workers: list[threading.Thread] = []
    orig_thread = threading.Thread

    def _tracked_thread(*, target, daemon=True):
        t = orig_thread(target=target, daemon=daemon)
        workers.append(t)
        return t

    monkeypatch.setattr(profile_dlg, "threading", SimpleNamespace(Thread=_tracked_thread))

    def _fake_geo(proxy, tz, loc):
        if proxy == entry_a.proxy:
            gate_a_started.set()
            gate_a_release.wait(timeout=5)
            return GeoCheckResult(
                exit_ip="198.51.100.10",
                country="FR",
                auto_timezone="Europe/Paris",
                suggested_locale="fr-FR",
                timezone="Europe/Paris",
                timezone_pinned=False,
                locale="fr-FR",
                locale_pinned=False,
                sources=[
                    SourceResult("stub", ip="198.51.100.10", country="FR", timezone="Europe/Paris")
                ],
                warnings=[],
            )
        return GeoCheckResult(
            exit_ip="203.0.113.20",
            country="JP",
            auto_timezone="Asia/Tokyo",
            suggested_locale="ja-JP",
            timezone="Asia/Tokyo",
            timezone_pinned=False,
            locale="ja-JP",
            locale_pinned=False,
            sources=[SourceResult("stub", ip="203.0.113.20", country="JP", timezone="Asia/Tokyo")],
            warnings=[],
        )

    monkeypatch.setattr(profile_dlg, "check_geo", _fake_geo)
    page = Page()
    app_stub = SimpleNamespace(
        pm=pm,
        bl=SimpleNamespace(is_running=lambda _: False),
        ps=SimpleNamespace(check_proxy_sync=lambda p: (True, f"OK {p}")),
        proxy_pool=pool,
        page=page,
        clipboard=None,
        _trigger_feedback=lambda *_: None,
    )
    App._on_edit_field(app_stub, "RaceGeo", "proxy", 1)
    by_key = {
        getattr(c, "key", None): c for c in walk(page.dialog.content) if getattr(c, "key", None)
    }
    proxy_entry = next(c for c in walk(page.dialog.content) if c.__class__.__name__ == "TextField")

    # 1. Start Check Proxy & IP on A, then switch via Pick from Pool to B before A finishes.
    by_key["field_pick_pool_proxy_btn"].on_click(None)
    assert proxy_entry.value == entry_a.proxy
    by_key["field_check_ip_btn"].on_click(None)
    assert gate_a_started.wait(timeout=3)

    by_key["field_pick_pool_proxy_btn"].on_click(None)
    assert proxy_entry.value == entry_b.proxy
    assert not by_key["field_check_ip_btn"].disabled

    # Release A's worker and verify stale Paris geo is discarded.
    gate_a_release.set()
    for w in workers:
        w.join(timeout=3)
    assert not any(
        "Europe/Paris" in (getattr(c, "value", "") or "") for c in walk(page.dialog.content)
    )

    # 2. Complete Check IP on B, capture Sync Both, then mutate draft manually -> Sync Both must no-op.
    workers.clear()
    by_key["field_check_ip_btn"].on_click(None)
    for w in workers:
        w.join(timeout=3)
    sync_both_btn = next(
        c
        for c in walk(page.dialog.content)
        if isinstance(c, ft.Button)
        and getattr(c, "text", getattr(c, "content", None))
        == get_string("geo_use_both", tz="Asia/Tokyo", loc="ja-JP")
    )
    proxy_entry.value = "http://198.51.100.77:8080"
    proxy_entry.on_change(None)
    assert by_key["field_proxy_timezone"].value == ""
    assert by_key["field_proxy_locale"].value == ""
    sync_both_btn.on_click(None)
    assert by_key["field_proxy_timezone"].value == ""
    assert by_key["field_proxy_locale"].value == ""


def test_proxy_field_dialog_atomic_patch_preserves_interleaved_peer_updates(tmp_path, monkeypatch):
    import threading

    from src.services.profile import manager as pm_mod
    from src.ui.app import App

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    assert pm.add_profile(
        "Interleave",
        "http://198.51.100.1:8080",
        "macos",
        timezone="America/New_York",
        locale="en-US",
    )

    page = Page()
    app_stub = SimpleNamespace(
        pm=pm,
        bl=SimpleNamespace(is_running=lambda _: False),
        page=page,
        clipboard=None,
        _trigger_feedback=lambda *_: None,
    )
    App._on_edit_field(app_stub, "Interleave", "proxy", 1)
    by_key = {
        getattr(c, "key", None): c for c in walk(page.dialog.content) if getattr(c, "key", None)
    }
    by_key["field_proxy_timezone"].value = "Europe/Paris"

    orig_patch = pm.patch_profile
    entered_save = threading.Event()
    release_peer = threading.Event()

    def _interleaved_patch(original_name, **changes):
        if "timezone" in changes and changes["timezone"] == "Europe/Paris":
            entered_save.set()
            release_peer.wait(timeout=5)
        return orig_patch(original_name, **changes)

    monkeypatch.setattr(pm, "patch_profile", _interleaved_patch)
    save_thread = threading.Thread(
        target=lambda: page.dialog.actions[-1].on_click(None), daemon=True
    )
    save_thread.start()
    assert entered_save.wait(timeout=3)
    # Peer patches proxy & locale AFTER Save entered app handler and BEFORE patch_profile reads state.
    assert orig_patch("Interleave", proxy="http://203.0.113.2:8080", locale="ja-JP")
    release_peer.set()
    save_thread.join(timeout=5)

    assert page.closed
    reloaded = pm_mod.ProfileManager().profiles["Interleave"]
    assert reloaded.proxy == "http://203.0.113.2:8080"
    assert reloaded.locale == "ja-JP"
    assert reloaded.timezone == "Europe/Paris"

    # Also verify clearing locale alone preserves proxy/timezone and writes None to JSON.
    page2 = Page()
    app_stub.page = page2
    monkeypatch.setattr(pm, "patch_profile", orig_patch)
    App._on_edit_field(app_stub, "Interleave", "proxy", 1)
    by_key2 = {
        getattr(c, "key", None): c for c in walk(page2.dialog.content) if getattr(c, "key", None)
    }
    by_key2["field_proxy_locale"].value = ""
    page2.dialog.actions[-1].on_click(None)
    assert page2.closed
    reloaded2 = pm_mod.ProfileManager().profiles["Interleave"]
    assert reloaded2.proxy == "http://203.0.113.2:8080"
    assert reloaded2.timezone == "Europe/Paris"
    assert reloaded2.locale is None


def test_proxy_field_dialog_late_publish_after_render_does_not_overwrite_newer_geo(
    tmp_path, monkeypatch
):
    import threading

    from src.core.strings import get_string
    from src.services.profile import manager as pm_mod
    from src.services.proxy.geo_check import GeoCheckResult, SourceResult
    from src.services.proxy.pool import ProxyPoolService
    from src.ui.app import App
    from src.ui.dialogs import profile as profile_dlg

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    assert pm.add_profile("PublishRace", "", "macos", engine="chrome")

    pool = ProxyPoolService(file_path=str(tmp_path / "proxies.json"))
    entry_a = pool.add_proxy("http://198.51.100.10:8080", label="FR-A")
    entry_b = pool.add_proxy("http://203.0.113.20:8080", label="JP-B")
    assert entry_a is not None and entry_b is not None

    a_in_render = threading.Event()
    release_a_render = threading.Event()
    orig_geo_lines = profile_dlg._geo_lines
    orig_thread = threading.Thread
    workers: list[threading.Thread] = []

    def _tracked_thread(*, target, daemon=True):
        t = orig_thread(target=target, daemon=daemon)
        workers.append(t)
        return t

    monkeypatch.setattr(profile_dlg, "threading", SimpleNamespace(Thread=_tracked_thread))

    def _gated_geo_lines(result, *args, **kwargs):
        if result.exit_ip == "198.51.100.10":
            a_in_render.set()
            assert release_a_render.wait(timeout=5)
        return orig_geo_lines(result, *args, **kwargs)

    monkeypatch.setattr(profile_dlg, "_geo_lines", _gated_geo_lines)

    def _fake_geo(proxy, tz, loc):
        if proxy == entry_a.proxy:
            return GeoCheckResult(
                exit_ip="198.51.100.10",
                country="FR",
                auto_timezone="Europe/Paris",
                suggested_locale="fr-FR",
                timezone="Europe/Paris",
                timezone_pinned=False,
                locale="fr-FR",
                locale_pinned=False,
                sources=[
                    SourceResult("stub", ip="198.51.100.10", country="FR", timezone="Europe/Paris")
                ],
                warnings=[],
            )
        return GeoCheckResult(
            exit_ip="203.0.113.20",
            country="JP",
            auto_timezone="Asia/Tokyo",
            suggested_locale="ja-JP",
            timezone="Asia/Tokyo",
            timezone_pinned=False,
            locale="ja-JP",
            locale_pinned=False,
            sources=[SourceResult("stub", ip="203.0.113.20", country="JP", timezone="Asia/Tokyo")],
            warnings=[],
        )

    monkeypatch.setattr(profile_dlg, "check_geo", _fake_geo)
    page = Page()
    app_stub = SimpleNamespace(
        pm=pm,
        bl=SimpleNamespace(is_running=lambda _: False),
        ps=SimpleNamespace(check_proxy_sync=lambda p: (True, f"OK {p}")),
        proxy_pool=pool,
        page=page,
        clipboard=None,
        _trigger_feedback=lambda *_: None,
    )
    App._on_edit_field(app_stub, "PublishRace", "proxy", 1)
    by_key = {
        getattr(c, "key", None): c for c in walk(page.dialog.content) if getattr(c, "key", None)
    }

    # 1. Start Check IP on A and pause AFTER A passes _is_current() inside _geo_lines(A).
    by_key["field_pick_pool_proxy_btn"].on_click(None)
    by_key["field_check_ip_btn"].on_click(None)
    assert a_in_render.wait(timeout=3)
    worker_a = workers[-1]

    # 2. Switch to B, complete Check IP on B so Tokyo Sync Both is displayed, then release A.
    by_key["field_pick_pool_proxy_btn"].on_click(None)
    by_key["field_check_ip_btn"].on_click(None)
    worker_b = workers[-1]
    worker_b.join(timeout=3)
    sync_b = next(
        c
        for c in walk(page.dialog.content)
        if isinstance(c, ft.Button)
        and getattr(c, "text", getattr(c, "content", None))
        == get_string("geo_use_both", tz="Asia/Tokyo", loc="ja-JP")
    )
    release_a_render.set()
    worker_a.join(timeout=3)

    # 3. B's Tokyo UI must still be shown (never overwritten by A's Paris), and Sync B saves B+Tokyo.
    texts = [getattr(c, "value", "") or "" for c in walk(page.dialog.content)]
    assert not any("Europe/Paris" in t for t in texts)
    assert any("Asia/Tokyo" in t for t in texts)
    sync_b.on_click(None)
    page.dialog.actions[-1].on_click(None)
    assert page.closed
    saved = pm_mod.ProfileManager().profiles["PublishRace"]
    assert saved.proxy == entry_b.proxy
    assert saved.timezone == "Asia/Tokyo"
    assert saved.locale == "ja-JP"


def test_proxy_field_dialog_recomputes_geo_when_tz_and_locale_edited_during_lookup(
    tmp_path, monkeypatch
):
    import threading

    from src.core.strings import get_string
    from src.services.profile import manager as pm_mod
    from src.services.proxy.geo_check import GeoCheckResult, GeoWarning, SourceResult
    from src.ui.app import App
    from src.ui.dialogs import profile as profile_dlg

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    assert pm.add_profile(
        "MidEdit",
        "http://198.51.100.10:8080",
        "macos",
        timezone="Asia/Tokyo",
        locale="ja-JP",
        engine="chrome",
    )

    in_lookup = threading.Event()
    release_lookup = threading.Event()
    orig_thread = threading.Thread
    workers: list[threading.Thread] = []

    def _tracked_thread(*, target, daemon=True):
        t = orig_thread(target=target, daemon=daemon)
        workers.append(t)
        return t

    monkeypatch.setattr(profile_dlg, "threading", SimpleNamespace(Thread=_tracked_thread))

    def _gated_geo(proxy, tz, loc):
        in_lookup.set()
        assert release_lookup.wait(timeout=5)
        return GeoCheckResult(
            exit_ip="198.51.100.10",
            country="FR",
            auto_timezone="Europe/Paris",
            suggested_locale="fr-FR",
            timezone=tz or "Europe/Paris",
            timezone_pinned=bool(tz),
            locale=loc,
            locale_pinned=bool(loc),
            sources=[
                SourceResult("ipinfo", ip="198.51.100.10", country="FR", timezone="Europe/Paris")
            ],
            warnings=[
                GeoWarning(
                    "timezone_mismatch",
                    {"source": "ipinfo", "got": "Europe/Paris", "expected": tz or "Europe/Paris"},
                ),
                GeoWarning("locale_country", {"locale": loc or "", "country": "FR"}),
            ],
        )

    monkeypatch.setattr(profile_dlg, "check_geo", _gated_geo)
    page = Page()
    app_stub = SimpleNamespace(
        pm=pm,
        bl=SimpleNamespace(is_running=lambda _: False),
        ps=SimpleNamespace(check_proxy_sync=lambda p: (True, f"OK {p}")),
        proxy_pool=None,
        page=page,
        clipboard=None,
        _trigger_feedback=lambda *_: None,
    )
    App._on_edit_field(app_stub, "MidEdit", "proxy", 1)
    by_key = {
        getattr(c, "key", None): c for c in walk(page.dialog.content) if getattr(c, "key", None)
    }

    # Sub-case 1: Edit both TZ & Locale to match FR exit IP while lookup is in flight.
    by_key["field_check_ip_btn"].on_click(None)
    assert in_lookup.wait(timeout=3)
    by_key["field_proxy_timezone"].value = "Europe/Paris"
    by_key["field_proxy_locale"].value = "fr-FR"
    release_lookup.set()
    workers[-1].join(timeout=3)

    texts = [
        getattr(c, "value", "") or "" for c in walk(page.dialog.content) if isinstance(c, ft.Text)
    ]
    assert any("Europe/Paris" in t and get_string("geo_pinned") in t for t in texts)
    assert any("fr-FR" in t and get_string("geo_pinned") in t for t in texts)
    assert any(get_string("geo_all_good") in t for t in texts)
    assert not any("Asia/Tokyo" in t or "ja-JP" in t or "\u26a0" in t for t in texts)
    assert not any(
        isinstance(c, (ft.OutlinedButton, ft.Button))
        and getattr(c, "content", None) is not None
        and "Sync" in str(getattr(c.content, "value", ""))
        for c in walk(page.dialog.content)
    )
    assert by_key["field_check_ip_btn"].disabled is False

    # Sub-case 2: Edit TZ & Locale to America/New_York / en-US mid-lookup -> self-consistent panel, no stale Paris/Tokyo.
    in_lookup.clear()
    release_lookup.clear()
    by_key["field_check_ip_btn"].on_click(None)
    assert in_lookup.wait(timeout=3)
    by_key["field_proxy_timezone"].value = "America/New_York"
    by_key["field_proxy_locale"].value = "en-US"
    release_lookup.set()
    workers[-1].join(timeout=3)

    texts2 = [
        getattr(c, "value", "") or "" for c in walk(page.dialog.content) if isinstance(c, ft.Text)
    ]
    assert any("America/New_York" in t and get_string("geo_pinned") in t for t in texts2)
    assert any("en-US" in t and get_string("geo_pinned") in t for t in texts2)
    assert not any("Asia/Tokyo" in t or "ja-JP" in t for t in texts2)
    assert any(
        isinstance(c, ft.Button)
        and getattr(c, "text", getattr(c, "content", None))
        == get_string("geo_use_both", tz="Europe/Paris", loc="fr-FR")
        for c in walk(page.dialog.content)
    )


def test_proxy_field_dialog_render_error_recovers_check_ip_button_and_keeps_stale_error_isolated(
    tmp_path, monkeypatch
):
    import threading

    from src.core.strings import get_string
    from src.services.profile import manager as pm_mod
    from src.services.proxy.geo_check import GeoCheckResult, SourceResult
    from src.services.proxy.pool import ProxyPoolService
    from src.ui.app import App
    from src.ui.dialogs import profile as profile_dlg

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    assert pm.add_profile("RenderRecover", "", "macos", engine="chrome")

    pool = ProxyPoolService(file_path=str(tmp_path / "proxies.json"))
    entry_a = pool.add_proxy("http://198.51.100.10:8080", label="FR-A")
    entry_b = pool.add_proxy("http://203.0.113.20:8080", label="JP-B")
    assert entry_a is not None and entry_b is not None

    orig_geo_lines = profile_dlg._geo_lines
    orig_thread = threading.Thread
    workers: list[threading.Thread] = []

    def _tracked_thread(*, target, daemon=True):
        t = orig_thread(target=target, daemon=daemon)
        workers.append(t)
        return t

    monkeypatch.setattr(profile_dlg, "threading", SimpleNamespace(Thread=_tracked_thread))

    a_in_render = threading.Event()
    release_a_render = threading.Event()
    b_in_lookup = threading.Event()
    release_b_lookup = threading.Event()
    mode = {"phase": "fail_once"}

    def _fake_geo(proxy, tz, loc):
        if proxy == entry_b.proxy:
            b_in_lookup.set()
            assert release_b_lookup.wait(timeout=5)
            return GeoCheckResult(
                exit_ip="203.0.113.20",
                country="JP",
                auto_timezone="Asia/Tokyo",
                suggested_locale="ja-JP",
                timezone="Asia/Tokyo",
                timezone_pinned=False,
                locale="ja-JP",
                locale_pinned=False,
                sources=[
                    SourceResult("stub", ip="203.0.113.20", country="JP", timezone="Asia/Tokyo")
                ],
                warnings=[],
            )
        return GeoCheckResult(
            exit_ip="198.51.100.10",
            country="FR",
            auto_timezone="Europe/Paris",
            suggested_locale="fr-FR",
            timezone="Europe/Paris",
            timezone_pinned=False,
            locale="fr-FR",
            locale_pinned=False,
            sources=[
                SourceResult("stub", ip="198.51.100.10", country="FR", timezone="Europe/Paris")
            ],
            warnings=[],
        )

    def _faulty_geo_lines(result, *args, **kwargs):
        if mode["phase"] == "fail_once":
            mode["phase"] = "ok"
            raise TypeError("unhashable type: 'list'")
        if mode["phase"] == "stale_a_raise" and result.exit_ip == "198.51.100.10":
            a_in_render.set()
            assert release_a_render.wait(timeout=5)
            raise TypeError("stale worker boom")
        return orig_geo_lines(result, *args, **kwargs)

    monkeypatch.setattr(profile_dlg, "check_geo", _fake_geo)
    monkeypatch.setattr(profile_dlg, "_geo_lines", _faulty_geo_lines)

    page = Page()
    app_stub = SimpleNamespace(
        pm=pm,
        bl=SimpleNamespace(is_running=lambda _: False),
        ps=SimpleNamespace(check_proxy_sync=lambda p: (True, f"OK {p}")),
        proxy_pool=pool,
        page=page,
        clipboard=None,
        _trigger_feedback=lambda *_: None,
    )
    App._on_edit_field(app_stub, "RenderRecover", "proxy", 1)
    by_key = {
        getattr(c, "key", None): c for c in walk(page.dialog.content) if getattr(c, "key", None)
    }

    # 1. First Check IP on A raises TypeError during _geo_lines -> error shown & button re-enabled.
    by_key["field_pick_pool_proxy_btn"].on_click(None)
    by_key["field_check_ip_btn"].on_click(None)
    workers[-1].join(timeout=3)

    texts1 = [
        getattr(c, "value", "") or "" for c in walk(page.dialog.content) if isinstance(c, ft.Text)
    ]
    assert any("unhashable type: 'list'" in t for t in texts1)
    assert by_key["field_check_ip_btn"].disabled is False
    assert by_key["field_check_ip_btn"].content.value == get_string("check_proxy_ip")

    # 2. Retry Check IP on same proxy A without reopening modal -> succeeds.
    by_key["field_check_ip_btn"].on_click(None)
    workers[-1].join(timeout=3)
    texts2 = [
        getattr(c, "value", "") or "" for c in walk(page.dialog.content) if isinstance(c, ft.Text)
    ]
    assert any("Europe/Paris" in t for t in texts2)
    assert by_key["field_check_ip_btn"].disabled is False

    # 3. Stale worker A raises AFTER switching to B and starting Check IP on B -> B stays disabled, no A error.
    mode["phase"] = "stale_a_raise"
    by_key["field_check_ip_btn"].on_click(None)
    assert a_in_render.wait(timeout=3)
    worker_a = workers[-1]

    by_key["field_pick_pool_proxy_btn"].on_click(None)
    by_key["field_check_ip_btn"].on_click(None)
    assert b_in_lookup.wait(timeout=3)
    worker_b = workers[-1]
    assert by_key["field_check_ip_btn"].disabled is True

    release_a_render.set()
    worker_a.join(timeout=3)
    assert by_key["field_check_ip_btn"].disabled is True
    texts_mid = [
        getattr(c, "value", "") or "" for c in walk(page.dialog.content) if isinstance(c, ft.Text)
    ]
    assert not any("stale worker boom" in t for t in texts_mid)

    release_b_lookup.set()
    worker_b.join(timeout=3)
    texts3 = [
        getattr(c, "value", "") or "" for c in walk(page.dialog.content) if isinstance(c, ft.Text)
    ]
    assert any("Asia/Tokyo" in t for t in texts3)
    assert by_key["field_check_ip_btn"].disabled is False


def test_proxy_field_dialog_publishes_on_ui_event_loop_and_rejects_boundary_edit(
    tmp_path, monkeypatch
):
    import asyncio
    import threading

    from src.core.strings import get_string
    from src.services.profile import manager as pm_mod
    from src.services.proxy.geo_check import GeoCheckResult, GeoWarning, SourceResult
    from src.ui.app import App
    from src.ui.dialogs import profile as profile_dlg

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    assert pm.add_profile(
        "LoopBoundary",
        "http://198.51.100.10:8080",
        "macos",
        timezone="Asia/Tokyo",
        locale="ja-JP",
        engine="chrome",
    )

    loop_ready = threading.Event()
    loop_holder: dict[str, asyncio.AbstractEventLoop] = {}

    def _run_loop() -> None:
        ev_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(ev_loop)
        loop_holder["loop"] = ev_loop
        loop_ready.set()
        ev_loop.run_forever()
        ev_loop.close()

    loop_thread = threading.Thread(target=_run_loop, daemon=True)
    loop_thread.start()
    assert loop_ready.wait(timeout=3)
    ev_loop = loop_holder["loop"]

    try:
        workers: list[threading.Thread] = []
        orig_thread = threading.Thread

        def _tracked_thread(*, target, daemon=True):
            worker_active.set()
            t = orig_thread(target=target, daemon=daemon)
            workers.append(t)
            return t

        monkeypatch.setattr(profile_dlg, "threading", SimpleNamespace(Thread=_tracked_thread))

        def _fake_geo(proxy, tz, loc):
            return GeoCheckResult(
                exit_ip="198.51.100.10",
                country="FR",
                auto_timezone="Europe/Paris",
                suggested_locale="fr-FR",
                timezone=tz or "Europe/Paris",
                timezone_pinned=bool(tz),
                locale=loc,
                locale_pinned=bool(loc),
                sources=[
                    SourceResult(
                        "ipinfo", ip="198.51.100.10", country="FR", timezone="Europe/Paris"
                    )
                ],
                warnings=[
                    GeoWarning(
                        "timezone_mismatch",
                        {
                            "source": "ipinfo",
                            "got": "Europe/Paris",
                            "expected": tz or "Europe/Paris",
                        },
                    ),
                    GeoWarning("locale_country", {"locale": loc or "", "country": "FR"}),
                ],
            )

        monkeypatch.setattr(profile_dlg, "check_geo", _fake_geo)

        worker_active = threading.Event()
        publish_updates: list[tuple[bool, list[str]]] = []

        class LoopPage(Page):
            def run_task(self, handler, *args, **kwargs):
                return asyncio.run_coroutine_threadsafe(handler(*args, **kwargs), ev_loop)

            def update(self):
                if worker_active.is_set() and self.dialog is not None:
                    try:
                        on_loop = asyncio.get_running_loop() is ev_loop
                    except RuntimeError:
                        on_loop = False
                    texts = [
                        getattr(c, "value", "") or ""
                        for c in walk(self.dialog.content)
                        if isinstance(c, ft.Text) and getattr(c, "visible", True) is not False
                    ]
                    publish_updates.append((on_loop, texts))

        page = LoopPage()
        app_stub = SimpleNamespace(
            pm=pm,
            bl=SimpleNamespace(is_running=lambda _: False),
            ps=SimpleNamespace(check_proxy_sync=lambda p: (True, f"OK {p}")),
            proxy_pool=None,
            page=page,
            clipboard=None,
            _trigger_feedback=lambda *_: None,
        )
        App._on_edit_field(app_stub, "LoopBoundary", "proxy", 1)
        by_key = {
            getattr(c, "key", None): c for c in walk(page.dialog.content) if getattr(c, "key", None)
        }

        orig_geo_lines = profile_dlg._geo_lines
        orig_run_on_ui = profile_dlg._run_on_ui
        rendered_tokyo = threading.Event()
        at_publish_boundary = threading.Event()
        release_publish = threading.Event()

        def _spy_geo_lines(result, *args, **kwargs):
            lines = orig_geo_lines(result, *args, **kwargs)
            if any("Asia/Tokyo" in (getattr(c, "value", "") or "") for c in lines):
                rendered_tokyo.set()
            return lines

        def _gated_run_on_ui(p, fn):
            if rendered_tokyo.is_set() and not at_publish_boundary.is_set():
                at_publish_boundary.set()
                assert release_publish.wait(timeout=5)
            return orig_run_on_ui(p, fn)

        monkeypatch.setattr(profile_dlg, "_geo_lines", _spy_geo_lines)
        monkeypatch.setattr(profile_dlg, "_run_on_ui", _gated_run_on_ui)

        by_key["field_check_ip_btn"].on_click(None)
        assert at_publish_boundary.wait(timeout=3)

        # Simulate Flet session.apply_patch updating fields directly on the UI event loop
        # (without acquiring proxy_ui_lock) right after worker rendered stale Tokyo lines.
        patch_done = threading.Event()

        def _apply_flet_patch() -> None:
            by_key["field_proxy_timezone"].value = "Europe/Paris"
            by_key["field_proxy_locale"].value = "fr-FR"
            patch_done.set()

        ev_loop.call_soon_threadsafe(_apply_flet_patch)
        assert patch_done.wait(timeout=3)

        release_publish.set()
        workers[-1].join(timeout=3)

        assert publish_updates, "Expected worker to call page.update() on UI event loop"
        assert all(on_loop for on_loop, _ in publish_updates)
        assert not any("Asia/Tokyo" in t for _, texts in publish_updates for t in texts), (
            publish_updates
        )

        final_texts = [
            getattr(c, "value", "") or ""
            for c in walk(page.dialog.content)
            if isinstance(c, ft.Text)
        ]
        assert any("Europe/Paris" in t and get_string("geo_pinned") in t for t in final_texts)
        assert any("fr-FR" in t and get_string("geo_pinned") in t for t in final_texts)
        assert any(get_string("geo_all_good") in t for t in final_texts)
        assert not any("Asia/Tokyo" in t or "ja-JP" in t or "\u26a0" in t for t in final_texts)
        assert not any(
            isinstance(c, (ft.OutlinedButton, ft.Button))
            and getattr(c, "content", None) is not None
            and "Sync" in str(getattr(c.content, "value", ""))
            for c in walk(page.dialog.content)
        )
        assert by_key["field_check_ip_btn"].disabled is False
    finally:
        ev_loop.call_soon_threadsafe(ev_loop.stop)
        loop_thread.join(timeout=3)


def test_run_on_ui_aborts_cleanly_when_flet_session_is_destroyed():
    import gc
    import weakref

    from src.ui.dialogs.profile import _UI_ABORTED, _run_on_ui

    class _DummySession:
        pass

    sess = _DummySession()
    real_page = ft.Page(sess=sess)  # type: ignore[arg-type]
    assert weakref.ref(sess)() is sess
    del sess
    gc.collect()

    called = {"n": 0}
    res = _run_on_ui(real_page, lambda: called.__setitem__("n", called["n"] + 1))
    assert res is _UI_ABORTED
    assert called["n"] == 0


def test_check_ip_recovers_after_live_event_loop_timeout_and_isolates_stale_token(
    tmp_path, monkeypatch
):
    import asyncio
    import threading
    import time

    from src.core.strings import get_string
    from src.services.profile import manager as pm_mod
    from src.services.proxy.geo_check import GeoCheckResult, SourceResult
    from src.ui.app import App
    from src.ui.dialogs import profile as profile_dlg

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(profile_dlg, "_UI_RUN_TIMEOUT", 0.05)

    pm = pm_mod.ProfileManager()
    assert pm.add_profile("TimeoutRec", "http://198.51.100.10:8080", "macos", engine="chrome")

    loop_ready = threading.Event()
    loop_holder: dict[str, asyncio.AbstractEventLoop] = {}

    def _run_loop() -> None:
        ev_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(ev_loop)
        loop_holder["loop"] = ev_loop
        loop_ready.set()
        ev_loop.run_forever()
        ev_loop.close()

    loop_thread = threading.Thread(target=_run_loop, daemon=True)
    loop_thread.start()
    assert loop_ready.wait(timeout=3)
    ev_loop = loop_holder["loop"]

    try:
        workers: list[threading.Thread] = []
        orig_thread = threading.Thread

        def _tracked_thread(*, target, daemon=True):
            t = orig_thread(target=target, daemon=daemon)
            workers.append(t)
            return t

        monkeypatch.setattr(profile_dlg, "threading", SimpleNamespace(Thread=_tracked_thread))

        class _DummySess:
            def __init__(self, loop):
                self.connection = SimpleNamespace(loop=loop)

        class LiveLoopPage(ft.Page):
            def __init__(self):
                self._sess_ref = _DummySess(ev_loop)
                super().__init__(sess=self._sess_ref)
                self._dialog = None
                self.closed = False
                self.updates = 0

            def show_dialog(self, dialog):
                dialog.open = True
                self._dialog = dialog
                self.dialog = dialog

            def pop_dialog(self):
                if self._dialog:
                    self._dialog.open = False
                self.closed = True

            def run_task(self, handler, *args, **kwargs):
                return asyncio.run_coroutine_threadsafe(handler(*args, **kwargs), ev_loop)

            def update(self):
                self.updates += 1

        # 1. Timeout at _snapshot while loop is stalled; releasing loop recovers button & shows timeout error.
        page = LiveLoopPage()
        app_stub = SimpleNamespace(
            pm=pm,
            bl=SimpleNamespace(is_running=lambda _: False),
            ps=SimpleNamespace(check_proxy_sync=lambda p: (True, f"OK {p}")),
            proxy_pool=None,
            page=page,
            clipboard=None,
            _trigger_feedback=lambda *_: None,
        )
        monkeypatch.setattr(
            profile_dlg,
            "check_geo",
            lambda proxy, tz, loc: GeoCheckResult(
                exit_ip="198.51.100.10",
                country="FR",
                auto_timezone="Europe/Paris",
                suggested_locale="fr-FR",
                timezone="Europe/Paris",
                timezone_pinned=False,
                locale="fr-FR",
                locale_pinned=False,
                sources=[
                    SourceResult("stub", ip="198.51.100.10", country="FR", timezone="Europe/Paris")
                ],
                warnings=[],
            ),
        )
        App._on_edit_field(app_stub, "TimeoutRec", "proxy", 1)
        by_key = {
            getattr(c, "key", None): c for c in walk(page.dialog.content) if getattr(c, "key", None)
        }

        loop_paused = threading.Event()
        release_loop = threading.Event()

        def _stall_loop() -> None:
            loop_paused.set()
            assert release_loop.wait(timeout=5)

        ev_loop.call_soon_threadsafe(_stall_loop)
        assert loop_paused.wait(timeout=3)

        by_key["field_check_ip_btn"].on_click(None)
        worker1 = workers[-1]
        worker1.join(timeout=3)
        assert not worker1.is_alive()

        release_loop.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and by_key["field_check_ip_btn"].disabled:
            time.sleep(0.01)

        assert by_key["field_check_ip_btn"].disabled is False
        assert by_key["field_check_ip_btn"].content.value == get_string("check_proxy_ip")
        texts1 = [
            getattr(c, "value", "") or ""
            for c in walk(page.dialog.content)
            if isinstance(c, ft.Text)
        ]
        assert any(get_string("ui_busy_timeout") in t for t in texts1)

        # Retry on the SAME proxy after recovery -> succeeds cleanly.
        by_key["field_check_ip_btn"].on_click(None)
        workers[-1].join(timeout=3)
        assert by_key["field_check_ip_btn"].disabled is False
        texts2 = [
            getattr(c, "value", "") or ""
            for c in walk(page.dialog.content)
            if isinstance(c, ft.Text)
        ]
        assert any("Europe/Paris" in t for t in texts2)

        # 2. Timeout at _publish + newer check on SAME proxy -> stale timeout callback must NOT clobber newer check.
        orig_geo_lines = profile_dlg._geo_lines
        render_gate = threading.Event()
        loop_paused2 = threading.Event()
        release_loop2 = threading.Event()

        def _spy_geo(result, *args, **kwargs):
            res_lines = orig_geo_lines(result, *args, **kwargs)
            if not render_gate.is_set():
                render_gate.set()
                ev_loop.call_soon_threadsafe(
                    lambda: (loop_paused2.set(), release_loop2.wait(timeout=5))
                )
                assert loop_paused2.wait(timeout=3)
            return res_lines

        monkeypatch.setattr(profile_dlg, "_geo_lines", _spy_geo)
        by_key["field_check_ip_btn"].on_click(None)
        stale_worker = workers[-1]
        stale_worker.join(timeout=3)
        assert not stale_worker.is_alive()

        # Start a newer check on the SAME proxy before releasing the stalled loop.
        release_geo2 = threading.Event()
        monkeypatch.setattr(
            profile_dlg,
            "check_geo",
            lambda proxy, tz, loc: (
                release_geo2.wait(timeout=5),
                GeoCheckResult(
                    exit_ip="203.0.113.99",
                    country="JP",
                    auto_timezone="Asia/Tokyo",
                    suggested_locale="ja-JP",
                    timezone="Asia/Tokyo",
                    timezone_pinned=False,
                    locale="ja-JP",
                    locale_pinned=False,
                    sources=[
                        SourceResult("stub", ip="203.0.113.99", country="JP", timezone="Asia/Tokyo")
                    ],
                    warnings=[],
                ),
            )[1],
        )
        by_key["field_check_ip_btn"].on_click(None)
        newer_worker = workers[-1]
        assert by_key["field_check_ip_btn"].disabled is True

        release_loop2.set()
        done = threading.Event()
        ev_loop.call_soon_threadsafe(done.set)
        assert done.wait(timeout=3)
        # Stale timeout recovery must NOT have re-enabled the newer check's button or shown timeout error.
        assert by_key["field_check_ip_btn"].disabled is True

        release_geo2.set()
        newer_worker.join(timeout=3)
        assert by_key["field_check_ip_btn"].disabled is False
        texts3 = [
            getattr(c, "value", "") or ""
            for c in walk(page.dialog.content)
            if isinstance(c, ft.Text)
        ]
        assert any("Asia/Tokyo" in t for t in texts3)
    finally:
        ev_loop.call_soon_threadsafe(ev_loop.stop)
        loop_thread.join(timeout=3)


def test_dashboard_row_quick_check_proxy_icon_and_stale_guard(tmp_path, monkeypatch):
    import threading

    from src.core.strings import get_string
    from src.services.profile import manager as pm_mod
    from src.ui import app as app_mod
    from src.ui.components.factory import build_ui_refs

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    assert pm.add_profile("WithProxy", "http://alice:s3cr3t@198.51.100.10:8080", "macos")
    assert pm.add_profile("DirectProf", "", "macos")

    # 1. Direct row has no check icon; proxy row keeps exact 5 inline-edit buttons + 1 quick check button.
    checked_calls: list[str] = []
    card_direct = build_profile_card(
        pm.profiles["DirectProf"],
        False,
        False,
        lambda _: None,
        lambda _: None,
        lambda _: None,
        on_edit_field=lambda *_: None,
        on_check_proxy=checked_calls.append,
    )
    assert not any(
        getattr(c, "key", "") == "row_check_proxy_btn_DirectProf" for c in walk(card_direct)
    )

    card_proxy = build_profile_card(
        pm.profiles["WithProxy"],
        False,
        False,
        lambda _: None,
        lambda _: None,
        lambda _: None,
        on_edit_field=lambda *_: None,
        on_check_proxy=checked_calls.append,
        proxy_check_state=("ok", "Proxy working. IP: 198.51.100.10"),
    )
    buttons = [c for c in walk(card_proxy) if c.__class__.__name__ == "IconButton"]
    edits = [
        c
        for c in buttons
        if getattr(c, "icon_size", None) == 14 and c.width == 28 and c.height == 36
    ]
    assert len(edits) == 5
    row_chk = next(c for c in buttons if getattr(c, "key", None) == "row_check_proxy_btn_WithProxy")
    assert row_chk.icon == ft.Icons.CHECK_CIRCLE_OUTLINE_ROUNDED
    row_chk.on_click(None)
    assert checked_calls == ["WithProxy"]

    # 2. App._on_check_profile_proxy masks exception credentials & discards stale result when proxy changes mid-check.
    started = threading.Event()
    release = threading.Event()
    workers: list[threading.Thread] = []
    orig_thread = threading.Thread

    def _tracked_thread(*, target, daemon=True):
        t = orig_thread(target=target, daemon=daemon)
        workers.append(t)
        return t

    monkeypatch.setattr(app_mod.threading, "Thread", _tracked_thread)

    def _boom_check(_proxy):
        started.set()
        assert release.wait(timeout=5)
        raise RuntimeError("connect failed http://alice:s3cr3t@198.51.100.10:8080")

    container = SimpleNamespace(
        profile_manager=pm,
        browser_launcher=SimpleNamespace(
            is_running=lambda _: False,
            running_profile_names=lambda: set(),
            running_count=lambda: 0,
        ),
        proxy_service=SimpleNamespace(check_proxy_sync=_boom_check),
        proxy_pool=SimpleNamespace(list_entries=lambda: []),
        extension_service=SimpleNamespace(list_entries=lambda: []),
        warming_scheduler=SimpleNamespace(list_tasks=lambda: []),
        event_bus=SimpleNamespace(subscribe=lambda *_: None),
    )
    gui = app_mod.App(container)
    gui.page = Page()
    gui._sidebar_proxy_badge = ft.Text("0")
    gui._sidebar_warming_badge = ft.Text("0")
    gui.refs = build_ui_refs(
        pm=pm,
        on_change_page=lambda _: None,
        file_picker=None,
        on_search=lambda _: None,
    )
    gui._refresh_profiles()
    gui._on_check_profile_proxy("WithProxy")
    assert gui._proxy_check_state_for(pm.profiles["WithProxy"]) == (
        "checking",
        get_string("proxy_checking"),
    )
    assert started.wait(timeout=3)
    release.set()
    workers[-1].join(timeout=3)

    state_after = gui._proxy_check_state_for(pm.profiles["WithProxy"])
    assert state_after is not None and state_after[0] == "fail"
    assert "s3cr3t" not in state_after[1]

    # Changing the profile's proxy invalidates cached state immediately.
    assert pm.patch_profile("WithProxy", proxy="http://203.0.113.55:8080")
    assert gui._proxy_check_state_for(pm.profiles["WithProxy"]) is None


def test_edit_profile_proxy_pool_dropdown_and_browser_version_summary(tmp_path, monkeypatch):
    from chrome_engine import release as chrome_release
    from src.services.profile import manager as pm_mod
    from src.services.proxy.pool import ProxyPoolService
    from src.ui.dialogs import profile as profile_dlg
    from src.ui.dialogs.profile import open_profile_dialog

    expected_ver_fn = getattr(chrome_release, "default_version", None)
    expected_ver = (
        expected_ver_fn() if callable(expected_ver_fn) else chrome_release.DEFAULT_VERSION
    )

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(profile_dlg, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(profile_dlg, "_installed_camoufox_version", lambda: "158.0.1-beta.41")

    pm = pm_mod.ProfileManager()
    assert pm.add_profile(
        "ChromeProf", "http://user:hiddenpw@198.51.100.10:8080", "macos", engine="chrome"
    )
    assert pm.add_profile("FoxProf", "", "macos", engine="camoufox")

    pool = ProxyPoolService(file_path=str(tmp_path / "proxies.json"))
    e1 = pool.add_proxy("http://user:hiddenpw@198.51.100.10:8080", label="US-1")
    e2 = pool.add_proxy("socks5://203.0.113.20:1080", label="VN-2")
    assert e1 is not None and e2 is not None

    page = Page()
    open_profile_dialog(
        page,
        None,
        lambda *a, **kw: None,
        pm.profiles["ChromeProf"],
        profile_manager=pm,
        proxy_pool=pool,
    )
    by_key = {
        getattr(c, "key", None): c for c in walk(page.dialog.content) if getattr(c, "key", None)
    }
    dd = by_key["profile_proxy_pool_dropdown"]
    assert dd.value == e1.id
    assert all("hiddenpw" not in (opt.text or "") for opt in dd.options)
    ver_ctrl = by_key["fp_browser_version_value"]
    assert ver_ctrl.value == f"Chrome (Chromium) · v{expected_ver}"

    # Selecting entry 2 updates the proxy field without exposing credentials in dropdown/status.
    dd.value = e2.id
    dd.on_select(SimpleNamespace(control=dd, data=e2.id))
    proxy_box = next(
        c for c in walk(page.dialog.content) if isinstance(c, ft.TextField) and c.value == e2.proxy
    )
    assert proxy_box.value == e2.proxy
    page.dialog.on_dismiss(None)

    # Camoufox profile shows Camoufox version in Pinned Machine Summary.
    page2 = Page()
    open_profile_dialog(
        page2,
        None,
        lambda *a, **kw: None,
        pm.profiles["FoxProf"],
        profile_manager=pm,
        proxy_pool=pool,
    )
    by_key2 = {
        getattr(c, "key", None): c for c in walk(page2.dialog.content) if getattr(c, "key", None)
    }
    assert by_key2["fp_browser_version_value"].value == "Camoufox (Firefox) · v158.0.1-beta.41"
    page2.dialog.on_dismiss(None)


def test_last_launched_at_persistence_transfer_and_bilingual_subtext(tmp_path, monkeypatch):
    import time

    from src.core.strings import current_language, set_language
    from src.services.profile import manager as pm_mod
    from src.services.profile.transfer import export_to_zip, import_from_zip
    from src.ui.components.profile_card import format_last_launched

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    assert pm.add_profile("LaunchMeta", "", "macos", engine="chrome")
    assert pm.profiles["LaunchMeta"].last_launched_at is None

    now = time.time()
    assert pm.record_launch("LaunchMeta", timestamp=now - 5 * 60)
    reloaded = pm_mod.ProfileManager()
    assert reloaded.profiles["LaunchMeta"].last_launched_at == now - 5 * 60

    export_dir = tmp_path / "export"
    export_dir.mkdir()
    exp_ok, zip_path = export_to_zip(
        reloaded.profiles["LaunchMeta"], str(tmp_path / "data"), str(export_dir)
    )
    assert exp_ok
    ok, imported = import_from_zip(zip_path, str(tmp_path / "import_data"))
    assert ok and imported.last_launched_at == now - 5 * 60

    prev_lang = current_language()
    try:
        cases = [
            (None, "Never launched", "Chưa từng mở"),
            (now - 20, "Just now", "Vừa xong"),
            (now - 60, "1 minute ago", "1 phút trước"),
            (now - 5 * 60, "5 minutes ago", "5 phút trước"),
            (now - 3600, "1 hour ago", "1 giờ trước"),
            (now - 14 * 3600, "14 hours ago", "14 giờ trước"),
            (now - 86400, "1 day ago", "1 ngày trước"),
            (now - 4 * 86400, "4 days ago", "4 ngày trước"),
            (now - 30 * 86400, "1 month ago", "1 tháng trước"),
            (now - 3 * 30 * 86400, "3 months ago", "3 tháng trước"),
            (now - 365 * 86400, "1 year ago", "1 năm trước"),
            (now - 2 * 365 * 86400, "2 years ago", "2 năm trước"),
        ]
        for ts, exp_en, exp_vi in cases:
            set_language("en")
            txt_en, _ = format_last_launched(ts, now=now)
            assert txt_en == exp_en
            set_language("vi")
            txt_vi, _ = format_last_launched(ts, now=now)
            assert txt_vi == exp_vi

        set_language("vi")
        card = build_profile_card(
            reloaded.profiles["LaunchMeta"],
            False,
            False,
            lambda _: None,
            lambda _: None,
            lambda _: None,
        )
        sub = next(
            c for c in walk(card) if getattr(c, "key", None) == "status_last_launched_LaunchMeta"
        )
        assert sub.value == "5 phút trước"
    finally:
        set_language(prev_lang)


def test_profile_dialog_base_release_and_two_arg_fingerprint_compat(tmp_path, monkeypatch):
    from src.services.profile import manager as pm_mod
    from src.ui.dialogs import profile as profile_dlg

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(profile_dlg, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(
        profile_dlg,
        "chrome_release",
        SimpleNamespace(DEFAULT_VERSION="148.0.7778.215", host_os=lambda: "macos"),
    )

    calls: list[tuple[dict, str]] = []

    def _base_extract(persona_data, os_type="windows"):
        calls.append((persona_data, os_type))
        return {
            "os": os_type,
            "platform": "MacIntel",
            "screen": "1920x1080",
            "window_inner": "1920x1080",
            "dpr": 2,
            "color_depth": 24,
            "hardware_concurrency": 8,
            "gpu_vendor": "Apple",
            "gpu_renderer": "Apple M2",
            "audio_sample_rate": 48000,
            "fonts_count": 30,
            "trait_hash": "#base148",
            "user_agent": "Mozilla/5.0 Chrome/148.0.0.0",
        }

    monkeypatch.setattr(profile_dlg.fp_service, "extract_chrome_details", _base_extract)

    pm = pm_mod.ProfileManager()
    assert pm.add_profile("BaseChrome", "", "macos", engine="chrome")

    page = Page()
    profile_dlg.open_profile_dialog(
        page,
        None,
        lambda *a, **kw: None,
        pm.profiles["BaseChrome"],
        profile_manager=pm,
    )
    by_key = {
        getattr(c, "key", None): c for c in walk(page.dialog.content) if getattr(c, "key", None)
    }
    assert by_key["fp_browser_version_value"].value == "Chrome (Chromium) · v148.0.7778.215"
    assert len(calls) >= 1
    page.dialog.on_dismiss(None)


def test_dashboard_quick_check_a_b_a_clears_cache_and_allows_recheck(tmp_path, monkeypatch):
    import threading

    from src.services.profile import manager as pm_mod
    from src.ui import app as app_mod
    from src.ui.components.factory import build_ui_refs

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_mod, "_schedule_on_ui", lambda _page, fn: (fn(), True)[1])

    pm = pm_mod.ProfileManager()
    proxy_a = "http://198.51.100.10:8080"
    proxy_b = "http://203.0.113.20:8080"
    assert pm.add_profile("SwapProf", proxy_a, "macos")

    started = threading.Event()
    release = threading.Event()
    workers: list[threading.Thread] = []
    orig_thread = threading.Thread
    seen_proxies: list[str] = []

    def _tracked_thread(*, target, daemon=True):
        t = orig_thread(target=target, daemon=daemon)
        workers.append(t)
        return t

    monkeypatch.setattr(app_mod.threading, "Thread", _tracked_thread)

    def _check(proxy):
        seen_proxies.append(proxy)
        if len(seen_proxies) == 1:
            started.set()
            assert release.wait(timeout=5)
        return True, "Proxy working. IP: 198.51.100.10"

    container = SimpleNamespace(
        profile_manager=pm,
        browser_launcher=SimpleNamespace(
            is_running=lambda _: False,
            running_profile_names=lambda: set(),
            running_count=lambda: 0,
        ),
        proxy_service=SimpleNamespace(check_proxy_sync=_check),
        proxy_pool=SimpleNamespace(list_entries=lambda: []),
        extension_service=SimpleNamespace(list_entries=lambda: []),
        warming_scheduler=SimpleNamespace(list_tasks=lambda: []),
        event_bus=SimpleNamespace(subscribe=lambda *_: None),
    )
    gui = app_mod.App(container)
    gui.page = Page()
    gui._sidebar_proxy_badge = ft.Text("0")
    gui._sidebar_warming_badge = ft.Text("0")
    gui.refs = build_ui_refs(
        pm=pm,
        on_change_page=lambda _: None,
        file_picker=None,
        on_search=lambda _: None,
    )
    gui._refresh_profiles()

    # Start check on A and hold worker 1.
    gui._on_check_profile_proxy("SwapProf")
    assert started.wait(timeout=3)
    assert gui._proxy_check_state_for(pm.profiles["SwapProf"])[0] == "checking"

    # Change A -> B and refresh dashboard before worker 1 finishes.
    assert pm.patch_profile("SwapProf", proxy=proxy_b)
    gui._refresh_profiles()
    assert gui._proxy_check_state_for(pm.profiles["SwapProf"]) is None

    # Release worker 1 while B is stored; stale token/entry must not survive.
    release.set()
    workers[0].join(timeout=3)
    assert "SwapProf" not in gui._proxy_checks

    # Change B -> A and refresh: icon must be ready, and a 2nd click must trigger a 2nd request.
    assert pm.patch_profile("SwapProf", proxy=proxy_a)
    gui._refresh_profiles()
    assert gui._proxy_check_state_for(pm.profiles["SwapProf"]) is None
    row = gui._row_cache["SwapProf"][1]
    row_btn = next(
        c for c in walk(row) if getattr(c, "key", None) == "row_check_proxy_btn_SwapProf"
    )
    assert row_btn.disabled is False
    assert row_btn.icon == ft.Icons.WIFI_FIND

    gui._on_check_profile_proxy("SwapProf")
    workers[1].join(timeout=3)
    assert seen_proxies == [proxy_a, proxy_a]
    assert gui._proxy_check_state_for(pm.profiles["SwapProf"]) == (
        "ok",
        "Proxy working. IP: 198.51.100.10",
    )

    # Changing proxy to Direct clears cache too.
    assert pm.patch_profile("SwapProf", proxy="")
    gui._refresh_profiles()
    assert "SwapProf" not in gui._proxy_checks

    # Off-page / filtered-out profile proxy change still clears cache before pagination.
    assert pm.patch_profile("SwapProf", proxy=proxy_a)
    gui._refresh_profiles()
    gui._on_check_profile_proxy("SwapProf")
    workers[2].join(timeout=3)
    assert "SwapProf" in gui._proxy_checks
    gui.state.search_query = "other"
    assert pm.patch_profile("SwapProf", proxy=proxy_b)
    gui._refresh_profiles()
    assert "SwapProf" not in gui._proxy_checks
    gui.state.search_query = ""

    # Late worker completion before any refresh cleans up its own entry on mismatch.
    started_late = threading.Event()
    release_late = threading.Event()

    def _late_check(proxy):
        seen_proxies.append(proxy)
        if len(seen_proxies) == 4:
            started_late.set()
            assert release_late.wait(timeout=5)
        return True, "Proxy working. IP: 203.0.113.20"

    gui.ps = SimpleNamespace(check_proxy_sync=_late_check)
    gui._refresh_profiles()
    gui._on_check_profile_proxy("SwapProf")
    assert started_late.wait(timeout=3)
    assert pm.patch_profile("SwapProf", proxy=proxy_a)
    release_late.set()
    workers[3].join(timeout=3)
    assert "SwapProf" not in gui._proxy_checks


def test_out_of_range_last_launched_timestamp_sanitized_in_zip_and_formatter(tmp_path, monkeypatch):
    import json
    import time
    import zipfile

    from src.models.profile import valid_timestamp
    from src.services.profile import manager as pm_mod
    from src.ui import app as app_mod
    from src.ui.components.factory import build_ui_refs
    from src.ui.components.profile_card import format_last_launched

    assert valid_timestamp(1_800_000_000_000_000_000) is None
    assert valid_timestamp(1_800_000_000_000) is None
    assert valid_timestamp(10**400) is None
    assert valid_timestamp(float("inf")) is None
    assert valid_timestamp(float("nan")) is None
    assert valid_timestamp(True) is None
    assert valid_timestamp(0) is None
    assert valid_timestamp(-5) is None

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    assert pm.add_profile("GoodProf", "", "macos")
    assert pm.record_launch("GoodProf", timestamp=time.time() - 120)
    assert pm.record_launch("GoodProf", timestamp=1_800_000_000_000_000_000) is False

    bad_zip = tmp_path / "bad_ts.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr(
            "profile.json",
            json.dumps(
                {
                    "name": "NanoTsProf",
                    "os_type": "macos",
                    "engine": "camoufox",
                    "last_launched_at": 1_800_000_000_000_000_000,
                }
            ),
        )
    ok, _ = pm.import_profile(str(bad_zip))
    assert ok is True

    reloaded = pm_mod.ProfileManager()
    assert reloaded.profiles["NanoTsProf"].last_launched_at is None
    assert reloaded.profiles["GoodProf"].last_launched_at is not None

    container = SimpleNamespace(
        profile_manager=reloaded,
        browser_launcher=SimpleNamespace(
            is_running=lambda _: False,
            running_profile_names=lambda: set(),
            running_count=lambda: 0,
        ),
        proxy_service=SimpleNamespace(),
        proxy_pool=SimpleNamespace(list_entries=lambda: []),
        extension_service=SimpleNamespace(list_entries=lambda: []),
        warming_scheduler=SimpleNamespace(list_tasks=lambda: []),
        event_bus=SimpleNamespace(subscribe=lambda *_: None),
    )
    gui = app_mod.App(container)
    gui.page = Page()
    gui._sidebar_proxy_badge = ft.Text("0")
    gui._sidebar_warming_badge = ft.Text("0")
    gui.refs = build_ui_refs(
        pm=reloaded,
        on_change_page=lambda _: None,
        file_picker=None,
        on_search=lambda _: None,
    )
    gui._refresh_profiles()
    assert set(gui._row_cache) == {"GoodProf", "NanoTsProf"}

    assert format_last_launched(1_800_000_000_000_000_000)[0] == "Never launched"
    monkeypatch.setattr(
        "src.ui.components.profile_card.time.localtime",
        lambda _ts: (_ for _ in ()).throw(OSError(84, "Value too large")),
    )
    assert format_last_launched(1_700_000_000.0)[0] == "Never launched"


def test_dashboard_quick_check_recovers_after_disconnected_session_reconnect(tmp_path, monkeypatch):
    import asyncio
    import threading

    from src.services.profile import manager as pm_mod
    from src.ui import app as app_mod
    from src.ui.components.factory import build_ui_refs
    from src.ui.dialogs.profile import _schedule_on_ui, _ui_page_loop

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))

    pm = pm_mod.ProfileManager()
    proxy_a = "http://198.51.100.10:8080"
    assert pm.add_profile("ReconnectProf", proxy_a, "macos")

    loop_ready = threading.Event()
    loop_holder: dict[str, asyncio.AbstractEventLoop] = {}

    def _run_loop() -> None:
        ev_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(ev_loop)
        loop_holder["loop"] = ev_loop
        loop_ready.set()
        ev_loop.run_forever()
        ev_loop.close()

    loop_thread = threading.Thread(target=_run_loop, daemon=True)
    loop_thread.start()
    assert loop_ready.wait(timeout=3)
    ev_loop = loop_holder["loop"]

    try:
        workers: list[threading.Thread] = []
        orig_thread = threading.Thread

        def _tracked_thread(*, target, daemon=True):
            t = orig_thread(target=target, daemon=daemon)
            workers.append(t)
            return t

        monkeypatch.setattr(app_mod.threading, "Thread", _tracked_thread)

        class _DummySess:
            def __init__(self, loop):
                self.connection = SimpleNamespace(loop=loop)

        class ReconnectPage(ft.Page):
            def __init__(self):
                self._sess_ref = _DummySess(ev_loop)
                super().__init__(sess=self._sess_ref)
                self.run_task_calls = 0
                self.updates = 0

            def run_task(self, handler, *args, **kwargs):
                self.run_task_calls += 1
                return asyncio.run_coroutine_threadsafe(handler(*args, **kwargs), ev_loop)

            def update(self):
                self.updates += 1

        page = ReconnectPage()
        started = threading.Event()
        release = threading.Event()
        seen_proxies: list[str] = []

        def _check(proxy):
            seen_proxies.append(proxy)
            if len(seen_proxies) == 1:
                started.set()
                assert release.wait(timeout=5)
            return True, "Proxy working. IP: 198.51.100.10"

        container = SimpleNamespace(
            profile_manager=pm,
            browser_launcher=SimpleNamespace(
                is_running=lambda _: False,
                running_profile_names=lambda: set(),
                running_count=lambda: 0,
            ),
            proxy_service=SimpleNamespace(check_proxy_sync=_check),
            proxy_pool=SimpleNamespace(list_entries=lambda: []),
            extension_service=SimpleNamespace(list_entries=lambda: []),
            warming_scheduler=SimpleNamespace(list_tasks=lambda: []),
            event_bus=SimpleNamespace(subscribe=lambda *_: None),
        )
        gui = app_mod.App(container)
        gui.page = page
        gui._sidebar_proxy_badge = ft.Text("0")
        gui._sidebar_warming_badge = ft.Text("0")
        gui.refs = build_ui_refs(
            pm=pm,
            on_change_page=lambda _: None,
            file_picker=None,
            on_search=lambda _: None,
        )
        gui._refresh_profiles()

        # Disconnected real ft.Page never invokes page.run_task and reports unschedulable.
        page._sess_ref.connection = None
        assert _ui_page_loop(page) == (False, None)
        assert _schedule_on_ui(page, lambda: None) is False
        assert page.run_task_calls == 0

        # Reconnect, start quick check, then drop WebSocket connection before worker finishes.
        page._sess_ref.connection = SimpleNamespace(loop=ev_loop)
        gui._on_check_profile_proxy("ReconnectProf")
        assert started.wait(timeout=3)
        assert gui._proxy_check_state_for(pm.profiles["ReconnectProf"])[0] == "checking"

        page._sess_ref.connection = None
        release.set()
        workers[0].join(timeout=3)

        assert page.run_task_calls == 0
        seq, cached_proxy, status, msg = gui._proxy_checks["ReconnectProf"]
        assert (cached_proxy, status, msg) == (proxy_a, "ok", "Proxy working. IP: 198.51.100.10")
        assert gui.state.consume_refresh() is True
        assert any(
            "[ReconnectProf] Proxy working." in line for line in gui.state.get_all_log_lines()
        )

        # Restore real result via reconnect + _on_page_connect, and verify same-proxy recheck works.
        page._sess_ref.connection = SimpleNamespace(loop=ev_loop)
        gui._on_page_connect()

        row = gui._row_cache["ReconnectProf"][1]
        row_btn = next(
            c for c in walk(row) if getattr(c, "key", None) == "row_check_proxy_btn_ReconnectProf"
        )
        assert row_btn.disabled is False
        assert row_btn.icon == ft.Icons.CHECK_CIRCLE_OUTLINE_ROUNDED

        gui._on_check_profile_proxy("ReconnectProf")
        workers[1].join(timeout=3)
        ev_loop.call_soon_threadsafe(lambda: None)
        deadline = threading.Event()
        for _ in range(50):
            if gui._proxy_check_state_for(pm.profiles["ReconnectProf"]) == (
                "ok",
                "Proxy working. IP: 198.51.100.10",
            ):
                break
            deadline.wait(0.02)
        assert seen_proxies == [proxy_a, proxy_a]
        assert gui._proxy_check_state_for(pm.profiles["ReconnectProf"]) == (
            "ok",
            "Proxy working. IP: 198.51.100.10",
        )

        # Stale worker completion arriving while disconnected must not overwrite a newer checking entry.
        started_stale = threading.Event()
        release_stale = threading.Event()

        def _stale_check(proxy):
            seen_proxies.append(proxy)
            if len(seen_proxies) == 3:
                started_stale.set()
                assert release_stale.wait(timeout=5)
                return False, "Stale failure"
            return True, "Proxy working. IP: 198.51.100.10"

        gui.ps = SimpleNamespace(check_proxy_sync=_stale_check)
        gui._on_check_profile_proxy("ReconnectProf")
        assert started_stale.wait(timeout=3)
        with gui._proxy_check_lock:
            newer_seq = gui._proxy_check_seq["ReconnectProf"] + 1
            gui._proxy_check_seq["ReconnectProf"] = newer_seq
            gui._proxy_checks["ReconnectProf"] = (newer_seq, proxy_a, "checking", "Checking...")
        page._sess_ref.connection = None
        release_stale.set()
        workers[2].join(timeout=3)
        assert gui._proxy_checks["ReconnectProf"] == (newer_seq, proxy_a, "checking", "Checking...")
    finally:
        ev_loop.call_soon_threadsafe(ev_loop.stop)
        loop_thread.join(timeout=3)


def test_dashboard_row_cache_updates_last_launched_tooltip_within_same_relative_bucket(
    tmp_path, monkeypatch
):
    import json
    import time
    import zipfile

    from src.core.strings import current_language, set_language
    from src.services.profile import manager as pm_mod
    from src.ui import app as app_mod
    from src.ui.components.factory import build_ui_refs
    from src.ui.components.profile_card import format_last_launched

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))

    prev_lang = current_language()
    set_language("en")
    try:
        now = time.time()
        ts1 = now - 790 * 86400
        ts2 = now - 730 * 86400
        text1, tip1 = format_last_launched(ts1)
        text2, tip2 = format_last_launched(ts2)
        assert text1 == text2 == "2 years ago"
        assert tip1 != tip2

        pm = pm_mod.ProfileManager()
        assert pm.add_profile("TooltipProf", "", "macos")
        assert pm.record_launch("TooltipProf", timestamp=ts1)

        container = SimpleNamespace(
            profile_manager=pm,
            browser_launcher=SimpleNamespace(
                is_running=lambda _: False,
                running_profile_names=lambda: set(),
                running_count=lambda: 0,
            ),
            proxy_service=SimpleNamespace(),
            proxy_pool=SimpleNamespace(list_entries=lambda: []),
            extension_service=SimpleNamespace(list_entries=lambda: []),
            warming_scheduler=SimpleNamespace(list_tasks=lambda: []),
            event_bus=SimpleNamespace(subscribe=lambda *_: None),
        )
        gui = app_mod.App(container)
        gui.page = Page()
        gui._sidebar_proxy_badge = ft.Text("0")
        gui._sidebar_warming_badge = ft.Text("0")
        gui.refs = build_ui_refs(
            pm=pm,
            on_change_page=lambda _: None,
            file_picker=None,
            on_search=lambda _: None,
        )
        gui._refresh_profiles()

        row1 = gui._row_cache["TooltipProf"][1]
        sub1 = next(
            c for c in walk(row1) if getattr(c, "key", None) == "status_last_launched_TooltipProf"
        )
        assert sub1.value == text1
        assert sub1.tooltip == tip1

        zip_path = tmp_path / "overwrite_ts.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr(
                "profile.json",
                json.dumps(
                    {
                        "name": "TooltipProf",
                        "os_type": "macos",
                        "engine": "camoufox",
                        "display_order": pm.profiles["TooltipProf"].display_order,
                        "last_launched_at": ts2,
                    }
                ),
            )
        ok, _ = pm.import_profile(str(zip_path), overwrite=True)
        assert ok is True

        gui._refresh_profiles()
        row2 = gui._row_cache["TooltipProf"][1]
        sub2 = next(
            c for c in walk(row2) if getattr(c, "key", None) == "status_last_launched_TooltipProf"
        )
        assert row2 is not row1
        assert sub2.value == text2
        assert sub2.tooltip == tip2
    finally:
        set_language(prev_lang)


@pytest.mark.parametrize("mode", ["success", "error"])
def test_edit_proxy_modal_check_ip_recovers_after_same_session_reconnect(
    tmp_path, monkeypatch, mode
):
    import asyncio
    import threading

    from src.core.strings import get_string
    from src.services.profile import manager as pm_mod
    from src.services.proxy.geo_check import GeoCheckResult, SourceResult
    from src.ui import app as app_mod
    from src.ui.dialogs import profile as profile_dlg

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    proxy_a = "http://198.51.100.10:8080"
    assert pm.add_profile("ModalReconnect", proxy_a, "macos")

    loop_ready = threading.Event()
    loop_holder: dict[str, asyncio.AbstractEventLoop] = {}

    def _run_loop() -> None:
        ev_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(ev_loop)
        loop_holder["loop"] = ev_loop
        loop_ready.set()
        ev_loop.run_forever()
        ev_loop.close()

    loop_thread = threading.Thread(target=_run_loop, daemon=True)
    loop_thread.start()
    assert loop_ready.wait(timeout=3)
    ev_loop = loop_holder["loop"]

    try:
        workers: list[threading.Thread] = []
        orig_thread = threading.Thread

        def _tracked_thread(*, target, daemon=True):
            t = orig_thread(target=target, daemon=daemon)
            workers.append(t)
            return t

        monkeypatch.setattr(profile_dlg, "threading", SimpleNamespace(Thread=_tracked_thread))

        class _DummySess:
            def __init__(self, loop):
                self.connection = SimpleNamespace(loop=loop)

        class ModalReconnectPage(ft.Page):
            def __init__(self):
                self._sess_ref = _DummySess(ev_loop)
                super().__init__(sess=self._sess_ref)
                self.dialog = None
                self.run_task_calls = 0
                self.update_threads: list[bool] = []

            def show_dialog(self, dialog):
                dialog.open = True
                self.dialog = dialog
                self.dialog_stack = ft.Column(controls=[dialog])
                dialog._parent = ref(self.dialog_stack)

            def pop_dialog(self):
                if self.dialog is not None:
                    self.dialog.open = False

            def run_task(self, handler, *args, **kwargs):
                self.run_task_calls += 1
                return asyncio.run_coroutine_threadsafe(handler(*args, **kwargs), ev_loop)

            def update(self):
                try:
                    on_loop = asyncio.get_running_loop() is ev_loop
                except RuntimeError:
                    on_loop = False
                self.update_threads.append(on_loop)

        page = ModalReconnectPage()
        gui = app_mod.App(
            SimpleNamespace(
                profile_manager=pm,
                browser_launcher=SimpleNamespace(
                    is_running=lambda _: False,
                    running_profile_names=lambda: set(),
                    running_count=lambda: 0,
                ),
                proxy_service=SimpleNamespace(),
                proxy_pool=SimpleNamespace(list_entries=lambda: []),
                extension_service=SimpleNamespace(list_entries=lambda: []),
                warming_scheduler=SimpleNamespace(list_tasks=lambda: []),
                event_bus=SimpleNamespace(subscribe=lambda *_: None),
            )
        )
        gui.page = page

        geo_entered = threading.Event()
        geo_release = threading.Event()
        geo_calls: list[str] = []

        def _fake_geo(proxy, _tz, _loc):
            geo_calls.append(proxy or "")
            if len(geo_calls) == 1:
                geo_entered.set()
                assert geo_release.wait(timeout=5)
                if mode == "error":
                    raise RuntimeError("transient geo failure")
            return GeoCheckResult(
                exit_ip="198.51.100.10",
                country="FR",
                auto_timezone="Europe/Paris",
                suggested_locale="fr-FR",
                timezone="Europe/Paris",
                timezone_pinned=False,
                locale="fr-FR",
                locale_pinned=False,
                sources=[
                    SourceResult(
                        "ipinfo", ip="198.51.100.10", country="FR", timezone="Europe/Paris"
                    )
                ],
                warnings=[],
            )

        monkeypatch.setattr(profile_dlg, "check_geo", _fake_geo)

        open_profile_field_dialog(
            page,
            pm.profiles["ModalReconnect"],
            "proxy",
            lambda _val: None,
        )
        ip_btn = next(
            c for c in walk(page.dialog.content) if getattr(c, "key", None) == "field_check_ip_btn"
        )
        page.run_task_calls = 0
        page.update_threads.clear()

        # Start lookup, then drop transport while session stays alive.
        ip_btn.on_click(None)
        assert geo_entered.wait(timeout=3)
        assert ip_btn.disabled is True
        page.update_threads.clear()

        page._sess_ref.connection = None
        geo_release.set()
        workers[-1].join(timeout=3)

        # Worker must not invoke run_task or mutate controls off-loop when disconnected.
        assert page.run_task_calls == 0
        assert ip_btn.disabled is True
        assert len(geo_calls) == 1

        # Reconnect same Page/Session and fire App._on_page_connect on UI loop.
        page._sess_ref.connection = SimpleNamespace(loop=ev_loop)
        done = threading.Event()

        async def _on_reconnect() -> None:
            gui._on_page_connect()
            done.set()

        asyncio.run_coroutine_threadsafe(_on_reconnect(), ev_loop).result(timeout=3)
        assert done.wait(timeout=3)

        assert page.dialog.open is True
        assert ip_btn.disabled is False
        assert ip_btn.content.value == get_string("check_proxy_ip")
        assert len(geo_calls) == 1  # Never auto-reruns WAN check on reconnect.
        assert page.update_threads and all(page.update_threads)

        # Second click on the same proxy in the still-open modal runs and completes.
        ip_btn.on_click(None)
        workers[-1].join(timeout=3)
        assert len(geo_calls) == 2
        assert ip_btn.disabled is False
        rendered_texts = [
            c.value
            for c in walk(page.dialog.content)
            if isinstance(c, ft.Text) and isinstance(c.value, str)
        ]
        assert any("198.51.100.10" in txt for txt in rendered_texts)
        assert any("Europe/Paris" in txt for txt in rendered_texts)
        page.dialog.on_dismiss(None)
    finally:
        ev_loop.call_soon_threadsafe(ev_loop.stop)
        loop_thread.join(timeout=3)


def test_edit_proxy_reconnect_recovery_guards_closed_changed_newer_and_destroyed(
    tmp_path, monkeypatch
):
    import asyncio
    import threading

    from src.services.profile import manager as pm_mod
    from src.services.proxy.geo_check import GeoCheckResult, SourceResult
    from src.ui.dialogs import profile as profile_dlg

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    assert pm.add_profile("GuardProf", "http://198.51.100.10:8080", "macos")

    loop_ready = threading.Event()
    loop_holder: dict[str, asyncio.AbstractEventLoop] = {}

    def _run_loop() -> None:
        ev_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(ev_loop)
        loop_holder["loop"] = ev_loop
        loop_ready.set()
        ev_loop.run_forever()
        ev_loop.close()

    loop_thread = threading.Thread(target=_run_loop, daemon=True)
    loop_thread.start()
    assert loop_ready.wait(timeout=3)
    ev_loop = loop_holder["loop"]

    try:
        workers: list[threading.Thread] = []
        orig_thread = threading.Thread

        def _tracked_thread(*, target, daemon=True):
            t = orig_thread(target=target, daemon=daemon)
            workers.append(t)
            return t

        monkeypatch.setattr(profile_dlg, "threading", SimpleNamespace(Thread=_tracked_thread))

        class _DummySess:
            def __init__(self, loop):
                self.connection = SimpleNamespace(loop=loop)

        class GuardPage(ft.Page):
            def __init__(self):
                self._sess_ref = _DummySess(ev_loop)
                super().__init__(sess=self._sess_ref)
                self.dialog = None

            def show_dialog(self, dialog):
                dialog.open = True
                self.dialog = dialog
                self.dialog_stack = ft.Column(controls=[dialog])
                dialog._parent = ref(self.dialog_stack)

            def run_task(self, handler, *args, **kwargs):
                return asyncio.run_coroutine_threadsafe(handler(*args, **kwargs), ev_loop)

            def update(self):
                pass

        def _make_geo(entered: threading.Event, release: threading.Event):
            def _geo(_proxy, _tz, _loc):
                entered.set()
                assert release.wait(timeout=5)
                return GeoCheckResult(
                    exit_ip="198.51.100.10",
                    country="FR",
                    auto_timezone="Europe/Paris",
                    suggested_locale="fr-FR",
                    timezone="Europe/Paris",
                    timezone_pinned=False,
                    locale="fr-FR",
                    locale_pinned=False,
                    sources=[
                        SourceResult(
                            "ipinfo", ip="198.51.100.10", country="FR", timezone="Europe/Paris"
                        )
                    ],
                    warnings=[],
                )

            return _geo

        # 1. Closed dialog before reconnect -> flush is a no-op.
        p1 = GuardPage()
        e1, r1 = threading.Event(), threading.Event()
        monkeypatch.setattr(profile_dlg, "check_geo", _make_geo(e1, r1))
        open_profile_field_dialog(p1, pm.profiles["GuardProf"], "proxy", lambda _v: None)
        btn1 = next(
            c for c in walk(p1.dialog.content) if getattr(c, "key", None) == "field_check_ip_btn"
        )
        btn1.on_click(None)
        assert e1.wait(timeout=3)
        p1._sess_ref.connection = None
        r1.set()
        workers[-1].join(timeout=3)
        p1.dialog.on_dismiss(None)
        p1._sess_ref.connection = SimpleNamespace(loop=ev_loop)
        asyncio.run_coroutine_threadsafe(
            _async_call(lambda: profile_dlg._flush_reconnect_callbacks(p1)),
            ev_loop,
        ).result(timeout=3)
        assert not hasattr(profile_dlg, "_reconnect_callbacks")
        assert not getattr(p1._sess_ref, profile_dlg._RECONNECT_ATTR, None)

        # 2. Proxy changed while disconnected -> flush must not touch newer check's button.
        p2 = GuardPage()
        e2, r2 = threading.Event(), threading.Event()
        monkeypatch.setattr(profile_dlg, "check_geo", _make_geo(e2, r2))
        open_profile_field_dialog(p2, pm.profiles["GuardProf"], "proxy", lambda _v: None)
        btn2 = next(
            c for c in walk(p2.dialog.content) if getattr(c, "key", None) == "field_check_ip_btn"
        )
        proxy_box2 = next(
            c
            for c in walk(p2.dialog.content)
            if isinstance(c, ft.TextField) and "198.51.100.10" in (c.value or "")
        )
        btn2.on_click(None)
        assert e2.wait(timeout=3)
        p2._sess_ref.connection = None
        r2.set()
        workers[-1].join(timeout=3)
        proxy_box2.value = "http://203.0.113.99:8080"
        proxy_box2.on_change(None)
        # Reconnect and immediately start a newer check; stale queued callback must not unlock btn2.
        p2._sess_ref.connection = SimpleNamespace(loop=ev_loop)
        e2_new, r2_new = threading.Event(), threading.Event()
        monkeypatch.setattr(profile_dlg, "check_geo", _make_geo(e2_new, r2_new))
        btn2.on_click(None)
        assert e2_new.wait(timeout=3)
        asyncio.run_coroutine_threadsafe(
            _async_call(lambda: profile_dlg._flush_reconnect_callbacks(p2)), ev_loop
        ).result(timeout=3)
        assert btn2.disabled is True
        r2_new.set()
        workers[-1].join(timeout=3)
        rendered_texts2 = [
            c.value
            for c in walk(p2.dialog.content)
            if isinstance(c, ft.Text) and isinstance(c.value, str)
        ]
        assert any("198.51.100.10" in txt for txt in rendered_texts2)
        assert any("Europe/Paris" in txt for txt in rendered_texts2)
        p2.dialog.on_dismiss(None)

        # 3. Destroyed session -> _run_on_ui returns _UI_ABORTED and _queue_on_reconnect returns False.
        import gc

        class _DeadSess:
            pass

        dead_sess = _DeadSess()
        dead_page = ft.Page(sess=dead_sess)  # type: ignore[arg-type]
        del dead_sess
        gc.collect()
        assert profile_dlg._session_alive(dead_page) is False
        assert profile_dlg._run_on_ui(dead_page, lambda: 1) is profile_dlg._UI_ABORTED
        assert profile_dlg._queue_on_reconnect(dead_page, lambda: None) is False

        # 4. Race window: _queue_on_reconnect flushes immediately if transport already reconnected.
        p3 = GuardPage()
        ran = threading.Event()
        assert profile_dlg._queue_on_reconnect(p3, ran.set) is True
        assert ran.wait(timeout=3)
    finally:
        ev_loop.call_soon_threadsafe(ev_loop.stop)
        loop_thread.join(timeout=3)


async def _async_call(fn):
    fn()


def test_edit_proxy_abandoned_session_releases_page_and_rejects_late_close(tmp_path, monkeypatch):
    import asyncio
    import gc
    import threading
    import weakref

    from flet.messaging.session import Session

    from src.services.profile import manager as pm_mod
    from src.services.proxy.geo_check import GeoCheckResult, SourceResult
    from src.ui.dialogs import profile as profile_dlg

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    assert pm.add_profile("AbandonedProf", "http://198.51.100.10:8080", "macos")

    loop_ready = threading.Event()
    loop_holder: dict[str, asyncio.AbstractEventLoop] = {}

    def _run_loop() -> None:
        ev_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(ev_loop)
        loop_holder["loop"] = ev_loop
        loop_ready.set()
        ev_loop.run_forever()
        ev_loop.close()

    loop_thread = threading.Thread(target=_run_loop, daemon=True)
    loop_thread.start()
    assert loop_ready.wait(timeout=3)
    ev_loop = loop_holder["loop"]

    try:
        workers: list[threading.Thread] = []
        orig_thread = threading.Thread

        def _tracked_thread(*, target, daemon=True):
            t = orig_thread(target=target, daemon=daemon)
            workers.append(t)
            return t

        monkeypatch.setattr(profile_dlg, "threading", SimpleNamespace(Thread=_tracked_thread))

        class _DummyConn:
            def __init__(self, loop):
                self.loop = loop
                self.pubsubhub = SimpleNamespace(unsubscribe_all=lambda _sid: None)

            def dispose(self):
                pass

        def _make_geo(entered: threading.Event, release: threading.Event):
            def _geo(_proxy, _tz, _loc):
                entered.set()
                assert release.wait(timeout=5)
                return GeoCheckResult(
                    exit_ip="198.51.100.10",
                    country="FR",
                    auto_timezone="Europe/Paris",
                    suggested_locale="fr-FR",
                    timezone="Europe/Paris",
                    timezone_pinned=False,
                    locale="fr-FR",
                    locale_pinned=False,
                    sources=[
                        SourceResult(
                            "ipinfo", ip="198.51.100.10", country="FR", timezone="Europe/Paris"
                        )
                    ],
                    warnings=[],
                )

            return _geo

        def _attach_modal_stubs(page: ft.Page) -> None:
            def _show_dialog(dialog):
                dialog.open = True
                page.overlay.append(dialog)

            def _pop_dialog():
                for dlg in page.overlay:
                    dlg.open = False

            page.show_dialog = _show_dialog  # type: ignore[method-assign]
            page.pop_dialog = _pop_dialog  # type: ignore[method-assign]
            page.run_task = (  # type: ignore[method-assign]
                lambda handler, *args, **kwargs: asyncio.run_coroutine_threadsafe(
                    handler(*args, **kwargs), ev_loop
                )
            )
            page.update = lambda: None  # type: ignore[method-assign]

        # 1. Abandoned tab before lookup finishes (no reconnect): Session eviction frees Page.
        def _run_abandoned() -> tuple[weakref.ref[Session], weakref.ref[ft.Page]]:
            entered, release = threading.Event(), threading.Event()
            monkeypatch.setattr(profile_dlg, "check_geo", _make_geo(entered, release))
            sess = Session(_DummyConn(ev_loop))  # type: ignore[arg-type]
            page = sess.page
            _attach_modal_stubs(page)
            open_profile_field_dialog(page, pm.profiles["AbandonedProf"], "proxy", lambda _v: None)
            ip_btn = next(
                c
                for c in walk(page.overlay[-1].content)
                if getattr(c, "key", None) == "field_check_ip_btn"
            )
            ip_btn.on_click(None)
            assert entered.wait(timeout=3)
            sess._Session__conn = None
            release.set()
            workers[-1].join(timeout=3)
            workers.clear()
            assert not hasattr(profile_dlg, "_reconnect_callbacks")
            pending = getattr(sess, profile_dlg._RECONNECT_ATTR, None)
            assert isinstance(pending, list) and len(pending) == 1
            return weakref.ref(sess), weakref.ref(page)

        wr_sess, wr_page = _run_abandoned()
        gc.collect()
        assert wr_sess() is None
        assert wr_page() is None

        # 2. Late worker completion after Session.close() before GC must not enqueue or run.
        entered2, release2 = threading.Event(), threading.Event()
        monkeypatch.setattr(profile_dlg, "check_geo", _make_geo(entered2, release2))
        sess2 = Session(_DummyConn(ev_loop))  # type: ignore[arg-type]
        page2 = sess2.page
        _attach_modal_stubs(page2)
        open_profile_field_dialog(page2, pm.profiles["AbandonedProf"], "proxy", lambda _v: None)
        ip_btn2 = next(
            c
            for c in walk(page2.overlay[-1].content)
            if getattr(c, "key", None) == "field_check_ip_btn"
        )
        ip_btn2.on_click(None)
        assert entered2.wait(timeout=3)
        sess2._Session__conn = None
        asyncio.run_coroutine_threadsafe(_async_call(sess2.close), ev_loop).result(timeout=3)
        release2.set()
        workers[-1].join(timeout=3)
        workers.clear()

        assert profile_dlg._session_alive(page2) is False
        assert profile_dlg._run_on_ui(page2, lambda: 1) is profile_dlg._UI_ABORTED
        assert profile_dlg._queue_on_reconnect(page2, lambda: None) is False
        assert getattr(sess2, profile_dlg._RECONNECT_ATTR, None) is None

        # Pre-queued callback on a subsequently closed session is discarded by flush, never run.
        ran_after_close: list[bool] = []
        setattr(sess2, profile_dlg._RECONNECT_ATTR, [lambda: ran_after_close.append(True)])
        profile_dlg._flush_reconnect_callbacks(page2)
        assert ran_after_close == []
        assert getattr(sess2, profile_dlg._RECONNECT_ATTR, None) is None
    finally:
        ev_loop.call_soon_threadsafe(ev_loop.stop)
        loop_thread.join(timeout=3)


def test_app_reconcile_loop_stops_on_close_keeps_running_on_disconnect_and_restarts_for_new_session(
    tmp_path, monkeypatch
):
    import asyncio
    import gc
    import threading
    import time
    import weakref

    from flet.messaging.session import Session

    from src.services.profile import manager as pm_mod
    from src.ui import app as app_mod

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    assert pm.add_profile("ReconcileProf", "", "macos", engine="chrome")

    loop_ready = threading.Event()
    loop_holder: dict[str, asyncio.AbstractEventLoop] = {}

    def _run_loop() -> None:
        ev_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(ev_loop)
        loop_holder["loop"] = ev_loop
        loop_ready.set()
        ev_loop.run_forever()
        ev_loop.close()

    loop_thread = threading.Thread(target=_run_loop, daemon=True)
    loop_thread.start()
    assert loop_ready.wait(timeout=3)
    ev_loop = loop_holder["loop"]

    class _DummyConn:
        def __init__(self, loop):
            self.loop = loop
            self.pubsubhub = SimpleNamespace(unsubscribe_all=lambda _sid: None)

        def dispose(self):
            pass

    def _make_session_page() -> tuple[Session, ft.Page]:
        sess = Session(_DummyConn(ev_loop))  # type: ignore[arg-type]
        page = sess.page
        page.update = lambda: None  # type: ignore[method-assign]
        page.show_dialog = lambda _dlg: None  # type: ignore[method-assign]
        page.pop_dialog = lambda: None  # type: ignore[method-assign]
        return sess, page

    try:
        gui = app_mod.App(
            SimpleNamespace(
                profile_manager=pm,
                browser_launcher=SimpleNamespace(
                    is_running=lambda _: False,
                    running_profile_names=lambda: set(),
                    running_count=lambda: 0,
                ),
                proxy_service=SimpleNamespace(),
                proxy_pool=SimpleNamespace(list_entries=lambda: []),
                extension_service=SimpleNamespace(list_entries=lambda: []),
                warming_scheduler=SimpleNamespace(
                    list_tasks=lambda: [],
                    start_daemon=lambda *a, **kw: None,
                ),
                event_bus=SimpleNamespace(subscribe=lambda *_: None),
            )
        )
        gui.preferences_file = str(tmp_path / "preferences.json")

        def _start_s1() -> tuple[weakref.ref[Session], weakref.ref[ft.Page], object]:
            holder: dict[str, object] = {}

            async def _init_and_wait() -> tuple[weakref.ref[Session], weakref.ref[ft.Page], object]:
                sess1, page1 = _make_session_page()
                gui._main(page1)
                task1 = gui._reconcile_task
                assert task1 is not None and not task1.done()
                holder["refs"] = (sess1, page1, task1)
                return weakref.ref(sess1), weakref.ref(page1), task1

            wr_sess1, wr_page1, task1 = asyncio.run_coroutine_threadsafe(
                _init_and_wait(), ev_loop
            ).result(timeout=3)
            sess1, page1, _ = holder.pop("refs")  # type: ignore[misc]

            # 1. Temporary disconnect (no close) keeps reconcile loop alive on page1.
            sess1._Session__conn = None  # type: ignore[attr-defined]
            time.sleep(0.2)
            assert gui.page is page1
            assert not task1.done()  # type: ignore[attr-defined]

            # 2. Session close + on_close stops task1 and drops all App refs to page1/sess1.
            asyncio.run_coroutine_threadsafe(_async_call(sess1.close), ev_loop).result(timeout=3)
            page1.on_close(SimpleNamespace(page=page1))  # type: ignore[arg-type]
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and not task1.done():  # type: ignore[attr-defined]
                time.sleep(0.02)
            assert task1.done()  # type: ignore[attr-defined]
            asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), ev_loop).result(timeout=3)
            assert gui.page is None
            return wr_sess1, wr_page1, task1

        wr_sess1, wr_page1, task1 = _start_s1()
        del task1
        gc.collect()
        assert wr_sess1() is None
        assert wr_page1() is None

        # 3. Session 2 starts fresh reconcile loop, refreshes, and ignores stale close from Session 1.
        sess2, page2 = _make_session_page()
        gui._main(page2)
        task2 = gui._reconcile_task
        assert task2 is not None and not task2.done()
        gui.state.schedule_refresh()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and gui.state._refresh_requested.is_set():
            time.sleep(0.02)
        assert not gui.state._refresh_requested.is_set()
        gui._on_page_close(SimpleNamespace(page=SimpleNamespace()))
        assert gui.page is page2
        assert not task2.done()

        # 4. Session 3 opening before Session 2's on_close fires immediately cancels task2.
        sess3, page3 = _make_session_page()
        gui._main(page3)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not task2.done():
            time.sleep(0.02)
        assert task2.done()
        assert gui.page is page3
        assert gui._reconcile_task is not None and not gui._reconcile_task.done()

        asyncio.run_coroutine_threadsafe(_async_call(sess3.close), ev_loop).result(timeout=3)
        page3.on_close(SimpleNamespace(page=page3))  # type: ignore[arg-type]
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and gui.page is not None:
            time.sleep(0.02)
        assert gui.page is None
    finally:
        ev_loop.call_soon_threadsafe(ev_loop.stop)
        loop_thread.join(timeout=3)


def test_app_web_reconnect_schedules_post_hydrate_nudge_only_when_flushed(tmp_path, monkeypatch):
    import asyncio
    import threading
    import time

    from src.services.profile import manager as pm_mod
    from src.ui import app as app_mod
    from src.ui.dialogs import profile as profile_dlg

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()

    loop_ready = threading.Event()
    loop_holder: dict[str, asyncio.AbstractEventLoop] = {}

    def _run_loop() -> None:
        ev_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(ev_loop)
        loop_holder["loop"] = ev_loop
        loop_ready.set()
        ev_loop.run_forever()
        ev_loop.close()

    loop_thread = threading.Thread(target=_run_loop, daemon=True)
    loop_thread.start()
    assert loop_ready.wait(timeout=3)
    ev_loop = loop_holder["loop"]

    class _DummySess:
        def __init__(self, loop):
            self.connection = SimpleNamespace(loop=loop)

    class _NudgePage(ft.Page):
        def __init__(self, *, web: bool):
            self._sess_ref = _DummySess(ev_loop)
            super().__init__(sess=self._sess_ref, web=web)
            self.updates = 0

        def run_task(self, handler, *args, **kwargs):
            return asyncio.run_coroutine_threadsafe(handler(*args, **kwargs), ev_loop)

        def update(self):
            self.updates += 1

    try:
        gui = app_mod.App(
            SimpleNamespace(
                profile_manager=pm,
                browser_launcher=SimpleNamespace(
                    is_running=lambda _: False,
                    running_profile_names=lambda: set(),
                    running_count=lambda: 0,
                ),
                proxy_service=SimpleNamespace(),
                proxy_pool=SimpleNamespace(list_entries=lambda: []),
                extension_service=SimpleNamespace(list_entries=lambda: []),
                warming_scheduler=SimpleNamespace(list_tasks=lambda: []),
                event_bus=SimpleNamespace(subscribe=lambda *_: None),
            )
        )

        # 1. Web page with 0 queued callbacks: no nudge scheduled.
        web_page = _NudgePage(web=True)
        gui.page = web_page
        assert profile_dlg._flush_reconnect_callbacks(web_page) == 0
        gui._on_page_connect()
        assert gui._reconnect_nudge_task is None

        # 2. Desktop page (web=False) with 1 queued callback: flushes without scheduling web nudge.
        desk_page = _NudgePage(web=False)
        gui.page = desk_page
        ran_desk: list[bool] = []
        setattr(desk_page._sess_ref, profile_dlg._RECONNECT_ATTR, [lambda: ran_desk.append(True)])
        gui._on_page_connect()
        assert ran_desk == [True]
        assert gui._reconnect_nudge_task is None

        # 3. Web page with 1 queued callback: flushes immediately, schedules finite nudge, and updates.
        gui.page = web_page
        ran_web: list[bool] = []
        setattr(web_page._sess_ref, profile_dlg._RECONNECT_ATTR, [lambda: ran_web.append(True)])
        gui._on_page_connect()
        assert ran_web == [True]
        nudge_task = gui._reconnect_nudge_task
        assert nudge_task is not None
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not nudge_task.done():
            time.sleep(0.05)
        assert nudge_task.done()
        assert web_page.updates >= 2

        # 4. Closing the web page cancels an in-flight reconnect nudge task cleanly.
        setattr(web_page._sess_ref, profile_dlg._RECONNECT_ATTR, [lambda: None])
        gui._on_page_connect()
        inflight = gui._reconnect_nudge_task
        assert inflight is not None and not inflight.done()
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.02), ev_loop).result(timeout=3)
        gui._on_page_close(SimpleNamespace(page=web_page))
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not inflight.done():
            time.sleep(0.02)
        assert inflight.done()
        assert gui._reconnect_nudge_task is None
    finally:
        ev_loop.call_soon_threadsafe(ev_loop.stop)
        loop_thread.join(timeout=3)


def test_proxy_check_error_toast_red_and_live_geo_subline_with_reconcile_cleanup(
    tmp_path, monkeypatch
):
    import threading

    from src.core.strings import current_language, set_language
    from src.services.profile import manager as pm_mod
    from src.services.proxy import geo_check
    from src.ui import app as app_mod
    from src.ui.theme.colors import COLORS

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_mod, "_schedule_on_ui", lambda _page, fn: (fn(), True)[1])
    monkeypatch.setattr(
        geo_check,
        "_camoufox_geo_cached",
        lambda ip: ("US", "America/Los_Angeles", "en-US", ""),
    )

    pm = pm_mod.ProfileManager()
    proxy_a = "http://user:pass@66.93.164.242:50100"
    proxy_b = "http://user:pass@199.7.142.171:50100"
    assert pm.add_profile("GeoRowProf", proxy_a, "macos")

    workers: list[threading.Thread] = []
    orig_thread = threading.Thread

    def _tracked_thread(*, target, daemon=True):
        t = orig_thread(target=target, daemon=daemon)
        workers.append(t)
        return t

    monkeypatch.setattr(app_mod.threading, "Thread", _tracked_thread)

    responses = [
        (False, "Proxy authentication failed (407) for http://66.93.164.242:50100"),
        (True, "Proxy working. IP: 199.7.142.171"),
    ]

    container = SimpleNamespace(
        profile_manager=pm,
        browser_launcher=SimpleNamespace(
            is_running=lambda _: False,
            running_profile_names=lambda: set(),
            running_count=lambda: 0,
        ),
        proxy_service=SimpleNamespace(check_proxy_sync=lambda _p: responses.pop(0)),
        proxy_pool=SimpleNamespace(list_entries=lambda: []),
        extension_service=SimpleNamespace(list_entries=lambda: []),
        warming_scheduler=SimpleNamespace(list_tasks=lambda: []),
        event_bus=SimpleNamespace(subscribe=lambda *_: None),
    )
    prev_lang = current_language()
    set_language("vi")
    try:
        gui = app_mod.App(container)
        gui.page = SimpleNamespace(
            title="",
            window=SimpleNamespace(width=1200, height=800, min_width=0, min_height=0),
            padding=0,
            spacing=0,
            fonts={},
            theme_mode=None,
            bgcolor="",
            theme=None,
            services=[],
            controls=[],
            add=lambda ctrl: gui.page.controls.append(ctrl),
            update=lambda: None,
            run_task=lambda *a, **kw: None,
        )
        gui._file_picker = None
        gui._build_ui()

        # 1. Failed proxy check -> red error toast and no geo subline.
        gui._on_check_profile_proxy("GeoRowProf")
        workers[0].join(timeout=3)
        assert gui._toast_banner.visible is True
        assert gui._toast_level == "error"
        assert gui._toast_banner.bgcolor == COLORS["error_tint"]
        assert gui._toast_text.color == COLORS["error_ink"]
        row_fail = gui._row_cache["GeoRowProf"][1]
        assert not any(
            getattr(c, "key", None) == "proxy_geo_hint_GeoRowProf" for c in walk(row_fail)
        )

        # 2. Switch proxy -> live proxy check -> green success toast + Location & Language subline.
        assert pm.patch_profile("GeoRowProf", proxy=proxy_b)
        gui._refresh_profiles()
        gui._on_check_profile_proxy("GeoRowProf")
        workers[1].join(timeout=3)
        assert gui._toast_level == "success"
        assert gui._toast_banner.bgcolor == COLORS["live_tint"]
        assert "US · en-US" in gui._toast_text.value
        row_ok = gui._row_cache["GeoRowProf"][1]
        geo_box = next(
            c for c in walk(row_ok) if getattr(c, "key", None) == "proxy_geo_hint_GeoRowProf"
        )
        geo_txt = next(c for c in walk(geo_box) if isinstance(c, ft.Text))
        assert geo_txt.value == "US · en-US"
        assert "Los Angeles" not in geo_txt.value
        assert "Khu vực: US · Múi giờ: America/Los_Angeles" in (geo_txt.tooltip or "")
        assert "Ngôn ngữ: en-US" in (geo_txt.tooltip or "")

        # 3. Changing proxy clears geo cache cleanly.
        assert pm.patch_profile("GeoRowProf", proxy="")
        gui._refresh_profiles()
        assert "GeoRowProf" not in gui._proxy_check_geo
    finally:
        set_language(prev_lang)


def test_last_stopped_at_lifecycle_ui_api_transfer_and_reconcile(tmp_path, monkeypatch):
    import asyncio
    import json
    import threading
    import time
    import zipfile

    from src.api.routes import browser as browser_routes
    from src.core.strings import current_language, set_language
    from src.services.profile import manager as pm_mod
    from src.services.profile.transfer import export_to_zip, import_from_zip
    from src.ui import app as app_mod
    from src.ui.actions.browser import launch_or_stop
    from src.ui.components.factory import build_ui_refs
    from src.ui.components.profile_card import effective_idle_timestamp, format_last_launched
    from src.ui.state import AppState

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    pm = pm_mod.ProfileManager()
    assert pm.add_profile("StopMeta", "", "macos", engine="chrome")

    # 1. Persistence + ZIP export/import + out-of-range sanitization.
    now = time.time()
    assert pm.record_launch("StopMeta", timestamp=now - 3600)
    assert pm.record_stop("StopMeta", timestamp=now - 300)
    reloaded = pm_mod.ProfileManager()
    assert reloaded.profiles["StopMeta"].last_stopped_at == now - 300

    export_dir = tmp_path / "export"
    export_dir.mkdir()
    exp_ok, zip_path = export_to_zip(
        reloaded.profiles["StopMeta"], str(tmp_path / "data"), str(export_dir)
    )
    assert exp_ok
    imp_ok, imported = import_from_zip(zip_path, str(tmp_path / "import_data"))
    assert imp_ok and imported.last_stopped_at == now - 300

    bad_zip = tmp_path / "bad_stop_ts.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr(
            "profile.json",
            json.dumps(
                {
                    "name": "BadStopTs",
                    "os_type": "macos",
                    "engine": "chrome",
                    "last_stopped_at": 1_800_000_000_000_000_000,
                }
            ),
        )
    bad_ok, bad_prof = import_from_zip(str(bad_zip), str(tmp_path / "import_bad"))
    assert bad_ok and bad_prof.last_stopped_at is None

    # Legacy profile with only last_launched_at falls back cleanly; stale stop < newer launch prefers launch.
    legacy = SimpleNamespace(last_stopped_at=None, last_launched_at=now - 600)
    assert effective_idle_timestamp(legacy) == (now - 600, "last_launched_tooltip")
    stale_stop = SimpleNamespace(last_stopped_at=now - 900, last_launched_at=now - 120)
    assert effective_idle_timestamp(stale_stop) == (now - 120, "last_launched_tooltip")
    stop_ts, stop_tip_key = effective_idle_timestamp(reloaded.profiles["StopMeta"])
    assert (stop_ts, stop_tip_key) == (now - 300, "last_stopped_tooltip")
    prev_lang_fmt = current_language()
    set_language("en")
    try:
        stop_label, stop_tip = format_last_launched(stop_ts, now=now, tooltip_key=stop_tip_key)
        assert stop_label == "5 minutes ago"
        assert stop_tip.startswith("Last stopped:")
    finally:
        set_language(prev_lang_fmt)

    # Stale record_stop with older launched_at must not overwrite a newer launch.
    assert pm.record_launch("StopMeta", timestamp=now - 100)
    assert pm.record_stop("StopMeta", timestamp=now - 50, launched_at=now - 3600) is False
    assert pm.profiles["StopMeta"].last_stopped_at == now - 300

    # 2. UI launch_or_stop records stop on Stop click and natural exit after ready, NOT on early launch fail.
    state = AppState()
    stop_calls: list[str] = []
    launch_calls: list[str] = []
    pm.record_launch = lambda name, timestamp=None, session_id=None: (
        launch_calls.append(name),
        True,
    )[1]
    pm.record_stop = lambda name, timestamp=None, launched_at=None, session_id=None: (
        stop_calls.append(name),
        True,
    )[1]

    captured_callbacks: dict[str, object] = {}
    running_set: set[str] = set()

    class _FakeBL:
        def is_running(self, name):
            return name in running_set

        def running_profile_names(self):
            return set(running_set)

        def running_count(self):
            return len(running_set)

        def start_thread(
            self,
            profile,
            log_cb,
            on_start=None,
            on_ready=None,
            on_stop=None,
            *,
            on_session_ready=None,
            on_session_stop=None,
        ):
            captured_callbacks["on_ready"] = on_ready
            captured_callbacks["on_stop"] = on_stop
            captured_callbacks["on_session_ready"] = on_session_ready
            captured_callbacks["on_session_stop"] = on_session_stop
            return True

        def stop_profile(self, name):
            running_set.discard(name)
            cb = captured_callbacks.get("on_session_stop")
            if callable(cb):
                cb(time.time())
            return True

    bl = _FakeBL()
    workers: list[threading.Thread] = []
    orig_thread = threading.Thread

    def _track_thread(*, target, daemon=True):
        t = orig_thread(target=target, daemon=daemon)
        workers.append(t)
        return t

    monkeypatch.setattr("src.ui.actions.browser.threading.Thread", _track_thread)

    # Early launch fail before ready -> does NOT record stop.
    launch_or_stop("StopMeta", pm, bl, state, lambda _: None)
    captured_callbacks["on_stop"]()
    captured_callbacks["on_session_stop"](time.time())
    assert stop_calls == []

    # Ready then manual exit -> records stop.
    launch_or_stop("StopMeta", pm, bl, state, lambda _: None)
    running_set.add("StopMeta")
    captured_callbacks["on_ready"]()
    running_set.discard("StopMeta")
    captured_callbacks["on_session_stop"](time.time())
    captured_callbacks["on_stop"]()
    assert launch_calls == ["StopMeta"]
    assert stop_calls == ["StopMeta"]

    # Explicit Stop button -> records stop.
    running_set.add("StopMeta")
    launch_or_stop("StopMeta", pm, bl, state, lambda _: None)
    workers[-1].join(timeout=3)
    assert stop_calls == ["StopMeta", "StopMeta"]

    # 3. API stop_browser and launch_browser natural exit record stop.
    bus = SimpleNamespace(emit=lambda: None)
    running_set.add("StopMeta")
    browser_routes.stop_browser("StopMeta", pm=pm, bl=bl, bus=bus)
    assert stop_calls == ["StopMeta", "StopMeta", "StopMeta"]

    api_bl = SimpleNamespace(
        is_running=lambda _n: False,
        start_thread=lambda profile, log_cb, on_ready=None, on_stop=None, on_session_ready=None, on_session_stop=None: (
            (
                captured_callbacks.update(
                    {
                        "api_ready": on_ready,
                        "api_stop": on_stop,
                        "api_session_ready": on_session_ready,
                        "api_session_stop": on_session_stop,
                    }
                ),
                True,
            )[1]
        ),
        wait_for_launch=lambda _n, _t: (True, None),
    )
    browser_routes.launch_browser(
        "StopMeta",
        SimpleNamespace(status_code=200),
        wait=False,
        pm=pm,
        bl=api_bl,
        bus=bus,
    )
    captured_callbacks["api_ready"]()
    captured_callbacks["api_session_stop"](time.time())
    captured_callbacks["api_stop"]()
    assert stop_calls == ["StopMeta", "StopMeta", "StopMeta", "StopMeta"]

    # 4. Dashboard hides ago while running and skips reltime refresh when all launched profiles are running.
    prev_lang = current_language()
    set_language("en")
    try:
        monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles2.json"))
        pm2 = pm_mod.ProfileManager()
        assert pm2.add_profile("LiveOnly", "", "macos")
        assert pm2.profiles["LiveOnly"].last_stopped_at is None
        pm2.profiles["LiveOnly"].last_launched_at = time.time() - 3600

        running_live = {"LiveOnly"}
        gui = app_mod.App(
            SimpleNamespace(
                profile_manager=pm2,
                browser_launcher=SimpleNamespace(
                    is_running=lambda n: n in running_live,
                    running_profile_names=lambda: set(running_live),
                    running_count=lambda: len(running_live),
                ),
                proxy_service=SimpleNamespace(),
                proxy_pool=SimpleNamespace(list_entries=lambda: []),
                extension_service=SimpleNamespace(list_entries=lambda: []),
                warming_scheduler=SimpleNamespace(list_tasks=lambda: []),
                event_bus=SimpleNamespace(subscribe=lambda *_: None),
            )
        )
        gui.page = Page()
        gui._sidebar_proxy_badge = ft.Text("0")
        gui._sidebar_warming_badge = ft.Text("0")
        gui.refs = build_ui_refs(
            pm=pm2,
            on_change_page=lambda _: None,
            file_picker=None,
            on_search=lambda _: None,
        )
        gui._refresh_profiles()
        live_row = gui._row_cache["LiveOnly"][1]
        assert not any(
            getattr(c, "key", None) == "status_last_launched_LiveOnly" for c in walk(live_row)
        )

        # While LiveOnly is running, elapsed 60s tick must NOT trigger _refresh_profiles for reltime.
        gui.state._last_running_snapshot = {"LiveOnly"}
        gui._last_reltime_tick = time.monotonic() - 120.0
        refresh_calls: list[bool] = []
        monkeypatch.setattr(gui, "_refresh_profiles", lambda: refresh_calls.append(True))

        async def stop_after_one(_):
            gui.page = None

        monkeypatch.setattr("src.ui.app.asyncio.sleep", stop_after_one)
        asyncio.run(gui._ui_reconcile_loop())
        assert refresh_calls == []
    finally:
        set_language(prev_lang)


def test_proxy_check_toast_animation_survives_table_refresh_on_real_page(tmp_path, monkeypatch):
    import asyncio
    import threading

    from src.services.profile import manager as pm_mod
    from src.services.proxy import geo_check
    from src.ui import app as app_mod

    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(
        geo_check, "_camoufox_geo_cached", lambda ip: ("US", "America/Los_Angeles", "en-US", "")
    )
    pm = pm_mod.ProfileManager()
    assert pm.add_profile("AnimProf", "http://127.0.0.1:8080", "macos")

    ev_loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=ev_loop.run_forever, daemon=True)
    loop_thread.start()

    class _DummySess:
        def __init__(self, loop):
            self.connection = SimpleNamespace(loop=loop)

    class _AnimPage(ft.Page):
        def __init__(self):
            self._sess_ref = _DummySess(ev_loop)
            super().__init__(sess=self._sess_ref, web=False)
            self.updates = 0

        def run_task(self, handler, *args, **kwargs):
            return asyncio.run_coroutine_threadsafe(handler(*args, **kwargs), ev_loop)

        def update(self):
            self.updates += 1

    monkeypatch.setattr(app_mod, "_schedule_on_ui", lambda _page, fn: (fn(), True)[1])
    workers: list[threading.Thread] = []
    orig_thread = threading.Thread

    def _tracked_thread(*, target, daemon=True):
        t = orig_thread(target=target, daemon=daemon)
        workers.append(t)
        return t

    monkeypatch.setattr(app_mod.threading, "Thread", _tracked_thread)

    def _drain_loop() -> None:
        async def _gather() -> None:
            current = asyncio.current_task()
            pending = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        asyncio.run_coroutine_threadsafe(_gather(), ev_loop).result(timeout=3)

    try:
        gui = app_mod.App(
            SimpleNamespace(
                profile_manager=pm,
                browser_launcher=SimpleNamespace(
                    is_running=lambda _: False,
                    running_profile_names=lambda: set(),
                    running_count=lambda: 0,
                ),
                proxy_service=SimpleNamespace(
                    check_proxy_sync=lambda _p: (True, "Proxy working. IP: 8.8.8.8")
                ),
                proxy_pool=SimpleNamespace(list_entries=lambda: []),
                extension_service=SimpleNamespace(list_entries=lambda: []),
                warming_scheduler=SimpleNamespace(list_tasks=lambda: []),
                event_bus=SimpleNamespace(subscribe=lambda *_: None),
            )
        )
        entered = threading.Event()
        exited = threading.Event()
        cancelled_seen: list[bool] = []
        orig_animate = gui._animate_toast_in

        async def tracked_animate(owner_page, seq):
            entered.set()
            was_cancelled = False
            try:
                await orig_animate(owner_page, seq)
            except asyncio.CancelledError:
                was_cancelled = True
                raise
            finally:
                cancelled_seen.append(was_cancelled)
                exited.set()

        monkeypatch.setattr(gui, "_animate_toast_in", tracked_animate)

        page = _AnimPage()
        gui.page = page
        gui._file_picker = None
        gui._build_ui()
        assert gui._toast_banner.visible is False

        # Trigger proxy check -> _finish calls _log(animate_in=True) and _refresh_profiles().
        gui._on_check_profile_proxy("AnimProf")
        workers[0].join(timeout=3)
        task = gui._toast_anim_task
        assert task is not None
        assert gui._toast_banner.visible is True
        assert gui._toast_banner.opacity == 0.0

        assert entered.wait(timeout=3)
        assert exited.wait(timeout=3)
        _drain_loop()
        assert task.done() and not task.cancelled()
        assert cancelled_seen == [False]
        assert gui._toast_banner.opacity == 1.0
        assert gui._toast_banner.offset == ft.Offset(0, 0)
        assert gui._toast_banner.scale == 1.0
        assert gui._toast_anim_task is None

        # Dismiss while animating enters loop, unwinds CancelledError, and cleans up.
        gui._dismiss_toast()
        entered.clear()
        exited.clear()
        gui._log("First toast")
        inflight = gui._toast_anim_task
        assert inflight is not None and not inflight.done()
        assert entered.wait(timeout=3)
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0), ev_loop).result(timeout=3)
        gui._dismiss_toast()
        assert exited.wait(timeout=3)
        _drain_loop()
        assert inflight.done() and inflight.cancelled()
        assert cancelled_seen[-1] is True
        assert gui._toast_anim_task is None
        assert gui._toast_banner.visible is False
        assert gui._toast_banner.opacity == 0.0

        # Page close cancels an in-flight animation cleanly after entering loop.
        entered.clear()
        exited.clear()
        gui._log("Second toast")
        inflight2 = gui._toast_anim_task
        assert inflight2 is not None and not inflight2.done()
        assert entered.wait(timeout=3)
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0), ev_loop).result(timeout=3)
        gui._on_page_close(SimpleNamespace(page=page))
        assert exited.wait(timeout=3)
        _drain_loop()
        assert inflight2.done() and inflight2.cancelled()
        assert cancelled_seen[-1] is True
        assert gui._toast_anim_task is None
    finally:
        _drain_loop()
        ev_loop.call_soon_threadsafe(ev_loop.stop)
        loop_thread.join(timeout=3)
        ev_loop.close()


def test_launch_action_does_not_stick_loading_when_store_unreadable_and_recovers(
    tmp_path, monkeypatch
):
    import os
    import time

    from src.services.profile import manager as pm_mod
    from src.ui.actions.browser import launch_or_stop
    from src.ui.state import AppState

    profiles_file = tmp_path / "profiles.json"
    data_dir = tmp_path / "data"
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(data_dir))

    pm = pm_mod.ProfileManager()
    assert pm.add_profile("P3Launch", "", "macos", engine="chrome")

    class _StubLauncher:
        def __init__(self) -> None:
            self.start_calls = 0

        def is_running(self, _name: str) -> bool:
            return False

        def start_thread(
            self,
            _profile,
            _log_cb,
            _on_start=None,
            on_ready=None,
            on_stop=None,
            *,
            on_session_ready=None,
            on_session_stop=None,
            **_kwargs,
        ) -> bool:
            self.start_calls += 1
            started = time.time()
            if on_session_ready is not None:
                on_session_ready(started, self.start_calls, None)
            if on_ready is not None:
                on_ready()
            if on_session_stop is not None:
                on_session_stop(started + 0.05)
            if on_stop is not None:
                on_stop()
            return True

    bl = _StubLauncher()
    state = AppState()
    logs: list[str] = []

    use_chmod = os.name != "nt" and getattr(os, "geteuid", lambda: 1)() != 0
    if use_chmod:
        try:
            profiles_file.chmod(0o000)
            launch_or_stop("P3Launch", pm, bl, state, logs.append)
            assert state.is_loading("P3Launch") is False
            assert "P3Launch" in state.failed
            assert bl.start_calls == 0
        finally:
            profiles_file.chmod(0o600)
    else:

        def _deny_read(_name: str):
            raise PermissionError(13, "Permission denied")

        with monkeypatch.context() as deny_mp:
            deny_mp.setattr(pm, "current_profile_instance_id", _deny_read)
            launch_or_stop("P3Launch", pm, bl, state, logs.append)
            assert state.is_loading("P3Launch") is False
            assert "P3Launch" in state.failed
            assert bl.start_calls == 0

    # Simulate Refresh + retry launch after store read permission is restored.
    assert pm.get_profile("P3Launch") is not None
    launch_or_stop("P3Launch", pm, bl, state, logs.append)

    assert bl.start_calls == 1
    assert state.is_loading("P3Launch") is False
    assert "P3Launch" not in state.failed
    reloaded = pm_mod.ProfileManager().profiles["P3Launch"]
    assert reloaded.last_launched_at is not None
    assert reloaded.last_stopped_at is not None
    assert reloaded.last_stopped_at >= reloaded.last_launched_at


def test_camoufox_preview_matches_per_profile_version_and_pending_notes_omit_fp(
    tmp_path, monkeypatch
):
    import json

    from src.core import config
    from src.core.strings import get_string
    from src.services.profile import manager as pm_mod
    from src.ui.dialogs import profile as profile_dlg
    from src.ui.dialogs.profile import open_profile_dialog

    data = tmp_path / "data"
    store = tmp_path / "profiles.json"
    data.mkdir()
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(data))
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(store))
    monkeypatch.setattr(config, "DATA_DIR", str(data))
    monkeypatch.setattr(config, "PROFILES_FILE", str(store))
    monkeypatch.setattr(profile_dlg, "DATA_DIR", str(data))
    monkeypatch.setattr(profile_dlg, "_installed_camoufox_version", lambda: "159.0-beta.48")

    pm = pm_mod.ProfileManager()
    assert pm.add_profile("P158", "", "macos", engine="camoufox")
    assert pm.add_profile("P159", "", "macos", engine="camoufox")
    assert pm.add_profile("PUnk", "", "macos", engine="camoufox")
    pm.profiles["P159"].core_version = "159.0-beta.48"
    pm.save_profiles(strict=True)

    raw_fp = {
        "navigator": {
            "userAgent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:150.0) Gecko/20100101 Firefox/150.0",
            "platform": "MacIntel",
            "hardwareConcurrency": 8,
        },
        "screen": {"width": 1440, "height": 900, "colorDepth": 24},
        "window": {"innerWidth": 1200, "innerHeight": 800, "devicePixelRatio": 2},
        "webgl": {"vendor": "Apple Inc.", "renderer": "Apple M1"},
    }
    fp_bytes = json.dumps({"os": "macos", "fingerprint": raw_fp}).encode("utf-8")
    for name, ini in (
        ("P158", "[Compatibility]\nLastVersion=158.0.1-beta.41_1/1\n"),
        ("P159", "[Compatibility]\nLastVersion=159.0-beta.48_1/1\n"),
    ):
        d = data / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "compatibility.ini").write_text(ini)
        (d / "fingerprint.json").write_bytes(fp_bytes)

    d_unk = data / "PUnk"
    d_unk.mkdir(parents=True, exist_ok=True)
    (d_unk / "places.sqlite").write_bytes(b"no-ini")
    (d_unk / "fingerprint.json").write_bytes(fp_bytes)

    def _open_summary(name):
        page = Page()
        open_profile_dialog(
            page,
            None,
            lambda *a, **kw: None,
            pm.profiles[name],
            profile_manager=pm,
        )
        controls = list(walk(page.dialog.content))
        by_key = {getattr(c, "key", None): c for c in controls if getattr(c, "key", None)}
        texts = [c.value for c in controls if isinstance(c, ft.Text) and isinstance(c.value, str)]
        page.dialog.on_dismiss(None)
        return by_key["fp_browser_version_value"].value, texts

    v158, t158 = _open_summary("P158")
    assert v158 == "Camoufox (Firefox) · v158.0.1-beta.41"
    assert any("rv:158.0" in t for t in t158)
    assert (data / "P158" / "fingerprint.json").read_bytes() == fp_bytes

    v159, t159 = _open_summary("P159")
    assert v159 == "Camoufox (Firefox) · v159.0-beta.48"
    assert any("rv:159.0" in t for t in t159)
    assert (data / "P159" / "fingerprint.json").read_bytes() == fp_bytes

    vunk, tunk = _open_summary("PUnk")
    assert vunk == f"Camoufox (Firefox) · {get_string('browser_version_unknown')}"
    assert any("rv:150.0" in t for t in tunk)

    # Pending 159-bound / 158-INI profile missing fingerprint.json: notes-only save omits initial_fp.
    assert pm.add_profile("PendingNotes", "", "macos", engine="camoufox")
    pm.profiles["PendingNotes"].core_version = "159.0-beta.48"
    pm._profile_instance_id["PendingNotes"] = "inst-notes"
    pm.save_profiles(strict=True)
    pdir = data / "PendingNotes"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "compatibility.ini").write_text("[Compatibility]\nLastVersion=158.0.1-beta.41_1/1\n")

    captured_kwargs = {}

    def _capture_save(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        assert pm.update_profile(
            "PendingNotes",
            "PendingNotes",
            "",
            "macos",
            notes=kwargs.get("notes"),
            initial_fingerprint=kwargs.get("initial_fingerprint"),
        )
        return None

    page = Page()
    open_profile_dialog(page, None, _capture_save, pm.profiles["PendingNotes"], profile_manager=pm)
    save_btn = next(
        c
        for action in (page.dialog.actions or [])
        for c in walk(action)
        if isinstance(c, ft.Button) and getattr(c, "content", None) == get_string("save_changes")
    )
    notes_field = next(
        c
        for c in walk(page.dialog.content)
        if isinstance(c, ft.TextField) and c.hint_text == get_string("notes_hint")
    )
    notes_field.value = "only notes"
    save_btn.on_click(None)
    assert captured_kwargs["initial_fingerprint"] is None
    assert not (pdir / "fingerprint.json").exists()
    assert pm.profiles["PendingNotes"].notes == "only notes"
    assert pm._profile_instance_id["PendingNotes"] == "inst-notes"
