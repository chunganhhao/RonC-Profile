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
