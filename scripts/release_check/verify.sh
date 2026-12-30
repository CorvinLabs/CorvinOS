#!/usr/bin/env bash
# Release install matrix (.github/workflows/release-install.yml): what "installed" means on Linux and macOS.
#   verify.sh <checkout> <label>     the console answers, login and API work, the installed version is the checkout's
#   verify.sh --gone <label>         nothing answers on the port and the CorvinOS tool is no longer installed
set -uo pipefail
export PATH="$HOME/.local/bin:$PATH"
PORT="${CORVIN_CONSOLE_PORT:-8765}"

fail() {
    echo "::error::[$label] $*"
    echo "---- diagnostics"; uv tool list 2>/dev/null
    tail -n 60 "${XDG_STATE_HOME:-$HOME/.local/state}/corvinos/corvinos-install.log" 2>/dev/null
    command -v journalctl >/dev/null && journalctl --user -u corvin-webui -n 60 --no-pager 2>/dev/null
    exit 1
}

if [ "$1" = "--gone" ]; then
    label="$2"
    for _ in $(seq 1 20); do curl -s -o /dev/null -m 3 "http://127.0.0.1:$PORT/console/" || break; sleep 2; done
    curl -s -o /dev/null -m 3 "http://127.0.0.1:$PORT/console/" && fail "a console still answers on $PORT after uninstall"
    uv tool list 2>/dev/null | grep -q '^corvinos ' && fail "the corvinos tool is still installed after uninstall"
    echo "[$label] gone"; exit 0
fi

dir="$1"; label="$2"
python3 "$dir/scripts/verify_install.py" --url "http://127.0.0.1:$PORT" --wait 300 || fail "verify_install.py failed"
want="$(grep -m1 '^version = ' "$dir/pyproject.toml" | cut -d'"' -f2)"
if command -v uv >/dev/null 2>&1; then
    uv tool list 2>/dev/null | grep -q "^corvinos v$want\$" || fail "installed version is not $want"
fi
echo "[$label] OK ($want)"
