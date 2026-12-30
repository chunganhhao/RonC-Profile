import json
import sys

import pytest

from src.services.browser import cores, search


@pytest.fixture
def policy(tmp_path, monkeypatch):
    bundle = tmp_path / "Camoucat.app" / "Contents"
    exe = bundle / "MacOS" / "camoucat"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"bin")
    path = bundle / "Resources" / "distribution" / "policies.json"
    path.parent.mkdir(parents=True)
    monkeypatch.delenv("CAMOUCAT_EXECUTABLE_PATH", raising=False)
    monkeypatch.delenv("CAMOUFOX_EXECUTABLE_PATH", raising=False)
    monkeypatch.setattr(cores, "resolve_camoufox_executable", lambda **_kw: (exe, "159.0-beta.48"))
    return path


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file mode bits")
def test_legacy_policy_changes_only_search_and_is_idempotent(policy):
    other = {"DisableTelemetry": True, "ExtensionSettings": {"*": {"installation_mode": "blocked"}}}
    data = {
        "policies": dict(
            other,
            SearchEngines={
                "Default": "None",
                "PreventInstalls": True,
                "Remove": ["Google", "Bing"],
                "Add": [
                    {"Name": "None", "URLTemplate": "http://127.0.0.1"},
                    {"Name": "Custom", "URLTemplate": "https://example.org/?q={searchTerms}"},
                ],
            },
        )
    }
    policy.write_text(json.dumps(data))
    policy.chmod(0o644)
    assert search.ensure_google_search()
    actual = json.loads(policy.read_text())["policies"]
    assert {k: actual[k] for k in other} == other
    engines = actual.pop("SearchEngines")
    assert engines["Default"] == "Google"
    assert engines["Remove"] == ["Bing"]
    assert engines["PreventInstalls"] is True
    assert engines["Add"][-1] == {
        "Name": "Google",
        "Method": "GET",
        "URLTemplate": "https://www.google.com/search?q={searchTerms}",
    }
    assert engines["Add"][0]["Name"] == "Custom"
    before = policy.read_bytes()
    assert not search.ensure_google_search()
    assert policy.read_bytes() == before
    assert policy.stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("data", [{}, {"policies": {"SearchEngines": {"Default": "Custom"}}}])
def test_other_builds_and_custom_policy_unchanged(policy, data):
    policy.write_text(json.dumps(data))
    before = policy.read_bytes()
    assert not search.ensure_google_search()
    assert policy.read_bytes() == before


def test_missing_policy_is_noop(policy):
    assert not search.ensure_google_search()
    assert not policy.exists()


def test_failed_replace_preserves_original(policy, monkeypatch):
    policy.write_text(
        json.dumps(
            {
                "policies": {
                    "SearchEngines": {
                        "Default": "None",
                        "Add": [{"Name": "None", "URLTemplate": "http://127.0.0.1"}],
                    }
                }
            }
        )
    )
    before = policy.read_bytes()

    def fail(*_):
        raise PermissionError("read-only bundle")

    monkeypatch.setattr(search.os, "replace", fail)
    with pytest.raises(PermissionError):
        search.ensure_google_search()
    assert policy.read_bytes() == before
    assert list(policy.parent.iterdir()) == [policy]


def test_explicit_binary_uses_its_resources(policy, monkeypatch):
    root = policy.parents[3] / "Custom.app" / "Contents"
    exe = root / "MacOS" / "camoufox"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"bin")
    target = root / "Resources" / "distribution" / "policies.json"
    target.parent.mkdir(parents=True)
    target.write_text(
        json.dumps(
            {
                "policies": {
                    "SearchEngines": {
                        "Default": "None",
                        "Add": [{"Name": "None", "URLTemplate": "http://127.0.0.1"}],
                    }
                }
            }
        )
    )
    monkeypatch.setenv("CAMOUFOX_EXECUTABLE_PATH", str(exe))
    assert search.ensure_google_search(str(exe))
    assert not policy.exists()


def test_env_override_empty_camoucat_shadows_legacy_camoufox(tmp_path, monkeypatch):
    from camoucat.product import PRODUCT

    legacy_exe = tmp_path / "legacy" / "Camoufox.app" / "Contents" / "MacOS" / "camoufox"
    legacy_exe.parent.mkdir(parents=True)
    legacy_exe.write_bytes(b"bin")
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path / "staging"))
    monkeypatch.setenv("CAMOUFOX_EXECUTABLE_PATH", str(legacy_exe))
    monkeypatch.setenv("CAMOUCAT_EXECUTABLE_PATH", "")
    assert PRODUCT.getenv("EXECUTABLE_PATH") == ""
    monkeypatch.setattr(
        cores, "_camoufox_cache_dirs", lambda: (tmp_path / "empty_cat", tmp_path / "empty_fox")
    )
    assert cores.resolve_camoufox_executable() == (None, None)

    monkeypatch.setenv("CAMOUCAT_EXECUTABLE_PATH", "   ")
    assert cores.resolve_camoufox_executable() == (None, None)

    monkeypatch.delenv("CAMOUCAT_EXECUTABLE_PATH", raising=False)
    exe, _ = cores.resolve_camoufox_executable()
    assert exe == legacy_exe.absolute()
