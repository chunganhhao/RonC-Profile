"""Engine behaviour that needs no browser."""

import asyncio
import json
import os
import stat
from pathlib import Path

import pytest

from chrome_engine import engine as engine_mod
from chrome_engine.engine import (
    IGNORED_DEFAULT_ARGS,
    ChromeEngine,
    EngineError,
    EngineNotInstalled,
    build_args,
)
from chrome_engine.persona import Persona

P = Persona(seed=5, platform="windows", platform_version="15.0.0", hardware_concurrency=8)


def test_build_args_headed():
    args = build_args(P)
    assert args[:5] == P.to_args()
    assert "--start-maximized" not in args
    ws_arg = next(a for a in args if a.startswith("--window-size="))
    ww, wh = (int(x) for x in ws_arg.split("=", 1)[1].split(","))
    assert 860 <= ww <= 1920
    assert 600 <= wh <= 1080
    assert 0.30 <= (ww * wh) / (1920 * 1080) <= 0.45
    assert "--disable-blink-features=AutomationControlled" not in args
    assert not any(a.startswith("--disable-blink-features") for a in args)
    assert not any(a.startswith("--disable-features") for a in args)
    assert not any(a.startswith("--proxy-server") for a in args)


def test_build_args_headed_full_scale_override(monkeypatch):
    from chrome_engine import persona as personas

    monkeypatch.delenv("RONCPROFILE_WINDOW_SCALE", raising=False)
    monkeypatch.setenv("FOXPROFILE_WINDOW_SCALE", "1.0")
    args = build_args(P)
    assert "--start-maximized" in args
    assert not any(a.startswith("--window-size=") for a in args)

    mac = personas.generate("macos", seed=3)
    mac_args = build_args(mac, headless=False)
    assert "--start-maximized" not in mac_args
    ws_arg = next(a for a in mac_args if a.startswith("--window-size="))
    ww, wh = (int(x) for x in ws_arg.split("=", 1)[1].split(","))
    assert ww == min(mac.screen_width, max(800, mac.screen_width - 4))
    assert wh == min(mac.avail_height, max(600, min(mac.avail_height - 90, mac.screen_height - 90)))


def test_build_args_headed_explicit_window_size_in_extra_args():
    args = build_args(P, extra_args=["--window-size=1000,700"])
    ws_args = [a for a in args if a.startswith("--window-size=")]
    assert ws_args == ["--window-size=1000,700"]
    assert "--start-maximized" not in args


def test_build_args_with_extensions_and_pins(tmp_path):
    ext = tmp_path / "ext1"
    ext.mkdir()
    args = build_args(P, extensions=[ext])
    resolved = str(ext.resolve())
    assert f"--disable-extensions-except={resolved}" in args
    assert f"--load-extension={resolved}" in args

    engine_mod.set_extension_pins(
        tmp_path,
        pinned_ids=["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],
        unpinned_ids=["bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"],
    )
    prefs = json.loads((tmp_path / "Default" / "Preferences").read_text("utf-8"))
    assert prefs["extensions"]["pinned_extensions"] == ["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]
    # Custom pinned extension cccc stays intact while aaaa is unpinned
    prefs["extensions"]["pinned_extensions"].append("cccccccccccccccccccccccccccccccc")
    (tmp_path / "Default" / "Preferences").write_text(json.dumps(prefs), encoding="utf-8")
    engine_mod.set_extension_pins(
        tmp_path,
        pinned_ids=[],
        unpinned_ids=["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],
    )
    prefs2 = json.loads((tmp_path / "Default" / "Preferences").read_text("utf-8"))
    assert prefs2["extensions"]["pinned_extensions"] == ["cccccccccccccccccccccccccccccccc"]


def test_build_args_headless_sets_a_real_screen():
    args = build_args(P, headless=True)
    assert "--window-size=1920,1080" in args
    assert "--screen-info={0,0 1920x1080}" in args
    assert "--start-maximized" not in args


def test_build_args_offscreen():
    args = build_args(P, headless="offscreen")
    assert "--window-position=-32000,-32000" in args


def test_build_args_proxy_and_extra_come_last():
    args = build_args(P, proxy_url="http://127.0.0.1:5555", extra_args=["--foo"])
    assert "--proxy-server=http://127.0.0.1:5555" in args
    assert args[-1] == "--foo"


def test_build_args_respects_macos_display_preset_bounds():
    from chrome_engine import persona as personas

    mac = personas.generate("macos", seed=3)
    headed_args = build_args(mac, headless=False)
    assert "--start-maximized" not in headed_args
    ws_arg = next(a for a in headed_args if a.startswith("--window-size="))
    ww, wh = (int(x) for x in ws_arg.split("=", 1)[1].split(","))
    assert 800 <= ww <= mac.screen_width
    assert 600 <= wh <= mac.avail_height
    assert 0.30 <= (ww * wh) / (mac.screen_width * mac.screen_height) <= 0.45

    headless_args = build_args(mac, headless=True)
    assert f"--screen-info={{0,0 {mac.screen_width}x{mac.screen_height}}}" in headless_args


def test_playwright_feature_switch_is_found():
    switch = engine_mod.playwright_disabled_features_arg()
    assert switch is not None, "update the parser for this Playwright version"
    assert switch.startswith("--disable-features=")
    assert "ThirdPartyStoragePartitioning" in switch
    assert " " not in switch and '"' not in switch


def test_ignored_args_include_playwright_features(tmp_path):
    ignored = ChromeEngine(tmp_path)._ignored_default_args()
    assert engine_mod.playwright_disabled_features_arg() in ignored


def test_unparseable_playwright_features_warn(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_mod, "playwright_disabled_features_arg", lambda: None)
    eng = ChromeEngine(tmp_path, sandbox=True)
    assert eng._ignored_default_args() == list(IGNORED_DEFAULT_ARGS)
    assert "storage partitioning" in eng.warnings[0]


def test_ignored_defaults_cover_page_visible_switches():
    for switch in (
        "--enable-automation",
        "--disable-popup-blocking",
        "--hide-scrollbars",
        "--force-color-profile=srgb",
        "--disable-back-forward-cache",
        "--no-sandbox",
        "--enable-unsafe-swiftshader",
    ):
        assert switch in IGNORED_DEFAULT_ARGS


def test_headless_value_is_validated(tmp_path):
    with pytest.raises(ValueError):
        ChromeEngine(tmp_path, headless="virtual")


def test_missing_executable(tmp_path):
    eng = ChromeEngine(tmp_path, executable=tmp_path / "nope.exe")
    with pytest.raises(EngineNotInstalled):
        asyncio.run(eng.start())


def test_not_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_mod.fetch, "installed_executable", lambda v=None: None)
    with pytest.raises(EngineNotInstalled, match="python -m chrome_engine fetch"):
        asyncio.run(ChromeEngine(tmp_path).start())


def _resolve(tmp_path, monkeypatch, host, **kwargs):
    monkeypatch.setattr(engine_mod, "host_os", lambda: host)
    eng = ChromeEngine(tmp_path, **kwargs)
    return eng, eng._resolve_persona()


def test_unsupported_persona_is_refused(tmp_path, monkeypatch):
    with pytest.raises(EngineError, match="cannot be presented consistently"):
        _resolve(tmp_path, monkeypatch, "windows", platform="linux")


def test_unsupported_persona_can_be_forced(tmp_path, monkeypatch):
    eng, persona = _resolve(
        tmp_path, monkeypatch, "windows", platform="linux", allow_unsupported=True
    )
    assert persona.platform == "linux"
    assert eng.warnings


def test_cross_os_persona_refused_before_identity_write(tmp_path, monkeypatch):
    path = tmp_path / "chrome_persona.json"
    path.write_text("do not rewrite an existing identity")
    with pytest.raises(EngineError, match="native worker WebGPU"):
        _resolve(tmp_path, monkeypatch, "windows", platform="macos")
    assert path.read_text() == "do not rewrite an existing identity"


def test_explicit_cross_os_persona_is_also_refused(tmp_path, monkeypatch):
    with pytest.raises(EngineError, match="native worker WebGPU"):
        _resolve(tmp_path, monkeypatch, "macos", persona=P)


def test_platform_defaults_to_host(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_mod, "linux_userns_sandbox_restricted", lambda: False)
    eng, persona = _resolve(tmp_path, monkeypatch, "linux")
    assert persona.platform == "linux"
    assert eng.warnings == []


def test_explicit_persona_with_pins(tmp_path, monkeypatch):
    eng, persona = _resolve(
        tmp_path, monkeypatch, "windows", persona=P, timezone="Asia/Tokyo", locale="ja-JP"
    )
    assert (persona.seed, persona.timezone, persona.locale) == (5, "Asia/Tokyo", "ja-JP")


def test_saved_persona_is_reused(tmp_path, monkeypatch):
    _, first = _resolve(tmp_path, monkeypatch, "windows")
    _, second = _resolve(tmp_path, monkeypatch, "windows")
    assert first == second


def test_geo_failure_behind_a_proxy_refuses_to_launch(tmp_path, monkeypatch):
    """Launching anyway would show the host's timezone through the proxy."""

    def boom(url):
        raise OSError("no route")

    monkeypatch.setattr(engine_mod, "lookup", boom)
    exe = tmp_path / "chrome.exe"
    exe.write_bytes(b"")
    eng = ChromeEngine(
        tmp_path / "p",
        executable=exe,
        version="148.0.7778.215",
        proxy="http://u:p@127.0.0.1:9",
    )
    with pytest.raises(EngineError, match="exit IP"):
        asyncio.run(eng.start())
    # start() cleaned up the bridge it had opened.
    assert eng.bridge is None


def test_geo_is_skipped_when_pinned(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_mod, "lookup", lambda url: pytest.fail("looked up"))
    eng = ChromeEngine(
        tmp_path / "p",
        executable=__file__,
        version="148.0.7778.215",
        proxy="http://127.0.0.1:9",
        timezone="Europe/Paris",
        locale="fr-FR",
    )

    import playwright.async_api as pw

    class Fake:
        async def start(self):
            raise RuntimeError("stop before the browser")

    monkeypatch.setattr(pw, "async_playwright", lambda: Fake())
    with pytest.raises(RuntimeError, match="stop before the browser"):
        asyncio.run(eng.start())
    assert eng.persona.timezone == "Europe/Paris"
    assert eng.geo is None
    assert "--timezone=Europe/Paris" in eng.args
    assert any(a.startswith("--proxy-server=http://127.0.0.1:") for a in eng.args)


def test_webrtc_policy_on_a_fresh_profile(tmp_path):
    engine_mod.set_webrtc_policy(tmp_path, engine_mod.WEBRTC_POLICY_PROXY)
    prefs = json.loads((tmp_path / "Default" / "Preferences").read_text("utf-8"))
    assert prefs == {"webrtc": {"ip_handling_policy": "disable_non_proxied_udp"}}


def test_webrtc_policy_keeps_other_preferences(tmp_path):
    path = tmp_path / "Default" / "Preferences"
    path.parent.mkdir()
    path.write_text(
        json.dumps({"profile": {"name": "x"}, "webrtc": {"multiple_routes_enabled": False}})
    )
    engine_mod.set_webrtc_policy(tmp_path, engine_mod.WEBRTC_POLICY_DIRECT)
    prefs = json.loads(path.read_text("utf-8"))
    assert prefs["profile"] == {"name": "x"}
    assert prefs["webrtc"] == {
        "multiple_routes_enabled": False,
        "ip_handling_policy": "default_public_interface_only",
    }
    assert not list(path.parent.glob("*tmp*"))


def test_webrtc_policy_aborts_on_unreadable_preferences(tmp_path, monkeypatch):
    path = tmp_path / "Default" / "Preferences"
    path.parent.mkdir()
    original = '{"other_setting":true}'
    path.write_text(original, encoding="utf-8")

    orig_read_bytes = Path.read_bytes

    def deny_read(self):
        if self == path:
            raise PermissionError(13, "Permission denied", str(self))
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", deny_read)
    with pytest.raises(EngineError, match="Could not read profile Preferences"):
        engine_mod.set_webrtc_policy(tmp_path, engine_mod.WEBRTC_POLICY_PROXY)
    with pytest.raises(EngineError, match="Could not read profile Preferences"):
        engine_mod.set_webrtc_policy(tmp_path, engine_mod.WEBRTC_POLICY_PROXY, recover_corrupt=True)
    monkeypatch.undo()

    assert path.read_text(encoding="utf-8") == original
    assert not list(path.parent.glob("*.bak"))
    assert not list(path.parent.glob("*tmp*"))

    if hasattr(os, "geteuid") and os.geteuid() != 0:
        path.chmod(0o000)
        try:
            with pytest.raises(EngineError, match="Could not read profile Preferences"):
                engine_mod.set_webrtc_policy(tmp_path, engine_mod.WEBRTC_POLICY_PROXY)
        finally:
            path.chmod(0o600)
        assert path.read_text(encoding="utf-8") == original
        assert not list(path.parent.glob("*.bak"))
        assert not list(path.parent.glob("*tmp*"))


@pytest.mark.parametrize("raw_bytes", [b"{broken", b"[1, 2]", b"\xff\xfe"])
def test_webrtc_policy_preserves_corrupt_preferences_and_backs_up_on_recovery(tmp_path, raw_bytes):
    path = tmp_path / "Default" / "Preferences"
    path.parent.mkdir()
    path.write_bytes(raw_bytes)

    with pytest.raises(EngineError, match="refusing to overwrite without explicit recovery"):
        engine_mod.set_webrtc_policy(tmp_path, engine_mod.WEBRTC_POLICY_PROXY)
    assert path.read_bytes() == raw_bytes
    assert not list(path.parent.glob("*.bak"))

    engine_mod.set_webrtc_policy(tmp_path, engine_mod.WEBRTC_POLICY_PROXY, recover_corrupt=True)
    backups = sorted(path.parent.glob("Preferences.corrupt.*.bak"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == raw_bytes
    if os.name == "posix":
        assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600
    assert (
        json.loads(path.read_text("utf-8"))["webrtc"]["ip_handling_policy"]
        == "disable_non_proxied_udp"
    )
    assert not list(path.parent.glob("*tmp*"))

    # Second explicit recovery must create an additional backup without clobbering the first.
    second_corrupt = b"{corrupt-again"
    path.write_bytes(second_corrupt)
    engine_mod.set_webrtc_policy(tmp_path, engine_mod.WEBRTC_POLICY_PROXY, recover_corrupt=True)
    backups_after = sorted(path.parent.glob("Preferences.corrupt.*.bak"))
    assert len(backups_after) == 2
    assert sorted(b.read_bytes() for b in backups_after) == sorted([raw_bytes, second_corrupt])
    if os.name == "posix":
        assert all(stat.S_IMODE(b.stat().st_mode) == 0o600 for b in backups_after)


def test_webrtc_policy_refuses_broken_symlink(tmp_path):
    path = tmp_path / "Default" / "Preferences"
    path.parent.mkdir()
    missing_target = tmp_path / "missing-prefs.json"
    path.symlink_to(missing_target)

    with pytest.raises(EngineError, match="unreadable symlink"):
        engine_mod.set_webrtc_policy(tmp_path, engine_mod.WEBRTC_POLICY_PROXY)
    assert path.is_symlink()
    assert not missing_target.exists()


def test_extension_pins_aborts_on_unreadable_and_preserves_corrupt_preferences(
    tmp_path, monkeypatch
):
    path = tmp_path / "Default" / "Preferences"
    path.parent.mkdir()
    original = '{"other_setting":true}'
    path.write_text(original, encoding="utf-8")

    orig_read_bytes = Path.read_bytes

    def deny_read(self):
        if self == path:
            raise PermissionError(13, "Permission denied", str(self))
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", deny_read)
    with pytest.raises(EngineError, match="Could not read profile Preferences"):
        engine_mod.set_extension_pins(tmp_path, pinned_ids=["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"])
    monkeypatch.undo()
    assert path.read_text(encoding="utf-8") == original

    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(EngineError, match="refusing to overwrite without explicit recovery"):
        engine_mod.set_extension_pins(tmp_path, pinned_ids=["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"])
    assert path.read_text(encoding="utf-8") == "{broken"
    assert not list(path.parent.glob("*.bak"))

    engine_mod.set_extension_pins(
        tmp_path,
        pinned_ids=["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],
        recover_corrupt=True,
    )
    backups = list(path.parent.glob("Preferences.corrupt.*.bak"))
    assert len(backups) == 1
    assert backups[0].read_text("utf-8") == "{broken"
    if os.name == "posix":
        assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600
    assert json.loads(path.read_text("utf-8"))["extensions"]["pinned_extensions"] == [
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    ]


def test_start_aborts_without_writing_on_unreadable_preferences(tmp_path, monkeypatch):
    import playwright.async_api as pw

    from chrome_engine import persona as personas

    monkeypatch.setattr(engine_mod, "host_os", lambda: "windows")
    monkeypatch.setattr(engine_mod, "linux_userns_sandbox_restricted", lambda: False)
    exe = tmp_path / "chrome.exe"
    exe.write_bytes(b"")

    def make_mocks():
        state = {"launched": False, "bridge_started": False, "bridge_stopped": False}

        class FakeChromium:
            async def launch_persistent_context(self, *args, **kwargs):
                state["launched"] = True
                raise AssertionError("browser must not launch on unreadable Preferences")

        class FakePW:
            chromium = FakeChromium()

            async def stop(self):
                pass

        class FakeStarter:
            async def start(self):
                return FakePW()

        class FakeBridge:
            url = "http://127.0.0.1:9999"

            def __init__(self, *_a):
                pass

            async def start(self):
                state["bridge_started"] = True
                return self

            async def stop(self):
                state["bridge_stopped"] = True

        monkeypatch.setattr(pw, "async_playwright", lambda: FakeStarter())
        monkeypatch.setattr(engine_mod, "ProxyBridge", FakeBridge)
        return state

    orig_read_bytes = Path.read_bytes

    # 1. Pre-existing unreadable Preferences with NO chrome_persona.json:
    # must abort before writing chrome_persona.json, geo_locale.json, or starting ProxyBridge.
    prof_fresh = tmp_path / "prof_fresh"
    prefs_fresh = prof_fresh / "Default" / "Preferences"
    prefs_fresh.parent.mkdir(parents=True)
    original = '{"other_setting":true}'
    prefs_fresh.write_text(original, encoding="utf-8")
    state1 = make_mocks()

    def deny_fresh(self):
        if self == prefs_fresh:
            raise PermissionError(13, "Permission denied", str(self))
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", deny_fresh)
    eng1 = ChromeEngine(
        prof_fresh,
        platform="windows",
        executable=exe,
        version="148.0.7778.215",
        proxy="http://127.0.0.1:8888",
        timezone="America/New_York",
        locale="en-US",
    )
    with pytest.raises(EngineError, match="Could not read profile Preferences"):
        asyncio.run(eng1.start())
    monkeypatch.setattr(Path, "read_bytes", orig_read_bytes)

    assert not personas.persona_path(prof_fresh).exists()
    assert not (prof_fresh / "geo_locale.json").exists()
    assert not (prof_fresh / ".search-bootstrap-pending").exists()
    assert state1["bridge_started"] is False
    assert state1["launched"] is False
    assert eng1.bridge is None
    assert prefs_fresh.read_text(encoding="utf-8") == original

    # 2. Pre-existing unreadable Preferences WITH saved chrome_persona.json and new overrides:
    # must not overwrite chrome_persona.json with the new timezone/locale.
    prof_saved = tmp_path / "prof_saved"
    prefs_saved = prof_saved / "Default" / "Preferences"
    prefs_saved.parent.mkdir(parents=True)
    prefs_saved.write_text(original, encoding="utf-8")
    personas.save(prof_saved, P)
    persona_before = personas.persona_path(prof_saved).read_bytes()
    state2 = make_mocks()

    def deny_saved(self):
        if self == prefs_saved:
            raise PermissionError(13, "Permission denied", str(self))
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", deny_saved)
    eng2 = ChromeEngine(
        prof_saved,
        platform="windows",
        executable=exe,
        version="148.0.7778.215",
        proxy="http://127.0.0.1:8888",
        timezone="America/New_York",
        locale="en-US",
    )
    with pytest.raises(EngineError, match="Could not read profile Preferences"):
        asyncio.run(eng2.start())
    monkeypatch.setattr(Path, "read_bytes", orig_read_bytes)

    assert personas.persona_path(prof_saved).read_bytes() == persona_before
    assert not (prof_saved / ".search-bootstrap-pending").exists()
    assert state2["bridge_started"] is False
    assert state2["launched"] is False
    assert eng2.bridge is None
    assert prefs_saved.read_text(encoding="utf-8") == original

    # 3. Mid-launch TOCTOU: readable on preflight, unreadable at chrome_preferences.
    prof_toctou = tmp_path / "prof_toctou"
    prefs_toctou = prof_toctou / "Default" / "Preferences"
    prefs_toctou.parent.mkdir(parents=True)
    prefs_toctou.write_text(original, encoding="utf-8")
    state3 = make_mocks()
    reads = [0]

    def deny_second_read(self):
        if self == prefs_toctou:
            reads[0] += 1
            if reads[0] >= 2:
                raise PermissionError(13, "Permission denied", str(self))
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", deny_second_read)
    eng3 = ChromeEngine(
        prof_toctou,
        platform="windows",
        executable=exe,
        version="148.0.7778.215",
        proxy="http://127.0.0.1:8888",
        timezone="America/New_York",
        locale="en-US",
    )
    with pytest.raises(EngineError, match="Could not read profile Preferences"):
        asyncio.run(eng3.start())
    monkeypatch.undo()

    assert state3["bridge_started"] is True
    assert state3["bridge_stopped"] is True
    assert state3["launched"] is False
    assert eng3.bridge is None
    assert prefs_toctou.read_text(encoding="utf-8") == original
    assert not (prof_toctou / ".search-bootstrap-pending").exists()
    assert not list(prefs_toctou.parent.glob("*.bak"))
    assert not list(prefs_toctou.parent.glob("*tmp*"))


def test_webrtc_policy_switches_with_the_proxy(tmp_path):
    engine_mod.set_webrtc_policy(tmp_path, engine_mod.WEBRTC_POLICY_PROXY)
    engine_mod.set_webrtc_policy(tmp_path, engine_mod.WEBRTC_POLICY_DIRECT)
    prefs = json.loads((tmp_path / "Default" / "Preferences").read_text("utf-8"))
    assert prefs["webrtc"]["ip_handling_policy"] == "default_public_interface_only"


def test_start_twice_is_refused(tmp_path):
    eng = ChromeEngine(tmp_path)
    eng.context = object()
    with pytest.raises(EngineError, match="already running"):
        asyncio.run(eng.start())


def test_runner_installs_the_engine_on_first_launch(monkeypatch, capsys):
    import asyncio

    from chrome_engine import fetch, runner

    installed = []
    monkeypatch.setattr(
        fetch, "installed_executable", lambda *a, **k: installed[0] if installed else None
    )

    def fake_install(progress=None):
        for done in (0, 50, 100, 100, 100):
            progress(done, 100)
        installed.append("chrome")
        return "chrome"

    monkeypatch.setattr(fetch, "install", fake_install)
    asyncio.run(runner.ensure_installed())
    out = capsys.readouterr().out
    assert "downloading it once" in out
    assert out.count("Downloading Chrome engine: 100%") == 1
    assert "Chrome engine installed" in out

    # Already installed: nothing is printed or downloaded.
    asyncio.run(runner.ensure_installed())
    assert capsys.readouterr().out == ""


def _start_until_browser(eng, monkeypatch):
    import playwright.async_api as pw

    class Fake:
        async def start(self):
            raise RuntimeError("stop before the browser")

    monkeypatch.setattr(pw, "async_playwright", lambda: Fake())
    with pytest.raises(RuntimeError, match="stop before the browser"):
        asyncio.run(eng.start())


def test_geo_locale_is_kept_across_launches(tmp_path, monkeypatch):
    from chrome_engine.geo import ExitGeo

    picks = iter(["es-US", "en-US"])
    monkeypatch.setattr(
        engine_mod,
        "lookup",
        lambda url: ExitGeo("203.0.113.5", "America/Chicago", next(picks), country="US"),
    )
    locales = []
    for _ in range(2):
        eng = ChromeEngine(
            tmp_path / "p",
            executable=__file__,
            version="148.0.7778.215",
            proxy="http://127.0.0.1:9",
        )
        _start_until_browser(eng, monkeypatch)
        locales.append(eng.persona.locale)
    assert locales == ["es-US", "es-US"]
    assert "--lang=es-US" in eng.args


def test_macos_026_capability_gate_respects_binary_and_preserves_identity(tmp_path, monkeypatch):
    import hashlib

    from chrome_engine import persona as personas
    from chrome_engine.native_bundle import bundle_sha256

    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    app = tmp_path / "Chromium.app"
    exe = app / "Contents/MacOS/Chromium"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"run19-binary")
    bin_sha = hashlib.sha256(b"run19-binary").hexdigest()
    b_sha = bundle_sha256(app)

    # Pin ONLY as legacy native-realms (Run #19), NOT in APPLE_SILICON_COHERENCE_BUNDLES.
    monkeypatch.setattr(engine_mod, "NATIVE_REALM_BUNDLES", {b_sha})
    manifest = {
        "binary_sha256": bin_sha,
        "bundle_sha256": b_sha,
        "acceptance": "NATIVE_MATRIX_PASSED_NO_RELEASE_APPROVAL",
        "cases": {
            "macos:2": {},
            "macos:3": {},
            "apple_silicon_m3_laptop": {},
            "apple_silicon_m2_max_desktop": {},
        },
    }
    (tmp_path / "native-acceptance.json").write_text(json.dumps(manifest), encoding="utf-8")

    # Even if sibling manifest claims 026 cases, Run #19 pin MUST fail closed for 026.
    p026 = personas.generate("macos", seed=3)
    assert engine_mod._has_verified_native_realms(exe, p026) is True
    assert engine_mod._has_verified_apple_silicon_026(exe, p026) is False

    prof = tmp_path / "prof026"
    personas.save(prof, p026)
    saved_bytes_before = personas.persona_path(prof).read_bytes()

    eng_refuse = ChromeEngine(prof, platform="macos", executable=exe, version="148.0.7778.215")
    with pytest.raises(EngineError, match="requires a verified 026\\+"):
        asyncio.run(eng_refuse.start())
    # Persisted chrome_persona.json must NOT be silently overwritten on refusal.
    assert personas.persona_path(prof).read_bytes() == saved_bytes_before

    # Baseline profile on Run #19 stays on compatible pre-026 baseline without 026 display flags.
    prof_base = tmp_path / "prof_base"
    eng_base = ChromeEngine(prof_base, platform="macos", executable=exe, version="148.0.7778.215")
    _start_until_browser(eng_base, monkeypatch)
    assert eng_base.persona.device_model is None
    assert not eng_base.persona.requires_apple_silicon_026
    assert not any(a.startswith("--fingerprint-display-profile") for a in eng_base.args)

    # Verified 026 bundle pinned + manifest cases -> accepted with 026 args.
    monkeypatch.setattr(engine_mod, "APPLE_SILICON_COHERENCE_BUNDLES", {b_sha})
    assert engine_mod._has_verified_apple_silicon_026(exe, p026) is True
    eng_ok = ChromeEngine(prof, platform="macos", executable=exe, version="148.0.7778.215")
    _start_until_browser(eng_ok, monkeypatch)
    assert eng_ok.persona == p026
    assert any(a.startswith("--fingerprint-display-profile=") for a in eng_ok.args)


def test_chrome_engine_hashes_verified_bundle_once_per_launch(tmp_path, monkeypatch):
    import hashlib

    from chrome_engine import persona as personas
    from chrome_engine.native_bundle import bundle_sha256

    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    app = tmp_path / "Chromium.app"
    exe = app / "Contents/MacOS/Chromium"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"026-binary")
    bin_sha = hashlib.sha256(b"026-binary").hexdigest()
    b_sha = bundle_sha256(app)

    monkeypatch.setattr(engine_mod, "NATIVE_REALM_BUNDLES", {b_sha})
    monkeypatch.setattr(engine_mod, "APPLE_SILICON_COHERENCE_BUNDLES", {b_sha})
    manifest = {
        "binary_sha256": bin_sha,
        "bundle_sha256": b_sha,
        "acceptance": "NATIVE_MATRIX_PASSED_NO_RELEASE_APPROVAL",
        "cases": {
            "macos:2": {},
            "macos:3": {},
            "apple_silicon_m3_laptop": {},
            "apple_silicon_m2_max_desktop": {},
        },
    }
    (tmp_path / "native-acceptance.json").write_text(json.dumps(manifest), encoding="utf-8")

    hash_calls = 0
    orig_bundle_sha256 = engine_mod.bundle_sha256

    def counting_bundle_sha256(bundle_path):
        nonlocal hash_calls
        hash_calls += 1
        return orig_bundle_sha256(bundle_path)

    monkeypatch.setattr(engine_mod, "bundle_sha256", counting_bundle_sha256)

    prof = tmp_path / "prof_cached"
    personas.save(prof, personas.generate("macos", seed=3))

    eng1 = ChromeEngine(prof, platform="macos", executable=exe, version="148.0.7778.215")
    _start_until_browser(eng1, monkeypatch)
    assert hash_calls == 1

    eng2 = ChromeEngine(prof, platform="macos", executable=exe, version="148.0.7778.215")
    _start_until_browser(eng2, monkeypatch)
    assert hash_calls == 2


def _valid_027_manifest_cases() -> dict:
    langs = ["de-DE", "de", "en-US", "en"]
    realm = {"dtf": "de-DE", "nf": "de-DE", "num": "123.456,789", "langs": list(langs)}
    first = {
        "lang": "de-DE",
        "langs": list(langs),
        "dtf": "de-DE",
        "nf": "de-DE",
        "num": "123.456,789",
    }
    return {
        "macos:2": {
            "flatMonochromeChanged": 0,
            "webglRedBoxDigest": engine_mod._PIXELSCAN_RED_BOX_DIGEST,
        },
        "macos:3": {
            "flatMonochromeChanged": 0,
            "webglRedBoxDigest": engine_mod._PIXELSCAN_RED_BOX_DIGEST,
        },
        "apple_silicon_m3_laptop": {},
        "apple_silicon_m2_max_desktop": {},
        "locale_speech_font_de": {
            "seed_3003_font_count": 177,
            "seed_3006_font_count": 178,
            "speech_voice_gate": "enforced",
            "google_voice_count": 0,
            "local_voice_count": 180,
            "local_voice_count_3006": 180,
            "host_local_voice_count": 180,
            "core_font_missing_count": 0,
            "installed_protected_font_count": 169,
            "hidden_case_checked": 3,
            "window": dict(realm),
            "worker": dict(realm),
            "shared": dict(realm),
            "service": dict(realm),
            "noopener_popup": {"first": dict(first), "seen": ["de-DE"]},
            "same_origin_cross_nav_popup": {
                "hadSameOriginOpener": True,
                "first": dict(first),
                "seen": ["de-DE"],
            },
            "same_origin_close_popup": {
                "hadSameOriginOpener": True,
                "openerClosed": True,
                "first": dict(first),
                "seen": ["de-DE"],
            },
        },
    }


def test_runtime_cdp_locale_override_lifecycle_and_027_retirement(tmp_path, monkeypatch):
    import hashlib
    from types import SimpleNamespace

    import playwright.async_api as pw

    from chrome_engine import persona as personas
    from chrome_engine import search
    from chrome_engine.native_bundle import bundle_sha256

    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    app = tmp_path / "Chromium.app"
    exe = app / "Contents/MacOS/Chromium"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"026-binary")
    bin_sha = hashlib.sha256(b"026-binary").hexdigest()
    b_sha = bundle_sha256(app)
    monkeypatch.setattr(engine_mod, "NATIVE_REALM_BUNDLES", {b_sha})
    monkeypatch.setattr(engine_mod, "APPLE_SILICON_COHERENCE_BUNDLES", {b_sha})
    manifest = {
        "binary_sha256": bin_sha,
        "bundle_sha256": b_sha,
        "acceptance": "NATIVE_MATRIX_PASSED_NO_RELEASE_APPROVAL",
        "cases": _valid_027_manifest_cases(),
    }
    (tmp_path / "native-acceptance.json").write_text(json.dumps(manifest), encoding="utf-8")

    cdp_calls = []
    detached = []
    page_listeners = {}
    owner_page = [None]
    retry_remaining = [0]
    on_popup_terminal_detach = [None]

    class FakePage:
        def __init__(self, name):
            self.name = name
            self.closed = False
            self.main_frame = f"{name}-main"

        def is_closed(self):
            return self.closed

        def on(self, event, cb):
            page_listeners.setdefault(self.name, {}).setdefault(event, []).append(cb)

    class FakeCdp:
        def __init__(self, page):
            self.page = page

        async def send(self, method, params=None):
            if owner_page[0] is not None and owner_page[0] is not self.page:
                raise RuntimeError(
                    "CDPSession.send: Protocol error (Emulation.setLocaleOverride): "
                    "Another locale override is already in effect"
                )
            if retry_remaining[0] > 0:
                retry_remaining[0] -= 1
                raise RuntimeError(
                    "CDPSession.send: Protocol error (Emulation.setLocaleOverride): "
                    "Another locale override is already in effect"
                )
            if owner_page[0] is None:
                owner_page[0] = self.page
            cdp_calls.append((self.page.name, method, params))

        async def detach(self):
            detached.append(self.page.name)
            if owner_page[0] is self.page:
                owner_page[0] = None
            if self.page is popup_tab and on_popup_terminal_detach[0] is not None:
                cb = on_popup_terminal_detach[0]
                on_popup_terminal_detach[0] = None
                cb()

    initial_page = FakePage("p1")
    new_tab = FakePage("p2")
    popup_tab = FakePage("popup")
    ctx_listeners = {}

    class FakeContext:
        pages = [initial_page]

        def on(self, event, cb):
            ctx_listeners.setdefault(event, []).append(cb)

        async def new_cdp_session(self, page):
            return FakeCdp(page)

        async def close(self):
            pass

    class FakePlaywright:
        chromium = SimpleNamespace(launch_persistent_context=lambda *a, **kw: _ret_ctx())

        async def stop(self):
            pass

    async def _ret_ctx():
        return FakeContext()

    class FakeStarter:
        async def start(self):
            return FakePlaywright()

    monkeypatch.setattr(pw, "async_playwright", lambda: FakeStarter())

    async def no_search(_ctx):
        pass

    monkeypatch.setattr(search, "initialize_search", no_search)
    prof = tmp_path / "prof"
    personas.save(prof, personas.generate("macos", seed=3, locale="de-DE"))

    async def run_pre_027():
        eng = ChromeEngine(
            prof, platform="macos", executable=exe, version="148.0.7778.215", geoip=False
        )
        await eng.start()
        assert cdp_calls == [("p1", "Emulation.setLocaleOverride", {"locale": "de-DE"})]

        # Same-origin popup is rejected while opener p1 holds the renderer lock.
        # Even if p1 closes DURING popup's terminal detach() while popup is still
        # marked pending, _locale_reschedule must preserve the handoff and recover
        # across 2 consecutive transient lock rejections.
        p1_cdp = eng._locale_sessions[initial_page]

        def close_opener_during_terminal_detach():
            assert popup_tab in eng._locale_pending
            FakeContext.pages.remove(initial_page)
            initial_page.closed = True
            owner_page[0] = None
            retry_remaining[0] = 2
            page_listeners["p1"]["close"][0]()
            assert popup_tab in eng._locale_reschedule

        on_popup_terminal_detach[0] = close_opener_during_terminal_detach
        FakeContext.pages.append(popup_tab)
        ctx_listeners["page"][0](popup_tab)
        while eng._locale_tasks:
            await asyncio.gather(*list(eng._locale_tasks))
        assert "popup" in detached
        assert popup_tab in eng._locale_sessions
        assert initial_page not in eng._locale_sessions
        assert eng._locale_pending == set()
        assert eng._locale_reschedule == set()
        await p1_cdp.detach()

        # Cross-origin new tab succeeds directly; stop detaches surviving sessions cleanly.
        owner_page[0] = None
        FakeContext.pages.append(new_tab)
        ctx_listeners["page"][0](new_tab)
        await asyncio.sleep(0)
        assert new_tab in eng._locale_sessions
        owner_page[0] = popup_tab
        await eng.stop()
        assert eng._locale_sessions == {}
        assert eng._locale_pending == set()
        assert eng._locale_reschedule == set()

        # Events firing after stop clears _cdp_locale_override must not queue tasks.
        before = len(cdp_calls)
        ctx_listeners["page"][0](FakePage("late"))
        assert eng._locale_tasks == set()
        assert len(cdp_calls) == before

    asyncio.run(run_pre_027())

    # GeoIP-resolved locale (when persona.locale is initially None) is also picked up.
    cdp_calls.clear()
    owner_page[0] = None
    FakeContext.pages = [initial_page]
    initial_page.closed = False
    geo_prof = tmp_path / "geo_prof"
    personas.save(geo_prof, personas.generate("macos", seed=7))
    eng_geo = ChromeEngine(
        geo_prof, platform="macos", executable=exe, version="148.0.7778.215", geoip=True
    )

    async def fake_lookup():
        return engine_mod.ExitGeo(
            ip="198.51.100.9", country="FR", timezone="Europe/Paris", locale="fr-FR"
        )

    monkeypatch.setattr(eng_geo, "_lookup_geo", fake_lookup)

    class NoOpBridge:
        url = "http://127.0.0.1:9999"

        def __init__(self, *_a):
            pass

        async def start(self):
            return self

        async def stop(self):
            pass

    monkeypatch.setattr(engine_mod, "ProxyBridge", NoOpBridge)
    eng_geo._proxy = "http://127.0.0.1:8888"
    asyncio.run(eng_geo.start())
    assert cdp_calls == [("p1", "Emulation.setLocaleOverride", {"locale": "fr-FR"})]
    asyncio.run(eng_geo.stop())

    # Once a verified 027 bundle is pinned, CDP locale override automatically retires.
    cdp_calls.clear()
    monkeypatch.setattr(engine_mod, "LOCALE_SPEECH_FONT_027_BUNDLES", {b_sha})
    eng_027 = ChromeEngine(
        prof, platform="macos", executable=exe, version="148.0.7778.215", geoip=False
    )
    asyncio.run(eng_027.start())
    assert eng_027._cdp_locale_override is None
    assert cdp_calls == []
    asyncio.run(eng_027.stop())


def test_027_bundle_gate_requires_semantic_non_waived_evidence(tmp_path, monkeypatch):
    import copy
    import hashlib

    from chrome_engine.native_bundle import bundle_sha256

    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    app = tmp_path / "Chromium.app"
    exe = app / "Contents/MacOS/Chromium"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"029-binary")
    bin_sha = hashlib.sha256(b"029-binary").hexdigest()
    b_sha = bundle_sha256(app)
    monkeypatch.setattr(engine_mod, "LOCALE_SPEECH_FONT_027_BUNDLES", {b_sha})

    def check_cases(cases: dict) -> bool:
        manifest = {
            "binary_sha256": bin_sha,
            "bundle_sha256": b_sha,
            "acceptance": "NATIVE_MATRIX_PASSED_NO_RELEASE_APPROVAL",
            "cases": cases,
        }
        (tmp_path / "native-acceptance.json").write_text(json.dumps(manifest), encoding="utf-8")
        return engine_mod._has_verified_locale_speech_font_027(exe, "macos")

    base_cases = _valid_027_manifest_cases()
    assert check_cases(base_cases) is True

    unavailable_host_cases = copy.deepcopy(base_cases)
    unavailable_host_cases["locale_speech_font_de"]["host_local_voice_count"] = None
    assert check_cases(unavailable_host_cases) is True

    mutations = [
        lambda c: c.__setitem__("locale_speech_font_de", {}),
        lambda c: c["locale_speech_font_de"].pop("host_local_voice_count"),
        lambda c: c["locale_speech_font_de"].__setitem__("host_local_voice_count", 0),
        lambda c: c["locale_speech_font_de"].__setitem__("host_local_voice_count", -1),
        lambda c: c["locale_speech_font_de"].__setitem__("host_local_voice_count", True),
        lambda c: c["locale_speech_font_de"].__setitem__("host_local_voice_count", False),
        lambda c: c["locale_speech_font_de"].__setitem__("host_local_voice_count", "180"),
        lambda c: c["locale_speech_font_de"].update(
            {"host_local_voice_count": None, "local_voice_count": 0}
        ),
        lambda c: c["locale_speech_font_de"].update(
            {"host_local_voice_count": None, "local_voice_count_3006": 0}
        ),
        lambda c: c["locale_speech_font_de"].__setitem__(
            "speech_voice_gate", "host_unavailable_on_runner"
        ),
        lambda c: c["locale_speech_font_de"].__setitem__("google_voice_count", 1),
        lambda c: c["locale_speech_font_de"].__setitem__("google_voice_count", False),
        lambda c: c["locale_speech_font_de"].__setitem__("local_voice_count", 0),
        lambda c: c["locale_speech_font_de"].__setitem__("local_voice_count", True),
        lambda c: c["locale_speech_font_de"].__setitem__("core_font_missing_count", 1),
        lambda c: c["locale_speech_font_de"].__setitem__("installed_protected_font_count", 0),
        lambda c: c["locale_speech_font_de"].__setitem__("seed_3003_font_count", 0),
        lambda c: c["locale_speech_font_de"].__setitem__("hidden_case_checked", 0),
        lambda c: c["locale_speech_font_de"]["window"].__setitem__("dtf", "en-US"),
        lambda c: c["locale_speech_font_de"]["worker"].__setitem__("nf", "en-US"),
        lambda c: c["locale_speech_font_de"]["worker"].__setitem__("num", "123,456.789"),
        lambda c: c["locale_speech_font_de"]["worker"].__setitem__("langs", ["en-US"]),
        lambda c: c["locale_speech_font_de"]["noopener_popup"].pop("first"),
        lambda c: c["locale_speech_font_de"]["noopener_popup"]["first"].__setitem__("nf", "en-US"),
        lambda c: c["locale_speech_font_de"]["noopener_popup"]["first"].__setitem__(
            "lang", "en-US"
        ),
        lambda c: c["locale_speech_font_de"]["same_origin_cross_nav_popup"].__setitem__(
            "hadSameOriginOpener", False
        ),
        lambda c: c["locale_speech_font_de"]["same_origin_close_popup"].__setitem__(
            "openerClosed", False
        ),
        lambda c: c["locale_speech_font_de"]["same_origin_close_popup"].__setitem__(
            "seen", ["de-DE", "en-US"]
        ),
        lambda c: c["macos:2"].__setitem__("flatMonochromeChanged", 1),
        lambda c: c["macos:2"].__setitem__("flatMonochromeChanged", False),
        lambda c: c["macos:3"].__setitem__("webglRedBoxDigest", "0" * 64),
    ]
    for mutate in mutations:
        mutated = copy.deepcopy(base_cases)
        mutate(mutated)
        assert check_cases(mutated) is False


def test_set_default_download_preferences(tmp_path, monkeypatch):
    # 1. Fresh profile seeds prompt_for_download=False without setting default_directory.
    fresh = tmp_path / "fresh"
    engine_mod.set_default_download_preferences(fresh)
    fresh_prefs = json.loads((fresh / "Default" / "Preferences").read_text("utf-8"))
    assert fresh_prefs["download"] == {"prompt_for_download": False}
    assert "default_directory" not in fresh_prefs["download"]

    # 2. Existing custom default_directory is preserved while seeding prompt_for_download=False.
    custom = tmp_path / "custom"
    (custom / "Default").mkdir(parents=True)
    (custom / "Default" / "Preferences").write_text(
        json.dumps({"download": {"default_directory": "/tmp/custom-dl"}}),
        encoding="utf-8",
    )
    engine_mod.set_default_download_preferences(custom)
    custom_prefs = json.loads((custom / "Default" / "Preferences").read_text("utf-8"))
    assert custom_prefs["download"] == {
        "default_directory": "/tmp/custom-dl",
        "prompt_for_download": False,
    }

    # 3. Explicit boolean prompt_for_download (True or False) is never overwritten or rewritten.
    writes: list[Path] = []
    orig_write = engine_mod._write_preferences

    def spy_write(path: Path, prefs: dict) -> None:
        writes.append(path)
        orig_write(path, prefs)

    monkeypatch.setattr(engine_mod, "_write_preferences", spy_write)
    prompt_true = tmp_path / "prompt_true"
    (prompt_true / "Default").mkdir(parents=True)
    (prompt_true / "Default" / "Preferences").write_text(
        json.dumps({"download": {"prompt_for_download": True}}),
        encoding="utf-8",
    )
    engine_mod.set_default_download_preferences(prompt_true)
    assert (
        json.loads((prompt_true / "Default" / "Preferences").read_text("utf-8"))["download"][
            "prompt_for_download"
        ]
        is True
    )
    engine_mod.set_default_download_preferences(fresh)
    assert writes == []
    monkeypatch.undo()

    # 4. Non-dict download or non-bool prompt_for_download is normalized to False.
    bad_type = tmp_path / "bad_type"
    (bad_type / "Default").mkdir(parents=True)
    (bad_type / "Default" / "Preferences").write_text(
        json.dumps({"download": "not-a-dict"}), encoding="utf-8"
    )
    engine_mod.set_default_download_preferences(bad_type)
    assert json.loads((bad_type / "Default" / "Preferences").read_text("utf-8"))["download"] == {
        "prompt_for_download": False
    }

    bad_flag = tmp_path / "bad_flag"
    (bad_flag / "Default").mkdir(parents=True)
    (bad_flag / "Default" / "Preferences").write_text(
        json.dumps({"download": {"prompt_for_download": 1}}), encoding="utf-8"
    )
    engine_mod.set_default_download_preferences(bad_flag)
    assert json.loads((bad_flag / "Default" / "Preferences").read_text("utf-8"))["download"] == {
        "prompt_for_download": False
    }

    # 5. Corrupt Preferences fails closed unless recover_corrupt=True.
    corrupt = tmp_path / "corrupt"
    corrupt_path = corrupt / "Default" / "Preferences"
    corrupt_path.parent.mkdir(parents=True)
    corrupt_path.write_text("{broken", encoding="utf-8")
    with pytest.raises(EngineError, match="refusing to overwrite without explicit recovery"):
        engine_mod.set_default_download_preferences(corrupt)
    assert corrupt_path.read_text("utf-8") == "{broken"
    assert not list(corrupt_path.parent.glob("*.bak"))

    engine_mod.set_default_download_preferences(corrupt, recover_corrupt=True)
    backups = list(corrupt_path.parent.glob("Preferences.corrupt.*.bak"))
    assert len(backups) == 1
    assert backups[0].read_text("utf-8") == "{broken"
    if os.name == "posix":
        assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600
    assert json.loads(corrupt_path.read_text("utf-8"))["download"] == {"prompt_for_download": False}


def test_restore_default_downloads_sends_cdp_and_detaches(tmp_path, monkeypatch):
    import playwright.async_api as pw

    from chrome_engine import persona as personas
    from chrome_engine import search

    monkeypatch.setattr(engine_mod, "host_os", lambda: "windows")
    monkeypatch.setattr(engine_mod, "linux_userns_sandbox_restricted", lambda: False)
    exe = tmp_path / "chrome.exe"
    exe.write_bytes(b"")

    async def no_search(_ctx):
        pass

    monkeypatch.setattr(search, "initialize_search", no_search)

    def make_env(browser_factory):
        class FakeContext:
            pages = []
            browser = browser_factory()

            def on(self, *_args):
                pass

            async def close(self):
                pass

        class FakePW:
            class chromium:
                @staticmethod
                async def launch_persistent_context(*_args, **_kwargs):
                    return FakeContext()

            async def stop(self):
                pass

        class FakeStarter:
            async def start(self):
                return FakePW()

        monkeypatch.setattr(pw, "async_playwright", lambda: FakeStarter())

    def setup_prof(name: str) -> Path:
        prof = tmp_path / name
        personas.save(prof, personas.generate("windows", seed=11))
        return prof

    # 1. Normal CDP reset sends behavior=default, eventsEnabled=False, and detaches.
    events: list[tuple] = []

    class NormalCDP:
        async def send(self, method, params):
            events.append(("send", method, params))

        async def detach(self):
            events.append(("detach",))

    class NormalBrowser:
        async def new_browser_cdp_session(self):
            return NormalCDP()

    make_env(NormalBrowser)
    eng1 = ChromeEngine(
        setup_prof("p1"),
        platform="windows",
        executable=exe,
        version="148.0.7778.215",
        geoip=False,
        stealth_js=False,
    )
    asyncio.run(eng1.start())
    assert events == [
        ("send", "Browser.setDownloadBehavior", {"behavior": "default", "eventsEnabled": False}),
        ("detach",),
    ]
    assert eng1.warnings == []
    asyncio.run(eng1.stop())

    # 2. RuntimeError during CDP send warns cleanly and still detaches.
    events.clear()

    class FailingCDP:
        async def send(self, _method, _params):
            raise RuntimeError("cdp failed")

        async def detach(self):
            events.append(("detach",))

    class FailingBrowser:
        async def new_browser_cdp_session(self):
            return FailingCDP()

    make_env(FailingBrowser)
    eng2 = ChromeEngine(
        setup_prof("p2"),
        platform="windows",
        executable=exe,
        version="148.0.7778.215",
        geoip=False,
        stealth_js=False,
    )
    asyncio.run(eng2.start())
    assert events == [("detach",)]
    assert any("Could not restore browser default download behavior" in w for w in eng2.warnings)
    asyncio.run(eng2.stop())

    # 3. CancelledError propagates instead of being swallowed, while still detaching.
    events.clear()

    class CancelledCDP:
        async def send(self, _method, _params):
            raise asyncio.CancelledError()

        async def detach(self):
            events.append(("detach",))

    class CancelledBrowser:
        async def new_browser_cdp_session(self):
            return CancelledCDP()

    make_env(CancelledBrowser)
    eng3 = ChromeEngine(
        setup_prof("p3"),
        platform="windows",
        executable=exe,
        version="148.0.7778.215",
        geoip=False,
        stealth_js=False,
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(eng3.start())
    assert events == [("detach",)]

    # 4. context.browser is None -> skips cleanly with no warnings.
    make_env(lambda: None)
    eng4 = ChromeEngine(
        setup_prof("p4"),
        platform="windows",
        executable=exe,
        version="148.0.7778.215",
        geoip=False,
        stealth_js=False,
    )
    asyncio.run(eng4.start())
    assert eng4.warnings == []
    asyncio.run(eng4.stop())


def test_clamp_default_window_placement(tmp_path):
    from chrome_engine.engine import clamp_default_window_placement

    prefs_path = tmp_path / "Default" / "Preferences"
    prefs_path.parent.mkdir(parents=True)

    # 1. No-op when window_placement is absent.
    prefs_path.write_text(json.dumps({"browser": {}}), encoding="utf-8")
    clamp_default_window_placement(
        tmp_path, 1152, 648, max_screen_width=1920, max_screen_height=1080
    )
    assert json.loads(prefs_path.read_text("utf-8")) == {"browser": {}}

    # 2. Shrinks oversized & maximized placement and clamps inside screen bounds.
    prefs_path.write_text(
        json.dumps(
            {
                "browser": {
                    "window_placement": {
                        "maximized": True,
                        "left": 591,
                        "top": 447,
                        "right": 2099,
                        "bottom": 1233,
                        "work_area_left": 35,
                        "work_area_top": 0,
                        "work_area_right": 2560,
                        "work_area_bottom": 1440,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    clamp_default_window_placement(
        tmp_path, 1152, 648, max_screen_width=1920, max_screen_height=1080, seed=5
    )
    wp = json.loads(prefs_path.read_text("utf-8"))["browser"]["window_placement"]
    assert wp["maximized"] is False
    assert wp["right"] - wp["left"] <= 1152
    assert wp["bottom"] - wp["top"] <= 648
    assert wp["left"] >= 35 and wp["right"] <= 2560
    assert wp["top"] >= 0 and wp["bottom"] <= 1440

    # 3. Preserves already-compact placement without rewriting.
    compact_payload = {
        "browser": {
            "window_placement": {
                "maximized": False,
                "left": 100,
                "top": 80,
                "right": 1060,
                "bottom": 700,
                "work_area_left": 0,
                "work_area_top": 0,
                "work_area_right": 1920,
                "work_area_bottom": 1080,
            }
        }
    }
    prefs_path.write_text(json.dumps(compact_payload), encoding="utf-8")
    mtime_before = prefs_path.stat().st_mtime_ns
    clamp_default_window_placement(
        tmp_path, 1152, 648, max_screen_width=1920, max_screen_height=1080
    )
    assert prefs_path.stat().st_mtime_ns == mtime_before
    assert json.loads(prefs_path.read_text("utf-8")) == compact_payload

    # 4. Nonzero-origin lower monitor (559, 1440)-(2607, 2720) with persona 1512x982:
    # valid compact window is untouched; oversized/maximized clamps inside work_area without 1px axis.
    lower_compact = {
        "browser": {
            "window_placement": {
                "maximized": False,
                "left": 680,
                "top": 1600,
                "right": 1480,
                "bottom": 2100,
                "work_area_left": 559,
                "work_area_top": 1440,
                "work_area_right": 2607,
                "work_area_bottom": 2720,
            }
        }
    }
    prefs_path.write_text(json.dumps(lower_compact), encoding="utf-8")
    mtime_lower = prefs_path.stat().st_mtime_ns
    clamp_default_window_placement(
        tmp_path, 893, 604, max_screen_width=1512, max_screen_height=982, seed=5
    )
    assert prefs_path.stat().st_mtime_ns == mtime_lower
    assert json.loads(prefs_path.read_text("utf-8")) == lower_compact

    lower_oversized = {
        "browser": {
            "window_placement": {
                "maximized": True,
                "left": 559,
                "top": 1440,
                "right": 2559,
                "bottom": 2640,
                "work_area_left": 559,
                "work_area_top": 1440,
                "work_area_right": 2607,
                "work_area_bottom": 2720,
            }
        }
    }
    prefs_path.write_text(json.dumps(lower_oversized), encoding="utf-8")
    clamp_default_window_placement(
        tmp_path, 893, 604, max_screen_width=1512, max_screen_height=982, seed=5
    )
    wp_low = json.loads(prefs_path.read_text("utf-8"))["browser"]["window_placement"]
    assert wp_low["maximized"] is False
    assert (wp_low["right"] - wp_low["left"], wp_low["bottom"] - wp_low["top"]) == (893, 604)
    assert wp_low["left"] >= 559 and wp_low["right"] <= 2607
    assert wp_low["top"] >= 1440 and wp_low["bottom"] <= 2720

    # 5. Right-hand monitor (2560, 0)-(5120, 1440) and left-hand/upper monitor with zero edges.
    right_oversized = {
        "browser": {
            "window_placement": {
                "maximized": True,
                "left": 2560,
                "top": 0,
                "right": 5120,
                "bottom": 1440,
                "work_area_left": 2560,
                "work_area_top": 0,
                "work_area_right": 5120,
                "work_area_bottom": 1440,
            }
        }
    }
    prefs_path.write_text(json.dumps(right_oversized), encoding="utf-8")
    clamp_default_window_placement(
        tmp_path, 893, 604, max_screen_width=1512, max_screen_height=982, seed=5
    )
    wp_right = json.loads(prefs_path.read_text("utf-8"))["browser"]["window_placement"]
    assert (wp_right["right"] - wp_right["left"], wp_right["bottom"] - wp_right["top"]) == (
        893,
        604,
    )
    assert wp_right["left"] >= 2560 and wp_right["right"] <= 5120

    zero_edge_compact = {
        "browser": {
            "window_placement": {
                "maximized": False,
                "left": -900,
                "top": -700,
                "right": -100,
                "bottom": -100,
                "work_area_left": -1920,
                "work_area_top": -1080,
                "work_area_right": 0,
                "work_area_bottom": 0,
            }
        }
    }
    prefs_path.write_text(json.dumps(zero_edge_compact), encoding="utf-8")
    clamp_default_window_placement(
        tmp_path, 893, 604, max_screen_width=1512, max_screen_height=982, seed=5
    )
    assert json.loads(prefs_path.read_text("utf-8")) == zero_edge_compact

    zero_edge_oversized = {
        "browser": {
            "window_placement": {
                "maximized": True,
                "left": -1920,
                "top": -1080,
                "right": 0,
                "bottom": 0,
                "work_area_left": -1920,
                "work_area_top": -1080,
                "work_area_right": 0,
                "work_area_bottom": 0,
            }
        }
    }
    prefs_path.write_text(json.dumps(zero_edge_oversized), encoding="utf-8")
    clamp_default_window_placement(
        tmp_path, 893, 604, max_screen_width=1512, max_screen_height=982, seed=5
    )
    wp_zero = json.loads(prefs_path.read_text("utf-8"))["browser"]["window_placement"]
    assert wp_zero["maximized"] is False
    assert (wp_zero["right"] - wp_zero["left"], wp_zero["bottom"] - wp_zero["top"]) == (893, 604)
    assert wp_zero["left"] >= -1920 and wp_zero["right"] <= 0
    assert wp_zero["top"] >= -1080 and wp_zero["bottom"] <= 0


def test_chrome_engine_subprofile_window_placement_isolation(tmp_path, monkeypatch):
    import playwright.async_api as pw

    from chrome_engine import persona as personas
    from chrome_engine import search
    from chrome_engine.release import active_subprofile_name

    async def no_search(_ctx):
        pass

    monkeypatch.setattr(search, "initialize_search", no_search)

    exe = tmp_path / "chrome"
    exe.write_text("", encoding="utf-8")
    prof = tmp_path / "prof"
    personas.save(prof, personas.generate("windows", seed=11))

    oversized = {
        "browser": {
            "window_placement": {
                "maximized": True,
                "left": 0,
                "top": 0,
                "right": 1600,
                "bottom": 1000,
                "work_area_left": 0,
                "work_area_top": 0,
                "work_area_right": 2560,
                "work_area_bottom": 1440,
            }
        }
    }
    for sub in ("Default", "Profile 1"):
        p = prof / sub / "Preferences"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(oversized), encoding="utf-8")

    monkeypatch.setattr(engine_mod, "host_os", lambda: "windows")
    monkeypatch.setattr(engine_mod, "bundle_sha256", lambda _e: None)

    class FakeContext:
        pages = []

        def on(self, *_a, **_kw):
            pass

        async def close(self):
            pass

    class FakePW:
        class chromium:
            @staticmethod
            async def launch_persistent_context(*_args, **_kwargs):
                return FakeContext()

        async def stop(self):
            pass

    class FakeStarter:
        async def start(self):
            return FakePW()

    monkeypatch.setattr(pw, "async_playwright", lambda: FakeStarter())

    eng = ChromeEngine(
        prof,
        platform="windows",
        executable=exe,
        version="148.0.7778.215",
        extra_args=("--profile-directory=Profile 1",),
        geoip=False,
        stealth_js=False,
    )
    asyncio.run(eng.start())
    asyncio.run(eng.stop())

    default_wp = json.loads((prof / "Default" / "Preferences").read_text("utf-8"))["browser"][
        "window_placement"
    ]
    prof1_wp = json.loads((prof / "Profile 1" / "Preferences").read_text("utf-8"))["browser"][
        "window_placement"
    ]
    assert default_wp == oversized["browser"]["window_placement"]
    assert prof1_wp["maximized"] is False
    assert prof1_wp["right"] - prof1_wp["left"] < 1600
    assert prof1_wp["bottom"] - prof1_wp["top"] < 1000

    # Corrupt Local State fails closed (returns None instead of falling back to Default).
    (prof / "Local State").write_text("{corrupt", encoding="utf-8")
    assert active_subprofile_name(prof) is None


def test_chrome_engine_guest_skips_regular_profile_window_placement(tmp_path, monkeypatch):
    import playwright.async_api as pw

    from chrome_engine import persona as personas
    from chrome_engine import search
    from chrome_engine.release import active_subprofile_name, is_guest_launch

    async def no_search(_ctx):
        pass

    monkeypatch.setattr(search, "initialize_search", no_search)
    monkeypatch.setattr(engine_mod, "host_os", lambda: "windows")
    monkeypatch.setattr(engine_mod, "bundle_sha256", lambda _e: None)

    class FakeContext:
        pages = []

        def on(self, *_a, **_kw):
            pass

        async def close(self):
            pass

    class FakePW:
        class chromium:
            @staticmethod
            async def launch_persistent_context(*_args, **_kwargs):
                return FakeContext()

        async def stop(self):
            pass

    class FakeStarter:
        async def start(self):
            return FakePW()

    monkeypatch.setattr(pw, "async_playwright", lambda: FakeStarter())

    exe = tmp_path / "chrome"
    exe.write_text("", encoding="utf-8")
    prof = tmp_path / "prof"
    personas.save(prof, personas.generate("windows", seed=11))
    (prof / "Local State").write_text(
        json.dumps({"profile": {"last_used": "Profile 1"}}), encoding="utf-8"
    )

    oversized = {
        "browser": {
            "window_placement": {
                "maximized": True,
                "left": 0,
                "top": 0,
                "right": 1600,
                "bottom": 1000,
                "work_area_left": 0,
                "work_area_top": 0,
                "work_area_right": 2560,
                "work_area_bottom": 1440,
            }
        }
    }
    default_pref = prof / "Default" / "Preferences"
    prof1_pref = prof / "Profile 1" / "Preferences"
    for p in (default_pref, prof1_pref):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(oversized), encoding="utf-8")

    # 1. Canonical --guest is accepted; non-canonical/ambiguous Guest spellings fail before profile access.
    for guest_args in (
        ("--guest",),
        ("--guest", "--profile-directory=Profile 1"),
    ):
        assert is_guest_launch(guest_args) is True
        assert active_subprofile_name(prof, guest_args) is None

    def _fail_profile_access():
        raise AssertionError("_before_profile_access must not run on invalid --guest spelling")

    prof1_before = prof1_pref.read_bytes()
    for bad_guest in (
        ("--Guest",),
        ("-guest",),
        ("/Guest",),
        ("--guest=1",),
    ):
        with pytest.raises(ValueError, match="Unsupported '--guest' argument spelling"):
            is_guest_launch(bad_guest)
        with pytest.raises(ValueError, match="Unsupported '--guest' argument spelling"):
            active_subprofile_name(prof, bad_guest)
        with pytest.raises(ValueError, match="Unsupported '--guest' argument spelling"):
            build_args(personas.generate("windows", seed=11), extra_args=bad_guest)

        eng_bad = ChromeEngine(
            prof,
            platform="windows",
            executable=exe,
            version="148.0.7778.215",
            extra_args=bad_guest,
            geoip=False,
            stealth_js=False,
        )
        eng_bad._before_profile_access = _fail_profile_access
        with pytest.raises(EngineError, match="Unsupported '--guest' argument spelling"):
            asyncio.run(eng_bad.start())
        assert prof1_pref.read_bytes() == prof1_before

    # 2. --guest + valid oversized Profile 1/Preferences leaves Profile 1 byte-for-byte untouched.
    prof1_before = prof1_pref.read_bytes()
    eng_guest = ChromeEngine(
        prof,
        platform="windows",
        executable=exe,
        version="148.0.7778.215",
        extra_args=("--guest",),
        geoip=False,
        stealth_js=False,
    )
    asyncio.run(eng_guest.start())
    asyncio.run(eng_guest.stop())
    assert prof1_pref.read_bytes() == prof1_before

    # 3. --guest + corrupt Profile 1/Preferences ("{") launches cleanly without EngineError.
    prof1_pref.write_text("{", encoding="utf-8")
    eng_corrupt_guest = ChromeEngine(
        prof,
        platform="windows",
        executable=exe,
        version="148.0.7778.215",
        extra_args=("--guest",),
        geoip=False,
        stealth_js=False,
    )
    asyncio.run(eng_corrupt_guest.start())
    asyncio.run(eng_corrupt_guest.stop())
    assert prof1_pref.read_text("utf-8") == "{"

    # 4. Without --guest, last_used="Profile 1" clamps Profile 1 while preserving Default.
    prof1_pref.write_text(json.dumps(oversized), encoding="utf-8")
    default_before = default_pref.read_bytes()
    eng_normal = ChromeEngine(
        prof,
        platform="windows",
        executable=exe,
        version="148.0.7778.215",
        geoip=False,
        stealth_js=False,
    )
    asyncio.run(eng_normal.start())
    asyncio.run(eng_normal.stop())
    assert default_pref.read_bytes() == default_before
    prof1_wp = json.loads(prof1_pref.read_text("utf-8"))["browser"]["window_placement"]
    assert prof1_wp["maximized"] is False
    assert prof1_wp["right"] - prof1_wp["left"] < 1600
    assert prof1_wp["bottom"] - prof1_wp["top"] < 1000


def test_default_sandbox_matrix_and_env_override(tmp_path, monkeypatch):
    monkeypatch.delenv("RONCPROFILE_CHROME_SANDBOX", raising=False)
    monkeypatch.delenv("FOXPROFILE_CHROME_SANDBOX", raising=False)

    # macOS and Windows stay sandboxed by default regardless of Linux sysctl files.
    for platform_name in ("darwin", "win32"):
        monkeypatch.setattr(engine_mod.sys, "platform", platform_name)
        assert engine_mod.linux_userns_sandbox_restricted() is False
        assert engine_mod.default_sandbox() is True

    # Linux cases
    monkeypatch.setattr(engine_mod.sys, "platform", "linux")
    monkeypatch.setattr(engine_mod.os, "geteuid", lambda: 1000, raising=False)

    apparmor_path = tmp_path / "apparmor_restrict_unprivileged_userns"
    unpriv_path = tmp_path / "unprivileged_userns_clone"
    monkeypatch.setattr(engine_mod, "_LINUX_APPARMOR_USERNS_PATH", apparmor_path)
    monkeypatch.setattr(engine_mod, "_LINUX_UNPRIV_USERNS_PATH", unpriv_path)

    # Unrestricted / missing sysctl files -> sandbox enabled.
    assert engine_mod.linux_userns_sandbox_restricted() is False
    assert engine_mod.default_sandbox() is True

    # Unrestricted explicit values -> sandbox enabled.
    apparmor_path.write_text("0\n", encoding="ascii")
    unpriv_path.write_text("1\n", encoding="ascii")
    assert engine_mod.linux_userns_sandbox_restricted() is False
    assert engine_mod.default_sandbox() is True
    assert ChromeEngine(tmp_path / "p_ok").warnings == []

    # Ubuntu 24.04 AppArmor restriction -> disabled automatically + warning on sandbox=None.
    apparmor_path.write_text("1\n", encoding="ascii")
    assert engine_mod.linux_userns_sandbox_restricted() is True
    assert engine_mod.default_sandbox() is False
    eng_auto = ChromeEngine(tmp_path / "p_apparmor")
    assert eng_auto.sandbox is False
    assert any("user namespace" in w.lower() or "apparmor" in w.lower() for w in eng_auto.warnings)

    # Explicit sandbox=False or sandbox=True suppresses the auto-disable warning.
    assert ChromeEngine(tmp_path / "p_off", sandbox=False).warnings == []
    assert ChromeEngine(tmp_path / "p_on", sandbox=True).warnings == []

    # Debian/Ubuntu unprivileged_userns_clone=0 -> disabled automatically + warning.
    apparmor_path.write_text("0\n", encoding="ascii")
    unpriv_path.write_text("0\n", encoding="ascii")
    assert engine_mod.linux_userns_sandbox_restricted() is True
    assert engine_mod.default_sandbox() is False
    eng_clone = ChromeEngine(tmp_path / "p_clone")
    assert eng_clone.sandbox is False
    assert any("user namespace" in w.lower() or "apparmor" in w.lower() for w in eng_clone.warnings)

    # Linux root -> disabled without the userns warning.
    monkeypatch.setattr(engine_mod.os, "geteuid", lambda: 0, raising=False)
    assert engine_mod.default_sandbox() is False
    assert ChromeEngine(tmp_path / "p_root").warnings == []

    # Explicit env override wins over platform/root/sysctl heuristics.
    monkeypatch.setattr(engine_mod.os, "geteuid", lambda: 1000, raising=False)
    for falsy in ("0", "false", "NO", " Off "):
        monkeypatch.setenv("FOXPROFILE_CHROME_SANDBOX", falsy)
        apparmor_path.write_text("0\n", encoding="ascii")
        unpriv_path.write_text("1\n", encoding="ascii")
        assert engine_mod.default_sandbox() is False
        assert ChromeEngine(tmp_path / "p_env_off").warnings == []
    for truthy in ("1", "true", "YES", " On "):
        monkeypatch.setenv("FOXPROFILE_CHROME_SANDBOX", truthy)
        apparmor_path.write_text("1\n", encoding="ascii")
        assert engine_mod.default_sandbox() is True
        assert ChromeEngine(tmp_path / "p_env_on").warnings == []
    monkeypatch.setenv("FOXPROFILE_CHROME_SANDBOX", "maybe")
    # Unrecognized env value falls through to the Linux sysctl heuristic.
    assert engine_mod.default_sandbox() is False
    apparmor_path.write_text("0\n", encoding="ascii")
    assert engine_mod.default_sandbox() is True

    # Env override also applies on non-Linux hosts.
    monkeypatch.setattr(engine_mod.sys, "platform", "darwin")
    monkeypatch.setenv("FOXPROFILE_CHROME_SANDBOX", "0")
    assert engine_mod.default_sandbox() is False
    monkeypatch.setenv("FOXPROFILE_CHROME_SANDBOX", "1")
    assert engine_mod.default_sandbox() is True


def _make_fake_playwright(captured: list[dict], *, error: BaseException | None = None):
    class FakeContext:
        pages = []

        def on(self, *_a, **_kw):
            pass

        async def close(self):
            pass

    class FakePW:
        class chromium:
            @staticmethod
            async def launch_persistent_context(*_args, **kwargs):
                captured.append(kwargs)
                if error is not None:
                    raise error
                return FakeContext()

        async def stop(self):
            pass

    class FakeStarter:
        async def start(self):
            return FakePW()

    return FakeStarter


def test_sandbox_controls_no_sandbox_ignore_default_args(tmp_path, monkeypatch):
    import playwright.async_api as pw

    from chrome_engine import persona as personas
    from chrome_engine import search

    async def no_search(_ctx):
        pass

    monkeypatch.setattr(search, "initialize_search", no_search)
    monkeypatch.setattr(engine_mod, "host_os", lambda: "linux")
    monkeypatch.setattr(engine_mod.sys, "platform", "linux")
    monkeypatch.setattr(engine_mod, "bundle_sha256", lambda _e: None)

    exe = tmp_path / "chrome"
    exe.write_bytes(b"")

    # sandbox=True keeps --no-sandbox in ignore_default_args and passes chromium_sandbox=True.
    prof_on = tmp_path / "prof_on"
    personas.save(prof_on, personas.generate("linux", seed=21))
    captured_on: list[dict] = []
    monkeypatch.setattr(pw, "async_playwright", lambda: _make_fake_playwright(captured_on)())
    eng_on = ChromeEngine(
        prof_on,
        platform="linux",
        executable=exe,
        version="148.0.7778.215",
        sandbox=True,
        geoip=False,
        stealth_js=False,
    )
    assert "--no-sandbox" in eng_on._ignored_default_args()
    asyncio.run(eng_on.start())
    asyncio.run(eng_on.stop())
    assert len(captured_on) == 1
    assert captured_on[0]["chromium_sandbox"] is True
    assert "--no-sandbox" in captured_on[0]["ignore_default_args"]

    # sandbox=False omits --no-sandbox so Playwright/caller --no-sandbox passes through.
    prof_off = tmp_path / "prof_off"
    personas.save(prof_off, personas.generate("linux", seed=22))
    captured_off: list[dict] = []
    monkeypatch.setattr(pw, "async_playwright", lambda: _make_fake_playwright(captured_off)())
    eng_off = ChromeEngine(
        prof_off,
        platform="linux",
        executable=exe,
        version="148.0.7778.215",
        sandbox=False,
        extra_args=("--no-sandbox",),
        geoip=False,
        stealth_js=False,
    )
    assert "--no-sandbox" not in eng_off._ignored_default_args()
    asyncio.run(eng_off.start())
    asyncio.run(eng_off.stop())
    assert len(captured_off) == 1
    assert captured_off[0]["chromium_sandbox"] is False
    assert "--no-sandbox" not in captured_off[0]["ignore_default_args"]
    assert "--no-sandbox" in captured_off[0]["args"]


def test_linux_sandbox_crash_raises_actionable_apparmor_error(tmp_path, monkeypatch):
    import playwright.async_api as pw

    from chrome_engine import persona as personas

    monkeypatch.setattr(engine_mod, "host_os", lambda: "linux")
    monkeypatch.setattr(engine_mod.sys, "platform", "linux")
    monkeypatch.setattr(engine_mod, "bundle_sha256", lambda _e: None)

    apparmor_path = tmp_path / "apparmor_restrict_unprivileged_userns"
    unpriv_path = tmp_path / "unprivileged_userns_clone"
    monkeypatch.setattr(engine_mod, "_LINUX_APPARMOR_USERNS_PATH", apparmor_path)
    monkeypatch.setattr(engine_mod, "_LINUX_UNPRIV_USERNS_PATH", unpriv_path)

    exe = tmp_path / "chrome"
    exe.write_bytes(b"")
    prof = tmp_path / "prof_crash"
    personas.save(prof, personas.generate("linux", seed=23))

    # Explicit sandbox marker error with both sysctls unrestricted gives generic guidance.
    captured: list[dict] = []
    monkeypatch.setattr(
        pw,
        "async_playwright",
        lambda: _make_fake_playwright(
            captured,
            error=RuntimeError("Browser closed: Chromium sandboxing failed!"),
        )(),
    )
    eng = ChromeEngine(
        prof,
        platform="linux",
        executable=exe,
        version="148.0.7778.215",
        sandbox=True,
        geoip=False,
        stealth_js=False,
    )
    with pytest.raises(EngineError) as exc_info:
        asyncio.run(eng.start())
    msg = str(exc_info.value)
    assert "Linux sandbox error" in msg
    assert "RONCPROFILE_CHROME_SANDBOX=0" in msg
    assert "apparmor_restrict_unprivileged_userns=1" not in msg

    # unprivileged_userns_clone=0 reports that exact sysctl reason.
    apparmor_path.write_text("0\n", encoding="ascii")
    unpriv_path.write_text("0\n", encoding="ascii")
    eng_clone = ChromeEngine(
        prof,
        platform="linux",
        executable=exe,
        version="148.0.7778.215",
        sandbox=True,
        geoip=False,
        stealth_js=False,
    )
    with pytest.raises(EngineError) as exc_clone_info:
        asyncio.run(eng_clone.start())
    clone_msg = str(exc_clone_info.value)
    assert "kernel.unprivileged_userns_clone=0" in clone_msg
    assert "apparmor_restrict_unprivileged_userns=1" not in clone_msg
    assert "RONCPROFILE_CHROME_SANDBOX=0" in clone_msg

    # Classifier requires a sandbox-specific marker rather than host sysctl alone.
    apparmor_path.write_text("1\n", encoding="ascii")
    unpriv_path.write_text("1\n", encoding="ascii")
    assert (
        engine_mod._is_linux_sandbox_crash(RuntimeError("FATAL: Out of memory. signal=SIGABRT"))
        is False
    )
    assert (
        engine_mod._is_linux_sandbox_crash(
            RuntimeError("zygote_host_impl_linux.cc:128 No usable sandbox!")
        )
        is True
    )

    # Unrelated SIGABRT preserves the original error first and adds only a conditional hint.
    from chrome_engine import runner as chrome_runner

    oom_err = "FATAL: Out of memory. signal=SIGABRT"
    monkeypatch.setattr(
        pw,
        "async_playwright",
        lambda: _make_fake_playwright(captured, error=RuntimeError(oom_err))(),
    )
    eng_oom = ChromeEngine(
        prof,
        platform="linux",
        executable=exe,
        version="148.0.7778.215",
        sandbox=True,
        geoip=False,
        stealth_js=False,
    )
    with pytest.raises(EngineError) as exc_oom_info:
        asyncio.run(eng_oom.start())
    oom_msg = str(exc_oom_info.value)
    assert oom_msg.startswith(oom_err)
    assert "failed to start because Linux restricts" not in oom_msg
    assert "if this abort is sandbox-related" in oom_msg
    assert "kernel.apparmor_restrict_unprivileged_userns=1" in oom_msg
    assert "RONCPROFILE_CHROME_SANDBOX=0" in oom_msg
    assert oom_err in chrome_runner._compact(exc_oom_info.value, 220)

    # Ambiguous SIGABRT preserves original error first and includes conditional AppArmor hint.
    ambig_err = "Target page, context or browser has been closed (signal=SIGABRT)"
    monkeypatch.setattr(
        pw,
        "async_playwright",
        lambda: _make_fake_playwright(captured, error=RuntimeError(ambig_err))(),
    )
    eng_sigabrt = ChromeEngine(
        prof,
        platform="linux",
        executable=exe,
        version="148.0.7778.215",
        sandbox=True,
        geoip=False,
        stealth_js=False,
    )
    with pytest.raises(EngineError) as exc_sigabrt_info:
        asyncio.run(eng_sigabrt.start())
    sigabrt_msg = str(exc_sigabrt_info.value)
    assert sigabrt_msg.startswith(ambig_err)
    assert "if this abort is sandbox-related" in sigabrt_msg
    assert "kernel.apparmor_restrict_unprivileged_userns=1" in sigabrt_msg
    assert "RONCPROFILE_CHROME_SANDBOX=0" in sigabrt_msg
    assert "AppArmor" in sigabrt_msg and "userns" in sigabrt_msg

    # SIGABRT without userns restriction is left as the original error.
    apparmor_path.write_text("0\n", encoding="ascii")
    unpriv_path.write_text("1\n", encoding="ascii")
    eng_plain = ChromeEngine(
        prof,
        platform="linux",
        executable=exe,
        version="148.0.7778.215",
        sandbox=True,
        geoip=False,
        stealth_js=False,
    )
    with pytest.raises(RuntimeError, match="SIGABRT"):
        asyncio.run(eng_plain.start())

    # Non-sandboxed launch does not rewrite errors into AppArmor sandbox guidance.
    apparmor_path.write_text("1\n", encoding="ascii")
    monkeypatch.setattr(
        pw,
        "async_playwright",
        lambda: _make_fake_playwright(
            captured,
            error=RuntimeError("Chromium sandboxing failed!"),
        )(),
    )
    eng_unsandboxed = ChromeEngine(
        prof,
        platform="linux",
        executable=exe,
        version="148.0.7778.215",
        sandbox=False,
        geoip=False,
        stealth_js=False,
    )
    with pytest.raises(RuntimeError, match="Chromium sandboxing failed"):
        asyncio.run(eng_unsandboxed.start())

    # Non-Linux hosts do not rewrite errors into Linux AppArmor guidance.
    monkeypatch.setattr(engine_mod.sys, "platform", "win32")
    monkeypatch.setattr(engine_mod, "host_os", lambda: "windows")
    prof_win = tmp_path / "prof_win"
    personas.save(prof_win, personas.generate("windows", seed=24))
    eng_win = ChromeEngine(
        prof_win,
        platform="windows",
        executable=exe,
        version="148.0.7778.215",
        sandbox=True,
        geoip=False,
        stealth_js=False,
    )
    with pytest.raises(RuntimeError, match="Chromium sandboxing failed"):
        asyncio.run(eng_win.start())
