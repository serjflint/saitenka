#!/usr/bin/env bash
# Editing an old report must not reset the clock.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
shallow=$(git rev-parse --is-shallow-repository)
month=$(date +%Y-%m)
last_run() {
    # A shallow boundary makes every inherited file look newly added.
    local parents=0
    if [[ "$shallow" == true ]]; then parents=1; fi
    git log --first-parent --min-parents="$parents" --diff-filter=A -1 --format='%H %cs' -- ".agents/architecture-review/runs/*-$1.md"
}
quarter() {
    echo "${1:0:4}-$(( (10#${1:5:2} - 1) / 3 + 1 ))"
}
cycle=$(last_run cycle)
harness=$(last_run harness)
if [[ "$shallow" == true && ( -z "$cycle" || -z "$harness" ) ]]; then
    echo "review history incomplete (shallow checkout). Check for existing reports before repeating."
fi
if [[ -z "$cycle" || "${cycle#* }" != "$month"-* ]]; then
    echo "cycle due (no verified addition this month)"
else
    changes=$(git rev-list --first-parent --count "${cycle%% *}..HEAD")
    if (( changes >= 15 )); then echo "cycle due (first-parent interval)"; fi
fi
if [[ -z "$harness" || $(quarter "${harness#* }") != "$(quarter "$month")" ]]; then
    echo "harness due (no verified addition this quarter)"
fi
