#!/usr/bin/env bash
# Stop the hub LaunchAgent and remove it from ~/Library/LaunchAgents.
set -euo pipefail

LABEL="com.user.agent-hub"
PLIST_DST="$HOME/Library/LaunchAgents/$LABEL.plist"

launchctl bootout "gui/$(id -u)" "$PLIST_DST" 2>/dev/null || launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
rm -f "$PLIST_DST"

echo "Stopped and removed $LABEL. Logs are kept in hub/logs/."
