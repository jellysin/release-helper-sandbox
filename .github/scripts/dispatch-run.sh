#!/usr/bin/env bash
# dispatch-run.sh WORKFLOW TITLE ARG...: record the newest dispatched run id, dispatch WORKFLOW and watch the new run.
set -euo pipefail
[[ $# -ge 3 && -n "$1" && -n "$2" && "$2" != *\"* && "$2" != *\\* ]] || {
  echo "usage: $0 WORKFLOW TITLE ARG..." >&2
  exit 2
}
workflow="$1"
title="$2"
shift 2
after="$(timeout 30 gh run list --workflow "$workflow" --event workflow_dispatch --limit 20 \
  --json databaseId --jq '[.[].databaseId] | max // 0')"
after="${after:-0}"
[[ "$after" =~ ^[0-9]+$ ]]
timeout 60 gh workflow run "$workflow" "$@"
"$(dirname "$0")/watch-run.sh" "$workflow" "$title" "$after"
