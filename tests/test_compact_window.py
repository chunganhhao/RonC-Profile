"""Tests for compact default Camoucat headed window geometry."""

import copy
import json

import pytest
from camoucat import coherence
from camoucat.addons import DefaultAddons
from camoucat.fingerprints import (
    BASELINE_MULTI_TOUCH_POINTS,
    BASELINE_TASKBAR_HEIGHT,
    Screen,
    generate_fingerprint,
)
from camoucat.utils import launch_options

from src.services.browser.runner import _apply_compact_camoufox_window


@pytest.fixture
def synthetic_bundle(tmp_path, monkeypatch):
    """Offline synthetic Camoucat bundle so launch_options() never touches GitHub API."""
    exe = tmp_path / "camoucat-bin"
    exe.write_bytes(b"bin")
    (tmp_path / "application.ini").write_text("[App]\nVersion=159.0-beta.48\n", encoding="utf-8")
    (tmp_path / "properties.json").write_text(json.dumps([]), encoding="utf-8")
    for target_os in ("macos", "windows", "linux"):
        fdir = tmp_path / "fontconfigs" / target_os
        fdir.mkdir(parents=True, exist_ok=True)
        (fdir / "fonts.conf").write_text("<fontconfig/>", encoding="utf-8")
    monkeypatch.setattr("camoucat.utils.has_display", lambda _env: False)
    monkeypatch.setattr(
        "camoucat.utils.host_gpu", lambda *_a, **_kw: ("Apple", "Apple M1, or similar")
    )
    return str(exe)


def _sample_fp(
    *, width: int = 1920, height: int = 1080, chrome_h: int = 86, dpr: float = 2.0
) -> dict:
    return {
        "navigator": {
            "userAgent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:159.0) Gecko/20100101 Firefox/159.0",
            "platform": "MacIntel",
            "hardwareConcurrency": 8,
            "maxTouchPoints": 0,
        },
        "screen": {
            "width": width,
            "height": height,
            "availWidth": width,
            "availHeight": height - 25,
            "availLeft": 0,
            "availTop": 25,
            "colorDepth": 24,
            "pixelDepth": 24,
        },
        "window": {
            "outerWidth": width - 20,
            "outerHeight": height - 60,
            "innerWidth": width - 36,
            "innerHeight": height - 60 - chrome_h,
            "screenX": 10,
            "screenY": 12,
            "devicePixelRatio": dpr,
        },
    }


def test_apply_compact_camoufox_window_sets_coherent_compact_bounds(monkeypatch):
    monkeypatch.delenv("FOXPROFILE_WINDOW_SCALE", raising=False)
    monkeypatch.setattr("camoucat.utils.has_display", lambda _env: False)
    fp = _sample_fp()
    fp_snapshot = copy.deepcopy(fp)
    launch_config: dict = {"fingerprint": fp}

    _apply_compact_camoufox_window(launch_config, fp, "Notion")

    assert fp == fp_snapshot
    assert launch_config.get("i_know_what_im_doing") is True
    cfg = launch_config["config"]
    ow, oh = cfg["window.outerWidth"], cfg["window.outerHeight"]
    iw, ih = cfg["window.innerWidth"], cfg["window.innerHeight"]
    sx, sy = cfg["window.screenX"], cfg["window.screenY"]

    assert 0.30 <= (ow * oh) / (1920 * 1080) <= 0.45
    assert iw <= ow <= cfg["screen.availWidth"] <= cfg["screen.width"]
    assert ih <= oh <= cfg["screen.availHeight"] <= cfg["screen.height"]
    assert oh - ih >= coherence.BROWSER_CHROME_HEIGHT
    assert 0 <= sx <= cfg["screen.width"] - ow
    assert 0 <= sy <= cfg["screen.height"] - oh
    assert cfg["screen.availTop"] == 25
    assert not any(k.startswith("navigator.") for k in cfg)


def test_apply_compact_camoufox_window_repairs_zoomed_dpr_without_mutating_fp(
    monkeypatch, synthetic_bundle
):
    monkeypatch.delenv("FOXPROFILE_WINDOW_SCALE", raising=False)
    fp = _sample_fp(width=1920, height=1080, dpr=1.25)
    fp_snapshot = copy.deepcopy(fp)
    launch_config: dict = {"os": "macos", "fingerprint": fp, "headless": False}

    _apply_compact_camoufox_window(launch_config, fp, "zoom-mac")

    assert fp == fp_snapshot
    cfg = launch_config["config"]
    assert cfg["screen.width"] == 2400
    assert cfg["screen.height"] == 1350
    assert cfg["window.devicePixelRatio"] == 1.0

    opts = launch_options(
        os="macos",
        fingerprint=fp,
        headless=False,
        config=cfg,
        i_know_what_im_doing=True,
        executable_path=synthetic_bundle,
        exclude_addons=[DefaultAddons.UBO],
    )
    assert "env" in opts


def test_apply_compact_camoufox_window_clamps_to_smaller_display_and_preserves_baseline(
    monkeypatch, synthetic_bundle
):
    monkeypatch.delenv("FOXPROFILE_WINDOW_SCALE", raising=False)
    monkeypatch.setattr("camoucat.utils.has_display", lambda _env: True)
    monkeypatch.setattr(
        "camoucat.utils.get_screen_cons", lambda _h=False: Screen(max_width=1920, max_height=1080)
    )
    monkeypatch.setattr("camoucat.utils._physical_scale", lambda _c, _p=None: 1.0)

    fp = generate_fingerprint(os="windows")
    fp["screen"]["width"] = 3840
    fp["screen"]["height"] = 2160
    fp["screen"]["availWidth"] = 3840
    fp["screen"]["availHeight"] = 2160
    fp["screen"]["availLeft"] = 0
    fp["screen"]["availTop"] = 0
    fp["window"]["outerWidth"] = 3840
    fp["window"]["outerHeight"] = 2160
    fp["window"]["innerWidth"] = 3824
    fp["window"]["innerHeight"] = 2120  # 40px delta < BROWSER_CHROME_HEIGHT
    fp["window"]["devicePixelRatio"] = 1
    fp["navigator"]["maxTouchPoints"] = 10
    fp_snapshot = copy.deepcopy(fp)

    launch_config: dict = {"os": "windows", "fingerprint": fp, "headless": False}
    _apply_compact_camoufox_window(launch_config, fp, "win-4k")

    assert fp == fp_snapshot
    cfg = launch_config["config"]
    assert cfg["screen.width"] == 1920
    assert cfg["screen.height"] == 1080
    assert cfg["screen.availHeight"] == 1080 - BASELINE_TASKBAR_HEIGHT["win"]
    assert cfg["navigator.maxTouchPoints"] == BASELINE_MULTI_TOUCH_POINTS
    assert "navigator.hardwareConcurrency" in cfg
    assert cfg["window.outerWidth"] <= 1920
    assert cfg["window.outerHeight"] <= cfg["screen.availHeight"]
    assert cfg["window.outerHeight"] - cfg["window.innerHeight"] >= coherence.BROWSER_CHROME_HEIGHT

    opts = launch_options(
        os="windows",
        fingerprint=fp,
        headless=False,
        config=launch_config["config"],
        i_know_what_im_doing=True,
        executable_path=synthetic_bundle,
        exclude_addons=[DefaultAddons.UBO],
    )
    assert "env" in opts


def test_apply_compact_camoufox_window_noop_at_full_scale(monkeypatch):
    monkeypatch.setenv("FOXPROFILE_WINDOW_SCALE", "1.0")
    fp = _sample_fp()
    launch_config: dict = {"fingerprint": fp}

    _apply_compact_camoufox_window(launch_config, fp, "Notion")

    assert "config" not in launch_config
    assert "i_know_what_im_doing" not in launch_config


def test_apply_compact_camoufox_window_omitted_vs_empty_config_equivalence(
    monkeypatch, synthetic_bundle
):
    monkeypatch.delenv("FOXPROFILE_WINDOW_SCALE", raising=False)
    monkeypatch.setattr("camoucat.utils.has_display", lambda _env: True)
    monkeypatch.setattr(
        "camoucat.utils.get_screen_cons", lambda _h=False: Screen(max_width=1920, max_height=1080)
    )
    monkeypatch.setattr("camoucat.utils._physical_scale", lambda _c, _p=None: 1.0)

    fp = generate_fingerprint(os="windows")
    fp["navigator"]["hardwareConcurrency"] = 6
    fp["navigator"]["maxTouchPoints"] = 10

    lc_omitted: dict = {"os": "windows", "fingerprint": fp, "headless": False}
    lc_empty: dict = {"os": "windows", "fingerprint": fp, "headless": False, "config": {}}
    _apply_compact_camoufox_window(lc_omitted, fp, "win-eq")
    _apply_compact_camoufox_window(lc_empty, fp, "win-eq")
    assert lc_omitted["config"] == lc_empty["config"]

    opts_base = launch_options(
        os="windows",
        fingerprint=fp,
        headless=False,
        executable_path=synthetic_bundle,
        exclude_addons=[DefaultAddons.UBO],
    )
    opts_omitted = launch_options(
        os="windows",
        fingerprint=fp,
        headless=False,
        config=lc_omitted["config"],
        i_know_what_im_doing=True,
        executable_path=synthetic_bundle,
        exclude_addons=[DefaultAddons.UBO],
    )
    opts_empty = launch_options(
        os="windows",
        fingerprint=fp,
        headless=False,
        config=lc_empty["config"],
        i_know_what_im_doing=True,
        executable_path=synthetic_bundle,
        exclude_addons=[DefaultAddons.UBO],
    )
    assert opts_omitted["env"] == opts_empty["env"]
    assert (
        lc_omitted["config"]["navigator.hardwareConcurrency"]
        == lc_empty["config"]["navigator.hardwareConcurrency"]
    )
    assert lc_empty["config"]["navigator.maxTouchPoints"] == BASELINE_MULTI_TOUCH_POINTS
    assert opts_base["env"] != {}

    # Genuinely caller-pinned cores remain preserved.
    lc_pinned: dict = {
        "os": "windows",
        "fingerprint": fp,
        "headless": False,
        "config": {"navigator.hardwareConcurrency": 6},
    }
    _apply_compact_camoufox_window(lc_pinned, fp, "win-eq")
    assert lc_pinned["config"]["navigator.hardwareConcurrency"] == 6
    assert lc_pinned["config"]["navigator.maxTouchPoints"] == BASELINE_MULTI_TOUCH_POINTS


def test_apply_compact_camoufox_window_preserves_nonzero_dock_offset(monkeypatch):
    monkeypatch.delenv("FOXPROFILE_WINDOW_SCALE", raising=False)
    monkeypatch.setattr("camoucat.utils.has_display", lambda _env: False)
    fp = _sample_fp(width=1920, height=1080)
    fp["navigator"]["platform"] = "Linux x86_64"
    fp["navigator"]["userAgent"] = (
        "Mozilla/5.0 (X11; Linux x86_64; rv:159.0) Gecko/20100101 Firefox/159.0"
    )
    fp["screen"]["availLeft"] = 66
    fp["screen"]["availWidth"] = 1854
    fp["screen"]["availTop"] = 27
    fp["screen"]["availHeight"] = 1053
    lc: dict = {"os": "linux", "fingerprint": fp, "headless": False}
    _apply_compact_camoufox_window(lc, fp, "dock-linux")
    assert lc["config"]["screen.availLeft"] == 66
    assert lc["config"]["screen.availTop"] == 27
    assert lc["config"]["screen.availLeft"] + lc["config"]["screen.availWidth"] <= 1920


def test_apply_compact_camoufox_window_pins_cross_os_dpr_on_macos_host(
    monkeypatch, synthetic_bundle
):
    from src.services.browser import runner as runner_mod

    monkeypatch.delenv("FOXPROFILE_WINDOW_SCALE", raising=False)
    monkeypatch.setattr("camoucat.utils.has_display", lambda _env: False)
    monkeypatch.setattr(runner_mod.sys, "platform", "darwin")

    for dpr, expected_pref in ((1, "1"), (1.25, "1.25")):
        fp = _sample_fp(width=1920, height=1080, dpr=dpr)
        fp["navigator"]["platform"] = "Win32"
        fp["navigator"]["userAgent"] = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:159.0) Gecko/20100101 Firefox/159.0"
        )
        fp["screen"]["availTop"] = 0
        fp["screen"]["availHeight"] = 1032
        lc: dict = {"os": "windows", "fingerprint": fp, "headless": False}
        _apply_compact_camoufox_window(lc, fp, f"win-dpr-{dpr}")
        assert lc["config"]["window.devicePixelRatio"] == dpr

        opts = launch_options(
            os="windows",
            fingerprint=fp,
            headless=False,
            config=lc["config"],
            i_know_what_im_doing=True,
            executable_path=synthetic_bundle,
            exclude_addons=[DefaultAddons.UBO],
        )
        assert opts["firefox_user_prefs"]["layout.css.devPixelsPerPx"] == expected_pref

    # Same-OS macOS profile on darwin host is left unpinned.
    mac_fp = _sample_fp(width=1512, height=982, dpr=2.0)
    mac_lc: dict = {"os": "macos", "fingerprint": mac_fp, "headless": False}
    _apply_compact_camoufox_window(mac_lc, mac_fp, "mac-same-os")
    assert "window.devicePixelRatio" not in mac_lc["config"]

    # Caller-provided layout.css.devPixelsPerPx (including "-1" follow-system) is respected.
    win_fp = _sample_fp(width=1920, height=1080, dpr=1)
    win_fp["navigator"]["platform"] = "Win32"
    win_fp["navigator"]["userAgent"] = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:159.0) Gecko/20100101 Firefox/159.0"
    )
    for caller_pref in ("1.5", "-1"):
        caller_lc: dict = {
            "os": "windows",
            "fingerprint": win_fp,
            "headless": False,
            "firefox_user_prefs": {"layout.css.devPixelsPerPx": caller_pref},
        }
        _apply_compact_camoufox_window(caller_lc, win_fp, "win-caller-scale")
        assert "window.devicePixelRatio" not in caller_lc["config"]
        assert caller_lc["firefox_user_prefs"]["layout.css.devPixelsPerPx"] == caller_pref


def test_apply_cross_os_dpr_pref_sets_dev_pixels_when_compact_skipped(monkeypatch):
    from src.services.browser import runner as runner_mod

    monkeypatch.setattr(runner_mod.sys, "platform", "darwin")

    # Cross-OS Windows profile with plausible DPR sets devPixelsPerPx without adding "config".
    fp = _sample_fp(width=1536, height=864, dpr=1.25)
    fp["navigator"]["platform"] = "Win32"
    fp["navigator"]["userAgent"] = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:159.0) Gecko/20100101 Firefox/159.0"
    )
    fp["screen"]["availTop"] = 0
    fp["screen"]["availHeight"] = 816
    lc: dict = {"os": "windows", "fingerprint": fp, "headless": True}
    runner_mod._apply_cross_os_dpr_pref(lc, fp, "windows")
    assert "config" not in lc
    assert lc["firefox_user_prefs"]["layout.css.devPixelsPerPx"] == "1.25"

    # Zoomed DPR is left untouched so camoucat.utils.launch_options can repair it.
    zoom_fp = _sample_fp(width=1760, height=990, dpr=1.0909)
    zoom_fp["navigator"]["platform"] = "Win32"
    zoom_fp["navigator"]["userAgent"] = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:159.0) Gecko/20100101 Firefox/159.0"
    )
    zoom_lc: dict = {"os": "windows", "fingerprint": zoom_fp, "headless": True}
    runner_mod._apply_cross_os_dpr_pref(zoom_lc, zoom_fp, "windows")
    assert "firefox_user_prefs" not in zoom_lc

    # Same-OS macOS profile is a no-op.
    mac_lc: dict = {"os": "macos", "fingerprint": _sample_fp(dpr=2.0), "headless": True}
    runner_mod._apply_cross_os_dpr_pref(mac_lc, mac_lc["fingerprint"], "macos")
    assert "firefox_user_prefs" not in mac_lc

    # Already pinned config["window.devicePixelRatio"] is a no-op.
    pinned_lc: dict = {
        "os": "windows",
        "fingerprint": fp,
        "headless": False,
        "config": {"window.devicePixelRatio": 1},
    }
    runner_mod._apply_cross_os_dpr_pref(pinned_lc, fp, "windows")
    assert "firefox_user_prefs" not in pinned_lc

    # Linux headful full-scale launch skips devPixelsPerPx to avoid camoucat clamp/size mismatch.
    monkeypatch.setattr(runner_mod.sys, "platform", "linux")
    lin_lc: dict = {"os": "windows", "fingerprint": fp, "headless": False}
    runner_mod._apply_cross_os_dpr_pref(lin_lc, fp, "windows")
    assert "firefox_user_prefs" not in lin_lc


def test_cross_os_dpr_clears_stale_persisted_pref_after_os_switch(
    monkeypatch, tmp_path, synthetic_bundle
):
    from src.services.browser import runner as runner_mod

    monkeypatch.delenv("FOXPROFILE_WINDOW_SCALE", raising=False)
    monkeypatch.setattr("camoucat.utils.has_display", lambda _env: False)
    monkeypatch.setattr(runner_mod.sys, "platform", "darwin")

    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    prefs_js = profile_dir / "prefs.js"

    # Launch 1: Windows profile on macOS host pins devPixelsPerPx to "1".
    win_fp = _sample_fp(width=1920, height=1080, dpr=1)
    win_fp["navigator"]["platform"] = "Win32"
    win_fp["navigator"]["userAgent"] = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:159.0) Gecko/20100101 Firefox/159.0"
    )
    win_fp["screen"]["availTop"] = 0
    win_fp["screen"]["availHeight"] = 1032
    win_lc: dict = {
        "os": "windows",
        "fingerprint": win_fp,
        "headless": False,
        "user_data_dir": str(profile_dir),
    }
    _apply_compact_camoufox_window(win_lc, win_fp, "os-switch")
    runner_mod._apply_cross_os_dpr_pref(win_lc, win_fp, "windows")
    win_opts = launch_options(
        os="windows",
        fingerprint=win_fp,
        headless=False,
        config=win_lc["config"],
        i_know_what_im_doing=True,
        user_data_dir=str(profile_dir),
        executable_path=synthetic_bundle,
        exclude_addons=[DefaultAddons.UBO],
    )
    assert win_opts["firefox_user_prefs"]["layout.css.devPixelsPerPx"] == "1"

    # Simulate Firefox persisting the pinned scale in prefs.js across sessions.
    prefs_js.write_text('user_pref("layout.css.devPixelsPerPx", "1");\n', encoding="utf-8")

    # Launch 2: Same persistent profile switched to macOS (plausible dpr=2.0) clears stale "1".
    mac_fp = _sample_fp(width=1512, height=982, dpr=2.0)
    for headless in (False, True):
        mac_lc: dict = {
            "os": "macos",
            "fingerprint": mac_fp,
            "headless": headless,
            "user_data_dir": str(profile_dir),
        }
        if not headless:
            _apply_compact_camoufox_window(mac_lc, mac_fp, "os-switch")
        runner_mod._apply_cross_os_dpr_pref(mac_lc, mac_fp, "macos")
        assert mac_lc["firefox_user_prefs"]["layout.css.devPixelsPerPx"] == "-1.0"
        mac_opts = launch_options(
            os="macos",
            fingerprint=mac_fp,
            headless=headless,
            config=mac_lc.get("config"),
            firefox_user_prefs=mac_lc["firefox_user_prefs"],
            i_know_what_im_doing=bool(mac_lc.get("i_know_what_im_doing")),
            user_data_dir=str(profile_dir),
            executable_path=synthetic_bundle,
            exclude_addons=[DefaultAddons.UBO],
        )
        assert mac_opts["firefox_user_prefs"]["layout.css.devPixelsPerPx"] == "-1.0"

    # Launch 3: Once prefs.js holds stock "-1.0", the helper becomes a no-op.
    prefs_js.write_text('user_pref("layout.css.devPixelsPerPx", "-1.0");\n', encoding="utf-8")
    clean_lc: dict = {
        "os": "macos",
        "fingerprint": mac_fp,
        "headless": True,
        "user_data_dir": str(profile_dir),
    }
    runner_mod._apply_cross_os_dpr_pref(clean_lc, mac_fp, "macos")
    assert "firefox_user_prefs" not in clean_lc

    # Guard cases with stale "1" in prefs.js.
    prefs_js.write_text('user_pref("layout.css.devPixelsPerPx", "1");\n', encoding="utf-8")

    # 1) Explicit caller devPixelsPerPx is preserved.
    caller_lc: dict = {
        "os": "macos",
        "fingerprint": mac_fp,
        "headless": True,
        "user_data_dir": str(profile_dir),
        "firefox_user_prefs": {"layout.css.devPixelsPerPx": "1.5"},
    }
    runner_mod._apply_cross_os_dpr_pref(caller_lc, mac_fp, "macos")
    assert caller_lc["firefox_user_prefs"]["layout.css.devPixelsPerPx"] == "1.5"

    # 2) Zoomed macOS fingerprint (dpr=1.25) is left alone so upstream repair runs.
    zoom_fp = _sample_fp(width=1920, height=1080, dpr=1.25)
    zoom_lc: dict = {
        "os": "macos",
        "fingerprint": zoom_fp,
        "headless": True,
        "user_data_dir": str(profile_dir),
    }
    runner_mod._apply_cross_os_dpr_pref(zoom_lc, zoom_fp, "macos")
    assert "firefox_user_prefs" not in zoom_lc
    zoom_opts = launch_options(
        os="macos",
        fingerprint=zoom_fp,
        headless=True,
        user_data_dir=str(profile_dir),
        executable_path=synthetic_bundle,
        exclude_addons=[DefaultAddons.UBO],
    )
    assert zoom_opts["firefox_user_prefs"]["layout.css.devPixelsPerPx"] == "1"

    # 3) Linux headful full-scale launch with stale "1.25" resets cleanly to "-1.0".
    prefs_js.write_text('user_pref("layout.css.devPixelsPerPx", "1.25");\n', encoding="utf-8")
    monkeypatch.setattr(runner_mod.sys, "platform", "linux")
    lin_lc2: dict = {
        "os": "windows",
        "fingerprint": win_fp,
        "headless": False,
        "user_data_dir": str(profile_dir),
    }
    runner_mod._apply_cross_os_dpr_pref(lin_lc2, win_fp, "windows")
    assert lin_lc2["firefox_user_prefs"]["layout.css.devPixelsPerPx"] == "-1.0"
    lin_opts = launch_options(
        os="windows",
        fingerprint=win_fp,
        headless=False,
        firefox_user_prefs=lin_lc2["firefox_user_prefs"],
        user_data_dir=str(profile_dir),
        executable_path=synthetic_bundle,
        exclude_addons=[DefaultAddons.UBO],
    )
    assert lin_opts["firefox_user_prefs"]["layout.css.devPixelsPerPx"] == "-1.0"
