import json
import sys
import types

import pytest

from src.services.browser import fingerprint


@pytest.fixture
def fake_generator(monkeypatch):
    """Replace camoucat's generator so tests need no browser or model download."""
    calls = []

    def generate_fingerprint(os=None):
        calls.append(os)
        return {
            "navigator": {"platform": f"{os}-{len(calls)}", "hardwareConcurrency": 8},
            "screen": {"width": 1920, "height": 1080},
        }

    module = types.ModuleType("camoucat.fingerprints")
    module.generate_fingerprint = generate_fingerprint
    monkeypatch.setitem(sys.modules, "camoucat.fingerprints", module)
    return calls


def test_first_load_generates_and_saves(tmp_path, fake_generator):
    fp = fingerprint.load_or_create(str(tmp_path), "windows")
    assert fake_generator == ["windows"]
    saved = json.loads((tmp_path / "fingerprint.json").read_text(encoding="utf-8"))
    assert saved == {"os": "windows", "fingerprint": fp}


def test_second_load_reuses_saved(tmp_path, fake_generator):
    first = fingerprint.load_or_create(str(tmp_path), "windows")
    second = fingerprint.load_or_create(str(tmp_path), "windows")
    assert first == second
    assert fake_generator == ["windows"]


def test_os_change_regenerates(tmp_path, fake_generator):
    fingerprint.load_or_create(str(tmp_path), "windows")
    mac = fingerprint.load_or_create(str(tmp_path), "macos")
    assert fake_generator == ["windows", "macos"]
    assert mac["navigator"]["platform"].startswith("macos")


def test_corrupt_file_regenerates(tmp_path, fake_generator):
    (tmp_path / "fingerprint.json").write_text("{broken", encoding="utf-8")
    fingerprint.load_or_create(str(tmp_path), "linux")
    assert fake_generator == ["linux"]


def test_read_error_propagates_without_regenerating(monkeypatch, tmp_path, fake_generator):
    fp_path = tmp_path / "fingerprint.json"
    original = json.dumps({"os": "linux", "fingerprint": {"kept": True}}).encode("utf-8")
    fp_path.write_bytes(original)
    real_open = fingerprint.os.open
    denied = False

    def deny_first_open(path, flags, *args, **kwargs):
        nonlocal denied
        if not denied and str(path) == str(fp_path):
            denied = True
            raise PermissionError("temporary read denial")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(fingerprint.os, "open", deny_first_open)
    with pytest.raises(PermissionError, match="temporary read denial"):
        fingerprint.load_or_create(str(tmp_path), "linux")
    assert denied is True
    assert fake_generator == []
    assert fp_path.read_bytes() == original


def test_non_object_fingerprint_json_rejected_without_overwrite(tmp_path, fake_generator):
    fp_path = tmp_path / "fingerprint.json"
    fp_path.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="expected object, got list"):
        fingerprint.load_or_create(str(tmp_path), "linux")
    assert fp_path.read_text(encoding="utf-8") == "[]"
    assert fake_generator == []


def test_reset_and_summary(tmp_path, fake_generator):
    assert fingerprint.summary(str(tmp_path)) is None
    fingerprint.load_or_create(str(tmp_path), "windows")
    assert fingerprint.summary(str(tmp_path)) == {
        "os": "windows",
        "platform": "windows-1",
        "screen": "1920x1080",
        "hardware_concurrency": 8,
    }
    assert fingerprint.reset(str(tmp_path)) is True
    assert fingerprint.reset(str(tmp_path)) is False
    assert fingerprint.summary(str(tmp_path)) is None


def test_reset_forgets_the_kept_locale(tmp_path):
    (tmp_path / fingerprint.GEO_LOCALE_FILE).write_text("{}", encoding="utf-8")
    assert fingerprint.reset(str(tmp_path)) is True
    assert not (tmp_path / fingerprint.GEO_LOCALE_FILE).exists()
