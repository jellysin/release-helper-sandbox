#!/usr/bin/env bash
# find-run.sh WORKFLOW SHA: find a dispatched run for head commit SHA within 24 polls, each with a per-read deadline.
set -euo pipefail
workflow="${1:-}"
sha="${2:-}"
FIND_READ_SECONDS="${FIND_READ_SECONDS:-30}"
[[ $# -eq 2 && -n "$workflow" && "$sha" =~ ^[0-9a-f]{40}$ && "$FIND_READ_SECONDS" =~ ^[1-9][0-9]*$ ]] || {
  echo "usage: $0 WORKFLOW SHA (SHA must be 40 lowercase hex digits; FIND_READ_SECONDS must be a positive integer)" >&2
  exit 2
}
filter="[.[] | select(.headSha == \"$sha\")][0].databaseId // empty"
run=""
for ((poll=1; poll<=24; poll++)); do
  if run="$(timeout "$FIND_READ_SECONDS" gh run list --workflow "$workflow" --event workflow_dispatch --limit 20 \
    --json databaseId,headSha --jq "$filter")"; then
    :
  else
    code=$?
    if (( code == 124 )); then
      echo "gh run list timed out after ${FIND_READ_SECONDS}s (poll $poll/24)" >&2
    else
      echo "gh run list failed (poll $poll/24)" >&2
    fi
    run=""
  fi
  if [[ -n "$run" ]]; then
    echo "$run"
    exit 0
  fi
  (( poll == 24 )) || sleep 5
done
echo "no $workflow run with headSha '$sha' appeared" >&2
exit 1
