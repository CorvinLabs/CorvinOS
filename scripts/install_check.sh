#!/bin/sh
# install_check.sh - the health checks of a CorvinOS install (Linux + macOS).
#
# SOURCED by install.sh (`./install.sh --check`, plain `./install.sh`, `--repair`)
# and runnable on its own:   sh scripts/install_check.sh [CHECKOUT_DIR]
#
# ONE set of checks serves three callers, so the doctor and the repair can never
# diverge:
#   * `install.sh --check`  prints every check and exits 0 / 1 / 2 (READ-ONLY)
#   * `install.sh`          runs them quietly first and repairs only what failed
#   * `corvin diagnose`     runs `install.sh --check`
#
# Contract (docs/claude-ref/install-robustness.md):
#   one line per check:   [PASS|FAIL|WARN|SKIP] <id>: <what was found> [-> repair: <action>]
#   summary line:         check: <p> passed, <f> failed, <w> warnings -> exit <n>
#   exit 0 = healthy, 1 = at least one FAIL, 2 = cannot decide (no HOME, not a checkout).
#
# READ-ONLY by construction: nothing in this file writes, moves, chmods or deletes.
# Every FAIL sets exactly one NEED_* flag; install.sh maps flags to repair steps.
# Never checked-and-repaired by design: the audit chain, session ledgers, tenants
# and any other user data (append-only compliance records) - they are REPORTED.
#
# POSIX sh only (macOS ships bash 3.2, some machines only dash): no arrays, no
# `local`, no [[ ]], no here-strings. Variable names carry a `_ck`/`CK_` prefix.

CK_PASS=0; CK_FAIL=0; CK_WARN=0
CK_QUIET="${CK_QUIET:-0}"
NEED_UV=0; NEED_TOOL=0; NEED_NODE=0; NEED_SPA=0; NEED_UNITS=0; NEED_WATCHDOG=0
NEED_LINGER=0; NEED_ENABLE=0; NEED_XDG=0; NEED_LAUNCHD_ENABLE=0
NEED_PERMS=0; NEED_PROVISION=0; NEED_RESTART=0; NEED_MANUAL=0; NEED_PORT_CLAIM=0
CK_FAILED_IDS=""

_ck_color() { if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then printf '\033[%sm%s\033[0m' "$1" "$2"; else printf '%s' "$2"; fi; }

# _ck STATUS ID DETAIL [REPAIR]
_ck() {
    case "$1" in
        PASS) CK_PASS=$((CK_PASS + 1)) ;;
        FAIL) CK_FAIL=$((CK_FAIL + 1)); CK_FAILED_IDS="$CK_FAILED_IDS $2" ;;
        WARN) CK_WARN=$((CK_WARN + 1)) ;;
    esac
    [ "$CK_QUIET" = 1 ] && return 0
    if [ "${CK_ONLY_PROBLEMS:-0}" = 1 ]; then case "$1" in PASS|SKIP) return 0 ;; esac; fi
    case "$1" in
        PASS) _ck_st="$(_ck_color 32 PASS)" ;; FAIL) _ck_st="$(_ck_color 31 FAIL)" ;;
        WARN) _ck_st="$(_ck_color 33 WARN)" ;; *) _ck_st="$1" ;;
    esac
    # the bracketed token is plain text: scripts grep `^[FAIL] id:`
    case "$1" in
        FAIL) printf '[%s] %s: %s -> repair: %s\n' "$1" "$2" "$3" "${4:-./install.sh}" ;;
        *)    printf '[%s] %s: %s\n' "$1" "$2" "$3" ;;
    esac
}

_ck_to() {  # _ck_to SECONDS cmd... - bounded where `timeout` exists (a hung dbus must not hang a doctor)
    _ck_t="$1"; shift
    if command -v timeout >/dev/null 2>&1; then timeout "$_ck_t" "$@"; else "$@"; fi
}
_ck_mode() { stat -c %a "$1" 2>/dev/null || stat -f %Lp "$1" 2>/dev/null; }
_ck_owner() { stat -c %U "$1" 2>/dev/null || stat -f %Su "$1" 2>/dev/null; }
_ck_me() { id -un 2>/dev/null || echo "${USER:-unknown}"; }
_ck_realdir() { (cd "$1" 2>/dev/null && pwd -P); }

# ck_init CHECKOUT - resolve every path the checks look at. Returns 2 when the
# environment makes a verdict impossible (the caller exits 2).
ck_init() {
    CK_REPO="$(_ck_realdir "$1")" || { CK_WHY="not a directory: $1"; return 2; }
    [ -f "$CK_REPO/.corvin_repo" ] && [ -f "$CK_REPO/pyproject.toml" ] \
        || { CK_WHY="not a CorvinOS checkout (missing .corvin_repo / pyproject.toml): $CK_REPO"; return 2; }
    [ -n "${HOME:-}" ] && [ -d "$HOME" ] || { CK_WHY="HOME is unset or not a directory"; return 2; }
    CK_HOME="${CORVIN_HOME:-$CK_REPO/.corvin}"
    case "${XDG_STATE_HOME:-}" in ""|/*) ;; *) XDG_STATE_HOME="" ;; esac
    CK_STATE="${XDG_STATE_HOME:-$HOME/.local/state}/corvinos"
    CK_PKG="${CORVIN_PKG:-corvinos}"
    CK_UVTOOLS=""
    if command -v uv >/dev/null 2>&1; then CK_UVTOOLS="$(uv tool dir 2>/dev/null || true)"; fi
    [ -n "$CK_UVTOOLS" ] || CK_UVTOOLS="${UV_TOOL_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/uv/tools}"
    CK_TOOL="$CK_UVTOOLS/$CK_PKG"
    CK_TOOLBIN="$(uv tool dir --bin 2>/dev/null || true)"; [ -n "$CK_TOOLBIN" ] || CK_TOOLBIN="$HOME/.local/bin"
    CK_SPA="$CK_REPO/core/console/corvin_console/web-next"
    CK_UNITDIR="$HOME/.config/systemd/user"
    CK_XDG_AUTOSTART="${XDG_CONFIG_HOME:-$HOME/.config}/autostart/corvin-webui.desktop"
    CK_PLIST="$HOME/Library/LaunchAgents/com.corvin.webui.plist"
    CK_LABEL="com.corvin.webui"
    CK_PORT=8765
    CK_URL="http://127.0.0.1:$CK_PORT"
    CK_MARKER="$CK_HOME/.install-complete"
    return 0
}

# ── environment ──────────────────────────────────────────────────────────────
_ck_writable_target() {  # nearest existing ancestor of $1 must be a writable directory
    _w="$1"
    while [ -n "$_w" ] && [ ! -e "$_w" ]; do _w="$(dirname "$_w")"; done
    [ -d "$_w" ] && [ -w "$_w" ]
}

ck_env() {
    _me="$(_ck_me)"
    if [ "$(id -u 2>/dev/null || echo 1)" = 0 ]; then
        _own="$(_ck_owner "$CK_REPO")"
        if [ "$_own" != root ] && [ "${CORVIN_ALLOW_ROOT:-0}" != 1 ]; then
            _ck FAIL env.user "running as root, but the checkout belongs to '$_own' - root-owned files would break the next run as '$_own'" \
                "run it as '$_own' without sudo (or set CORVIN_ALLOW_ROOT=1 if root really is the intended owner)"
            NEED_MANUAL=1
        else _ck PASS env.user "running as root on a root-owned checkout (allowed)"; fi
    else
        _ck PASS env.user "running as '$_me'"
    fi
    _bad=""
    for _p in "$CK_STATE" "$CK_TOOLBIN" "$CK_UNITDIR" "$CK_HOME" "$CK_UVTOOLS"; do
        _ck_writable_target "$_p" || _bad="$_bad $_p"
    done
    if [ -n "$_bad" ]; then
        _ck FAIL env.writable "not writable (read-only or foreign-owned):$_bad" \
            "make them writable for '$_me' (chown/chmod), then re-run ./install.sh"
        NEED_MANUAL=1
    else _ck PASS env.writable "state, tool, unit and runtime directories are writable"; fi
    if [ -d "$CK_STATE" ] && { [ -L "$CK_STATE" ] || [ ! -O "$CK_STATE" ]; }; then
        _ck FAIL env.state_dir "$CK_STATE is a symlink or owned by someone else" "remove it or fix its owner; the installer refuses to use it"
        NEED_MANUAL=1
    fi
    _lock="$CK_STATE/corvinos-setup.lock"
    if [ -d "$_lock" ]; then
        _lp="$(cat "$_lock/pid" 2>/dev/null || true)"
        if [ "$_lp" = "$$" ]; then
            _ck PASS env.lock "held by this run"
        elif [ -n "$_lp" ] && kill -0 "$_lp" 2>/dev/null; then
            _ck WARN env.lock "another install/update is running (pid $_lp) - results below may be transient"
        else
            _ck WARN env.lock "stale lock (owner pid ${_lp:-unknown} is gone) - the next ./install.sh run takes it over"
        fi
    else _ck PASS env.lock "no install/update running"; fi
    _kb="$(df -Pk "$CK_REPO" 2>/dev/null | awk 'NR==2 {print $4}')"
    if [ -n "$_kb" ] && [ "$_kb" -lt 2097152 ] 2>/dev/null; then
        _ck WARN env.disk "only $((_kb / 1024)) MB free on the checkout's filesystem - a rebuild needs about 2 GB"
    else _ck PASS env.disk "enough free disk space"; fi
}

# ── uv ───────────────────────────────────────────────────────────────────────
ck_uv() {
    if ! command -v uv >/dev/null 2>&1; then
        _ck FAIL uv.binary "uv is not on PATH" "./install.sh (bootstraps the pinned, SHA-256-verified uv)"
        NEED_UV=1; return
    fi
    if _uvv="$(_ck_to 20 uv --version 2>/dev/null)" && [ -n "$_uvv" ]; then
        _ck PASS uv.binary "$_uvv at $(command -v uv)"
    else
        _ck FAIL uv.binary "$(command -v uv) does not run (corrupt or truncated)" "./install.sh (re-bootstraps the pinned, SHA-256-verified uv)"
        NEED_UV=1
    fi
}

# ── the tool environment (venv + editable install + entry points) ────────────
ck_tool() {
    if [ ! -d "$CK_TOOL" ] || [ ! -f "$CK_TOOL/uv-receipt.toml" ] || [ ! -f "$CK_TOOL/pyvenv.cfg" ]; then
        _aside="$(ls -d "$CK_TOOL".aside-* 2>/dev/null | head -1)"
        _ck FAIL tool.env "no usable tool environment at $CK_TOOL (missing dir, receipt or pyvenv.cfg)${_aside:+; an interrupted rebuild left $_aside}" \
            "./install.sh (rebuilds it next to the old one and swaps; the old one is restored if the rebuild fails)"
        NEED_TOOL=1; return
    fi
    _ck PASS tool.env "$CK_TOOL"
    _py="$CK_TOOL/bin/python"
    if [ ! -x "$_py" ] || ! _ck_to 30 "$_py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
        _tgt="$(readlink "$_py" 2>/dev/null || true)"
        _ck FAIL tool.python "interpreter $_py does not run${_tgt:+ (symlink -> $_tgt${_tgt:+, target missing?})}" \
            "./install.sh (rebuilds the tool environment with a fresh managed Python)"
        NEED_TOOL=1; return
    fi
    _ck PASS tool.python "$("$_py" -c 'import sys; print("Python %d.%d.%d" % sys.version_info[:3])' 2>/dev/null)"
    _rec="$(sed -n 's/.*editable = "\([^"]*\)".*/\1/p' "$CK_TOOL/uv-receipt.toml" 2>/dev/null | head -1)"
    _rec_real="$(_ck_realdir "${_rec:-/nonexistent}" 2>/dev/null || true)"
    if [ -z "$_rec" ]; then
        _ck FAIL tool.editable "the receipt names no editable source (not an editable install of this checkout)" "./install.sh"
        NEED_TOOL=1
    elif [ "$_rec_real" != "$CK_REPO" ]; then
        _ck FAIL tool.editable "the install points at '$_rec' but this checkout is '$CK_REPO' (moved or renamed?)" \
            "./install.sh (re-points the editable install and the units at this checkout)"
        NEED_TOOL=1; NEED_UNITS=1
    else
        _src="$(cd / && _ck_to 30 "$_py" -c 'import importlib.util as u; s = u.find_spec("corvin_console"); print(s.origin if s else "")' 2>/dev/null || true)"
        case "$_src" in
            "$CK_REPO"/*) _ck PASS tool.editable "corvin_console resolves into this checkout" ;;
            *) _ck FAIL tool.editable "corvin_console resolves to '${_src:-nothing}', not into $CK_REPO" "./install.sh (reinstalls the editable package)"
               NEED_TOOL=1 ;;
        esac
    fi
    _miss=""
    for _e in corvinos-serve corvin-install corvin corvinos; do
        [ -x "$CK_TOOL/bin/$_e" ] || _miss="$_miss $CK_TOOL/bin/$_e"
        [ -x "$CK_TOOLBIN/$_e" ] || _miss="$_miss $CK_TOOLBIN/$_e"
    done
    if [ -n "$_miss" ]; then
        _ck FAIL tool.entrypoints "missing or not executable:$_miss" "./install.sh (reinstalls the package and its entry points)"
        NEED_TOOL=1
    else _ck PASS tool.entrypoints "corvinos-serve, corvin-install, corvin, corvinos present and executable"; fi
}

# ── Node.js runtime ──────────────────────────────────────────────────────────
ck_node() {
    _nb="$CK_HOME/node/bin"
    _want=""
    [ -f "$CK_REPO/.nvmrc" ] && _want="$(tr -d ' \n\r' < "$CK_REPO/.nvmrc" 2>/dev/null)"
    _want="${_want#v}"
    if [ ! -x "$_nb/node" ]; then
        _ck FAIL node.runtime "no local Node.js runtime at $_nb" "./install.sh (downloads the pinned Node.js, SHA-256-verified, swapped in atomically)"
        NEED_NODE=1; return
    fi
    _have="$(_ck_to 15 "$_nb/node" --version 2>/dev/null || true)"
    if [ -z "$_have" ]; then
        _ck FAIL node.runtime "$_nb/node does not run (corrupt)" "./install.sh (re-downloads the pinned Node.js)"
        NEED_NODE=1; return
    fi
    if [ -n "$_want" ] && [ "${_have#v}" != "$_want" ]; then
        _ck FAIL node.runtime "node $_have, this checkout pins v$_want" "./install.sh (installs the pinned version)"
        NEED_NODE=1; return
    fi
    if [ ! -x "$_nb/npm" ]; then
        _ck FAIL node.runtime "node $_have runs but npm is missing" "./install.sh (re-downloads the pinned Node.js)"
        NEED_NODE=1; return
    fi
    _ck PASS node.runtime "node $_have + npm at $_nb"
}

# ── the SPA build ────────────────────────────────────────────────────────────
ck_spa() {
    [ -f "$CK_SPA/package.json" ] || { _ck SKIP spa.dist "no web-next sources in this checkout"; return; }
    _idx="$CK_SPA/dist/index.html"
    if [ ! -f "$_idx" ]; then
        _ck FAIL spa.dist "$CK_SPA/dist/index.html is missing - the console would serve its 503 fallback page (healthz stays green)" \
            "./install.sh (rebuilds the console frontend, then restarts the console)"
        NEED_SPA=1; NEED_RESTART=1; return
    fi
    _entry="$(sed -n 's/.*src="\/console\/assets\/\(index-[^"]*\.js\)".*/\1/p' "$_idx" | head -1)"
    if [ -z "$_entry" ] || [ ! -s "$CK_SPA/dist/assets/$_entry" ]; then
        _ck FAIL spa.dist "dist/index.html names entry bundle '${_entry:-none}' which is not on disk (partial build)" \
            "./install.sh (rebuilds the console frontend, then restarts the console)"
        NEED_SPA=1; NEED_RESTART=1; return
    fi
    # A build older than its sources (code updated, dist/ kept) lacks the new pages:
    # a plugin is registered and its sidebar entry opens nothing.
    if [ -n "$(cd "$CK_SPA" && find src public index.html package.json package-lock.json vite.config.ts -type f -newer dist/index.html 2>/dev/null | head -n 1)" ]; then
        _ck FAIL spa.dist "the console frontend was built before the current sources - new pages are missing from it" \
            "./install.sh (rebuilds the console frontend, then restarts the console)"
        NEED_SPA=1; NEED_RESTART=1; return
    fi
    _ck PASS spa.dist "dist/index.html + $_entry present"
}

# ── runtime home: ownership, permissions, user data (reported, never touched) ─
ck_home() {
    if [ ! -d "$CK_HOME" ]; then _ck SKIP home.perms "no runtime home yet ($CK_HOME)"; return; fi
    _me="$(_ck_me)"
    _foreign="$(find "$CK_HOME" ! -user "$_me" -print 2>/dev/null | head -3)"
    if [ -n "$_foreign" ]; then
        _ck FAIL home.owner "files under $CK_HOME are not owned by '$_me' (e.g. $(printf '%s' "$_foreign" | tr '\n' ' '))" \
            "sudo chown -R '$_me' '$CK_HOME'  (./install.sh --repair runs it when sudo needs no password)"
        NEED_PERMS=1
    else _ck PASS home.owner "everything under the runtime home belongs to '$_me'"; fi
    _ro="$(find "$CK_HOME" -type d ! -perm -u+w -print 2>/dev/null | head -3)"
    if [ -n "$_ro" ]; then
        _ck FAIL home.writable "directories without owner-write: $(printf '%s' "$_ro" | tr '\n' ' ')" "./install.sh (chmod u+w on those directories; data is not touched)"
        NEED_PERMS=1
    else _ck PASS home.writable "runtime home directories are writable"; fi
    _bad=""
    for _t in "$CK_HOME"/tenants/*/global/tenant.corvin.yaml; do
        [ -f "$_t" ] || continue
        [ "$(_ck_mode "$_t")" = 600 ] || _bad="$_bad $_t($(_ck_mode "$_t"))"
    done
    if [ -n "$_bad" ]; then
        _ck FAIL home.tenant_yaml "tenant.corvin.yaml must be mode 600 or the gateway refuses it and every run fails:$_bad" "./install.sh (chmod 600; contents untouched)"
        NEED_PERMS=1
    else _ck PASS home.tenant_yaml "tenant.corvin.yaml files are mode 600"; fi
}

# The audit chain is an append-only compliance record: REPORT, never repair.
ck_audit() {
    _any=0
    for _c in "$CK_HOME"/tenants/*/global/forge/audit.jsonl; do
        [ -f "$_c" ] || continue
        _any=1
        _last="$(tail -n 1 "$_c" 2>/dev/null)"
        case "$_last" in
            ""|"{"*"}") _ck PASS audit.chain "$_c: last record is well-formed ($(wc -c < "$_c" | tr -d ' ') bytes; full verification runs at every boot)" ;;
            *) _ck FAIL audit.chain "$_c ends in a truncated or foreign record" \
                  "NOT repaired by design (append-only compliance record). Inspect it and run: voice-audit verify"
               NEED_MANUAL=1 ;;
        esac
    done
    [ "$_any" = 1 ] || _ck SKIP audit.chain "no audit chain written yet"
    # The boot tripwire verifies the whole chain on every start and logs what it finds (a
    # discontinuity is a permanent, non-fatal COMPLIANCE FINDING; a refused boot is fatal).
    # Read the CURRENT invocation's journal: report it, never touch the chain.
    if _ck_have_systemd && command -v journalctl >/dev/null 2>&1; then
        _inv="$(_ck_to 10 systemctl --user show -p InvocationID --value corvin-webui.service 2>/dev/null)"
        if [ -n "$_inv" ]; then _jl="$(_ck_to 15 journalctl --user "_SYSTEMD_USER_UNIT=corvin-webui.service" "_SYSTEMD_INVOCATION_ID=$_inv" --no-pager 2>/dev/null)"
        else _jl="$(_ck_to 15 journalctl --user -u corvin-webui -n 400 --no-pager 2>/dev/null)"; fi
        _cf="$(printf '%s\n' "$_jl" | grep -E 'COMPLIANCE FINDING|COMPLIANCE TRIPWIRE FAILED' | head -2 | cut -c1-300)"
        if [ -n "$_cf" ]; then
            _ck FAIL audit.findings "the console's boot tripwire reported: $(printf '%s' "$_cf" | tr '\n' ' ')" \
                "NOT repaired by design (the audit chain is an append-only compliance record, never rewritten). Investigate: journalctl --user -u corvin-webui | grep COMPLIANCE ; voice-audit verify"
            NEED_MANUAL=1
        fi
    fi
}

# ── services (systemd user units) ────────────────────────────────────────────
_ck_have_systemd() { [ "$(uname -s 2>/dev/null)" = Linux ] && command -v systemctl >/dev/null 2>&1 && _ck_to 10 systemctl --user show-environment >/dev/null 2>&1; }

_ck_unit() {  # _ck_unit NAME ID FLAG [expect_home]
    _uf="$CK_UNITDIR/$1.service"
    if [ ! -f "$_uf" ]; then
        _ck FAIL "$2_unit" "unit file $_uf is missing" "./install.sh (re-registers the unit; the old file, if any, is backed up first)"
        eval "$3=1"; return 1
    fi
    _exec="$(sed -n 's/^ExecStart=//p' "$_uf" | head -1)"
    case "$_exec" in "\""*) _bin="${_exec#\"}"; _bin="${_bin%%\"*}" ;; *) _bin="${_exec%% *}" ;; esac
    case "$_bin" in "/bin/bash"|"/bin/sh"|"/usr/bin/env"|"-"*) _bin="" ;; esac   # shell-wrapped units: nothing to resolve
    if [ -n "$_bin" ] && [ ! -x "$_bin" ]; then
        _ck FAIL "$2_unit" "ExecStart points at '$_bin', which does not exist or is not executable" "./install.sh (re-registers the unit with the current interpreter)"
        eval "$3=1"; return 1
    fi
    if [ "${4:-}" = home ]; then
        _uh="$(sed -n 's/^Environment="\{0,1\}CORVIN_HOME=\([^"]*\)"\{0,1\}$/\1/p' "$_uf" | head -1)"
        if [ -n "$_uh" ] && [ "$_uh" != "$CK_HOME" ]; then
            _ck FAIL "$2_unit" "unit pins CORVIN_HOME=$_uh but this checkout's runtime root is $CK_HOME (two audit chains would result)" "./install.sh (re-registers the unit)"
            eval "$3=1"; return 1
        fi
    fi
    _ck PASS "$2_unit" "$_uf -> ${_bin:-shell-wrapped command}"
    return 0
}

# ── autostart (the console must come back at boot / login on its own) ───────
# Operator rule: there is no opt-out in the installer (ADR-2350).
# Linux: systemd user unit, enabled (WantedBy=default.target) + linger, so it starts at
#        BOOT without a login; no systemd user session: an XDG autostart entry (login).
# macOS: LaunchAgent with RunAtLoad + KeepAlive, not disabled, loaded (starts at LOGIN).
# Windows: install.ps1 (a Scheduled Task at logon, a Startup-folder launcher as fallback).

# XDG autostart entry text for the console (the one place the expected content is defined;
# install.sh writes exactly this, the check compares against it).
_ck_serve_bin() {  # the tool directory's entry point; any corvinos-serve on PATH when that does not exist (yet)
    if [ -x "$CK_TOOLBIN/corvinos-serve" ]; then printf '%s' "$CK_TOOLBIN/corvinos-serve"
    else _sb="$(command -v corvinos-serve 2>/dev/null || true)"; printf '%s' "${_sb:-$CK_TOOLBIN/corvinos-serve}"; fi
}

ck_xdg_entry() {
    printf '[Desktop Entry]\nType=Application\nName=CorvinOS console\n'
    printf 'Comment=Starts the CorvinOS console at login (written by install.sh)\n'
    printf 'Exec=env "CORVIN_HOME=%s" "%s" --no-browser\n' "$CK_HOME" "$(_ck_serve_bin)"
    printf 'Terminal=false\nX-GNOME-Autostart-enabled=true\nX-Corvin-Managed=install.sh\n'
}

ck_linger() {
    _lu="$(_ck_me)"
    if ! command -v loginctl >/dev/null 2>&1; then
        _ck WARN svc.linger "loginctl not found - cannot tell whether the console starts at boot before anyone logs in (it still starts at login)"
        return
    fi
    if ! _ck_to 10 loginctl list-users >/dev/null 2>&1; then
        _ck WARN svc.linger "systemd-logind is not reachable - cannot tell whether the console starts at boot before anyone logs in (it still starts at login)"
        return
    fi
    _lg="$(_ck_to 10 loginctl show-user "$_lu" -p Linger 2>/dev/null | sed -n 's/^Linger=//p')"
    if [ "$_lg" = yes ]; then _ck PASS svc.linger "linger is on for '$_lu': the console starts at boot, before any login"
    else
        _ck FAIL svc.linger "linger is '${_lg:-off}' for '$_lu': the console only starts once somebody logs in after a reboot" "loginctl enable-linger $_lu (./install.sh does it)"
        NEED_LINGER=1
    fi
}

ck_xdg_autostart() {
    _xf="$CK_XDG_AUTOSTART"
    if [ ! -f "$_xf" ]; then
        _ck FAIL svc.autostart "no systemd user session here and no autostart entry $_xf - the console will not start by itself after a login" "./install.sh (writes the entry)"
        NEED_XDG=1; return
    fi
    if [ "$(ck_xdg_entry)" != "$(cat "$_xf" 2>/dev/null)" ]; then
        _ck FAIL svc.autostart "$_xf differs from what this install would write (checkout, CORVIN_HOME or the tool directory moved?)" "./install.sh (rewrites the entry; the old file is backed up first)"
        NEED_XDG=1; return
    fi
    if [ ! -x "$(_ck_serve_bin)" ]; then
        _ck FAIL svc.autostart "$_xf starts $(_ck_serve_bin), which does not exist" "./install.sh (re-installs the tool environment)"
        NEED_XDG=1; return
    fi
    _ck PASS svc.autostart "$_xf (starts the console at login; no systemd user session on this machine)"
}

ck_launchd() {
    _lid="$(id -u 2>/dev/null || echo 0)"
    if [ ! -f "$CK_PLIST" ]; then
        _ck FAIL svc.launchd_plist "LaunchAgent $CK_PLIST is missing - the console will not start at login" "./install.sh (re-registers the LaunchAgent; an old file is backed up first)"
        NEED_UNITS=1; return
    fi
    _lf="$(sed 's/^[[:space:]]*//' "$CK_PLIST" 2>/dev/null | tr -d '\n\r\t')"
    _lbad=""
    case "$_lf" in *"<key>RunAtLoad</key><true/>"*) ;; *) _lbad="no RunAtLoad=true (it would not start at login)" ;; esac
    case "$_lf" in *"<key>KeepAlive</key><true/>"*) ;; *) [ -n "$_lbad" ] || _lbad="no KeepAlive=true (a crashed console would stay down)" ;; esac
    _lprog="$(printf '%s' "$_lf" | sed -n 's#.*<key>Program</key><string>\([^<]*\)</string>.*#\1#p')"
    [ -n "$_lprog" ] || _lprog="$(printf '%s' "$_lf" | sed -n 's#.*<key>ProgramArguments</key><array><string>\([^<]*\)</string>.*#\1#p')"
    _lprog="$(printf '%s' "$_lprog" | sed 's/&amp;/\&/g; s/&lt;/</g; s/&gt;/>/g')"
    if [ -z "$_lbad" ] && [ -n "$_lprog" ] && [ ! -x "$_lprog" ]; then _lbad="it starts '$_lprog', which does not exist or is not executable"; fi
    _lh="$(printf '%s' "$_lf" | sed -n 's#.*<key>CORVIN_HOME</key><string>\([^<]*\)</string>.*#\1#p')"
    if [ -z "$_lbad" ] && [ -n "$_lh" ] && [ "$_lh" != "$CK_HOME" ]; then _lbad="it pins CORVIN_HOME=$_lh but this checkout's runtime root is $CK_HOME (two audit chains would result)"; fi
    if [ -n "$_lbad" ]; then
        _ck FAIL svc.launchd_plist "$CK_PLIST: $_lbad" "./install.sh (re-registers the LaunchAgent; the old file is backed up first)"
        NEED_UNITS=1
    else _ck PASS svc.launchd_plist "$CK_PLIST (RunAtLoad + KeepAlive, starts ${_lprog:-the console})"; fi
    if ! command -v launchctl >/dev/null 2>&1; then
        _ck WARN svc.launchd_loaded "launchctl not found - cannot tell whether the LaunchAgent is enabled and loaded"; return
    fi
    if _ck_to 10 launchctl print-disabled "gui/$_lid" 2>/dev/null | grep -E "\"$CK_LABEL\"[[:space:]]*=>[[:space:]]*(disabled|true)" >/dev/null 2>&1; then
        _ck FAIL svc.launchd_enabled "launchd has $CK_LABEL on its disabled list: the LaunchAgent is ignored at every login" "launchctl enable gui/$_lid/$CK_LABEL (./install.sh does it)"
        NEED_LAUNCHD_ENABLE=1; NEED_RESTART=1
    else _ck PASS svc.launchd_enabled "$CK_LABEL is not on launchd's disabled list"; fi
    if _ck_to 10 launchctl print "gui/$_lid/$CK_LABEL" >/dev/null 2>&1 || _ck_to 10 launchctl print "user/$_lid/$CK_LABEL" >/dev/null 2>&1; then
        _ck PASS svc.launchd_loaded "$CK_LABEL is loaded"
    else
        _ck FAIL svc.launchd_loaded "$CK_LABEL is not loaded in this session (it starts at the next login; the console is not supervised now)" "./install.sh (launchctl bootstrap)"
        NEED_RESTART=1
    fi
}

ck_units() {
    if [ "$(uname -s 2>/dev/null)" = Darwin ]; then ck_launchd; return; fi
    if ! _ck_have_systemd; then
        _ck SKIP svc.systemd "no systemd user session here (container, WSL1, other init, no login session) - units are not used"
        if [ "$(uname -s 2>/dev/null)" = Linux ]; then ck_xdg_autostart; fi
        return
    fi
    _ck PASS svc.systemd "systemd user session reachable"
    if _ck_unit corvin-webui svc.webui NEED_UNITS home; then
        _en="$(_ck_to 10 systemctl --user is-enabled corvin-webui.service 2>/dev/null || true)"
        if ! grep -q '^WantedBy=default.target' "$CK_UNITDIR/corvin-webui.service" 2>/dev/null; then
            _ck FAIL svc.webui_enabled "$CK_UNITDIR/corvin-webui.service has no [Install] WantedBy=default.target - it can never start by itself" "./install.sh (re-registers the unit; the old file is backed up first)"
            NEED_UNITS=1
        else
            case "$_en" in
                enabled|alias) _ck PASS svc.webui_enabled "corvin-webui.service is $_en (WantedBy=default.target)" ;;
                *) _ck FAIL svc.webui_enabled "corvin-webui.service is '${_en:-unknown}' - it will not come back after a reboot/login" "systemctl --user enable corvin-webui.service (./install.sh does it)"
                   NEED_ENABLE=1 ;;
            esac
        fi
        ck_linger
        _ac="$(_ck_to 10 systemctl --user is-active corvin-webui.service 2>/dev/null || true)"
        if [ "$_ac" = active ]; then _ck PASS svc.webui_active "corvin-webui.service is active"
        else
            _trip=0
            if command -v journalctl >/dev/null 2>&1; then
                _ck_to 15 journalctl --user -u corvin-webui -n 300 --no-pager 2>/dev/null | grep -q 'COMPLIANCE TRIPWIRE FAILED' && _trip=1
            fi
            if [ "$_trip" = 1 ]; then
                _ck FAIL svc.webui_active "corvin-webui is '$_ac' because the compliance tripwire refused the boot (audit chain / compliance mechanism)" \
                    "NOT repaired by design - read: journalctl --user -u corvin-webui | grep TRIPWIRE ; the audit chain is never rewritten"
                NEED_MANUAL=1
            else
                _ck FAIL svc.webui_active "corvin-webui.service is '${_ac:-unknown}'" "./install.sh (reset-failed + restart, then the same proof as a fresh install)"
                NEED_RESTART=1
            fi
        fi
    else
        ck_linger
    fi
    # Bridge / adapter units are the operator's to switch (`bridge stop` disables them on
    # purpose), so they are REPORTED, never force-enabled.
    _bn=0; _bbad=""
    for _bu in "$CK_UNITDIR"/corvin-voice-bridge-*.service; do
        [ -f "$_bu" ] || continue
        _bn=$((_bn + 1)); _bnm="$(basename "$_bu")"
        case "$(_ck_to 10 systemctl --user is-enabled "$_bnm" 2>/dev/null || true)" in enabled|alias) ;; *) _bbad="$_bbad $_bnm" ;; esac
    done
    if [ "$_bn" = 0 ]; then _ck SKIP svc.bridge_enabled "no bridge/adapter units registered"
    elif [ -n "$_bbad" ]; then _ck WARN svc.bridge_enabled "not enabled (will not start at boot):$_bbad - operator-managed (bridge stop disables them); enable with: systemctl --user enable$_bbad"
    else _ck PASS svc.bridge_enabled "$_bn bridge/adapter unit(s) enabled"; fi
    if _ck_unit corvin-watchdog svc.watchdog NEED_WATCHDOG; then
        _en="$(_ck_to 10 systemctl --user is-enabled corvin-watchdog.service 2>/dev/null || true)"
        _ac="$(_ck_to 10 systemctl --user is-active corvin-watchdog.service 2>/dev/null || true)"
        case "$_en" in enabled|enabled-runtime|static|alias) _ck PASS svc.watchdog_enabled "corvin-watchdog.service is $_en" ;;
            *) _ck FAIL svc.watchdog_enabled "corvin-watchdog.service is '${_en:-unknown}'" "./install.sh (re-runs scripts/setup.sh)"; NEED_WATCHDOG=1 ;; esac
        if [ "$_ac" = active ]; then _ck PASS svc.watchdog_active "corvin-watchdog.service is active"
        else _ck FAIL svc.watchdog_active "corvin-watchdog.service is '${_ac:-unknown}'" "./install.sh (re-runs scripts/setup.sh)"; NEED_WATCHDOG=1; fi
    fi
    _dups="$(ls "$CK_UNITDIR"/corvin-webui.service* "$CK_UNITDIR"/corvin-watchdog.service* 2>/dev/null | grep -v -E 'corvin-(webui|watchdog)\.service$' | tr '\n' ' ')"
    if [ -n "$_dups" ]; then _ck WARN svc.duplicates "stray unit copies beside the real ones: $_dups(not used by systemd; remove when sure)"
    else _ck PASS svc.duplicates "no duplicated unit files"; fi
}

# ── the console port and the HTTP surface ────────────────────────────────────
# Who listens on :8765?  prints "<pid>" or "-" (listening, owner unknown) or "" (free)
_ck_port_owner() {
    if command -v ss >/dev/null 2>&1; then
        _o="$(ss -H -ltnp "sport = :$CK_PORT" 2>/dev/null | head -1)"
        [ -n "$_o" ] || return 0
        printf '%s' "$_o" | sed -n 's/.*pid=\([0-9][0-9]*\).*/\1/p' | head -1 | grep . || echo "-"
        return 0
    fi
    if command -v lsof >/dev/null 2>&1; then
        _o="$(lsof -nP -iTCP:"$CK_PORT" -sTCP:LISTEN -t 2>/dev/null | head -1)"
        [ -n "$_o" ] && echo "$_o"
        return 0
    fi
    if [ -r /proc/net/tcp ]; then
        _hex="$(printf '%04X' "$CK_PORT")"
        _ino="$(awk -v h=":$_hex" '$4 == "0A" && index($2, h) { print $10; exit }' /proc/net/tcp 2>/dev/null)"
        [ -n "$_ino" ] || return 0
        for _f in /proc/[0-9]*/fd/*; do
            [ "$(readlink "$_f" 2>/dev/null)" = "socket:[$_ino]" ] && { _x="${_f#/proc/}"; echo "${_x%%/*}"; return 0; }
        done
        echo "-"
    fi
}
_ck_cmdline() { tr '\0' ' ' < "/proc/$1/cmdline" 2>/dev/null || ps -p "$1" -o command= 2>/dev/null || true; }

ck_port() {
    _own="$(_ck_port_owner)"
    if [ -z "$_own" ]; then _ck PASS port.$CK_PORT "free (nothing listens; the console is not running)"; return; fi
    _cmd=""; [ "$_own" != "-" ] && _cmd="$(_ck_cmdline "$_own")"
    case "$_cmd" in
        *corvin_gateway*|*corvin_console*|*corvinos-serve*|*corvin-serve*)
            _ck PASS port.$CK_PORT "held by the console (pid $_own)" ;;
        *)
            _ck FAIL port.$CK_PORT "held by a foreign process (pid $_own: ${_cmd:-owner not visible to this user}) - the console cannot bind it" \
                "stop that process (the installer never kills foreign processes) or free port $CK_PORT, then re-run ./install.sh"
            NEED_MANUAL=1 ;;
    esac
}

ck_http() {
    _code="$(_http_code "$CK_URL/console/" 2>/dev/null)"
    if [ -z "$_code" ] || [ "$_code" = 000 ]; then
        _ck FAIL http.console "nothing answers on $CK_URL/console/" "./install.sh (starts / restarts the console and proves it over HTTP)"
        NEED_RESTART=1; return
    fi
    _tmp="$(mktemp "${TMPDIR:-/tmp}/ck-shell.XXXXXX" 2>/dev/null)" || { _ck SKIP http.console "cannot create a temp file"; return; }
    _fetch "$CK_URL/console/" "$_tmp" 10 2>/dev/null || true
    _bundle="$(sed -n 's/.*src="\(\/console\/assets\/index-[^"]*\.js\)".*/\1/p' "$_tmp" 2>/dev/null | head -1)"
    rm -f "$_tmp"
    if [ "$_code" = 200 ] && [ -n "$_bundle" ]; then
        _ck PASS http.console "GET /console/ -> 200 with entry bundle $_bundle"
        if [ "$(_http_code "$CK_URL$_bundle")" = 200 ]; then _ck PASS http.bundle "entry bundle loads"
        else _ck FAIL http.bundle "entry bundle $_bundle does not load" "./install.sh (rebuilds the frontend and restarts the console)"; NEED_SPA=1; NEED_RESTART=1; fi
    else
        _ck FAIL http.console "GET /console/ -> HTTP $_code without an entry bundle (the 503 'build failed' fallback shell; healthz stays green)" \
            "./install.sh (rebuilds the frontend if needed, then restarts the console)"
        NEED_RESTART=1
        [ -f "$CK_SPA/dist/index.html" ] || NEED_SPA=1
    fi
    if [ "$(_http_code "$CK_URL/v1/console/healthz")" = 200 ]; then _ck PASS http.healthz "healthz 200"
    else _ck FAIL http.healthz "healthz does not answer 200" "./install.sh"; NEED_RESTART=1; fi
}

# ── shell rc hygiene (report only: the installer never edits a user's rc files) ──
ck_rc() {
    _dup=""
    for _f in .bashrc .bash_profile .profile .zshrc .zprofile; do
        [ -f "$HOME/$_f" ] || continue
        _d="$(grep -E '\.local/bin|\.cargo/bin|corvin|uv' "$HOME/$_f" 2>/dev/null | sed 's/^[ \t]*//' | sort | uniq -d | head -2 | tr '\n' ' ')"
        [ -n "$_d" ] && _dup="$_dup $_f: $_d"
    done
    if [ -n "$_dup" ]; then _ck WARN shell.rc_dupes "duplicated PATH/uv lines in rc files (harmless, never added twice by this installer):$_dup"
    else _ck PASS shell.rc_dupes "no duplicated PATH lines in shell rc files"; fi
}

# ── provisioning marker (written by install.sh once corvin-install exited 0) ─
ck_provision() {
    if [ -f "$CK_MARKER" ]; then _ck PASS provision.complete "provisioning completed ($CK_MARKER)"; return; fi
    if [ "$CK_FAIL" = 0 ] && [ -d "$CK_HOME" ]; then
        _ck PASS provision.complete "no completion marker (installed by an older installer) but every check passed - treated as complete"
        CK_ADOPT_MARKER=1
        return
    fi
    _ck FAIL provision.complete "provisioning (corvin-install --yes) never ran to completion on this checkout" \
        "./install.sh (re-runs corvin-install --yes, which is idempotent)"
    NEED_PROVISION=1
}

# ── python-side proof, only where an interpreter exists ──────────────────────
ck_verify() {
    _vp=""
    [ -x "$CK_TOOL/bin/python" ] && _ck_to 30 "$CK_TOOL/bin/python" -c 'pass' >/dev/null 2>&1 && _vp="$CK_TOOL/bin/python"
    [ -n "$_vp" ] || _vp="$(command -v python3 2>/dev/null || true)"
    if [ -z "$_vp" ] || [ ! -f "$CK_REPO/scripts/verify_install.py" ]; then
        _ck SKIP verify.proof "no Python interpreter available - the HTTP checks above are the proof"; return
    fi
    if [ -z "$(_http_code "$CK_URL/console/" 2>/dev/null)" ]; then _ck SKIP verify.proof "console not answering (see http.console)"; return; fi
    _dist=""; [ -f "$CK_SPA/dist/index.html" ] && _dist="$CK_SPA/dist"
    if _vo="$("$_vp" -I "$CK_REPO/scripts/verify_install.py" --url "$CK_URL" ${_dist:+--dist "$_dist"} --wait 5 2>&1)"; then
        _ck PASS verify.proof "scripts/verify_install.py: shell, bundle, local login + CSRF, API"
    else
        _ck FAIL verify.proof "scripts/verify_install.py failed: $(printf '%s' "$_vo" | grep '✗' | head -2 | tr '\n' ';')" "./install.sh"
        NEED_RESTART=1
    fi
}

# ck_all - every check, in dependency order.
ck_all() {
    ck_env; ck_uv; ck_tool; ck_node; ck_spa; ck_home; ck_audit; ck_units; ck_port; ck_http; ck_rc; ck_verify; ck_provision
}

# ck_summary - print the summary line and return the exit code (0 / 1).
ck_summary() {
    _x=0; [ "$CK_FAIL" -gt 0 ] && _x=1
    printf 'check: %s passed, %s failed, %s warnings -> exit %s\n' "$CK_PASS" "$CK_FAIL" "$CK_WARN" "$_x"
    return "$_x"
}

# Standalone: `sh scripts/install_check.sh [CHECKOUT]` (needs the install.sh helpers; define minimal ones).
case "${0##*/}" in
    install_check.sh)
        if ! command -v _http_code >/dev/null 2>&1; then
            _http_code() { if command -v curl >/dev/null 2>&1; then curl -s -o /dev/null -m 3 -w '%{http_code}' "$1" 2>/dev/null || true; fi; }
            _fetch() { curl -fsSL --max-time "${3:-300}" -o "$2" "$1"; }
        fi
        _here="$(cd "$(dirname "$0")/.." && pwd)"
        ck_init "${1:-$_here}" || { echo "check: cannot decide: $CK_WHY"; exit 2; }
        PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"; export PATH
        ck_all; ck_summary; exit $?
        ;;
esac
