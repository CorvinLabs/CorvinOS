#!/usr/bin/env bash
# Console backend for the Mail & Calendar browser test: this checkout's code, a throwaway home and audit chain,
# and the plugin source from a local Corvin-Marketplace checkout (CORVIN_E2E_MARKETPLACE).
set -uo pipefail
R=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../../.." && pwd)
ROOT=/tmp/corvin-e2e-mail
PORT="${CORVIN_MAIL_E2E_PORT:-8852}"
MP="${CORVIN_E2E_MARKETPLACE:-$(cd "$R/.." && pwd)/Corvin-Marketplace}"
[ -f "$MP/plugins/buildin/media/mail/plugin.json" ] || { echo "no mail plugin in $MP - set CORVIN_E2E_MARKETPLACE" >&2; exit 1; }
rm -rf "$ROOT"
mkdir -p "$ROOT/home/tenants/_default/global" "$ROOT/xdg" "$ROOT/user"
export CORVIN_HOME="$ROOT/home" HOME="$ROOT/user" XDG_CONFIG_HOME="$ROOT/xdg"
export XDG_DATA_HOME="$ROOT/user/.local/share" XDG_STATE_HOME="$ROOT/user/.local/state" XDG_CACHE_HOME="$ROOT/user/.cache"
export CORVIN_AUDIT_ANCHOR_KEY="$ROOT/home/audit-anchor.key" CORVIN_TENANT_ID=_default CORVIN_CONSOLE_NO_AUTOBUILD=1
export CORVIN_MARKETPLACE_ROOT="$MP/plugins/buildin" CORVIN_MARKETPLACE_INDEX="$MP/index/plugins.json"
unset FORGE_ROOT CORVIN_KB_REPO CORVIN_PRIVATE_PLUGIN_ROOTS ANTHROPIC_API_KEY
export PYTHONPATH="$R:$R/core/console:$R/core/gateway:$R/core/license:$R/core/compliance:$R/core/plugins:$R/corvin_operator/forge:$R/corvin_operator/skill-forge"
cd "$CORVIN_HOME" || exit 1
exec "${CORVIN_E2E_PYTHON:-$R/.venv/bin/python}" -m uvicorn corvin_gateway.app:app --host 127.0.0.1 --port "$PORT" --log-level warning
