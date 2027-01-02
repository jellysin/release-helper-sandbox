#!/usr/bin/env bash
# dispatch-run.sh WORKFLOW REF [NAME=VALUE ...]: dispatch WORKFLOW via REST with return_run_details=true
# and wait for the returned workflow run to succeed.
set -euo pipefail
usage() {
  echo "usage: $0 WORKFLOW REF [NAME=VALUE ...]" >&2
  exit 2
}
[[ $# -ge 2 && "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*\.ya?ml$ && -n "$2" ]] || usage
workflow="$1"
ref="$2"
shift 2
# GitHub accepts at most 25 inputs.
(( $# <= 25 )) || usage
inputs=()
for arg in "$@"; do
  [[ "$arg" == *=* ]] || usage
  name="${arg%%=*}"
  value="${arg#*=}"
  [[ "$name" =~ ^[A-Za-z_][A-Za-z0-9_-]*$ ]] || usage
  inputs+=(-f "inputs[$name]=$value")
done
# Bash before 4.4 calls an empty array unbound under set -u, hence the ${inputs[@]+...} form.
run=""
if ! run="$(timeout 60 gh api --method POST "repos/$GITHUB_REPOSITORY/actions/workflows/$workflow/dispatches" \
  -f ref="$ref" -F return_run_details=true ${inputs[@]+"${inputs[@]}"} --jq .workflow_run_id)"; then
  echo "failed to dispatch $workflow" >&2
  exit 1
fi
if [[ ! "$run" =~ ^[1-9][0-9]*$ ]]; then
  echo "$workflow dispatch returned invalid workflow_run_id: '$run'" >&2
  exit 1
fi
echo "$workflow run $run: $GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/$run"
conclusion="$("$(dirname "$0")/wait-run.sh" "$run")"
echo "concluded: $conclusion"
[[ "$conclusion" == success ]]
