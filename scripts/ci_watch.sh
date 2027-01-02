#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 || $# -gt 3 ]]; then
  echo "Usage: scripts/ci_watch.sh <pr_number> [full-40-char-sha] [repo]" >&2
  exit 2
fi

PR="$1"
EXPECTED_SHA="${2:-}"
REPO="${3:-chunganhhao/RonC-Profile}"

POLL_INTERVAL="${CI_WATCH_POLL_INTERVAL:-30}"
REGISTER_INTERVAL="${CI_WATCH_REGISTER_INTERVAL:-10}"
REGISTER_TIMEOUT="${CI_WATCH_REGISTER_TIMEOUT:-90}"
MAX_WAIT="${CI_WATCH_TIMEOUT:-3600}"
EXPECTED_WORKFLOWS="${CI_WATCH_EXPECTED_WORKFLOWS:-CI,Docker image,Web E2E}"

for spec in \
  "CI_WATCH_POLL_INTERVAL:$POLL_INTERVAL:1" \
  "CI_WATCH_REGISTER_INTERVAL:$REGISTER_INTERVAL:1" \
  "CI_WATCH_REGISTER_TIMEOUT:$REGISTER_TIMEOUT:0" \
  "CI_WATCH_TIMEOUT:$MAX_WAIT:0"; do
  IFS=':' read -r var_name val min_val <<<"$spec"
  if [[ ! "$val" =~ ^[0-9]+$ ]] || (( val < min_val )); then
    echo "Invalid $var_name='$val' (must be integer >= $min_val)" >&2
    exit 2
  fi
done

if [[ -n "$EXPECTED_SHA" && ! "$EXPECTED_SHA" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Invalid expected SHA '$EXPECTED_SHA' (must be a full 40-char lowercase hex SHA)" >&2
  exit 2
fi

verify_pr_head() {
  local expected="$1"
  local actual
  if ! actual="$(gh pr view "$PR" -R "$REPO" --json headRefOid -q .headRefOid)"; then
    echo "Could not fetch headRefOid for PR #$PR on $REPO" >&2
    return 1
  fi
  if [[ ! "$actual" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Invalid headRefOid '$actual' returned for PR #$PR on $REPO" >&2
    return 1
  fi
  if [[ -n "$expected" && "$actual" != "$expected" ]]; then
    echo "PR #$PR head SHA mismatch: expected $expected, got $actual" >&2
    return 1
  fi
  printf '%s\n' "$actual"
}

SHA="$(verify_pr_head "$EXPECTED_SHA")" || exit 1
echo "Watching CI for PR #$PR ($REPO) at ${SHA:0:12}..."

inspect_runs() {
  local mode="$1"
  python3 -c '
import json
import sys

mode = sys.argv[1]
expected = [w.strip() for w in sys.argv[2].split(",") if w.strip()]
runs = json.load(sys.stdin)
seen = {r.get("workflowName") for r in runs if r.get("workflowName")}
missing = [w for w in expected if w not in seen]

if mode == "status":
    pending = [r for r in runs if r.get("status") != "completed"]
    missing_str = ",".join(missing)
    print(f"{len(runs)}|{len(pending)}|{missing_str}")
elif mode == "summary":
    for r in runs:
        wf = r.get("workflowName")
        rid = r.get("databaseId")
        res = r.get("conclusion") or r.get("status")
        print(f"- {wf} (run {rid}): {res}")
elif mode == "outstanding":
    for r in runs:
        if r.get("status") != "completed":
            wf = r.get("workflowName")
            rid = r.get("databaseId")
            st = r.get("status")
            print(f"- {wf} (run {rid}): {st}")
elif mode == "failed_ids":
    for r in runs:
        if r.get("conclusion") not in ("success", "skipped", "neutral"):
            print(r.get("databaseId", ""))
' "$mode" "$EXPECTED_WORKFLOWS"
}

# Wait up to REGISTER_TIMEOUT seconds for all expected workflow runs to register for $SHA.
runs_json="[]"
reg_elapsed=0
while true; do
  verify_pr_head "$SHA" >/dev/null || exit 1
  runs_json="$(gh run list -R "$REPO" --commit "$SHA" --json databaseId,workflowName,status,conclusion)"
  IFS='|' read -r run_count _ missing_workflows <<<"$(inspect_runs status <<<"$runs_json")"
  if (( run_count > 0 )) && [[ -z "$missing_workflows" ]]; then
    break
  fi
  if (( reg_elapsed >= REGISTER_TIMEOUT )); then
    if (( run_count == 0 )); then
      echo "No workflow runs registered for $SHA after ${REGISTER_TIMEOUT}s" >&2
    else
      echo "Missing expected workflow runs for $SHA after ${REGISTER_TIMEOUT}s: $missing_workflows" >&2
    fi
    exit 1
  fi
  sleep "$REGISTER_INTERVAL"
  reg_elapsed=$((reg_elapsed + REGISTER_INTERVAL))
done

# Poll until every workflow run and PR check completes, or MAX_WAIT elapses.
elapsed=0
checks_out=""
checks_rc=0
while true; do
  verify_pr_head "$SHA" >/dev/null || exit 1
  runs_json="$(gh run list -R "$REPO" --commit "$SHA" --json databaseId,workflowName,status,conclusion)"
  IFS='|' read -r run_count pending_count missing_workflows <<<"$(inspect_runs status <<<"$runs_json")"
  set +e
  checks_out="$(gh pr checks "$PR" -R "$REPO" 2>&1)"
  checks_rc=$?
  set -e
  if (( run_count > 0 && pending_count == 0 )) && [[ -z "$missing_workflows" && "$checks_rc" -ne 8 ]]; then
    break
  fi
  if (( elapsed >= MAX_WAIT )); then
    echo "Timed out after ${MAX_WAIT}s waiting for CI on PR #$PR (${SHA:0:12})" >&2
    if [[ -n "$missing_workflows" ]]; then
      echo "Missing expected workflows: $missing_workflows" >&2
    fi
    if (( pending_count > 0 )); then
      echo "Outstanding workflow runs:" >&2
      inspect_runs outstanding <<<"$runs_json" >&2
    fi
    if [[ "$checks_rc" -eq 8 && -n "$checks_out" ]]; then
      echo "$checks_out" >&2
    fi
    exit 1
  fi
  sleep "$POLL_INTERVAL"
  elapsed=$((elapsed + POLL_INTERVAL))
done

# Reject results if the PR head moved while polling finished.
verify_pr_head "$SHA" >/dev/null || exit 1

inspect_runs summary <<<"$runs_json"

if [[ -z "${checks_out//[[:space:]]/}" ]]; then
  echo "gh pr checks returned empty output for PR #$PR (${SHA:0:12})" >&2
  exit 1
fi
echo "$checks_out"

failed_ids="$(inspect_runs failed_ids <<<"$runs_json")"
if [[ -n "$failed_ids" ]]; then
  while IFS= read -r id; do
    [[ -n "$id" ]] || continue
    echo "=== Failed log tail (run $id) ===" >&2
    gh run view "$id" -R "$REPO" --log-failed | tail -n 60 >&2 || true
  done <<<"$failed_ids"
fi

if [[ -n "$failed_ids" || "$checks_rc" -ne 0 ]]; then
  if [[ "$checks_rc" -ne 0 ]]; then
    exit "$checks_rc"
  fi
  exit 1
fi
