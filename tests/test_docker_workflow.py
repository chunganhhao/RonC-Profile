"""Dry-run the actual GHCR workflow policy and promotion scripts without Docker or credentials."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/docker-publish.yml"
WF = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
SMOKE = WF["jobs"]["build-and-smoke"]
PUBLISH = WF["jobs"]["publish"]
NEEDS_BASH = pytest.mark.skipif(
    os.name == "nt" or not shutil.which("bash"), reason="GitHub Actions Linux shell"
)


def test_build_once_and_only_publish_the_smoked_artifact():
    events = WF.get("on", WF.get(True))
    assert events["pull_request"] is None and events["workflow_dispatch"] is None
    assert events["push"] == {"branches": ["main"], "tags": ["v*"]}
    assert WF["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    assert SMOKE["permissions"] == {"contents": "read"}
    assert PUBLISH["permissions"] == {"contents": "read", "packages": "write"}
    assert "${{ github.ref }}" in WF["concurrency"]["group"]
    assert PUBLISH["steps"][-1]["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert PUBLISH["needs"] == "build-and-smoke"
    assert "github.event_name == 'push'" in PUBLISH["if"]
    assert "needs.build-and-smoke.outputs.tags != ''" in PUBLISH["if"]
    assert "needs.build-and-smoke.outputs.artifact != ''" in PUBLISH["if"]
    for step in SMOKE["steps"] + PUBLISH["steps"]:
        if "uses" in step:
            assert re.fullmatch(r"[\w/-]+@[0-9a-f]{40}", step["uses"])

    builds = [
        s for s in SMOKE["steps"] if s.get("uses", "").startswith("docker/build-push-action@")
    ]
    assert len(builds) == 1
    assert builds[0]["with"]["load"] and not builds[0]["with"]["push"]
    assert SMOKE["steps"][-1]["if"] == "steps.release.outputs.tags != ''"
    assert SMOKE["steps"][-1]["with"]["path"] == "${{ runner.temp }}/ronc.tar"
    assert [s["uses"].split("@")[0] for s in PUBLISH["steps"] if "uses" in s] == [
        "actions/download-artifact",
        "docker/login-action",
    ]
    assert (
        PUBLISH["steps"][0]["with"]["artifact-ids"]
        == "${{ needs.build-and-smoke.outputs.artifact }}"
    )


@NEEDS_BASH
@pytest.mark.parametrize(
    "event,ref,deleted,tags",
    [
        ("push", "heads/main", "false", "tags=main latest"),
        ("push", "tags/v2.6.2", "false", "tags=2.6.2"),
        ("push", "tags/v2.6.1", "false", "tags=2.6.1"),
        ("push", "tags/v0.10.0", "false", "tags=0.10.0"),
        ("push", "tags/v2.6.1-rc1", "false", ""),
        ("push", "tags/v2.6.1+build", "false", ""),
        ("push", "tags/v02.6.1", "false", ""),
        ("push", "tags/vtest", "false", ""),
        ("push", "tags/v2.6.1", "true", ""),
        ("push", "heads/latest", "false", ""),
        ("workflow_dispatch", "heads/main", "", ""),
        ("workflow_dispatch", "heads/latest", "", ""),
        ("workflow_dispatch", "heads/2.6.1", "", ""),
        ("pull_request", "pull/114/merge", "", ""),
    ],
)
def test_release_tags(event, ref, deleted, tags):
    release = next(s for s in SMOKE["steps"] if s.get("id") == "release")
    result = subprocess.run(
        ["bash", "-c", release["run"]],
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
    assert result.stdout.strip() == tags


@NEEDS_BASH
@pytest.mark.parametrize("restored", ["original", "wrong"])
def test_read_only_reload_after_smoke_before_upload(restored):
    step = SMOKE["steps"][-2]
    assert "SMOKE_TEST_PASSED" in SMOKE["steps"][-3]["run"]
    assert step["id"] == "reload" and "if" not in step
    assert step["env"]["EXPECTED_ID"] == "${{ steps.save.outputs.image_id }}"
    stub = """
    docker() {
      case "$*" in
        'image rm ronc-profile:smoke') echo remove ;;
        'load -i /temp/ronc.tar') echo load ;;
        'image inspect --format {{.Id}} ronc-profile:smoke') echo "$RESTORED" ;;
        *) return 1 ;;
      esac
    }
    """
    result = subprocess.run(
        ["bash", "-c", stub + step["run"]],
        env={"RUNNER_TEMP": "/temp", "EXPECTED_ID": "original", "RESTORED": restored},
        capture_output=True,
        text=True,
    )
    assert result.stdout.splitlines()[:2] == ["remove", "load"]
    assert (result.returncode == 0) == (restored == "original")


@NEEDS_BASH
@pytest.mark.skipif(not shutil.which("jq"), reason="Registry inspection uses jq on Ubuntu CI")
@pytest.mark.parametrize(
    "tip,matches,ok,pushed",
    [
        ("b" * 40, True, True, ["main", "latest"]),  # retry of the current main
        ("b" * 40, False, False, ["main"]),
        ("c" * 40, True, True, []),  # newer main already published
        ("error", True, False, []),
        ("", True, False, []),
        ("invalid", True, False, []),
    ],
)
def test_verify_ref_and_registry_config_before_next_tag(tip, matches, ok, pushed):
    stub = """
    gh() {
      [[ "$1 $2" == "api repos/Example/Test/commits/refs/heads/main" ]] || return 1
      [[ "$TIP" != error ]] || return 1
      echo "$TIP"
    }
    docker() {
      case "$1" in
        tag) test "$2" = ronc-profile:smoke ;;
        push) echo "$4" ;;
        buildx) printf '{"config":{"digest":"%s"}}' "$REMOTE" ;;
        *) return 1 ;;
      esac
    }
    """
    digest = "sha256:" + "a" * 64
    result = subprocess.run(
        ["bash", "-c", stub + PUBLISH["steps"][-1]["run"]],
        env={
            "PATH": os.environ["PATH"],
            "RELEASE_TAGS": "main latest",
            "GITHUB_REPOSITORY": "Example/Test",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_SHA": "b" * 40,
            "TIP": tip,
            "EXPECTED_CONFIG": digest,
            "REMOTE": digest if matches else "sha256:" + "b" * 64,
        },
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == ok, result.stderr
    lines = result.stdout.splitlines()
    if ok and not pushed:
        assert len(lines) == 1 and lines[0].startswith("Skipping stale promotion:")
    else:
        assert lines == [f"ghcr.io/example/test:{tag}" for tag in pushed]
