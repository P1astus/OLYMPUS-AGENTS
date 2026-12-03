#!/usr/bin/env bash
# Install the hub as a launchd LaunchAgent so it starts at login and restarts if it crashes.
set -euo pipefail

LABEL="com.user.agent-hub"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HUB_DIR="$REPO_DIR/hub"
LOG_DIR="$HUB_DIR/logs"
PLIST_SRC="$HUB_DIR/launchd/$LABEL.plist"
PLIST_DST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [ ! -f "$HUB_DIR/.env" ]; then
    echo "Warning: $HUB_DIR/.env is missing. Run scripts/setup.sh first, or the hub will start with defaults." >&2
fi

mkdir -p "$LOG_DIR" "$HOME/Library/LaunchAgents"
# Escape XML text, then escape the characters special to a sed replacement.
escape_path() {
    printf '%s' "$1" | sed -e 's/\&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g' -e 's/[\\&#]/\\&/g'
}
sed -e "s#__REPO_DIR__#$(escape_path "$REPO_DIR")#g" \
    -e "s#__HOME__#$(escape_path "$HOME")#g" "$PLIST_SRC" > "$PLIST_DST"
plutil -lint "$PLIST_DST"

# Replace any running copy. bootout fails when the agent is not loaded yet, which is fine.
launchctl bootout "gui/$(id -u)" "$PLIST_DST" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST_DST"

echo
echo "Installed $LABEL (starts now and at every login)."
echo
echo "Status:  launchctl print gui/$(id -u)/$LABEL | head -n 20"
echo "Logs:    tail -f $LOG_DIR/hub.log"
echo "Stop:    scripts/uninstall-service.sh"
echo
echo "Keeping the Mac awake during your active window (run these yourself, nothing was changed):"
echo "  1. Wake the Mac every morning before the agent starts:"
echo "       sudo pmset repeat wakeorpoweron MTWRFSU 07:55:00"
echo "     Check it with: pmset -g sched"
echo "  2. Stop sleep while the display is off:"
echo "       System Settings > Battery > Options > \"Prevent automatic sleeping when the display is off\""
echo "       (on a Mac without a Battery pane, use System Settings > Energy instead)"
