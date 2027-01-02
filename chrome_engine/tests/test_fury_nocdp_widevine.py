"""Unit and live tests for Fury 158 macOS WidevineCdm auto-staging and No-CDP native launch."""

from __future__ import annotations

import asyncio
import json
import os
import queue
import shlex
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from chrome_engine import engine as engine_mod
from chrome_engine import fury as fury_mod
from chrome_engine.engine import ChromeEngine, EngineError
from chrome_engine.native_bundle import bundle_sha256
from chrome_engine.persona import Persona
from chrome_engine.release import FURY_158_VERSION
from chrome_engine.tests.servers import Origin


def _isolated_fury_env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("RONCPROFILE_", "FOXPROFILE_"))}
    env["RONCPROFILE_IGNORE_DOTENV"] = "1"
    env["FOXPROFILE_IGNORE_DOTENV"] = "1"
    env.update(overrides)
    return env


def _mac_persona(seed: int = 15) -> Persona:
    return Persona(
        seed=seed,
        platform="macos",
        brand="Chrome",
        hardware_concurrency=8,
        platform_version="15.5.0",
        screen_width=2240,
        screen_height=1260,
        avail_height=1159,
        avail_top=25,
        color_depth=30,
        device_scale_factor=2.0,
        color_scheme="light",
        timezone="America/New_York",
        locale="en-US",
    )


def _widevine_manifest_dict(
    version: str,
    *,
    plat: str = "mac_arm64",
    interface_versions: str = "10",
    codecs: str = "vp8,vp09,avc1,av01",
    minimum_chrome_version: str = "68.0.3430.0",
) -> dict[str, object]:
    arch = "arm64" if plat == "mac_arm64" else "x64"
    return {
        "manifest_version": 2,
        "name": "Widevine Content Decryption Module",
        "version": version,
        "minimum_chrome_version": minimum_chrome_version,
        "x-cdm-module-versions": "4",
        "x-cdm-interface-versions": interface_versions,
        "x-cdm-host-versions": "10,11",
        "x-cdm-codecs": codecs,
        "x-cdm-persistent-license-support": False,
        "x-cdm-supported-encryption-schemes": ["cenc", "cbcs"],
        "platforms": [
            {"os": "mac", "arch": arch, "sub_package_path": f"_platform_specific/{plat}/"}
        ],
    }


def _make_minimal_macho_widevine_dylib(cputype: int = 0x0100000C, tag: bytes = b"") -> bytes:
    syms = b"\x00_CreateCdmInstance\x00_InitializeCdmModule_4\x00" + tag + b"\x00"
    sizeofcmds = 72
    total_size = 32 + sizeofcmds + len(syms)
    hdr = struct.pack("<IIIIIIII", 0xFEEDFACF, cputype, 0, 6, 1, sizeofcmds, 0, 0)
    seg = struct.pack(
        "<II16sQQQQIIII",
        0x19,
        72,
        b"__TEXT",
        0,
        4096,
        0,
        total_size,
        5,
        5,
        0,
        0,
    )
    return hdr + seg + syms


def _fake_chrome_bundle(
    root: Path,
    chrome_versions: list[str],
    *,
    plat: str = "mac_arm64",
    cdm_version: str = "4.10.2891.0",
    with_sig: bool = True,
) -> Path:
    cputype = 0x0100000C if plat == "mac_arm64" else 0x01000007
    chrome = root / "Google Chrome.app"
    versions_dir = (
        chrome / "Contents" / "Frameworks" / "Google Chrome Framework.framework" / "Versions"
    )
    versions_dir.mkdir(parents=True, exist_ok=True)
    for ver in chrome_versions:
        wv = versions_dir / ver / "Libraries" / "WidevineCdm"
        plat_dir = wv / "_platform_specific" / plat
        plat_dir.mkdir(parents=True, exist_ok=True)
        (wv / "manifest.json").write_text(
            json.dumps(_widevine_manifest_dict(cdm_version, plat=plat)),
            encoding="utf-8",
        )
        (plat_dir / "libwidevinecdm.dylib").write_bytes(
            _make_minimal_macho_widevine_dylib(cputype, tag=b"cdm-binary-" + ver.encode("utf-8"))
        )
        if with_sig:
            (plat_dir / "libwidevinecdm.dylib.sig").write_bytes(b"sig-" + ver.encode("utf-8"))
    return chrome


def test_find_system_widevine_cdm_newest_version_and_validation(tmp_path, monkeypatch):
    monkeypatch.setattr(fury_mod, "_verify_widevine_codesign", lambda _p: True)
    chrome = _fake_chrome_bundle(
        tmp_path,
        ["158.0.8127.9", "158.0.8127.108"],
        plat="mac_arm64",
        cdm_version="4.10.3112.0",
    )
    versions_dir = (
        chrome / "Contents" / "Frameworks" / "Google Chrome Framework.framework" / "Versions"
    )
    (versions_dir / "Current").symlink_to("158.0.8127.9")
    (versions_dir / "bad_dir").mkdir()

    src = fury_mod.find_system_widevine_cdm(chrome_candidates=[chrome], platform_dir="mac_arm64")
    assert src is not None
    assert src.version == "4.10.3112.0"
    assert src.platform_dir == "mac_arm64"
    assert b"158.0.8127.108" in src.library_path.read_bytes()
    assert src.sig_path is not None

    # Wrong arch / missing Chrome / bad manifest version return None cleanly.
    assert (
        fury_mod.find_system_widevine_cdm(chrome_candidates=[chrome], platform_dir="mac_x64")
        is None
    )
    assert fury_mod.find_system_widevine_cdm(chrome_candidates=[tmp_path / "Missing.app"]) is None

    bad_manifest = versions_dir / "158.0.8127.108" / "Libraries" / "WidevineCdm" / "manifest.json"
    bad_manifest.write_text(json.dumps({"version": "../escape"}), encoding="utf-8")
    # Falls back to 158.0.8127.9 when newer manifest is invalid.
    src2 = fury_mod.find_system_widevine_cdm(chrome_candidates=[chrome], platform_dir="mac_arm64")
    assert src2 is not None and b"158.0.8127.9" in src2.library_path.read_bytes()

    # Incompatible x-cdm-interface-versions and overlong numeric tokens also fall back to 158.0.8127.9.
    for iface, min_chrome in (
        ("999", "68.0.3430.0"),
        ("9" * 5000, "68.0.3430.0"),
        ("10", ("9" * 5000) + ".0.0.0"),
    ):
        bad_manifest.write_text(
            json.dumps(
                _widevine_manifest_dict(
                    "4.10.3112.0",
                    plat="mac_arm64",
                    interface_versions=iface,
                    minimum_chrome_version=min_chrome,
                )
            ),
            encoding="utf-8",
        )
        src3 = fury_mod.find_system_widevine_cdm(
            chrome_candidates=[chrome], platform_dir="mac_arm64"
        )
        assert src3 is not None and b"158.0.8127.9" in src3.library_path.read_bytes()


def test_stage_widevine_into_profile_idempotent_prune_and_symlink_guards(tmp_path, monkeypatch):
    monkeypatch.setattr(fury_mod, "_verify_widevine_codesign", lambda _p: True)
    chrome = _fake_chrome_bundle(
        tmp_path, ["158.0.8127.108"], plat="mac_arm64", cdm_version="4.10.3112.0"
    )
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    # Prior version dirs and non-version dirs are preserved without recursive deletion.
    old_chrome = _fake_chrome_bundle(
        tmp_path / "old_chrome",
        ["158.0.8127.100"],
        plat="mac_arm64",
        cdm_version="4.10.2000.0",
    )
    dest_v1 = fury_mod.stage_widevine_into_profile(
        profile_dir, chrome_candidates=[old_chrome], platform_dir="mac_arm64"
    )
    assert dest_v1 is not None

    unowned_older = profile_dir / "WidevineCdm" / "4.10.1999.0"
    unowned_older.mkdir(parents=True)
    (unowned_older / "manual.txt").write_text("user-owned", encoding="utf-8")
    non_ver = profile_dir / "WidevineCdm" / "notes"
    non_ver.mkdir()

    dest = fury_mod.stage_widevine_into_profile(
        profile_dir, chrome_candidates=[chrome], platform_dir="mac_arm64"
    )
    assert (
        dest
        == profile_dir
        / "WidevineCdm"
        / "4.10.3112.0"
        / "_platform_specific"
        / "mac_arm64"
        / "libwidevinecdm.dylib"
    )
    assert dest.is_file()
    assert (profile_dir / "WidevineCdm" / "4.10.3112.0" / "manifest.json").is_file()
    assert (dest.with_name("libwidevinecdm.dylib.sig")).is_file()
    assert (profile_dir / "WidevineCdm" / "4.10.2000.0").is_dir()
    assert unowned_older.is_dir()
    assert (unowned_older / "manual.txt").read_text(encoding="utf-8") == "user-owned"
    assert non_ver.is_dir()

    # Idempotent rerun keeps existing files untouched.
    mtime_before = dest.stat().st_mtime_ns
    dest2 = fury_mod.stage_widevine_into_profile(
        profile_dir, chrome_candidates=[chrome], platform_dir="mac_arm64"
    )
    assert dest2 == dest
    assert dest.stat().st_mtime_ns == mtime_before

    # Missing manifest triggers re-copy recovery.
    manifest_dest = profile_dir / "WidevineCdm" / "4.10.3112.0" / "manifest.json"
    manifest_dest.unlink()
    fury_mod.stage_widevine_into_profile(
        profile_dir, chrome_candidates=[chrome], platform_dir="mac_arm64"
    )
    assert manifest_dest.is_file()

    # detect_cookie_key_mode() stays happy with staged WidevineCdm present.
    (profile_dir / "Default").mkdir()
    db_path = profile_dir / "Default" / "Cookies"
    con = sqlite3.connect(str(db_path))
    con.execute("CREATE TABLE cookies (encrypted_value BLOB)")
    con.execute("INSERT INTO cookies VALUES (?)", (b"v10secret",))
    con.commit()
    con.close()
    assert fury_mod.detect_cookie_key_mode(profile_dir) == "v10"

    # Symlink rejection (file and directory).
    manifest_dest.unlink()
    manifest_dest.symlink_to(tmp_path / "elsewhere.json")
    with pytest.raises(ValueError, match="symlinked WidevineCdm"):
        fury_mod.stage_widevine_into_profile(
            profile_dir, chrome_candidates=[chrome], platform_dir="mac_arm64"
        )

    link_prof = tmp_path / "link_prof"
    link_prof.symlink_to(profile_dir)
    with pytest.raises(ValueError, match="symlinked profile"):
        fury_mod.stage_widevine_into_profile(
            link_prof, chrome_candidates=[chrome], platform_dir="mac_arm64"
        )


def test_stage_widevine_content_repair_ownership_and_newer_version(tmp_path, monkeypatch):
    monkeypatch.setattr(fury_mod, "_verify_widevine_codesign", lambda _p: True)
    chrome = _fake_chrome_bundle(
        tmp_path / "src_chrome",
        ["158.0.8127.108"],
        plat="mac_arm64",
        cdm_version="4.10.3112.0",
        with_sig=False,
    )
    profile_dir = tmp_path / "prof"
    dest = fury_mod.stage_widevine_into_profile(
        profile_dir, chrome_candidates=[chrome], platform_dir="mac_arm64"
    )
    assert dest is not None
    expected_bytes = dest.read_bytes()
    dest_manifest = profile_dir / "WidevineCdm" / "4.10.3112.0" / "manifest.json"
    dest_sig = dest.with_name("libwidevinecdm.dylib.sig")

    # 1. Stale .sig is removed when source has no .sig even if manifest/lib match.
    dest_sig.write_bytes(b"stale-sig")
    fury_mod.stage_widevine_into_profile(
        profile_dir, chrome_candidates=[chrome], platform_dir="mac_arm64"
    )
    assert not dest_sig.exists()

    # 2. Equal-length 4-byte corruption is detected and repaired.
    corrupted = b"XXXX" + expected_bytes[4:]
    assert len(corrupted) == len(expected_bytes) and corrupted != expected_bytes
    dest.write_bytes(corrupted)
    fury_mod.stage_widevine_into_profile(
        profile_dir, chrome_candidates=[chrome], platform_dir="mac_arm64"
    )
    assert dest.read_bytes() == expected_bytes

    # 3. Interrupted repair invalidates manifest.json first so partial state isn't treated complete.
    dest.write_bytes(corrupted)
    real_copy = fury_mod._atomic_copy_regular

    def _fail_lib_copy(src_p: Path, dst_p: Path, mode: int) -> None:
        if dst_p.name == "libwidevinecdm.dylib":
            raise OSError("simulated disk full")
        real_copy(src_p, dst_p, mode)

    with monkeypatch.context() as fail_mp:
        fail_mp.setattr(fury_mod, "_atomic_copy_regular", _fail_lib_copy)
        with pytest.raises(OSError, match="simulated disk full"):
            fury_mod.stage_widevine_into_profile(
                profile_dir, chrome_candidates=[chrome], platform_dir="mac_arm64"
            )
    assert not dest_manifest.exists()
    fury_mod.stage_widevine_into_profile(
        profile_dir, chrome_candidates=[chrome], platform_dir="mac_arm64"
    )
    assert dest.read_bytes() == expected_bytes and dest_manifest.is_file()

    # 4. Corrupt/unusable newer pre-existing version (e.g. 16-byte stub) is quarantined
    # non-destructively so host component stages cleanly and user files stay intact.
    corrupt_newer = profile_dir / "WidevineCdm" / "4.10.9999.0"
    corrupt_plat = corrupt_newer / "_platform_specific" / "mac_arm64"
    corrupt_plat.mkdir(parents=True)
    (corrupt_plat / "libwidevinecdm.dylib").write_bytes(b"\xcf\xfa\xed\xfe0123456789ab")
    (corrupt_newer / "manifest.json").write_text(
        json.dumps({"version": "4.10.9999.0"}), encoding="utf-8"
    )
    (corrupt_newer / "diagnostic.txt").write_text("keep-me", encoding="utf-8")
    chosen_after_corrupt = fury_mod.stage_widevine_into_profile(
        profile_dir, chrome_candidates=[chrome], platform_dir="mac_arm64"
    )
    assert chosen_after_corrupt == dest
    assert not corrupt_newer.exists()
    assert (profile_dir / "WidevineCdm" / "4.10.9999.0.invalid" / "diagnostic.txt").read_text(
        encoding="utf-8"
    ) == "keep-me"

    # 5. Genuinely valid Mach-O newer version with valid codesign + compatible manifest is preserved;
    # incompatible manifest metadata (e.g. x-cdm-interface-versions=999 / bad codecs / future Chrome)
    # or failing codesign quarantines non-destructively so host component stages cleanly.
    valid_macho = _make_minimal_macho_widevine_dylib()
    newer_ver_dir = profile_dir / "WidevineCdm" / "4.10.9999.0"
    newer_plat = newer_ver_dir / "_platform_specific" / "mac_arm64"
    newer_plat.mkdir(parents=True)
    newer_lib = newer_plat / "libwidevinecdm.dylib"
    newer_lib.write_bytes(valid_macho)
    (newer_ver_dir / "manifest.json").write_text(
        json.dumps(_widevine_manifest_dict("4.10.9999.0", plat="mac_arm64")),
        encoding="utf-8",
    )
    (newer_ver_dir / "diagnostic.txt").write_text("keep-manifest-test", encoding="utf-8")
    monkeypatch.setattr(fury_mod, "_verify_widevine_codesign", lambda _p: True)
    chosen = fury_mod.stage_widevine_into_profile(
        profile_dir, chrome_candidates=[chrome], platform_dir="mac_arm64"
    )
    assert chosen == newer_lib
    assert newer_lib.read_bytes() == valid_macho

    # Overlong trailing token alongside valid "10" still preserves compatible newer dir without ValueError.
    (newer_ver_dir / "manifest.json").write_text(
        json.dumps(
            _widevine_manifest_dict(
                "4.10.9999.0", plat="mac_arm64", interface_versions="10," + ("9" * 5000)
            )
        ),
        encoding="utf-8",
    )
    assert (
        fury_mod.stage_widevine_into_profile(
            profile_dir, chrome_candidates=[chrome], platform_dir="mac_arm64"
        )
        == newer_lib
    )

    for bad_idx, bad_manifest in enumerate(
        (
            _widevine_manifest_dict("4.10.9999.0", plat="mac_arm64", interface_versions="999"),
            _widevine_manifest_dict("4.10.9999.0", plat="mac_arm64", interface_versions="9" * 5000),
            _widevine_manifest_dict("4.10.9999.0", plat="mac_arm64", codecs="unknowncodec"),
            _widevine_manifest_dict(
                "4.10.9999.0", plat="mac_arm64", minimum_chrome_version="999.0.0.0"
            ),
            _widevine_manifest_dict(
                "4.10.9999.0", plat="mac_arm64", minimum_chrome_version=("9" * 5000) + ".0.0.0"
            ),
        ),
        start=1,
    ):
        compat_dir = profile_dir / "WidevineCdm" / "4.10.9999.0"
        compat_plat = compat_dir / "_platform_specific" / "mac_arm64"
        compat_plat.mkdir(parents=True, exist_ok=True)
        (compat_plat / "libwidevinecdm.dylib").write_bytes(valid_macho)
        (compat_dir / "manifest.json").write_text(json.dumps(bad_manifest), encoding="utf-8")
        (compat_dir / "diagnostic.txt").write_text(f"keep-{bad_idx}", encoding="utf-8")
        chosen_bad_meta = fury_mod.stage_widevine_into_profile(
            profile_dir, chrome_candidates=[chrome], platform_dir="mac_arm64"
        )
        assert chosen_bad_meta == dest
        assert not compat_dir.exists()
        quarantined = profile_dir / "WidevineCdm" / f"4.10.9999.0.invalid.{bad_idx}"
        assert (quarantined / "diagnostic.txt").read_text(encoding="utf-8") == f"keep-{bad_idx}"

    # Re-create valid newer dir and verify failing codesign quarantines it safely.
    newer_plat.mkdir(parents=True)
    newer_lib.write_bytes(valid_macho)
    (newer_ver_dir / "manifest.json").write_text(
        json.dumps(_widevine_manifest_dict("4.10.9999.0", plat="mac_arm64")),
        encoding="utf-8",
    )
    monkeypatch.setattr(fury_mod, "_verify_widevine_codesign", lambda p: p != newer_lib)
    chosen_after_bad_sig = fury_mod.stage_widevine_into_profile(
        profile_dir, chrome_candidates=[chrome], platform_dir="mac_arm64"
    )
    assert chosen_after_bad_sig == dest
    assert not newer_ver_dir.exists()
    assert (profile_dir / "WidevineCdm" / "4.10.9999.0.invalid.6").is_dir()

    # 6. Same-version in-place repair -> upgrade regression: repairing pre-existing unowned
    # 4.10.1.0 with an unrelated diagnostic file and then upgrading to 4.10.2.0 keeps diagnostic.txt.
    monkeypatch.setattr(fury_mod, "_verify_widevine_codesign", lambda _p: True)
    prof_repair = tmp_path / "prof_repair"
    v1_dir = prof_repair / "WidevineCdm" / "4.10.1.0"
    v1_plat = v1_dir / "_platform_specific" / "mac_arm64"
    v1_plat.mkdir(parents=True)
    (v1_plat / "libwidevinecdm.dylib").write_bytes(b"corrupt-preexisting")
    (v1_dir / "manifest.json").write_text(
        json.dumps(_widevine_manifest_dict("4.10.1.0", plat="mac_arm64")),
        encoding="utf-8",
    )
    (v1_dir / "diagnostic.txt").write_text("unrelated-user-file", encoding="utf-8")

    chrome_v1 = _fake_chrome_bundle(
        tmp_path / "chrome_v1", ["158.0.8127.101"], plat="mac_arm64", cdm_version="4.10.1.0"
    )
    repaired = fury_mod.stage_widevine_into_profile(
        prof_repair, chrome_candidates=[chrome_v1], platform_dir="mac_arm64"
    )
    assert repaired == v1_plat / "libwidevinecdm.dylib"
    assert not (v1_dir / ".ronc-staged").exists()
    assert (v1_dir / "diagnostic.txt").read_text(encoding="utf-8") == "unrelated-user-file"

    chrome_v2 = _fake_chrome_bundle(
        tmp_path / "chrome_v2", ["158.0.8127.120"], plat="mac_arm64", cdm_version="4.10.2.0"
    )
    upgraded = fury_mod.stage_widevine_into_profile(
        prof_repair, chrome_candidates=[chrome_v2], platform_dir="mac_arm64"
    )
    assert upgraded is not None and "4.10.2.0" in str(upgraded)
    assert (v1_dir / "diagnostic.txt").read_text(encoding="utf-8") == "unrelated-user-file"


def test_disable_component_update_scoped_to_macos_fury_playwright(tmp_path, monkeypatch):
    from chrome_engine import search as search_mod

    assert "--disable-component-update" not in engine_mod.IGNORED_DEFAULT_ARGS

    captured_ignores: list[list[str]] = []

    class _FakeBrowserContext:
        pages: list[object] = []

        def on(self, *_a, **_k) -> None:
            pass

        async def close(self) -> None:
            pass

    class _FakeChromium:
        async def launch_persistent_context(self, *_a, **kwargs):
            captured_ignores.append(list(kwargs.get("ignore_default_args") or ()))
            return _FakeBrowserContext()

    class _FakePlaywright:
        def __init__(self):
            self.chromium = _FakeChromium()

        async def stop(self) -> None:
            pass

    async def _fake_start_pw(_factory):
        return _FakePlaywright()

    async def _noop_search(_ctx) -> None:
        pass

    stub_exe = tmp_path / "Chromium"
    stub_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    stub_exe.chmod(0o755)
    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(engine_mod, "_start_playwright", _fake_start_pw)
    monkeypatch.setattr(search_mod, "initialize_search", _noop_search)
    monkeypatch.setattr(engine_mod, "is_verified_fury_bundle", lambda *_a, **_k: False)
    monkeypatch.setattr(engine_mod, "_has_verified_native_realms", lambda *_a, **_k: True)
    monkeypatch.setattr(engine_mod, "_has_verified_apple_silicon_026", lambda *_a, **_k: True)
    monkeypatch.setattr(engine_mod, "_has_verified_locale_speech_font_027", lambda *_a, **_k: True)

    # Legacy Chromium (non-Fury) keeps Playwright's --disable-component-update untouched.
    monkeypatch.setattr(
        ChromeEngine,
        "resolve_verified_executable",
        lambda self: (stub_exe, None),
    )
    eng_legacy = ChromeEngine(
        tmp_path / "legacy_prof",
        platform="macos",
        persona=_mac_persona(),
        executable=stub_exe,
        version="148.0.7778.215",
        geoip=False,
        headless=False,
        stealth_js=False,
    )
    asyncio.run(eng_legacy.start())
    asyncio.run(eng_legacy.stop())
    assert "--disable-component-update" not in captured_ignores[-1]

    # Verified macOS Fury Playwright launch strips --disable-component-update.
    monkeypatch.setattr(engine_mod.sys, "platform", "darwin")
    monkeypatch.setattr(
        ChromeEngine,
        "resolve_verified_executable",
        lambda self: (stub_exe, "stub-digest"),
    )
    monkeypatch.setattr(
        engine_mod,
        "prepare_fury_launch",
        lambda exe, _cfg: type(
            "_W", (), {"script_path": exe, "cleanup": staticmethod(lambda: None)}
        )(),
    )
    monkeypatch.setattr(engine_mod, "stage_widevine_into_profile", lambda *_a, **_k: None)
    eng_fury = ChromeEngine(
        tmp_path / "fury_prof",
        platform="macos",
        persona=_mac_persona(),
        executable=stub_exe,
        version=FURY_158_VERSION,
        geoip=False,
        headless=False,
        control=True,
        stealth_js=False,
    )
    asyncio.run(eng_fury.start())
    asyncio.run(eng_fury.stop())
    assert "--disable-component-update" in captured_ignores[-1]


def test_build_native_fury_args_switches_and_url_validation(tmp_path):
    p = _mac_persona()
    prof = tmp_path / "prof"
    args_proxied = fury_mod.build_native_fury_args(
        p,
        prof,
        proxy_url="http://127.0.0.1:8888",
        sandbox=True,
        restore_last_session=False,
        startup_urls=("https://example.com/a",),
        disable_keychain_udir_protection=True,
    )
    assert f"--user-data-dir={prof}" in args_proxied
    assert "--use-mock-keychain" in args_proxied
    assert "--password-store=basic" in args_proxied
    assert "--disable-breakpad" in args_proxied
    assert "--disable-search-engine-choice-screen" in args_proxied
    for removed_flag in (
        "--disable-background-networking",
        "--disable-field-trial-config",
        "--disable-domain-reliability",
        "--safebrowsing-disable-auto-update",
    ):
        assert removed_flag not in args_proxied
    assert "--disable-quic" in args_proxied
    assert "--restore-last-session" not in args_proxied
    assert "--disable-component-update" not in args_proxied
    assert "--enable-automation" not in args_proxied
    assert not any(a.startswith("--remote-debugging") for a in args_proxied)
    assert f"--disable-features={fury_mod.FURY_V10_KEYCHAIN_FEATURE}" in args_proxied
    assert args_proxied[-1] == "https://example.com/a"

    # Direct (no proxy), v11 cookies, sandbox=False, restore_last_session=True drops startup_urls.
    args_restore = fury_mod.build_native_fury_args(
        p,
        prof,
        proxy_url=None,
        sandbox=False,
        restore_last_session=True,
        startup_urls=("https://example.com/ignored",),
        disable_keychain_udir_protection=False,
    )
    for removed_flag in (
        "--disable-background-networking",
        "--disable-field-trial-config",
        "--disable-domain-reliability",
        "--safebrowsing-disable-auto-update",
    ):
        assert removed_flag not in args_restore
    assert "--disable-quic" not in args_restore
    assert "--no-sandbox" in args_restore
    assert "--restore-last-session" in args_restore
    assert "https://example.com/ignored" not in args_restore
    assert not any(a.startswith("--disable-features=") for a in args_restore)

    # Guest strips restore_last_session and startup_urls.
    args_guest = fury_mod.build_native_fury_args(
        p,
        prof,
        extra_args=("--guest",),
        restore_last_session=True,
        startup_urls=("https://example.com/",),
    )
    assert "--guest" in args_guest
    assert "--restore-last-session" not in args_guest
    assert "https://example.com/" not in args_guest

    for bad_url in ("--evil-flag", "-p", "file:///etc/passwd", "javascript:alert(1)", "https://"):
        with pytest.raises(ValueError, match="startup URL"):
            fury_mod.build_native_fury_args(p, prof, startup_urls=(bad_url,))


def test_build_fury_config_netinfo_is_deterministic_realistic_and_varies_across_seeds():
    seen: set[tuple[float, int]] = set()
    for seed in range(1, 32):
        p = _mac_persona(seed=seed)
        cfg1 = fury_mod.build_fury_config(p, webrtc_policy="default_public_interface_only")
        cfg2 = fury_mod.build_fury_config(p, webrtc_policy="default_public_interface_only")
        net = cfg1["netinfo"]
        assert net == cfg2["netinfo"]
        assert net["effectiveType"] == "4g"
        assert net["saveData"] is False
        assert net["rtt"] in (50, 100)
        assert 0 < net["downlink"] <= 10.0
        assert round(net["downlink"] * 20) == net["downlink"] * 20
        seen.add((net["downlink"], net["rtt"]))
    assert len(seen) > 1
    assert (5.5, 150) not in seen


def _make_valid_snss_v3(
    *,
    include_nav: bool = True,
    include_marker: bool = True,
    url: str = "https://example.test/",
    tab_id: int = 1,
    nav_idx: int = 0,
) -> bytes:
    buf = bytearray(b"SNSS")
    buf.extend((3).to_bytes(4, "little"))
    if include_nav:
        url_bytes = url.encode("utf-8")
        pickle_body = bytearray()
        pickle_body.extend(struct.pack("<iiI", tab_id, nav_idx, len(url_bytes)))
        pickle_body.extend(url_bytes)
        pickle_body.extend(b"\x00" * (((len(url_bytes) + 3) & ~3) - len(url_bytes)))
        pickle_body.extend(struct.pack("<I", 0))
        pickle_body.extend(struct.pack("<I", 0))
        pickle_body.extend(struct.pack("<i", 0))
        pickle = struct.pack("<I", len(pickle_body)) + bytes(pickle_body)
        payload = bytes([6]) + pickle
        buf.extend(len(payload).to_bytes(2, "little"))
        buf.extend(payload)
    if include_marker:
        buf.extend((1).to_bytes(2, "little"))
        buf.append(255)
    return bytes(buf)


def test_forget_unclean_exit_and_has_native_session(tmp_path):
    prof = tmp_path / "prof"
    sub = prof / "Default"
    sub.mkdir(parents=True)
    prefs = sub / "Preferences"

    # Crashed -> Normal + exited_cleanly=True.
    prefs.write_text(json.dumps({"profile": {"exit_type": "Crashed", "exited_cleanly": False}}))
    assert fury_mod.forget_unclean_exit(prof, subprofile="Default") is True
    updated = json.loads(prefs.read_text(encoding="utf-8"))
    assert updated["profile"]["exit_type"] == "Normal"
    assert updated["profile"]["exited_cleanly"] is True

    # Already Normal -> untouched (mtime preserved).
    mtime_before = prefs.stat().st_mtime_ns
    assert fury_mod.forget_unclean_exit(prof, subprofile="Default") is False
    assert prefs.stat().st_mtime_ns == mtime_before

    # Symlink Preferences -> ignored cleanly.
    other = tmp_path / "other.json"
    other.write_text(json.dumps({"profile": {"exit_type": "Crashed"}}))
    prefs.unlink()
    prefs.symlink_to(other)
    assert fury_mod.forget_unclean_exit(prof, subprofile="Default") is False
    assert json.loads(other.read_text())["profile"]["exit_type"] == "Crashed"

    assert fury_mod.has_native_session(prof, subprofile="Default") is False
    sess = sub / "Sessions"
    sess.mkdir()
    assert fury_mod.has_native_session(prof, subprofile="Default") is False

    # Empty Session_*/Tabs_*, valid SNSS in Tabs_*, header-only, truncated, marker-only,
    # nav-only, and framed-but-malformed cmd 6 bodies (1-byte / non-URL / bad tab_id / truncated pickle) -> False.
    (sess / "Session_1337").write_bytes(b"")
    (sess / "Tabs_1337").write_bytes(_make_valid_snss_v3())
    assert fury_mod.has_native_session(prof, subprofile="Default") is False
    (sess / "Session_1337").write_bytes(b"SNSS\x03\x00\x00\x00")
    assert fury_mod.has_native_session(prof, subprofile="Default") is False
    (sess / "Session_1337").write_bytes(_make_valid_snss_v3(include_nav=False, include_marker=True))
    assert fury_mod.has_native_session(prof, subprofile="Default") is False
    (sess / "Session_1337").write_bytes(_make_valid_snss_v3(include_nav=True, include_marker=False))
    assert fury_mod.has_native_session(prof, subprofile="Default") is False
    (sess / "Session_1337").write_bytes(b"SNSS\x03\x00\x00\x00\x02\x00\x06\x01\x01\x00\xff")
    assert fury_mod.has_native_session(prof, subprofile="Default") is False
    (sess / "Session_1337").write_bytes(_make_valid_snss_v3(url="not-a-url"))
    assert fury_mod.has_native_session(prof, subprofile="Default") is False
    (sess / "Session_1337").write_bytes(_make_valid_snss_v3(url="http://[::1/path"))
    assert fury_mod.has_native_session(prof, subprofile="Default") is False
    (sess / "Session_1337").write_bytes(_make_valid_snss_v3(tab_id=0))
    assert fury_mod.has_native_session(prof, subprofile="Default") is False
    (sess / "Session_1337").write_bytes(b"BAD!\x03\x00\x00\x00" + b"\x02\x00\x06\x01")
    assert fury_mod.has_native_session(prof, subprofile="Default") is False
    (sess / "Session_1337").write_bytes(_make_valid_snss_v3()[:15])
    assert fury_mod.has_native_session(prof, subprofile="Default") is False

    # Symlinked valid session file -> ignored.
    ext_valid = tmp_path / "ext_session"
    ext_valid.write_bytes(_make_valid_snss_v3())
    (sess / "Session_1337").unlink()
    (sess / "Session_1337").symlink_to(ext_valid)
    assert fury_mod.has_native_session(prof, subprofile="Default") is False

    # Bad IPv6 record followed by a valid record + marker in the same Session_* keeps scanning -> True.
    bad_rec = _make_valid_snss_v3(url="http://[::1/path", include_marker=False)[8:]
    good_with_marker = _make_valid_snss_v3(url="https://example.test/ok", include_marker=True)[8:]
    (sess / "Session_1337").unlink()
    (sess / "Session_1337").write_bytes(b"SNSS\x03\x00\x00\x00" + bad_rec + good_with_marker)
    assert fury_mod.has_native_session(prof, subprofile="Default") is True

    # Real valid SNSS v3 beside newer unmarked damaged/bad-IPv6 Session_2000 -> True.
    (sess / "Session_1337").unlink()
    (sess / "Session_1000").write_bytes(_make_valid_snss_v3() + b"\x99\x00\x06trunc")
    (sess / "Session_2000").write_bytes(
        _make_valid_snss_v3(url="http://[::1/path", include_marker=False)
    )
    assert fury_mod.has_native_session(prof, subprofile="Default") is True

    # Newer marked Session_3000 with zero valid URLs is terminal: Chromium picks it and ignores Session_1000 -> False.
    (sess / "Session_3000").write_bytes(
        _make_valid_snss_v3(url="http://[::1/path", include_marker=True)
    )
    assert fury_mod.has_native_session(prof, subprofile="Default") is False


def _write_stub_fury(bin_path: Path, capture_path: Path, *, mode: str = "ok") -> None:
    py_path = bin_path.with_suffix(".py")
    if mode == "crash":
        code = (
            "import sys\n"
            "sys.stderr.write('simulated fatal crash\\n')\n"
            "sys.stderr.flush()\n"
            "sys.exit(42)\n"
        )
    elif mode == "stall":
        code = (
            "import json, os, pathlib, signal, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
            "signal.signal(signal.SIGINT, lambda *_: sys.exit(0))\n"
            f"pathlib.Path({str(capture_path)!r}).write_text(json.dumps({{'pid': os.getpid()}}), encoding='utf-8')\n"
            "while True:\n"
            "    time.sleep(0.05)\n"
        )
    else:
        code = f"""import json, os, pathlib, signal, sys, time

signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
fd = None
user_dir = None
for a in sys.argv[1:]:
    if a.startswith('--fury-fp-fd='):
        fd = int(a.split('=', 1)[1])
    elif a.startswith(('--user-data-dir=', '-user-data-dir=')):
        user_dir = a.split('=', 1)[1]
payload = json.loads(os.read(fd, 1_000_000).decode('utf-8')) if fd is not None else None
if user_dir:
    ud = pathlib.Path(user_dir)
    lock = ud / 'SingletonLock'
    if not lock.exists() and not lock.is_symlink():
        lock.symlink_to(f'testhost-{{os.getpid()}}')
    rcv = ud / 'RunningChromeVersion'
    rcv.unlink(missing_ok=True)
    rcv.symlink_to('158.0.8127.89:1')
pathlib.Path({str(capture_path)!r}).write_text(json.dumps({{'argv': sys.argv[1:], 'cfg': payload}}), encoding='utf-8')
while True:
    time.sleep(0.05)
"""
    py_path.write_text(code, encoding="utf-8")
    bin_path.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(py_path))} "$@"\n',
        encoding="utf-8",
    )
    bin_path.chmod(0o755)


@pytest.mark.skipif(sys.platform == "win32", reason="Uses POSIX #!/bin/sh stub and pass_fds")
def test_chrome_engine_native_fury_fd_preflight_guest_crash_and_stop(tmp_path, monkeypatch):
    stub = tmp_path / "Fury"
    capture = tmp_path / "capture.json"
    _write_stub_fury(stub, capture, mode="ok")
    chrome = _fake_chrome_bundle(
        tmp_path, ["158.0.8127.108"], plat="mac_arm64", cdm_version="4.10.3112.0"
    )

    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(engine_mod, "linux_userns_sandbox_restricted", lambda: False)
    monkeypatch.setattr(fury_mod, "_verify_widevine_codesign", lambda _p: True)
    monkeypatch.setattr(engine_mod, "get_release", lambda _v: object())
    monkeypatch.setattr(engine_mod, "verify_release_executable", lambda *_a, **_k: "stub-digest")
    monkeypatch.setattr(engine_mod, "is_verified_fury_bundle", lambda *_a, **_k: True)
    monkeypatch.setattr(fury_mod, "_MACOS_CHROME_CANDIDATES", (chrome,))

    # 1. Preflight failure on unsafe startup URL leaves profile directory untouched.
    bad_prof = tmp_path / "bad_prof"
    eng_bad = ChromeEngine(
        bad_prof,
        platform="macos",
        persona=_mac_persona(),
        executable=stub,
        version=FURY_158_VERSION,
        geoip=False,
        control=False,
        startup_urls=("--evil",),
    )
    with pytest.raises(EngineError, match="startup URL"):
        asyncio.run(eng_bad.start())
    assert not bad_prof.exists()

    # 2. Successful No-CDP native start delivers FD config and clean stop.
    prof = tmp_path / "ok_prof"
    eng = ChromeEngine(
        prof,
        platform="macos",
        persona=_mac_persona(),
        executable=stub,
        version=FURY_158_VERSION,
        geoip=False,
        control=False,
        startup_urls=("https://example.com/start",),
    )

    async def _run_ok():
        ctx = await eng.start()
        assert ctx is None
        assert eng.native_process is not None
        assert eng.native_process.returncode is None
        await eng.stop()
        assert eng.native_process is None
        assert eng._native_stderr_task is None

    asyncio.run(_run_ok())
    captured = json.loads(capture.read_text(encoding="utf-8"))
    assert any(a.startswith("--fury-fp-fd=") for a in captured["argv"])
    assert "--use-mock-keychain" in captured["argv"]
    assert "--password-store=basic" in captured["argv"]
    assert not any(a.startswith("--remote-debugging") for a in captured["argv"])
    assert captured["argv"][-1] == "https://example.com/start"
    assert captured["cfg"]["schema_version"] == 1
    assert captured["cfg"]["navigator"]["platform"] == "MacIntel"

    # 3. Guest launch does NOT touch existing Default window_placement or exit_type=Crashed.
    guest_prof = tmp_path / "guest_prof"
    (guest_prof / "Default" / "Sessions").mkdir(parents=True)
    (guest_prof / "Default" / "Sessions" / "Session_1").write_bytes(_make_valid_snss_v3())
    prefs_path = guest_prof / "Default" / "Preferences"
    prefs_path.write_text(
        json.dumps(
            {
                "profile": {"exit_type": "Crashed", "exited_cleanly": False},
                "browser": {
                    "window_placement": {
                        "left": 0,
                        "top": 0,
                        "right": 2240,
                        "bottom": 1260,
                        "maximized": True,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    eng_guest = ChromeEngine(
        guest_prof,
        platform="macos",
        persona=_mac_persona(),
        executable=stub,
        version=FURY_158_VERSION,
        geoip=False,
        control=False,
        restore_last_session=True,
        extra_args=("--guest",),
    )

    async def _run_guest():
        await eng_guest.start()
        await eng_guest.stop()

    asyncio.run(_run_guest())
    prefs_after = json.loads(prefs_path.read_text(encoding="utf-8"))
    assert prefs_after["profile"]["exit_type"] == "Crashed"
    assert prefs_after["browser"]["window_placement"]["maximized"] is True

    # 4. Early startup crash surfaces stderr tail and leaves zero pending tasks.
    crash_stub = tmp_path / "FuryCrash"
    _write_stub_fury(crash_stub, capture, mode="crash")
    eng_crash = ChromeEngine(
        tmp_path / "crash_prof",
        platform="macos",
        persona=_mac_persona(),
        executable=crash_stub,
        version=FURY_158_VERSION,
        geoip=False,
        control=False,
    )

    async def _run_crash():
        with pytest.raises(EngineError, match="code 42.*simulated fatal crash"):
            await eng_crash.start()
        assert eng_crash.native_process is None
        assert eng_crash._native_stderr_task is None

    asyncio.run(_run_crash())


@pytest.mark.skipif(sys.platform == "win32", reason="Uses POSIX #!/bin/sh stub and pass_fds")
def test_chrome_engine_and_runner_fail_and_reap_lockless_child(tmp_path, monkeypatch):
    from chrome_engine import runner as runner_mod

    stub = tmp_path / "FuryStall"
    pid_file = tmp_path / "stall_pid.json"
    _write_stub_fury(stub, pid_file, mode="stall")
    chrome = _fake_chrome_bundle(
        tmp_path, ["158.0.8127.108"], plat="mac_arm64", cdm_version="4.10.3112.0"
    )

    monkeypatch.setattr(engine_mod, "_NATIVE_FURY_READY_TIMEOUT", 0.7)
    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(engine_mod, "linux_userns_sandbox_restricted", lambda: False)
    monkeypatch.setattr(fury_mod, "_verify_widevine_codesign", lambda _p: True)
    monkeypatch.setattr(engine_mod, "get_release", lambda _v: object())
    monkeypatch.setattr(engine_mod, "verify_release_executable", lambda *_a, **_k: "stub-digest")
    monkeypatch.setattr(engine_mod, "is_verified_fury_bundle", lambda *_a, **_k: True)
    monkeypatch.setattr(fury_mod, "_MACOS_CHROME_CANDIDATES", (chrome,))

    # 1. ChromeEngine rejects lockless alive child and reaps it on timeout.
    eng = ChromeEngine(
        tmp_path / "stall_prof",
        platform="macos",
        persona=_mac_persona(),
        executable=stub,
        version=FURY_158_VERSION,
        geoip=False,
        control=False,
    )

    async def _run_engine_stall():
        with pytest.raises(EngineError, match="profile lock"):
            await eng.start()
        assert eng.native_process is None
        assert eng._native_stderr_task is None

    asyncio.run(_run_engine_stall())
    pid1 = int(json.loads(pid_file.read_text(encoding="utf-8"))["pid"])
    with pytest.raises(ProcessLookupError):
        os.kill(pid1, 0)

    # 2. chrome_engine.runner never emits CONTROL:NONE or BROWSER_STARTED or lease publish on lockless stall.
    pid_file.unlink()
    monkeypatch.chdir(tmp_path)
    for _key in ("DATA_DIR", "PROFILES_FILE", "HEADLESS", "RESTORE_TABS", "CHROME_EXECUTABLE"):
        monkeypatch.delenv(f"RONCPROFILE_{_key}", raising=False)
    monkeypatch.setenv("FOXPROFILE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FOXPROFILE_HEADLESS", "false")
    monkeypatch.setenv("FOXPROFILE_RESTORE_TABS", "false")
    monkeypatch.setenv("RONC_NO_CDP", "1")
    monkeypatch.setenv("FOXPROFILE_CHROME_EXECUTABLE", str(stub))
    data_dir = tmp_path / "data"
    (data_dir / "alice").mkdir(parents=True)
    (data_dir / "profiles.json").write_text(
        json.dumps({"alice": {"name": "alice", "engine": "chrome", "os_type": "macos"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("FOXPROFILE_PROFILES_FILE", str(data_dir / "profiles.json"))

    from src.services.browser import cores as cores_mod

    output: list[str] = []
    lease_published: list[object] = []
    monkeypatch.setattr(runner_mod, "_shutdown", asyncio.Event())
    monkeypatch.setattr(runner_mod, "_say", output.append)
    monkeypatch.setattr(runner_mod, "_read_profile_extra", lambda _n: {})
    monkeypatch.setattr(runner_mod, "publish_ready_lease_owner", lease_published.append)
    monkeypatch.setattr(cores_mod, "bound_executable", lambda *_a, **_k: stub)

    rc = asyncio.run(
        runner_mod.run_browser("alice", "None", "macos", core_version=FURY_158_VERSION)
    )
    assert rc == 1
    assert "BROWSER_STARTED" not in output, output
    assert "CONTROL:NONE" not in output, output
    assert any(line.startswith("LAUNCH_FAILED:") for line in output), output
    assert lease_published == []
    pid2 = int(json.loads(pid_file.read_text(encoding="utf-8"))["pid"])
    with pytest.raises(ProcessLookupError):
        os.kill(pid2, 0)


@pytest.mark.skipif(sys.platform == "win32", reason="Uses POSIX #!/bin/sh stub and pass_fds")
def test_chrome_runner_sigterm_during_lock_wait_cancels_and_reaps_child(tmp_path):
    from src.services.browser import process as proc_mod
    from src.services.browser.lease import LEASE_OWNER_ENV, read_lease_owner, write_lease_owner

    root = Path(__file__).resolve().parents[2]
    stub = tmp_path / "FuryStall"
    pid_file = tmp_path / "stall_pid.json"
    _write_stub_fury(stub, pid_file, mode="stall")
    chrome = _fake_chrome_bundle(
        tmp_path, ["158.0.8127.108"], plat="mac_arm64", cdm_version="4.10.3112.0"
    )
    data_dir = tmp_path / "data"
    (data_dir / "alice").mkdir(parents=True)
    (data_dir / "profiles.json").write_text(
        json.dumps(
            {
                "alice": {
                    "name": "alice",
                    "engine": "chrome",
                    "os_type": "macos",
                    "core_version": FURY_158_VERSION,
                }
            }
        ),
        encoding="utf-8",
    )
    write_lease_owner(data_dir / "alice", "previous-owner")

    driver = tmp_path / "runner_driver.py"
    driver.write_text(
        f"""import pathlib, sys
sys.path.insert(0, {str(root)!r})
from chrome_engine import engine as engine_mod, fury as fury_mod, runner as runner_mod
from src.services.browser import cores as cores_mod

stub = pathlib.Path({str(stub)!r})
chrome = pathlib.Path({str(chrome)!r})
engine_mod.get_release = lambda _v: object()
engine_mod.verify_release_executable = lambda *_a, **_k: "stub-digest"
engine_mod.is_verified_fury_bundle = lambda *_a, **_k: True
engine_mod.host_os = lambda: "macos"
fury_mod._MACOS_CHROME_CANDIDATES = (chrome,)
cores_mod.bound_executable = lambda *_a, **_k: stub
sys.exit(runner_mod.main())
""",
        encoding="utf-8",
    )
    env = _isolated_fury_env(
        FOXPROFILE_PROFILES_FILE=str(data_dir / "profiles.json"),
        FOXPROFILE_DATA_DIR=str(data_dir),
        FOXPROFILE_CHROME_HOME=str(tmp_path / "chrome_home"),
        FOXPROFILE_HEADLESS="false",
        FOXPROFILE_RESTORE_TABS="false",
        RONC_NO_CDP="1",
        FOXPROFILE_CHROME_EXECUTABLE=str(stub),
        PYTHONPATH=str(root),
        **{LEASE_OWNER_ENV: "ready-owner"},
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            str(driver),
            "alice",
            "None",
            "macos",
            "America/New_York",
            "en-US",
            FURY_158_VERSION,
        ],
        cwd=root,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    child_pid: int | None = None
    out = ""
    try:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and not pid_file.exists():
            if proc.poll() is not None:
                out = proc.stdout.read() if proc.stdout else ""
                break
            time.sleep(0.05)
        assert pid_file.is_file(), (
            f"lockless child never started within timeout; rc={proc.poll()} out={out}"
        )
        child_pid = int(json.loads(pid_file.read_text(encoding="utf-8"))["pid"])
        t0 = time.monotonic()
        proc_mod.terminate(proc, "alice")
        elapsed = time.monotonic() - t0
        out = proc.stdout.read() if proc.stdout else ""
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)

    assert elapsed < 4.0, f"Shutdown during lock wait took too long ({elapsed:.2f}s): {out}"
    assert proc.returncode == 1, (
        f"Expected graceful cancelled rc=1 (not -9), got {proc.returncode}: {out}"
    )
    assert "LAUNCH_CANCELLED" in out, out
    assert "CONTROL:NONE" not in out, out
    assert "BROWSER_STARTED" not in out, out
    assert read_lease_owner(data_dir / "alice") == "previous-owner"
    assert child_pid is not None
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_fetch_install_release_cancel_during_header_stall_and_lock_wait(tmp_path):
    import http.server
    import threading

    from chrome_engine import fetch as fetch_mod
    from chrome_engine.release import Asset, Release

    stall_release = threading.Event()
    req_seen = threading.Event()

    class _HeaderStallHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            req_seen.set()
            stall_release.wait(timeout=10.0)

        def log_message(self, *_a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _HeaderStallHandler)
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    try:
        port = server.server_address[1]
        asset = Asset(
            url=f"http://127.0.0.1:{port}/stall.tar.xz",
            sha256="0" * 64,
            size=4096,
            kind="tar.xz",
            executable="chrome",
        )
        rel = Release(version="9.9.9.1", assets={"mac_arm64": asset})
        home = tmp_path / "chrome_home"
        home.mkdir()
        cancel_ev = threading.Event()
        err: list[BaseException] = []

        def _run() -> None:
            try:
                fetch_mod.install_release(rel, asset, home, cancel_event=cancel_ev)
            except BaseException as exc:
                err.append(exc)

        t = threading.Thread(target=_run)
        t.start()
        assert req_seen.wait(timeout=5.0)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not (home / "9.9.9.1.lock").exists():
            time.sleep(0.02)
        assert (home / "9.9.9.1.lock").is_file()
        t0 = time.monotonic()
        cancel_ev.set()
        t.join(timeout=3.0)
        elapsed = time.monotonic() - t0
        assert not t.is_alive()
        assert elapsed < 2.0
        assert len(err) == 1 and isinstance(err[0], fetch_mod.InstallCancelled)
        assert list(home.iterdir()) == []
    finally:
        stall_release.set()
        server.shutdown()
        server.server_close()


def test_chrome_runner_sigterm_during_cold_install_cancels_and_cleans_up(tmp_path):
    import http.server
    import threading

    from src.services.browser import process as proc_mod

    root = Path(__file__).resolve().parents[2]
    data_dir = tmp_path / "data"
    (data_dir / "alice").mkdir(parents=True)
    (data_dir / "profiles.json").write_text(
        json.dumps({"alice": {"name": "alice", "engine": "chrome", "os_type": "macos"}}),
        encoding="utf-8",
    )
    chrome_home = tmp_path / "chrome_home"
    chrome_home.mkdir()

    stall_release = threading.Event()
    body_started = threading.Event()

    class _SlowBodyHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "1048576")
            self.end_headers()
            self.wfile.write(b"partial-chrome-archive")
            self.wfile.flush()
            body_started.set()
            stall_release.wait(timeout=15.0)

        def log_message(self, *_a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SlowBodyHandler)
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    try:
        port = server.server_address[1]
        driver = tmp_path / "cold_install_driver.py"
        driver.write_text(
            f"""import sys
sys.path.insert(0, {str(root)!r})
from chrome_engine import release as rel_mod, runner as runner_mod

orig_get_release = rel_mod.get_release
def _local_release(version=None):
    rel = orig_get_release(version)
    plat = rel_mod.host_platform()
    asset = rel.assets[plat]
    local_asset = rel_mod.Asset(
        url=f"http://127.0.0.1:{port}/fury.tar.xz",
        sha256="0" * 64,
        size=1048576,
        kind="tar.xz",
        executable=asset.executable,
    )
    return rel_mod.Release(version=rel.version, assets={{**rel.assets, plat: local_asset}})

rel_mod.get_release = _local_release
from chrome_engine import fetch as fetch_mod
fetch_mod.get_release = _local_release
sys.exit(runner_mod.main())
""",
            encoding="utf-8",
        )
        env = _isolated_fury_env(
            FOXPROFILE_PROFILES_FILE=str(data_dir / "profiles.json"),
            FOXPROFILE_DATA_DIR=str(data_dir),
            FOXPROFILE_CHROME_HOME=str(chrome_home),
            FOXPROFILE_HEADLESS="false",
            FOXPROFILE_RESTORE_TABS="false",
            RONC_NO_CDP="1",
            PYTHONPATH=str(root),
            **{proc_mod._LAUNCHER_PIPE: "1"},
        )
        proc = subprocess.Popen(
            [sys.executable, str(driver), "alice", "None", "macos", "America/New_York", "en-US"],
            cwd=root,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        out = ""
        try:
            assert body_started.wait(timeout=8.0), "installer never started HTTP download"
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                entries = [p.name for p in chrome_home.iterdir()]
                has_lock = any(name.endswith(".lock") for name in entries)
                has_part = any(name.endswith(".part") for name in entries)
                if has_lock and has_part:
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.02)
            entries = [p.name for p in chrome_home.iterdir()]
            assert any(name.endswith(".lock") for name in entries), entries
            assert any(name.endswith(".part") for name in entries), entries

            t0 = time.monotonic()
            proc_mod.terminate(proc, "alice")
            elapsed = time.monotonic() - t0
            out = proc.stdout.read() if proc.stdout else ""
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)

        assert elapsed < 4.0, f"Shutdown during cold install took too long ({elapsed:.2f}s): {out}"
        assert proc.returncode == 1, (
            f"Expected graceful rc=1 (not -9), got {proc.returncode}: {out}"
        )
        assert "LAUNCH_CANCELLED" in out, out
        assert "CONTROL:" not in out, out
        assert "BROWSER_STARTED" not in out, out
        assert list(chrome_home.iterdir()) == [], (
            f"Leftover installer files: {list(chrome_home.iterdir())}"
        )
    finally:
        stall_release.set()
        server.shutdown()
        server.server_close()


def test_chrome_runner_sigterm_during_cold_https_tls_stall_cancels_and_cleans_up(tmp_path):
    import contextlib
    import socket
    import threading

    from src.services.browser import process as proc_mod

    root = Path(__file__).resolve().parents[2]
    data_dir = tmp_path / "data"
    (data_dir / "alice").mkdir(parents=True)
    (data_dir / "profiles.json").write_text(
        json.dumps({"alice": {"name": "alice", "engine": "chrome", "os_type": "macos"}}),
        encoding="utf-8",
    )
    chrome_home = tmp_path / "chrome_home"
    chrome_home.mkdir()

    stall_release = threading.Event()
    hello_seen = threading.Event()
    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv_sock.bind(("127.0.0.1", 0))
    srv_sock.listen(5)
    port = srv_sock.getsockname()[1]

    def _tls_stall_server() -> None:
        conns: list[socket.socket] = []
        try:
            srv_sock.settimeout(0.2)
            while not stall_release.is_set():
                try:
                    conn, _addr = srv_sock.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                conns.append(conn)
                try:
                    if conn.recv(4096):
                        hello_seen.set()
                except OSError:
                    pass
            stall_release.wait(timeout=15.0)
        finally:
            for c in conns:
                with contextlib.suppress(OSError):
                    c.close()

    srv_thread = threading.Thread(target=_tls_stall_server, daemon=True)
    srv_thread.start()
    try:
        driver = tmp_path / "cold_https_stall_driver.py"
        driver.write_text(
            f"""import sys
sys.path.insert(0, {str(root)!r})
from chrome_engine import fetch as fetch_mod, release as rel_mod, runner as runner_mod

orig_get_release = rel_mod.get_release
def _local_https_release(version=None):
    rel = orig_get_release(version)
    plat = rel_mod.host_platform()
    asset = rel.assets[plat]
    local_asset = rel_mod.Asset(
        url=f"https://127.0.0.1:{port}/fury.tar.xz",
        sha256="0" * 64,
        size=1048576,
        kind="tar.xz",
        executable=asset.executable,
    )
    return rel_mod.Release(version=rel.version, assets={{**rel.assets, plat: local_asset}})

rel_mod.get_release = _local_https_release
fetch_mod.get_release = _local_https_release
sys.exit(runner_mod.main())
""",
            encoding="utf-8",
        )
        env = _isolated_fury_env(
            FOXPROFILE_PROFILES_FILE=str(data_dir / "profiles.json"),
            FOXPROFILE_DATA_DIR=str(data_dir),
            FOXPROFILE_CHROME_HOME=str(chrome_home),
            FOXPROFILE_HEADLESS="false",
            FOXPROFILE_RESTORE_TABS="false",
            RONC_NO_CDP="1",
            PYTHONPATH=str(root),
            **{proc_mod._LAUNCHER_PIPE: "1"},
        )
        proc = subprocess.Popen(
            [sys.executable, str(driver), "alice", "None", "macos", "America/New_York", "en-US"],
            cwd=root,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        out = ""
        try:
            assert hello_seen.wait(timeout=8.0), "installer never sent TLS ClientHello"
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                entries = [p.name for p in chrome_home.iterdir()]
                has_lock = any(name.endswith(".lock") for name in entries)
                has_part = any(name.endswith(".part") for name in entries)
                if has_lock and has_part:
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.02)
            entries = [p.name for p in chrome_home.iterdir()]
            assert any(name.endswith(".lock") for name in entries), entries
            assert any(name.endswith(".part") for name in entries), entries

            t0 = time.monotonic()
            proc_mod.terminate(proc, "alice")
            elapsed = time.monotonic() - t0
            out = proc.stdout.read() if proc.stdout else ""
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)

        assert elapsed < 4.0, (
            f"Shutdown during TLS handshake stall took too long ({elapsed:.2f}s): {out}"
        )
        assert proc.returncode == 1, (
            f"Expected graceful rc=1 (not -9), got {proc.returncode}: {out}"
        )
        assert "LAUNCH_CANCELLED" in out, out
        assert "CONTROL:" not in out, out
        assert "BROWSER_STARTED" not in out, out
        assert list(chrome_home.iterdir()) == [], (
            f"Leftover installer files: {list(chrome_home.iterdir())}"
        )
    finally:
        stall_release.set()
        with contextlib.suppress(OSError):
            srv_sock.close()
        srv_thread.join(timeout=2.0)


def test_chrome_runner_sigterm_during_cold_dns_stall_cancels_and_cleans_up(tmp_path):
    from src.services.browser import process as proc_mod

    root = Path(__file__).resolve().parents[2]
    data_dir = tmp_path / "data"
    (data_dir / "alice").mkdir(parents=True)
    (data_dir / "profiles.json").write_text(
        json.dumps({"alice": {"name": "alice", "engine": "chrome", "os_type": "macos"}}),
        encoding="utf-8",
    )
    chrome_home = tmp_path / "chrome_home"
    chrome_home.mkdir()
    dns_entered = tmp_path / "dns_entered"

    driver = tmp_path / "cold_dns_stall_driver.py"
    driver.write_text(
        f"""import socket, sys, time
from pathlib import Path
sys.path.insert(0, {str(root)!r})
from chrome_engine import fetch as fetch_mod, release as rel_mod, runner as runner_mod

orig_getaddrinfo = socket.getaddrinfo
def _slow_getaddrinfo(host, port, *args, **kwargs):
    if host == "slow-resolve.invalid":
        Path({str(dns_entered)!r}).write_text("1", encoding="utf-8")
        time.sleep(30.0)
        raise OSError("synthetic dns stall expired")
    return orig_getaddrinfo(host, port, *args, **kwargs)

socket.getaddrinfo = _slow_getaddrinfo
orig_get_release = rel_mod.get_release
def _slow_dns_release(version=None):
    rel = orig_get_release(version)
    plat = rel_mod.host_platform()
    asset = rel.assets[plat]
    local_asset = rel_mod.Asset(
        url="https://slow-resolve.invalid/fury.tar.xz",
        sha256="0" * 64,
        size=1048576,
        kind="tar.xz",
        executable=asset.executable,
    )
    return rel_mod.Release(version=rel.version, assets={{**rel.assets, plat: local_asset}})

rel_mod.get_release = _slow_dns_release
fetch_mod.get_release = _slow_dns_release
sys.exit(runner_mod.main())
""",
        encoding="utf-8",
    )
    env = _isolated_fury_env(
        FOXPROFILE_PROFILES_FILE=str(data_dir / "profiles.json"),
        FOXPROFILE_DATA_DIR=str(data_dir),
        FOXPROFILE_CHROME_HOME=str(chrome_home),
        FOXPROFILE_HEADLESS="false",
        FOXPROFILE_RESTORE_TABS="false",
        RONC_NO_CDP="1",
        PYTHONPATH=str(root),
        **{proc_mod._LAUNCHER_PIPE: "1"},
    )
    proc = subprocess.Popen(
        [sys.executable, str(driver), "alice", "None", "macos", "America/New_York", "en-US"],
        cwd=root,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    out = ""
    try:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            entries = [p.name for p in chrome_home.iterdir()]
            if (
                dns_entered.exists()
                and any(name.endswith(".lock") for name in entries)
                and any(name.endswith(".part") for name in entries)
            ):
                break
            if proc.poll() is not None:
                break
            time.sleep(0.02)
        assert dns_entered.exists(), "installer never reached DNS resolution"
        entries = [p.name for p in chrome_home.iterdir()]
        assert any(name.endswith(".lock") for name in entries), entries
        assert any(name.endswith(".part") for name in entries), entries

        t0 = time.monotonic()
        proc_mod.terminate(proc, "alice")
        elapsed = time.monotonic() - t0
        out = proc.stdout.read() if proc.stdout else ""
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)

    assert elapsed < 4.0, f"Shutdown during cold DNS stall took too long ({elapsed:.2f}s): {out}"
    assert proc.returncode == 1, f"Expected graceful rc=1 (not -9), got {proc.returncode}: {out}"
    assert "LAUNCH_CANCELLED" in out, out
    assert "CONTROL:" not in out, out
    assert "BROWSER_STARTED" not in out, out
    assert list(chrome_home.iterdir()) == [], (
        f"Leftover installer files: {list(chrome_home.iterdir())}"
    )


def test_fetch_download_cancels_during_stalled_tcp_connect_and_supports_https(
    tmp_path, monkeypatch
):
    import errno
    import hashlib
    import http.server
    import selectors
    import socket
    import ssl
    import threading

    from chrome_engine import fetch as fetch_mod
    from chrome_engine.release import Asset

    # A. Cancellation while non-blocking TCP connect never completes
    connect_entered = threading.Event()
    created_socks: list[socket.socket] = []
    real_socket_cls = socket.socket

    class _StallConnectSocket(real_socket_cls):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created_socks.append(self)

        def connect_ex(self, address):
            connect_entered.set()
            return errno.EINPROGRESS

    with monkeypatch.context() as mp:
        mp.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, *a, **kw: [
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", int(port)))
            ],
        )
        mp.setattr(socket, "socket", _StallConnectSocket)

        def _stall_select(self, timeout=None):
            if timeout and timeout > 0:
                time.sleep(min(timeout, 0.05))
            return []

        mp.setattr(selectors.DefaultSelector, "select", _stall_select)
        cancel_event = threading.Event()

        def _trigger_cancel() -> None:
            if connect_entered.wait(timeout=3.0):
                cancel_event.set()

        t_cancel = threading.Thread(target=_trigger_cancel, daemon=True)
        t_cancel.start()
        t0 = time.monotonic()
        with pytest.raises(fetch_mod.InstallCancelled):
            fetch_mod.download(
                Asset(
                    url="https://127.0.0.1:443/fury.tar.xz",
                    sha256="0" * 64,
                    size=128,
                    kind="tar.xz",
                    executable="chrome",
                ),
                tmp_path / "connect_stall.part",
                cancel_event=cancel_event,
            )
        elapsed = time.monotonic() - t0
        t_cancel.join(timeout=1.0)
        assert connect_entered.is_set()
        assert elapsed < 1.0, f"TCP connect cancel took too long: {elapsed:.2f}s"
        assert created_socks and all(sock.fileno() == -1 for sock in created_socks)

    # B. Loopback HTTPS positive (matching SAN) + hostname mismatch rejection
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl binary not available for ephemeral loopback HTTPS test")

    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    cnf_path = tmp_path / "openssl.cnf"
    cnf_path.write_text(
        "[req]\n"
        "distinguished_name = dn\n"
        "x509_extensions = san\n"
        "prompt = no\n"
        "[dn]\n"
        "CN = 127.0.0.1\n"
        "[san]\n"
        "subjectAltName = IP:127.0.0.1\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "1",
            "-config",
            str(cnf_path),
            "-extensions",
            "san",
        ],
        check=True,
        capture_output=True,
    )

    payload = b"fury-loopback-https-ok" * 64
    payload_sha = hashlib.sha256(payload).hexdigest()

    class _OkHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OkHandler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    try:
        with monkeypatch.context() as mp:
            mp.setenv("SSL_CERT_FILE", str(cert_path))
            dest_ok = tmp_path / "https_ok.part"
            fetch_mod.download(
                Asset(
                    url=f"https://127.0.0.1:{port}/fury.tar.xz",
                    sha256=payload_sha,
                    size=len(payload),
                    kind="tar.xz",
                    executable="chrome",
                ),
                dest_ok,
                cancel_event=threading.Event(),
            )
            assert dest_ok.read_bytes() == payload

            with pytest.raises(fetch_mod.FetchError):
                fetch_mod.download(
                    Asset(
                        url=f"https://localhost:{port}/fury.tar.xz",
                        sha256=payload_sha,
                        size=len(payload),
                        kind="tar.xz",
                        executable="chrome",
                    ),
                    tmp_path / "https_mismatch.part",
                    cancel_event=threading.Event(),
                )
    finally:
        server.shutdown()
        server.server_close()
        srv_thread.join(timeout=2.0)


def test_chrome_runner_no_cdp_emits_control_none_before_browser_started(tmp_path, monkeypatch):
    from chrome_engine import runner as runner_mod

    monkeypatch.setattr("src.services.browser.cores.bound_executable", lambda *_: tmp_path / "fury")
    monkeypatch.chdir(tmp_path)
    for _key in ("DATA_DIR", "PROFILES_FILE", "HEADLESS", "RESTORE_TABS", "CHROME_EXECUTABLE"):
        monkeypatch.delenv(f"RONCPROFILE_{_key}", raising=False)
    monkeypatch.setenv("FOXPROFILE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FOXPROFILE_HEADLESS", "false")
    monkeypatch.setenv("FOXPROFILE_RESTORE_TABS", "true")
    monkeypatch.setenv("RONC_NO_CDP", "1")
    prof_dir = tmp_path / "data" / "alice"
    prof_dir.mkdir(parents=True)

    captured: dict[str, object] = {}
    output: list[str] = []

    class FakeProc:
        async def wait(self) -> int:
            return 0

    class FakeEngine:
        def __init__(self, profile_dir, **kwargs):
            captured["kwargs"] = kwargs
            self.warnings: list[str] = []
            self.native_process = FakeProc()

        async def start(self):
            return None

        async def stop(self) -> None:
            captured["stopped"] = True

    monkeypatch.setattr(runner_mod, "_shutdown", asyncio.Event())
    monkeypatch.setattr(runner_mod, "ChromeEngine", FakeEngine)
    monkeypatch.setattr(
        runner_mod, "_read_profile_extra", lambda _n: {"start_url": "https://example.org"}
    )
    monkeypatch.setattr(runner_mod, "_say", output.append)
    monkeypatch.setattr(runner_mod, "publish_ready_lease_owner", lambda _d: None)
    monkeypatch.setattr(runner_mod, "report_timing", lambda *_a, **_k: None)

    async def _no_install(*_a, **_k):
        return None

    monkeypatch.setattr(runner_mod, "ensure_installed", _no_install)

    rc = asyncio.run(
        runner_mod.run_browser("alice", "None", "macos", core_version=FURY_158_VERSION)
    )
    assert rc == 0
    assert captured["kwargs"]["control"] is False
    assert captured["kwargs"]["restore_last_session"] is True
    assert captured["kwargs"]["startup_urls"] == ["https://example.org"]
    assert captured["stopped"] is True
    assert output.index("CONTROL:NONE") < output.index("BROWSER_STARTED")
    assert "BROWSER_CLOSED" in output


def test_native_fury_stop_sends_sigint_and_escalates_with_forced_flag(tmp_path, monkeypatch):
    class _FakeNativeProc:
        def __init__(self, *, exit_on_sigint: int | None = 0, exit_on_kill: int = -9) -> None:
            self.returncode: int | None = None
            self.calls: list[object] = []
            self._exit_on_sigint = exit_on_sigint
            self._exit_on_kill = exit_on_kill
            self._done = asyncio.Event()

        def send_signal(self, sig: int) -> None:
            self.calls.append(sig)
            if self._exit_on_sigint is not None:
                self.returncode = self._exit_on_sigint
                self._done.set()

        def terminate(self) -> None:
            self.calls.append("terminate")
            if engine_mod.sys.platform == "win32" and self._exit_on_sigint is not None:
                self.returncode = self._exit_on_sigint
                self._done.set()

        def kill(self) -> None:
            self.calls.append("kill")
            self.returncode = self._exit_on_kill
            self._done.set()

        async def wait(self) -> int:
            await self._done.wait()
            assert self.returncode is not None
            return self.returncode

    monkeypatch.setattr(engine_mod.sys, "platform", "darwin")

    # Subcase A: clean SIGINT exit -> native_stop_forced is False.
    eng_clean = ChromeEngine(
        tmp_path / "p_clean", platform="macos", persona=_mac_persona(), geoip=False
    )
    proc_clean = _FakeNativeProc(exit_on_sigint=0)
    eng_clean._native_proc = proc_clean  # type: ignore[assignment]
    asyncio.run(eng_clean.stop())
    assert proc_clean.calls == [signal.SIGINT]
    assert eng_clean.native_stop_forced is False
    assert eng_clean.native_exit_code == 0

    # Subcase B: hung child ignores SIGINT & terminate -> escalates to kill and marks forced.
    monkeypatch.setattr(engine_mod, "_NATIVE_FURY_GRACEFUL_STOP_TIMEOUT", 0.02)
    monkeypatch.setattr(engine_mod, "_NATIVE_FURY_FORCE_TERM_TIMEOUT", 0.02)
    monkeypatch.setattr(engine_mod, "_NATIVE_FURY_FORCE_KILL_TIMEOUT", 0.05)
    eng_hung = ChromeEngine(
        tmp_path / "p_hung", platform="macos", persona=_mac_persona(), geoip=False
    )
    proc_hung = _FakeNativeProc(exit_on_sigint=None, exit_on_kill=-9)
    eng_hung._native_proc = proc_hung  # type: ignore[assignment]
    asyncio.run(eng_hung.stop())
    assert proc_hung.calls == [signal.SIGINT, "terminate", "kill"]
    assert eng_hung.native_stop_forced is True
    assert eng_hung.native_exit_code == -9

    # Subcase C: non-zero exit after SIGINT marks native_stop_forced.
    eng_nz = ChromeEngine(tmp_path / "p_nz", platform="macos", persona=_mac_persona(), geoip=False)
    proc_nz = _FakeNativeProc(exit_on_sigint=-2)
    eng_nz._native_proc = proc_nz  # type: ignore[assignment]
    asyncio.run(eng_nz.stop())
    assert proc_nz.calls == [signal.SIGINT]
    assert eng_nz.native_stop_forced is True
    assert eng_nz.native_exit_code == -2

    # Subcase D: child already exited 73 on entry to stop() -> records exit code without forced flag.
    eng_dead = ChromeEngine(
        tmp_path / "p_dead", platform="macos", persona=_mac_persona(), geoip=False
    )
    proc_dead = _FakeNativeProc()
    proc_dead.returncode = 73
    eng_dead._native_proc = proc_dead  # type: ignore[assignment]
    asyncio.run(eng_dead.stop())
    assert proc_dead.calls == []
    assert eng_dead.native_stop_forced is False
    assert eng_dead.native_exit_code == 73

    # Subcase E: ProcessLookupError on send_signal (died with 73 right before signal) -> not marked forced.
    class _RacedDeadProc(_FakeNativeProc):
        def send_signal(self, sig: int) -> None:
            self.calls.append(sig)
            self.returncode = 73
            self._done.set()
            raise ProcessLookupError

    eng_race = ChromeEngine(
        tmp_path / "p_race", platform="macos", persona=_mac_persona(), geoip=False
    )
    proc_race = _RacedDeadProc()
    eng_race._native_proc = proc_race  # type: ignore[assignment]
    asyncio.run(eng_race.stop())
    assert proc_race.calls == [signal.SIGINT]
    assert eng_race.native_stop_forced is False
    assert eng_race.native_exit_code == 73

    # Subcase F: Windows platform posts WM_CLOSE via post_close_windows before falling back to terminate().
    monkeypatch.setattr(engine_mod.sys, "platform", "win32")
    wm_closed: list[int] = []

    def _fake_post_close(pid: int) -> bool:
        wm_closed.append(pid)
        proc_win.returncode = 0
        proc_win._done.set()
        return True

    monkeypatch.setattr(engine_mod, "post_close_windows", _fake_post_close)
    eng_win = ChromeEngine(
        tmp_path / "p_win", platform="macos", persona=_mac_persona(), geoip=False
    )
    proc_win = _FakeNativeProc(exit_on_sigint=0)
    proc_win.pid = 7777  # type: ignore[attr-defined]
    eng_win._native_proc = proc_win  # type: ignore[assignment]
    asyncio.run(eng_win.stop())
    assert wm_closed == [7777]
    assert proc_win.calls == []
    assert eng_win.native_stop_forced is False
    assert eng_win.native_exit_code == 0

    # Subcase G: Windows fallback calls terminate() when no visible window receives WM_CLOSE.
    monkeypatch.setattr(engine_mod, "post_close_windows", lambda _pid: False)
    eng_win_fb = ChromeEngine(
        tmp_path / "p_win_fb", platform="macos", persona=_mac_persona(), geoip=False
    )
    proc_win_fb = _FakeNativeProc(exit_on_sigint=0)
    proc_win_fb.pid = 8888  # type: ignore[attr-defined]
    eng_win_fb._native_proc = proc_win_fb  # type: ignore[assignment]
    asyncio.run(eng_win_fb.stop())
    assert proc_win_fb.calls == ["terminate"]
    assert eng_win_fb.native_stop_forced is True
    assert eng_win_fb.native_exit_code == 0


def _make_minimal_pe64_widevine_dll(
    *,
    machine: int = 0x8664,
    characteristics: int = 0x2002,
    opt_magic: int = 0x020B,
    include_syms: bool = True,
) -> bytes:
    dos = bytearray(64)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, 64)
    coff = struct.pack("<HHIIIHH", machine, 1, 0, 0, 0, 112, characteristics)
    opt = bytearray(112)
    struct.pack_into("<H", opt, 0, opt_magic)
    syms = (
        b"\x00CreateCdmInstance\x00InitializeCdmModule_4\x00" if include_syms else b"\x00nope\x00"
    )
    return bytes(dos) + b"PE\x00\x00" + coff + bytes(opt) + syms


def test_windows_native_args_and_pe64_widevine_staging(tmp_path, monkeypatch):
    win = Persona(seed=39, platform="windows", platform_version="19.0.0", hardware_concurrency=12)
    args = fury_mod.build_native_fury_args(win, tmp_path / "prof")
    assert "--use-mock-keychain" not in args
    assert "--password-store=basic" not in args
    assert "--disable-field-trial-config" not in args
    assert "--do-not-de-elevate" in args
    assert not any("KeychainKeyProviderUserDataDirProtection" in a for a in args)

    valid_dll = tmp_path / "valid.dll"
    valid_dll.write_bytes(_make_minimal_pe64_widevine_dll())
    assert fury_mod._is_valid_pe64_widevine_dll(valid_dll, platform_dir="win_x64") is True
    assert fury_mod._is_valid_pe64_widevine_dll(valid_dll, platform_dir="mac_arm64") is False

    x86_dll = tmp_path / "x86.dll"
    x86_dll.write_bytes(_make_minimal_pe64_widevine_dll(machine=0x014C))
    assert fury_mod._is_valid_pe64_widevine_dll(x86_dll, platform_dir="win_x64") is False

    exe_pe = tmp_path / "not_dll.exe"
    exe_pe.write_bytes(_make_minimal_pe64_widevine_dll(characteristics=0x0002))
    assert fury_mod._is_valid_pe64_widevine_dll(exe_pe, platform_dir="win_x64") is False

    nosym_dll = tmp_path / "nosym.dll"
    nosym_dll.write_bytes(_make_minimal_pe64_widevine_dll(include_syms=False))
    assert fury_mod._is_valid_pe64_widevine_dll(nosym_dll, platform_dir="win_x64") is False

    # Windows Application + User Data layouts + stage_widevine_into_profile
    app_root = tmp_path / "ProgramFiles" / "Google" / "Chrome" / "Application"
    wv_dir = app_root / "131.0.6778.86" / "WidevineCdm"
    plat_dir = wv_dir / "_platform_specific" / "win_x64"
    plat_dir.mkdir(parents=True)
    (wv_dir / "manifest.json").write_text(
        json.dumps(_widevine_manifest_dict("4.10.2891.0", plat="win_x64")),
        encoding="utf-8",
    )
    (plat_dir / "widevinecdm.dll").write_bytes(_make_minimal_pe64_widevine_dll())
    (plat_dir / "widevinecdm.dll.sig").write_bytes(b"SIG")

    monkeypatch.setattr(fury_mod, "_verify_widevine_codesign", lambda _p: True)
    src = fury_mod.find_system_widevine_cdm(chrome_candidates=[app_root], platform_dir="win_x64")
    assert src is not None
    assert src.platform_dir == "win_x64"
    assert src.library_path.name == "widevinecdm.dll"
    assert src.sig_path is not None and src.sig_path.name == "widevinecdm.dll.sig"

    prof_dir = tmp_path / "prof-win-wv"
    staged = fury_mod.stage_widevine_into_profile(
        prof_dir, chrome_candidates=[app_root], platform_dir="win_x64"
    )
    assert staged == (
        prof_dir
        / "WidevineCdm"
        / "4.10.2891.0"
        / "_platform_specific"
        / "win_x64"
        / "widevinecdm.dll"
    )
    assert staged.is_file()
    assert staged.with_name("widevinecdm.dll.sig").is_file()

    # Conservative minimum_chrome_version gate: 159.0.0.0 rejected under Fury 158, accepted under 159.
    m159 = _widevine_manifest_dict(
        "4.10.2900.0", plat="win_x64", minimum_chrome_version="159.0.0.0"
    )
    assert fury_mod._is_compatible_widevine_manifest(m159, platform_dir="win_x64") is False
    assert (
        fury_mod._is_compatible_widevine_manifest(
            m159, platform_dir="win_x64", chrome_version=FURY_158_VERSION
        )
        is False
    )
    assert (
        fury_mod._is_compatible_widevine_manifest(
            m159, platform_dir="win_x64", chrome_version="159.0.8154.59"
        )
        is True
    )

    # Host win32 always adds --do-not-de-elevate even for a macOS persona.
    monkeypatch.setattr(fury_mod.sys, "platform", "win32")
    mac_on_win = fury_mod.build_fury_args(_mac_persona())
    assert "--do-not-de-elevate" in mac_on_win


def test_chrome_runner_nocdp_distinguishes_forced_stop_from_clean_stop(
    tmp_path, monkeypatch, caplog
):
    import logging

    from chrome_engine import runner as runner_mod
    from src.services.browser import process as proc_mod

    monkeypatch.setattr("src.services.browser.cores.bound_executable", lambda *_: tmp_path / "fury")
    monkeypatch.chdir(tmp_path)
    for _key in ("DATA_DIR", "PROFILES_FILE", "HEADLESS", "RESTORE_TABS", "CHROME_EXECUTABLE"):
        monkeypatch.delenv(f"RONCPROFILE_{_key}", raising=False)
    monkeypatch.setenv("FOXPROFILE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FOXPROFILE_HEADLESS", "false")
    monkeypatch.setenv("FOXPROFILE_RESTORE_TABS", "false")
    monkeypatch.setenv("RONC_NO_CDP", "1")
    (tmp_path / "data" / "alice").mkdir(parents=True)

    async def _no_install(*_a, **_k):
        return None

    monkeypatch.setattr(runner_mod, "_read_profile_extra", lambda _n: {})
    monkeypatch.setattr(runner_mod, "publish_ready_lease_owner", lambda _d: None)
    monkeypatch.setattr(runner_mod, "report_timing", lambda *_a, **_k: None)
    monkeypatch.setattr(runner_mod, "ensure_installed", _no_install)

    def _run_case(forced: bool) -> tuple[int, list[str], bool]:
        output: list[str] = []
        state = {"stopped": False}
        shutdown_ev = asyncio.Event()
        started_ev = asyncio.Event()

        def _capture_say(msg: str) -> None:
            output.append(msg)
            if msg == "BROWSER_STARTED":
                started_ev.set()

        class _FakeProc:
            async def wait(self) -> int:
                await asyncio.sleep(10)
                return 0

        class _FakeEngine:
            def __init__(self, *_a, **_k) -> None:
                self.warnings: list[str] = []
                self.native_process = _FakeProc()
                self.native_stop_forced = forced

            async def start(self) -> None:
                return None

            async def stop(self) -> None:
                state["stopped"] = True

        async def _drive() -> int:
            task = asyncio.create_task(
                runner_mod.run_browser("alice", "None", "macos", core_version=FURY_158_VERSION)
            )
            await asyncio.wait_for(started_ev.wait(), timeout=5.0)
            shutdown_ev.set()
            return await task

        monkeypatch.setattr(runner_mod, "_shutdown", shutdown_ev)
        monkeypatch.setattr(runner_mod, "ChromeEngine", _FakeEngine)
        monkeypatch.setattr(runner_mod, "_say", _capture_say)
        rc = asyncio.run(_drive())
        return rc, output, state["stopped"]

    rc_clean, out_clean, stopped_clean = _run_case(False)
    assert rc_clean == 0
    assert stopped_clean is True
    assert not any("forced to stop" in line for line in out_clean), out_clean

    rc_forced, out_forced, stopped_forced = _run_case(True)
    assert rc_forced == 1
    assert stopped_forced is True
    assert any("forced to stop" in line for line in out_forced), out_forced

    # process.terminate logs WARNING on non-zero return code and INFO only on rc in (0, None).
    monkeypatch.setattr(proc_mod, "cleanup", lambda _p: None)

    class _FakePopen:
        def __init__(self, rc: int) -> None:
            self._rc = rc

        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return self._rc

    with caplog.at_level(logging.INFO, logger=proc_mod.logger.name):
        caplog.clear()
        proc_mod.terminate(_FakePopen(1), "alice")  # type: ignore[arg-type]
        assert any(
            rec.levelno == logging.WARNING and "forced or non-clean exit" in rec.message
            for rec in caplog.records
        )
        assert not any("terminated gracefully" in rec.message for rec in caplog.records)

        caplog.clear()
        proc_mod.terminate(_FakePopen(0), "alice")  # type: ignore[arg-type]
        assert any(
            rec.levelno == logging.INFO and "terminated gracefully" in rec.message
            for rec in caplog.records
        )


@pytest.mark.skipif(sys.platform == "win32", reason="Uses POSIX #!/bin/sh stub and pass_fds")
def test_chrome_runner_nocdp_reports_nonzero_child_exit_after_ready(tmp_path, monkeypatch):
    from chrome_engine import runner as runner_mod

    chrome = _fake_chrome_bundle(
        tmp_path, ["158.0.8127.108"], plat="mac_arm64", cdm_version="4.10.3112.0"
    )
    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(engine_mod, "linux_userns_sandbox_restricted", lambda: False)
    monkeypatch.setattr(fury_mod, "_verify_widevine_codesign", lambda _p: True)
    monkeypatch.setattr(engine_mod, "get_release", lambda _v: object())
    monkeypatch.setattr(engine_mod, "verify_release_executable", lambda *_a, **_k: "stub-digest")
    monkeypatch.setattr(engine_mod, "is_verified_fury_bundle", lambda *_a, **_k: True)
    monkeypatch.setattr(fury_mod, "_MACOS_CHROME_CANDIDATES", (chrome,))
    monkeypatch.setattr(runner_mod, "_read_profile_extra", lambda _n: {})
    monkeypatch.setattr(runner_mod, "publish_ready_lease_owner", lambda _d: None)
    monkeypatch.setattr(runner_mod, "report_timing", lambda *_a, **_k: None)

    async def _no_install(*_a, **_k):
        return None

    monkeypatch.setattr(runner_mod, "ensure_installed", _no_install)

    def _write_trigger_stub(bin_path: Path, trigger_path: Path, exit_code: int) -> None:
        py_path = bin_path.with_suffix(".py")
        py_path.write_text(
            f"""import os, pathlib, signal, sys, time

signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
user_dir = None
for a in sys.argv[1:]:
    if a.startswith('--user-data-dir='):
        user_dir = a.split('=', 1)[1]
if user_dir:
    ud = pathlib.Path(user_dir)
    lock = ud / 'SingletonLock'
    if not lock.exists() and not lock.is_symlink():
        lock.symlink_to(f'testhost-{{os.getpid()}}')
    rcv = ud / 'RunningChromeVersion'
    rcv.unlink(missing_ok=True)
    rcv.symlink_to('158.0.8127.89:1')
trig = pathlib.Path({str(trigger_path)!r})
while not trig.exists():
    time.sleep(0.01)
sys.exit({exit_code})
""",
            encoding="utf-8",
        )
        bin_path.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(py_path))} "$@"\n',
            encoding="utf-8",
        )
        bin_path.chmod(0o755)

    def _run_case(
        name: str, exit_code: int, *, set_shutdown_on_exit: bool
    ) -> tuple[int, list[str], ChromeEngine]:
        from src.services.browser import cores as cores_mod

        data_dir = tmp_path / f"data_{name}"
        (data_dir / "alice").mkdir(parents=True)
        (data_dir / "profiles.json").write_text(
            json.dumps({"alice": {"name": "alice", "engine": "chrome", "os_type": "macos"}}),
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("FOXPROFILE_PROFILES_FILE", str(data_dir / "profiles.json"))
        monkeypatch.setenv("FOXPROFILE_DATA_DIR", str(data_dir))
        monkeypatch.setattr(runner_mod, "DATA_DIR", str(data_dir))
        monkeypatch.setattr(runner_mod, "HEADLESS", False)
        monkeypatch.setattr(runner_mod, "RESTORE_TABS", False)
        monkeypatch.setenv("RONC_NO_CDP", "1")

        stub = tmp_path / f"FuryTrigger_{name}"
        trigger = tmp_path / f"trigger_{name}"
        _write_trigger_stub(stub, trigger, exit_code)
        monkeypatch.delenv("RONCPROFILE_CHROME_EXECUTABLE", raising=False)
        monkeypatch.setenv("FOXPROFILE_CHROME_EXECUTABLE", str(stub))
        monkeypatch.setattr(cores_mod, "bound_executable", lambda *_a, **_k: stub)

        output: list[str] = []
        started_ev = asyncio.Event()
        shutdown_ev = asyncio.Event()
        engines: list[ChromeEngine] = []

        class _CapturingEngine(ChromeEngine):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                engines.append(self)

        def _capture_say(msg: str) -> None:
            output.append(msg)
            if msg == "BROWSER_STARTED":
                started_ev.set()

        async def _drive() -> int:
            task = asyncio.create_task(
                runner_mod.run_browser("alice", "None", "macos", core_version=FURY_158_VERSION)
            )
            await asyncio.wait_for(started_ev.wait(), timeout=10.0)
            proc = engines[0].native_process
            assert proc is not None
            trigger.write_text("go", encoding="utf-8")
            if set_shutdown_on_exit:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
                shutdown_ev.set()
            return await task

        monkeypatch.setattr(runner_mod, "_shutdown", shutdown_ev)
        monkeypatch.setattr(runner_mod, "ChromeEngine", _CapturingEngine)
        monkeypatch.setattr(runner_mod, "_say", _capture_say)
        rc = asyncio.run(_drive())
        return rc, output, engines[0]

    # Case 1: spontaneous exit 73 after BROWSER_STARTED, _shutdown NOT set.
    rc1, out1, eng1 = _run_case("spontaneous_73", 73, set_shutdown_on_exit=False)
    assert rc1 == 1, out1
    assert "BROWSER_CLOSED" not in out1, out1
    assert any(
        "exited unexpectedly (code 73)" in line and "recent profile writes may not be saved" in line
        for line in out1
    ), out1
    assert not any("forced to stop" in line for line in out1), out1
    assert eng1.native_exit_code == 73
    assert eng1.native_stop_forced is False

    # Case 2: child already exited 73 when _shutdown fires (stop() enters with returncode == 73).
    rc2, out2, eng2 = _run_case("race_stop_73", 73, set_shutdown_on_exit=True)
    assert rc2 == 1, out2
    assert "BROWSER_CLOSED" not in out2, out2
    assert any("exited unexpectedly (code 73)" in line for line in out2), out2
    assert not any("forced to stop" in line for line in out2), out2
    assert eng2.native_exit_code == 73
    assert eng2.native_stop_forced is False

    # Case 3: clean spontaneous exit 0 after BROWSER_STARTED.
    rc3, out3, eng3 = _run_case("clean_0", 0, set_shutdown_on_exit=False)
    assert rc3 == 0, out3
    assert "BROWSER_CLOSED" in out3, out3
    assert not any("Warning:" in line for line in out3), out3
    assert eng3.native_exit_code == 0
    assert eng3.native_stop_forced is False


def test_read_stdout_until_marker_enforces_deadline_on_silent_child_and_preserves_order():
    silent = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    try:
        t0 = time.monotonic()
        lines = _read_stdout_until_marker(silent, "BROWSER_STARTED", timeout=0.4)
        elapsed = time.monotonic() - t0
        assert lines == []
        assert elapsed < 2.0, f"Deadline-aware reader stalled for {elapsed:.2f}s"
    finally:
        if silent.poll() is None:
            silent.terminate()
            try:
                silent.wait(timeout=3)
            except subprocess.TimeoutExpired:
                silent.kill()
                silent.wait(timeout=3)

    ordered = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdout.write('CONTROL:NONE\\nBROWSER_STARTED\\nextra\\n'); sys.stdout.flush()",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    try:
        lines = _read_stdout_until_marker(ordered, "BROWSER_STARTED", timeout=5.0)
        assert lines == ["CONTROL:NONE", "BROWSER_STARTED"]
    finally:
        if ordered.poll() is None:
            ordered.terminate()
        ordered.wait(timeout=3)


# ---------------------------------------------------------------------------
# Live bare-metal Fury 158 verification (macOS arm64, disposable tmp_path)
# ---------------------------------------------------------------------------


def _require_live_fury_with_widevine(chrome_exe: Path) -> None:
    if not fury_mod.is_verified_fury_bundle(chrome_exe):
        pytest.skip("requires verified Fury 158 bundle")
    if fury_mod.find_system_widevine_cdm() is None:
        pytest.skip("requires local Google Chrome WidevineCdm on macOS")


@pytest.mark.browser
def test_live_fury_widevine_cdm_available_and_creates_media_keys(chrome_exe, tmp_path):
    _require_live_fury_with_widevine(chrome_exe)
    bundle_dir = chrome_exe.parents[2]
    digest_before = bundle_sha256(bundle_dir)

    async def go():
        origin = await Origin("localhost").start()
        eng = ChromeEngine(
            tmp_path,
            executable=chrome_exe,
            persona=_mac_persona(seed=15),
            headless=False,
        )
        try:
            ctx = await eng.start()
            page = ctx.pages[0]
            await page.goto("chrome://version")
            cmdline = await page.inner_text("#command_line")
            await page.goto(origin.url + "/")
            wv = await page.evaluate(
                """async () => {
                  try {
                    const access = await navigator.requestMediaKeySystemAccess(
                      'com.widevine.alpha',
                      [{
                        initDataTypes: ['cenc'],
                        videoCapabilities: [{ contentType: 'video/mp4; codecs="avc1.42E01E"' }]
                      }]
                    );
                    const keys = await access.createMediaKeys();
                    return { ok: true, keySystem: access.keySystem, hasKeys: Boolean(keys) };
                  } catch (e) {
                    return { ok: false, name: e && e.name, message: String(e) };
                  }
                }"""
            )
            return cmdline, wv
        finally:
            await eng.stop()
            await origin.stop()

    cmdline, wv = asyncio.run(go())
    assert cmdline is not None
    assert "--disable-component-update" not in cmdline
    assert (tmp_path / "WidevineCdm").is_dir()
    assert bundle_sha256(bundle_dir) == digest_before
    assert wv == {"ok": True, "keySystem": "com.widevine.alpha", "hasKeys": True}, wv


@pytest.mark.browser
def test_live_fury_native_nocdp_runtime_trap_widevine_and_cookie_roundtrip(chrome_exe, tmp_path):
    _require_live_fury_with_widevine(chrome_exe)
    from aiohttp import web

    reports: list[dict[str, object]] = []
    report_event = asyncio.Event()

    async def run_live():
        async def handle_probe(request: web.Request) -> web.Response:
            html = """<!doctype html>
<html><body>
<script>
(async () => {
  let cdpDetected = false;
  const err = new Error('cdp-probe');
  Object.defineProperty(err, 'stack', {
    get() {
      cdpDetected = true;
      return '';
    }
  });
  console.debug(err);

  let widevineOk = false;
  let mediaKeysOk = false;
  let widevineErr = null;
  try {
    const access = await navigator.requestMediaKeySystemAccess(
      'com.widevine.alpha',
      [{
        initDataTypes: ['cenc'],
        videoCapabilities: [{ contentType: 'video/mp4; codecs="avc1.42E01E"' }]
      }]
    );
    widevineOk = access.keySystem === 'com.widevine.alpha';
    const keys = await access.createMediaKeys();
    mediaKeysOk = Boolean(keys);
  } catch (e) {
    widevineErr = String(e);
  }

  let webglRenderer = null;
  try {
    const gl = document.createElement('canvas').getContext('webgl2');
    const dbg = gl && gl.getExtension('WEBGL_debug_renderer_info');
    if (dbg) webglRenderer = gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL);
  } catch (_) {}

  const payload = {
    webdriver: navigator.webdriver,
    cdpDetected,
    widevineOk,
    mediaKeysOk,
    widevineErr,
    cookie: document.cookie,
    webglRenderer,
    platform: navigator.platform,
    brands: navigator.userAgentData ? navigator.userAgentData.brands : null,
    connection: navigator.connection ? {
      effectiveType: navigator.connection.effectiveType,
      downlink: navigator.connection.downlink,
      rtt: navigator.connection.rtt,
      saveData: navigator.connection.saveData,
    } : null,
  };
  await fetch('/report', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
})();
</script>
</body></html>"""
            return web.Response(text=html, content_type="text/html")

        async def handle_report(request: web.Request) -> web.Response:
            reports.append(await request.json())
            report_event.set()
            return web.Response(text="ok")

        async def handle_root(_request: web.Request) -> web.Response:
            return web.Response(text="<html><body>seed</body></html>", content_type="text/html")

        app = web.Application()
        app.router.add_get("/", handle_root)
        app.router.add_get("/probe", handle_probe)
        app.router.add_post("/report", handle_report)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        try:
            # Step A: seed cookie in Playwright mode.
            eng_pw = ChromeEngine(
                tmp_path,
                executable=chrome_exe,
                persona=_mac_persona(seed=15),
                headless=False,
            )
            ctx = await eng_pw.start()
            try:
                page = ctx.pages[0]
                await page.goto(base_url + "/")
                await page.evaluate("() => { document.cookie = 'ronc_seed=pw1; max-age=86400'; }")
            finally:
                await eng_pw.stop()

            # Step B: launch same profile in No-CDP Native Fury mode.
            eng_native = ChromeEngine(
                tmp_path,
                executable=chrome_exe,
                persona=_mac_persona(seed=15),
                headless=False,
                control=False,
                startup_urls=(base_url + "/probe",),
            )
            ctx_native = await eng_native.start()
            assert ctx_native is None
            proc = eng_native.native_process
            assert proc is not None
            try:
                ps_out = subprocess.check_output(
                    ["ps", "-p", str(proc.pid), "-o", "command="], text=True
                ).strip()
                assert "--fury-fp-fd=" in ps_out
                assert "--use-mock-keychain" in ps_out
                assert "--password-store=basic" in ps_out
                for forbidden in (
                    "--remote-debugging-port",
                    "--remote-debugging-pipe",
                    "--enable-automation",
                    "--disable-component-update",
                ):
                    assert forbidden not in ps_out, ps_out

                await asyncio.wait_for(report_event.wait(), timeout=20.0)
            finally:
                await eng_native.stop()
            assert proc.returncode is not None

            # Step C: re-open in Playwright mode and confirm cookie survived round-trip.
            eng_pw2 = ChromeEngine(
                tmp_path,
                executable=chrome_exe,
                persona=_mac_persona(seed=15),
                headless=False,
            )
            ctx2 = await eng_pw2.start()
            try:
                page2 = ctx2.pages[0]
                await page2.goto(base_url + "/")
                cookie_after = await page2.evaluate("() => document.cookie")
            finally:
                await eng_pw2.stop()
            return ps_out, cookie_after
        finally:
            await runner.cleanup()

    _ps_out, cookie_after = asyncio.run(run_live())
    expected_netinfo = fury_mod.build_fury_config(
        _mac_persona(seed=15),
        webrtc_policy=engine_mod.WEBRTC_POLICY_DIRECT,
    )["netinfo"]
    for removed_flag in (
        "--disable-background-networking",
        "--disable-field-trial-config",
        "--disable-domain-reliability",
        "--safebrowsing-disable-auto-update",
    ):
        assert removed_flag not in _ps_out
    assert len(reports) == 1
    rep = reports[0]
    assert rep["webdriver"] is False, rep
    assert rep["cdpDetected"] is False, rep
    assert rep["widevineOk"] is True, rep
    assert rep["mediaKeysOk"] is True, rep
    assert "ronc_seed=pw1" in str(rep["cookie"]), rep
    assert "Apple M1" in str(rep["webglRenderer"]), rep
    assert rep["connection"] == expected_netinfo, rep
    assert "ronc_seed=pw1" in cookie_after


def _read_stdout_until_marker(
    proc: subprocess.Popen[bytes], marker: str, *, timeout: float
) -> list[str]:
    assert proc.stdout is not None
    out_q: queue.Queue[bytes | None] = queue.Queue()

    def _pump() -> None:
        assert proc.stdout is not None
        try:
            for raw_line in iter(proc.stdout.readline, b""):
                out_q.put(raw_line)
        except OSError:
            pass
        finally:
            out_q.put(None)

    threading.Thread(target=_pump, daemon=True).start()
    lines: list[str] = []
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            raw_line = out_q.get(timeout=remaining)
        except queue.Empty:
            break
        if raw_line is None:
            break
        msg = raw_line.decode("utf-8", errors="replace").strip()
        if msg:
            lines.append(msg)
        if msg == marker:
            break
    return lines


@pytest.mark.browser
def test_live_fury_runner_nocdp_protocol_and_clean_exit(chrome_exe, tmp_path):
    _require_live_fury_with_widevine(chrome_exe)
    root = Path(__file__).resolve().parents[2]
    data_dir = tmp_path / "data"
    (data_dir / "alice").mkdir(parents=True)
    (data_dir / "profiles.json").write_text(
        json.dumps({"alice": {"name": "alice", "engine": "chrome", "os_type": "macos"}}),
        encoding="utf-8",
    )
    env = _isolated_fury_env(
        FOXPROFILE_PROFILES_FILE=str(data_dir / "profiles.json"),
        FOXPROFILE_DATA_DIR=str(data_dir),
        FOXPROFILE_HEADLESS="false",
        FOXPROFILE_RESTORE_TABS="false",
        RONC_NO_CDP="1",
        FOXPROFILE_CHROME_EXECUTABLE=str(chrome_exe),
        FOXPROFILE_CHROME_HOME=str(chrome_exe.parents[4]),
        PYTHONPATH=str(root),
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "chrome_engine.runner",
            "alice",
            "None",
            "macos",
            "America/New_York",
            "en-US",
        ],
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    lines: list[str] = []
    fury_pid: int | None = None
    try:
        lines = _read_stdout_until_marker(proc, "BROWSER_STARTED", timeout=30.0)
        assert "CONTROL:NONE" in lines, lines
        assert "BROWSER_STARTED" in lines, lines
        assert lines.index("CONTROL:NONE") < lines.index("BROWSER_STARTED"), lines
        lock_path = data_dir / "alice" / "SingletonLock"
        assert lock_path.is_symlink(), f"Missing SingletonLock after BROWSER_STARTED: {lines}"
        target = os.readlink(lock_path)
        tail = target.rsplit("-", 1)[1] if "-" in target else ""
        assert tail.isdigit(), f"Malformed SingletonLock target: {target!r}"
        fury_pid = int(tail)
        assert fury_pid > 0
        os.kill(fury_pid, 0)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
    assert fury_pid is not None
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            os.kill(fury_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    with pytest.raises(ProcessLookupError):
        os.kill(fury_pid, 0)


@pytest.mark.browser
def test_live_fury_broken_session_falls_back_and_good_session_restores(chrome_exe, tmp_path):
    _require_live_fury_with_widevine(chrome_exe)
    from aiohttp import web

    hit_paths: list[str] = []
    fallback_hit = asyncio.Event()
    malformed_fallback_hit = asyncio.Event()
    ipv6_fallback_hit = asyncio.Event()
    marked_ipv6_fallback_hit = asyncio.Event()
    good_hit = asyncio.Event()

    async def run_live():
        async def handle_page(request: web.Request) -> web.Response:
            hit_paths.append(request.path)
            if request.path == "/fallback":
                fallback_hit.set()
            elif request.path == "/fallback-malformed":
                malformed_fallback_hit.set()
            elif request.path == "/fallback-ipv6":
                ipv6_fallback_hit.set()
            elif request.path == "/fallback-marked-ipv6":
                marked_ipv6_fallback_hit.set()
            elif request.path == "/native-good":
                good_hit.set()
            return web.Response(
                text=f"<html><body>path:{request.path}</body></html>",
                content_type="text/html",
                headers={"Cache-Control": "no-store, must-revalidate"},
            )

        app = web.Application()
        app.router.add_get("/fallback", handle_page)
        app.router.add_get("/fallback-malformed", handle_page)
        app.router.add_get("/fallback-ipv6", handle_page)
        app.router.add_get("/fallback-marked-ipv6", handle_page)
        app.router.add_get("/native-good", handle_page)
        app.router.add_get("/ignored-fallback", handle_page)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        try:
            # Sub-case A1: broken zero-byte / header-only session falls back to startup URL.
            prof_broken = tmp_path / "broken_prof"
            broken_sessions = prof_broken / "Default" / "Sessions"
            broken_sessions.mkdir(parents=True)
            (broken_sessions / "Session_1337").write_bytes(b"")
            (broken_sessions / "Tabs_1337").write_bytes(b"")
            (broken_sessions / "Session_1338").write_bytes(b"SNSS\x03\x00\x00\x00")
            assert fury_mod.has_native_session(prof_broken, subprofile="Default") is False

            eng_broken = ChromeEngine(
                prof_broken,
                executable=chrome_exe,
                persona=_mac_persona(seed=15),
                headless=False,
                control=False,
                restore_last_session=True,
                startup_urls=(base_url + "/fallback",),
            )
            await eng_broken.start()
            try:
                await asyncio.wait_for(fallback_hit.wait(), timeout=20.0)
            finally:
                await eng_broken.stop()

            # Sub-case A2: framed 1-byte malformed cmd 6 + marker still falls back to startup URL.
            prof_malformed = tmp_path / "malformed_prof"
            mal_sessions = prof_malformed / "Default" / "Sessions"
            mal_sessions.mkdir(parents=True)
            (mal_sessions / "Session_1339").write_bytes(
                b"SNSS\x03\x00\x00\x00\x02\x00\x06\x01\x01\x00\xff"
            )
            assert fury_mod.has_native_session(prof_malformed, subprofile="Default") is False

            eng_malformed = ChromeEngine(
                prof_malformed,
                executable=chrome_exe,
                persona=_mac_persona(seed=15),
                headless=False,
                control=False,
                restore_last_session=True,
                startup_urls=(base_url + "/fallback-malformed",),
            )
            await eng_malformed.start()
            try:
                await asyncio.wait_for(malformed_fallback_hit.wait(), timeout=20.0)
            finally:
                await eng_malformed.stop()

            # Sub-case A3: framed SNSS cmd 6 with malformed IPv6 URL falls back cleanly instead of aborting.
            prof_ipv6 = tmp_path / "ipv6_prof"
            ipv6_sessions = prof_ipv6 / "Default" / "Sessions"
            ipv6_sessions.mkdir(parents=True)
            (ipv6_sessions / "Session_1340").write_bytes(
                _make_valid_snss_v3(url="http://[::1/path")
            )
            assert fury_mod.has_native_session(prof_ipv6, subprofile="Default") is False

            eng_ipv6 = ChromeEngine(
                prof_ipv6,
                executable=chrome_exe,
                persona=_mac_persona(seed=15),
                headless=False,
                control=False,
                restore_last_session=True,
                startup_urls=(base_url + "/fallback-ipv6",),
            )
            await eng_ipv6.start()
            try:
                await asyncio.wait_for(ipv6_fallback_hit.wait(), timeout=20.0)
            finally:
                await eng_ipv6.stop()

            # Sub-case B1: good native session writes valid SNSS Session_* and restores on relaunch.
            prof_good = tmp_path / "good_prof"
            eng_seed = ChromeEngine(
                prof_good,
                executable=chrome_exe,
                persona=_mac_persona(seed=15),
                headless=False,
                control=False,
                restore_last_session=True,
                startup_urls=(base_url + "/native-good",),
            )
            await eng_seed.start()
            try:
                await asyncio.wait_for(good_hit.wait(), timeout=20.0)
                await asyncio.sleep(3.5)
            finally:
                await eng_seed.stop()

            assert fury_mod.has_native_session(prof_good, subprofile="Default") is True

            hit_paths.clear()
            good_hit.clear()
            eng_restore = ChromeEngine(
                prof_good,
                executable=chrome_exe,
                persona=_mac_persona(seed=15),
                headless=False,
                control=False,
                restore_last_session=True,
                startup_urls=(base_url + "/ignored-fallback",),
            )
            await eng_restore.start()
            try:
                await asyncio.wait_for(good_hit.wait(), timeout=20.0)
                await asyncio.sleep(1.0)
            finally:
                await eng_restore.stop()
            restored_clean = list(hit_paths)

            # Sub-case B2: adding newer unmarked damaged Session_* (header-only + markerless bad IPv6 URL)
            # does not block Chromium from restoring older valid Session_*.
            sess_dir = prof_good / "Default" / "Sessions"
            max_ts = max(int(p.name.split("_", 1)[1]) for p in sess_dir.glob("Session_*"))
            (sess_dir / f"Session_{max_ts + 100}").write_bytes(b"SNSS\x03\x00\x00\x00")
            (sess_dir / f"Session_{max_ts + 200}").write_bytes(
                _make_valid_snss_v3(url="http://[::1/path", include_marker=False)
            )
            assert fury_mod.has_native_session(prof_good, subprofile="Default") is True

            hit_paths.clear()
            good_hit.clear()
            eng_mixed = ChromeEngine(
                prof_good,
                executable=chrome_exe,
                persona=_mac_persona(seed=15),
                headless=False,
                control=False,
                restore_last_session=True,
                startup_urls=(base_url + "/ignored-fallback",),
            )
            await eng_mixed.start()
            try:
                await asyncio.wait_for(good_hit.wait(), timeout=20.0)
                await asyncio.sleep(1.0)
            finally:
                await eng_mixed.stop()
            restored_mixed = list(hit_paths)

            # Sub-case B3: adding newer *marked* Session_* with only an invalid IPv6 URL causes Chromium
            # to commit to that newer file instead of older valid Session_*; fallback prevents a blank window.
            max_ts2 = max(int(p.name.split("_", 1)[1]) for p in sess_dir.glob("Session_*"))
            (sess_dir / f"Session_{max_ts2 + 200}").write_bytes(
                _make_valid_snss_v3(url="http://[::1/path", include_marker=True)
            )
            assert fury_mod.has_native_session(prof_good, subprofile="Default") is False

            eng_marked_bad = ChromeEngine(
                prof_good,
                executable=chrome_exe,
                persona=_mac_persona(seed=15),
                headless=False,
                control=False,
                restore_last_session=True,
                startup_urls=(base_url + "/fallback-marked-ipv6",),
            )
            await eng_marked_bad.start()
            try:
                await asyncio.wait_for(marked_ipv6_fallback_hit.wait(), timeout=20.0)
            finally:
                await eng_marked_bad.stop()
            return restored_clean, restored_mixed
        finally:
            await runner.cleanup()

    restored_clean, restored_mixed = asyncio.run(run_live())
    assert "/native-good" in restored_clean and "/ignored-fallback" not in restored_clean, (
        restored_clean
    )
    assert "/native-good" in restored_mixed and "/ignored-fallback" not in restored_mixed, (
        restored_mixed
    )


@pytest.mark.browser
def test_live_fury_widevine_corrupt_newer_recovers_and_valid_newer_preserved(chrome_exe, tmp_path):
    _require_live_fury_with_widevine(chrome_exe)
    host_src = fury_mod.find_system_widevine_cdm()
    assert host_src is not None

    async def _probe_eme(profile_dir: Path) -> dict[str, object]:
        origin = await Origin("localhost").start()
        eng = ChromeEngine(
            profile_dir,
            executable=chrome_exe,
            persona=_mac_persona(seed=15),
            headless=False,
        )
        try:
            ctx = await eng.start()
            page = ctx.pages[0]
            await page.goto(origin.url + "/")
            return await page.evaluate(
                """async () => {
                  try {
                    const access = await navigator.requestMediaKeySystemAccess(
                      'com.widevine.alpha',
                      [{
                        initDataTypes: ['cenc'],
                        videoCapabilities: [{ contentType: 'video/mp4; codecs="avc1.42E01E"' }]
                      }]
                    );
                    const keys = await access.createMediaKeys();
                    return { ok: true, keySystem: access.keySystem, hasKeys: Boolean(keys) };
                  } catch (e) {
                    return { ok: false, name: e && e.name, message: String(e) };
                  }
                }"""
            )
        finally:
            await eng.stop()
            await origin.stop()

    # Case A: corrupt 16-byte newer Widevine dir gets quarantined non-destructively, host CDM stages, and EME passes.
    prof_corrupt = tmp_path / "prof_corrupt"
    bad_dir = prof_corrupt / "WidevineCdm" / "9.9.9.9"
    bad_plat = bad_dir / "_platform_specific" / host_src.platform_dir
    bad_plat.mkdir(parents=True)
    (bad_plat / "libwidevinecdm.dylib").write_bytes(b"\xcf\xfa\xed\xfe0123456789ab")
    (bad_dir / "manifest.json").write_text(json.dumps({"version": "9.9.9.9"}), encoding="utf-8")
    (bad_dir / "diagnostic.txt").write_text("preserved-evidence", encoding="utf-8")

    wv_corrupt = asyncio.run(_probe_eme(prof_corrupt))
    assert wv_corrupt == {"ok": True, "keySystem": "com.widevine.alpha", "hasKeys": True}, (
        wv_corrupt
    )
    assert not bad_dir.exists()
    assert (prof_corrupt / "WidevineCdm" / "9.9.9.9.invalid" / "diagnostic.txt").read_text(
        encoding="utf-8"
    ) == "preserved-evidence"
    assert (prof_corrupt / "WidevineCdm" / host_src.version).is_dir()

    # Case B: genuinely valid signed newer Widevine is preserved over older host Chrome and passes live EME.
    prof_valid = tmp_path / "prof_valid"
    good_dir = prof_valid / "WidevineCdm" / "9.9.9.9"
    good_plat = good_dir / "_platform_specific" / host_src.platform_dir
    good_plat.mkdir(parents=True)
    manifest_data = json.loads(host_src.manifest_path.read_text(encoding="utf-8"))
    manifest_data["version"] = "9.9.9.9"
    (good_dir / "manifest.json").write_text(json.dumps(manifest_data), encoding="utf-8")
    shutil.copy2(host_src.library_path, good_plat / "libwidevinecdm.dylib")
    if host_src.sig_path is not None:
        shutil.copy2(host_src.sig_path, good_plat / "libwidevinecdm.dylib.sig")

    wv_valid = asyncio.run(_probe_eme(prof_valid))
    assert wv_valid == {"ok": True, "keySystem": "com.widevine.alpha", "hasKeys": True}, wv_valid
    assert good_dir.is_dir()
    assert not (prof_valid / "WidevineCdm" / "9.9.9.9.invalid").exists()
    assert not (prof_valid / "WidevineCdm" / host_src.version).exists()

    # Case C: signed genuine library with incompatible manifest metadata (x-cdm-interface-versions=999)
    # quarantines non-destructively (preserving diagnostic.txt), stages host CDM, and recovers live EME.
    prof_bad_meta = tmp_path / "prof_bad_meta"
    bad_meta_dir = prof_bad_meta / "WidevineCdm" / "9.9.9.9"
    bad_meta_plat = bad_meta_dir / "_platform_specific" / host_src.platform_dir
    bad_meta_plat.mkdir(parents=True)
    bad_meta_manifest = json.loads(host_src.manifest_path.read_text(encoding="utf-8"))
    bad_meta_manifest["version"] = "9.9.9.9"
    bad_meta_manifest["x-cdm-interface-versions"] = "999"
    (bad_meta_dir / "manifest.json").write_text(json.dumps(bad_meta_manifest), encoding="utf-8")
    shutil.copy2(host_src.library_path, bad_meta_plat / "libwidevinecdm.dylib")
    if host_src.sig_path is not None:
        shutil.copy2(host_src.sig_path, bad_meta_plat / "libwidevinecdm.dylib.sig")
    (bad_meta_dir / "diagnostic.txt").write_text("preserved-bad-manifest", encoding="utf-8")

    wv_bad_meta = asyncio.run(_probe_eme(prof_bad_meta))
    assert wv_bad_meta == {"ok": True, "keySystem": "com.widevine.alpha", "hasKeys": True}, (
        wv_bad_meta
    )
    assert not bad_meta_dir.exists()
    assert (prof_bad_meta / "WidevineCdm" / "9.9.9.9.invalid" / "diagnostic.txt").read_text(
        encoding="utf-8"
    ) == "preserved-bad-manifest"
    assert (prof_bad_meta / "WidevineCdm" / host_src.version).is_dir()

    # Case D: overlong decimal token in newer manifest (exceeding Python 4300-digit int() limit)
    # does not crash launch with EngineError; quarantines cleanly and passes live EME via host CDM.
    prof_overlong = tmp_path / "prof_overlong"
    overlong_dir = prof_overlong / "WidevineCdm" / "9.9.9.9"
    overlong_plat = overlong_dir / "_platform_specific" / host_src.platform_dir
    overlong_plat.mkdir(parents=True)
    overlong_manifest = json.loads(host_src.manifest_path.read_text(encoding="utf-8"))
    overlong_manifest["version"] = "9.9.9.9"
    overlong_manifest["x-cdm-interface-versions"] = "9" * 5000
    (overlong_dir / "manifest.json").write_text(json.dumps(overlong_manifest), encoding="utf-8")
    shutil.copy2(host_src.library_path, overlong_plat / "libwidevinecdm.dylib")
    if host_src.sig_path is not None:
        shutil.copy2(host_src.sig_path, overlong_plat / "libwidevinecdm.dylib.sig")
    (overlong_dir / "diagnostic.txt").write_text("preserved-overlong-manifest", encoding="utf-8")

    wv_overlong = asyncio.run(_probe_eme(prof_overlong))
    assert wv_overlong == {"ok": True, "keySystem": "com.widevine.alpha", "hasKeys": True}, (
        wv_overlong
    )
    assert not overlong_dir.exists()
    assert (prof_overlong / "WidevineCdm" / "9.9.9.9.invalid" / "diagnostic.txt").read_text(
        encoding="utf-8"
    ) == "preserved-overlong-manifest"
    assert (prof_overlong / "WidevineCdm" / host_src.version).is_dir()


@pytest.mark.browser
def test_live_fury_runner_nocdp_stop_persists_new_cookie_and_cleans_up(chrome_exe, tmp_path):
    from src.services.browser import process as proc_mod

    _require_live_fury_with_widevine(chrome_exe)
    root = Path(__file__).resolve().parents[2]
    data_dir = tmp_path / "data"
    (data_dir / "alice").mkdir(parents=True)
    profiles_file = data_dir / "profiles.json"

    seen_event = threading.Event()
    relaunch_event = threading.Event()
    state = {"seen_cookie": "", "relaunch_cookie": ""}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return None

        def do_GET(self) -> None:  # noqa: N802
            cookie = self.headers.get("Cookie", "")
            if self.path == "/set":
                body = b"<!doctype html><script>fetch('/seen');</script>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Set-Cookie", "ronc_stop=persisted1; Max-Age=86400; Path=/")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/seen":
                state["seen_cookie"] = cookie
                seen_event.set()
            elif self.path == "/check":
                state["relaunch_cookie"] = cookie
                relaunch_event.set()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    env = _isolated_fury_env(
        FOXPROFILE_PROFILES_FILE=str(profiles_file),
        FOXPROFILE_DATA_DIR=str(data_dir),
        FOXPROFILE_HEADLESS="false",
        FOXPROFILE_RESTORE_TABS="false",
        RONC_NO_CDP="1",
        FOXPROFILE_CHROME_EXECUTABLE=str(chrome_exe),
        FOXPROFILE_CHROME_HOME=str(chrome_exe.parents[4]),
        PYTHONPATH=str(root),
    )

    def _spawn(start_url: str) -> subprocess.Popen[bytes]:
        profiles_file.write_text(
            json.dumps(
                {
                    "alice": {
                        "name": "alice",
                        "engine": "chrome",
                        "os_type": "macos",
                        "start_url": start_url,
                    }
                }
            ),
            encoding="utf-8",
        )
        return subprocess.Popen(
            [
                sys.executable,
                "-m",
                "chrome_engine.runner",
                "alice",
                "None",
                "macos",
                "America/New_York",
                "en-US",
            ],
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )

    def _fury_pid_from_lock() -> int:
        lock_path = data_dir / "alice" / "SingletonLock"
        assert lock_path.is_symlink(), f"Missing SingletonLock at {lock_path}"
        target = os.readlink(lock_path)
        tail = target.rsplit("-", 1)[1] if "-" in target else ""
        assert tail.isdigit(), f"Malformed SingletonLock target: {target!r}"
        pid = int(tail)
        os.kill(pid, 0)
        return pid

    proc1: subprocess.Popen[bytes] | None = None
    proc2: subprocess.Popen[bytes] | None = None
    try:
        proc1 = _spawn(f"http://127.0.0.1:{port}/set")
        lines1 = _read_stdout_until_marker(proc1, "BROWSER_STARTED", timeout=30.0)
        assert "CONTROL:NONE" in lines1, lines1
        assert "BROWSER_STARTED" in lines1, lines1
        assert lines1.index("CONTROL:NONE") < lines1.index("BROWSER_STARTED"), lines1
        fury_pid1 = _fury_pid_from_lock()

        assert seen_event.wait(timeout=20.0), "Fury never requested /seen after /set"
        assert "ronc_stop=persisted1" in state["seen_cookie"], state

        proc_mod.terminate(proc1, "alice")
        assert proc1.returncode == 0, f"Launch 1 runner exited {proc1.returncode}"
        with pytest.raises(ProcessLookupError):
            os.kill(fury_pid1, 0)
        lock_path = data_dir / "alice" / "SingletonLock"
        assert not lock_path.exists() and not lock_path.is_symlink()

        cookies_db = data_dir / "alice" / "Default" / "Cookies"
        assert cookies_db.is_file(), f"Missing Cookies DB at {cookies_db}"
        with sqlite3.connect(cookies_db) as conn:
            rows = conn.execute(
                "SELECT host_key, name FROM cookies WHERE host_key = '127.0.0.1' AND name = 'ronc_stop'"
            ).fetchall()
        assert rows == [("127.0.0.1", "ronc_stop")], f"Cookie dropped on immediate Stop: {rows}"

        proc2 = _spawn(f"http://127.0.0.1:{port}/check")
        lines2 = _read_stdout_until_marker(proc2, "BROWSER_STARTED", timeout=30.0)
        assert "CONTROL:NONE" in lines2, lines2
        assert "BROWSER_STARTED" in lines2, lines2
        fury_pid2 = _fury_pid_from_lock()

        assert relaunch_event.wait(timeout=20.0), "Relaunched Fury never requested /check"
        assert "ronc_stop=persisted1" in state["relaunch_cookie"], state

        proc_mod.terminate(proc2, "alice")
        assert proc2.returncode == 0, f"Launch 2 runner exited {proc2.returncode}"
        with pytest.raises(ProcessLookupError):
            os.kill(fury_pid2, 0)
        assert not lock_path.exists() and not lock_path.is_symlink()
    finally:
        for p in (proc1, proc2):
            if p is not None and p.poll() is None:
                proc_mod.terminate(p, "alice")
        server.shutdown()
        server.server_close()


def test_find_system_widevine_skips_invalid_macho_or_codesign_and_falls_back(tmp_path, monkeypatch):
    chrome = _fake_chrome_bundle(
        tmp_path,
        ["158.0.8127.9", "158.0.8127.10", "158.0.8127.11", "158.0.8127.12"],
        plat="mac_arm64",
        cdm_version="4.10.3112.0",
    )
    versions_dir = (
        chrome / "Contents" / "Frameworks" / "Google Chrome Framework.framework" / "Versions"
    )
    # 158.0.8127.12: corrupt non-Mach-O binary; 158.0.8127.11: wrong-arch Mach-O;
    # 158.0.8127.10: failing codesign; 158.0.8127.9: valid fallback.
    lib12 = (
        versions_dir
        / "158.0.8127.12"
        / "Libraries"
        / "WidevineCdm"
        / "_platform_specific"
        / "mac_arm64"
        / "libwidevinecdm.dylib"
    )
    lib12.write_bytes(b"not-a-macho")
    lib11 = (
        versions_dir
        / "158.0.8127.11"
        / "Libraries"
        / "WidevineCdm"
        / "_platform_specific"
        / "mac_arm64"
        / "libwidevinecdm.dylib"
    )
    lib11.write_bytes(_make_minimal_macho_widevine_dylib(0x01000007))
    lib10 = (
        versions_dir
        / "158.0.8127.10"
        / "Libraries"
        / "WidevineCdm"
        / "_platform_specific"
        / "mac_arm64"
        / "libwidevinecdm.dylib"
    )
    lib9 = (
        versions_dir
        / "158.0.8127.9"
        / "Libraries"
        / "WidevineCdm"
        / "_platform_specific"
        / "mac_arm64"
        / "libwidevinecdm.dylib"
    )
    monkeypatch.setattr(fury_mod, "_verify_widevine_codesign", lambda p: p != lib10)
    src = fury_mod.find_system_widevine_cdm(chrome_candidates=[chrome], platform_dir="mac_arm64")
    assert src is not None
    assert src.library_path == lib9

    monkeypatch.setattr(fury_mod, "_verify_widevine_codesign", lambda _p: False)
    assert (
        fury_mod.find_system_widevine_cdm(chrome_candidates=[chrome], platform_dir="mac_arm64")
        is None
    )


def test_verify_widevine_codesign_pins_google_team_id(tmp_path, monkeypatch):
    is_macos_host = sys.platform == "darwin"
    dummy = tmp_path / "libwidevinecdm.dylib"
    dummy.write_bytes(_make_minimal_macho_widevine_dylib())

    seen_cmds: list[list[str]] = []

    def _fake_run(cmd, **_kwargs):
        seen_cmds.append(list(cmd))
        return type("_P", (), {"returncode": 0})()

    with monkeypatch.context() as mp:
        mp.setattr(fury_mod.sys, "platform", "darwin")
        mp.setattr(fury_mod.subprocess, "run", _fake_run)
        assert fury_mod._verify_widevine_codesign(dummy) is True
        assert seen_cmds == [
            [
                "/usr/bin/codesign",
                "--verify",
                "--strict",
                "-R",
                fury_mod._GOOGLE_DEVELOPER_ID_REQUIREMENT,
                "--",
                str(dummy),
            ]
        ]
        assert "EQHXZ8M8AV" in fury_mod._GOOGLE_DEVELOPER_ID_REQUIREMENT

    if is_macos_host:
        assert fury_mod._verify_widevine_codesign(dummy) is False


@pytest.mark.skipif(sys.platform == "win32", reason="Uses POSIX #!/bin/sh stub and pass_fds")
def test_start_native_fury_honors_single_dash_user_data_dir_for_lock(tmp_path, monkeypatch):
    stub = tmp_path / "Fury"
    capture = tmp_path / "capture.json"
    _write_stub_fury(stub, capture, mode="ok")
    chrome = _fake_chrome_bundle(
        tmp_path, ["158.0.8127.108"], plat="mac_arm64", cdm_version="4.10.3112.0"
    )
    custom_udir = tmp_path / "custom_udir"
    custom_udir.mkdir()

    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(engine_mod, "_NATIVE_FURY_READY_TIMEOUT", 2.0)
    monkeypatch.setattr(engine_mod, "get_release", lambda _v: object())
    monkeypatch.setattr(engine_mod, "verify_release_executable", lambda *_a, **_k: "stub-digest")
    monkeypatch.setattr(engine_mod, "is_verified_fury_bundle", lambda *_a, **_k: True)
    monkeypatch.setattr(fury_mod, "_MACOS_CHROME_CANDIDATES", (chrome,))
    monkeypatch.setattr(fury_mod, "_verify_widevine_codesign", lambda _p: True)

    eng = ChromeEngine(
        tmp_path / "prof",
        platform="macos",
        persona=_mac_persona(),
        executable=stub,
        version=FURY_158_VERSION,
        geoip=False,
        control=False,
        extra_args=(f"-user-data-dir={custom_udir}",),
    )

    async def _run():
        await eng.start()
        assert eng.native_process is not None
        await eng.stop()

    asyncio.run(_run())
    assert (custom_udir / "SingletonLock").is_symlink()


def test_runner_logs_warning_when_extension_resolution_fails(tmp_path, monkeypatch, caplog):
    import logging

    from chrome_engine import runner as runner_mod
    from src.services.browser import cores as cores_mod
    from src.services.browser import extensions as ext_mod

    monkeypatch.chdir(tmp_path)
    for _key in ("DATA_DIR", "PROFILES_FILE", "HEADLESS", "RESTORE_TABS", "CHROME_EXECUTABLE"):
        monkeypatch.delenv(f"RONCPROFILE_{_key}", raising=False)
    monkeypatch.setenv("FOXPROFILE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FOXPROFILE_HEADLESS", "false")
    monkeypatch.setenv("FOXPROFILE_RESTORE_TABS", "false")
    monkeypatch.setenv("RONC_NO_CDP", "1")
    (tmp_path / "data" / "alice").mkdir(parents=True)

    class _FakeProc:
        async def wait(self) -> int:
            return 0

    class _FakeEngine:
        def __init__(self, *_a, **_k):
            self.warnings: list[str] = []
            self.native_process = _FakeProc()

        async def start(self):
            return None

        async def stop(self) -> None:
            return None

    class _BoomExtService:
        def resolve_for_profile(self, _ids):
            raise RuntimeError("extensions store unreadable")

    output: list[str] = []
    monkeypatch.setattr(runner_mod, "_shutdown", asyncio.Event())
    monkeypatch.setattr(runner_mod, "ChromeEngine", _FakeEngine)
    monkeypatch.setattr(runner_mod, "_say", output.append)
    monkeypatch.setattr(runner_mod, "_read_profile_extra", lambda _n: {"extension_ids": ["ext1"]})
    monkeypatch.setattr(runner_mod, "publish_ready_lease_owner", lambda _d: None)
    monkeypatch.setattr(runner_mod, "report_timing", lambda *_a, **_k: None)
    monkeypatch.setattr(cores_mod, "bound_executable", lambda *_a, **_k: tmp_path / "fury")
    monkeypatch.setattr(ext_mod, "ExtensionService", _BoomExtService)

    with caplog.at_level(logging.WARNING, logger="foxprofile.chrome.runner"):
        rc = asyncio.run(
            runner_mod.run_browser("alice", "None", "macos", core_version=FURY_158_VERSION)
        )
    assert rc == 0
    assert any("Failed to resolve extensions for alice" in r.message for r in caplog.records)
    assert any("Could not load configured extensions" in line for line in output)


@pytest.mark.skipif(sys.platform == "win32", reason="Uses POSIX #!/bin/sh stub and pass_fds")
def test_start_native_fury_waits_for_running_chrome_version_after_lock(tmp_path, monkeypatch):
    prof = tmp_path / "prof"
    prof.mkdir(parents=True)
    # Pre-populate a stale same-version RunningChromeVersion to verify refresh detection.
    (prof / "RunningChromeVersion").symlink_to("158.0.8127.89")

    stub = tmp_path / "Fury"
    py_path = stub.with_suffix(".py")
    trigger = tmp_path / "allow_rcv"
    py_path.write_text(
        f"""import os, pathlib, signal, sys, time

signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
user_dir = None
for a in sys.argv[1:]:
    if a.startswith(('--user-data-dir=', '-user-data-dir=')):
        user_dir = a.split('=', 1)[1]
ud = pathlib.Path(user_dir)
lock = ud / 'SingletonLock'
lock.symlink_to(f'testhost-{{os.getpid()}}')
trig = pathlib.Path({str(trigger)!r})
while not trig.exists():
    time.sleep(0.01)
rcv = ud / 'RunningChromeVersion'
rcv.unlink(missing_ok=True)
rcv.symlink_to('158.0.8127.89:1')
while True:
    time.sleep(0.05)
""",
        encoding="utf-8",
    )
    stub.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(py_path))} "$@"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)

    chrome = _fake_chrome_bundle(
        tmp_path, ["158.0.8127.108"], plat="mac_arm64", cdm_version="4.10.3112.0"
    )
    monkeypatch.setattr(engine_mod, "host_os", lambda: "macos")
    monkeypatch.setattr(engine_mod, "_NATIVE_FURY_READY_TIMEOUT", 4.0)
    monkeypatch.setattr(engine_mod, "get_release", lambda _v: object())
    monkeypatch.setattr(engine_mod, "verify_release_executable", lambda *_a, **_k: "stub-digest")
    monkeypatch.setattr(engine_mod, "is_verified_fury_bundle", lambda *_a, **_k: True)
    monkeypatch.setattr(fury_mod, "_MACOS_CHROME_CANDIDATES", (chrome,))
    monkeypatch.setattr(fury_mod, "_verify_widevine_codesign", lambda _p: True)

    eng = ChromeEngine(
        prof,
        platform="macos",
        persona=_mac_persona(),
        executable=stub,
        version=FURY_158_VERSION,
        geoip=False,
        control=False,
    )

    async def _run():
        start_task = asyncio.create_task(eng.start())
        try:
            deadline = asyncio.get_running_loop().time() + 2.0
            while not (prof / "SingletonLock").is_symlink():
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError("Stub never created SingletonLock")
                await asyncio.sleep(0.01)
            # With SingletonLock present but stale RunningChromeVersion unchanged,
            # start() must NOT declare Ready yet.
            await asyncio.sleep(0.15)
            assert not start_task.done()
            trigger.write_text("go", encoding="utf-8")
            await start_task
            assert os.readlink(prof / "RunningChromeVersion") == "158.0.8127.89:1"
        finally:
            await eng.stop()

    asyncio.run(_run())

    trigger.unlink(missing_ok=True)
    (prof / "SingletonLock").unlink(missing_ok=True)
    monkeypatch.setattr(engine_mod, "_NATIVE_FURY_READY_TIMEOUT", 0.25)
    eng2 = ChromeEngine(
        prof,
        platform="macos",
        persona=_mac_persona(),
        executable=stub,
        version=FURY_158_VERSION,
        geoip=False,
        control=False,
    )
    with pytest.raises(
        EngineError, match="acquired profile lock but did not refresh RunningChromeVersion"
    ):
        asyncio.run(eng2.start())
    assert eng2.native_process is None


def test_session_restorable_drops_hostless_and_unsafe_urls(tmp_path):
    from src.services.browser import session

    assert session.restorable(
        [
            "http://",
            "https://",
            "http:foo",
            "http://[::1",
            "http://:8080/bad",
            "http://example.com:99999/bad",
            "file:///etc/passwd",
            "  https://example.com/a ",
            "http://127.0.0.1:8080/ok",
        ]
    ) == ["https://example.com/a", "http://127.0.0.1:8080/ok"]

    for bad_url in ("http://[::1", "http://:8080/bad", "http://example.com:99999/bad"):
        with pytest.raises(ValueError):
            fury_mod.validate_startup_url(bad_url)

    bad_then_good = tmp_path / "p_good"
    bad_then_good.mkdir()
    (bad_then_good / session.TABS_FILE).write_text(
        json.dumps({"tabs": ["http://[::1", "http://:8080/bad", "http://127.0.0.1:9000/good"]}),
        encoding="utf-8",
    )
    assert session.load(str(bad_then_good)) == ["http://127.0.0.1:9000/good"]

    only_bad = tmp_path / "p_only_bad"
    only_bad.mkdir()
    (only_bad / session.TABS_FILE).write_text(
        json.dumps({"tabs": ["http://[::1", "http://:8080/bad", "http://example.com:99999/x"]}),
        encoding="utf-8",
    )
    assert session.load(str(only_bad)) == []


@pytest.mark.browser
def test_live_fury_immediate_stop_after_ready_exits_cleanly(chrome_exe, tmp_path):
    from src.services.browser import lease as lease_mod
    from src.services.browser import process as proc_mod

    if sys.platform != "darwin" or not fury_mod.is_verified_fury_bundle(chrome_exe):
        pytest.skip("requires verified macOS Fury 158 bundle")

    root = Path(__file__).resolve().parents[2]
    data_dir = tmp_path / "data"
    (data_dir / "alice").mkdir(parents=True)
    profiles_file = data_dir / "profiles.json"
    profiles_file.write_text(
        json.dumps({"alice": {"name": "alice", "engine": "chrome", "os_type": "macos"}}),
        encoding="utf-8",
    )

    env = _isolated_fury_env(
        FOXPROFILE_PROFILES_FILE=str(profiles_file),
        FOXPROFILE_DATA_DIR=str(data_dir),
        FOXPROFILE_HEADLESS="false",
        FOXPROFILE_RESTORE_TABS="false",
        RONC_NO_CDP="1",
        FOXPROFILE_CHROME_EXECUTABLE=str(chrome_exe),
        FOXPROFILE_CHROME_HOME=str(chrome_exe.parents[4]),
        PYTHONPATH=str(root),
    )

    lock_path = data_dir / "alice" / "SingletonLock"
    rcv_path = data_dir / "alice" / "RunningChromeVersion"

    for iteration in range(3):
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "chrome_engine.runner",
                "alice",
                "None",
                "macos",
                "America/New_York",
                "en-US",
            ],
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
        try:
            lines = _read_stdout_until_marker(proc, "BROWSER_STARTED", timeout=30.0)
            assert "CONTROL:NONE" in lines, lines
            assert "BROWSER_STARTED" in lines, lines
            assert lock_path.is_symlink(), f"Missing SingletonLock on iter {iteration}"
            assert rcv_path.is_symlink(), f"Missing RunningChromeVersion on iter {iteration}"
            target = os.readlink(lock_path)
            fury_pid = int(target.rsplit("-", 1)[1])

            proc_mod.terminate(proc, "alice")
            remaining_out = (
                proc.stdout.read().decode("utf-8", errors="replace") if proc.stdout else ""
            )
            assert proc.returncode == 0, (
                f"iter={iteration} rc={proc.returncode} out={remaining_out!r}"
            )
            assert (
                "forced" not in remaining_out.lower()
                and "unexpectedly" not in remaining_out.lower()
            )
            with pytest.raises(ProcessLookupError):
                os.kill(fury_pid, 0)
            assert not lock_path.exists() and not lock_path.is_symlink()
            assert not rcv_path.exists() and not rcv_path.is_symlink()
            with lease_mod.profile_lease(data_dir / "alice", session_owner=f"probe-{iteration}"):
                pass
        finally:
            if proc.poll() is None:
                proc_mod.terminate(proc, "alice")


def test_cancellable_socket_aborts_header_stall_and_downloads_normally():
    import http.client
    import socket

    from chrome_engine import fetch as fetch_mod

    req_seen = threading.Event()
    release_stall = threading.Event()

    payload = b"hello-cancellable-socket-" * 4096  # > 8192B buffer to test close-before-body-read

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/stall":
                req_seen.set()
                release_stall.wait(timeout=10.0)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    try:
        port = server.server_address[1]

        # Normal download > 8192B with Connection: close (mirrors urllib's getresponse()->close()).
        ev_ok = threading.Event()
        conn_ok = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        raw_ok = socket.create_connection(("127.0.0.1", port), timeout=5.0)
        wrapper_ok = fetch_mod._CancellableSocket(raw_ok, ev_ok, 5.0)
        conn_ok.sock = wrapper_ok
        try:
            conn_ok.request("GET", "/ok", headers={"Connection": "close"})
            resp = conn_ok.getresponse()
            assert resp.status == 200
            assert conn_ok.sock is None  # HTTPConnection already closed its ref after headers.
            assert resp.read() == payload
            resp.close()
            assert raw_ok.fileno() == -1
        finally:
            conn_ok.close()

        # Header stall aborts promptly when cancel_event is set (even without shutdown/close).
        ev_cancel = threading.Event()
        err: list[BaseException] = []

        def _fetch_stall():
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10.0)
            raw = socket.create_connection(("127.0.0.1", port), timeout=10.0)
            conn.sock = fetch_mod._CancellableSocket(raw, ev_cancel, 10.0)
            try:
                conn.request("GET", "/stall")
                conn.getresponse()
            except BaseException as exc:
                err.append(exc)
            finally:
                conn.close()

        t = threading.Thread(target=_fetch_stall, daemon=True)
        t.start()
        assert req_seen.wait(timeout=5.0)
        t0 = time.monotonic()
        ev_cancel.set()
        t.join(timeout=2.0)
        elapsed = time.monotonic() - t0
        assert not t.is_alive()
        assert elapsed < 1.0, f"cancel took too long: {elapsed:.2f}s"
        assert len(err) == 1 and isinstance(err[0], fetch_mod.InstallCancelled), err
    finally:
        release_stall.set()
        server.shutdown()
        server.server_close()


def test_find_system_widevine_cdm_windows_prefers_newer_component_update(tmp_path, monkeypatch):
    from chrome_engine.release import FURY_159_VERSION

    app_root = tmp_path / "ProgramFiles" / "Google" / "Chrome" / "Application"
    app_wv = app_root / "159.0.8154.113" / "WidevineCdm"
    app_lib = app_wv / "_platform_specific" / "win_x64"
    app_lib.mkdir(parents=True)
    (app_wv / "manifest.json").write_text(
        json.dumps(_widevine_manifest_dict("4.10.2891.0", plat="win_x64")),
        encoding="utf-8",
    )
    (app_lib / "widevinecdm.dll").write_bytes(b"MZ-app")

    ud_root = tmp_path / "LocalAppData" / "Google" / "Chrome" / "User Data" / "WidevineCdm"
    ud_wv = ud_root / "4.10.2900.0"
    ud_lib = ud_wv / "_platform_specific" / "win_x64"
    ud_lib.mkdir(parents=True)
    (ud_wv / "manifest.json").write_text(
        json.dumps(_widevine_manifest_dict("4.10.2900.0", plat="win_x64")),
        encoding="utf-8",
    )
    (ud_lib / "widevinecdm.dll").write_bytes(b"MZ-component")

    monkeypatch.setattr(
        fury_mod,
        "_windows_widevine_candidates",
        lambda: [("app", app_root), ("user_data", ud_root)],
    )
    monkeypatch.setattr(fury_mod, "_is_valid_widevine_binary", lambda *_a, **_k: True)
    monkeypatch.setattr(fury_mod, "_verify_widevine_codesign", lambda _p: True)

    src = fury_mod.find_system_widevine_cdm(platform_dir="win_x64", chrome_version=FURY_159_VERSION)
    assert src is not None
    assert src.version == "4.10.2900.0"
    assert src.library_path == ud_lib / "widevinecdm.dll"


def test_isolated_fury_env_blocks_primary_dotenv_and_host_overrides(tmp_path, monkeypatch):
    """All 7 Fury subprocess envs must block both primary .env files and poisoned host RONCPROFILE_* vars."""
    repo_root = Path(__file__).resolve().parents[2]
    cwd = tmp_path / "repo_cwd"
    cwd.mkdir()
    dotenv_profiles = tmp_path / "dotenv_profiles.json"
    dotenv_data = tmp_path / "dotenv_data"
    dotenv_home = tmp_path / "dotenv_chrome_home"
    dotenv_exe = tmp_path / "dotenv_chrome"
    host_profiles = tmp_path / "host_profiles.json"
    host_data = tmp_path / "host_data"
    host_home = tmp_path / "host_chrome_home"
    host_exe = tmp_path / "host_chrome"
    fixture_profiles = tmp_path / "fixture_profiles.json"
    fixture_data = tmp_path / "fixture_data"
    fixture_home = tmp_path / "fixture_chrome_home"
    fixture_exe = tmp_path / "fixture_chrome"
    (cwd / ".env").write_text(
        "\n".join(
            [
                f"RONCPROFILE_PROFILES_FILE={dotenv_profiles}",
                f"RONCPROFILE_DATA_DIR={dotenv_data}",
                f"RONCPROFILE_CHROME_HOME={dotenv_home}",
                f"RONCPROFILE_CHROME_EXECUTABLE={dotenv_exe}",
                "RONCPROFILE_HEADLESS=virtual",
                "RONCPROFILE_RESTORE_TABS=true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("RONCPROFILE_IGNORE_DOTENV", "0")
    monkeypatch.setenv("RONCPROFILE_PROFILES_FILE", str(host_profiles))
    monkeypatch.setenv("RONCPROFILE_DATA_DIR", str(host_data))
    monkeypatch.setenv("RONCPROFILE_CHROME_HOME", str(host_home))
    monkeypatch.setenv("RONCPROFILE_CHROME_EXECUTABLE", str(host_exe))
    monkeypatch.setenv("RONCPROFILE_HEADLESS", "virtual")
    monkeypatch.setenv("RONCPROFILE_RESTORE_TABS", "true")

    env = _isolated_fury_env(
        FOXPROFILE_PROFILES_FILE=str(fixture_profiles),
        FOXPROFILE_DATA_DIR=str(fixture_data),
        FOXPROFILE_CHROME_HOME=str(fixture_home),
        FOXPROFILE_CHROME_EXECUTABLE=str(fixture_exe),
        FOXPROFILE_HEADLESS="false",
        FOXPROFILE_RESTORE_TABS="false",
        PYTHONPATH=str(repo_root),
    )
    assert env["RONCPROFILE_IGNORE_DOTENV"] == "1"
    assert env["FOXPROFILE_IGNORE_DOTENV"] == "1"

    probe = (
        "import json; from chrome_engine import fetch; from src.core import config; "
        "from src.core.env import env_get; "
        "print(json.dumps({"
        "'profiles': config.PROFILES_FILE, "
        "'data': config.DATA_DIR, "
        "'headless': config.HEADLESS, "
        "'restore_tabs': config.RESTORE_TABS, "
        "'chrome_home': str(fetch.engine_home()), "
        "'env_headless': env_get('HEADLESS'), "
        "'env_exe': env_get('CHROME_EXECUTABLE')"
        "}))"
    )
    res = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    got = json.loads(res.stdout.strip())
    assert got == {
        "profiles": str(fixture_profiles),
        "data": str(fixture_data),
        "headless": False,
        "restore_tabs": False,
        "chrome_home": str(fixture_home),
        "env_headless": "false",
        "env_exe": str(fixture_exe),
    }

    env_no_exe = _isolated_fury_env(
        FOXPROFILE_PROFILES_FILE=str(fixture_profiles),
        FOXPROFILE_DATA_DIR=str(fixture_data),
        FOXPROFILE_CHROME_HOME=str(fixture_home),
        FOXPROFILE_HEADLESS="false",
        FOXPROFILE_RESTORE_TABS="false",
        PYTHONPATH=str(repo_root),
    )
    res_no_exe = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=cwd,
        env=env_no_exe,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(res_no_exe.stdout.strip())["env_exe"] == ""
    for forbidden in (dotenv_data, host_data, dotenv_home, host_home):
        assert not forbidden.exists()
