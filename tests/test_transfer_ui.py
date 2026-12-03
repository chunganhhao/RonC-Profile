import asyncio
import json
import threading
import unicodedata
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from weakref import ref

import flet as ft
import pytest

from src.core.strings import current_language, get_string, set_language
from src.models.profile import Profile
from src.services.browser.lease import profile_lease
from src.services.profile import manager
from src.ui.actions import transfer
from src.ui.handlers import AppHandlers
from src.ui.theme.colors import COLORS


def test_import_shows_unicode_name_conflict_in_a_dialog(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(manager, "DATA_DIR", str(tmp_path / "data"))
    pm = manager.ProfileManager()
    assert pm.add_profile("Mẫu", "", "macos", engine="chrome")
    alias = unicodedata.normalize("NFD", "Mẫu")
    incoming = tmp_path / "incoming.zip"
    with zipfile.ZipFile(incoming, "w") as archive:
        archive.writestr("profile.json", json.dumps({"name": alias, "engine": "chrome"}))
    picker = SimpleNamespace(
        pick_files=AsyncMock(return_value=[SimpleNamespace(path=str(incoming))])
    )
    page = SimpleNamespace(show_dialog=Mock(), update=Mock())
    refresh = Mock()
    handler = AppHandlers(
        pm,
        None,
        None,
        None,
        lambda: page,
        lambda: SimpleNamespace(file_picker=picker),
        Mock(),
        refresh,
        lambda: (),
    )
    asyncio.run(handler.on_import())
    dialog = page.show_dialog.call_args.args[0]
    assert isinstance(dialog, ft.AlertDialog)
    assert dialog.content.value == get_string("import_profile_exists", name=alias)
    assert list(pm.profiles) == ["Mẫu"]
    refresh.assert_not_called()


@pytest.mark.parametrize(
    ("language", "message"),
    [
        ("en", "Stop the browser for “Scout” before importing this profile."),
        ("vi", "Hãy dừng trình duyệt của profile “Scout” trước khi nhập."),
    ],
)
def test_import_busy_profile_shows_localized_error(tmp_path, monkeypatch, language, message):
    monkeypatch.setattr(manager, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(manager, "DATA_DIR", str(tmp_path / "data"))
    pm = manager.ProfileManager()
    assert pm.add_profile("Scout", "", "macos", engine="chrome")
    incoming = tmp_path / "incoming.zip"
    with zipfile.ZipFile(incoming, "w") as archive:
        archive.writestr("profile.json", json.dumps({"name": "Scout", "engine": "chrome"}))
    picker = SimpleNamespace(
        pick_files=AsyncMock(return_value=[SimpleNamespace(path=str(incoming))])
    )
    page = SimpleNamespace(show_dialog=Mock(), update=Mock())
    log, refresh = Mock(), Mock()
    handler = AppHandlers(
        pm,
        None,
        None,
        None,
        lambda: page,
        lambda: SimpleNamespace(file_picker=picker),
        log,
        refresh,
        lambda: (),
    )
    old_language = current_language()
    try:
        set_language(language)
        with profile_lease(tmp_path / "data" / "Scout"):
            asyncio.run(handler.on_import())
    finally:
        set_language(old_language)
    assert page.show_dialog.called, log.call_args
    dialog = page.show_dialog.call_args.args[0]
    assert dialog.content.value == message
    assert dialog.content.color == COLORS["error"]
    log.assert_not_called()
    refresh.assert_not_called()
    assert list(pm.profiles) == ["Scout"]


@pytest.mark.parametrize("outcome", ["success", "failure", "error", "cancel"])
def test_import_handler(outcome):
    async def run():
        loop_thread = threading.get_ident()
        control = SimpleNamespace(disabled=False, update=Mock())
        picker = SimpleNamespace(
            pick_files=AsyncMock(
                return_value=[] if outcome == "cancel" else [SimpleNamespace(path="p.zip")]
            )
        )

        def do_import(path):
            assert path == "p.zip"
            assert threading.get_ident() != loop_thread
            assert control.disabled
            if outcome == "error":
                raise RuntimeError("unexpected")
            return outcome == "success", "result"

        pm = SimpleNamespace(import_profile=Mock(side_effect=do_import))
        log, refresh = Mock(), Mock()
        handler = AppHandlers(
            pm,
            None,
            None,
            None,
            lambda: None,
            lambda: SimpleNamespace(file_picker=picker),
            log,
            refresh,
            lambda: (),
        )
        if outcome == "error":
            with pytest.raises(RuntimeError, match="unexpected"):
                await handler.on_import(SimpleNamespace(control=control))
        else:
            await handler.on_import(SimpleNamespace(control=control))
        assert not control.disabled
        assert control.update.call_count == 2
        assert refresh.call_count == (outcome == "success")
        assert log.call_count == (outcome in ("success", "failure"))

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["success", "failure", "error", "cancel", "empty"])
def test_export_handler(outcome):
    async def run():
        loop_thread = threading.get_ident()
        stack = ft.Column()

        def show_dialog(dialog):
            dialog.open = True
            dialog._parent = ref(stack)
            stack.controls.append(dialog)

        page = SimpleNamespace(
            width=1000,
            height=800,
            on_resize=None,
            update=Mock(),
            pop_dialog=Mock(),
            show_dialog=Mock(side_effect=show_dialog),
        )
        picker = SimpleNamespace(
            get_directory_path=AsyncMock(return_value=None if outcome == "cancel" else "/out")
        )

        def do_export(name, directory, include_data):
            assert (name, directory, include_data) == ("alice", "/out", True)
            assert threading.get_ident() != loop_thread
            assert button.disabled
            if outcome == "error":
                raise RuntimeError("unexpected")
            return outcome == "success", "result"

        pm = SimpleNamespace(
            list_profiles=lambda: [Profile(name="alice")],
            export_profile=Mock(side_effect=do_export),
        )
        log = Mock()
        transfer.export_profile(page, picker, pm, log)
        dialog = page.show_dialog.call_args.args[0]
        button = dialog.actions[-1]
        dialog.content.content.controls[4].value = outcome != "empty"
        if outcome == "error":
            with pytest.raises(RuntimeError, match="unexpected"):
                await button.on_click(SimpleNamespace(control=button))
        else:
            await button.on_click(SimpleNamespace(control=button))
        assert not button.disabled
        assert not dialog.actions[0].disabled
        assert pm.export_profile.call_count == (outcome not in ("cancel", "empty"))
        assert log.call_count == (outcome in ("success", "failure"))
        assert page.pop_dialog.call_count == (outcome in ("success", "failure"))

    asyncio.run(run())


@pytest.mark.parametrize("delete", [False, True])
def test_export_dialog_uses_peer_changes(tmp_path, monkeypatch, delete):
    monkeypatch.setattr(manager, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(manager, "DATA_DIR", str(tmp_path / "data"))
    desktop = manager.ProfileManager()
    assert desktop.add_profile("Scout", "", "macos", engine="chrome", notes="Old note")
    peer = manager.ProfileManager()
    stack = ft.Column()

    def show(dialog):
        dialog.open = True
        dialog._parent = ref(stack)
        stack.controls.append(dialog)

    async def pick_directory(**kwargs):
        if delete:
            assert peer.delete_profile("Scout")
        else:
            assert peer.patch_profile("Scout", notes="New note")
        return str(tmp_path)

    page = SimpleNamespace(
        width=1000, height=800, on_resize=None, update=Mock(), pop_dialog=Mock(), show_dialog=show
    )
    picker = SimpleNamespace(get_directory_path=pick_directory)
    language = current_language()
    set_language("vi")
    try:
        transfer.export_profile(page, picker, desktop, Mock())
        dialog = stack.controls[0]
        dialog.content.content.controls[4].value = True
        asyncio.run(dialog.actions[-1].on_click())

        archives = list(tmp_path.glob("*.zip"))
        if delete:
            assert not archives
            assert not page.pop_dialog.called
            assert any(
                c.visible and "Profile Scout không còn trong danh sách" in c.value
                for c in dialog.content.content.controls
                if isinstance(c, ft.Text)
            )
        else:
            with zipfile.ZipFile(archives[0]) as archive:
                assert json.loads(archive.read("profile.json"))["notes"] == "New note"
    finally:
        set_language(language)


def test_import_reentrancy_and_detached_control_update():
    async def run():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_pick(**_kwargs):
            entered.set()
            await release.wait()
            return [SimpleNamespace(path="p.zip")]

        detached = SimpleNamespace(
            disabled=False,
            update=Mock(side_effect=RuntimeError("Control must be added to the page first")),
        )
        pm = SimpleNamespace(import_profile=Mock(return_value=(True, "p")))
        log, refresh = Mock(), Mock()
        handler = AppHandlers(
            pm,
            None,
            None,
            None,
            lambda: None,
            lambda: SimpleNamespace(file_picker=SimpleNamespace(pick_files=slow_pick)),
            log,
            refresh,
            lambda: (),
        )
        first = asyncio.create_task(handler.on_import(SimpleNamespace(control=detached)))
        await entered.wait()
        # Even with e=None (e.g. keyboard/rebuilt UI trigger), concurrent import is blocked.
        await handler.on_import(None)
        release.set()
        await first
        assert not detached.disabled
        assert not handler._importing
        pm.import_profile.assert_called_once_with("p.zip")
        refresh.assert_called_once_with()

    asyncio.run(run())


def test_export_disables_cancel_and_handles_none_event_or_dismiss():
    async def run():
        entered = asyncio.Event()
        release = asyncio.Event()
        cancel_disabled_during_export = []
        page = SimpleNamespace(
            width=1000,
            height=800,
            on_resize=None,
            update=Mock(),
            pop_dialog=Mock(),
            show_dialog=Mock(),
        )

        async def slow_dir(**_kwargs):
            cancel_disabled_during_export.append(dialog.actions[0].disabled)
            entered.set()
            await release.wait()
            return "/out"

        pm = SimpleNamespace(
            list_profiles=lambda: [Profile(name="alice")],
            export_profile=Mock(return_value=(True, "/out/alice.zip")),
        )
        transfer.export_profile(
            page,
            SimpleNamespace(get_directory_path=slow_dir),
            pm,
            Mock(),
        )
        dialog = page.show_dialog.call_args.args[0]
        cancel_btn, export_btn = dialog.actions
        dialog.content.content.controls[4].value = True

        task = asyncio.create_task(export_btn.on_click(None))
        await entered.wait()
        cancel_btn.on_click(None)
        page.pop_dialog.assert_not_called()
        dialog.on_dismiss(None)
        release.set()
        await task

        assert cancel_disabled_during_export == [True]
        assert not cancel_btn.disabled
        assert not export_btn.disabled
        # Dialog was already dismissed before completion, so pop_dialog must not close another dialog.
        page.pop_dialog.assert_not_called()

    asyncio.run(run())
