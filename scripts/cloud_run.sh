#!/bin/bash
# The cloud side of the schedule (.github/workflows/choppa.yml). You never need to run it.
#   bash scripts/cloud_run.sh gate   # is this scheduled run the right one for today's Pacific clock?
#   bash scripts/cloud_run.sh run    # run Choppa and keep the output in output/runs/
set -uo pipefail
cd "$(dirname "$0")/.."

say_go() { echo "go=$1" >> "${GITHUB_OUTPUT:-/dev/null}"; echo "go=$1${2:+ ($2)}"; }

case "${1:-}" in
  gate)
    sched="${SCHEDULE:-}"
    if [ -z "$sched" ]; then
      say_go yes "started by hand"
      exit 0
    fi
    # Each Pacific time is scheduled twice in UTC (see the workflow file). The summer copy
    # runs only during daylight time, the winter copy only during standard time.
    zone="$(TZ=America/Los_Angeles date +%Z)"
    case "$sched" in
      "30 21 * * *"|"7 16 * * 0") want=PDT ;;
      "30 22 * * *"|"7 17 * * 0") want=PST ;;
      *) want="" ;;
    esac
    if [ -z "$want" ] || [ "$zone" = "$want" ]; then
      say_go yes "schedule '$sched', Pacific is on $zone"
    else
      say_go no "schedule '$sched' is the $want copy and Pacific is on $zone; the other copy runs"
    fi
    ;;
  run)
    mkdir -p output/runs
    out="output/runs/$(date +%Y-%m-%d_%H%M).txt"
    # Lag checks run every half hour; keep only the latest one instead of filling the folder.
    case "${WHAT:-picks}" in lag|lag-now) out="output/runs/lag-latest.txt" ;; esac
    # CHOPPA_ARGS (a repository variable) adds options to scheduled runs, e.g. --leagues nba,nfl
    read -r -a extra <<< "${CHOPPA_ARGS:-}"
    case "${WHAT:-picks}" in
      picks)       cmd=(python main.py --sports "${extra[@]}") ;;
      checkup)     cmd=(python main.py --check --discord) ;;
      sample-test) cmd=(python main.py --sports --sample --discord) ;;
      scoreboard)  cmd=(python main.py --scoreboard) ;;
      report)      cmd=(python main.py --report) ;;
      lag)         cmd=(python main.py --lag) ;;
      lag-now)     cmd=(python main.py --lag --force-lag) ;;
      *) echo "Unknown choice: $WHAT"; exit 2 ;;
    esac
    echo "Running: ${cmd[*]}"
    "${cmd[@]}" 2>&1 | tee "$out"
    status=${PIPESTATUS[0]}
    if [ "${WHAT:-picks}" = "picks" ]; then
      cp "$out" output/runs/latest.txt
    fi
    # Sunday morning's run also posts the weekly report card.
    case "${SCHEDULE:-}" in
      "7 16 * * 0"|"7 17 * * 0")
        echo; echo "Running: python main.py --report"
        python main.py --report 2>&1 | tee -a "$out"
        [ "${PIPESTATUS[0]}" -ne 0 ] && status=1
        ;;
    esac
    # Keep the 60 most recent runs.
    ls -t output/runs/2*.txt 2>/dev/null | tail -n +61 | while read -r old; do rm -f "$old"; done
    exit "$status"
    ;;
  *)
    echo "usage: bash scripts/cloud_run.sh gate|run" >&2
    exit 2
    ;;
esac
