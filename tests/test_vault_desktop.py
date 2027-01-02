"""Desktop download policy and migration to a separate, restartable Vault."""

import json
import os
import stat
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import webview_app
from src.services.totp.vault import TotpVaultService
from tests.test_vault_api import ALT_PW, MASTER_PW, _make_env


@pytest.mark.parametrize("platform", ["darwin", "win32", "linux"])
def test_desktop_download_policy(monkeypatch, platform):
    # Exercise launcher wiring without opening a window or initializing user services.
    view = Mock(settings={"ALLOW_DOWNLOADS": False})
    view.create_window.return_value = None
    observed = []
    view.start.side_effect = lambda **kw: observed.append(view.settings["ALLOW_DOWNLOADS"])
    monkeypatch.setitem(sys.modules, "webview", view)
    monkeypatch.setattr(webview_app, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(sys, "argv", ["webview_app", "--port", "18080"])
    monkeypatch.delenv("RONCPROFILE_HEADLESS", raising=False)
    monkeypatch.setenv("FOXPROFILE_IGNORE_DOTENV", "1")
    monkeypatch.setenv("FOXPROFILE_HEADLESS", "true")
    monkeypatch.setattr("src.core.logging.get_logger", Mock())
    monkeypatch.setattr("src.services.browser.process.raise_open_file_limit", Mock())
    monkeypatch.setattr("src.core.container.Container", Mock())
    monkeypatch.setattr("src.api.app.create_app", Mock())
    monkeypatch.setattr("uvicorn.Server", Mock())
    monkeypatch.setattr(webview_app, "_wait_for_server", Mock())
    monkeypatch.setattr(webview_app, "_initial_theme", lambda _: "light")
    monkeypatch.setattr(webview_app, "_has_windows_webview2", lambda: True)
    cleanup_calls = []
    orig_cleanup = webview_app._DesktopBridge._cleanup_clipboard
    monkeypatch.setattr(
        webview_app._DesktopBridge,
        "_cleanup_clipboard",
        lambda self: (cleanup_calls.append(True), orig_cleanup(self)),
    )
    webview_app.main()
    assert observed == [True]
    assert cleanup_calls == [True]


def test_desktop_bridge_save_file_overwrite_cancel_error_and_busy(tmp_path):
    dest_new = tmp_path / "fresh.roncvault.json"
    dest_existing = tmp_path / "existing.roncvault.json"
    dest_existing.write_text('{"sentinel": "OLD_BACKUP_V1"}', encoding="utf-8")
    dest_dir = tmp_path / "a_directory"
    dest_dir.mkdir()

    responses = iter(
        [
            str(dest_new),  # Cocoa returns str
            (str(dest_existing),),  # WinForms/GTK/Qt return tuple
            None,  # User cancelled
            str(dest_dir),  # Write/replace failure (destination is a directory)
        ]
    )
    seen_names = []
    dialog_calls = []

    class FakeWin:
        def create_file_dialog(self, _dtype, directory="", save_filename=""):
            dialog_calls.append((directory, save_filename))
            seen_names.append(save_filename)
            return next(responses)

    bridge = webview_app._DesktopBridge()
    bridge._bind(FakeWin())

    # 1. Fresh file (str return) -> created with 0o600 on POSIX
    r_new = bridge.save_file("fresh.roncvault.json", '{"encrypted": true, "v": 1}')
    assert r_new == {"saved": True, "cancelled": False, "filename": "fresh.roncvault.json"}
    assert json.loads(dest_new.read_text(encoding="utf-8")) == {"encrypted": True, "v": 1}
    if os.name == "posix":
        assert stat.S_IMODE(dest_new.stat().st_mode) == 0o600

    # 2. Overwrite existing file (tuple return) -> atomically replaced
    r_over = bridge.save_file("existing.roncvault.json", '{"encrypted": true, "v": 2}')
    assert r_over == {"saved": True, "cancelled": False, "filename": "existing.roncvault.json"}
    assert json.loads(dest_existing.read_text(encoding="utf-8")) == {"encrypted": True, "v": 2}

    # 3. Cancel -> leaves existing file intact
    r_cancel = bridge.save_file("existing.roncvault.json", '{"should": "not-write"}')
    assert r_cancel == {"saved": False, "cancelled": True}
    assert json.loads(dest_existing.read_text(encoding="utf-8")) == {"encrypted": True, "v": 2}

    # 4. Write failure + traversal/control-char sanitization + no leftover .tmp files
    r_err = bridge.save_file("../../evil\x00.json", '{"x": 1}')
    assert r_err["saved"] is False and r_err["cancelled"] is False and r_err["error"]
    assert seen_names[-1] == "evil.json"
    assert not list(tmp_path.glob("*.tmp"))

    # 5. Concurrent call while _save_lock held -> busy without opening second dialog
    assert bridge._save_lock.acquire(blocking=False)
    try:
        r_busy = bridge.save_file("busy.json", "{}")
    finally:
        bridge._save_lock.release()
    assert r_busy == {"saved": False, "cancelled": True, "busy": True}
    assert len(dialog_calls) == 4


def test_desktop_bridge_macos_clipboard_and_shutdown(monkeypatch):
    from webview import util as webview_util

    state = {"value": None, "markers": []}

    class FakePasteboard:
        def clearContents(self):
            state["value"] = None
            state["markers"].clear()

        def setString_forType_(self, val, _t):
            state["value"] = val
            return True

        def setData_forType_(self, _data, ptype):
            state["markers"].append(ptype)
            return True

        def stringForType_(self, _t):
            return state["value"]

    fake_appkit = SimpleNamespace(NSPasteboardTypeString="public.utf8-plain-text")
    pb = FakePasteboard()
    bridge = webview_app._DesktopBridge(_appkit=fake_appkit, _pasteboard_factory=lambda: pb)

    # Private helpers must NOT be exposed to JS via pywebview.api
    done = threading.Event()
    injected_js = []
    monkeypatch.setattr(webview_util, "load_js_files", lambda _w, _p: ("", "%(functions)s"))
    fake_win = SimpleNamespace(
        _js_api=bridge,
        _functions={},
        _expose_lock=threading.Lock(),
        events=SimpleNamespace(
            before_load=SimpleNamespace(set=lambda: None),
            _pywebviewready=SimpleNamespace(set=lambda: None),
            loaded=done,
        ),
        run_js=injected_js.append,
    )
    webview_util.inject_pywebview("cocoa", fake_win)
    assert done.wait(timeout=3.0)
    exposed = {item["func"] for item in json.loads(injected_js[-1])}
    assert (
        "_cleanup_clipboard" not in exposed
        and "_get_macos_pasteboard" not in exposed
        and "_mark_macos_pasteboard_secret" not in exposed
    )
    assert {"save_file", "clipboard_write", "clipboard_clear_if_matches"} <= exposed

    # Write A -> exact-match clear clears A (and sets ConcealedType + TransientType markers)
    assert bridge.clipboard_write("secret-A") == {"supported": True, "ok": True}
    assert state["value"] == "secret-A"
    assert state["markers"] == [
        "org.nspasteboard.ConcealedType",
        "org.nspasteboard.TransientType",
    ]
    assert bridge.clipboard_clear_if_matches("secret-A") == {
        "supported": True,
        "ok": True,
        "cleared": True,
    }
    assert state["value"] is None and state["markers"] == []

    # External text is preserved
    assert bridge.clipboard_write("secret-A") == {"supported": True, "ok": True}
    state["value"] = "OUTSIDE"
    assert bridge.clipboard_clear_if_matches("secret-A") == {
        "supported": True,
        "ok": True,
        "cleared": False,
    }
    assert state["value"] == "OUTSIDE"

    # Stale clear for A must NOT drop tracking for newer B; shutdown cleanup clears B
    assert bridge.clipboard_write("secret-A") == {"supported": True, "ok": True}
    assert bridge.clipboard_write("secret-B") == {"supported": True, "ok": True}
    assert bridge.clipboard_clear_if_matches("secret-A") == {
        "supported": True,
        "ok": True,
        "cleared": False,
    }
    assert bridge._last_secret == "secret-B" and state["value"] == "secret-B"
    bridge._cleanup_clipboard()
    assert state["value"] is None and bridge._last_secret is None

    # Shutdown cleanup preserves unrelated clipboard content (fresh bridge since previous is closed)
    bridge2 = webview_app._DesktopBridge(_appkit=fake_appkit, _pasteboard_factory=lambda: pb)
    assert bridge2.clipboard_write("secret-C") == {"supported": True, "ok": True}
    state["value"] = "USER-NOTE"
    bridge2._cleanup_clipboard()
    assert state["value"] == "USER-NOTE" and bridge2._last_secret is None

    # Finding #1 barrier tests: late clipboard_write worker after _cleanup_clipboard must never touch pasteboard
    for label, initial_pb, track_first in [
        ("no_prior_secret", None, False),
        ("unrelated_user_note", "USER-NOTE", False),
        ("after_tracked_secret", None, True),
    ]:
        pb_state = {"value": initial_pb, "factory_calls": 0}

        class BarrierPB:
            def __init__(self, target):
                self._target = target

            def clearContents(self):
                self._target["value"] = None

            def setString_forType_(self, val, _t):
                self._target["value"] = val
                return True

            def stringForType_(self, _t):
                return self._target["value"]

        def _factory(s=pb_state):
            s["factory_calls"] += 1
            return BarrierPB(s)

        b = webview_app._DesktopBridge(_appkit=fake_appkit, _pasteboard_factory=_factory)
        if track_first:
            assert b.clipboard_write("SECRET-1") == {"supported": True, "ok": True}
        calls_before_shutdown = pb_state["factory_calls"]
        entered = threading.Event()
        release = threading.Event()
        worker_out = {}

        def _worker(br=b, ent=entered, rel=release, out=worker_out):
            ent.set()
            assert rel.wait(timeout=3.0)
            out["res"] = br.clipboard_write("LATE-HOTP")

        t = threading.Thread(target=_worker)
        t.start()
        assert entered.wait(timeout=3.0)
        b._cleanup_clipboard()
        if track_first:
            assert pb_state["value"] is None, label
        calls_after_shutdown = pb_state["factory_calls"]
        release.set()
        t.join(timeout=3.0)
        assert worker_out["res"] == {"supported": True, "ok": False}, label
        assert pb_state["value"] == (None if track_first else initial_pb), label
        assert pb_state["factory_calls"] == calls_after_shutdown >= calls_before_shutdown, label
        assert b.clipboard_clear_if_matches("LATE-HOTP") == {
            "supported": True,
            "ok": False,
            "cleared": False,
        }, label

    # Non-darwin without injected pasteboard reports unsupported
    monkeypatch.setattr(webview_app, "sys", SimpleNamespace(platform="linux"))
    linux_bridge = webview_app._DesktopBridge()
    assert linux_bridge.clipboard_write("x") == {"supported": False, "ok": False}
    assert linux_bridge.clipboard_clear_if_matches("x") == {
        "supported": False,
        "ok": False,
        "cleared": False,
    }
    assert threading.active_count() >= 1


def test_desktop_bridge_save_file_gtk_overwrite_and_empty_error(tmp_path, monkeypatch):
    existing = tmp_path / "existing.roncvault.json"
    existing.write_text('{"old": true}', encoding="utf-8")
    fresh = tmp_path / "fresh.roncvault.json"

    def _make_win(renderer, path, confirm_result=False):
        prompts = []

        class Win:
            gui = SimpleNamespace(renderer=renderer)

            def create_file_dialog(self, _dtype, directory="", save_filename=""):
                return (str(path),)

            def create_confirmation_dialog(self, title, message):
                prompts.append((title, message))
                return confirm_result

        return Win(), prompts

    # GTK + existing file + decline -> unchanged bytes, cancelled
    win, prompts = _make_win("gtkwebkit2", existing, confirm_result=False)
    bridge = webview_app._DesktopBridge()
    bridge._bind(win)
    assert bridge.save_file(existing.name, '{"new": true}') == {
        "saved": False,
        "cancelled": True,
    }
    assert len(prompts) == 1
    assert json.loads(existing.read_text(encoding="utf-8")) == {"old": True}

    # GTK + existing file + accept -> replaced with 0o600
    win, prompts = _make_win("gtkwebkit2", existing, confirm_result=True)
    bridge._bind(win)
    assert bridge.save_file(existing.name, '{"new": true}') == {
        "saved": True,
        "cancelled": False,
        "filename": existing.name,
    }
    assert len(prompts) == 1
    assert json.loads(existing.read_text(encoding="utf-8")) == {"new": True}
    if os.name == "posix":
        assert stat.S_IMODE(existing.stat().st_mode) == 0o600

    # GTK + missing-window / unknown confirmation return (-1, None, 1) -> never overwrite
    for bad_confirm in (-1, None, 1):
        win, prompts = _make_win("gtkwebkit2", existing, confirm_result=bad_confirm)
        bridge._bind(win)
        res = bridge.save_file(existing.name, '{"should_not": "overwrite"}')
        assert res["saved"] is False and res["cancelled"] is False and res["error"]
        assert len(prompts) == 1
        assert json.loads(existing.read_text(encoding="utf-8")) == {"new": True}
        assert not list(tmp_path.glob("*.tmp"))

    # GTK + fresh path -> no confirmation prompt
    win, prompts = _make_win("gtkwebkit2", fresh, confirm_result=False)
    bridge._bind(win)
    assert bridge.save_file(fresh.name, '{"fresh": true}')["saved"] is True
    assert prompts == []

    # GTK with upstream #1912 overwrite confirmation enabled -> no double prompt
    class PatchedGtkBrowserView:
        def create_file_dialog(self, dialog):
            dialog.set_do_overwrite_confirmation(True)

    win, prompts = _make_win("gtkwebkit2", existing, confirm_result=False)
    win.gui.BrowserView = PatchedGtkBrowserView
    bridge._bind(win)
    assert bridge.save_file(existing.name, '{"from_1912": true}')["saved"] is True
    assert prompts == []

    # Non-GTK backends already prompt natively -> no double prompt on existing file
    for renderer in ("wkwebview", "edgechromium", "qtwebengine"):
        win, prompts = _make_win(renderer, existing, confirm_result=False)
        bridge._bind(win)
        assert bridge.save_file(existing.name, f'{{"r": "{renderer}"}}')["saved"] is True
        assert prompts == []

    # DEL (0x7F) stripped from download filename
    assert webview_app._sanitize_download_filename("a\x7fb.json") == "ab.json"

    # Empty OSError() at os.replace returns non-empty error and removes temp file
    win, _ = _make_win("wkwebview", existing, confirm_result=True)
    bridge._bind(win)
    monkeypatch.setattr(webview_app.os, "replace", Mock(side_effect=OSError()))
    err_res = bridge.save_file(existing.name, '{"fail": true}')
    assert err_res == {"saved": False, "cancelled": False, "error": "OSError"}
    assert not list(tmp_path.glob("*.tmp"))


def test_desktop_bridge_exposes_only_expected_js_api_methods():
    bridge = webview_app._DesktopBridge()
    public_attrs = sorted(name for name in dir(bridge) if not name.startswith("_"))
    assert public_attrs == [
        "clipboard_clear_if_matches",
        "clipboard_write",
        "save_file",
        "set_theme",
        "toggle_zoom",
    ]
    assert "bind" not in public_attrs


def test_desktop_bridge_clipboard_write_non_secret_mode():
    state = {"value": None, "markers": []}

    class FakePasteboard:
        def clearContents(self):
            state["value"] = None
            state["markers"].clear()

        def setString_forType_(self, val, _t):
            state["value"] = val
            return True

        def setData_forType_(self, _data, ptype):
            state["markers"].append(ptype)
            return True

        def stringForType_(self, _t):
            return state["value"]

    fake_appkit = SimpleNamespace(NSPasteboardTypeString="public.utf8-plain-text")
    pb = FakePasteboard()
    bridge = webview_app._DesktopBridge(_appkit=fake_appkit, _pasteboard_factory=lambda: pb)

    # Default secret=True sets ConcealedType + TransientType and tracks _last_secret
    assert bridge.clipboard_write("secret-A") == {"supported": True, "ok": True}
    assert state["value"] == "secret-A"
    assert state["markers"] == [
        "org.nspasteboard.ConcealedType",
        "org.nspasteboard.TransientType",
    ]
    assert bridge._last_secret == "secret-A"

    # Non-secret write sets no concealed markers and clears _last_secret so exit preserves it
    assert bridge.clipboard_write("user@gmail.com", False) == {"supported": True, "ok": True}
    assert state["value"] == "user@gmail.com"
    assert state["markers"] == []
    assert bridge._last_secret is None

    # secret=None fails safe as secret
    assert bridge.clipboard_write("secret-None", None) == {"supported": True, "ok": True}
    assert state["value"] == "secret-None"
    assert state["markers"] == [
        "org.nspasteboard.ConcealedType",
        "org.nspasteboard.TransientType",
    ]
    assert bridge._last_secret == "secret-None"

    # Subsequent non-secret write followed by shutdown cleanup preserves clipboard content
    assert bridge.clipboard_write("user@gmail.com", False) == {"supported": True, "ok": True}
    bridge._cleanup_clipboard()
    assert state["value"] == "user@gmail.com"
    assert state["markers"] == []
    assert bridge._last_secret is None


def test_legacy_upgrade_and_restore_to_fresh_store(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    legacy = TotpVaultService(str(source / "totp_vault.json"))
    entry = legacy.add_entry(
        issuer="Demo", secret="JBSWY3DPEHPK3PXP", otp_type="hotp", digits=8, counter=5
    )
    legacy.set_master_password("legacy")
    legacy.lock()
    _, vc, client, sf, tf = _make_env(source, monkeypatch)
    api = "/api/v1/vault"
    original = tf.read_bytes()
    setup = {"master_password": MASTER_PW, "current_totp_password": "wrong-old"}
    assert client.post(f"{api}/setup", json=setup).status_code == 403
    assert not sf.exists() and tf.read_bytes() == original
    setup["current_totp_password"] = "legacy"
    token = client.post(f"{api}/setup", json=setup).json()["session_token"]
    headers = {"X-Vault-Session": token}
    login = {
        "type": "login",
        "title": "Example",
        "password": "demo-only",
        "totp_entry_id": entry.id,
    }
    assert client.post(f"{api}/items", headers=headers, json=login).status_code == 201
    exported = client.post(
        f"{api}/backup/export", headers=headers, json={"passphrase": ALT_PW, "include_totp": True}
    ).json()
    assert exported["filename"].endswith(".roncvault.json")
    blob = json.dumps(exported["backup"])
    assert exported["backup"]["encrypted"] and login["password"] not in blob
    vc.lock_all()

    target = tmp_path / "target"
    target.mkdir()
    _, dest, client, sf, tf = _make_env(target, monkeypatch)
    new_master = "LocalTargetOnly!4"
    token = dest.setup(new_master)["session_token"]
    headers = {"X-Vault-Session": token}
    before = sf.read_bytes(), tf.read_bytes()
    restore = {"backup": blob, "passphrase": "incorrect", "dry_run": True}
    url = f"{api}/backup/import"
    assert client.post(url, headers=headers, json=restore).status_code == 403
    restore["passphrase"] = ALT_PW
    preview = client.post(url, headers=headers, json=restore).json()
    assert preview["items_to_import"] == preview["totp_to_import"] == 1
    assert (sf.read_bytes(), tf.read_bytes()) == before
    restore.update(dry_run=False, preview_token=preview["preview_token"])
    assert client.post(url, headers=headers, json=restore).json()["wrote_disk"]
    dest.lock_all()

    _, restarted, client, _, _ = _make_env(target, monkeypatch)
    headers = {"X-Vault-Session": restarted.unlock(new_master)["session_token"]}
    (item,) = client.get(f"{api}/items", headers=headers).json()["items"]
    detail = client.get(f"{api}/items/{item['id']}", headers=headers).json()
    assert detail["password"] == login["password"]
    otp = detail["linked_totp"]
    assert otp["id"] == detail["totp_entry_id"]
    assert (otp["issuer"], otp["digits"], otp["counter"]) == ("Demo", 8, 5)
    restarted.lock_all()


def _run_webview_main(monkeypatch, *, platform: str, args: list[str], fake_webview):
    import builtins
    import sys
    from types import SimpleNamespace

    from src import webview_app

    calls = {"started": [], "fallback": [], "fallback_threads": []}
    fake_server = SimpleNamespace(
        should_exit=False,
        run=lambda: None,
    )
    fake_launcher = SimpleNamespace(shutdown_all=lambda: None)
    fake_container = SimpleNamespace(browser_launcher=fake_launcher)

    class _FakeThread:
        def __init__(self, target=None, daemon=None, name=None):
            self._alive = True

        def start(self):
            pass

        def is_alive(self):
            return self._alive

        def join(self, timeout=None):
            self._alive = False

    monkeypatch.setattr(webview_app.sys, "platform", platform)
    monkeypatch.setattr(sys, "argv", ["webview_app", *args])
    monkeypatch.setenv("FOXPROFILE_IGNORE_DOTENV", "1")
    monkeypatch.setattr(webview_app.threading, "Thread", _FakeThread)
    monkeypatch.setattr(webview_app, "_wait_for_server", lambda *_a, **_kw: None)
    monkeypatch.setattr(webview_app, "_pick_free_port", lambda: 19999)
    monkeypatch.setattr(webview_app, "_initial_theme", lambda _p: "light")
    monkeypatch.setattr(
        webview_app,
        "_run_browser_server_loop",
        lambda url, _logger, server_thread=None: (
            calls["fallback"].append(url),
            calls["fallback_threads"].append(server_thread),
        ),
    )

    real_import = builtins.__import__

    def _fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "webview":
            if isinstance(fake_webview, BaseException):
                raise fake_webview
            return fake_webview
        if name == "uvicorn":
            return SimpleNamespace(Config=lambda **_kw: None, Server=lambda _cfg: fake_server)
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _fake_import)
    monkeypatch.setattr("src.core.container.Container", lambda: fake_container)
    monkeypatch.setattr("src.api.app.create_app", lambda *_a, **_kw: object())
    monkeypatch.setattr("src.services.browser.process.raise_open_file_limit", lambda: None)

    if fake_webview is not None and not isinstance(fake_webview, BaseException):
        fake_webview.start = lambda **kw: calls["started"].append(kw)

    webview_app.main()
    return calls


def test_webview_windows_with_webview2_forces_edgechromium(monkeypatch):
    from types import SimpleNamespace

    from src import webview_app

    class _FakeEvent:
        def __init__(self):
            self.handlers = []

        def __iadd__(self, fn):
            self.handlers.append(fn)
            return self

    win = SimpleNamespace(events=SimpleNamespace(closed=_FakeEvent()))
    fake_wv = SimpleNamespace(
        settings={},
        create_window=lambda *_a, **_kw: win,
    )
    monkeypatch.setattr(webview_app, "_has_windows_webview2", lambda: True)
    calls = _run_webview_main(monkeypatch, platform="win32", args=[], fake_webview=fake_wv)
    expected_icon = webview_app._desktop_icon_path("win32")
    assert expected_icon and expected_icon.endswith("icon.ico")
    assert calls["started"] == [
        {"private_mode": False, "gui": "edgechromium", "icon": expected_icon}
    ]
    assert calls["fallback"] == []


def test_desktop_icon_path_and_macos_bundle_name(monkeypatch):
    from pathlib import Path

    win_icon = webview_app._desktop_icon_path("win32")
    mac_icon = webview_app._desktop_icon_path("darwin")
    lin_icon = webview_app._desktop_icon_path("linux")
    assert win_icon and win_icon.endswith("icon.ico") and Path(win_icon).is_file()
    assert mac_icon and mac_icon.endswith("icon.png") and Path(mac_icon).is_file()
    assert lin_icon and lin_icon.endswith("icon.png") and Path(lin_icon).is_file()

    info: dict[str, str] = {}

    class FakeBundle:
        def localizedInfoDictionary(self):
            return None

        def infoDictionary(self):
            return info

    fake_appkit = SimpleNamespace(NSBundle=SimpleNamespace(mainBundle=lambda: FakeBundle()))
    assert webview_app._apply_macos_bundle_name("RonC Profile", _appkit=fake_appkit) is True
    assert info == {"CFBundleName": "RonC Profile", "CFBundleDisplayName": "RonC Profile"}

    monkeypatch.setattr(webview_app, "sys", SimpleNamespace(platform="linux"))
    assert webview_app._apply_macos_bundle_name() is False


def test_linux_desktop_app_id(monkeypatch):
    seen_linux: list[tuple[str, str]] = []
    fake_glib = SimpleNamespace(
        set_prgname=lambda v: seen_linux.append(("prgname", v)),
        set_application_name=lambda v: seen_linux.append(("app_name", v)),
    )
    assert webview_app._apply_linux_app_id("ronc-profile", _glib=fake_glib) is True
    assert seen_linux == [("prgname", "ronc-profile"), ("app_name", "RonC Profile")]
    monkeypatch.setattr(webview_app, "sys", SimpleNamespace(platform="darwin"))
    assert webview_app._apply_linux_app_id() is False


def test_webview_windows_without_webview2_opens_chrome_app(monkeypatch):
    from types import SimpleNamespace

    from src import webview_app

    fake_wv = SimpleNamespace(settings={}, create_window=lambda *_a, **_kw: None)
    monkeypatch.setattr(webview_app, "_has_windows_webview2", lambda: False)
    calls = _run_webview_main(monkeypatch, platform="win32", args=[], fake_webview=fake_wv)
    assert calls["started"] == []
    assert calls["fallback"] == ["http://127.0.0.1:19999/"]
    assert len(calls["fallback_threads"]) == 1
    assert calls["fallback_threads"][0] is not None
    assert callable(getattr(calls["fallback_threads"][0], "is_alive", None))

    popen_calls = []
    monkeypatch.setattr(webview_app, "_find_app_mode_browser", lambda: "C:/Chrome/chrome.exe")
    monkeypatch.setattr(webview_app.subprocess, "Popen", lambda cmd, **_kw: popen_calls.append(cmd))
    assert webview_app._open_browser_fallback("http://127.0.0.1:19999/") == "chrome-app"
    assert popen_calls == [["C:/Chrome/chrome.exe", "--app=http://127.0.0.1:19999/"]]


def test_webview_windows_without_webview2_or_chromium_uses_default_browser(monkeypatch):
    from src import webview_app

    opened = []
    monkeypatch.setattr(webview_app, "_find_app_mode_browser", lambda: None)
    monkeypatch.setattr(webview_app.webbrowser, "open", lambda url: opened.append(url) or True)
    assert webview_app._open_browser_fallback("http://127.0.0.1:19999/") == "default-browser"
    assert opened == ["http://127.0.0.1:19999/"]


def test_webview_import_error_falls_back_to_browser_without_exit(monkeypatch):
    calls = _run_webview_main(
        monkeypatch,
        platform="win32",
        args=[],
        fake_webview=ImportError("no pywebview"),
    )
    assert calls["started"] == []
    assert calls["fallback"] == ["http://127.0.0.1:19999/"]
    assert len(calls["fallback_threads"]) == 1
    assert calls["fallback_threads"][0] is not None


def test_run_browser_server_loop_exits_when_server_thread_stops(monkeypatch):
    from src import webview_app

    opened = []
    waits = []
    alive_states = iter([True, True, False])

    class _FakeThread:
        def is_alive(self) -> bool:
            return next(alive_states, False)

    class _FakeEvent:
        def set(self) -> None:
            return None

        def wait(self, timeout: float) -> bool:
            waits.append(timeout)
            return False

    monkeypatch.setattr(
        webview_app, "_open_browser_fallback", lambda url: opened.append(url) or "chrome-app"
    )
    monkeypatch.setattr(webview_app.threading, "Event", _FakeEvent)
    monkeypatch.setattr(webview_app.threading, "current_thread", lambda: object())

    webview_app._run_browser_server_loop("http://127.0.0.1:19999/", Mock(), _FakeThread())
    assert opened == ["http://127.0.0.1:19999/"]
    assert waits == [0.5]


def test_run_browser_server_loop_skips_open_if_server_already_stopped(monkeypatch):
    from src import webview_app

    opened = []

    class _DeadThread:
        def is_alive(self) -> bool:
            return False

    monkeypatch.setattr(
        webview_app, "_open_browser_fallback", lambda url: opened.append(url) or "chrome-app"
    )
    monkeypatch.setattr(webview_app.threading, "current_thread", lambda: object())

    webview_app._run_browser_server_loop("http://127.0.0.1:19999/", Mock(), _DeadThread())
    assert opened == []


def test_native_signal_shutdown_linux_glib(monkeypatch):
    import signal
    import types

    registered: dict[int, tuple[int, object, int]] = {}
    removed: list[int] = []
    destroyed: list[bool] = []
    prev_term = object()
    prev_int = object()
    restored: dict[int, object] = {}

    class _FakeGLib:
        PRIORITY_DEFAULT = 7
        SOURCE_REMOVE = False

        @staticmethod
        def unix_signal_add(priority, sig, callback):
            sid = 100 + sig
            registered[sig] = (priority, callback, sid)
            return sid

        @staticmethod
        def source_remove(sid):
            removed.append(sid)

    fake_gi = types.ModuleType("gi")
    fake_repo = types.ModuleType("gi.repository")
    fake_repo.GLib = _FakeGLib
    monkeypatch.setitem(sys.modules, "gi", fake_gi)
    monkeypatch.setitem(sys.modules, "gi.repository", fake_repo)
    monkeypatch.setattr(webview_app.sys, "platform", "linux")
    monkeypatch.setattr(
        webview_app.signal,
        "getsignal",
        lambda sig: prev_term if sig == signal.SIGTERM else prev_int,
    )
    monkeypatch.setattr(
        webview_app.signal,
        "signal",
        lambda sig, handler: restored.__setitem__(sig, handler),
    )

    win = SimpleNamespace(destroy=lambda: destroyed.append(True))
    with webview_app._native_signal_shutdown(win):
        assert set(registered) == {signal.SIGTERM, signal.SIGINT}
        priority, term_cb, term_sid = registered[signal.SIGTERM]
        assert priority == _FakeGLib.PRIORITY_DEFAULT
        assert term_cb() is False
        assert destroyed == [True]

    # Fired SIGTERM source must not be removed twice; unfired SIGINT source must be removed.
    assert removed == [registered[signal.SIGINT][2]]
    assert term_sid not in removed
    assert restored == {signal.SIGTERM: prev_term, signal.SIGINT: prev_int}


@pytest.mark.parametrize("has_prev_mach", [True, False])
def test_native_signal_shutdown_macos_machsignals(monkeypatch, has_prev_mach):
    import signal
    import types

    calls: list[tuple[int, object]] = []
    destroyed: list[bool] = []
    prev_mach = object() if has_prev_mach else None
    prev_term = object()
    restored_term: dict[int, object] = {}
    signal_mapping = {} if has_prev_mach else {signal.SIGTERM: object()}

    class _FakeMachSignals:
        @staticmethod
        def getsignal(sig):
            assert sig == signal.SIGTERM
            return prev_mach

        @staticmethod
        def signal(sig, handler):
            calls.append((sig, handler))

    fake_pyobjc = types.ModuleType("PyObjCTools")
    fake_pyobjc.MachSignals = _FakeMachSignals
    fake_objc = types.ModuleType("objc")
    fake_objc._machsignals = SimpleNamespace(_signalmapping=signal_mapping)
    monkeypatch.setitem(sys.modules, "PyObjCTools", fake_pyobjc)
    monkeypatch.setitem(sys.modules, "objc", fake_objc)
    monkeypatch.setattr(webview_app.sys, "platform", "darwin")
    monkeypatch.setattr(webview_app.signal, "getsignal", lambda _sig: prev_term)
    monkeypatch.setattr(
        webview_app.signal,
        "signal",
        lambda sig, handler: restored_term.__setitem__(sig, handler),
    )

    win = SimpleNamespace(destroy=lambda: destroyed.append(True))
    with webview_app._native_signal_shutdown(win):
        assert len(calls) == 1 and calls[0][0] == signal.SIGTERM
        calls[0][1](signal.SIGTERM)
        assert destroyed == [True]

    if has_prev_mach:
        # Must restore prev_mach WITHOUT clobbering it via Python signal.signal(prev_term).
        assert calls[-1] == (signal.SIGTERM, prev_mach)
        assert restored_term == {}
    else:
        assert signal.SIGTERM not in signal_mapping
        assert restored_term == {signal.SIGTERM: prev_term}


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_native_signal_shutdown_fallback_and_early_shown_guard(monkeypatch, platform):
    import signal

    if platform == "linux":
        monkeypatch.setitem(sys.modules, "gi", None)
        monkeypatch.setitem(sys.modules, "gi.repository", None)

    installed: dict[int, object] = {}
    restored: dict[int, object] = {}
    prev_handlers = {signal.SIGTERM: object(), signal.SIGINT: object()}
    destroyed = threading.Event()
    shown_checked = threading.Event()
    shown_flag = False
    shown_handlers = []

    class _ShownEvent:
        def __iadd__(self, fn):
            shown_handlers.append(fn)
            return self

        def __isub__(self, fn):
            if fn in shown_handlers:
                shown_handlers.remove(fn)
            return self

        def is_set(self):
            shown_checked.set()
            return shown_flag

    destroy_calls: list[bool] = []

    def _destroy():
        destroy_calls.append(True)
        destroyed.set()

    def _fake_signal(sig, handler):
        if handler in prev_handlers.values():
            restored[sig] = handler
        else:
            installed[sig] = handler

    monkeypatch.setattr(webview_app.sys, "platform", platform)
    monkeypatch.setattr(webview_app.signal, "getsignal", lambda sig: prev_handlers[sig])
    monkeypatch.setattr(webview_app.signal, "signal", _fake_signal)

    win = SimpleNamespace(destroy=_destroy, events=SimpleNamespace(shown=_ShownEvent()))
    with webview_app._native_signal_shutdown(win):
        expected = {signal.SIGTERM} if platform == "win32" else {signal.SIGTERM, signal.SIGINT}
        assert set(installed) == expected
        # Signal arrives before window is shown: watcher checks shown.is_set() and must NOT call destroy yet.
        installed[signal.SIGTERM](signal.SIGTERM, None)
        assert shown_checked.wait(timeout=2.0)
        assert destroy_calls == []
        # Now simulate window becoming shown -> _on_shown triggers destroy exactly once.
        shown_flag = True
        assert len(shown_handlers) == 1
        shown_handlers[0]()
        assert destroyed.wait(timeout=2.0)
        assert destroy_calls == [True]

    # Listener unsubscribed cleanly and original handlers restored.
    assert shown_handlers == []
    assert restored == {sig: prev_handlers[sig] for sig in expected}
