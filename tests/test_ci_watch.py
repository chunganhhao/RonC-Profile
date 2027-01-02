"""Unit tests for scripts/ci_watch.sh using mocked gh and sleep executables."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci_watch.sh"
SHA_A = "a" * 40
SHA_B = "b" * 40

_SKIP_POSIX = pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None,
    reason="scripts/ci_watch.sh runs under POSIX bash",
)


def _all_runs(status: str = "completed", conclusion: str = "success") -> list[dict]:
    return [
        {"databaseId": 101, "workflowName": "CI", "status": status, "conclusion": conclusion},
        {
            "databaseId": 102,
            "workflowName": "Docker image",
            "status": status,
            "conclusion": conclusion,
        },
        {"databaseId": 103, "workflowName": "Web E2E", "status": status, "conclusion": conclusion},
    ]


def _run_watcher(
    tmp_path: Path,
    scenario: dict,
    args: list[str],
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({**scenario, "calls": []}), encoding="utf-8")

    fake_gh = bin_dir / "gh"
    fake_gh.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

state_path = Path(os.environ["MOCK_GH_STATE"])
state = json.loads(state_path.read_text(encoding="utf-8"))
args = sys.argv[1:]
state["calls"].append(args)

def next_item(key, default):
    items = state.get(key)
    if not isinstance(items, list):
        return items if items is not None else default
    if not items:
        return default
    if len(items) == 1:
        return items[0]
    return items.pop(0)

rc = 0
if args[:2] == ["pr", "view"]:
    print(next_item("heads", ""))
elif args[:2] == ["run", "list"]:
    print(json.dumps(next_item("runs", [])))
elif args[:2] == ["pr", "checks"]:
    item = next_item("checks", {"rc": 0, "out": "All checks were successful"})
    print(item.get("out", ""))
    rc = int(item.get("rc", 0))
elif args[:2] == ["run", "view"]:
    print(state.get("failed_log", "boom log line"))
else:
    print(f"unexpected gh call: {args}", file=sys.stderr)
    rc = 99

state_path.write_text(json.dumps(state), encoding="utf-8")
sys.exit(rc)
""",
        encoding="utf-8",
    )
    fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IXUSR)

    fake_sleep = bin_dir / "sleep"
    fake_sleep.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_sleep.chmod(fake_sleep.stat().st_mode | stat.S_IXUSR)

    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "MOCK_GH_STATE": str(state_file),
        "CI_WATCH_POLL_INTERVAL": "1",
        "CI_WATCH_REGISTER_INTERVAL": "1",
        "CI_WATCH_REGISTER_TIMEOUT": "2",
        "CI_WATCH_TIMEOUT": "3",
        **(extra_env or {}),
    }
    proc = subprocess.run(
        ["bash", str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return proc, json.loads(state_file.read_text(encoding="utf-8"))


@_SKIP_POSIX
def test_ci_watch_succeeds_when_all_workflows_and_checks_pass(tmp_path: Path):
    proc, _ = _run_watcher(
        tmp_path,
        {
            "heads": [SHA_A],
            "runs": [_all_runs()],
            "checks": [{"rc": 0, "out": "All checks were successful"}],
        },
        ["144", SHA_A],
    )
    assert proc.returncode == 0, proc.stderr
    assert "- CI (run 101): success" in proc.stdout
    assert "All checks were successful" in proc.stdout


@_SKIP_POSIX
def test_ci_watch_rejects_short_or_invalid_sha(tmp_path: Path):
    proc, state = _run_watcher(tmp_path, {"heads": [SHA_A]}, ["144", "1e0e02fe"])
    assert proc.returncode == 2
    assert "full 40-char" in proc.stderr
    assert state["calls"] == []


@_SKIP_POSIX
def test_ci_watch_fails_on_stale_expected_sha_before_polling(tmp_path: Path):
    proc, state = _run_watcher(tmp_path, {"heads": [SHA_B]}, ["144", SHA_A])
    assert proc.returncode == 1
    assert "head SHA mismatch" in proc.stderr
    assert all(c[:2] != ["run", "list"] for c in state["calls"])


@_SKIP_POSIX
def test_ci_watch_fails_when_expected_workflows_missing(tmp_path: Path):
    partial = [
        {"databaseId": 101, "workflowName": "CI", "status": "completed", "conclusion": "success"}
    ]
    proc, _ = _run_watcher(
        tmp_path,
        {"heads": [SHA_A], "runs": [partial]},
        ["144", SHA_A],
    )
    assert proc.returncode == 1
    assert "Docker image" in proc.stderr
    assert "Web E2E" in proc.stderr


@_SKIP_POSIX
def test_ci_watch_waits_on_pending_pr_checks_and_propagates_failure(tmp_path: Path):
    proc_ok, _ = _run_watcher(
        tmp_path,
        {
            "heads": [SHA_A],
            "runs": [_all_runs()],
            "checks": [
                {"rc": 8, "out": "Some checks are still pending"},
                {"rc": 0, "out": "All checks were successful"},
            ],
        },
        ["144", SHA_A],
    )
    assert proc_ok.returncode == 0, proc_ok.stderr

    proc_fail, _ = _run_watcher(
        tmp_path,
        {
            "heads": [SHA_A],
            "runs": [_all_runs()],
            "checks": [{"rc": 1, "out": "X CI/lint failed"}],
        },
        ["144", SHA_A],
    )
    assert proc_fail.returncode == 1
    assert "X CI/lint failed" in proc_fail.stdout

    proc_pending_timeout, _ = _run_watcher(
        tmp_path,
        {
            "heads": [SHA_A],
            "runs": [_all_runs()],
            "checks": [{"rc": 8, "out": "Still pending check"}],
        },
        ["144", SHA_A],
    )
    assert proc_pending_timeout.returncode == 1
    assert "Timed out" in proc_pending_timeout.stderr
    assert "Still pending check" in proc_pending_timeout.stderr


@_SKIP_POSIX
def test_ci_watch_prints_failed_run_log_tail_and_fails(tmp_path: Path):
    runs = _all_runs()
    runs[0]["conclusion"] = "failure"
    proc, _ = _run_watcher(
        tmp_path,
        {
            "heads": [SHA_A],
            "runs": [runs],
            "checks": [{"rc": 1, "out": "CI failed"}],
            "failed_log": "pytest assertion failure detail",
        },
        ["144", SHA_A],
    )
    assert proc.returncode == 1
    assert "Failed log tail (run 101)" in proc.stderr
    assert "pytest assertion failure detail" in proc.stderr


@_SKIP_POSIX
def test_ci_watch_fails_when_head_moves_mid_or_post_poll(tmp_path: Path):
    proc_mid, _ = _run_watcher(
        tmp_path,
        {
            "heads": [SHA_A, SHA_A, SHA_B],
            "runs": [_all_runs()],
            "checks": [{"rc": 0, "out": "All checks were successful"}],
        },
        ["144", SHA_A],
    )
    assert proc_mid.returncode == 1
    assert "head SHA mismatch" in proc_mid.stderr

    proc_post, _ = _run_watcher(
        tmp_path,
        {
            "heads": [SHA_A, SHA_A, SHA_A, SHA_B],
            "runs": [_all_runs()],
            "checks": [{"rc": 0, "out": "All checks were successful"}],
        },
        ["144", SHA_A],
    )
    assert proc_post.returncode == 1
    assert "head SHA mismatch" in proc_post.stderr


@_SKIP_POSIX
def test_ci_watch_times_out_on_queued_run(tmp_path: Path):
    proc, _ = _run_watcher(
        tmp_path,
        {
            "heads": [SHA_A],
            "runs": [_all_runs(status="queued", conclusion=None)],
            "checks": [{"rc": 8, "out": "Checks queued"}],
        },
        ["144", SHA_A],
        extra_env={"CI_WATCH_TIMEOUT": "2"},
    )
    assert proc.returncode == 1
    assert "Timed out after 2s" in proc.stderr
    assert "CI (run 101): queued" in proc.stderr
