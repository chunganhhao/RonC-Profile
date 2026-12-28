import pathlib
import re

from src.core.strings import STRINGS

SRC = pathlib.Path(__file__).resolve().parents[1] / "src"


def test_languages_have_same_keys():
    assert set(STRINGS["vi"]) == set(STRINGS["en"])


def test_placeholders_match_between_languages():
    field = re.compile(r"{(\w+)}")
    for key, en in STRINGS["en"].items():
        assert set(field.findall(en)) == set(field.findall(STRINGS["vi"][key])), key


def test_every_used_key_exists():
    used = set()
    for path in SRC.rglob("*.py"):
        used |= set(re.findall(r'get_string\(\s*"(\w+)"', path.read_text(encoding="utf-8")))
    missing = used - set(STRINGS["en"])
    assert not missing, f"get_string keys missing from STRINGS: {sorted(missing)}"


def test_localized_launch_error():
    from src.core.strings import localize_launch_error, set_language

    message = "EngineError: A windows persona cannot be presented consistently on a linux host: native worker WebGPU can reveal the host GPU; use a same-OS profile until a verified native core is available"
    try:
        set_language("vi")
        result = localize_launch_error(message)
        assert "EngineError" not in result
        assert "Windows" in result and "Linux" in result
        assert "hệ điều hành" in result
        set_language("en")
        assert "Chrome profiles must use the same OS" in localize_launch_error(message)
        assert "WebGPU" not in localize_launch_error(message)
        assert localize_launch_error("EngineError: Could not start") == "Could not start"
        assert localize_launch_error("Connection refused") == "Connection refused"
        assert localize_launch_error("") == ""
    finally:
        set_language("en")
