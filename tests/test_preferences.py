"""Desktop choices survive a restart; the profile filter does not."""

import json
from pathlib import Path

import pytest

from src.core import preferences
from src.core.preferences import Preferences


def test_saved_preferences_round_trip(tmp_path):
    path = tmp_path / "preferences.json"
    saved = Preferences("vi", "light", "green", 50, (40.0, 60.0, 1200.0, 760.0))
    assert preferences.save(path, saved)
    assert preferences.load(path) == saved
    assert json.loads(path.read_text(encoding="utf-8"))["window"] == {
        "left": 40.0,
        "top": 60.0,
        "width": 1200.0,
        "height": 760.0,
    }


@pytest.mark.parametrize(
    "content",
    [None, "", "{not json", "[]", '"vi"', "\udcff"],
    ids=["missing", "empty", "corrupt", "list", "string", "undecodable"],
)
def test_missing_or_corrupt_file_falls_back_to_defaults(tmp_path, content):
    path = tmp_path / "preferences.json"
    if content == "\udcff":
        path.write_bytes(b"\xff\xfe\x00")
    elif content is not None:
        path.write_text(content, encoding="utf-8")
    assert preferences.load(path) == Preferences()


def test_invalid_values_are_dropped_one_by_one(tmp_path):
    path = tmp_path / "preferences.json"
    path.write_text(
        json.dumps(
            {
                "language": "fr",
                "theme": "light",
                "accent": "pink",
                "page_size": 50.0,
                "window": {"left": 0, "top": 0, "width": -1, "height": 600},
            }
        ),
        encoding="utf-8",
    )
    assert preferences.load(path) == Preferences(theme="light")


def test_failed_write_keeps_the_previous_file(tmp_path, monkeypatch):
    path = tmp_path / "preferences.json"
    preferences.save(path, Preferences(language="vi"))

    def fail_replace(src, dst):
        assert json.loads(Path(src).read_text(encoding="utf-8"))["language"] == "en"
        raise OSError("disk full")

    monkeypatch.setattr(preferences.os, "replace", fail_replace)
    assert not preferences.save(path, Preferences(language="en"))
    assert preferences.load(path) == Preferences(language="vi")
    assert [p.name for p in tmp_path.iterdir()] == ["preferences.json"]
