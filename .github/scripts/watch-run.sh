#!/usr/bin/env bash
# watch-run.sh WORKFLOW TITLE [AFTER]: find the run of WORKFLOW this cycle just dispatched (by its run-name)
# and wait for it; exit non-zero when it is not found within two minutes or does not succeed.
set -euo pipefail
[[ $# -eq 2 || $# -eq 3 ]] || { echo "usage: $0 WORKFLOW TITLE [AFTER]" >&2; exit 2; }
workflow="$1"
title="$2"
run="$("$(dirname "$0")/find-run.sh" "$workflow" displayTitle "$title" "${@:3}")"
echo "$workflow run $run: $GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/$run"
conclusion="$("$(dirname "$0")/wait-run.sh" "$run")"
echo "concluded: $conclusion"
[[ "$conclusion" == success ]]
