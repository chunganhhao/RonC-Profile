"""Unit and workflow policy tests for release automation and read-only update checks."""

from __future__ import annotations

import os
import re
import runpy
import shutil
import stat
import subprocess
import threading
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
from src.services.updates import UpdateCheckerService, _GitHubApiRedirectHandler

ROOT = Path(__file__).resolve().parents[1]
RELEASE_NOTES = runpy.run_path(str(ROOT / "scripts" / "release_notes.py"))
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
COMPOSE = yaml.safe_load((ROOT / "docker-compose.example.yml").read_text(encoding="utf-8"))
NEEDS_BASH = pytest.mark.skipif(
    os.name == "nt" or not shutil.which("bash"), reason="GitHub Actions Linux shell"
)


def _bump_patch(version: str, delta: int = 1) -> str:
    parsed = parse_semver(version)
    assert parsed is not None
    return f"{parsed[0]}.{parsed[1]}.{parsed[2] + delta}"


def test_single_version_source_parity(tmp_path):
    assert RELEASE_NOTES["read_pyproject_version"](ROOT / "pyproject.toml") == APP_VERSION
    assert API_VERSION == APP_VERSION
    assert STRINGS["en"]["footer_version"] == f"Version: v{APP_VERSION}"
    assert STRINGS["vi"]["footer_version"] == f"Phiên bản: v{APP_VERSION}"
    assert _app_version(ROOT) == APP_VERSION
    assert _app_version(tmp_path) == APP_VERSION


def test_read_pyproject_version_ignores_preceding_tool_table(tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[tool.demo]\nversion = "9.9.9"\n\n[project]\nname = "ronc"\nversion = "2.6.1"\n',
        encoding="utf-8",
    )
    assert RELEASE_NOTES["read_pyproject_version"](pyproject) == "2.6.1"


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


@pytest.mark.parametrize("tag", [f"v{APP_VERSION}", "v2.6.0", "v2.5.0"])
def test_release_notes_extracts_real_bilingual_changelogs(tag):
    md = RELEASE_NOTES["build_release_notes"](ROOT, tag, verify_version=(tag == f"v{APP_VERSION}"))
    version = tag[1:]
    assert f"## English — RonC Profile {tag}" in md
    assert f"## Tiếng Việt — RonC Profile {tag}" in md
    assert f"docker pull ghcr.io/chunganhhao/ronc-profile:{version}" in md
    assert "git pull && pip install -r requirements.txt" in md
    assert "git pull && docker compose build && docker compose up -d --pull never --wait" in md
    assert f"image: ghcr.io/chunganhhao/ronc-profile:{version}" in md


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

    create_step = next(s for s in publish["steps"] if s.get("name") == "Create GitHub Release")
    assert create_step["env"]["GH_REPO"] == "${{ github.repository }}"
    assert "VERSION" not in create_step["env"]
    assert '--repo "$GITHUB_REPOSITORY"' in create_step["run"]
    assert (
        COMPOSE["services"]["ronc-profile"]["environment"]["RONCPROFILE_UPDATE_CHECK"]
        == "${RONCPROFILE_UPDATE_CHECK:-${FOXPROFILE_UPDATE_CHECK:-true}}"
    )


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


@NEEDS_BASH
@pytest.mark.parametrize(
    "scenario,tip_sha,view_rc,view_err,expect_rc,expect_create",
    [
        ("existing", "a" * 40, 0, "", 0, False),
        ("missing", "a" * 40, 1, "release not found", 0, True),
        ("lookup_error", "a" * 40, 1, "HTTP 502 Bad Gateway", 1, False),
        ("stale_tag", "b" * 40, 1, "release not found", 0, False),
    ],
)
def test_release_workflow_publish_shell_outside_git(
    tmp_path: Path, scenario, tip_sha, view_rc, view_err, expect_rc, expect_create
):
    create_step = next(
        s
        for s in WORKFLOW["jobs"]["publish-release"]["steps"]
        if s.get("name") == "Create GitHub Release"
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    calls_log = tmp_path / "gh_calls.log"
    fake_gh = fake_bin / "gh"
    fake_gh.write_text(
        f"""#!/usr/bin/env bash
echo "$@" >> "{calls_log}"
if [[ "$1" == "api" ]]; then
  echo "{tip_sha}"
  exit 0
fi
if [[ "$1" == "release" && "$2" == "view" ]]; then
  [[ "$*" == *"--repo chunganhhao/RonC-Profile"* ]] || {{ echo "missing --repo" >&2; exit 2; }}
  [[ -n "{view_err}" ]] && echo "{view_err}" >&2
  exit {view_rc}
fi
if [[ "$1" == "release" && "$2" == "create" ]]; then
  [[ "$*" == *"--repo chunganhhao/RonC-Profile"* ]] || {{ echo "missing --repo" >&2; exit 2; }}
  [[ "$*" == *"--verify-tag"* ]] || {{ echo "missing --verify-tag" >&2; exit 2; }}
  exit 0
fi
exit 99
""",
        encoding="utf-8",
    )
    fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IXUSR)
    runner_temp = tmp_path / "runner_temp"
    (runner_temp / "notes").mkdir(parents=True)
    (runner_temp / "notes" / "release-notes.md").write_text("notes\n", encoding="utf-8")

    # Run strictly outside any git repo.
    res = subprocess.run(
        ["bash", "-c", create_step["run"]],
        cwd=str(tmp_path),
        env={
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "chunganhhao/RonC-Profile",
            "GH_REPO": "chunganhhao/RonC-Profile",
            "GITHUB_REF": f"refs/tags/v{APP_VERSION}",
            "GITHUB_SHA": "a" * 40,
            "RUNNER_TEMP": str(runner_temp),
            "TAG": f"v{APP_VERSION}",
        },
        capture_output=True,
        text=True,
    )
    assert res.returncode == expect_rc, f"{scenario}: stdout={res.stdout} stderr={res.stderr}"
    log = calls_log.read_text(encoding="utf-8") if calls_log.exists() else ""
    assert ("release create" in log) is expect_create, f"{scenario}: {log}"


def test_update_checker_states_caching_and_sanitization():
    next_ver = _bump_patch(APP_VERSION)
    calls: list[str] = []

    def _fetcher_new(url: str, _timeout: float, ua: str) -> dict:
        calls.append(url)
        assert url == f"https://api.github.com/repos/{GITHUB_SLUG}/releases/latest"
        assert ua.startswith("RonC-Profile/")
        return {
            "tag_name": f"v{next_ver}",
            "html_url": "https://evil.example.com/phishing",
            "published_at": "2027-01-01T00:00:00Z",
            "body": "Release notes " * 200,
        }

    svc = UpdateCheckerService(current_version=APP_VERSION, enabled=True, fetcher=_fetcher_new)
    res1 = svc.check()
    assert res1["status"] == "update_available"
    assert res1["update_available"] is True
    assert res1["latest_version"] == next_ver
    # Canonical URL derived from validated tag, never from untrusted html_url.
    assert res1["release_url"] == f"{RELEASES_PAGE_URL}/tag/v{next_ver}"
    assert len(res1["notes"]) <= 1500
    assert len(calls) == 1

    # Nested dict mutation must not poison subsequent cache hits.
    res1["upgrade_commands"]["git"] = "MUTATED"
    res2 = svc.check(refresh=False)
    assert res2["latest_version"] == next_ver
    assert res2["upgrade_commands"]["git"] == "git pull && pip install -r requirements.txt"
    assert len(calls) == 1

    # refresh=True bypasses cache.
    svc.check(refresh=True)
    assert len(calls) == 2

    # Same or older version reports up_to_date.
    same = UpdateCheckerService(
        current_version=next_ver,
        enabled=True,
        fetcher=lambda *_: {
            "tag_name": f"v{next_ver}",
            "html_url": f"https://github.com/{GITHUB_SLUG}/releases/tag/v{next_ver}",
        },
    ).check()
    assert same["status"] == "up_to_date" and same["update_available"] is False
    assert same["release_url"] == f"https://github.com/{GITHUB_SLUG}/releases/tag/v{next_ver}"

    older = UpdateCheckerService(
        current_version=next_ver,
        enabled=True,
        fetcher=lambda *_: {"tag_name": f"v{APP_VERSION}"},
    ).check()
    assert older["status"] == "up_to_date" and older["update_available"] is False

    # Disabled makes zero network calls for BOTH refresh=False and refresh=True.
    never_called = []
    disabled_svc = UpdateCheckerService(
        current_version=APP_VERSION,
        enabled=False,
        fetcher=lambda *_: never_called.append(1) or {},
    )
    assert disabled_svc.check(refresh=False)["status"] == "disabled"
    assert disabled_svc.check(refresh=True)["status"] == "disabled"
    assert never_called == []

    # Prerelease & offline errors handled gracefully.
    pre = UpdateCheckerService(
        current_version=APP_VERSION,
        enabled=True,
        fetcher=lambda *_: {"tag_name": f"v{_bump_patch(APP_VERSION, 2)}-rc1", "prerelease": True},
    ).check()
    assert pre["status"] == "offline" and pre["update_available"] is False

    def _boom(*_):
        raise urllib.error.URLError("offline")

    off = UpdateCheckerService(current_version=APP_VERSION, enabled=True, fetcher=_boom).check()
    assert off["status"] == "offline" and "URLError" in (off["error"] or "")


def test_update_checker_redirect_guard():
    handler = _GitHubApiRedirectHandler()
    with pytest.raises(ValueError, match="Blocked redirect"):
        handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example.com/x")


def test_update_checker_single_flight_and_generation_ordering():
    next_ver = _bump_patch(APP_VERSION)
    started = threading.Event()
    release_cold = threading.Event()
    calls = 0
    calls_lock = threading.Lock()

    def _fetcher(*_args) -> dict:
        nonlocal calls
        with calls_lock:
            calls += 1
            n = calls
        if n == 1:
            started.set()
            release_cold.wait(timeout=5)
            raise urllib.error.URLError("stale cold failure")
        return {"tag_name": f"v{next_ver}", "body": "Fresh"}

    svc = UpdateCheckerService(current_version=APP_VERSION, enabled=True, fetcher=_fetcher)
    out: dict[str, dict] = {}

    t1 = threading.Thread(target=lambda: out.__setitem__("cold1", svc.check(refresh=False)))
    t2 = threading.Thread(target=lambda: out.__setitem__("cold2", svc.check(refresh=False)))
    t1.start()
    assert started.wait(timeout=5)
    t2.start()
    # Give t2 a brief moment to join the in-flight event (should not trigger a 2nd cold call).
    out["forced"] = svc.check(refresh=True)
    release_cold.set()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert calls == 2
    assert out["forced"]["status"] == "update_available"
    assert out["cold1"]["status"] == "update_available"
    assert out["cold2"]["status"] == "update_available"
    assert svc.cached_status()["status"] == "update_available"


def test_updates_api_endpoint_is_no_store_and_info_stays_offline():
    next_ver = _bump_patch(APP_VERSION)
    checker = UpdateCheckerService(
        current_version=APP_VERSION,
        enabled=True,
        fetcher=lambda *_: {
            "tag_name": f"v{next_ver}",
            "html_url": f"https://github.com/{GITHUB_SLUG}/releases/tag/v{next_ver}",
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
    assert upd.json()["latest_version"] == next_ver

    # Disabled endpoint blocks refresh=true as well.
    off_calls: list[int] = []
    off_checker = UpdateCheckerService(
        current_version=APP_VERSION,
        enabled=False,
        fetcher=lambda *_: off_calls.append(1) or {},
    )
    off_client = TestClient(
        create_app(SimpleNamespace(update_checker=off_checker)), base_url="http://127.0.0.1"
    )
    for refresh_val in ("false", "true"):
        resp = off_client.get(f"/api/v1/updates?refresh={refresh_val}")
        assert resp.status_code == 200
        assert resp.json()["status"] == "disabled"
    assert off_calls == []
