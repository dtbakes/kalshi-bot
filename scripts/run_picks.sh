#!/bin/bash
# Runs sports mode once, saves the output, and shows a Mac notification.
# The schedule (scripts/install_schedule.sh) calls this; you can also run it by hand:
#   bash scripts/run_picks.sh
# Extra arguments go to main.py, e.g.  bash scripts/run_picks.sh --leagues nba,nfl
cd "$(dirname "$0")/.." || exit 1

# Use the project's virtual environment: one level up (../.venv) or inside (.venv).
if [ -x ../.venv/bin/python ]; then PY=../.venv/bin/python
elif [ -x .venv/bin/python ]; then PY=.venv/bin/python
else PY=python3
fi

mkdir -p output/runs
out="output/runs/$(date +%Y-%m-%d_%H%M).txt"
"$PY" main.py --sports "$@" > "$out" 2>&1
status=$?
cp "$out" output/runs/latest.txt

# Keep the 60 most recent runs.
ls -t output/runs/2*.txt 2>/dev/null | tail -n +61 | while read -r old; do rm -f "$old"; done

safe=$(grep -cE '^[0-9]+\. (NBA|NFL|NCAA)' "$out")
if [ $status -ne 0 ]; then
  msg="The run failed. Open output/runs/latest.txt to see why."
elif [ "$safe" -gt 0 ]; then
  msg="$safe SAFE pick(s), plus combo/BOLD/CRAZY slips. Opening the results."
else
  msg="No SAFE picks right now. BOLD/CRAZY slips are in output/runs/latest.txt."
fi
osascript -e "display notification \"$msg\" with title \"Kalshi picks\" sound name \"Glass\"" 2>/dev/null
if [ $status -eq 0 ] && [ "$safe" -gt 0 ] && [ "${OPEN_RESULTS:-1}" = "1" ]; then
  open -e "$out" 2>/dev/null  # opens in TextEdit
fi
exit $status
