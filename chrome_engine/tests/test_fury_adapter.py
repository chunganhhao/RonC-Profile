"""Unit tests for chrome_engine.fury and ChromeEngine Fury 158 adapter integration."""

from __future__ import annotations

import asyncio
import json
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from chrome_engine import engine as engine_mod
from chrome_engine import fury as fury_mod
from chrome_engine import runner as chrome_runner
from chrome_engine.engine import ChromeEngine, EngineError
from chrome_engine.geo import ExitGeo
from chrome_engine.native_bundle import bundle_sha256
from chrome_engine.persona import Persona
from chrome_engine.release import FURY_158_VERSION, Asset, Release
from src.services.browser import cores
from src.services.browser.fingerprint import _selected_chrome_supports_026


def _make_fake_fury_app(root: Path, binary_bytes: bytes = b"FAKE-FURY-MACH") -> tuple[Path, str]:
    app = root / "Fury.app"
    macos_dir = app / "Contents" / "MacOS"
    framework_bin = (
        app
        / "Contents"
        / "Frameworks"
        / "Fury Framework.framework"
        / "Versions"
        / FURY_158_VERSION
        / "Fury Framework"
    )
    macos_dir.mkdir(parents=True)
    framework_bin.parent.mkdir(parents=True)
    exe = macos_dir / "Fury"
    exe.write_bytes(binary_bytes)
    exe.chmod(0o755)
    framework_bin.write_bytes(b"FAKE-FRAMEWORK")
    return exe, bundle_sha256(app)


def test_build_fury_config_enforces_w3c_memory_and_macos_coherence():
    mac = Persona(
        seed=301,
        platform="macos",
        platform_version="15.6.1",
        brand="Chrome",
        hardware_concurrency=10,
        timezone="America/New_York",
        locale="de-DE",
        device_model="MacBook Pro 14 (M4)",
        screen_width=1512,
        screen_height=982,
        avail_top=38,
        avail_height=880,
        device_scale_factor=2.0,
        color_depth=30,
        color_gamut="p3",
        is_internal_display=True,
        color_scheme="dark",
    )
    geo = ExitGeo(
        ip="198.51.100.1",
        country="US",
        timezone="America/New_York",
        locale="en-US",
        latitude=40.7128,
        longitude=-74.006,
    )
    cfg = fury_mod.build_fury_config(mac, webrtc_policy=engine_mod.WEBRTC_POLICY_PROXY, geo=geo)

    assert cfg["schema_version"] == 1
    assert cfg["navigator"]["deviceMemory"] == 8
    assert cfg["navigator"]["hardwareConcurrency"] == 10
    assert cfg["navigator"]["platform"] == "MacIntel"
    assert cfg["navigator"]["languages"] == ["de-DE", "de", "en-US", "en"]
    assert "Chrome/158.0.0.0" in cfg["navigator"]["userAgent"]
    assert "Edg/" not in cfg["navigator"]["userAgent"]
    assert cfg["clientHints"]["platform"] == "macOS"
    assert cfg["clientHints"]["platformVersion"] == "15.6.1"
    assert cfg["clientHints"]["fullVersion"] == FURY_158_VERSION
    assert cfg["screen"]["width"] == 1512
    assert cfg["screen"]["height"] == 982
    assert cfg["screen"]["availHeight"] == 880
    assert cfg["screen"]["availTop"] == 38
    assert cfg["screen"]["colorDepth"] == 30
    assert cfg["gpu"]["webgpu"]["vendor"] == "apple"
    assert cfg["gpu"]["webgpu"]["architecture"] == "metal-3"
    assert "Apple " in cfg["gpu"]["webglParams"]["UNMASKED_RENDERER_WEBGL"]
    assert cfg["webrtc"] == {"ipHandlingPolicy": engine_mod.WEBRTC_POLICY_PROXY}
    assert cfg["locale"] == {"timezone": "America/New_York", "locale": "de-DE"}
    assert cfg["geolocation"] == {"latitude": 40.7128, "longitude": -74.006, "accuracy": 50.0}
    assert cfg["automation"] == {"hideTraces": True}


def test_build_fury_config_rejects_non_macos_or_bad_webrtc_and_handles_edge_fallback():
    linux = Persona(seed=3, platform="linux", platform_version="6.8.0", hardware_concurrency=8)
    with pytest.raises(ValueError, match="macos and windows personas only"):
        fury_mod.build_fury_config(linux, webrtc_policy=engine_mod.WEBRTC_POLICY_PROXY)

    win = Persona(seed=3, platform="windows", platform_version="15.0.0", hardware_concurrency=8)
    win_cfg = fury_mod.build_fury_config(win, webrtc_policy=engine_mod.WEBRTC_POLICY_PROXY)
    assert win_cfg["navigator"]["platform"] == "Win32"
    assert win_cfg["clientHints"]["platform"] == "Windows"

    edge_legacy = Persona(
        seed=3, platform="macos", platform_version="15.6.1", brand="Edge", hardware_concurrency=8
    )
    with pytest.raises(ValueError, match="Unsupported Fury WebRTC policy"):
        fury_mod.build_fury_config(edge_legacy, webrtc_policy="default")

    cfg = fury_mod.build_fury_config(edge_legacy, webrtc_policy=engine_mod.WEBRTC_POLICY_DIRECT)
    assert "Edg/158.0.0.0" in cfg["navigator"]["userAgent"]
    assert any(b.startswith("Microsoft Edge/") for b in cfg["clientHints"]["brands"])
    assert cfg["screen"]["width"] > 0 and cfg["screen"]["height"] > 0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file mode bits")
def test_prepare_fury_launch_uses_private_perms_instant_unlink_and_no_env_vars(tmp_path):
    exe, _ = _make_fake_fury_app(tmp_path)
    wrapper = fury_mod.prepare_fury_launch(exe, {"schema_version": 1, "secret": "ok"})
    try:
        assert stat.S_IMODE(wrapper.launch_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(wrapper.config_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(wrapper.script_path.stat().st_mode) == 0o700
        script = wrapper.script_path.read_text(encoding="utf-8")
        assert "exec 5<" in script
        assert "rm -f " in script and str(wrapper.config_path) in script
        assert "--fury-fp-fd=5" in script
        assert "FURY_CONFIG_PATH" not in script
        assert json.loads(wrapper.config_path.read_text(encoding="utf-8"))["schema_version"] == 1
    finally:
        wrapper.cleanup()
    assert not wrapper.launch_dir.exists()


def test_tampered_fury_bundle_fails_closed(tmp_path, monkeypatch):
    exe, digest = _make_fake_fury_app(tmp_path)
    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(fury_mod, "host_platform", lambda: "macos")
    monkeypatch.setattr("chrome_engine.release.host_platform", lambda: "macos")
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({"0" * 64}))
    profile = tmp_path / "prof"
    eng = ChromeEngine(
        profile, platform="macos", version=FURY_158_VERSION, executable=exe, geoip=False
    )
    with pytest.raises(EngineError, match="Bundle digest mismatch"):
        asyncio.run(eng.start())

    # Even with a valid Fury digest, an explicit non-Fury 148 launch must reject Fury.app,
    # and an unbound default (Fury 158) launch must reject non-Fury Chromium.app.
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({digest}))
    eng_148 = ChromeEngine(
        profile, platform="macos", version="148.0.7778.215", executable=exe, geoip=False
    )
    with pytest.raises(EngineError, match="does not match non-Fury release"):
        asyncio.run(eng_148.start())

    non_fury = tmp_path / "Chromium.app" / "Contents" / "MacOS" / "Chromium"
    non_fury.parent.mkdir(parents=True)
    non_fury.write_bytes(b"INERT-NON-FURY")
    eng_default = ChromeEngine(profile, platform="macos", executable=non_fury, geoip=False)
    with pytest.raises(EngineError, match="does not match Fury.app/Contents/MacOS/Fury"):
        asyncio.run(eng_default.start())


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Covers the POSIX wrapper-script launch; Windows launches Fury over CDP",
)
def test_chrome_engine_fury_start_defense_in_depth_and_cleanup(tmp_path, monkeypatch):
    exe, digest = _make_fake_fury_app(tmp_path)
    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(fury_mod, "host_platform", lambda: "macos")
    monkeypatch.setattr("chrome_engine.release.host_platform", lambda: "macos")
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({digest}))
    fake_rel = Release(
        FURY_158_VERSION,
        {
            "macos": Asset(
                url="https://example.invalid/fury.tar.xz",
                sha256="0" * 64,
                size=10,
                kind="tar.xz",
                executable="Fury.app/Contents/MacOS/Fury",
                bundle_sha256=digest,
            )
        },
    )
    monkeypatch.setattr(engine_mod, "get_release", lambda _v=None: fake_rel)
    assert _selected_chrome_supports_026(executable=exe) is True

    calls: list[dict] = []
    seen_wrapper_dirs: list[Path] = []
    init_scripts: list[str] = []

    class FakeContext:
        def __init__(self):
            self.pages = []
            self.browser = SimpleNamespace()

        async def add_init_script(self, script):
            init_scripts.append(script)

        async def new_page(self):
            return SimpleNamespace(url="about:blank", on=lambda *_: None, is_closed=lambda: False)

        def on(self, *_args):
            return None

        async def close(self):
            return None

    class FakeChromium:
        def __init__(self, fail_with=None):
            self.fail_with = fail_with

        async def launch_persistent_context(self, user_data_dir, **kwargs):
            calls.append({"user_data_dir": user_data_dir, **kwargs})
            wrapper_script = Path(kwargs["executable_path"])
            seen_wrapper_dirs.append(wrapper_script.parent)
            assert wrapper_script.is_file()
            cfg = json.loads((wrapper_script.parent / "config.json").read_text(encoding="utf-8"))
            assert cfg["webrtc"] == {"ipHandlingPolicy": engine_mod.WEBRTC_POLICY_PROXY}
            assert cfg["navigator"]["deviceMemory"] == 8
            if self.fail_with is not None:
                raise self.fail_with
            return FakeContext()

    def make_pw(fail_with=None):
        class FakePW:
            def __init__(self):
                self.chromium = FakeChromium(fail_with=fail_with)

            async def start(self):
                return self

            async def stop(self):
                return None

        return lambda: FakePW()

    import playwright.async_api as pw_api

    monkeypatch.setattr(pw_api, "async_playwright", make_pw())

    prof = tmp_path / "prof-ok"
    (prof / "Default").mkdir(parents=True)
    # Seed initial Web Data + Preferences with permissive WebRTC to verify overwrite.
    (prof / "Default" / "Web Data").write_bytes(b"sqlite")
    (prof / "Default" / "Preferences").write_text(
        json.dumps({"webrtc": {"ip_handling_policy": "default"}}), encoding="utf-8"
    )
    persona = Persona(seed=5, platform="macos", platform_version="15.6.1", locale="de-DE")
    eng = ChromeEngine(
        prof,
        platform="macos",
        persona=persona,
        version=FURY_158_VERSION,
        executable=exe,
        geoip=False,
        block_webrtc=True,
    )
    asyncio.run(eng.start())
    try:
        assert eng._fury_launch is None
        assert not seen_wrapper_dirs[-1].exists()
        assert eng._cdp_locale_override is None
        assert init_scripts == []
        assert calls[0]["color_scheme"] == "null"
        assert not any(a.startswith("--fingerprint") for a in eng.args)
        assert "--lang=de-DE" in eng.args
        prefs = json.loads((prof / "Default" / "Preferences").read_text(encoding="utf-8"))
        assert prefs["webrtc"]["ip_handling_policy"] == engine_mod.WEBRTC_POLICY_PROXY
    finally:
        asyncio.run(eng.stop())

    # Failure + CancelledError both remove the private wrapper directory immediately.
    for exc in (RuntimeError("boom"), asyncio.CancelledError()):
        monkeypatch.setattr(pw_api, "async_playwright", make_pw(fail_with=exc))
        prof_fail = tmp_path / f"prof-{type(exc).__name__}"
        (prof_fail / "Default").mkdir(parents=True)
        (prof_fail / "Default" / "Web Data").write_bytes(b"sqlite")
        eng_fail = ChromeEngine(
            prof_fail,
            platform="macos",
            persona=persona,
            version=FURY_158_VERSION,
            executable=exe,
            geoip=False,
            block_webrtc=True,
        )
        with pytest.raises(type(exc)):
            asyncio.run(eng_fail.start())
        assert eng_fail._fury_launch is None
        assert not seen_wrapper_dirs[-1].exists()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Covers the POSIX wrapper-script launch; Windows launches Fury over CDP",
)
def test_fury_launch_color_scheme_matches_persona_and_preserves_legacy_null(tmp_path, monkeypatch):
    fury_exe, digest = _make_fake_fury_app(tmp_path)
    legacy_exe = tmp_path / "Chromium.app" / "Contents" / "MacOS" / "Chromium"
    legacy_exe.parent.mkdir(parents=True)
    legacy_exe.write_bytes(b"FAKE-148")
    legacy_exe.chmod(0o755)

    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(fury_mod, "host_platform", lambda: "macos")
    monkeypatch.setattr("chrome_engine.release.host_platform", lambda: "macos")
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({digest}))

    fury_rel = Release(
        FURY_158_VERSION,
        {
            "macos": Asset(
                url="https://example.invalid/fury.tar.xz",
                sha256="0" * 64,
                size=10,
                kind="tar.xz",
                executable="Fury.app/Contents/MacOS/Fury",
                bundle_sha256=digest,
            )
        },
    )
    legacy_rel = Release(
        "148.0.7778.215",
        {
            "macos": Asset(
                url="https://example.invalid/148.dmg",
                sha256="0" * 64,
                size=10,
                kind="dmg",
                executable="Chromium.app/Contents/MacOS/Chromium",
            )
        },
    )
    monkeypatch.setattr(
        engine_mod,
        "get_release",
        lambda v=None: legacy_rel if v == "148.0.7778.215" else fury_rel,
    )

    calls: list[dict] = []

    class FakeContext:
        pages: list = []

        async def add_init_script(self, _script):
            return None

        def on(self, *_args):
            return None

        async def close(self):
            return None

    class FakePW:
        def __init__(self):
            self.chromium = SimpleNamespace(launch_persistent_context=self._launch)

        async def _launch(self, user_data_dir, **kwargs):
            calls.append({"user_data_dir": user_data_dir, **kwargs})
            return FakeContext()

        async def start(self):
            return self

        async def stop(self):
            return None

    import playwright.async_api as pw_api

    monkeypatch.setattr(pw_api, "async_playwright", lambda: FakePW())

    cases = [
        ("fury-light", FURY_158_VERSION, fury_exe, "light", "light"),
        ("fury-dark", FURY_158_VERSION, fury_exe, "dark", "dark"),
        ("fury-unset", FURY_158_VERSION, fury_exe, None, "null"),
        ("legacy-dark", "148.0.7778.215", legacy_exe, "dark", "null"),
    ]
    for name, version, exe, scheme, expected in cases:
        calls.clear()
        prof = tmp_path / name
        (prof / "Default").mkdir(parents=True)
        (prof / "Default" / "Web Data").write_bytes(b"sqlite")
        p = Persona(
            seed=15,
            platform="macos",
            platform_version="15.6.1",
            locale="en-US",
            color_scheme=scheme,
        )
        eng = ChromeEngine(
            prof,
            platform="macos",
            persona=p,
            version=version,
            executable=exe,
            geoip=False,
            allow_unsupported=(version != FURY_158_VERSION),
        )
        asyncio.run(eng.start())
        try:
            assert calls[0]["color_scheme"] == expected
        finally:
            asyncio.run(eng.stop())


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_p1_1_activation_and_runner_gate_block_unreleased_fury(tmp_path, monkeypatch):
    from src.api import app, auth
    from src.core import config
    from src.core.container import Container
    from src.models.profile import Profile
    from src.services.browser.launcher import BrowserLauncher
    from src.services.profile import manager
    from src.ui.dialogs import cores as cores_dialog

    exe, digest = _make_fake_fury_app(tmp_path)
    fury_rel = Release(
        FURY_158_VERSION,
        {
            "macos": Asset(
                url="https://example.invalid/fury.tar.xz",
                sha256="0" * 64,
                size=10,
                kind="tar.xz",
                executable="Fury.app/Contents/MacOS/Fury",
                bundle_sha256=digest,
            )
        },
        activation_blocked_reason="Blocked pending WAN/DNS signoff",
    )
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path / "staging"))
    monkeypatch.setenv("FOXPROFILE_CORE_BACKUP_HOME", str(tmp_path / "backups"))
    monkeypatch.setattr(cores, "RELEASES", {FURY_158_VERSION: fury_rel})
    monkeypatch.setattr(cores, "_host_asset", lambda _e, rel: rel.assets["macos"])
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))
    monkeypatch.setattr(
        cores,
        "_camoufox_inventory",
        lambda: {"engine": "camoufox", "selected_version": "old", "installed": True},
    )
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({digest}))

    # Stage tree directly and confirm inventory marks can_stage=True, can_activate=False.
    staged_root = cores.staging_home() / "chrome" / FURY_158_VERSION
    (staged_root / "Fury.app").parent.mkdir(parents=True, exist_ok=True)
    # Reuse fake Fury.app layout inside staged_root.
    staged_exe, staged_digest = _make_fake_fury_app(staged_root)
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({digest, staged_digest}))
    staged_rel = Release(
        FURY_158_VERSION,
        {
            "macos": Asset(
                url="https://example.invalid/fury.tar.xz",
                sha256="0" * 64,
                size=10,
                kind="tar.xz",
                executable="Fury.app/Contents/MacOS/Fury",
                bundle_sha256=staged_digest,
            )
        },
        activation_blocked_reason="Blocked pending WAN/DNS signoff",
    )
    monkeypatch.setattr(cores, "RELEASES", {FURY_158_VERSION: staged_rel})
    monkeypatch.setattr(cores.fetch, "installed_release", lambda rel, home: staged_exe)

    inv = cores.inventory()
    cand = next(c for c in inv["candidates"] if c["version"] == FURY_158_VERSION)
    assert cand["can_stage"] is True
    assert cand["staged"] is True
    assert cand["can_activate"] is False
    assert cand["activation_blocked_reason"] == "Blocked pending WAN/DNS signoff"

    data_dir = tmp_path / "data"
    profiles_file = tmp_path / "profiles.json"
    monkeypatch.setattr(manager, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(manager, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(profiles_file))
    pm = manager.ProfileManager()
    pm.profiles["p-mac"] = Profile("p-mac", os_type="macos", engine="chrome")
    pm.save_profiles(strict=True)
    bl = BrowserLauncher()

    # Central backup_and_apply + HTTP API + bound_executable + normal runner all block Fury before WAN/DNS signoff.
    with pytest.raises(cores.CoreError, match="WAN/DNS signoff"):
        cores.backup_and_apply(
            pm,
            bl,
            "p-mac",
            "chrome",
            FURY_158_VERSION,
            confirm_backup=True,
            confirm_apply=True,
        )

    with pytest.raises(cores.CoreError, match="WAN/DNS signoff"):
        cores.bound_executable("chrome", FURY_158_VERSION)

    monkeypatch.setattr(app, "API_TOKEN", "x" * 32)
    monkeypatch.setattr(auth, "API_TOKEN", "x" * 32)
    container = Container()
    container._instances["pm"] = pm
    container._instances["bl"] = bl
    client = TestClient(app.create_app(container))
    resp = client.post(
        "/api/v1/cores/activate",
        headers={"Authorization": "Bearer " + "x" * 32},
        json={
            "name": "p-mac",
            "engine": "chrome",
            "version": FURY_158_VERSION,
            "confirm_backup": True,
            "confirm_apply": True,
        },
    )
    assert resp.status_code == 409
    assert "WAN/DNS signoff" in resp.json()["detail"]

    # Normal runner rejects pre-existing or ZIP-imported Fury core_version without launching ChromeEngine.
    monkeypatch.setattr(chrome_runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(
        chrome_runner, "_read_profile_extra", lambda _n: {"core_version": FURY_158_VERSION}
    )
    monkeypatch.setattr(
        chrome_runner,
        "ChromeEngine",
        lambda *_a, **_kw: pytest.fail("ChromeEngine must not be constructed when gate blocks"),
    )
    rc = asyncio.run(chrome_runner.run_browser("p-mac", "None", "macos"))
    assert rc == 1

    # Desktop Core Manager dialog keeps Apply disabled even when both confirmations are checked.
    captured = {}

    class FakePage:
        def update(self):
            return None

    monkeypatch.setattr(
        cores_dialog, "show_modal_dialog", lambda _p, dlg, **_kw: captured.setdefault("dlg", dlg)
    )
    monkeypatch.setattr(cores_dialog, "bind_responsive_dialog", lambda *_a, **_kw: None)
    cores_dialog.open_core_manager(FakePage(), pm=pm, bl=bl)
    controls = captured["dlg"].content.content.controls
    choices, _confirm, profiles, backup_cb, apply_cb, apply_btn, result_txt = (
        controls[3],
        controls[4],
        controls[6],
        controls[7],
        controls[8],
        controls[9],
        controls[13],
    )
    choices.value = f"chrome:{FURY_158_VERSION}"
    choices.on_select(None)
    profiles.value = "p-mac"
    profiles.on_select(None)
    backup_cb.value = True
    backup_cb.on_change(None)
    apply_cb.value = True
    apply_cb.on_change(None)
    assert apply_btn.disabled is True
    assert "WAN/DNS signoff" in result_txt.value


def test_p1_2_pinned_release_rejects_wrong_layout_and_unverified_executable(tmp_path, monkeypatch):
    inert = tmp_path / "wrong" / "chrome"
    inert.parent.mkdir(parents=True)
    inert.write_bytes(b"INERT-NOT-EXECUTABLE")

    # Resolver boundary: wrong layout must fail CoreError even when allow_unreleased=True.
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path / "staging"))
    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(fury_mod, "host_platform", lambda: "macos")
    monkeypatch.setattr(cores, "_host_asset", lambda _e, rel: rel.assets["macos"])
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))
    monkeypatch.setattr(cores.fetch, "installed_release", lambda _rel, _home: inert)
    with pytest.raises(cores.CoreError, match="does not match Fury.app"):
        cores.bound_executable("chrome", FURY_158_VERSION, allow_unreleased=True)

    # Engine boundary with explicit executable OR installed_executable must fail before touching profile files.
    for use_installed in (False, True):
        prof = tmp_path / f"prof-bad-{use_installed}"
        if use_installed:
            monkeypatch.setattr(engine_mod.fetch, "installed_executable", lambda _v=None: inert)
            eng = ChromeEngine(prof, platform="macos", version=FURY_158_VERSION, geoip=False)
        else:
            eng = ChromeEngine(
                prof, platform="macos", version=FURY_158_VERSION, executable=inert, geoip=False
            )
        with pytest.raises(EngineError, match="does not match Fury.app"):
            asyncio.run(eng.start())
        assert not (prof / "Default" / "Preferences").exists()
        assert not (prof / "chrome_persona.json").exists()

    # Cross-release substitution (non-Fury 148 paired with a Fury.app executable) must fail.
    from chrome_engine.release import get_release

    fury_stub = tmp_path / "Fury.app" / "Contents" / "MacOS" / "Fury"
    fury_stub.parent.mkdir(parents=True)
    fury_stub.write_bytes(b"INERT-NOT-EXECUTABLE")
    with pytest.raises(ValueError, match="does not match non-Fury release"):
        fury_mod.verify_release_executable(get_release("148.0.7778.215"), fury_stub)
    prof_cross = tmp_path / "prof-cross"
    eng_cross = ChromeEngine(
        prof_cross, platform="macos", version="148.0.7778.215", executable=fury_stub, geoip=False
    )
    with pytest.raises(EngineError, match="does not match non-Fury release"):
        asyncio.run(eng_cross.start())
    assert not (prof_cross / "Default" / "Preferences").exists()


def _make_fake_chromium_148_app(root: Path) -> Path:
    exe = root / "Chromium.app" / "Contents" / "MacOS" / "Chromium"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"FAKE-CHROMIUM-148")
    exe.chmod(0o755)
    return exe


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_p1_2_default_unbound_managed_paths_and_core_manager_reject_mismatched_fury(
    tmp_path, monkeypatch
):
    from chrome_engine.release import FURY_158_VERSION, default_version
    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import cookie_tool
    from src.services.browser.launcher import BrowserLauncher
    from src.services.profile import manager

    monkeypatch.setattr("chrome_engine.release.host_platform", lambda: "macos")
    assert default_version() == FURY_158_VERSION
    fury_exe, digest = _make_fake_fury_app(tmp_path)
    bad_148_exe = _make_fake_chromium_148_app(tmp_path / "mismatched-148")
    fake_fury_rel = Release(
        FURY_158_VERSION,
        {
            "macos": Asset(
                url="https://example.invalid/fury.tar.xz",
                sha256="0" * 64,
                size=10,
                kind="tar.xz",
                executable="Fury.app/Contents/MacOS/Fury",
                bundle_sha256=digest,
            )
        },
    )
    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(fury_mod, "host_platform", lambda: "macos")
    monkeypatch.setattr("chrome_engine.release.host_platform", lambda: "macos")
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({digest}))
    monkeypatch.setitem(
        __import__("chrome_engine.release", fromlist=["RELEASES"]).RELEASES,
        FURY_158_VERSION,
        fake_fury_rel,
    )
    monkeypatch.setitem(cores.RELEASES, FURY_158_VERSION, fake_fury_rel)

    # 1. Unbound ChromeEngine (default Fury 158) rejects non-Fury Chromium.app before profile writes/Playwright.
    monkeypatch.setattr(engine_mod.fetch, "installed_executable", lambda _v=None: bad_148_exe)
    prof_eng = tmp_path / "prof-unbound-engine"
    eng = ChromeEngine(prof_eng, platform="macos", geoip=False)
    with pytest.raises(EngineError, match="does not match Fury.app/Contents/MacOS/Fury"):
        asyncio.run(eng.start())
    assert not (prof_eng / "Default" / "Preferences").exists()
    assert not (prof_eng / "chrome_persona.json").exists()

    # 2. Unbound chrome_engine.runner fails closed on mismatched Chromium.app before data_dir creation,
    # import-journal retirement, or Playwright.
    missing_data_dir = tmp_path / "uncreated-data"
    monkeypatch.setattr(chrome_runner, "DATA_DIR", str(missing_data_dir))
    monkeypatch.setattr(chrome_runner, "_read_profile_extra", lambda _n: {})
    monkeypatch.setattr(chrome_runner.fetch, "installed_executable", lambda _v=None: bad_148_exe)
    monkeypatch.setattr(
        chrome_runner.fetch,
        "install",
        lambda *_a, **_kw: pytest.fail("ensure_installed must not download when executable exists"),
    )
    monkeypatch.setattr(chrome_runner, "require_data_dir_mounted", lambda d: Path(d))
    monkeypatch.setattr(chrome_runner, "require_no_pending_delete", lambda _p: None)
    monkeypatch.setattr(
        "playwright.async_api.async_playwright",
        lambda: pytest.fail("Playwright must not start on mismatched default executable"),
    )
    runner_logs: list[str] = []
    monkeypatch.setattr(chrome_runner, "_say", runner_logs.append)
    rc_missing = asyncio.run(chrome_runner.run_browser("unbound-mac", "None", "macos"))
    assert rc_missing == 1
    assert not missing_data_dir.exists()
    assert any(
        "LAUNCH_FAILED:" in line and "does not match Fury.app/Contents/MacOS/Fury" in line
        for line in runner_logs
    ), runner_logs

    # Real data_dir + real PinnedStorageRoot + real resolved import journal must remain untouched.
    data_dir = tmp_path / "data"
    prof_name = "unbound-mac"
    prof_dir = data_dir / prof_name
    (prof_dir / "Default").mkdir(parents=True)
    profiles_file = tmp_path / "profiles.json"
    monkeypatch.setattr(manager, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(manager, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(chrome_runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(cookie_tool, "require_data_dir_mounted", lambda d: Path(d))
    monkeypatch.setattr(cookie_tool, "require_no_pending_delete", lambda _p: None)

    pm = manager.ProfileManager()
    pm.profiles[prof_name] = Profile(prof_name, os_type="macos", engine="chrome")
    pm.save_profiles(strict=True)

    tx_id = "0123456789abcdef0123456789abcdef"
    raw_store = json.loads(profiles_file.read_text(encoding="utf-8"))
    raw_store[prof_name]["_import_tx"] = tx_id
    profiles_file.write_text(json.dumps(raw_store), encoding="utf-8")
    pm = manager.ProfileManager()
    stage_dir = data_dir / config.STAGING_DIR_NAME
    stage_dir.mkdir(parents=True, exist_ok=True)
    journal_path = stage_dir / f".importing_{tx_id}.json"
    journal_path.write_text(
        json.dumps(
            {
                "ronc_pending_import": 1,
                "tx_id": tx_id,
                "existing_name": None,
                "target_name": prof_name,
                "temp_name": ".import_dummy_slot",
                "prev_ino": None,
                "incoming_ino": prof_dir.lstat().st_ino,
            }
        ),
        encoding="utf-8",
    )

    runner_logs.clear()
    rc = asyncio.run(chrome_runner.run_browser(prof_name, "None", "macos"))
    assert rc == 1
    assert any(
        "LAUNCH_FAILED:" in line and "does not match Fury.app/Contents/MacOS/Fury" in line
        for line in runner_logs
    ), runner_logs
    assert journal_path.is_file(), "runner must verify executable before retiring import journals"
    assert not (prof_dir / "Default" / "Preferences").exists()
    assert not (prof_dir / "chrome_persona.json").exists()

    # 3. Unbound cookie_tool._open / _run forwards FURY_158_VERSION and fails closed before journal cleanup.
    opened = cookie_tool._open(str(prof_dir), "macos", "chrome")
    assert opened._version == FURY_158_VERSION
    monkeypatch.chdir(tmp_path)
    with pytest.raises(EngineError, match="does not match Fury.app/Contents/MacOS/Fury"):
        asyncio.run(cookie_tool._run("export", prof_name, "macos", [], "chrome"))
    assert journal_path.is_file(), "cookie_tool must verify executable before retiring journals"
    assert not (prof_dir / "Default" / "Preferences").exists()

    # Non-vacuity check: the planted journal really IS resolved and gets cleared once reached.
    with config.PinnedStorageRoot(
        data_dir,
        mount_check=lambda d: Path(d),
        identity_fn=config.storage_root_identity,
    ) as pinned:
        pinned.clear_resolved_import_journals((prof_name,), strict=True)
    assert not journal_path.exists()

    # 4. Fury Core Manager bound_executable + backup_and_apply reject non-Fury Chromium.app before backup/save.
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path / "staging"))
    monkeypatch.setenv("FOXPROFILE_CORE_BACKUP_HOME", str(tmp_path / "backups"))
    monkeypatch.setattr(cores, "_host_asset", lambda _e, rel: rel.assets["macos"])
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))
    monkeypatch.setattr(cores.fetch, "installed_release", lambda _rel, _home: bad_148_exe)
    with pytest.raises(cores.CoreError, match="does not match Fury.app/Contents/MacOS/Fury"):
        cores.bound_executable("chrome", FURY_158_VERSION)

    bl = BrowserLauncher()
    with pytest.raises(cores.CoreError, match="does not match Fury.app/Contents/MacOS/Fury"):
        cores.backup_and_apply(
            pm,
            bl,
            prof_name,
            "chrome",
            FURY_158_VERSION,
            confirm_backup=True,
            confirm_apply=True,
        )
    assert pm.profiles[prof_name].core_version is None
    assert not list((tmp_path / "backups").glob("core-*"))

    # 5. Clean staged Fury target + mismatched default recovery-source must STILL fail before backup/receipt.
    staged_fury_exe, staged_digest = _make_fake_fury_app(
        tmp_path / "staging" / "chrome" / FURY_158_VERSION
    )
    assert staged_digest == digest
    monkeypatch.setattr(
        cores.fetch,
        "installed_release",
        lambda rel, _home: staged_fury_exe if rel.version == FURY_158_VERSION else None,
    )
    monkeypatch.setattr(cores.fetch, "installed_executable", lambda _v=None: bad_148_exe)
    store_before = profiles_file.read_bytes()
    with pytest.raises(cores.CoreError, match="does not match Fury.app/Contents/MacOS/Fury"):
        cores.backup_and_apply(
            pm,
            bl,
            prof_name,
            "chrome",
            FURY_158_VERSION,
            confirm_backup=True,
            confirm_apply=True,
        )
    assert pm.profiles[prof_name].core_version is None
    assert profiles_file.read_bytes() == store_before
    assert not list((tmp_path / "backups").glob("core-*"))

    # 6. Positive controls: verified Fury 158 passes resolve_verified_executable & backup_and_apply.
    monkeypatch.setattr(engine_mod.fetch, "installed_executable", lambda _v=None: fury_exe)
    monkeypatch.setattr(cores.fetch, "installed_executable", lambda _v=None: fury_exe)
    resolved_exe, resolved_digest = ChromeEngine(
        prof_dir, platform="macos", geoip=False
    ).resolve_verified_executable()
    assert resolved_exe == fury_exe
    assert resolved_digest == digest
    ok_res = cores.backup_and_apply(
        pm,
        bl,
        prof_name,
        "chrome",
        FURY_158_VERSION,
        confirm_backup=True,
        confirm_apply=True,
    )
    assert ok_res["applied"] is True
    assert pm.profiles[prof_name].core_version == FURY_158_VERSION
    assert Path(ok_res["backup_path"]).is_file()


def test_p1_2_two_selection_changed_marker_leaves_import_journal_untouched(tmp_path, monkeypatch):
    from chrome_engine.release import FURY_158_VERSION
    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import cookie_tool
    from src.services.profile import manager

    bad_148_exe = _make_fake_chromium_148_app(tmp_path / "clean-148")
    fury_exe, digest = _make_fake_fury_app(tmp_path)
    fake_fury_rel = Release(
        FURY_158_VERSION,
        {
            "macos": Asset(
                url="https://example.invalid/fury.tar.xz",
                sha256="0" * 64,
                size=10,
                kind="tar.xz",
                executable="Fury.app/Contents/MacOS/Fury",
                bundle_sha256=digest,
            )
        },
    )
    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(fury_mod, "host_platform", lambda: "macos")
    monkeypatch.setattr("chrome_engine.release.host_platform", lambda: "macos")
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({digest}))
    monkeypatch.setitem(
        __import__("chrome_engine.release", fromlist=["RELEASES"]).RELEASES,
        FURY_158_VERSION,
        fake_fury_rel,
    )

    data_dir = tmp_path / "data"
    prof_name = "two-select-mac"
    prof_dir = data_dir / prof_name
    (prof_dir / "Default").mkdir(parents=True)
    profiles_file = tmp_path / "profiles.json"
    monkeypatch.setattr(manager, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(manager, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(chrome_runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(chrome_runner, "_read_profile_extra", lambda _n: {})
    monkeypatch.setattr(chrome_runner, "require_data_dir_mounted", lambda d: Path(d))
    monkeypatch.setattr(chrome_runner, "require_no_pending_delete", lambda _p: None)
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(cookie_tool, "require_data_dir_mounted", lambda d: Path(d))
    monkeypatch.setattr(cookie_tool, "require_no_pending_delete", lambda _p: None)
    monkeypatch.setattr(
        chrome_runner.fetch,
        "install",
        lambda *_a, **_kw: pytest.fail("ensure_installed must not download"),
    )
    monkeypatch.setattr(
        "playwright.async_api.async_playwright",
        lambda: pytest.fail("Playwright must not start on mismatched default executable"),
    )

    pm = manager.ProfileManager()
    pm.profiles[prof_name] = Profile(prof_name, os_type="macos", engine="chrome")
    pm.save_profiles(strict=True)
    tx_id = "abcdef0123456789abcdef0123456789"
    raw_store = json.loads(profiles_file.read_text(encoding="utf-8"))
    raw_store[prof_name]["_import_tx"] = tx_id
    profiles_file.write_text(json.dumps(raw_store), encoding="utf-8")
    stage_dir = data_dir / config.STAGING_DIR_NAME
    stage_dir.mkdir(parents=True, exist_ok=True)
    journal_path = stage_dir / f".importing_{tx_id}.json"
    journal_path.write_text(
        json.dumps(
            {
                "ronc_pending_import": 1,
                "tx_id": tx_id,
                "existing_name": None,
                "target_name": prof_name,
                "temp_name": ".import_dummy_slot",
                "prev_ino": None,
                "incoming_ino": prof_dir.lstat().st_ino,
            }
        ),
        encoding="utf-8",
    )

    # 1. Runner: first call (ensure_installed) sees verified Fury, second call (_start) sees non-Fury 148.
    # Storage prep / journal retirement must wait until final verification and NOT run on failure.
    seq = iter([fury_exe, bad_148_exe])
    monkeypatch.setattr(
        engine_mod.fetch, "installed_executable", lambda _v=None: next(seq, bad_148_exe)
    )
    runner_logs: list[str] = []
    monkeypatch.setattr(chrome_runner, "_say", runner_logs.append)
    rc = asyncio.run(chrome_runner.run_browser(prof_name, "None", "macos"))
    assert rc == 1
    assert any(
        "LAUNCH_FAILED:" in line and "does not match Fury.app/Contents/MacOS/Fury" in line
        for line in runner_logs
    ), runner_logs
    assert journal_path.is_file(), "two-selection runner mismatch must preserve import journal"
    assert not (prof_dir / "Default" / "Preferences").exists()

    # 2. Cookie tool: single authoritative selection inside _start() sees changed marker -> non-Fury 148,
    # fails closed before retiring the journal.
    selections: list[Path] = []

    def _select_changed(_v=None) -> Path:
        selections.append(bad_148_exe)
        return bad_148_exe

    monkeypatch.setattr(engine_mod.fetch, "installed_executable", _select_changed)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(EngineError, match="does not match Fury.app/Contents/MacOS/Fury"):
        asyncio.run(cookie_tool._run("export", prof_name, "macos", [], "chrome"))
    assert len(selections) == 1
    assert journal_path.is_file(), "cookie_tool must preserve journal on changed selection"

    # 3. Positive control: consistent verified Fury 158 verifies first, THEN retires the resolved journal.
    monkeypatch.setattr(engine_mod.fetch, "installed_executable", lambda _v=None: fury_exe)

    def _stop_after_storage(self):
        assert not journal_path.exists(), "storage prep must run once verification passes"
        raise EngineError("stop-before-playwright")

    monkeypatch.setattr(ChromeEngine, "_resolve_persona", _stop_after_storage)
    with pytest.raises(EngineError, match="stop-before-playwright"):
        asyncio.run(cookie_tool._run("export", prof_name, "macos", [], "chrome"))
    assert not journal_path.exists()


def _make_fake_driver_proc():
    class FakeStdin:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    class FakeProc:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.stdin = FakeStdin()
            self.terminated = False
            self.killed = False
            self.waited = False

        def terminate(self) -> None:
            self.terminated = True

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

        async def wait(self) -> int:
            self.waited = True
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

    return FakeProc()


def _make_silent_transport_cls(created: list, *, cooperative_stop: bool):
    from playwright._impl._transport import Transport

    class SilentTransport(Transport):
        def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
            super().__init__(loop)
            self._stopped = False
            self.stop_called = False
            self.connected = asyncio.Event()
            self._stopped_future: asyncio.Future[None] | None = None
            self._proc = _make_fake_driver_proc()
            created.append(self)

        def request_stop(self) -> None:
            self.stop_called = True
            self._stopped = True
            if cooperative_stop and self._stopped_future and not self._stopped_future.done():
                self._stopped_future.set_result(None)

        def dispose(self) -> None:
            return None

        async def wait_until_stopped(self) -> None:
            assert self._stopped_future is not None
            await self._stopped_future

        async def connect(self) -> None:
            self._stopped_future = asyncio.Future()
            self.connected.set()

        async def run(self) -> None:
            assert self._stopped_future is not None
            await self._stopped_future

        def send(self, message: dict) -> None:
            # Never reply to initialize so PlaywrightContextManager.__aenter__ stalls forever.
            return None

    return SilentTransport


@pytest.mark.parametrize("cooperative_stop", [True, False])
def test_p2_3_stalled_playwright_driver_stops_transport_without_leaking_tasks(
    monkeypatch, cooperative_stop
):
    from playwright.async_api import _context_manager as pw_cm
    from playwright.async_api import async_playwright

    created: list = []
    monkeypatch.setattr(
        pw_cm,
        "PipeTransport",
        _make_silent_transport_cls(created, cooperative_stop=cooperative_stop),
    )

    async def exercise() -> None:
        current = asyncio.current_task()
        start_task = asyncio.create_task(
            engine_mod._start_playwright(async_playwright, shutdown_timeout=0.05)
        )
        while not created:
            await asyncio.sleep(0)
        tr = created[0]
        await asyncio.wait_for(tr.connected.wait(), timeout=1.0)
        await asyncio.sleep(0.02)
        start_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start_task
        assert tr.stop_called is True
        assert tr._proc.stdin.closed is True
        assert tr._proc.terminated is True
        assert tr._proc.killed is True
        assert tr._proc.waited is True
        # Zero pending Playwright Connection.run / init tasks remain on the loop.
        await asyncio.sleep(0)
        leftover = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
        assert leftover == []

    asyncio.run(exercise())


@pytest.mark.parametrize("cooperative_stop", [True, False])
def test_p2_3_silent_startup_times_out_and_cleans_up_without_external_cancel(
    monkeypatch, cooperative_stop
):
    from playwright.async_api import _context_manager as pw_cm
    from playwright.async_api import async_playwright

    created: list = []
    monkeypatch.setattr(
        pw_cm,
        "PipeTransport",
        _make_silent_transport_cls(created, cooperative_stop=cooperative_stop),
    )

    async def exercise() -> None:
        current = asyncio.current_task()
        with pytest.raises(TimeoutError):
            await engine_mod._start_playwright(
                async_playwright, start_timeout=0.05, shutdown_timeout=0.05
            )
        assert len(created) == 1
        tr = created[0]
        assert tr.stop_called is True
        assert tr._proc.stdin.closed is True
        assert tr._proc.terminated is True
        assert tr._proc.killed is True
        assert tr._proc.waited is True
        await asyncio.sleep(0)
        leftover = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
        assert leftover == []

    asyncio.run(exercise())


@pytest.mark.parametrize("stop_mode", ["timeout", "error"])
def test_p2_3_late_init_failed_graceful_stop_falls_back_to_forced_cleanup(stop_mode):
    class FakeTransport:
        def __init__(self) -> None:
            self.stop_called = False
            self.disposed = False
            self._stopped_future: asyncio.Future[None] = asyncio.Future()
            self._proc = _make_fake_driver_proc()

        def request_stop(self) -> None:
            self.stop_called = True

        def dispose(self) -> None:
            self.disposed = True

        async def wait_until_stopped(self) -> None:
            await self._stopped_future

    class FakeConnection:
        def __init__(self, transport: FakeTransport) -> None:
            self._transport = transport
            self._init_task: asyncio.Task[None] | None = None
            self.cleaned = False

        def cleanup(self, _reason: str = "") -> None:
            self.cleaned = True

    class FakePW:
        def __init__(self) -> None:
            self.stop_called = False

        async def stop(self) -> None:
            self.stop_called = True
            if stop_mode == "timeout":
                await asyncio.sleep(5.0)
            raise RuntimeError("pw.stop failed")

    # Override coroutine code name to "run" so _task_belongs_to_connection matches it.
    async def run(conn: FakeConnection, transport: FakeTransport) -> None:
        _ = (conn, transport)
        await asyncio.Future()

    class LateInitManager:
        def __init__(self) -> None:
            self._transport = FakeTransport()
            self._connection = FakeConnection(self._transport)
            self._pw = FakePW()
            self.started = asyncio.Event()
            self.run_task: asyncio.Task[None] | None = None

        async def start(self) -> FakePW:
            self.run_task = asyncio.create_task(run(self._connection, self._transport))
            self.started.set()
            await asyncio.sleep(0.005)
            return self._pw

    created_mgrs: list[LateInitManager] = []

    def factory() -> LateInitManager:
        mgr = LateInitManager()
        created_mgrs.append(mgr)
        return mgr

    async def exercise() -> None:
        current = asyncio.current_task()
        start_task = asyncio.create_task(
            engine_mod._start_playwright(factory, start_timeout=1.0, shutdown_timeout=0.05)
        )
        while not created_mgrs:
            await asyncio.sleep(0)
        mgr = created_mgrs[0]
        await asyncio.wait_for(mgr.started.wait(), timeout=1.0)
        start_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start_task
        assert mgr._pw.stop_called is True
        assert mgr._transport.stop_called is True
        assert mgr._transport.disposed is True
        assert mgr._connection.cleaned is True
        assert mgr._transport._proc.terminated is True
        assert mgr._transport._proc.killed is True
        assert mgr._transport._proc.waited is True
        assert mgr.run_task is not None and mgr.run_task.done()
        await asyncio.sleep(0)
        leftover = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
        assert leftover == []

    asyncio.run(exercise())


@pytest.mark.parametrize("cooperative_stop", [True, False])
def test_p2_3_late_attaching_driver_during_forced_cleanup_is_reaped(monkeypatch, cooperative_stop):
    from playwright._impl._transport import Transport
    from playwright.async_api import _context_manager as pw_cm
    from playwright.async_api import async_playwright

    created: list = []

    class LateConnectTransport(Transport):
        def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
            super().__init__(loop)
            self._stopped = False
            self.stop_called = False
            self.disposed = False
            self._stopped_future: asyncio.Future[None] | None = None
            self.connect_entered = asyncio.Event()
            self.allow_attach = asyncio.Event()
            self._proc = None
            created.append(self)

        def request_stop(self) -> None:
            self.stop_called = True
            self._stopped = True
            if cooperative_stop and self._stopped_future and not self._stopped_future.done():
                self._stopped_future.set_result(None)

        def dispose(self) -> None:
            self.disposed = True

        async def wait_until_stopped(self) -> None:
            assert self._stopped_future is not None
            # Driver subprocess finishes spawning right after forced teardown enters wait_until_stopped().
            self.allow_attach.set()
            await asyncio.sleep(0)
            await self._stopped_future

        async def connect(self) -> None:
            self._stopped_future = asyncio.Future()
            self.connect_entered.set()
            await self.allow_attach.wait()
            self._proc = _make_fake_driver_proc()

        async def run(self) -> None:
            assert self._stopped_future is not None
            await self._stopped_future

        def send(self, message: dict) -> None:
            return None

    monkeypatch.setattr(pw_cm, "PipeTransport", LateConnectTransport)

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        loop_errors: list[dict] = []
        loop.set_exception_handler(lambda _loop, ctx: loop_errors.append(ctx))
        current = asyncio.current_task()
        with pytest.raises(TimeoutError):
            await engine_mod._start_playwright(
                async_playwright, start_timeout=0.05, shutdown_timeout=0.05
            )
        assert len(created) == 1
        tr = created[0]
        assert tr.connect_entered.is_set()
        assert tr.stop_called is True
        assert tr.disposed is True
        assert tr._proc is not None
        assert tr._proc.stdin.closed is True
        assert tr._proc.terminated is True
        assert tr._proc.killed is True
        assert tr._proc.waited is True
        assert tr._proc.returncode is not None
        await asyncio.sleep(0)
        leftover = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
        assert leftover == []
        assert loop_errors == [], loop_errors

    asyncio.run(exercise())


def test_p2_3_late_spawn_error_during_forced_cleanup_drains_connection_task(monkeypatch):
    import gc

    from playwright._impl._transport import PipeTransport
    from playwright.async_api import _context_manager as pw_cm
    from playwright.async_api import async_playwright

    created: list = []
    connect_entered = asyncio.Event()
    allow_fail = asyncio.Event()
    spawn_failed = False

    class EventGatedPipeTransport(PipeTransport):
        def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
            super().__init__(loop)
            created.append(self)

        async def wait_until_stopped(self) -> None:
            allow_fail.set()
            await asyncio.sleep(0)
            await super().wait_until_stopped()

    async def failing_create_subprocess_exec(*_args, **_kwargs):
        nonlocal spawn_failed
        connect_entered.set()
        await allow_fail.wait()
        spawn_failed = True
        raise FileNotFoundError("simulated late driver spawn error")

    monkeypatch.setattr(pw_cm, "PipeTransport", EventGatedPipeTransport)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", failing_create_subprocess_exec)

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        loop_errors: list[dict] = []
        loop.set_exception_handler(lambda _loop, ctx: loop_errors.append(ctx))
        current = asyncio.current_task()
        with pytest.raises(TimeoutError):
            await engine_mod._start_playwright(
                async_playwright, start_timeout=0.05, shutdown_timeout=0.05
            )
        assert connect_entered.is_set()
        assert spawn_failed is True
        assert len(created) == 1
        assert getattr(created[0], "_proc", None) is None
        gc.collect()
        await asyncio.sleep(0)
        leftover = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
        assert leftover == []
        assert loop_errors == [], loop_errors

    asyncio.run(exercise())


@pytest.mark.parametrize("exc_type", [FileNotFoundError, PermissionError])
@pytest.mark.parametrize(
    "task_factory_mode",
    ["default", "eager"] if hasattr(asyncio, "eager_task_factory") else ["default"],
)
def test_p2_3_immediate_spawn_error_drains_connection_task(
    tmp_path, monkeypatch, exc_type, task_factory_mode
):
    import gc

    from playwright.async_api import async_playwright

    clean_148_exe = _make_fake_chromium_148_app(tmp_path / "clean-148")
    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(engine_mod.fetch, "installed_executable", lambda _v=None: clean_148_exe)

    expected_exc: Exception | None = None

    async def immediate_fail_create_subprocess_exec(*_args, **_kwargs):
        assert expected_exc is not None
        raise expected_exc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", immediate_fail_create_subprocess_exec)

    async def exercise(run_call) -> None:
        nonlocal expected_exc
        loop = asyncio.get_running_loop()
        if task_factory_mode == "eager":
            loop.set_task_factory(asyncio.eager_task_factory)
        initial_factory = loop.get_task_factory()
        loop_errors: list[dict] = []

        def handler(_loop, ctx) -> None:
            loop_errors.append(ctx)

        loop.set_exception_handler(handler)
        current = asyncio.current_task()
        expected_exc = exc_type("driver spawn blocked")
        with pytest.raises(exc_type) as exc_info:
            await run_call()
        assert exc_info.value is expected_exc
        gc.collect()
        await asyncio.sleep(0)
        assert loop.get_task_factory() is initial_factory
        assert loop.get_exception_handler() is handler
        leftover = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
        assert leftover == []
        assert loop_errors == [], loop_errors

    asyncio.run(
        exercise(
            lambda: engine_mod._start_playwright(
                async_playwright, start_timeout=0.25, shutdown_timeout=0.05
            )
        )
    )

    async def run_engine() -> None:
        async with ChromeEngine(
            tmp_path / "prof-immediate", platform="macos", version="148.0.7778.215", geoip=False
        ):
            pytest.fail("ChromeEngine should fail on immediate spawn error")

    asyncio.run(exercise(run_engine))


def test_build_fury_args_disables_macos_cookie_wipe_and_merges_extra_features():
    mac = Persona(seed=301, platform="macos", platform_version="15.6.1", hardware_concurrency=8)

    default_args = fury_mod.build_fury_args(mac, headless=True)
    assert "--disable-features=KeychainKeyProviderUserDataDirProtection" in default_args
    assert all("DeviceBoundSessions" not in a for a in default_args)

    # Headless window width must fit inside Fury config's screen.width (no innerWidth > screen.width).
    cfg = fury_mod.build_fury_config(mac, webrtc_policy=engine_mod.WEBRTC_POLICY_DIRECT)
    win_arg = next(a for a in default_args if a.startswith("--window-size="))
    win_w, win_h = (int(v) for v in win_arg.split("=", 1)[1].split(","))
    assert win_w <= cfg["screen"]["width"]
    assert win_h <= cfg["screen"]["height"]
    assert (
        f"--screen-info={{0,0 {cfg['screen']['width']}x{cfg['screen']['height']}}}" in default_args
    )

    merged_args = fury_mod.build_fury_args(
        mac,
        extra_args=(
            "--disable-features=KeychainKeyProviderUserDataDirProtection,CustomFlag",
            "-disable-features=SingleDashFlag",
            "--mute-audio",
        ),
    )
    disable_flags = [a for a in merged_args if a.startswith("--disable-features=")]
    assert disable_flags == [
        "--disable-features=KeychainKeyProviderUserDataDirProtection,CustomFlag,SingleDashFlag"
    ]
    assert "--mute-audio" in merged_args
    for bare_disable in (("--disable-features",), ("-disable-features", "CustomFlag")):
        with pytest.raises(ValueError, match="--disable-features=<features>"):
            fury_mod.build_fury_args(mac, extra_args=bare_disable)

    # v11 mode must not disable KeychainKeyProviderUserDataDirProtection.
    v11_args = fury_mod.build_fury_args(mac, disable_keychain_udir_protection=False)
    assert not any(a.startswith("--disable-features=") for a in v11_args)
    v11_extra = fury_mod.build_fury_args(
        mac,
        extra_args=("--disable-features=CustomOnly",),
        disable_keychain_udir_protection=False,
    )
    assert [a for a in v11_extra if a.startswith("--disable-features=")] == [
        "--disable-features=CustomOnly"
    ]
    for bad_v11_flag in (
        f"--disable-features={fury_mod.FURY_V10_KEYCHAIN_FEATURE}",
        f"-disable-features={fury_mod.FURY_V10_KEYCHAIN_FEATURE}",
        f"--Disable-Features={fury_mod.FURY_V10_KEYCHAIN_FEATURE}",
        f"/disable-features={fury_mod.FURY_V10_KEYCHAIN_FEATURE}",
        f"--disable-features={fury_mod.FURY_V10_KEYCHAIN_FEATURE}:param",
    ):
        with pytest.raises(ValueError, match="v11 cookie profile"):
            fury_mod.resolve_fury_disable_features(
                (bad_v11_flag,),
                disable_keychain_udir_protection=False,
            )
        with pytest.raises(ValueError, match="v11 cookie profile"):
            fury_mod.build_fury_args(
                mac,
                extra_args=(bad_v11_flag,),
                disable_keychain_udir_protection=False,
            )

    # Prevalidated features are reused when disable_keychain_udir_protection matches,
    # and recomputed when an explicit override flips the flag.
    prevalidated = fury_mod.resolve_fury_disable_features(
        ("--disable-features=CustomOnly", "--mute-audio"),
        disable_keychain_udir_protection=False,
    )
    reused = fury_mod.build_fury_args(
        mac,
        extra_args=("--disable-features=CustomOnly", "--mute-audio"),
        disable_keychain_udir_protection=False,
        prevalidated_features=(False, *prevalidated),
    )
    assert [a for a in reused if a.startswith("--disable-features=")] == [
        "--disable-features=CustomOnly"
    ]
    assert "--mute-audio" in reused
    overridden = fury_mod.build_fury_args(
        mac,
        extra_args=("--disable-features=CustomOnly",),
        disable_keychain_udir_protection=True,
        prevalidated_features=(False, *prevalidated),
    )
    assert [a for a in overridden if a.startswith("--disable-features=")] == [
        "--disable-features=KeychainKeyProviderUserDataDirProtection,CustomOnly"
    ]


def _write_cookies_db(db_path: Path, prefixes: list[bytes]) -> None:
    import sqlite3

    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    try:
        con.execute("CREATE TABLE cookies (name TEXT, encrypted_value BLOB)")
        for idx, pref in enumerate(prefixes):
            con.execute("INSERT INTO cookies VALUES (?, ?)", (f"c{idx}", pref + b"payload"))
        con.commit()
    finally:
        con.close()


def test_detect_cookie_key_mode_and_engine_fail_closed(tmp_path, monkeypatch):
    import sqlite3

    # Empty / missing -> v10 default.
    assert fury_mod.detect_cookie_key_mode(tmp_path / "empty") == "v10"

    p_v10 = tmp_path / "v10"
    _write_cookies_db(p_v10 / "Default" / "Cookies", [b"v10"])
    assert fury_mod.detect_cookie_key_mode(p_v10) == "v10"

    p_v11 = tmp_path / "v11"
    _write_cookies_db(p_v11 / "Default" / "Cookies", [b"v11"])
    assert fury_mod.detect_cookie_key_mode(p_v11) == "v11"

    p_net_v11 = tmp_path / "net_v11"
    _write_cookies_db(p_net_v11 / "Default" / "Network" / "Cookies", [b"v11"])
    assert fury_mod.detect_cookie_key_mode(p_net_v11) == "v11"

    p_mixed = tmp_path / "mixed"
    _write_cookies_db(p_mixed / "Default" / "Cookies", [b"v10", b"v11"])
    with pytest.raises(ValueError, match="mixes v10 and v11"):
        fury_mod.detect_cookie_key_mode(p_mixed)

    p_unknown = tmp_path / "unknown"
    _write_cookies_db(p_unknown / "Default" / "Cookies", [b"v99"])
    with pytest.raises(ValueError, match="Unsupported Chromium cookie encryption prefix"):
        fury_mod.detect_cookie_key_mode(p_unknown)

    p_corrupt = tmp_path / "corrupt"
    (p_corrupt / "Default").mkdir(parents=True)
    (p_corrupt / "Default" / "Cookies").write_bytes(b"NOT_A_SQLITE_DB")
    with pytest.raises(ValueError, match="Cannot inspect Chromium cookie key mode"):
        fury_mod.detect_cookie_key_mode(p_corrupt)

    p_link = tmp_path / "symlink"
    (p_link / "Default").mkdir(parents=True)
    (p_link / "Default" / "Cookies").symlink_to(p_v10 / "Default" / "Cookies")
    with pytest.raises(ValueError, match="symlinked Cookies"):
        fury_mod.detect_cookie_key_mode(p_link)

    p_dir_link = tmp_path / "symlink_dir"
    p_dir_link.mkdir()
    (p_dir_link / "Default").symlink_to(p_v10 / "Default")
    with pytest.raises(ValueError, match="symlinked Cookies directory"):
        fury_mod.detect_cookie_key_mode(p_dir_link)

    # Engine must fail closed BEFORE Playwright on mixed Cookies DB.
    fury_exe, digest = _make_fake_fury_app(tmp_path)
    fake_fury_rel = Release(
        FURY_158_VERSION,
        {
            "macos": Asset(
                url="https://example.invalid/fury.tar.xz",
                sha256="0" * 64,
                size=10,
                kind="tar.xz",
                executable="Fury.app/Contents/MacOS/Fury",
                bundle_sha256=digest,
            )
        },
    )
    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(fury_mod, "host_platform", lambda: "macos")
    monkeypatch.setattr("chrome_engine.release.host_platform", lambda: "macos")
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({digest}))
    monkeypatch.setitem(
        __import__("chrome_engine.release", fromlist=["RELEASES"]).RELEASES,
        FURY_158_VERSION,
        fake_fury_rel,
    )
    monkeypatch.setattr(
        "playwright.async_api.async_playwright",
        lambda: pytest.fail("Playwright must not start when cookie key mode is ambiguous"),
    )
    eng = ChromeEngine(
        p_mixed,
        platform="macos",
        version=FURY_158_VERSION,
        executable=fury_exe,
        geoip=False,
    )
    with pytest.raises(EngineError, match="mixes v10 and v11"):
        asyncio.run(eng.start())
    assert not (p_mixed / "chrome_persona.json").exists()
    # Verify Cookies DB remained untouched.
    con = sqlite3.connect(p_mixed / "Default" / "Cookies")
    try:
        assert len(con.execute("SELECT name FROM cookies").fetchall()) == 2
    finally:
        con.close()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_unbound_legacy_148_provenance_preserved_across_runner_cookie_tool_and_backup(
    tmp_path, monkeypatch
):
    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import cookie_tool
    from src.services.browser.launcher import BrowserLauncher
    from src.services.profile import manager

    fury_exe, digest = _make_fake_fury_app(tmp_path / "fury")
    clean_148_exe = _make_fake_chromium_148_app(tmp_path / "c148")
    fake_fury_rel = Release(
        FURY_158_VERSION,
        {
            "macos": Asset(
                url="https://example.invalid/fury.tar.xz",
                sha256="0" * 64,
                size=10,
                kind="tar.xz",
                executable="Fury.app/Contents/MacOS/Fury",
                bundle_sha256=digest,
            )
        },
    )
    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(fury_mod, "host_platform", lambda: "macos")
    monkeypatch.setattr("chrome_engine.release.host_platform", lambda: "macos")
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({digest}))
    monkeypatch.setitem(
        __import__("chrome_engine.release", fromlist=["RELEASES"]).RELEASES,
        FURY_158_VERSION,
        fake_fury_rel,
    )
    monkeypatch.setitem(cores.RELEASES, FURY_158_VERSION, fake_fury_rel)
    monkeypatch.setattr("chrome_engine.release.host_platform", lambda: "macos")

    data_dir = tmp_path / "data"
    profiles_file = tmp_path / "profiles.json"
    monkeypatch.setattr(manager, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(manager, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(chrome_runner, "DATA_DIR", str(data_dir))

    pm = manager.ProfileManager()
    pm.profiles["leg148"] = Profile("leg148", os_type="macos", engine="chrome", core_version=None)
    pm.save_profiles(strict=True)
    leg_dir = data_dir / "leg148"
    (leg_dir / "Default").mkdir(parents=True)
    (leg_dir / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "148.0.7778.215"}}), encoding="utf-8"
    )
    (leg_dir / "Default" / "Web Data").write_bytes(b"sqlite")

    # 1. cookie_tool selects 148.0.7778.215 (NOT 158) for unbound legacy 148 profile.
    opened = cookie_tool._open(str(leg_dir), "macos", "chrome")
    assert opened._version == "148.0.7778.215"

    # 2. chrome_engine.runner refuses silent fallback to 158 when 148 is missing.
    monkeypatch.setattr(
        chrome_runner.fetch,
        "installed_executable",
        lambda v=None: fury_exe if v == FURY_158_VERSION else None,
    )
    monkeypatch.setattr(
        chrome_runner.fetch, "install", lambda *_a, **_kw: pytest.fail("must not download")
    )
    monkeypatch.setattr(chrome_runner, "_read_profile_extra", lambda _n: {})
    monkeypatch.setattr(chrome_runner, "require_data_dir_mounted", lambda d: Path(d))
    monkeypatch.setattr(chrome_runner, "require_no_pending_delete", lambda _p: None)
    logs: list[str] = []
    monkeypatch.setattr(chrome_runner, "_say", logs.append)
    assert asyncio.run(chrome_runner.run_browser("leg148", "None", "macos")) == 1
    assert any("Legacy unbound Chrome 148.0.7778.215" in line for line in logs), logs

    # 3. backup_and_apply verifies 148 previous executable and records previous_core="148.0.7778.215".
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path / "staging"))
    monkeypatch.setenv("FOXPROFILE_CORE_BACKUP_HOME", str(tmp_path / "backups"))
    monkeypatch.setattr(cores, "_host_asset", lambda _e, rel: rel.assets["macos"])
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))
    staged_fury, _ = _make_fake_fury_app(tmp_path / "staging" / "chrome" / FURY_158_VERSION)
    monkeypatch.setattr(
        cores.fetch,
        "installed_release",
        lambda rel, _home: staged_fury if rel.version == FURY_158_VERSION else None,
    )
    monkeypatch.setattr(
        cores.fetch,
        "installed_executable",
        lambda v=None: clean_148_exe if v == "148.0.7778.215" else fury_exe,
    )
    res = cores.backup_and_apply(
        pm,
        BrowserLauncher(),
        "leg148",
        "chrome",
        FURY_158_VERSION,
        confirm_backup=True,
        confirm_apply=True,
    )
    assert res["applied"] is True
    recovery = json.loads((Path(res["backup_path"]).parent / "recovery.json").read_text("utf-8"))
    assert recovery["previous_core"] == "148.0.7778.215"
    assert recovery["target_core"] == FURY_158_VERSION
    assert recovery["previous_binding"] is None
    assert recovery["previous_executable"] == str(clean_148_exe)


def test_detect_cookie_key_mode_subprofiles_wal_sidecars_and_malformed(tmp_path):
    import sqlite3

    # 1. Symlinked profile root, Local State, Profile 1 dir, and Cookies-wal sidecar all fail closed.
    real_prof = tmp_path / "real_prof"
    (real_prof / "Profile 1").mkdir(parents=True)
    _write_cookies_db(real_prof / "Profile 1" / "Cookies", [b"v11"])
    (real_prof / "Local State").write_text(
        json.dumps({"profile": {"last_used": "Profile 1", "info_cache": {"Profile 1": {}}}}),
        encoding="utf-8",
    )
    assert fury_mod.detect_cookie_key_mode(real_prof) == "v11"

    root_link = tmp_path / "root_link"
    root_link.symlink_to(real_prof)
    with pytest.raises(ValueError, match="symlinked profile directory"):
        fury_mod.detect_cookie_key_mode(root_link)

    ls_link = tmp_path / "ls_link"
    ls_link.mkdir()
    (ls_link / "Local State").symlink_to(real_prof / "Local State")
    with pytest.raises(ValueError, match="symlinked Local State"):
        fury_mod.detect_cookie_key_mode(ls_link)

    sub_link = tmp_path / "sub_link"
    sub_link.mkdir()
    (sub_link / "Profile 1").symlink_to(real_prof / "Profile 1")
    with pytest.raises(ValueError, match="symlinked Cookies directory"):
        fury_mod.detect_cookie_key_mode(sub_link)

    # 2. Subprofile conflict across Default (v10) and Profile 1 (v11), and --profile-directory lookup.
    p_conflict = tmp_path / "conflict"
    _write_cookies_db(p_conflict / "Default" / "Cookies", [b"v10"])
    _write_cookies_db(p_conflict / "Profile 1" / "Cookies", [b"v11"])
    with pytest.raises(ValueError, match="mixes v10 and v11"):
        fury_mod.detect_cookie_key_mode(p_conflict)

    p_custom = tmp_path / "custom"
    _write_cookies_db(p_custom / "CustomProf" / "Cookies", [b"v11"])
    assert (
        fury_mod.detect_cookie_key_mode(p_custom, extra_args=("--profile-directory=CustomProf",))
        == "v11"
    )

    # 3. Malformed Cookies DBs: missing cookies table, short nonempty blob, nonempty TEXT.
    p_no_table = tmp_path / "no_table"
    (p_no_table / "Default").mkdir(parents=True)
    con = sqlite3.connect(p_no_table / "Default" / "Cookies")
    con.execute("CREATE TABLE other (x INTEGER)")
    con.commit()
    con.close()
    with pytest.raises(ValueError, match="missing 'cookies' table"):
        fury_mod.detect_cookie_key_mode(p_no_table)

    p_short_blob = tmp_path / "short_blob"
    (p_short_blob / "Default").mkdir(parents=True)
    con = sqlite3.connect(p_short_blob / "Default" / "Cookies")
    con.execute("CREATE TABLE cookies (name TEXT, encrypted_value BLOB)")
    con.execute("INSERT INTO cookies (name, encrypted_value) VALUES ('a', ?)", (b"v1",))
    con.commit()
    con.close()
    with pytest.raises(ValueError, match="Malformed Chromium encrypted_value"):
        fury_mod.detect_cookie_key_mode(p_short_blob)

    p_text_val = tmp_path / "text_val"
    (p_text_val / "Default").mkdir(parents=True)
    con = sqlite3.connect(p_text_val / "Default" / "Cookies")
    con.execute("CREATE TABLE cookies (name TEXT, encrypted_value BLOB)")
    con.execute("INSERT INTO cookies (name, encrypted_value) VALUES ('a', 'v11text')")
    con.commit()
    con.close()
    with pytest.raises(ValueError, match="Malformed Chromium encrypted_value"):
        fury_mod.detect_cookie_key_mode(p_text_val)

    # 4. WAL-mode Cookies DB leaves zero sidecars (-wal/-shm) and still reads uncheckpointed WAL rows.
    p_wal_clean = tmp_path / "wal_clean"
    (p_wal_clean / "Default").mkdir(parents=True)
    db_wal = p_wal_clean / "Default" / "Cookies"
    con = sqlite3.connect(db_wal)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE cookies (name TEXT, encrypted_value BLOB)")
    con.execute("INSERT INTO cookies (name, encrypted_value) VALUES ('c', ?)", (b"v11payload",))
    con.commit()
    con.close()
    assert sorted(p.name for p in (p_wal_clean / "Default").iterdir()) == ["Cookies"]
    assert fury_mod.detect_cookie_key_mode(p_wal_clean) == "v11"
    assert sorted(p.name for p in (p_wal_clean / "Default").iterdir()) == ["Cookies"]

    p_wal_uncheckpointed = tmp_path / "wal_uncheckpointed"
    (p_wal_uncheckpointed / "Default").mkdir(parents=True)
    db_unck = p_wal_uncheckpointed / "Default" / "Cookies"
    con = sqlite3.connect(db_unck)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("CREATE TABLE cookies (name TEXT, encrypted_value BLOB)")
    con.commit()
    con.execute("INSERT INTO cookies (name, encrypted_value) VALUES ('w', ?)", (b"v11wal",))
    con.commit()
    # Keep writer open (uncheckpointed WAL); detector reads snapshot without mutating source.
    try:
        assert (p_wal_uncheckpointed / "Default" / "Cookies-wal").stat().st_size > 0
        assert fury_mod.detect_cookie_key_mode(p_wal_uncheckpointed) == "v11"
    finally:
        con.close()

    # Symlinked -wal sidecar fails closed.
    p_wal_link = tmp_path / "wal_link"
    _write_cookies_db(p_wal_link / "Default" / "Cookies", [b"v10"])
    (p_wal_link / "Default" / "Cookies-wal").symlink_to(db_wal)
    with pytest.raises(ValueError, match="symlinked Cookies sidecar"):
        fury_mod.detect_cookie_key_mode(p_wal_link)

    # Unlisted inactive Custom symlink fails closed, while Singleton* lock symlinks stay tolerated.
    sibling_custom = tmp_path / "sibling_custom_cookies"
    _write_cookies_db(sibling_custom / "Cookies", [b"v11"])
    p_custom_link = tmp_path / "custom_link"
    _write_cookies_db(p_custom_link / "Default" / "Cookies", [b"v11"])
    for lock_name, target in (
        ("SingletonLock", "host-12345"),
        ("SingletonCookie", "987654321"),
        ("SingletonSocket", "/tmp/nonexistent-sock"),
        ("RunningChromeVersion", "158.0.8127.89"),
    ):
        (p_custom_link / lock_name).symlink_to(target)
    assert fury_mod.detect_cookie_key_mode(p_custom_link) == "v11"
    for targeted in ("SingletonLock", "RunningChromeVersion"):
        with pytest.raises(ValueError, match="symlinked Cookies directory"):
            fury_mod.detect_cookie_key_mode(
                p_custom_link, extra_args=(f"--profile-directory={targeted}",)
            )
    (p_custom_link / "Custom").symlink_to(sibling_custom)
    with pytest.raises(ValueError, match="Refusing unsupported symlinked profile entry"):
        fury_mod.detect_cookie_key_mode(p_custom_link)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_staging_only_legacy_148_resolves_for_runner_cookie_tool_and_backup(tmp_path, monkeypatch):
    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import cookie_tool
    from src.services.browser.launcher import BrowserLauncher
    from src.services.profile import manager

    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(fury_mod, "host_platform", lambda: "macos")
    monkeypatch.setattr("chrome_engine.release.host_platform", lambda: "macos")

    data_dir = tmp_path / "data"
    profiles_file = tmp_path / "profiles.json"
    monkeypatch.setattr(manager, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(manager, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(chrome_runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(cores, "_host_asset", lambda _e, rel: rel.assets["macos"])
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path / "staging"))
    monkeypatch.setenv("FOXPROFILE_CORE_BACKUP_HOME", str(tmp_path / "backups"))

    pm = manager.ProfileManager()
    pm.profiles["leg148"] = Profile("leg148", os_type="macos", engine="chrome", core_version=None)
    pm.save_profiles(strict=True)
    leg_dir = data_dir / "leg148"
    (leg_dir / "Default").mkdir(parents=True)
    (leg_dir / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "148.0.7778.215"}}), encoding="utf-8"
    )
    (leg_dir / "Default" / "Web Data").write_bytes(b"sqlite")

    staged_148_exe = _make_fake_chromium_148_app(tmp_path / "staging" / "chrome" / "148.0.7778.215")
    staged_fury_exe, digest = _make_fake_fury_app(
        tmp_path / "staging" / "chrome" / FURY_158_VERSION
    )
    fake_fury_rel = Release(
        FURY_158_VERSION,
        {
            "macos": Asset(
                url="https://example.invalid/fury.tar.xz",
                sha256="0" * 64,
                size=10,
                kind="tar.xz",
                executable="Fury.app/Contents/MacOS/Fury",
                bundle_sha256=digest,
            )
        },
    )
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({digest}))
    monkeypatch.setitem(
        __import__("chrome_engine.release", fromlist=["RELEASES"]).RELEASES,
        FURY_158_VERSION,
        fake_fury_rel,
    )
    monkeypatch.setitem(cores.RELEASES, FURY_158_VERSION, fake_fury_rel)
    # Active cache only has Fury 158 (NO active 148); staging has 148 + Fury 158.
    monkeypatch.setattr(
        cores.fetch,
        "installed_executable",
        lambda v=None: staged_fury_exe if v == FURY_158_VERSION else None,
    )
    monkeypatch.setattr(
        chrome_runner.fetch,
        "installed_executable",
        lambda v=None: staged_fury_exe if v == FURY_158_VERSION else None,
    )
    monkeypatch.setattr(
        cores.fetch,
        "installed_release",
        lambda rel, _home: staged_148_exe if rel.version == "148.0.7778.215" else staged_fury_exe,
    )

    assert cores.resolve_legacy_unbound_chrome_executable("148.0.7778.215") == staged_148_exe
    opened = cookie_tool._open(str(leg_dir), "macos", "chrome")
    assert opened._version == "148.0.7778.215"
    assert opened._executable == staged_148_exe

    # Runner uses staged 148 executable for restored/unbound legacy 148 without failing install_check.
    captured_exe: list[Path | None] = []

    class _FakeEngine:
        def __init__(self, _pdir, **kw):
            captured_exe.append(kw.get("executable"))

        async def start(self):
            raise RuntimeError("stop-after-resolve")

        async def stop(self):
            return None

    monkeypatch.setattr(chrome_runner, "ChromeEngine", _FakeEngine)
    monkeypatch.setattr(chrome_runner, "_read_profile_extra", lambda _n: {})
    monkeypatch.setattr(chrome_runner, "require_data_dir_mounted", lambda d: Path(d))
    monkeypatch.setattr(chrome_runner, "require_no_pending_delete", lambda _p: None)
    monkeypatch.setattr(chrome_runner, "ensure_data_dir", lambda d: Path(d))
    assert asyncio.run(chrome_runner.run_browser("leg148", "None", "macos")) == 1
    assert captured_exe == [staged_148_exe]

    # backup_and_apply also resolves and records the same verified staged 148.
    res = cores.backup_and_apply(
        pm,
        BrowserLauncher(),
        "leg148",
        "chrome",
        FURY_158_VERSION,
        confirm_backup=True,
        confirm_apply=True,
    )
    assert res["applied"] is True
    recovery = json.loads((Path(res["backup_path"]).parent / "recovery.json").read_text("utf-8"))
    assert recovery["previous_executable"] == str(staged_148_exe)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Core apply/prune is blocked on Windows until backup ACL verification is supported",
)
def test_unbound_ambiguous_or_corrupt_provenance_fails_closed_across_callers(
    tmp_path, monkeypatch, capsys
):
    from src.core import config
    from src.models.profile import Profile
    from src.services.browser.launcher import BrowserLauncher
    from src.services.profile import manager

    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(fury_mod, "host_platform", lambda: "macos")
    monkeypatch.setattr("chrome_engine.release.host_platform", lambda: "macos")

    data_dir = tmp_path / "data"
    profiles_file = tmp_path / "profiles.json"
    monkeypatch.setattr(manager, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(manager, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(chrome_runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(cores, "_host_asset", lambda _e, rel: rel.assets["macos"])
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path / "staging"))
    monkeypatch.setenv("FOXPROFILE_CORE_BACKUP_HOME", str(tmp_path / "backups"))

    pm = manager.ProfileManager()
    pm.profiles["ambig"] = Profile("ambig", os_type="macos", engine="chrome", core_version=None)
    pm.save_profiles(strict=True)
    prof_dir = data_dir / "ambig"
    (prof_dir / "Default").mkdir(parents=True)
    (prof_dir / "Profile 1").mkdir()
    (prof_dir / "Last Version").write_text("148.0.7778.215", encoding="utf-8")
    (prof_dir / "Local State").write_text(
        json.dumps({"profile": {"last_used": "Profile 1"}}), encoding="utf-8"
    )
    (prof_dir / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "148.0.7778.215"}}), encoding="utf-8"
    )
    (prof_dir / "Profile 1" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "158.0.8127.89"}}), encoding="utf-8"
    )
    before = {p: p.read_bytes() for p in prof_dir.rglob("*") if p.is_file()}

    eng = engine_mod.ChromeEngine(prof_dir, platform="macos", headless=True, geoip=False)
    with pytest.raises(engine_mod.EngineError, match="Conflicting Chromium version provenance"):
        eng._target_version()
    with pytest.raises(engine_mod.EngineError, match="Conflicting Chromium version provenance"):
        asyncio.run(eng.start())

    monkeypatch.setattr(chrome_runner, "_read_profile_extra", lambda _n: {})
    monkeypatch.setattr(chrome_runner, "require_data_dir_mounted", lambda d: Path(d))
    monkeypatch.setattr(chrome_runner, "require_no_pending_delete", lambda _p: None)
    assert asyncio.run(chrome_runner.run_browser("ambig", "None", "macos")) == 1
    assert "Conflicting Chromium version provenance" in capsys.readouterr().out

    staged_fury_exe, digest = _make_fake_fury_app(
        tmp_path / "staging" / "chrome" / FURY_158_VERSION
    )
    fake_fury_rel = Release(
        FURY_158_VERSION,
        {
            "macos": Asset(
                url="https://example.invalid/fury.tar.xz",
                sha256="0" * 64,
                size=10,
                kind="tar.xz",
                executable="Fury.app/Contents/MacOS/Fury",
                bundle_sha256=digest,
            )
        },
    )
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({digest}))
    monkeypatch.setitem(
        __import__("chrome_engine.release", fromlist=["RELEASES"]).RELEASES,
        FURY_158_VERSION,
        fake_fury_rel,
    )
    monkeypatch.setitem(cores.RELEASES, FURY_158_VERSION, fake_fury_rel)
    monkeypatch.setattr(cores.fetch, "installed_release", lambda _rel, _home: staged_fury_exe)
    with pytest.raises(cores.CoreError, match="Conflicting Chromium version provenance"):
        cores.backup_and_apply(
            pm,
            BrowserLauncher(),
            "ambig",
            "chrome",
            FURY_158_VERSION,
            confirm_backup=True,
            confirm_apply=True,
        )
    assert {p: p.read_bytes() for p in prof_dir.rglob("*") if p.is_file()} == before


def test_corrupt_version_stamps_with_cookies_marker_fail_closed_before_launch(
    tmp_path, monkeypatch, capsys
):
    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import cookie_tool
    from src.services.profile import manager

    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(fury_mod, "host_platform", lambda: "macos")
    monkeypatch.setattr("chrome_engine.release.host_platform", lambda: "macos")

    data_dir = tmp_path / "data"
    profiles_file = tmp_path / "profiles.json"
    monkeypatch.setattr(manager, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(manager, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(chrome_runner, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(cookie_tool, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(chrome_runner, "_read_profile_extra", lambda _n: {})
    monkeypatch.setattr(chrome_runner, "require_data_dir_mounted", lambda d: Path(d))
    monkeypatch.setattr(chrome_runner, "require_no_pending_delete", lambda _p: None)
    monkeypatch.setattr(cookie_tool, "require_data_dir_mounted", lambda d: Path(d))
    monkeypatch.setattr(cookie_tool, "require_no_pending_delete", lambda _p: None)
    monkeypatch.setattr(
        "playwright.async_api.async_playwright",
        lambda: pytest.fail("Playwright must not start on corrupt version provenance"),
    )

    pm = manager.ProfileManager()
    fixtures = {
        "corrupt_lv": {"last_version": "148.broken", "prefs": {}},
        "corrupt_pref_int": {
            "last_version": None,
            "prefs": {"extensions": {"last_chrome_version": 158}},
        },
    }
    for name, spec in fixtures.items():
        pm.profiles[name] = Profile(name, os_type="macos", engine="chrome", core_version=None)
        pdir = data_dir / name
        (pdir / "Default").mkdir(parents=True)
        if spec["last_version"] is not None:
            (pdir / "Last Version").write_text(spec["last_version"], encoding="utf-8")
        (pdir / "Default" / "Preferences").write_text(json.dumps(spec["prefs"]), encoding="utf-8")
        _write_cookies_db(pdir / "Default" / "Cookies", [b"v11"])
    pm.save_profiles(strict=True)

    for name in fixtures:
        pdir = data_dir / name
        before = {p: p.read_bytes() for p in pdir.rglob("*") if p.is_file()}

        eng = engine_mod.ChromeEngine(pdir, platform="macos", headless=True, geoip=False)
        with pytest.raises(engine_mod.EngineError, match="Malformed Chromium version provenance"):
            asyncio.run(eng.start())

        assert asyncio.run(chrome_runner.run_browser(name, "None", "macos")) == 1
        assert "Malformed Chromium version provenance" in capsys.readouterr().out

        with pytest.raises(ValueError, match="Malformed Chromium version provenance"):
            asyncio.run(cookie_tool._run("export", name, "macos", [], "chrome"))

        monkeypatch.setattr(
            cookie_tool.sys, "argv", ["cookie_tool.py", "export", name, "macos", "chrome"]
        )
        monkeypatch.chdir(tmp_path)
        assert cookie_tool.main() == 1
        out = capsys.readouterr().out
        assert "Malformed Chromium version provenance" in out
        assert {p: p.read_bytes() for p in pdir.rglob("*") if p.is_file()} == before


def test_split_profile_directory_selector_rejected_before_preference_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(fury_mod, "host_platform", lambda: "macos")
    monkeypatch.setattr("chrome_engine.release.host_platform", lambda: "macos")
    monkeypatch.setattr(
        "playwright.async_api.async_playwright",
        lambda: pytest.fail("Playwright must not start on split --profile-directory"),
    )

    p = Persona(seed=42, platform="macos", platform_version="15.6.1", hardware_concurrency=8)
    assert fury_mod.common_chromium_args(p, extra_args=("--profile-directory=Profile 1",))
    bad_selectors = (
        ("--profile-directory", "Profile 1"),
        ("--profile-directory",),
        ("-profile-directory=Default",),
        ("-profile-directory", "Default"),
        ("-profile-directory",),
        ("--profile-directory=Profile 1", "-profile-directory=Default"),
        ("--Profile-Directory=Default",),
        ("/profile-directory=Default",),
    )
    for bad_selector in bad_selectors:
        with pytest.raises(ValueError, match="--profile-directory=<name>"):
            fury_mod.detect_cookie_key_mode(tmp_path / "nonexistent", extra_args=bad_selector)
        with pytest.raises(ValueError, match="--profile-directory=<name>"):
            fury_mod.common_chromium_args(p, extra_args=bad_selector)
        with pytest.raises(ValueError, match="--profile-directory=<name>"):
            fury_mod.build_fury_args(p, extra_args=bad_selector)
        with pytest.raises(ValueError, match="--profile-directory=<name>"):
            engine_mod.build_args(p, extra_args=bad_selector)

    for last_used in ("Default", "Profile 1"):
        mixed = tmp_path / f"mixed_last_used_{last_used.replace(' ', '_')}"
        (mixed / "Default").mkdir(parents=True)
        (mixed / "Profile 1").mkdir(parents=True)
        (mixed / "Last Version").write_text(FURY_158_VERSION, encoding="utf-8")
        (mixed / "Local State").write_text(
            json.dumps({"profile": {"last_used": last_used}}), encoding="utf-8"
        )
        (mixed / "Default" / "Preferences").write_text(
            json.dumps({"extensions": {"last_chrome_version": "148.0.7778.215"}}), encoding="utf-8"
        )
        (mixed / "Profile 1" / "Preferences").write_text(
            json.dumps({"extensions": {"last_chrome_version": FURY_158_VERSION}}), encoding="utf-8"
        )
        _write_cookies_db(mixed / "Profile 1" / "Cookies", [b"v11"])
        before = {path: path.read_bytes() for path in mixed.rglob("*") if path.is_file()}

        assert (
            fury_mod.detect_cookie_key_mode(mixed, extra_args=("--profile-directory=Profile 1",))
            == "v11"
        )
        for bad_selector in bad_selectors:
            for ver in (None, FURY_158_VERSION, "148.0.7778.215"):
                eng = engine_mod.ChromeEngine(
                    mixed,
                    platform="macos",
                    version=ver,
                    headless=True,
                    geoip=False,
                    extra_args=bad_selector,
                )
                with pytest.raises(engine_mod.EngineError, match="--profile-directory=<name>"):
                    asyncio.run(eng.start())
                assert {
                    path: path.read_bytes() for path in mixed.rglob("*") if path.is_file()
                } == before


def test_end_of_options_marker_and_v11_feature_rejection_leave_persona_and_files_untouched(
    tmp_path, monkeypatch
):
    from chrome_engine import persona as personas_mod

    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(fury_mod, "host_platform", lambda: "macos")
    monkeypatch.setattr("chrome_engine.release.host_platform", lambda: "macos")
    monkeypatch.setattr(
        "playwright.async_api.async_playwright",
        lambda: pytest.fail("Playwright must not start when '--' or v11 feature check fails"),
    )

    fury_exe, digest = _make_fake_fury_app(tmp_path)
    fake_fury_rel = Release(
        FURY_158_VERSION,
        {
            "macos": Asset(
                url="https://example.invalid/fury.tar.xz",
                sha256="0" * 64,
                size=10,
                kind="tar.xz",
                executable="Fury.app/Contents/MacOS/Fury",
                bundle_sha256=digest,
            )
        },
    )
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({digest}))
    monkeypatch.setitem(
        __import__("chrome_engine.release", fromlist=["RELEASES"]).RELEASES,
        FURY_158_VERSION,
        fake_fury_rel,
    )

    async def _fail_proxy(*_a, **_kw):
        raise AssertionError("ProxyBridge must not start on preflight rejection")

    monkeypatch.setattr(engine_mod.ProxyBridge, "start", _fail_proxy)

    p = Persona(seed=42, platform="macos", platform_version="15.6.1", hardware_concurrency=8)
    for term_args in (
        ("--",),
        ("--", "--profile-directory=Profile 1"),
        ("--profile-directory=Profile 1", "--"),
    ):
        with pytest.raises(ValueError, match="argument terminator"):
            fury_mod.detect_cookie_key_mode(tmp_path / "nonexistent", extra_args=term_args)
        with pytest.raises(ValueError, match="argument terminator"):
            fury_mod.resolve_fury_disable_features(term_args)
        with pytest.raises(ValueError, match="argument terminator"):
            fury_mod.common_chromium_args(p, extra_args=term_args)
        with pytest.raises(ValueError, match="argument terminator"):
            fury_mod.build_fury_args(p, extra_args=term_args)
        with pytest.raises(ValueError, match="argument terminator"):
            engine_mod.build_args(p, extra_args=term_args)

    # Codex §18.1 #1: '--' rejected before preference/persona writes or driver startup.
    mixed = tmp_path / "mixed_term"
    (mixed / "Default").mkdir(parents=True)
    (mixed / "Profile 1").mkdir(parents=True)
    (mixed / "Last Version").write_text(FURY_158_VERSION, encoding="utf-8")
    (mixed / "Local State").write_text(
        json.dumps({"profile": {"last_used": "Default"}}), encoding="utf-8"
    )
    (mixed / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "148.0.7778.215"}}), encoding="utf-8"
    )
    (mixed / "Profile 1" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": FURY_158_VERSION}}), encoding="utf-8"
    )
    _write_cookies_db(mixed / "Profile 1" / "Cookies", [b"v11"])
    mixed_before = {path: path.read_bytes() for path in mixed.rglob("*") if path.is_file()}

    for term_args in (("--",), ("--", "--profile-directory=Profile 1")):
        for ver in (None, FURY_158_VERSION, "148.0.7778.215"):
            eng = engine_mod.ChromeEngine(
                mixed,
                platform="macos",
                version=ver,
                executable=fury_exe if ver == FURY_158_VERSION else None,
                locale="vi-VN",
                headless=True,
                geoip=False,
                extra_args=term_args,
            )
            with pytest.raises(engine_mod.EngineError, match="argument terminator"):
                asyncio.run(eng.start())
            assert not (mixed / "chrome_persona.json").exists()
            assert {path: path.read_bytes() for path in mixed.rglob("*") if path.is_file()} == (
                mixed_before
            )

    # Codex §18.1 #2: forbidden v11 feature switch rejected before saving persona or starting proxy.
    v11_saved = tmp_path / "v11_saved_persona"
    (v11_saved / "Default").mkdir(parents=True)
    (v11_saved / "Last Version").write_text(FURY_158_VERSION, encoding="utf-8")
    (v11_saved / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": FURY_158_VERSION}}), encoding="utf-8"
    )
    _write_cookies_db(v11_saved / "Default" / "Cookies", [b"v11"])
    personas_mod.save(
        v11_saved,
        Persona(
            seed=77,
            platform="macos",
            platform_version="15.6.1",
            hardware_concurrency=8,
            locale="en-US",
        ),
    )
    saved_before = {path: path.read_bytes() for path in v11_saved.rglob("*") if path.is_file()}

    v11_fresh = tmp_path / "v11_no_persona"
    (v11_fresh / "Default").mkdir(parents=True)
    (v11_fresh / "Last Version").write_text(FURY_158_VERSION, encoding="utf-8")
    (v11_fresh / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": FURY_158_VERSION}}), encoding="utf-8"
    )
    _write_cookies_db(v11_fresh / "Default" / "Cookies", [b"v11"])
    fresh_before = {path: path.read_bytes() for path in v11_fresh.rglob("*") if path.is_file()}

    for bad_feature_arg, expected_msg in (
        (f"-disable-features={fury_mod.FURY_V10_KEYCHAIN_FEATURE}", "v11 cookie profile"),
        (f"--disable-features={fury_mod.FURY_V10_KEYCHAIN_FEATURE}", "v11 cookie profile"),
        (f"/disable-features={fury_mod.FURY_V10_KEYCHAIN_FEATURE}", "v11 cookie profile"),
        ("--disable-features", "--disable-features=<features>"),
    ):
        for pdir, before_map in ((v11_saved, saved_before), (v11_fresh, fresh_before)):
            eng = engine_mod.ChromeEngine(
                pdir,
                platform="macos",
                version=FURY_158_VERSION,
                executable=fury_exe,
                proxy="http://127.0.0.1:18080",
                locale="vi-VN",
                headless=True,
                geoip=False,
                extra_args=(bad_feature_arg,),
            )
            with pytest.raises(engine_mod.EngineError, match=expected_msg):
                asyncio.run(eng.start())
            assert {path: path.read_bytes() for path in pdir.rglob("*") if path.is_file()} == (
                before_map
            )
    assert not (v11_fresh / "chrome_persona.json").exists()
    assert json.loads((v11_saved / "chrome_persona.json").read_text("utf-8"))["locale"] == "en-US"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows strips trailing spaces from directory names",
)
def test_outer_whitespace_cli_tokens_rejected_before_profile_access_or_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Codex §20.1: outer-whitespace tokens must fail before profile access, writes, or driver startup."""
    import asyncio
    import json

    from chrome_engine import engine as engine_mod
    from chrome_engine import fetch as fetch_mod
    from chrome_engine import fury as fury_mod
    from chrome_engine import persona as personas_mod

    fury_exe = tmp_path / "Fury.app" / "Contents" / "MacOS" / "Fury"
    fury_exe.parent.mkdir(parents=True)
    fury_exe.write_bytes(b"fake-fury")
    digest = "c" * 64
    monkeypatch.setattr(fury_mod, "verify_fury_bundle", lambda exe, cache=None: digest)
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({digest}))
    monkeypatch.setattr(fetch_mod, "installed_executable", lambda ver=None: fury_exe)
    fake_fury_rel = __import__("chrome_engine.release", fromlist=["Release"]).Release(
        version=FURY_158_VERSION,
        assets={
            "darwin-arm64": __import__("chrome_engine.release", fromlist=["Asset"]).Asset(
                url="https://example.invalid/fury.tar.xz",
                sha256="0" * 64,
                size=10,
                kind="tar.xz",
                executable="Fury.app/Contents/MacOS/Fury",
                bundle_sha256=digest,
            )
        },
    )
    monkeypatch.setitem(
        __import__("chrome_engine.release", fromlist=["RELEASES"]).RELEASES,
        FURY_158_VERSION,
        fake_fury_rel,
    )

    async def _fail_proxy(*_a, **_kw):
        raise AssertionError("ProxyBridge must not start on outer-whitespace rejection")

    async def _fail_pw(*_a, **_kw):
        raise AssertionError("Playwright must not start on outer-whitespace rejection")

    monkeypatch.setattr(engine_mod.ProxyBridge, "start", _fail_proxy)
    monkeypatch.setattr(engine_mod, "_start_playwright", _fail_pw)

    p = Persona(seed=42, platform="macos", platform_version="15.6.1", hardware_concurrency=8)
    padded_cases = (
        (" --",),
        ("-- ",),
        (" -- ", "--profile-directory=Profile 1"),
        ("--profile-directory=Profile 1 ",),
        (" --profile-directory=Profile 1",),
        (f" --disable-features={fury_mod.FURY_V10_KEYCHAIN_FEATURE}",),
        (f"--disable-features={fury_mod.FURY_V10_KEYCHAIN_FEATURE} ",),
    )
    for padded_args in padded_cases:
        with pytest.raises(ValueError, match="outer whitespace"):
            fury_mod.detect_cookie_key_mode(tmp_path / "nonexistent", extra_args=padded_args)
        with pytest.raises(ValueError, match="outer whitespace"):
            fury_mod.resolve_fury_disable_features(padded_args)
        with pytest.raises(ValueError, match="outer whitespace"):
            fury_mod.common_chromium_args(p, extra_args=padded_args)
        with pytest.raises(ValueError, match="outer whitespace"):
            fury_mod.build_fury_args(p, extra_args=padded_args)
        with pytest.raises(ValueError, match="outer whitespace"):
            engine_mod.build_args(p, extra_args=padded_args)

    mixed_padded = tmp_path / "mixed_padded_engine"
    (mixed_padded / "Default").mkdir(parents=True)
    (mixed_padded / "Profile 1").mkdir(parents=True)
    (mixed_padded / "Profile 1 ").mkdir(parents=True)
    (mixed_padded / "Last Version").write_text(FURY_158_VERSION, encoding="utf-8")
    (mixed_padded / "Local State").write_text(
        json.dumps({"profile": {"last_used": "Default"}}), encoding="utf-8"
    )
    (mixed_padded / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "148.0.7778.215"}}), encoding="utf-8"
    )
    (mixed_padded / "Profile 1" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "148.0.7778.215"}}), encoding="utf-8"
    )
    (mixed_padded / "Profile 1 " / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": FURY_158_VERSION}}), encoding="utf-8"
    )
    _write_cookies_db(mixed_padded / "Profile 1 " / "Cookies", [b"v11"])
    mixed_before = {path: path.read_bytes() for path in mixed_padded.rglob("*") if path.is_file()}

    v11_saved = tmp_path / "v11_saved_padded"
    (v11_saved / "Default").mkdir(parents=True)
    (v11_saved / "Last Version").write_text(FURY_158_VERSION, encoding="utf-8")
    (v11_saved / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": FURY_158_VERSION}}), encoding="utf-8"
    )
    _write_cookies_db(v11_saved / "Default" / "Cookies", [b"v11"])
    personas_mod.save(
        v11_saved,
        Persona(
            seed=77,
            platform="macos",
            platform_version="15.6.1",
            hardware_concurrency=8,
            locale="en-US",
        ),
    )
    saved_before = {path: path.read_bytes() for path in v11_saved.rglob("*") if path.is_file()}

    def _fail_profile_access():
        raise AssertionError("before_profile_access must not run on outer-whitespace rejection")

    engine_cases = (
        ("--profile-directory=Profile 1 ",),
        (" --profile-directory=Profile 1",),
        (" -- ",),
        (" -- ", "--profile-directory=Profile 1"),
        (f" --disable-features={fury_mod.FURY_V10_KEYCHAIN_FEATURE}",),
    )
    for pdir, before_map in ((mixed_padded, mixed_before), (v11_saved, saved_before)):
        for bad_args in engine_cases:
            for ver in (None, FURY_158_VERSION, "148.0.7778.215"):
                eng = engine_mod.ChromeEngine(
                    pdir,
                    platform="macos",
                    version=ver,
                    executable=fury_exe if ver == FURY_158_VERSION else None,
                    proxy="http://127.0.0.1:18080",
                    locale="vi-VN",
                    headless=True,
                    geoip=False,
                    extra_args=bad_args,
                )
                eng._before_profile_access = _fail_profile_access
                with pytest.raises(engine_mod.EngineError, match="outer whitespace"):
                    asyncio.run(eng.start())
                assert {path: path.read_bytes() for path in pdir.rglob("*") if path.is_file()} == (
                    before_map
                )
    assert not (mixed_padded / "chrome_persona.json").exists()
    assert json.loads((v11_saved / "chrome_persona.json").read_text("utf-8"))["locale"] == "en-US"


def test_build_fury_config_and_args_align_default_en_us_when_locale_none():
    mac = Persona(
        seed=3,
        platform="macos",
        platform_version="15.6.1",
        hardware_concurrency=8,
        locale=None,
    )
    cfg = fury_mod.build_fury_config(mac, webrtc_policy=engine_mod.WEBRTC_POLICY_DIRECT)
    args = fury_mod.build_fury_args(mac)
    assert cfg["navigator"]["languages"] == ["en-US", "en"]
    assert cfg["locale"]["locale"] == "en-US"
    assert "--lang=en-US" in args


def _make_fake_windows_fury_dir(
    root: Path, binary_bytes: bytes = b"MZ-FURY-WIN"
) -> tuple[Path, str]:
    fury_dir = root / "Fury"
    fury_dir.mkdir(parents=True)
    exe = fury_dir / "chrome.exe"
    exe.write_bytes(binary_bytes)
    (fury_dir / "chrome.dll").write_bytes(b"MZ-CHROME-DLL")
    return exe, bundle_sha256(fury_dir, include_exec_mode=False)


def test_build_fury_config_windows_win10_vs_win11_gpu_fonts_and_edge():
    from chrome_engine.release import FURY_159_VERSION

    # Seed 39 -> slot 0 (NVIDIA RTX 4060, f16=True, MAX_VERTEX_UNIFORM_VECTORS=4095)
    win11 = Persona(
        seed=39,
        platform="windows",
        platform_version="19.0.0",
        brand="Edge",
        hardware_concurrency=12,
        screen_width=1920,
        screen_height=1080,
        avail_top=0,
        avail_height=1032,
        device_scale_factor=1.0,
        color_depth=24,
        color_gamut="srgb",
        is_internal_display=False,
        color_scheme="dark",
        locale="en-US",
    )
    cfg11 = fury_mod.build_fury_config(
        win11, webrtc_policy=engine_mod.WEBRTC_POLICY_PROXY, chrome_version=FURY_159_VERSION
    )
    assert "Windows NT 10.0; Win64; x64" in cfg11["navigator"]["userAgent"]
    assert "Chrome/159.0.0.0" in cfg11["navigator"]["userAgent"]
    assert "Edg/159.0.0.0" in cfg11["navigator"]["userAgent"]
    assert cfg11["navigator"]["platform"] == "Win32"
    assert cfg11["navigator"]["deviceMemory"] == 8
    assert cfg11["clientHints"]["platform"] == "Windows"
    assert cfg11["clientHints"]["architecture"] == "x86"
    assert cfg11["screen"]["availTop"] == 0
    assert cfg11["screen"]["availHeight"] == 1032
    assert cfg11["screen"]["scrollbarWidth"] == 15
    assert cfg11["gpu"]["webglParams"]["UNMASKED_VENDOR_WEBGL"] == "Google Inc. (NVIDIA)"
    assert "RTX 4060" in cfg11["gpu"]["webglParams"]["UNMASKED_RENDERER_WEBGL"]
    assert cfg11["gpu"]["webglParams"]["MAX_VERTEX_UNIFORM_VECTORS"] == 4095
    assert "OVR_multiview2" in cfg11["gpu"]["webgl2Extensions"]
    assert "WEBGL_compressed_texture_astc" not in cfg11["gpu"]["webgl1Extensions"]
    assert "shader-f16" in cfg11["gpu"]["webgpu"]["features"]
    assert "Segoe UI Variable" in cfg11["fonts"]
    assert "Segoe UI Variable" not in cfg11["fontsHidden"]
    assert "Helvetica Neue" in cfg11["fontsHidden"]
    assert "PingFang SC" in cfg11["fontsHidden"]
    assert cfg11["audio"]["sampleRate"] == 48000

    # Seed 6 -> slot 6 (Intel UHD 620, f16=False, MAX_VERTEX_UNIFORM_VECTORS=4096) on Windows 10
    win10 = Persona(
        seed=6,
        platform="windows",
        platform_version="10.0.0",
        hardware_concurrency=8,
        locale="en-US",
    )
    cfg10 = fury_mod.build_fury_config(
        win10, webrtc_policy=engine_mod.WEBRTC_POLICY_DIRECT, chrome_version=FURY_159_VERSION
    )
    assert cfg10["gpu"]["webglParams"]["MAX_VERTEX_UNIFORM_VECTORS"] == 4096
    assert cfg10["screen"]["availHeight"] == cfg10["screen"]["height"] - 40
    assert "Segoe UI Variable" not in cfg10["fonts"]
    assert "Segoe UI Variable" in cfg10["fontsHidden"]
    assert "PingFang SC" in cfg10["fontsHidden"]
    # Verify f16-free slot (slot 6: 6 % 13 == 6 -> Intel UHD 620)
    assert "shader-f16" not in cfg10["gpu"]["webgpu"]["features"]


def test_verify_release_executable_windows_fury_bundle_and_tamper(tmp_path, monkeypatch):
    from chrome_engine.release import FURY_159_VERSION

    exe, digest = _make_fake_windows_fury_dir(tmp_path)
    fake_rel = Release(
        FURY_159_VERSION,
        {
            "windows-x64": Asset(
                url="https://example.invalid/fury-win.tar.xz",
                sha256="0" * 64,
                size=10,
                kind="tar.xz",
                executable="Fury/chrome.exe",
                bundle_sha256=digest,
            )
        },
    )
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({digest}))
    assert fury_mod.is_fury_executable_path(exe) is True
    assert (
        fury_mod.verify_release_executable(
            fake_rel, exe, host="windows-x64", expected_root=tmp_path
        )
        == digest
    )
    # Tamper rejects immediately.
    (tmp_path / "Fury" / "chrome.dll").write_bytes(b"TAMPERED")
    with pytest.raises(ValueError, match="Bundle digest mismatch"):
        fury_mod.verify_release_executable(fake_rel, exe, host="windows-x64")

    # Cross-release mismatch (148 release rejects Fury/chrome.exe).
    non_fury_rel = Release(
        "148.0.7778.215",
        {
            "windows-x64": Asset(
                url="https://example.invalid/148.zip",
                sha256="0" * 64,
                size=10,
                kind="zip",
                executable="ungoogled-chromium/chrome.exe",
            )
        },
    )
    with pytest.raises(ValueError, match="does not match non-Fury release"):
        fury_mod.verify_release_executable(non_fury_rel, exe, host="windows-x64")


def test_windows_cdp_and_nocdp_fury_lifecycle_mocked(tmp_path, monkeypatch):
    from chrome_engine.release import FURY_159_VERSION

    exe, digest = _make_fake_windows_fury_dir(tmp_path)
    monkeypatch.setattr(engine_mod, "host_os", lambda: "windows")
    monkeypatch.setattr(engine_mod.sys, "platform", "win32")
    monkeypatch.setattr(fury_mod, "host_platform", lambda: "windows-x64")
    monkeypatch.setattr("chrome_engine.release.host_platform", lambda: "windows-x64")
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({digest}))
    fake_rel = Release(
        FURY_159_VERSION,
        {
            "windows-x64": Asset(
                url="https://example.invalid/fury-win.tar.xz",
                sha256="0" * 64,
                size=10,
                kind="tar.xz",
                executable="Fury/chrome.exe",
                bundle_sha256=digest,
            )
        },
    )
    monkeypatch.setattr(engine_mod, "get_release", lambda _v=None: fake_rel)

    events: list[tuple[str, object]] = []

    class FakeCarrier:
        def __init__(self, cfg):
            self.cfg = cfg
            self.handle = 424
            self.switch = f"--fury-fp-file-handle={self.handle}"

        def startupinfo(self):
            return {"handle_list": [self.handle]}

        def __enter__(self):
            events.append(("carrier_enter", self.handle))
            return self

        def __exit__(self, *_):
            events.append(("carrier_exit", self.handle))

    class FakeProc:
        def __init__(self, pid: int = 9999):
            self.pid = pid
            self.returncode = None
            self.stderr = None
            self._done = asyncio.Event()

        def terminate(self):
            events.append(("proc_terminate", self.pid))
            self.returncode = 1
            self._done.set()

        def kill(self):
            events.append(("proc_kill", self.pid))
            self.returncode = -9
            self._done.set()

        async def wait(self):
            await self._done.wait()
            return self.returncode

    cdp_proc = FakeProc(pid=1111)

    async def fake_spawn_cdp(*cmd, **kwargs):
        events.append(("spawn", cmd, kwargs.get("startupinfo")))
        # Publish DevToolsActivePort asynchronously
        for a in cmd:
            if a.startswith("--user-data-dir="):
                udd = Path(a.split("=", 1)[1])
                udd.mkdir(parents=True, exist_ok=True)
                (udd / "DevToolsActivePort").write_text(
                    "9222\n/devtools/browser/abc\n", encoding="utf-8"
                )
        return cdp_proc

    class FakeCdpSession:
        async def send(self, method, params=None):
            events.append(("cdp_send", method))
            if method == "Browser.close":
                cdp_proc.returncode = 0
                cdp_proc._done.set()

        async def detach(self):
            events.append(("cdp_detach", True))

    class FakeContext:
        def __init__(self):
            self.pages = []
            self.browser = SimpleNamespace()

        def on(self, *_args):
            return None

        async def close(self):
            return None

    class FakeBrowser:
        def __init__(self):
            self.contexts = [FakeContext()]

        async def new_browser_cdp_session(self):
            return FakeCdpSession()

        async def close(self):
            events.append(("browser_close", True))

    class FakePW:
        def __init__(self):
            self.chromium = SimpleNamespace(connect_over_cdp=self._connect)

        async def _connect(self, url):
            events.append(("connect_over_cdp", url))
            return FakeBrowser()

        async def start(self):
            return self

        async def stop(self):
            return None

    import playwright.async_api as pw_api

    monkeypatch.setattr(engine_mod, "open_windows_fury_carrier", FakeCarrier)
    monkeypatch.setattr(engine_mod.asyncio, "create_subprocess_exec", fake_spawn_cdp)
    monkeypatch.setattr(pw_api, "async_playwright", lambda: FakePW())

    prof_cdp = tmp_path / "win-cdp"
    (prof_cdp / "Default").mkdir(parents=True)
    (prof_cdp / "Default" / "Web Data").write_bytes(b"sqlite")
    persona = Persona(
        seed=39, platform="windows", platform_version="19.0.0", hardware_concurrency=12
    )
    eng = ChromeEngine(
        prof_cdp,
        platform="windows",
        persona=persona,
        version=FURY_159_VERSION,
        executable=exe,
        geoip=False,
        control=True,
    )
    asyncio.run(eng.start())
    try:
        assert "--use-mock-keychain" not in eng.args
        assert "--password-store=basic" not in eng.args
        assert "--do-not-de-elevate" in eng.args
        assert "--remote-debugging-port=0" in eng.args
        assert not any("KeychainKeyProviderUserDataDirProtection" in a for a in eng.args)
        assert ("connect_over_cdp", "http://127.0.0.1:9222") in events
    finally:
        asyncio.run(eng.stop())
    assert ("cdp_send", "Browser.close") in events
    assert cdp_proc.returncode == 0

    # Fail closed on Chrome App-Bound v20 cookies on Windows
    prof_v20 = tmp_path / "win-v20"
    (prof_v20 / "Default" / "Network").mkdir(parents=True)
    import sqlite3

    con = sqlite3.connect(str(prof_v20 / "Default" / "Network" / "Cookies"))
    con.execute("CREATE TABLE cookies (encrypted_value BLOB)")
    con.execute("INSERT INTO cookies VALUES (?)", (b"v20secret",))
    con.commit()
    con.close()
    eng_v20 = ChromeEngine(
        prof_v20,
        platform="windows",
        persona=persona,
        version=FURY_159_VERSION,
        executable=exe,
        geoip=False,
        control=True,
    )
    with pytest.raises(EngineError, match="v20"):
        asyncio.run(eng_v20.start())

    # No-CDP Windows launch + WM_CLOSE graceful exit + fallback when WM_CLOSE posts nothing
    nocdp_proc = FakeProc(pid=2222)

    async def fake_spawn_nocdp(*cmd, **kwargs):
        events.append(("nocdp_spawn", cmd))
        return nocdp_proc

    def fake_post_close(pid):
        events.append(("post_close", pid))
        nocdp_proc.returncode = 0
        nocdp_proc._done.set()
        return True

    monkeypatch.setattr(engine_mod.asyncio, "create_subprocess_exec", fake_spawn_nocdp)
    monkeypatch.setattr(engine_mod, "has_visible_window", lambda pid: pid == 2222)
    monkeypatch.setattr(engine_mod, "post_close_windows", fake_post_close)
    eng_nc = ChromeEngine(
        tmp_path / "win-nocdp",
        platform="windows",
        persona=persona,
        version=FURY_159_VERSION,
        executable=exe,
        geoip=False,
        control=False,
    )
    asyncio.run(eng_nc.start())
    asyncio.run(eng_nc.stop())
    assert ("post_close", 2222) in events
    assert eng_nc.native_stop_forced is False
    assert eng_nc.native_exit_code == 0

    # Forced fallback when post_close_windows returns False
    stuck_proc = FakeProc(pid=3333)

    async def fake_spawn_stuck(*_cmd, **_kwargs):
        return stuck_proc

    monkeypatch.setattr(engine_mod.asyncio, "create_subprocess_exec", fake_spawn_stuck)
    monkeypatch.setattr(engine_mod, "has_visible_window", lambda pid: pid == 3333)
    monkeypatch.setattr(engine_mod, "post_close_windows", lambda _pid: False)
    eng_stuck = ChromeEngine(
        tmp_path / "win-stuck",
        platform="windows",
        persona=persona,
        version=FURY_159_VERSION,
        executable=exe,
        geoip=False,
        control=False,
    )
    asyncio.run(eng_stuck.start())
    asyncio.run(eng_stuck.stop())
    assert ("proc_terminate", 3333) in events
    assert eng_stuck.native_stop_forced is True

    # Failed CDP startup before Browser.close skips the 5s wait and escalates immediately.
    monkeypatch.setattr(engine_mod, "_NATIVE_FURY_GRACEFUL_STOP_TIMEOUT", 5.0)
    monkeypatch.setattr(engine_mod, "_NATIVE_FURY_FORCE_TERM_TIMEOUT", 0.02)
    monkeypatch.setattr(engine_mod, "post_close_windows", lambda _pid: False)
    orphan_proc = FakeProc(pid=4444)
    eng_orphan = ChromeEngine(
        tmp_path / "win-orphan",
        platform="windows",
        persona=persona,
        version=FURY_159_VERSION,
        executable=exe,
        geoip=False,
        control=True,
    )
    eng_orphan._cdp_browser_proc = orphan_proc  # type: ignore[assignment]
    asyncio.run(asyncio.wait_for(eng_orphan.stop(), timeout=0.5))
    assert ("proc_terminate", 4444) in events

    # Empty DevToolsActivePort file during startup is retried instead of raising IndexError.
    retry_proc = FakeProc(pid=5555)
    poll_count = {"n": 0}
    real_read_text = Path.read_text

    def flaky_read_text(self: Path, *a, **kw):
        if self.name == "DevToolsActivePort":
            poll_count["n"] += 1
            if poll_count["n"] == 1:
                return ""
            return "9333\n/devtools/browser/xyz\n"
        return real_read_text(self, *a, **kw)

    async def fake_spawn_empty(*cmd, **kwargs):
        for a in cmd:
            if a.startswith("--user-data-dir="):
                udd = Path(a.split("=", 1)[1])
                udd.mkdir(parents=True, exist_ok=True)
                (udd / "DevToolsActivePort").write_text("", encoding="utf-8")
        return retry_proc

    monkeypatch.setattr(engine_mod.asyncio, "create_subprocess_exec", fake_spawn_empty)
    monkeypatch.setattr(Path, "read_text", flaky_read_text)
    prof_retry = tmp_path / "win-retry"
    (prof_retry / "Default").mkdir(parents=True)
    (prof_retry / "Default" / "Web Data").write_bytes(b"sqlite")
    eng_retry = ChromeEngine(
        prof_retry,
        platform="windows",
        persona=persona,
        version=FURY_159_VERSION,
        executable=exe,
        geoip=False,
        control=True,
    )
    asyncio.run(eng_retry.start())
    asyncio.run(eng_retry.stop())
    assert poll_count["n"] >= 2
    assert ("connect_over_cdp", "http://127.0.0.1:9333") in events
