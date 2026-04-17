#!/bin/zsh
set -euo pipefail

LABEL="local.codex-usage-monitor"
PLIST_PATH="$HOME/Library/LaunchAgents/$LABEL.plist"

launchctl bootout "gui/$(id -u)" "$PLIST_PATH" >/dev/null 2>&1 || true
rm -f "$PLIST_PATH"

echo "Removed $LABEL"
echo "Plist: $PLIST_PATH"
