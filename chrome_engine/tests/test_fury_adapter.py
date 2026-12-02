"""Unit tests for chrome_engine.fury and ChromeEngine Fury 158 adapter integration."""

from __future__ import annotations

import asyncio
import json
import stat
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
    win = Persona(seed=3, platform="windows", platform_version="15.0.0", hardware_concurrency=8)
    with pytest.raises(ValueError, match="macos personas only"):
        fury_mod.build_fury_config(win, webrtc_policy=engine_mod.WEBRTC_POLICY_PROXY)

    edge_legacy = Persona(
        seed=3, platform="macos", platform_version="15.6.1", brand="Edge", hardware_concurrency=8
    )
    with pytest.raises(ValueError, match="Unsupported Fury WebRTC policy"):
        fury_mod.build_fury_config(edge_legacy, webrtc_policy="default")

    cfg = fury_mod.build_fury_config(edge_legacy, webrtc_policy=engine_mod.WEBRTC_POLICY_DIRECT)
    assert "Edg/158.0.0.0" in cfg["navigator"]["userAgent"]
    assert any(b.startswith("Microsoft Edge/") for b in cfg["clientHints"]["brands"])
    assert cfg["screen"]["width"] > 0 and cfg["screen"]["height"] > 0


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
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({"0" * 64}))
    profile = tmp_path / "prof"
    eng = ChromeEngine(
        profile, platform="macos", version=FURY_158_VERSION, executable=exe, geoip=False
    )
    with pytest.raises(EngineError, match="Bundle digest mismatch"):
        asyncio.run(eng.start())

    # Even with a valid Fury digest, an unbound (default 148) launch must reject Fury.app.
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({digest}))
    eng_default = ChromeEngine(profile, platform="macos", executable=exe, geoip=False)
    with pytest.raises(EngineError, match="does not match non-Fury release"):
        asyncio.run(eng_default.start())


def test_chrome_engine_fury_start_defense_in_depth_and_cleanup(tmp_path, monkeypatch):
    exe, digest = _make_fake_fury_app(tmp_path)
    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(fury_mod, "host_platform", lambda: "macos")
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
    monkeypatch.setattr(cores, "_host_asset", lambda _e, rel: rel.assets["macos"])
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))
    monkeypatch.setattr(cores.fetch, "installed_release", lambda _rel, _home: inert)
    with pytest.raises(cores.CoreError, match="does not match Fury.app"):
        cores.bound_executable("chrome", FURY_158_VERSION, allow_unreleased=True)

    # Engine boundary with explicit executable OR installed_executable must fail before touching profile files.
    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(fury_mod, "host_platform", lambda: "macos")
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


def test_p1_2_default_unbound_managed_paths_and_core_manager_reject_mismatched_fury(
    tmp_path, monkeypatch
):
    from chrome_engine.release import DEFAULT_VERSION
    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import cookie_tool
    from src.services.browser.launcher import BrowserLauncher
    from src.services.profile import manager

    fury_exe, digest = _make_fake_fury_app(tmp_path)
    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(fury_mod, "host_platform", lambda: "macos")
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({digest}))

    # 1. Unbound ChromeEngine (default 148) rejects verified Fury.app before profile writes/Playwright.
    monkeypatch.setattr(engine_mod.fetch, "installed_executable", lambda _v=None: fury_exe)
    prof_eng = tmp_path / "prof-unbound-engine"
    eng = ChromeEngine(prof_eng, platform="macos", geoip=False)
    with pytest.raises(EngineError, match="does not match non-Fury release"):
        asyncio.run(eng.start())
    assert not (prof_eng / "Default" / "Preferences").exists()
    assert not (prof_eng / "chrome_persona.json").exists()

    # 2. Unbound chrome_engine.runner fails closed on mismatched Fury.app before data_dir creation,
    # import-journal retirement, or Playwright.
    missing_data_dir = tmp_path / "uncreated-data"
    monkeypatch.setattr(chrome_runner, "DATA_DIR", str(missing_data_dir))
    monkeypatch.setattr(chrome_runner, "_read_profile_extra", lambda _n: {})
    monkeypatch.setattr(chrome_runner.fetch, "installed_executable", lambda _v=None: fury_exe)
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
        "LAUNCH_FAILED:" in line and "does not match non-Fury release" in line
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
        "LAUNCH_FAILED:" in line and "does not match non-Fury release" in line
        for line in runner_logs
    ), runner_logs
    assert journal_path.is_file(), "runner must verify executable before retiring import journals"
    assert not (prof_dir / "Default" / "Preferences").exists()
    assert not (prof_dir / "chrome_persona.json").exists()

    # 3. Unbound cookie_tool._open / _run forwards DEFAULT_VERSION and fails closed before journal cleanup.
    opened = cookie_tool._open(str(prof_dir), "macos", "chrome")
    assert opened._version == DEFAULT_VERSION
    monkeypatch.chdir(tmp_path)
    with pytest.raises(EngineError, match="does not match non-Fury release"):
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

    # 4. Non-Fury Core Manager bound_executable + backup_and_apply reject Fury.app before backup/save.
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path / "staging"))
    monkeypatch.setenv("FOXPROFILE_CORE_BACKUP_HOME", str(tmp_path / "backups"))
    monkeypatch.setattr(cores, "_host_asset", lambda _e, rel: rel.assets["macos"])
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))
    monkeypatch.setattr(cores.fetch, "installed_release", lambda _rel, _home: fury_exe)
    with pytest.raises(cores.CoreError, match="does not match non-Fury release"):
        cores.bound_executable("chrome", DEFAULT_VERSION)

    bl = BrowserLauncher()
    with pytest.raises(cores.CoreError, match="does not match non-Fury release"):
        cores.backup_and_apply(
            pm,
            bl,
            prof_name,
            "chrome",
            DEFAULT_VERSION,
            confirm_backup=True,
            confirm_apply=True,
        )
    assert pm.profiles[prof_name].core_version is None
    assert not list((tmp_path / "backups").glob("core-*"))

    # 5. Clean staged 148 target + mismatched default recovery-source must STILL fail before backup/receipt.
    staged_148_exe = _make_fake_chromium_148_app(tmp_path / "staging" / "chrome" / DEFAULT_VERSION)
    monkeypatch.setattr(
        cores.fetch,
        "installed_release",
        lambda rel, _home: staged_148_exe if rel.version == DEFAULT_VERSION else None,
    )
    monkeypatch.setattr(cores.fetch, "installed_executable", lambda _v=None: fury_exe)
    store_before = profiles_file.read_bytes()
    with pytest.raises(cores.CoreError, match="does not match non-Fury release"):
        cores.backup_and_apply(
            pm,
            bl,
            prof_name,
            "chrome",
            DEFAULT_VERSION,
            confirm_backup=True,
            confirm_apply=True,
        )
    assert pm.profiles[prof_name].core_version is None
    assert profiles_file.read_bytes() == store_before
    assert not list((tmp_path / "backups").glob("core-*"))

    # 6. Positive controls: clean default 148 passes resolve_verified_executable & backup_and_apply.
    clean_148_exe = _make_fake_chromium_148_app(tmp_path / "default-148")
    monkeypatch.setattr(engine_mod.fetch, "installed_executable", lambda _v=None: clean_148_exe)
    monkeypatch.setattr(cores.fetch, "installed_executable", lambda _v=None: clean_148_exe)
    resolved_exe, resolved_digest = ChromeEngine(
        prof_dir, platform="macos", geoip=False
    ).resolve_verified_executable()
    assert resolved_exe == clean_148_exe
    assert resolved_digest is None
    ok_res = cores.backup_and_apply(
        pm,
        bl,
        prof_name,
        "chrome",
        DEFAULT_VERSION,
        confirm_backup=True,
        confirm_apply=True,
    )
    assert ok_res["applied"] is True
    assert pm.profiles[prof_name].core_version == DEFAULT_VERSION
    assert Path(ok_res["backup_path"]).is_file()


def test_p1_2_two_selection_changed_marker_leaves_import_journal_untouched(tmp_path, monkeypatch):
    from src.core import config
    from src.models.profile import Profile
    from src.services.browser import cookie_tool
    from src.services.profile import manager

    clean_148_exe = _make_fake_chromium_148_app(tmp_path / "clean-148")
    fury_exe, digest = _make_fake_fury_app(tmp_path)
    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(fury_mod, "host_platform", lambda: "macos")
    monkeypatch.setattr(fury_mod, "FURY_BUNDLES", frozenset({digest}))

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

    # 1. Runner: first call (ensure_installed) sees clean 148, second call (_start) sees Fury.
    # Storage prep / journal retirement must wait until final verification and NOT run on failure.
    seq = iter([clean_148_exe, fury_exe])
    monkeypatch.setattr(
        engine_mod.fetch, "installed_executable", lambda _v=None: next(seq, fury_exe)
    )
    runner_logs: list[str] = []
    monkeypatch.setattr(chrome_runner, "_say", runner_logs.append)
    rc = asyncio.run(chrome_runner.run_browser(prof_name, "None", "macos"))
    assert rc == 1
    assert any(
        "LAUNCH_FAILED:" in line and "does not match non-Fury release" in line
        for line in runner_logs
    ), runner_logs
    assert journal_path.is_file(), "two-selection runner mismatch must preserve import journal"
    assert not (prof_dir / "Default" / "Preferences").exists()

    # 2. Cookie tool: single authoritative selection inside _start() sees changed marker -> Fury,
    # fails closed before retiring the journal.
    selections: list[Path] = []

    def _select_changed(_v=None) -> Path:
        selections.append(fury_exe)
        return fury_exe

    monkeypatch.setattr(engine_mod.fetch, "installed_executable", _select_changed)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(EngineError, match="does not match non-Fury release"):
        asyncio.run(cookie_tool._run("export", prof_name, "macos", [], "chrome"))
    assert len(selections) == 1
    assert journal_path.is_file(), "cookie_tool must preserve journal on changed selection"

    # 3. Positive control: consistent clean 148 verifies first, THEN retires the resolved journal.
    monkeypatch.setattr(engine_mod.fetch, "installed_executable", lambda _v=None: clean_148_exe)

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
            await asyncio.sleep(0.03)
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
        async with ChromeEngine(tmp_path / "prof-immediate", platform="macos", geoip=False):
            pytest.fail("ChromeEngine should fail on immediate spawn error")

    asyncio.run(exercise(run_engine))


def test_build_fury_args_disables_macos_cookie_wipe_and_merges_extra_features():
    mac = Persona(seed=301, platform="macos", platform_version="15.6.1", hardware_concurrency=8)

    default_args = fury_mod.build_fury_args(mac)
    assert (
        "--disable-features=KeychainKeyProviderUserDataDirProtection,DeviceBoundSessions"
        in default_args
    )

    merged_args = fury_mod.build_fury_args(
        mac,
        extra_args=("--disable-features=DeviceBoundSessions,CustomFlag", "--mute-audio"),
    )
    disable_flags = [a for a in merged_args if a.startswith("--disable-features=")]
    assert disable_flags == [
        "--disable-features=KeychainKeyProviderUserDataDirProtection,DeviceBoundSessions,CustomFlag"
    ]
    assert "--mute-audio" in merged_args
