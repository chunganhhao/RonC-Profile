#!/usr/bin/env bash
set -euo pipefail
exec python3 - "$@" <<'PY'
"""Poll GitHub PR checks until all expected pull_request jobs pass or timeout elapses."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time

DEFAULT_REPO = "chunganhhao/RonC-Profile"
DEFAULT_EXPECTED_CHECKS = (
    "CI/lint|"
    "CI/test (ubuntu-latest, 3.12)|"
    "CI/test (macos-latest, 3.12)|"
    "CI/test (windows-latest, 3.12)|"
    "Docker image/build-and-smoke|"
    "Web E2E/web-e2e"
)
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
INT_RE = re.compile(r"^[0-9]+$")
RUN_LINK_RE = re.compile(r"/actions/runs/(\d+)(?:/job/(\d+))?")
PENDING_STATES = {"PENDING", "QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED", "EXPECTED"}
SKIP_STATES = {"SKIPPED", "NEUTRAL"}


class BudgetExceeded(Exception):
    """Raised when CI_WATCH_TIMEOUT is exhausted."""


def parse_nonneg_int_env(name: str, default: str, min_val: int) -> int:
    raw = os.environ.get(name, default)
    if not INT_RE.fullmatch(raw):
        print(f"Invalid {name}='{raw}' (must be integer >= {min_val})", file=sys.stderr)
        sys.exit(2)
    val = int(raw, 10)  # Normalize zero-padded values like "08" as base-10.
    if val < min_val:
        print(f"Invalid {name}='{raw}' (must be integer >= {min_val})", file=sys.stderr)
        sys.exit(2)
    return val


def parse_args(argv: list[str]) -> tuple[str, str, str, list[str], int, int, int, int]:
    if not 1 <= len(argv) <= 3:
        print(
            "Usage: scripts/ci_watch.sh <pr_number> [full-40-char-sha] [repo]",
            file=sys.stderr,
        )
        sys.exit(2)
    pr = argv[0]
    expected_sha = argv[1] if len(argv) >= 2 else ""
    repo = argv[2] if len(argv) >= 3 else DEFAULT_REPO

    poll_interval = parse_nonneg_int_env("CI_WATCH_POLL_INTERVAL", "30", 1)
    register_interval = parse_nonneg_int_env("CI_WATCH_REGISTER_INTERVAL", "10", 1)
    register_timeout = parse_nonneg_int_env("CI_WATCH_REGISTER_TIMEOUT", "90", 0)
    max_wait = parse_nonneg_int_env("CI_WATCH_TIMEOUT", "3600", 1)

    if expected_sha and not HEX40_RE.fullmatch(expected_sha):
        print(
            f"Invalid expected SHA '{expected_sha}' (must be a full 40-char lowercase hex SHA)",
            file=sys.stderr,
        )
        sys.exit(2)

    raw_expected = os.environ.get("CI_WATCH_EXPECTED_CHECKS", DEFAULT_EXPECTED_CHECKS)
    expected_checks = [item.strip() for item in raw_expected.split("|") if item.strip()]
    if not expected_checks:
        print("Invalid CI_WATCH_EXPECTED_CHECKS (must list at least one check)", file=sys.stderr)
        sys.exit(2)

    return (
        pr,
        expected_sha,
        repo,
        expected_checks,
        poll_interval,
        register_interval,
        register_timeout,
        max_wait,
    )


def extract_run_job_ids(link: str) -> tuple[int, int]:
    match = RUN_LINK_RE.search(link or "")
    if not match:
        return (0, 0)
    return (int(match.group(1)), int(match.group(2) or 0))


def classify_check(item: dict) -> str:
    bucket = str(item.get("bucket") or "").strip().lower()
    state = str(item.get("state") or "").strip().upper()
    if bucket == "pending" or state in PENDING_STATES:
        return "pending"
    if (bucket == "pass" and state in {"", "SUCCESS"}) or (bucket == "" and state == "SUCCESS"):
        return "pass"
    if bucket == "skipping" or state in SKIP_STATES:
        return "skipping"
    return "fail"


def resolve_conflicting_rows(label: str, candidates: list[dict]) -> dict:
    kinds = {r["kind"] for r in candidates}
    if len(kinds) == 1:
        return candidates[-1]
    if "pending" in kinds:
        return next(r for r in candidates if r["kind"] == "pending")
    if "fail" in kinds:
        return next(r for r in candidates if r["kind"] == "fail")
    states = ",".join(sorted({r["state"] for r in candidates}))
    return {
        "label": label,
        "state": f"CONFLICT({states})",
        "kind": "fail",
        "link": "",
        "run_id": 0,
    }


def resolve_current_checks(raw_checks: list[dict]) -> dict[str, dict]:
    grouped: dict[str, list[dict]] = {}
    for item in raw_checks:
        if not isinstance(item, dict):
            continue
        event = str(item.get("event") or "").strip()
        if event and event != "pull_request":
            continue
        wf = str(item.get("workflow") or "").strip()
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        label = f"{wf}/{name}" if wf else name
        link = str(item.get("link") or "")
        run_id, job_id = extract_run_job_ids(link)
        state = str(item.get("state") or item.get("bucket") or "UNKNOWN").strip()
        grouped.setdefault(label, []).append(
            {
                "label": label,
                "state": state,
                "kind": classify_check(item),
                "link": link,
                "run_id": run_id,
                "job_id": job_id,
            }
        )

    current: dict[str, dict] = {}
    for label, rows in grouped.items():
        if len(rows) == 1:
            chosen = rows[0]
        elif all(r["run_id"] > 0 for r in rows):
            max_id = max((r["run_id"], r["job_id"]) for r in rows)
            candidates = [r for r in rows if (r["run_id"], r["job_id"]) == max_id]
            chosen = (
                candidates[0]
                if len(candidates) == 1
                else resolve_conflicting_rows(label, candidates)
            )
        else:
            chosen = resolve_conflicting_rows(label, rows)
        current[label] = {
            "label": chosen["label"],
            "state": chosen["state"],
            "kind": chosen["kind"],
            "link": chosen["link"],
            "run_id": chosen["run_id"],
        }
    return current


def format_sleep_arg(seconds: float) -> str:
    return f"{seconds:.3f}".rstrip("0").rstrip(".")


def main() -> int:
    (
        pr,
        expected_sha,
        repo,
        expected_checks,
        poll_interval,
        register_interval,
        register_timeout,
        max_wait,
    ) = parse_args(sys.argv[1:])

    start = time.monotonic()
    virtual_elapsed = 0.0

    def clock_elapsed() -> float:
        return max(time.monotonic() - start, virtual_elapsed)

    def remaining() -> float:
        return max(0.0, max_wait - clock_elapsed())

    def run_gh(args: list[str], cap: float | None = None) -> subprocess.CompletedProcess[str]:
        rem = remaining()
        if rem <= 0:
            raise BudgetExceeded()
        timeout = min(rem, cap) if cap is not None else rem
        try:
            return subprocess.run(
                ["gh", *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise BudgetExceeded() from exc

    def bounded_sleep(interval: int, phase_remaining: float) -> bool:
        nonlocal virtual_elapsed
        now = clock_elapsed()
        rem = min(remaining(), phase_remaining)
        if rem <= 0:
            return False
        dur = min(float(interval), rem)
        dur_str = format_sleep_arg(dur)
        if not dur_str:
            return False
        try:
            subprocess.run(["sleep", dur_str], timeout=dur + 5.0, check=False)
        except subprocess.TimeoutExpired as exc:
            raise BudgetExceeded() from exc
        virtual_elapsed = max(time.monotonic() - start, now + dur)
        return True

    def verify_pr_head(expected: str) -> str:
        proc = run_gh(["pr", "view", pr, "-R", repo, "--json", "headRefOid", "-q", ".headRefOid"])
        if proc.returncode != 0:
            print(f"Could not fetch headRefOid for PR #{pr} on {repo}", file=sys.stderr)
            if proc.stderr.strip():
                print(proc.stderr.strip(), file=sys.stderr)
            sys.exit(1)
        actual = proc.stdout.strip()
        if not HEX40_RE.fullmatch(actual):
            print(
                f"Invalid headRefOid '{actual}' returned for PR #{pr} on {repo}",
                file=sys.stderr,
            )
            sys.exit(1)
        if expected and actual != expected:
            print(
                f"PR #{pr} head SHA mismatch: expected {expected}, got {actual}",
                file=sys.stderr,
            )
            sys.exit(1)
        return actual

    def fetch_pr_checks() -> tuple[list[dict], int]:
        proc = run_gh(
            [
                "pr",
                "checks",
                pr,
                "-R",
                repo,
                "--json",
                "name,workflow,bucket,state,event,link,startedAt,completedAt",
            ]
        )
        combined = f"{proc.stdout}\n{proc.stderr}"
        if proc.returncode != 0 and "no checks reported" in combined.lower():
            return ([], 0)
        if proc.returncode not in (0, 8):
            if proc.returncode == 1:
                raw_fail = proc.stdout.strip()
                if raw_fail:
                    try:
                        parsed_fail = json.loads(raw_fail)
                    except json.JSONDecodeError:
                        parsed_fail = None
                    if isinstance(parsed_fail, list):
                        return (parsed_fail, 1)
            if proc.stderr.strip():
                print(proc.stderr.strip(), file=sys.stderr)
            elif proc.stdout.strip():
                print(proc.stdout.strip(), file=sys.stderr)
            sys.exit(proc.returncode or 1)
        raw = proc.stdout.strip()
        if not raw:
            print(
                f"gh pr checks returned empty output for PR #{pr} ({sha[:12]})",
                file=sys.stderr,
            )
            sys.exit(1)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            if proc.returncode == 8:
                print(raw, file=sys.stderr)
                sys.exit(8)
            print(f"gh pr checks returned invalid JSON for PR #{pr}: {exc}", file=sys.stderr)
            sys.exit(1)
        if not isinstance(data, list):
            print(f"gh pr checks returned non-list JSON for PR #{pr}", file=sys.stderr)
            sys.exit(1)
        return (data, proc.returncode)

    def print_outstanding(
        missing_list: list[str], checks_map: dict[str, dict], checks_rc: int
    ) -> None:
        if missing_list:
            print(f"Missing expected PR checks: {', '.join(missing_list)}", file=sys.stderr)
        pending_items = sorted(
            (c for c in checks_map.values() if c["kind"] == "pending"),
            key=lambda c: c["label"],
        )
        if pending_items:
            print("Pending PR checks:", file=sys.stderr)
            for c in pending_items:
                print(f"- {c['label']}: {c['state']}", file=sys.stderr)
        elif checks_rc == 8:
            print("gh pr checks reported pending checks (exit 8)", file=sys.stderr)

    sha = expected_sha
    last_checks: dict[str, dict] = {}
    last_checks_rc = 0
    last_missing: list[str] = list(expected_checks)

    try:
        sha = verify_pr_head(expected_sha)
        print(f"Watching CI for PR #{pr} ({repo}) at {sha[:12]}...")

        reg_start = clock_elapsed()
        while True:
            verify_pr_head(sha)
            raw_checks, last_checks_rc = fetch_pr_checks()
            last_checks = resolve_current_checks(raw_checks)
            last_missing = [name for name in expected_checks if name not in last_checks]
            if not last_missing:
                break
            reg_elapsed = clock_elapsed() - reg_start
            if reg_elapsed >= register_timeout or remaining() <= 0:
                if not last_checks:
                    print(
                        f"No PR checks registered for {sha} after {register_timeout}s",
                        file=sys.stderr,
                    )
                else:
                    print(
                        f"Missing expected PR checks for {sha} after {register_timeout}s: "
                        f"{', '.join(last_missing)}",
                        file=sys.stderr,
                    )
                return 1
            if not bounded_sleep(register_interval, register_timeout - reg_elapsed):
                raise BudgetExceeded()

        while True:
            verify_pr_head(sha)
            raw_checks, last_checks_rc = fetch_pr_checks()
            last_checks = resolve_current_checks(raw_checks)
            last_missing = [name for name in expected_checks if name not in last_checks]
            pending = [c for c in last_checks.values() if c["kind"] == "pending"]
            if not last_missing and not pending and last_checks_rc != 8:
                break
            if remaining() <= 0 or not bounded_sleep(poll_interval, remaining()):
                raise BudgetExceeded()

        verify_pr_head(sha)
    except BudgetExceeded:
        target = sha[:12] if sha else (expected_sha[:12] or "unknown")
        print(f"Timed out after {max_wait}s waiting for CI on PR #{pr} ({target})", file=sys.stderr)
        print_outstanding(last_missing, last_checks, last_checks_rc)
        return 1

    for label in sorted(last_checks):
        print(f"- {label}: {last_checks[label]['state']}")

    expected_set = set(expected_checks)
    failed_expected = [
        last_checks[name]
        for name in expected_checks
        if last_checks[name]["kind"] != "pass"
    ]
    failed_extra = [
        c
        for label, c in sorted(last_checks.items())
        if label not in expected_set and c["kind"] == "fail"
    ]
    failures = failed_expected + failed_extra

    if not failures:
        if last_checks_rc != 0:
            print(
                f"gh pr checks exited {last_checks_rc} for PR #{pr} ({sha[:12]})",
                file=sys.stderr,
            )
            return last_checks_rc
        return 0

    print("PR checks failed or did not pass:", file=sys.stderr)
    for c in failures:
        print(f"- {c['label']}: {c['state']}", file=sys.stderr)

    seen_runs: set[int] = set()
    for c in failures:
        run_id = c["run_id"]
        if c["kind"] != "fail" or not run_id or run_id in seen_runs:
            continue
        seen_runs.add(run_id)
        if remaining() <= 0:
            break
        print(f"=== Failed log tail (run {run_id}) ===", file=sys.stderr)
        try:
            log_proc = run_gh(
                ["run", "view", str(run_id), "-R", repo, "--log-failed"],
                cap=30.0,
            )
        except BudgetExceeded:
            print(f"(Skipped log tail for run {run_id}: timeout reached)", file=sys.stderr)
            break
        tail = "\n".join(log_proc.stdout.splitlines()[-60:])
        if tail:
            print(tail, file=sys.stderr)
        elif log_proc.stderr.strip():
            print(log_proc.stderr.strip(), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
PY
