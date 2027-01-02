#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 || $# -gt 3 ]]; then
  echo "Usage: scripts/ci_watch.sh <pr_number> [expected_sha] [repo]" >&2
  exit 2
fi

PR="$1"
REPO="${3:-chunganhhao/RonC-Profile}"
SHA="${2:-$(gh pr view "$PR" -R "$REPO" --json headRefOid -q .headRefOid)}"

if [[ -z "$SHA" ]]; then
  echo "Could not resolve commit SHA for PR #$PR on $REPO" >&2
  exit 1
fi

echo "Watching CI for PR #$PR ($REPO) at ${SHA:0:12}..."

# Wait up to 90s for workflow runs to register for the target commit SHA.
runs_json="[]"
for _ in $(seq 1 9); do
  runs_json="$(gh run list -R "$REPO" --commit "$SHA" --json databaseId,workflowName,status,conclusion)"
  run_count="$(python3 -c 'import json,sys; print(len(json.load(sys.stdin)))' <<<"$runs_json")"
  if [[ "$run_count" -gt 0 ]]; then
    break
  fi
  sleep 10
done

if [[ "$(python3 -c 'import json,sys; print(len(json.load(sys.stdin)))' <<<"$runs_json")" -eq 0 ]]; then
  echo "No workflow runs registered for $SHA after 90s" >&2
  exit 1
fi

while true; do
  runs_json="$(gh run list -R "$REPO" --commit "$SHA" --json databaseId,workflowName,status,conclusion)"
  pending="$(python3 -c '
import json, sys
runs = json.load(sys.stdin)
print(sum(1 for r in runs if r.get("status") != "completed"))
' <<<"$runs_json")"
  if [[ "$pending" -eq 0 ]]; then
    break
  fi
  sleep 30
done

python3 -c '
import json, sys
for r in json.load(sys.stdin):
    wf = r.get("workflowName")
    rid = r.get("databaseId")
    res = r.get("conclusion") or r.get("status")
    print(f"- {wf} (run {rid}): {res}")
' <<<"$runs_json"

failed_ids="$(python3 -c '
import json, sys
for r in json.load(sys.stdin):
    if r.get("conclusion") not in ("success", "skipped", "neutral"):
        print(r["databaseId"])
' <<<"$runs_json")"

gh pr checks "$PR" -R "$REPO" || true

if [[ -n "$failed_ids" ]]; then
  for id in $failed_ids; do
    echo "=== Failed log tail (run $id) ===" >&2
    gh run view "$id" -R "$REPO" --log-failed | tail -n 60 >&2 || true
  done
  exit 1
fi
