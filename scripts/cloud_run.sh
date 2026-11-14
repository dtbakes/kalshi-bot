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
      "30 21 * * *"|"7 16 * * 0"|"40 22 * * *"|"40 16 * * 0") want=PDT ;;
      "30 22 * * *"|"7 17 * * 0"|"40 23 * * *"|"40 17 * * 0") want=PST ;;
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
    # CHOPPA_ARGS (a repository variable) adds options to scheduled runs, e.g. --leagues nba,nfl
    read -r -a extra <<< "${CHOPPA_ARGS:-}"
    status=0

    # A picks run: saved to output/runs/ and latest.txt. Sunday morning's also posts the
    # weekly report card. $1 = the slot ("daily", "sunday") or "" when started by hand.
    picks() {
      local out="output/runs/$(date +%Y-%m-%d_%H%M).txt"
      python scripts/cloud_slot.py mark
      echo "Running: python main.py --sports ${extra[*]}"
      python main.py --sports "${extra[@]}" 2>&1 | tee "$out"
      [ "${PIPESTATUS[0]}" -ne 0 ] && status=1
      cp "$out" output/runs/latest.txt
      if [ "$1" = "sunday" ]; then
        echo; echo "Running: python main.py --report"
        python main.py --report 2>&1 | tee -a "$out"
        [ "${PIPESTATUS[0]}" -ne 0 ] && status=1
      fi
    }

    case "${WHAT:-picks}" in
      picks|scheduled-picks)
        # scheduled-picks = the regular run, started on time by an outside timer instead of
        # GitHub's own (often hours-late) scheduler. It counts as the slot's run.
        if [ -n "${SCHEDULE:-}" ] || [ "$WHAT" = "scheduled-picks" ]; then
          # GitHub may start this late; skip it if this slot's run already happened.
          if slot="$(python scripts/cloud_slot.py due)"; then
            picks "$slot"
          else
            echo "This slot's picks run already happened (or no picks time is near). Nothing to do."
          fi
        else
          picks ""
        fi
        ;;
      lag|lag-now)
        # GitHub sometimes delays or drops a scheduled run. If the picks run is 20+ minutes
        # overdue, this check does it first.
        if slot="$(python scripts/cloud_slot.py catchup)"; then
          echo "The $slot picks run hasn't happened yet (GitHub skipped or delayed it), so running it now."
          picks "$slot"
        fi
        flag=(); [ "$WHAT" = "lag-now" ] && flag=(--force-lag)
        echo "Running: python main.py --lag ${flag[*]}"
        # Lag checks run every half hour; keep only the latest one instead of filling the folder.
        python main.py --lag "${flag[@]}" 2>&1 | tee output/runs/lag-latest.txt
        [ "${PIPESTATUS[0]}" -ne 0 ] && status=1
        ;;
      checkup|sample-test|scoreboard|report)
        case "$WHAT" in
          checkup)     cmd=(python main.py --check --discord) ;;
          sample-test) cmd=(python main.py --sports --sample --discord) ;;
          scoreboard)  cmd=(python main.py --scoreboard) ;;
          report)      cmd=(python main.py --report) ;;
        esac
        out="output/runs/$(date +%Y-%m-%d_%H%M)-$WHAT.txt"
        echo "Running: ${cmd[*]}"
        "${cmd[@]}" 2>&1 | tee "$out"
        status=${PIPESTATUS[0]}
        ;;
      *) echo "Unknown choice: $WHAT"; exit 2 ;;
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
