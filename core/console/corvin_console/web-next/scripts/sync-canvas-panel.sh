#!/usr/bin/env bash
# Copies the shared canvas paint program into the console build (public/canvas-panel/).
#
# Source of truth: the ide_chat plugin in Corvin-Marketplace (shared/webview/canvas-panel.js).
# The VS Code side chat loads that file directly; the web console's main chat loads this vendored
# copy. tests/unit/canvas-panel-vendored.test.ts fails when the two differ, so run this script
# after every change to the marketplace file.
#
# Usage: scripts/sync-canvas-panel.sh [path-to-Corvin-Marketplace]
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
market="${1:-${CORVIN_MARKETPLACE_ROOT:-$HOME/projects/Corvin-Marketplace}}"
src="$market/plugins/buildin/integration/ide_chat/shared/webview/canvas-panel.js"
dst="$here/../public/canvas-panel/canvas-panel.js"

if [[ ! -f "$src" ]]; then
  echo "source not found: $src" >&2
  exit 1
fi
mkdir -p "$(dirname "$dst")"
cp "$src" "$dst"
echo "synced $(wc -l < "$dst") lines -> public/canvas-panel/canvas-panel.js"
