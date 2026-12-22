import re
import sys

import pytest

from chrome_engine import release
from chrome_engine.release import UnsupportedPlatformError


def test_default_version_is_pinned_for_every_platform():
    assert release.default_version("macos") == release.FURY_158_VERSION
    assert release.default_version("linux-x64") == release.LEGACY_148_VERSION
    assert release.default_version("windows-x64") == release.LEGACY_148_VERSION

    rel = release.get_release(host="macos")
    assert rel.version == release.FURY_158_VERSION
    assert set(rel.assets) == {"macos"}
    asset = rel.asset_for("macos")
    assert re.fullmatch(r"[0-9a-f]{64}", asset.sha256)
    assert asset.size > 50_000_000
    assert asset.url.startswith("https://github.com/furyteamtop/fury-antidetect-browser/releases/")
    assert asset.bundle_sha256 == release.FURY_158_MACOS_BUNDLE_SHA256

    for legacy_host in ("linux-x64", "windows-x64"):
        legacy_rel = release.get_release(host=legacy_host)
        assert legacy_rel.version == release.LEGACY_148_VERSION
        assert set(legacy_rel.assets) == {"windows-x64", "linux-x64", "macos"}
        for legacy_asset in legacy_rel.assets.values():
            assert re.fullmatch(r"[0-9a-f]{64}", legacy_asset.sha256)
            assert legacy_asset.size > 50_000_000
            assert legacy_asset.url.startswith(
                "https://github.com/adryfish/fingerprint-chromium/releases/"
            )
            assert legacy_rel.version in legacy_asset.url


def test_150_is_not_the_default():
    # 150.0.7871.186 crashes the renderer when an emoji is drawn on a canvas.
    assert not release.DEFAULT_VERSION.startswith("150.")


def test_current_assets_do_not_silently_retire_legacy_shield():
    assert not any(
        asset.native_realms for rel in release.RELEASES.values() for asset in rel.assets.values()
    )


def test_fury_158_is_pinned_explicitly_for_macos_arm64_only():
    assert release.default_version() == release.DEFAULT_VERSION
    base_rel = release.get_release(release.LEGACY_148_VERSION)
    assert base_rel.activation_blocked_reason is None
    fury_rel = release.get_release(release.FURY_158_VERSION)
    assert fury_rel.activation_blocked_reason is None
    assert set(fury_rel.assets) == {"macos"}
    asset = fury_rel.asset_for("macos")
    assert asset.url == (
        "https://github.com/furyteamtop/fury-antidetect-browser/releases/download/"
        "v0.7.5/fury-core-0.7.5-macos-arm64.tar.xz"
    )
    assert asset.sha256 == "8503663f768c5a9d04593e84cec8598edf1f9f9d9abc13b8489cb89c2cf0a509"
    assert asset.size == 109460412
    assert asset.kind == "tar.xz"
    assert asset.executable == "Fury.app/Contents/MacOS/Fury"
    assert asset.bundle_sha256 == release.FURY_158_MACOS_BUNDLE_SHA256
    for unsupported in ("windows-x64", "linux-x64"):
        with pytest.raises(UnsupportedPlatformError, match="no build for"):
            fury_rel.asset_for(unsupported)


def test_unknown_version():
    with pytest.raises(ValueError, match="Unknown fingerprint-chromium version"):
        release.get_release("1.2.3")


@pytest.mark.parametrize(
    ("system", "machine", "expected"),
    [
        ("win32", "AMD64", "windows-x64"),
        ("linux", "x86_64", "linux-x64"),
        ("darwin", "arm64", "macos"),
    ],
)
def test_host_platform(system, machine, expected):
    assert release.host_platform(system, machine) == expected


@pytest.mark.parametrize(
    ("system", "machine"),
    [("linux", "aarch64"), ("win32", "ARM64"), ("freebsd", "amd64"), ("darwin", "x86_64")],
)
def test_host_platform_unsupported(system, machine):
    with pytest.raises(UnsupportedPlatformError):
        release.host_platform(system, machine)


@pytest.mark.parametrize(
    ("system", "expected"), [("win32", "windows"), ("darwin", "macos"), ("linux", "linux")]
)
def test_host_os(system, expected):
    assert release.host_os(system) == expected


def test_asset_for_missing_platform():
    with pytest.raises(UnsupportedPlatformError, match="no build for"):
        release.get_release().asset_for("linux-arm64")


def test_rosetta_python_counts_as_apple_silicon(monkeypatch):
    monkeypatch.setattr(release.sys, "platform", "darwin")
    monkeypatch.setattr(release.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(release, "_under_rosetta", lambda: True)
    assert release.host_platform() == "macos"


def test_intel_mac_is_unsupported(monkeypatch):
    monkeypatch.setattr(release.sys, "platform", "darwin")
    monkeypatch.setattr(release.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(release, "_under_rosetta", lambda: False)
    with pytest.raises(UnsupportedPlatformError):
        release.host_platform()


def test_chrome_prefetch_unsupported_reason_checks_host_default_assets(monkeypatch):
    from src.services.browser import chrome_prefetch

    for host in ("macos", "linux-x64", "windows-x64"):
        monkeypatch.setattr(release, "host_platform", lambda h=host: h)
        assert chrome_prefetch.unsupported_reason() is None

    monkeypatch.setattr(
        release,
        "host_platform",
        lambda: (_ for _ in ()).throw(
            UnsupportedPlatformError("No fingerprint-chromium build for darwin/x86_64")
        ),
    )
    reason = chrome_prefetch.unsupported_reason()
    assert reason is not None and "darwin/x86_64" in reason


def test_infer_unbound_chrome_version_protects_legacy_profiles(tmp_path, monkeypatch):
    import json

    monkeypatch.setattr(release, "host_platform", lambda: "macos")
    # Brand-new / pre-launch profiles resolve to macOS default (Fury 158).
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    assert release.infer_unbound_chrome_version(fresh) == release.FURY_158_VERSION
    (fresh / "Default").mkdir()
    (fresh / "Default" / "Preferences").write_text("{}", encoding="utf-8")
    assert release.infer_unbound_chrome_version(fresh) == release.FURY_158_VERSION

    # Explicit 158.x Preferences stays on Fury 158 even with Cookies/Web Data present.
    p158 = tmp_path / "p158"
    (p158 / "Default").mkdir(parents=True)
    (p158 / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "158.0.8127.89"}}), encoding="utf-8"
    )
    (p158 / "Default" / "Cookies").write_bytes(b"sqlite")
    assert release.infer_unbound_chrome_version(p158) == release.FURY_158_VERSION

    # Explicit 148.x Preferences, legacy SQLite markers without 158 stamp, or corrupt Preferences -> 148.
    p148 = tmp_path / "p148"
    (p148 / "Default").mkdir(parents=True)
    (p148 / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "148.0.7778.215"}}), encoding="utf-8"
    )
    assert release.infer_unbound_chrome_version(p148) == release.LEGACY_148_VERSION

    legacy_data = tmp_path / "legacy_data"
    (legacy_data / "Default").mkdir(parents=True)
    (legacy_data / "Default" / "Web Data").write_bytes(b"sqlite")
    assert release.infer_unbound_chrome_version(legacy_data) == release.LEGACY_148_VERSION

    corrupt = tmp_path / "corrupt"
    (corrupt / "Default").mkdir(parents=True)
    (corrupt / "Default" / "Preferences").write_text("{bad", encoding="utf-8")
    with pytest.raises(ValueError, match="Cannot inspect Chromium Preferences"):
        release.infer_unbound_chrome_version(corrupt)

    corrupt_ls = tmp_path / "corrupt_ls"
    corrupt_ls.mkdir()
    (corrupt_ls / "Local State").write_text("{bad", encoding="utf-8")
    with pytest.raises(ValueError, match="Cannot inspect Chromium Local State"):
        release.infer_unbound_chrome_version(corrupt_ls)

    unknown_ver = tmp_path / "unknown_ver"
    (unknown_ver / "Default").mkdir(parents=True)
    (unknown_ver / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "160.0.0.0"}}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="Unsupported or unrecognized Chromium version"):
        release.infer_unbound_chrome_version(unknown_ver)

    # Linux/Windows hosts default to 148 for brand-new profiles, without masking 158/corrupt provenance.
    monkeypatch.setattr(release, "host_platform", lambda: "linux-x64")
    assert release.infer_unbound_chrome_version(fresh) == release.LEGACY_148_VERSION
    assert release.infer_unbound_chrome_version(p158) == release.FURY_158_VERSION
    with pytest.raises(ValueError, match="Cannot inspect Chromium Preferences"):
        release.infer_unbound_chrome_version(corrupt)

    # Subprofile + Last Version + symlink guards (Codex §8 #1/#3 & §10 #1).
    monkeypatch.setattr(release, "host_platform", lambda: "macos")
    sub158 = tmp_path / "sub158"
    (sub158 / "Profile 1").mkdir(parents=True)
    (sub158 / "Last Version").write_text("158.0.8127.89", encoding="utf-8")
    (sub158 / "Local State").write_text(
        json.dumps({"profile": {"last_used": "Profile 1", "info_cache": {"Profile 1": {}}}}),
        encoding="utf-8",
    )
    (sub158 / "Profile 1" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "158.0.8127.89"}}), encoding="utf-8"
    )
    (sub158 / "Profile 1" / "Cookies").write_bytes(b"sqlite")
    assert release.infer_unbound_chrome_version(sub158) == release.FURY_158_VERSION

    # Confirmed 158 root + active 158 Profile 1 + stale inactive Default 148 resolves to 158,
    # while explicitly targeting Default or conflicting --profile-directory fails closed.
    (sub158 / "Default").mkdir()
    (sub158 / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "148.0.7778.215"}}), encoding="utf-8"
    )
    assert release.infer_unbound_chrome_version(sub158) == release.FURY_158_VERSION
    assert (
        release.infer_unbound_chrome_version(sub158, extra_args=("--profile-directory=Profile 1",))
        == release.FURY_158_VERSION
    )
    with pytest.raises(ValueError, match="Conflicting Chromium version provenance"):
        release.infer_unbound_chrome_version(sub158, extra_args=("--profile-directory=Default",))
    with pytest.raises(ValueError, match="Ambiguous --profile-directory"):
        release.infer_unbound_chrome_version(
            sub158,
            extra_args=("--profile-directory=Profile 1", "--profile-directory=Default"),
        )

    # Missing or 148 Last Version alongside 158 Profile 1 + 148 Default fails closed.
    (sub158 / "Last Version").unlink()
    with pytest.raises(ValueError, match="Conflicting Chromium version provenance"):
        release.infer_unbound_chrome_version(sub158)
    (sub158 / "Last Version").write_text("148.0.7778.215", encoding="utf-8")
    with pytest.raises(ValueError, match="Conflicting Chromium version provenance"):
        release.infer_unbound_chrome_version(sub158)

    sub_legacy_marker = tmp_path / "sub_legacy_marker"
    (sub_legacy_marker / "Profile 1").mkdir(parents=True)
    (sub_legacy_marker / "Profile 1" / "Cookies").write_bytes(b"sqlite")
    assert release.infer_unbound_chrome_version(sub_legacy_marker) == release.LEGACY_148_VERSION

    root_link = tmp_path / "root_link"
    root_link.symlink_to(sub158)
    with pytest.raises(ValueError, match="Refusing symlinked profile directory"):
        release.infer_unbound_chrome_version(root_link)

    lv_link = tmp_path / "lv_link"
    lv_link.mkdir()
    (lv_link / "Last Version").symlink_to(sub158 / "Last Version")
    with pytest.raises(ValueError, match="Refusing symlinked Last Version"):
        release.infer_unbound_chrome_version(lv_link)

    sub_link = tmp_path / "sub_link"
    sub_link.mkdir()
    (sub_link / "Profile 1").symlink_to(sub158 / "Profile 1")
    with pytest.raises(ValueError, match="Refusing symlinked subprofile directory"):
        release.infer_unbound_chrome_version(sub_link)

    prefs_link = tmp_path / "prefs_link"
    (prefs_link / "Default").mkdir(parents=True)
    (prefs_link / "Default" / "Preferences").symlink_to(sub158 / "Default" / "Preferences")
    with pytest.raises(ValueError, match="Refusing symlinked Preferences"):
        release.infer_unbound_chrome_version(prefs_link)

    marker_link = tmp_path / "marker_link"
    (marker_link / "Default").mkdir(parents=True)
    (marker_link / "Default" / "Cookies").symlink_to(sub158 / "Profile 1" / "Cookies")
    with pytest.raises(ValueError, match="Refusing symlinked profile marker"):
        release.infer_unbound_chrome_version(marker_link)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows strips trailing spaces from directory names",
)
def test_infer_unbound_chrome_version_rejects_corrupt_stamps_and_unlisted_symlinks(
    tmp_path, monkeypatch
):
    import json

    monkeypatch.setattr(release, "host_platform", lambda: "macos")

    # P1 #1: malformed Last Version alongside Cookies marker must fail closed (never fall back to 148).
    for bad_root in ("148.broken", "158.broken", "148.0.7778", "148.0.7778.215.1", ""):
        p_bad_lv = tmp_path / f"bad_lv_{bad_root or 'empty'}"
        (p_bad_lv / "Default").mkdir(parents=True)
        (p_bad_lv / "Last Version").write_text(bad_root, encoding="utf-8")
        (p_bad_lv / "Default" / "Cookies").write_bytes(b"sqlite")
        with pytest.raises(ValueError, match="Chromium"):
            release.infer_unbound_chrome_version(p_bad_lv)

    # P1 #1: present non-string / empty / malformed last_chrome_version or non-dict extensions fails closed.
    for idx, bad_prefs in enumerate(
        (
            {"extensions": {"last_chrome_version": 158}},
            {"extensions": {"last_chrome_version": None}},
            {"extensions": {"last_chrome_version": ""}},
            {"extensions": {"last_chrome_version": "158.broken"}},
            {"extensions": {"last_chrome_version": "148.broken"}},
            {"extensions": "corrupt"},
        )
    ):
        p_bad_pref = tmp_path / f"bad_pref_{idx}"
        (p_bad_pref / "Default").mkdir(parents=True)
        (p_bad_pref / "Default" / "Preferences").write_text(json.dumps(bad_prefs), encoding="utf-8")
        (p_bad_pref / "Default" / "Cookies").write_bytes(b"sqlite")
        with pytest.raises(ValueError, match="Chromium"):
            release.infer_unbound_chrome_version(p_bad_pref)

    # Genuinely absent last_chrome_version + Cookies marker preserves legacy 148 fallback.
    p_absent = tmp_path / "absent_ver"
    (p_absent / "Default").mkdir(parents=True)
    (p_absent / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {}}), encoding="utf-8"
    )
    (p_absent / "Default" / "Cookies").write_bytes(b"sqlite")
    assert release.infer_unbound_chrome_version(p_absent) == release.LEGACY_148_VERSION

    # P2 #2A: active 158-only profile without root Last Version resolves to 158;
    # inactive 158 alongside unversioned active Default without Last Version fails closed.
    p_active_158_noroot = tmp_path / "active_158_noroot"
    (p_active_158_noroot / "Profile 1").mkdir(parents=True)
    (p_active_158_noroot / "Local State").write_text(
        json.dumps({"profile": {"last_used": "Profile 1"}}), encoding="utf-8"
    )
    (p_active_158_noroot / "Profile 1" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "158.0.8127.89"}}), encoding="utf-8"
    )
    (p_active_158_noroot / "Profile 1" / "Cookies").write_bytes(b"sqlite")
    assert release.infer_unbound_chrome_version(p_active_158_noroot) == release.FURY_158_VERSION

    (p_active_158_noroot / "Default").mkdir()
    (p_active_158_noroot / "Default" / "Cookies").write_bytes(b"sqlite")
    (p_active_158_noroot / "Local State").write_text(
        json.dumps({"profile": {"last_used": "Default"}}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="Conflicting Chromium version provenance"):
        release.infer_unbound_chrome_version(p_active_158_noroot)

    # P2 #2B: unlisted inactive Custom symlink inside profile_dir fails closed without dereferencing,
    # whereas runtime Singleton* lock symlinks on a valid 158 profile remain tolerated unless targeted.
    sibling_custom = tmp_path / "sibling_custom"
    sibling_custom.mkdir()
    (sibling_custom / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "158.0.8127.89"}}), encoding="utf-8"
    )
    (sibling_custom / "Cookies").write_bytes(b"sqlite")

    p_unlisted_link = tmp_path / "unlisted_link"
    (p_unlisted_link / "Default").mkdir(parents=True)
    (p_unlisted_link / "Last Version").write_text("158.0.8127.89", encoding="utf-8")
    (p_unlisted_link / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "158.0.8127.89"}}), encoding="utf-8"
    )
    for lock_name, target in (
        ("SingletonLock", "host-12345"),
        ("SingletonCookie", "987654321"),
        ("SingletonSocket", "/tmp/nonexistent-sock"),
        ("RunningChromeVersion", "158.0.8127.89"),
    ):
        (p_unlisted_link / lock_name).symlink_to(target)
    assert release.infer_unbound_chrome_version(p_unlisted_link) == release.FURY_158_VERSION
    for targeted in ("SingletonLock", "RunningChromeVersion"):
        with pytest.raises(ValueError, match="Refusing symlinked subprofile directory"):
            release.infer_unbound_chrome_version(
                p_unlisted_link, extra_args=(f"--profile-directory={targeted}",)
            )

    (p_unlisted_link / "Custom").symlink_to(sibling_custom)
    with pytest.raises(ValueError, match="Refusing unsupported symlinked profile entry"):
        release.infer_unbound_chrome_version(p_unlisted_link)

    # Codex §14.1: split '--profile-directory' token must fail closed in shared parser & preflight.
    assert release.requested_subprofiles(("--profile-directory=Profile 1",)) == ["Profile 1"]
    p_mixed_split = tmp_path / "mixed_split"
    (p_mixed_split / "Default").mkdir(parents=True)
    (p_mixed_split / "Profile 1").mkdir(parents=True)
    (p_mixed_split / "Last Version").write_text("158.0.8127.89", encoding="utf-8")
    (p_mixed_split / "Local State").write_text(
        json.dumps({"profile": {"last_used": "Default"}}), encoding="utf-8"
    )
    (p_mixed_split / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "148.0.7778.215"}}), encoding="utf-8"
    )
    (p_mixed_split / "Profile 1" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "158.0.8127.89"}}), encoding="utf-8"
    )
    assert (
        release.infer_unbound_chrome_version(
            p_mixed_split, extra_args=("--profile-directory=Profile 1",)
        )
        == release.FURY_158_VERSION
    )
    bad_selectors = (
        ("--profile-directory", "Profile 1"),
        ("--profile-directory",),
        ("-profile-directory=Default",),
        ("-profile-directory", "Default"),
        ("-profile-directory",),
        ("--profile-directory=Profile 1", "-profile-directory=Default"),
        ("--Profile-Directory=Default",),
        ("/profile-directory=Default",),
        ("/profile-directory",),
    )
    for idx, bad_selector in enumerate(bad_selectors):
        with pytest.raises(ValueError, match="--profile-directory=<name>"):
            release.requested_subprofiles(bad_selector)
        with pytest.raises(ValueError, match="--profile-directory=<name>"):
            release.infer_unbound_chrome_version(p_mixed_split, extra_args=bad_selector)
        with pytest.raises(ValueError, match="--profile-directory=<name>"):
            release.infer_unbound_chrome_version(
                tmp_path / f"fresh_bad_{idx}", extra_args=bad_selector
            )
    (p_mixed_split / "Local State").write_text(
        json.dumps({"profile": {"last_used": "Profile 1"}}), encoding="utf-8"
    )
    for bad_selector in (("-profile-directory=Default",), ("--Profile-Directory=Default",)):
        with pytest.raises(ValueError, match="--profile-directory=<name>"):
            release.infer_unbound_chrome_version(p_mixed_split, extra_args=bad_selector)

    # Codex §18.1 #1: end-of-options '--' terminator must fail closed in shared parser & preflight.
    assert release.parse_chromium_switch("--") is None
    for term_args in (
        ("--",),
        ("--", "--profile-directory=Profile 1"),
        ("--profile-directory=Profile 1", "--"),
    ):
        with pytest.raises(ValueError, match="argument terminator"):
            release.requested_subprofiles(term_args)
        with pytest.raises(ValueError, match="argument terminator"):
            release.infer_unbound_chrome_version(p_mixed_split, extra_args=term_args)
        with pytest.raises(ValueError, match="argument terminator"):
            release.infer_unbound_chrome_version(tmp_path / "fresh_term", extra_args=term_args)
    (p_mixed_split / "Local State").write_text(
        json.dumps({"profile": {"last_used": "Default"}}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="argument terminator"):
        release.infer_unbound_chrome_version(
            p_mixed_split, extra_args=("--", "--profile-directory=Profile 1")
        )
    assert (
        release.infer_unbound_chrome_version(
            p_mixed_split, extra_args=("--profile-directory=Profile 1",)
        )
        == release.FURY_158_VERSION
    )

    # Codex §20.1 (P1): outer-whitespace tokens must fail closed before profile selection.
    assert release.parse_chromium_switch(" -- ") is None
    assert release.parse_chromium_switch(" --profile-directory=Default ") == (
        "--",
        "profile-directory",
        "=",
        "Default",
    )
    p_mixed_padded = tmp_path / "mixed_padded"
    (p_mixed_padded / "Default").mkdir(parents=True)
    (p_mixed_padded / "Profile 1").mkdir(parents=True)
    (p_mixed_padded / "Profile 1 ").mkdir(parents=True)
    (p_mixed_padded / "Last Version").write_text("158.0.8127.89", encoding="utf-8")
    (p_mixed_padded / "Local State").write_text(
        json.dumps({"profile": {"last_used": "Default"}}), encoding="utf-8"
    )
    (p_mixed_padded / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "148.0.7778.215"}}), encoding="utf-8"
    )
    (p_mixed_padded / "Profile 1" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "148.0.7778.215"}}), encoding="utf-8"
    )
    (p_mixed_padded / "Profile 1 " / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": "158.0.8127.89"}}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="Conflicting Chromium version provenance"):
        release.infer_unbound_chrome_version(
            p_mixed_padded, extra_args=("--profile-directory=Profile 1",)
        )
    padded_args_list = (
        ("--profile-directory=Profile 1 ",),
        (" --profile-directory=Profile 1",),
        ("\t--profile-directory=Profile 1\n",),
        ("--profile-directory=Profile 1\u00a0",),
        (" --",),
        ("-- ",),
        (" -- ",),
        ("\t--\n",),
        (" -- ", "--profile-directory=Profile 1"),
        ("--profile-directory=Profile 1", " -- "),
        (" --disable-features=KeychainKeyProviderUserDataDirProtection",),
    )
    for idx, padded_args in enumerate(padded_args_list):
        with pytest.raises(ValueError, match="outer whitespace"):
            release.requested_subprofiles(padded_args)
        with pytest.raises(ValueError, match="outer whitespace"):
            release.infer_unbound_chrome_version(p_mixed_padded, extra_args=padded_args)
        with pytest.raises(ValueError, match="outer whitespace"):
            release.infer_unbound_chrome_version(p_mixed_split, extra_args=padded_args)
        with pytest.raises(ValueError, match="outer whitespace"):
            release.infer_unbound_chrome_version(
                tmp_path / f"fresh_padded_{idx}", extra_args=padded_args
            )


def test_fury_159_is_pinned_with_windows_and_macos_assets_and_activation_gate():
    rel = release.get_release(release.FURY_159_VERSION)
    assert rel.activation_blocked_reason is not None
    assert set(rel.assets) == {"windows-x64", "macos"}
    win = rel.asset_for("windows-x64")
    assert win.url == (
        "https://github.com/furyteamtop/fury-antidetect-browser/releases/download/"
        "v0.10.3/fury-core-0.10.3-windows-x64.tar.xz"
    )
    assert win.sha256 == "3928d3e9c8d844781e70b893ddd562aeb7914a8c1a686aa141b325116e31f9c1"
    assert win.size == 157106084
    assert win.executable == "Fury/chrome.exe"
    assert win.bundle_sha256 == release.FURY_159_WINDOWS_BUNDLE_SHA256
    mac = rel.asset_for("macos")
    assert mac.sha256 == "ffa3f378181db6986f177bc26b97659c59c8493e72e921533bf40161b7a195ae"
    assert mac.size == 109902420
    assert mac.executable == "Fury.app/Contents/MacOS/Fury"
    assert mac.bundle_sha256 == release.FURY_159_MACOS_BUNDLE_SHA256


def test_infer_unbound_chrome_version_handles_159_and_conflicts(tmp_path, monkeypatch):
    import json

    monkeypatch.setattr(release, "host_platform", lambda: "windows-x64")
    p159 = tmp_path / "p159"
    (p159 / "Default").mkdir(parents=True)
    (p159 / "Last Version").write_text(release.FURY_159_VERSION, encoding="utf-8")
    (p159 / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"last_chrome_version": release.FURY_159_VERSION}}),
        encoding="utf-8",
    )
    (p159 / "Default" / "Cookies").write_bytes(b"sqlite")
    assert release.infer_unbound_chrome_version(p159) == release.FURY_159_VERSION

    # 159 vs 148 and 159 vs 158 must fail closed.
    for other in (release.LEGACY_148_VERSION, release.FURY_158_VERSION):
        p_mix = tmp_path / f"mix_{other}"
        (p_mix / "Default").mkdir(parents=True)
        (p_mix / "Last Version").write_text(release.FURY_159_VERSION, encoding="utf-8")
        (p_mix / "Default" / "Preferences").write_text(
            json.dumps({"extensions": {"last_chrome_version": other}}),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="Conflicting Chromium version provenance"):
            release.infer_unbound_chrome_version(p_mix)
