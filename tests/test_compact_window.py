"""Tests for compact default Camoufox headed window geometry."""

import copy

from camoufox import coherence
from camoufox.fingerprints import (
    BASELINE_MULTI_TOUCH_POINTS,
    BASELINE_TASKBAR_HEIGHT,
    Screen,
    generate_fingerprint,
)
from camoufox.utils import launch_options

from src.services.browser.runner import _apply_compact_camoufox_window


def _sample_fp(*, width: int = 1920, height: int = 1080, chrome_h: int = 86) -> dict:
    return {
        "navigator": {
            "userAgent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:158.0) Gecko/20100101 Firefox/158.0",
            "platform": "MacIntel",
            "hardwareConcurrency": 8,
            "maxTouchPoints": 0,
        },
        "screen": {
            "width": width,
            "height": height,
            "availWidth": width,
            "availHeight": height - 25,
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
            "devicePixelRatio": 2.0,
        },
    }


def test_apply_compact_camoufox_window_sets_coherent_compact_bounds(monkeypatch):
    monkeypatch.delenv("FOXPROFILE_WINDOW_SCALE", raising=False)
    monkeypatch.setattr("camoufox.utils.has_display", lambda _env: False)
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
    assert not any(k.startswith("navigator.") for k in cfg)


def test_apply_compact_camoufox_window_clamps_to_smaller_display_and_preserves_baseline(
    monkeypatch,
):
    monkeypatch.delenv("FOXPROFILE_WINDOW_SCALE", raising=False)
    monkeypatch.setattr("camoufox.utils.has_display", lambda _env: True)
    monkeypatch.setattr(
        "camoufox.utils.get_screen_cons", lambda _h=False: Screen(max_width=1920, max_height=1080)
    )
    monkeypatch.setattr("camoufox.utils._physical_scale", lambda _c, _p=None: 1.0)

    fp = generate_fingerprint(os="windows")
    fp["screen"]["width"] = 3840
    fp["screen"]["height"] = 2160
    fp["screen"]["availWidth"] = 3840
    fp["screen"]["availHeight"] = 2160
    fp["window"]["outerWidth"] = 3840
    fp["window"]["outerHeight"] = 2160
    fp["window"]["innerWidth"] = 3824
    fp["window"]["innerHeight"] = 2120  # 40px delta < BROWSER_CHROME_HEIGHT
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

    # Verify full Camoufox launch_options() succeeds without display-overflow ValueError
    opts = launch_options(
        os="windows",
        fingerprint=fp,
        headless=False,
        config=launch_config["config"],
        i_know_what_im_doing=True,
    )
    assert "env" in opts


def test_apply_compact_camoufox_window_noop_at_full_scale(monkeypatch):
    monkeypatch.setenv("FOXPROFILE_WINDOW_SCALE", "1.0")
    fp = _sample_fp()
    launch_config: dict = {"fingerprint": fp}

    _apply_compact_camoufox_window(launch_config, fp, "Notion")

    assert "config" not in launch_config
    assert "i_know_what_im_doing" not in launch_config


def test_apply_compact_camoufox_window_omitted_vs_empty_config_equivalence(monkeypatch):
    monkeypatch.delenv("FOXPROFILE_WINDOW_SCALE", raising=False)
    monkeypatch.setattr("camoufox.utils.has_display", lambda _env: True)
    monkeypatch.setattr(
        "camoufox.utils.get_screen_cons", lambda _h=False: Screen(max_width=1920, max_height=1080)
    )
    monkeypatch.setattr("camoufox.utils._physical_scale", lambda _c, _p=None: 1.0)

    fp = generate_fingerprint(os="windows")
    fp["navigator"]["hardwareConcurrency"] = 6
    fp["navigator"]["maxTouchPoints"] = 10

    lc_omitted: dict = {"os": "windows", "fingerprint": fp, "headless": False}
    lc_empty: dict = {"os": "windows", "fingerprint": fp, "headless": False, "config": {}}
    _apply_compact_camoufox_window(lc_omitted, fp, "win-eq")
    _apply_compact_camoufox_window(lc_empty, fp, "win-eq")
    assert lc_omitted["config"] == lc_empty["config"]

    opts_base = launch_options(os="windows", fingerprint=fp, headless=False)
    opts_omitted = launch_options(
        os="windows",
        fingerprint=fp,
        headless=False,
        config=lc_omitted["config"],
        i_know_what_im_doing=True,
    )
    opts_empty = launch_options(
        os="windows",
        fingerprint=fp,
        headless=False,
        config=lc_empty["config"],
        i_know_what_im_doing=True,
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
