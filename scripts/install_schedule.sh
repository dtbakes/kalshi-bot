#!/bin/bash
# Runs the sports picks automatically: every day at 2:30 PM and Sundays at 9:00 AM (your
# Mac's local time). Run once from the kalshi-bot folder:
#   bash scripts/install_schedule.sh
# Different times:  DAILY=15:00 SUNDAY=09:15 bash scripts/install_schedule.sh
# To stop:          bash scripts/uninstall_schedule.sh
set -e
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
LABEL="com.kalshibot.picks"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DAILY="${DAILY:-14:30}"
SUNDAY="${SUNDAY:-09:00}"

entry() {  # entry HH:MM [weekday]
  local h=$((10#${1%%:*})) m=$((10#${1##*:}))
  printf '    <dict>'
  [ -n "$2" ] && printf '<key>Weekday</key><integer>%s</integer>' "$2"
  printf '<key>Hour</key><integer>%s</integer><key>Minute</key><integer>%s</integer></dict>\n' "$h" "$m"
}

mkdir -p "$HOME/Library/LaunchAgents" output
cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$ROOT/scripts/run_picks.sh</string></array>
  <key>StartCalendarInterval</key>
  <array>
$(entry "$DAILY")
$(entry "$SUNDAY" 0)
  </array>
  <key>StandardOutPath</key><string>$ROOT/output/schedule.log</string>
  <key>StandardErrorPath</key><string>$ROOT/output/schedule.log</string>
</dict>
</plist>
PLIST

launchctl bootout "gui/$(id -u)" "$PLIST" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Scheduled: every day at $DAILY and Sundays at $SUNDAY."
echo "If the Mac is asleep at that time, the run happens as soon as it wakes up."
echo
echo "Running once now as a test (about 30 seconds)..."
before=$(stat -f %m output/runs/latest.txt 2>/dev/null || echo 0)
launchctl kickstart "gui/$(id -u)/$LABEL"
for _ in $(seq 1 45); do
  sleep 2
  now=$(stat -f %m output/runs/latest.txt 2>/dev/null || echo 0)
  [ "$now" != "$before" ] && break
done
if [ "$now" != "$before" ]; then
  echo "It worked. Results are in output/runs/latest.txt (and a notification popped up)."
else
  cat <<'HELP'
The test run didn't produce results. On macOS, scheduled jobs usually aren't allowed to
read the Desktop folder until you allow it once:

  1. Open System Settings > Privacy & Security > Full Disk Access.
  2. Click +, press Cmd+Shift+G, type /bin/bash and press Return, then click Open.
  3. Make sure the new "bash" switch is on.
  4. Test again:  launchctl kickstart gui/$(id -u)/com.kalshibot.picks

If it still fails, send Claude the contents of output/schedule.log.
HELP
fi
