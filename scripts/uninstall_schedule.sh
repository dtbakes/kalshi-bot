#!/bin/bash
# Stops the automatic runs set up by install_schedule.sh.
PLIST="$HOME/Library/LaunchAgents/com.kalshibot.picks.plist"
launchctl bootout "gui/$(id -u)" "$PLIST" 2>/dev/null
rm -f "$PLIST"
echo "Automatic runs stopped. Your saved results in output/runs/ are untouched."
