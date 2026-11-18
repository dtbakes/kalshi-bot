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

# Right after the Mac wakes up, Wi-Fi can take a minute to reconnect. Wait up to 2 minutes
# for Kalshi to answer, so a wake-up run doesn't fail on "no internet".
for _ in $(seq 1 24); do
  curl -s -o /dev/null -m 5 https://api.elections.kalshi.com/trade-api/v2/exchange/status && break
  sleep 5
done

out="output/runs/$(date +%Y-%m-%d_%H%M).txt"
"$PY" main.py --sports "$@" > "$out" 2>&1
status=$?
cp "$out" output/runs/latest.txt

# Sunday morning's run also posts the weekly report card.
if [ "$(date +%u)" = "7" ] && [ "$(date +%H)" -lt 12 ]; then
  "$PY" main.py --report >> "$out" 2>&1
fi

# Keep the 60 most recent runs.
ls -t output/runs/2*.txt 2>/dev/null | tail -n +61 | while read -r old; do rm -f "$old"; done

safe=$(grep -cE '^[0-9]+\. (NBA|NFL|NCAA)' "$out")
if [ $status -ne 0 ]; then
  msg="The run failed. Open output/runs/latest.txt to see why."
elif [ "$safe" -gt 0 ]; then
  msg="$safe SAFE pick(s), plus BEST 2/BOLD/CHALK slips. Opening the results."
else
  msg="No SAFE picks right now. BEST 2/BOLD/CHALK slips are in output/runs/latest.txt."
fi
osascript -e "display notification \"$msg\" with title \"Kalshi picks\" sound name \"Glass\"" 2>/dev/null
# With Discord set up, the picks are already on your phone, so TextEdit stays closed
# (set OPEN_RESULTS=1 to open it anyway).
default_open=1
grep -qE '^DISCORD_WEBHOOK_URL=.+' .env 2>/dev/null && default_open=0
if [ $status -eq 0 ] && [ "$safe" -gt 0 ] && [ "${OPEN_RESULTS:-$default_open}" = "1" ]; then
  open -e "$out" 2>/dev/null  # opens in TextEdit
fi
exit $status
