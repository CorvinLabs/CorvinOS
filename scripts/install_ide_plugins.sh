#!/bin/sh
# install_ide_plugins.sh - install the CorvinOS chat plugin into every VS Code
# family editor and PyCharm found on this machine (Linux, macOS, WSL).
#
# Called by install.sh after the console is up; can also be run on its own.
# Best effort: it ALWAYS exits 0 - a missing or broken IDE never fails an install.
# What it downloads: only what the IDE's own plugin installer fetches from its
# store (VS Code Marketplace / Open VSX, JetBrains Marketplace).
# Opt out: install.sh --no-ide-plugins, or CORVIN_NO_IDE_PLUGINS=1.
#
# CORVIN_IDE_SYSTEM_ROOT prefixes the absolute search paths (tests only).
set -u

VSCODE_ID="corvinos.corvinos-chat"
JETBRAINS_ID="com.corvinlabs.corvinos-chat"
JETBRAINS_DIR="corvinos-chat"          # top-level folder of the plugin package
R="${CORVIN_IDE_SYSTEM_ROOT:-}"
LIMIT="${CORVIN_IDE_TIMEOUT:-180}"

say() { printf '  %s\n' "$*"; }

[ "${CORVIN_NO_IDE_PLUGINS:-0}" = 1 ] && { say "IDE plugins: skipped (opted out)."; exit 0; }
[ -n "${HOME:-}" ] || { say "IDE plugins: skipped (HOME is not set)."; exit 0; }
# Under sudo the plugins would land in root's profile, not in the user's IDE.
if [ "$(id -u 2>/dev/null || echo 1)" = 0 ] && [ -n "${SUDO_USER:-}" ]; then
    say "IDE plugins: skipped under sudo - run sh scripts/install_ide_plugins.sh as $SUDO_USER."
    exit 0
fi

# limited CMD... - run with a time limit (macOS has no `timeout`).
limited() {
    if command -v timeout >/dev/null 2>&1; then timeout "$LIMIT" "$@" </dev/null
    else
        "$@" </dev/null & _p=$!
        ( sleep "$LIMIT"; kill "$_p" 2>/dev/null ) >/dev/null 2>&1 & _w=$!
        wait "$_p"; _rc=$?
        kill "$_w" 2>/dev/null
        return "$_rc"
    fi
}

FOUND=0
SEEN=":"
# fresh PATH - true once per launcher, false if missing or already handled.
fresh() {
    [ -x "$1" ] && [ ! -d "$1" ] || return 1
    _real="$(readlink -f "$1" 2>/dev/null || echo "$1")"
    # Every snap launcher resolves to /usr/bin/snap: keep them apart by name.
    case "$_real" in */snap) _real="$1" ;; esac
    case "$SEEN" in *":$_real:"*) return 1 ;; esac
    SEEN="$SEEN$_real:"
    return 0
}

vscode_install() {  # vscode_install LAUNCHER
    fresh "$1" || return 0
    FOUND=1
    _name="${1##*/}"
    if limited "$1" --list-extensions 2>/dev/null | grep -qix "$VSCODE_ID"; then
        say "IDE plugins: $_name already has $VSCODE_ID."
    elif limited "$1" --install-extension "$VSCODE_ID" >/dev/null 2>&1; then
        say "IDE plugins: installed $VSCODE_ID into $_name."
    else
        say "IDE plugins: $_name could not install it - run: $_name --install-extension $VSCODE_ID"
    fi
}

# The plugin directory of the newest PyCharm profile holds our plugin.
pycharm_has_plugin() {
    _newest="$(
        for _d in "$HOME"/.local/share/JetBrains/PyCharm* "$HOME/Library/Application Support/JetBrains"/PyCharm*; do
            [ -d "$_d" ] && printf '%s\t%s\n' "${_d##*/}" "$_d"
        done | sort | tail -n 1 | cut -f2
    )"
    [ -n "$_newest" ] || return 1
    [ -d "$_newest/$JETBRAINS_DIR" ] || [ -d "$_newest/plugins/$JETBRAINS_DIR" ]
}

pycharm_install() {  # pycharm_install LAUNCHER
    fresh "$1" || return 0
    FOUND=1
    _name="${1##*/}"
    if pycharm_has_plugin; then
        say "IDE plugins: PyCharm already has the CorvinOS plugin."
    elif limited "$1" installPlugins "$JETBRAINS_ID" >/dev/null 2>&1; then
        say "IDE plugins: installed the CorvinOS plugin via $_name (restart PyCharm if it is open)."
    else
        say "IDE plugins: $_name could not install it (is PyCharm open, or older than 2025.2?)."
        say "             Close it and run: $_name installPlugins $JETBRAINS_ID"
    fi
}

for _c in code code-insiders codium cursor windsurf; do
    _p="$(command -v "$_c" 2>/dev/null)" && vscode_install "$_p"
done
# macOS apps whose command line tool was never added to PATH.
for _p in "$R/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code" \
          "$HOME/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"; do
    case "$SEEN" in *"/code:"*) ;; *) vscode_install "$_p" ;; esac
done

# One PyCharm launcher is enough: they share the "newest profile" check above.
PYCHARM=""
for _c in pycharm pycharm-professional pycharm-community charm; do
    _p="$(command -v "$_c" 2>/dev/null)" && { PYCHARM="$_p"; break; }
done
if [ -z "$PYCHARM" ]; then
    for _p in "$HOME/.local/share/JetBrains/Toolbox/scripts/pycharm" \
              "$HOME/Library/Application Support/JetBrains/Toolbox/scripts/pycharm" \
              "$R"/snap/bin/pycharm* \
              "$R"/Applications/PyCharm*.app/Contents/MacOS/pycharm \
              "$HOME"/Applications/PyCharm*.app/Contents/MacOS/pycharm \
              "$R"/opt/pycharm*/bin/pycharm.sh; do
        [ -x "$_p" ] && { PYCHARM="$_p"; break; }
    done
fi
[ -n "$PYCHARM" ] && pycharm_install "$PYCHARM"

[ "$FOUND" = 1 ] || say "IDE plugins: no VS Code or PyCharm found - nothing to install."
exit 0
