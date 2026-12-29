"""Unit and workflow policy tests for release automation and read-only update checks."""

from __future__ import annotations

import os
import re
import runpy
import shutil
import subprocess
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from src.api.app import VERSION as API_VERSION
from src.api.app import create_app
from src.core.strings import STRINGS
from src.core.version import APP_VERSION, GITHUB_SLUG, RELEASES_PAGE_URL, parse_semver
from src.desktop_shortcut import _app_version
from src.services.updates import UpdateCheckerService

ROOT = Path(__file__).resolve().parents[1]
RELEASE_NOTES = runpy.run_path(str(ROOT / "scripts" / "release_notes.py"))
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
NEEDS_BASH = pytest.mark.skipif(
    os.name == "nt" or not shutil.which("bash"), reason="GitHub Actions Linux shell"
)


def test_single_version_source_parity(tmp_path):
    pyproject_text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version\s*=\s*"([^"]+)"', pyproject_text, flags=re.MULTILINE)
    assert match is not None
    assert match.group(1) == APP_VERSION
    assert API_VERSION == APP_VERSION
    assert STRINGS["en"]["footer_version"] == f"Version: v{APP_VERSION}"
    assert STRINGS["vi"]["footer_version"] == f"Phiên bản: v{APP_VERSION}"
    assert _app_version(ROOT) == APP_VERSION
    # Fallback when pyproject.toml is absent also uses APP_VERSION.
    assert _app_version(tmp_path) == APP_VERSION


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2.6.1", (2, 6, 1)),
        ("v2.6.1", (2, 6, 1)),
        ("0.10.0", (0, 10, 0)),
        ("v2.7.0-rc1", None),
        ("v02.6.1", None),
        ("2.6", None),
        ("latest", None),
    ],
)
def test_parse_semver(raw, expected):
    assert parse_semver(raw) == expected


@pytest.mark.parametrize("tag", ["v2.6.1", "v2.6.0", "v2.5.0"])
def test_release_notes_extracts_real_bilingual_changelogs(tag):
    md = RELEASE_NOTES["build_release_notes"](ROOT, tag, verify_version=(tag == f"v{APP_VERSION}"))
    version = tag[1:]
    assert f"## English — RonC Profile {tag}" in md
    assert f"## Tiếng Việt — RonC Profile {tag}" in md
    assert f"docker pull ghcr.io/chunganhhao/ronc-profile:{version}" in md
    assert "git pull && pip install -r requirements.txt" in md
    assert "docker compose pull && docker compose up -d" in md


def test_release_notes_rejects_mismatch_and_invalid_tags(tmp_path):
    build = RELEASE_NOTES["build_release_notes"]
    with pytest.raises(ValueError, match="strict stable semver"):
        build(ROOT, "v2.7.0-rc1", verify_version=False)
    with pytest.raises(ValueError, match="does not match tag"):
        build(ROOT, "v2.6.0", verify_version=True)

    (tmp_path / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.0.0]\n\n- Added X\n", encoding="utf-8"
    )
    (tmp_path / "CHANGELOG.vi.md").write_text(
        "# Changelog\n\n## 2.0.0\n\n- Other\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="CHANGELOG.vi.md"):
        build(tmp_path, "v1.0.0", verify_version=False)


def test_release_workflow_policy_and_privilege_separation():
    events = WORKFLOW.get("on", WORKFLOW.get(True))
    assert events["push"] == {"tags": ["v*"]}
    assert WORKFLOW["permissions"] == {"contents": "read"}
    assert WORKFLOW["concurrency"]["cancel-in-progress"] is False

    verify = WORKFLOW["jobs"]["verify"]
    publish = WORKFLOW["jobs"]["publish-release"]
    assert verify["permissions"] == {"contents": "read"}
    assert publish["permissions"] == {"contents": "write"}
    assert publish["needs"] == "verify"
    assert "needs.verify.outputs.should_release == 'true'" in publish["if"]

    for step in verify["steps"] + publish["steps"]:
        if "uses" in step:
            assert re.fullmatch(r"[\w/-]+@[0-9a-f]{40}", step["uses"]), step["uses"]

    # publish-release MUST NEVER check out or run repo code under contents: write.
    assert not any(s.get("uses", "").startswith("actions/checkout@") for s in publish["steps"])
    assert publish["steps"][0]["with"]["digest-mismatch"] == "error"


@NEEDS_BASH
@pytest.mark.parametrize(
    "event,ref,deleted,expected",
    [
        ("push", "tags/v2.6.1", "false", "should_release=true\ntag=v2.6.1\nversion=2.6.1"),
        ("push", "tags/v2.7.0", "false", "should_release=true\ntag=v2.7.0\nversion=2.7.0"),
        ("push", "tags/v2.7.0-rc1", "false", "should_release=false"),
        ("push", "tags/v02.6.1", "false", "should_release=false"),
        ("push", "tags/v2.6.1", "true", "should_release=false"),
        ("push", "heads/main", "false", "should_release=false"),
    ],
)
def test_release_workflow_gate_step(event, ref, deleted, expected):
    gate = next(s for s in WORKFLOW["jobs"]["verify"]["steps"] if s.get("id") == "gate")
    res = subprocess.run(
        ["bash", "-c", gate["run"]],
        env={
            "GITHUB_EVENT_NAME": event,
            "GITHUB_REF": f"refs/{ref}",
            "GITHUB_OUTPUT": "/dev/stdout",
            "DELETED": deleted,
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.stdout.strip() == expected


def test_update_checker_states_caching_and_sanitization():
    calls: list[str] = []

    def _fetcher_new(url: str, _timeout: float, ua: str) -> dict:
        calls.append(url)
        assert url == f"https://api.github.com/repos/{GITHUB_SLUG}/releases/latest"
        assert ua.startswith("RonC-Profile/")
        return {
            "tag_name": "v2.7.0",
            "html_url": "https://evil.example.com/phishing",
            "published_at": "2027-01-01T00:00:00Z",
            "body": "Release notes " * 200,
        }

    svc = UpdateCheckerService(current_version="2.6.1", enabled=True, fetcher=_fetcher_new)
    res1 = svc.check()
    assert res1["status"] == "update_available"
    assert res1["update_available"] is True
    assert res1["latest_version"] == "2.7.0"
    assert res1["release_url"] == RELEASES_PAGE_URL  # Untrusted URL sanitized!
    assert len(res1["notes"]) <= 1500
    assert len(calls) == 1

    # Cache hit skips network.
    res2 = svc.check(refresh=False)
    assert res2["latest_version"] == "2.7.0"
    assert len(calls) == 1

    # refresh=True bypasses cache.
    svc.check(refresh=True)
    assert len(calls) == 2

    # Same or older version reports up_to_date.
    same = UpdateCheckerService(
        current_version="2.7.0",
        enabled=True,
        fetcher=lambda *_: {
            "tag_name": "v2.7.0",
            "html_url": f"https://github.com/{GITHUB_SLUG}/releases/tag/v2.7.0",
        },
    ).check()
    assert same["status"] == "up_to_date" and same["update_available"] is False
    assert same["release_url"] == f"https://github.com/{GITHUB_SLUG}/releases/tag/v2.7.0"

    older = UpdateCheckerService(
        current_version="2.7.0",
        enabled=True,
        fetcher=lambda *_: {"tag_name": "v2.6.0"},
    ).check()
    assert older["status"] == "up_to_date" and older["update_available"] is False

    # Disabled makes zero network calls.
    never_called = []
    dis = UpdateCheckerService(
        current_version="2.6.1",
        enabled=False,
        fetcher=lambda *_: never_called.append(1) or {},
    ).check()
    assert dis["status"] == "disabled" and never_called == []

    # Prerelease & offline errors handled gracefully.
    pre = UpdateCheckerService(
        current_version="2.6.1",
        enabled=True,
        fetcher=lambda *_: {"tag_name": "v2.8.0-rc1", "prerelease": True},
    ).check()
    assert pre["status"] == "offline" and pre["update_available"] is False

    def _boom(*_):
        raise urllib.error.URLError("offline")

    off = UpdateCheckerService(current_version="2.6.1", enabled=True, fetcher=_boom).check()
    assert off["status"] == "offline" and "URLError" in (off["error"] or "")


def test_updates_api_endpoint_is_no_store_and_info_stays_offline():
    checker = UpdateCheckerService(
        current_version="2.6.1",
        enabled=True,
        fetcher=lambda *_: {
            "tag_name": "v2.7.0",
            "html_url": f"https://github.com/{GITHUB_SLUG}/releases/tag/v2.7.0",
            "body": "Highlights",
        },
    )
    app = create_app(SimpleNamespace(update_checker=checker))
    client = TestClient(app, base_url="http://127.0.0.1")

    # /api/v1/info stays instant & offline (does not trigger checker).
    info = client.get("/api/v1/info")
    assert info.status_code == 200
    assert info.json()["version"] == APP_VERSION
    assert checker.cached_status()["status"] == "unchecked"

    upd = client.get("/api/v1/updates")
    assert upd.status_code == 200
    assert "no-store" in upd.headers.get("cache-control", "").lower()
    assert upd.json()["update_available"] is True
    assert upd.json()["latest_version"] == "2.7.0"
