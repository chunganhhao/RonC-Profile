"""Unit tests for scripts/ci_watch.sh using mocked gh and sleep executables."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci_watch.sh"
SHA_A = "a" * 40
SHA_B = "b" * 40

EXPECTED_CHECKS = (
    ("CI", "lint", 101, 1001),
    ("CI", "test (ubuntu-latest, 3.12)", 101, 1002),
    ("CI", "test (macos-latest, 3.12)", 101, 1003),
    ("CI", "test (windows-latest, 3.12)", 101, 1004),
    ("Docker image", "build-and-smoke", 102, 2001),
    ("Web E2E", "web-e2e", 103, 3001),
)

_SKIP_POSIX = pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None,
    reason="scripts/ci_watch.sh runs under POSIX bash",
)


def _check_entry(
    workflow: str,
    name: str,
    bucket: str = "pass",
    state: str = "SUCCESS",
    event: str = "pull_request",
    run_id: int = 101,
    job_id: int = 1001,
    started_at: str = "2027-01-02T09:11:01Z",
    completed_at: str = "2027-01-02T09:12:01Z",
) -> dict:
    return {
        "workflow": workflow,
        "name": name,
        "bucket": bucket,
        "state": state,
        "event": event,
        "link": f"https://github.com/chunganhhao/RonC-Profile/actions/runs/{run_id}/job/{job_id}",
        "startedAt": started_at,
        "completedAt": completed_at,
    }


def _all_checks(
    bucket: str = "pass",
    state: str = "SUCCESS",
    include_skipped_publish: bool = True,
) -> list[dict]:
    items = [
        _check_entry(wf, name, bucket=bucket, state=state, run_id=rid, job_id=jid)
        for wf, name, rid, jid in EXPECTED_CHECKS
    ]
    if include_skipped_publish:
        items.append(
            _check_entry(
                "Docker image",
                "publish",
                bucket="skipping",
                state="SKIPPED",
                run_id=102,
                job_id=2002,
            )
        )
    return items


def _run_watcher(
    tmp_path: Path,
    scenario: dict,
    args: list[str],
    extra_env: dict[str, str] | None = None,
    subprocess_timeout: float = 10.0,
) -> tuple[subprocess.CompletedProcess[str], dict]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({**scenario, "calls": [], "sleeps": []}), encoding="utf-8")

    fake_gh = bin_dir / "gh"
    fake_gh.write_text(
        """#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path

state_path = Path(os.environ["MOCK_GH_STATE"])
state = json.loads(state_path.read_text(encoding="utf-8"))
args = sys.argv[1:]
state["calls"].append(args)
state_path.write_text(json.dumps(state), encoding="utf-8")

gh_sleep = float(state.get("gh_sleep", 0) or 0)
if gh_sleep > 0:
    time.sleep(gh_sleep)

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
elif args[:2] == ["pr", "checks"]:
    item = next_item("checks", {"rc": 0, "json": []})
    if "json" in item:
        print(json.dumps(item["json"]))
    else:
        print(item.get("out", ""))
    if item.get("err"):
        print(item["err"], file=sys.stderr)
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
    fake_sleep.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

state_path = Path(os.environ["MOCK_GH_STATE"])
state = json.loads(state_path.read_text(encoding="utf-8"))
state["sleeps"].append(float(sys.argv[1]) if len(sys.argv) > 1 else 0.0)
state_path.write_text(json.dumps(state), encoding="utf-8")
""",
        encoding="utf-8",
    )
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
        timeout=subprocess_timeout,
    )
    return proc, json.loads(state_file.read_text(encoding="utf-8"))


@_SKIP_POSIX
def test_ci_watch_succeeds_when_all_expected_checks_pass_and_publish_skipped(tmp_path: Path):
    proc, _ = _run_watcher(
        tmp_path,
        {"heads": [SHA_A], "checks": [{"json": _all_checks()}]},
        ["144", SHA_A],
    )
    assert proc.returncode == 0, proc.stderr
    assert "- CI/lint: SUCCESS" in proc.stdout
    assert "- Docker image/publish: SKIPPED" in proc.stdout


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
    assert all(c[:2] != ["pr", "checks"] for c in state["calls"])


@_SKIP_POSIX
def test_ci_watch_rejects_incomplete_or_non_pr_checks(tmp_path: Path):
    missing_smoke = [c for c in _all_checks() if c["name"] != "build-and-smoke"]
    proc_5, _ = _run_watcher(
        tmp_path,
        {"heads": [SHA_A], "checks": [{"json": missing_smoke}]},
        ["144", SHA_A],
    )
    assert proc_5.returncode == 1
    assert "Docker image/build-and-smoke" in proc_5.stderr

    lint_only = [_check_entry("CI", "lint")]
    proc_1, _ = _run_watcher(
        tmp_path,
        {"heads": [SHA_A], "checks": [{"json": lint_only}]},
        ["144", SHA_A],
    )
    assert proc_1.returncode == 1
    assert "Web E2E/web-e2e" in proc_1.stderr

    # Manual workflow_dispatch Docker run must not satisfy PR check coverage.
    with_dispatch = [
        *missing_smoke,
        _check_entry(
            "Docker image",
            "build-and-smoke",
            event="workflow_dispatch",
            run_id=999,
            job_id=9999,
        ),
    ]
    proc_dispatch, _ = _run_watcher(
        tmp_path,
        {"heads": [SHA_A], "checks": [{"json": with_dispatch}]},
        ["144", SHA_A],
    )
    assert proc_dispatch.returncode == 1
    assert "Docker image/build-and-smoke" in proc_dispatch.stderr


@_SKIP_POSIX
def test_ci_watch_fails_when_expected_check_is_skipped(tmp_path: Path):
    checks = _all_checks()
    for item in checks:
        if item["name"] == "build-and-smoke":
            item["bucket"] = "skipping"
            item["state"] = "SKIPPED"
    proc, _ = _run_watcher(
        tmp_path,
        {"heads": [SHA_A], "checks": [{"json": checks}]},
        ["144", SHA_A],
    )
    assert proc.returncode == 1
    assert "Docker image/build-and-smoke: SKIPPED" in proc.stderr


@_SKIP_POSIX
def test_ci_watch_ignores_superseded_cancelled_run_when_newer_run_passed(tmp_path: Path):
    checks = [
        _check_entry(
            "CI",
            "lint",
            bucket="cancel",
            state="CANCELLED",
            run_id=90,
            job_id=900,
            started_at="2027-01-02T09:00:00Z",
            completed_at="2027-01-02T09:00:10Z",
        ),
        *_all_checks(),
    ]
    proc, _ = _run_watcher(
        tmp_path,
        {"heads": [SHA_A], "checks": [{"json": checks}]},
        ["144", SHA_A],
    )
    assert proc.returncode == 0, proc.stderr
    assert "- CI/lint: SUCCESS" in proc.stdout


@_SKIP_POSIX
def test_ci_watch_waits_on_pending_and_reports_failures_with_log_tail(tmp_path: Path):
    pending = _all_checks(bucket="pending", state="IN_PROGRESS")
    proc_ok, _ = _run_watcher(
        tmp_path,
        {"heads": [SHA_A], "checks": [{"json": pending}, {"json": _all_checks()}]},
        ["144", SHA_A],
    )
    assert proc_ok.returncode == 0, proc_ok.stderr

    failed = _all_checks()
    failed[0]["bucket"] = "fail"
    failed[0]["state"] = "FAILURE"
    proc_fail, _ = _run_watcher(
        tmp_path,
        {
            "heads": [SHA_A],
            "checks": [{"json": failed}],
            "failed_log": "pytest assertion failure detail",
        },
        ["144", SHA_A],
    )
    assert proc_fail.returncode == 1
    assert "Failed log tail (run 101)" in proc_fail.stderr
    assert "pytest assertion failure detail" in proc_fail.stderr

    extra_fail = [
        *_all_checks(),
        _check_entry("Extra", "audit", bucket="fail", state="FAILURE", run_id=205, job_id=2050),
    ]
    proc_extra, _ = _run_watcher(
        tmp_path,
        {"heads": [SHA_A], "checks": [{"json": extra_fail}], "failed_log": "extra audit boom"},
        ["144", SHA_A],
    )
    assert proc_extra.returncode == 1
    assert "Extra/audit: FAILURE" in proc_extra.stderr
    assert "Failed log tail (run 205)" in proc_extra.stderr


@_SKIP_POSIX
def test_ci_watch_fails_when_head_moves_mid_or_post_poll(tmp_path: Path):
    proc_mid, _ = _run_watcher(
        tmp_path,
        {"heads": [SHA_A, SHA_A, SHA_B], "checks": [{"json": _all_checks()}]},
        ["144", SHA_A],
    )
    assert proc_mid.returncode == 1
    assert "head SHA mismatch" in proc_mid.stderr

    proc_post, _ = _run_watcher(
        tmp_path,
        {"heads": [SHA_A, SHA_A, SHA_A, SHA_B], "checks": [{"json": _all_checks()}]},
        ["144", SHA_A],
    )
    assert proc_post.returncode == 1
    assert "head SHA mismatch" in proc_post.stderr


@_SKIP_POSIX
def test_ci_watch_normalizes_zero_padded_timeout_and_caps_sleeps(tmp_path: Path):
    queued = _all_checks(bucket="pending", state="QUEUED")
    proc_octal, state_octal = _run_watcher(
        tmp_path,
        {"heads": [SHA_A], "checks": [{"json": queued}]},
        ["144", SHA_A],
        extra_env={"CI_WATCH_TIMEOUT": "08", "CI_WATCH_POLL_INTERVAL": "4"},
    )
    assert proc_octal.returncode == 1
    assert "octal" not in proc_octal.stderr.lower()
    assert "Timed out after 8s" in proc_octal.stderr
    assert "CI/lint: QUEUED" in proc_octal.stderr
    assert sum(state_octal["sleeps"]) <= 8.0
    assert len(state_octal["sleeps"]) <= 3

    proc_cap, state_cap = _run_watcher(
        tmp_path,
        {"heads": [SHA_A], "checks": [{"json": queued}]},
        ["144", SHA_A],
        extra_env={"CI_WATCH_TIMEOUT": "1", "CI_WATCH_POLL_INTERVAL": "30"},
    )
    assert proc_cap.returncode == 1
    assert "Timed out after 1s" in proc_cap.stderr
    assert all(s <= 1.0 for s in state_cap["sleeps"])
    assert sum(state_cap["sleeps"]) <= 1.0


@_SKIP_POSIX
def test_ci_watch_times_out_hung_gh_cli_within_budget(tmp_path: Path):
    started = time.monotonic()
    proc, _ = _run_watcher(
        tmp_path,
        {"heads": [SHA_A], "checks": [{"json": _all_checks()}], "gh_sleep": 3.0},
        ["144", SHA_A],
        extra_env={"CI_WATCH_TIMEOUT": "1", "CI_WATCH_POLL_INTERVAL": "1"},
        subprocess_timeout=5.0,
    )
    elapsed = time.monotonic() - started
    assert proc.returncode == 1
    assert "Timed out after 1s" in proc.stderr
    assert elapsed < 3.0


@_SKIP_POSIX
def test_ci_watch_waits_when_newer_rerun_job_is_queued_with_unset_timestamps(tmp_path: Path):
    unset_rerun = [
        *_all_checks(),
        _check_entry(
            "CI",
            "lint",
            bucket="pending",
            state="QUEUED",
            run_id=101,
            job_id=1008,
            started_at="",
            completed_at="",
        ),
    ]
    proc_timeout, _ = _run_watcher(
        tmp_path,
        {"heads": [SHA_A], "checks": [{"rc": 8, "json": unset_rerun}]},
        ["144", SHA_A],
        extra_env={"CI_WATCH_TIMEOUT": "2"},
    )
    assert proc_timeout.returncode == 1
    assert "CI/lint: QUEUED" in proc_timeout.stderr

    zero_ts_rerun = [
        *_all_checks(),
        _check_entry(
            "CI",
            "lint",
            bucket="pending",
            state="QUEUED",
            run_id=101,
            job_id=1008,
            started_at="0001-01-01T00:00:00Z",
            completed_at="0001-01-01T00:00:00Z",
        ),
    ]
    settled_rerun = [
        *_all_checks(),
        _check_entry(
            "CI",
            "lint",
            bucket="pass",
            state="SUCCESS",
            run_id=101,
            job_id=1008,
            started_at="2027-01-02T09:13:00Z",
            completed_at="2027-01-02T09:13:10Z",
        ),
    ]
    proc_ok, _ = _run_watcher(
        tmp_path,
        {
            "heads": [SHA_A],
            "checks": [
                {"rc": 8, "json": zero_ts_rerun},
                {"rc": 0, "json": settled_rerun},
            ],
        },
        ["144", SHA_A],
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    assert "- CI/lint: SUCCESS" in proc_ok.stdout


@_SKIP_POSIX
def test_ci_watch_prefers_newer_run_failure_even_with_earlier_finish_in_either_order(
    tmp_path: Path,
):
    newer_fail = _check_entry(
        "CI",
        "lint",
        bucket="fail",
        state="FAILURE",
        run_id=110,
        job_id=1101,
        started_at="2027-01-02T09:11:01Z",
        completed_at="2027-01-02T09:11:15Z",
    )
    for name, checks in (
        ("old_first", [*_all_checks(), newer_fail]),
        ("new_first", [newer_fail, *_all_checks()]),
    ):
        case_dir = tmp_path / name
        case_dir.mkdir()
        proc, _ = _run_watcher(
            case_dir,
            {
                "heads": [SHA_A],
                "checks": [{"rc": 1, "json": checks}],
                "failed_log": "rerun 110 failure detail",
            },
            ["144", SHA_A],
        )
        assert proc.returncode == 1, name
        assert "CI/lint: FAILURE" in proc.stderr, name
        assert "Failed log tail (run 110)" in proc.stderr, name


@_SKIP_POSIX
def test_ci_watch_fails_closed_on_unorderable_conflicting_rows_and_pending_exit_code(
    tmp_path: Path,
):
    def _unlinked(state: str, bucket: str) -> dict:
        row = _check_entry("CI", "lint", bucket=bucket, state=state)
        row["link"] = ""
        return row

    base_no_lint = [c for c in _all_checks() if c["name"] != "lint"]

    dir_pend = tmp_path / "unlinked_pending"
    dir_pend.mkdir()
    proc_pend, _ = _run_watcher(
        dir_pend,
        {
            "heads": [SHA_A],
            "checks": [
                {
                    "rc": 8,
                    "json": [
                        *base_no_lint,
                        _unlinked("SUCCESS", "pass"),
                        _unlinked("QUEUED", "pending"),
                    ],
                }
            ],
        },
        ["144", SHA_A],
        extra_env={"CI_WATCH_TIMEOUT": "2"},
    )
    assert proc_pend.returncode == 1
    assert "CI/lint: QUEUED" in proc_pend.stderr

    dir_fail = tmp_path / "unlinked_fail"
    dir_fail.mkdir()
    proc_fail, _ = _run_watcher(
        dir_fail,
        {
            "heads": [SHA_A],
            "checks": [
                {
                    "rc": 1,
                    "json": [
                        *base_no_lint,
                        _unlinked("SUCCESS", "pass"),
                        _unlinked("FAILURE", "fail"),
                    ],
                }
            ],
        },
        ["144", SHA_A],
    )
    assert proc_fail.returncode == 1
    assert "CI/lint: FAILURE" in proc_fail.stderr

    dir_rc8 = tmp_path / "green_rows_rc8"
    dir_rc8.mkdir()
    proc_rc8, _ = _run_watcher(
        dir_rc8,
        {"heads": [SHA_A], "checks": [{"rc": 8, "json": _all_checks()}]},
        ["144", SHA_A],
        extra_env={"CI_WATCH_TIMEOUT": "2"},
    )
    assert proc_rc8.returncode == 1
    assert "Timed out after 2s" in proc_rc8.stderr
    assert "exit 8" in proc_rc8.stderr
