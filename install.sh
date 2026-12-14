#!/bin/bash
# install.sh — CorvinOS installer for Linux and macOS.
# Detects an existing Claude Code CLI. It does NOT install one unless asked:
# pass --with-claude-code to download and run the vendor installer.
#
# Installs ONLY from a local CorvinOS checkout — there is no download mode.
#
# Usage:
#   git clone https://github.com/CorvinLabs/CorvinOS.git && cd CorvinOS
#   ./install.sh                                  # install from this checkout
#   sh install.sh --editable /path/to/CorvinOS    # install from another checkout
#   sh install.sh --with-claude-code              # also install the Claude Code CLI
#
# Written in POSIX sh (the shebang says bash, `sh install.sh` works too). It
# needs curl or wget and the usual coreutils, and bootstraps `uv` (a single
# static binary that also manages its own Python) - so NO system Python, NO pip
# and NO package manager are required. Helper scripts it calls
# (scripts/ensure-node.sh, scripts/install_repair.sh, scripts/setup.sh) and the
# optional Claude Code installer are bash scripts; the repair check and the
# Claude Code install are skipped with a notice when bash is absent.
#
# What it downloads: the pinned uv installer, Python packages (via uv), a
# Node.js runtime (scripts/ensure-node.sh) - and, ONLY with --with-claude-code,
# https://claude.ai/install.sh.
#
# Log and lock live in ${XDG_STATE_HOME:-$HOME/.local/state}/corvinos/ (mode
# 700), not in the world-writable /tmp: there another local user could
# pre-create the lock (blocking every install) or plant a symlink where the
# log is written.
#
# Supply-chain pins (2026-09-10 adversarial review, ADR-0666):
#   * uv    — PINNED. The installer script for exactly UV_PIN_VERSION is fetched
#             from the immutable GitHub release asset, its SHA-256 is verified
#             against UV_INSTALLER_SHA256 below BEFORE it runs, and that script
#             in turn verifies the uv binary it downloads against its own
#             embedded checksums. No `curl | sh` of a moving target.
#   * corvinos — installed EDITABLE from the local checkout; never fetched
#             from an index.
#   * claude — OPT-IN (--with-claude-code). NOT pinned and NOT checksummed:
#             https://claude.ai/install.sh is a moving target that this script
#             cannot verify, which is why it never runs by default. Until
#             2026-11-19 it was fetched and executed on every install unless
#             --no-claude-code was given.
set -eu

PKG="${CORVIN_PKG:-corvinos}"
UV_PIN_VERSION="0.12.9"
UV_INSTALLER_URL="https://github.com/astral-sh/uv/releases/download/${UV_PIN_VERSION}/uv-installer.sh"
UV_INSTALLER_SHA256="222e006c0fe4a0d793031833e469b21df72311f4e3526ffecca0e19e6dfabc32"

# A relative XDG_STATE_HOME is invalid (XDG Base Directory spec) and is ignored:
# it would put the lock under whatever directory each script happens to run in.
case "${XDG_STATE_HOME:-}" in ""|/*) ;; *) echo "  ! ignoring XDG_STATE_HOME='$XDG_STATE_HOME' (not an absolute path) - using \$HOME/.local/state" >&2; unset XDG_STATE_HOME ;; esac
STATE_DIR="${XDG_STATE_HOME:-${HOME:-}/.local/state}/corvinos"
INSTALL_LOG="${CORVIN_INSTALL_LOG:-$STATE_DIR/corvinos-install.log}"
OPEN_LAN=0
EDITABLE=""
WITH_CLAUDE=0
FORCE_AUTOSTART=0
ALWAYS_ON=0
PRESET=""
CORVIN_REPO_URL="https://github.com/CorvinLabs/CorvinOS"

# ─────────────────────────────────────────────────────────────────────────────
# Styling utilities
# ─────────────────────────────────────────────────────────────────────────────
_bold()  { printf '\033[1m%s\033[0m' "$*"; }
_green() { printf '\033[32m%s\033[0m' "$*"; }
_red()   { printf '\033[31m%s\033[0m' "$*"; }
_yellow(){ printf '\033[33m%s\033[0m' "$*"; }
_dim()   { printf '\033[2m%s\033[0m' "$*"; }
die() { printf '%s %s\n' "$(_red 'Error:')" "$*" >&2; exit 1; }

_await() {
    _aw_msg="$1"; shift
    printf '  %s %s ' "$(_dim '⏳')" "$_aw_msg"
    printf '\n=== %s: %s ===\n' "$(date '+%Y-%m-%dT%H:%M:%S' 2>/dev/null || echo now)" "$_aw_msg" >>"$INSTALL_LOG" 2>/dev/null || true
    "$@" </dev/null >>"$INSTALL_LOG" 2>&1 &
    _aw_pid=$!
    while kill -0 "$_aw_pid" 2>/dev/null; do printf '.'; sleep 1; done
    if wait "$_aw_pid"; then _aw_pid=""; printf ' %s\n' "$(_green '✓')"; return 0
    else _aw_pid=""; printf ' %s  %s\n' "$(_yellow '⚠')" "$(_dim "(details: $INSTALL_LOG)")"; return 1; fi
}

# _kill_tree PID - end a background step and everything it started. A step run
# with "&" from a non-interactive sh ignores SIGINT, and a TERM sent to this
# script alone never reaches it: after Ctrl-C the script exited, released its
# lock, and the step (git fetch, uv sync, npm build) kept writing the tree.
_tree_pids() {  # PID and its descendants, parents first
    printf '%s\n' "$1"
    for _tp_c in $(pgrep -P "$1" 2>/dev/null || ps -A -o pid= -o ppid= 2>/dev/null | awk -v p="$1" '$2 == p { print $1 }'); do
        _tree_pids "$_tp_c"
    done
}
_kill_tree() {
    _kt_all="$(_tree_pids "$1")"
    for _kt_p in $_kt_all; do kill -TERM "$_kt_p" 2>/dev/null || true; done
    _kt_w=0
    while [ "$_kt_w" -lt 10 ]; do
        _kt_alive=0
        for _kt_p in $_kt_all; do kill -0 "$_kt_p" 2>/dev/null && _kt_alive=1; done
        [ "$_kt_alive" = 0 ] && return 0
        sleep 1; _kt_w=$((_kt_w + 1))
    done
    for _kt_p in $_kt_all; do kill -KILL "$_kt_p" 2>/dev/null || true; done
    return 0
}
# _on_signal CODE - INT/TERM: stop the running background step, THEN leave.
_on_signal() {
    trap '' INT TERM
    if [ -n "${_aw_pid:-}" ] && kill -0 "$_aw_pid" 2>/dev/null; then _kill_tree "$_aw_pid"; fi
    exit "$1"
}

_sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | awk '{print $1}'
    elif command -v shasum >/dev/null 2>&1; then shasum -a 256 "$1" | awk '{print $1}'
    elif command -v openssl >/dev/null 2>&1; then openssl dgst -sha256 "$1" | awk '{print $NF}'
    else echo ""; fi
}

# Phase 0 accepts a system that has ONLY wget (no curl). Every later HTTP use
# in this script goes through these two helpers, so that system is not failed
# at the end by a probe that silently printed nothing (2026-10-21, round 2:
# `_console_code` was curl-only — on a wget-only box the console came up and
# install.sh still exited 2 "did not come up", and the Claude Code download
# was skipped as "install failed").
_fetch() {  # _fetch URL DEST [max-seconds]
    if command -v curl >/dev/null 2>&1; then curl -fsSL --connect-timeout 20 --max-time "${3:-300}" -o "$2" "$1"
    elif command -v wget >/dev/null 2>&1; then wget -qO "$2" -T "${3:-300}" "$1"
    else return 1; fi
}
_http_code() {  # _http_code URL — the HTTP status, or "" when nothing answers
    if command -v curl >/dev/null 2>&1; then
        curl -s -o /dev/null --connect-timeout 3 -m 3 -w '%{http_code}' "$1" 2>/dev/null || true
    elif command -v wget >/dev/null 2>&1; then
        wget -q -T 3 -t 1 --server-response -O /dev/null "$1" 2>&1 | awk '/^  HTTP\//{c=$2} END{printf "%s", c}'
    fi
}

# ─────────────────────────────────────────────────────────────────────────────
# Argument parsing
# ─────────────────────────────────────────────────────────────────────────────
while [ $# -gt 0 ]; do
    case "$1" in
        -e|--editable)
            [ $# -lt 2 ] && die "--editable requires a path argument"
            EDITABLE="$2"; shift 2 ;;
        --autostart)
            FORCE_AUTOSTART=1; shift ;;
        --always-on)
            FORCE_AUTOSTART=1; ALWAYS_ON=1; shift ;;
        --preset)
            [ $# -lt 2 ] && die "--preset requires an argument (minimal|standard|advanced)"
            PRESET="$2"; shift 2 ;;
        --lan)
            OPEN_LAN=1; shift ;;
        --with-claude-code)
            WITH_CLAUDE=1; shift ;;
        --no-claude-code)
            # The default since 2026-11-19; still accepted so old command lines keep working.
            WITH_CLAUDE=0; shift ;;
        *)
            die "Unknown argument: $1
Usage: $0 [--editable|-e <path>] [--autostart] [--always-on] [--lan] [--preset {minimal|standard|advanced}] [--with-claude-code]" ;;
    esac
done

if [ -n "$EDITABLE" ]; then
    [ -d "$EDITABLE" ] || die "Editable path does not exist: $EDITABLE"
    EDITABLE="$(cd "$EDITABLE" && pwd)"
fi

# The source is always a local checkout: --editable PATH, else the checkout
# this script sits in. Decided before anything is downloaded, so a run outside
# a checkout fails in the first second instead of after the uv/Node bootstrap.
_is_checkout() { [ -f "$1/.corvin_repo" ] && [ -f "$1/pyproject.toml" ]; }
_not_a_checkout() {
    die "$1
CorvinOS installs only from a local clone of the repository:
  git clone ${CORVIN_REPO_URL}.git
  cd CorvinOS
  ./install.sh"
}
if [ -n "$EDITABLE" ]; then
    _is_checkout "$EDITABLE" || _not_a_checkout "Not a CorvinOS checkout (missing .corvin_repo or pyproject.toml): $EDITABLE"
else
    _script_dir=""
    # A symlink to install.sh (ln -s .../CorvinOS/install.sh ~/bin/corvin-install-sh) is followed
    # to the checkout it points into; readlink without -f is on Linux, busybox and macOS alike.
    _script_path="$0"; _sl_n=0
    while [ -h "$_script_path" ] && [ "$_sl_n" -lt 20 ]; do
        _sl_t="$(readlink "$_script_path" 2>/dev/null)" || break
        case "$_sl_t" in
            /*) _script_path="$_sl_t" ;;
            *)  case "$_script_path" in */*) _script_path="${_script_path%/*}/$_sl_t" ;; *) _script_path="$_sl_t" ;; esac ;;
        esac
        _sl_n=$((_sl_n + 1))
    done
    # Parameter expansion, not dirname: this runs before PATH is set up.
    case "$_script_path" in
        */install.sh) _script_dir="$(cd "${_script_path%/*}" 2>/dev/null && pwd || true)" ;;
        install.sh)   _script_dir="$(pwd)" ;;
        */*)          _script_dir="$(cd "${_script_path%/*}" 2>/dev/null && pwd || true)" ;;
    esac
    if [ -n "$_script_dir" ] && _is_checkout "$_script_dir"; then
        EDITABLE="$_script_dir"
    else
        _not_a_checkout "install.sh must be run from inside a CorvinOS checkout (or pass --editable <checkout>)."
    fi
fi

if [ -n "$PRESET" ]; then
    case "$PRESET" in
        minimal|standard|advanced) ;;
        *) die "Invalid preset: $PRESET. Must be one of: minimal, standard, advanced" ;;
    esac
fi

printf '\n%s — self-hosted, local-first AI operating system\n\n' "$(_bold 'CorvinOS installer')"

# Can this machine install CorvinOS at all (libc, CPU, tar/gzip, HOME)? Decided before anything
# is downloaded; the message names the fix. POSIX sh, so it also runs where bash is missing.
if [ -f "$EDITABLE/scripts/install_preflight.sh" ]; then
    sh "$EDITABLE/scripts/install_preflight.sh" || die "this system cannot install CorvinOS (see above)."
fi

# One installer/updater at a time: two concurrent `uv tool install --force`
# runs corrupt the tool venv, two SPA builds race on dist/. mkdir is atomic on
# every filesystem (flock is not on macOS). The lock records its owner's PID:
# a lock whose owner is gone (killed run, reboot) is stale and taken over —
# otherwise it would block every later install AND keep the watchdog, which
# stands down while the lock is held, silent forever. Older than 2 h: stale.
#
# The lock (and the log) live in a per-user state directory, mode 700 - see the
# header. update.sh uses the same path.
LOCK_DIR="$STATE_DIR/corvinos-setup.lock"
_prepare_state_dir() {
    [ -n "${XDG_STATE_HOME:-}" ] || [ -n "${HOME:-}" ] || return 1
    ( umask 077 && mkdir -p "$STATE_DIR" ) 2>/dev/null || return 1
    chmod 700 "$STATE_DIR" 2>/dev/null || true
    # Refuse a state directory that is a symlink or owned by someone else.
    [ -d "$STATE_DIR" ] && [ ! -L "$STATE_DIR" ] && [ -O "$STATE_DIR" ]
}
_take_lock() {
    if mkdir "$LOCK_DIR" 2>/dev/null; then echo $$ >"$LOCK_DIR/pid"; return 0; fi
    _lk_pid="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
    if [ -z "$_lk_pid" ]; then sleep 1; _lk_pid="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"; fi
    if [ -z "$_lk_pid" ] || ! kill -0 "$_lk_pid" 2>/dev/null \
       || [ -n "$(find "$LOCK_DIR" -maxdepth 0 -mmin +120 2>/dev/null)" ]; then
        rm -rf "$LOCK_DIR"
        mkdir "$LOCK_DIR" 2>/dev/null && echo $$ >"$LOCK_DIR/pid" && return 0
    fi
    return 1
}
# No coreutils on PATH at all → no lock (the checks below then report what
# is actually missing, instead of a phantom "another install is running").
if command -v mkdir >/dev/null 2>&1 && command -v rm >/dev/null 2>&1; then
    _prepare_state_dir || die "cannot create a private state directory at $STATE_DIR (set XDG_STATE_HOME or HOME to a directory you own)."
    _take_lock || die "another CorvinOS install/update is running (lock: $LOCK_DIR, pid $(cat "$LOCK_DIR/pid" 2>/dev/null))."
    # A signal must END the run: a handler that only removes the lock returns
    # into the script, which then carries on without it. exit runs the EXIT trap.
    trap 'rm -rf "$LOCK_DIR"' EXIT
    # The background step of _await is stopped first (see _kill_tree).
    trap '_on_signal 130' INT
    trap '_on_signal 143' TERM
fi

# Corporate networks (Citrix, Zscaler, TLS-inspecting proxies) re-sign HTTPS
# with a company CA that only the OS trust store knows. uv and git honour the
# system store with these; harmless where no proxy exists.
export UV_NATIVE_TLS="${UV_NATIVE_TLS:-1}"
# One CA bundle / proxy spelling reaches curl, git, uv and Node alike (scripts/install_netenv.sh).
[ -f "$EDITABLE/scripts/install_netenv.sh" ] && . "$EDITABLE/scripts/install_netenv.sh"

# ─────────────────────────────────────────────────────────────────────────────
# Phase 0: Ensure curl/wget for downloads
# ─────────────────────────────────────────────────────────────────────────────
_curl_hint="  Debian/Ubuntu: sudo apt-get install curl    Fedora/RHEL: sudo dnf install curl    Alpine: apk add curl
  Arch: sudo pacman -S curl    openSUSE: sudo zypper install curl"
if ! command -v curl >/dev/null 2>&1 && ! command -v wget >/dev/null 2>&1; then
    echo "  Installing curl (required for downloads) ..."
    if command -v apt-get >/dev/null 2>&1; then
        if [ "$(id -u 2>/dev/null || echo 1)" = "0" ]; then
            { apt-get update >/dev/null 2>&1 && apt-get install -y curl >/dev/null 2>&1; } || true
        else
            { command -v sudo >/dev/null 2>&1 && sudo -n apt-get update >/dev/null 2>&1 && sudo -n apt-get install -y curl >/dev/null 2>&1; } || true
        fi
    elif command -v brew >/dev/null 2>&1; then
        brew install curl >/dev/null 2>&1 || true
    else
        die "curl or wget not found. Install one and re-run:
$_curl_hint"
    fi
fi
command -v curl >/dev/null 2>&1 || command -v wget >/dev/null 2>&1 \
    || die "curl or wget is still not available. Install one and re-run:
$_curl_hint"

# ─────────────────────────────────────────────────────────────────────────────
# Phase 1: Bootstrap uv (brings its own Python)
# ─────────────────────────────────────────────────────────────────────────────
if ! command -v uv >/dev/null 2>&1; then
    echo "  Bootstrapping the uv ${UV_PIN_VERSION} runtime (brings its own Python) ..."
    _uv_tmp="$(mktemp "${TMPDIR:-/tmp}/uv-installer.XXXXXX")" || die "mktemp failed"
    _fetch "$UV_INSTALLER_URL" "$_uv_tmp" 300 \
        || { rm -f "$_uv_tmp"; die "could not download $UV_INSTALLER_URL (need curl or wget and network access)"; }
    _uv_sum="$(_sha256_of "$_uv_tmp")"
    [ -n "$_uv_sum" ] || { rm -f "$_uv_tmp"; die "no sha256sum/shasum/openssl available to verify the uv installer"; }
    if [ "$_uv_sum" != "$UV_INSTALLER_SHA256" ]; then
        rm -f "$_uv_tmp"
        die "uv installer checksum mismatch (expected $UV_INSTALLER_SHA256, got $_uv_sum) — refusing to run it"
    fi
    sh "$_uv_tmp"
    rm -f "$_uv_tmp"
fi
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
command -v uv >/dev/null 2>&1 || die "uv is not on PATH after install. Open a new terminal and re-run."
echo "  uv $(uv --version 2>/dev/null | awk '{print $2}') — $(_green OK)"

# ─────────────────────────────────────────────────────────────────────────────
# Phase 1b: Claude Code detection & installation (optional, Production Ready)
# ─────────────────────────────────────────────────────────────────────────────
# Detection always runs. Installation is opt-in (--with-claude-code): the vendor
# installer is an unpinned, unverifiable download that executes as this user.
CLAUDE_CODE_PATH=""
if command -v claude >/dev/null 2>&1; then
    CLAUDE_CODE_PATH="$(command -v claude)"
    echo "  Claude Code found at $CLAUDE_CODE_PATH — $(_green OK)"
elif [ "$WITH_CLAUDE" != "1" ]; then
    printf '  %s Claude Code not found — not installed (the console chat needs it).\n' "$(_yellow '⚠')"
    printf '    Install it yourself (https://claude.ai/install.sh) or re-run with --with-claude-code.\n'
else
    echo "  Claude Code not found — installing it (--with-claude-code) ..."
    # The official installer is a bash script (`#!/bin/bash`, arrays, `[[`):
    # under `sh` (dash on Debian/Ubuntu) it dies at line 9 with a syntax error.
    if ! command -v bash >/dev/null 2>&1; then
        printf '  %s bash not found — Claude Code not installed; chat needs it (https://claude.ai/install.sh).\n' "$(_yellow '⚠')"
    else
        _claude_install_sh="$(mktemp "${TMPDIR:-/tmp}/claude-install.XXXXXX")" || die "mktemp failed"
        if _fetch "https://claude.ai/install.sh" "$_claude_install_sh" 60 2>/dev/null \
           && _await "Installing Claude Code" bash "$_claude_install_sh"; then
            export PATH="$HOME/.local/bin:$HOME/.claude/local:$PATH"
            CLAUDE_CODE_PATH="$(command -v claude 2>/dev/null || true)"
            [ -n "$CLAUDE_CODE_PATH" ] || printf '  %s Claude Code installed but not on PATH yet — open a new terminal later.\n' "$(_yellow '⚠')"
        else
            printf '  %s Claude Code install failed — continuing; chat needs it (https://claude.ai/install.sh).\n' "$(_yellow '⚠')"
        fi
        rm -f "$_claude_install_sh"
    fi
fi

# ─────────────────────────────────────────────────────────────────────────────
# Phase 1a: Source tree — the local checkout resolved right after arg parsing
# ─────────────────────────────────────────────────────────────────────────────
_retry() {  # _retry N cmd… — exponential backoff 2,4,8 s
    _rt_n="$1"; shift; _rt_i=1; _rt_wait=2
    while :; do
        "$@" && return 0
        [ "$_rt_i" -ge "$_rt_n" ] && return 1
        printf '  %s attempt %s/%s failed — retrying in %ss\n' "$(_yellow '↻')" "$_rt_i" "$_rt_n" "$_rt_wait" >&2
        sleep "$_rt_wait"; _rt_i=$((_rt_i + 1)); _rt_wait=$((_rt_wait * 2))
    done
}

echo "  Source: local checkout ($EDITABLE)"
REPO_DIR="$EDITABLE"

# ONE runtime root. The Python side resolves CORVIN_HOME to <checkout>/.corvin
# (corvinOS/shared/paths.py) and bakes it into the services; the shell side
# (ensure-node.sh, setup.sh) defaulted to ~/.corvin — so a fresh install had
# two roots, with the Node runtime and a second audit chain in the wrong one
# (2026-10-21, F10). Resolve it once here, the same way, for every child.
export CORVIN_HOME="${CORVIN_HOME:-$REPO_DIR/.corvin}"
echo "  Runtime root: $CORVIN_HOME"

# ─────────────────────────────────────────────────────────────────────────────
# Phase 1b: Bootstrap local Node.js runtime (self-contained, no sudo)
# ─────────────────────────────────────────────────────────────────────────────
if [ -f "${REPO_DIR}/scripts/ensure-node.sh" ]; then
    echo "  Bootstrapping local Node.js runtime ..."
    if ! _retry 2 bash "${REPO_DIR}/scripts/ensure-node.sh"; then
        echo "  Node.js bootstrap failed — falling back to system Node.js"
    fi
fi
# ensure-node.sh runs in a child process, so its PATH export dies with it.
# Export the local runtime here, or corvin-install's console step reports
# "npm not found", skips the SPA build and the console serves a 503 page.
_corvin_node_bin="${CORVIN_HOME:-$HOME/.corvin}/node/bin"
if [ -x "${_corvin_node_bin}/npm" ]; then
    export PATH="${_corvin_node_bin}:$PATH"
fi

# ─────────────────────────────────────────────────────────────────────────────
# Phase 1c: Cross-platform compatibility check (ADR-0666 supplement)
# ─────────────────────────────────────────────────────────────────────────────
REPAIR_SCRIPT="$REPO_DIR/scripts/install_repair.sh"
if [ -f "$REPAIR_SCRIPT" ] && ! command -v bash >/dev/null 2>&1; then
    # install_repair.sh is a bash script. Without bash the check cannot run;
    # calling it anyway made `bash: not found` read as "platform issues
    # detected" and ended the install in a repair that could never succeed.
    printf '  %s bash not found — cross-platform compatibility check skipped.\n' "$(_yellow '⚠')"
elif [ -f "$REPAIR_SCRIPT" ]; then
    echo "  Checking cross-platform compatibility (operator→corvin_operator rename) ..."
    if ! bash "$REPAIR_SCRIPT" --diagnose >/dev/null 2>&1; then
        printf '  %s Platform issues detected. Attempting repair...\n' "$(_yellow '⚠')"
        if bash "$REPAIR_SCRIPT" --repair; then
            printf '  %s Platform issues fixed.\n' "$(_green '✓')"
        else
            die "Platform compatibility repair failed. Please run manually: bash $REPAIR_SCRIPT --repair --force"
        fi
    fi
fi

# ─────────────────────────────────────────────────────────────────────────────
# Phase 2: Install CorvinOS via uv
# ─────────────────────────────────────────────────────────────────────────────
# Self-healing: a half-written tool venv (killed install, AV lock, full disk)
# makes every later `uv tool install` fail on the broken receipt — the second
# attempt removes the venv first; the third also drops uv's cache.
_uv_install() {
    uv tool install --force --python ">=3.11,<3.15" --editable "${EDITABLE}[browser]"
}
_uv_install_healing() {
    _uv_install && return 0
    printf '  %s install failed — removing the tool environment and retrying\n' "$(_yellow '↻')"
    # An empty `uv tool dir` would make the path "/$PKG": guard the directory before the rm.
    _uv_dir="$(uv tool dir 2>/dev/null)"
    uv tool uninstall "$PKG" >/dev/null 2>&1 || { [ -n "$_uv_dir" ] && rm -rf "${_uv_dir:?}/$PKG"; }
    _uv_install && return 0
    printf '  %s retrying once more with a clean uv cache\n' "$(_yellow '↻')"
    uv cache clean "$PKG" >/dev/null 2>&1 || true
    _uv_install
}
_await "Installing CorvinOS from $EDITABLE" _uv_install_healing \
    || die "uv tool install failed — details: $INSTALL_LOG"
uv tool update-shell >/dev/null 2>&1 || true
_uv_bin="$(uv tool dir --bin 2>/dev/null || echo "$HOME/.local/bin")"
export PATH="$_uv_bin:$PATH"

command -v corvinos-serve >/dev/null 2>&1 \
    || die "install succeeded but 'corvinos-serve' is not on PATH — open a new terminal and retry"


# ─────────────────────────────────────────────────────────────────────────────
# Phase 3: Setup voice & services (STT/TTS provisioning)
# ─────────────────────────────────────────────────────────────────────────────
# Always unattended (--yes): every dependency decision is made automatically.
# Bridges, tokens and API keys are configured afterwards in the console
# (Settings → Bridges) or by re-running `corvin-install` as a wizard.
if command -v corvin-install >/dev/null 2>&1; then
    echo "  Provisioning dependencies, voice (STT + TTS) and services ..."; echo ""
    corvin-install --yes || printf '  %s Provisioning did not fully complete — re-run later with: %s\n' \
        "$(_yellow '⚠')" "$(_bold 'corvin-install --yes')"
fi

# ─────────────────────────────────────────────────────────────────────────────
# Phase 3a: Preset setup (optional configuration)
# ─────────────────────────────────────────────────────────────────────────────
if [ -n "$PRESET" ]; then
    echo ""
    echo "  Configuring preset: $PRESET ..."
    if command -v corvin-preset-setup >/dev/null 2>&1; then
        corvin-preset-setup "$PRESET" --quiet || printf '  %s Could not set preset (will use default "standard")\n' "$(_yellow '⚠')"
    else
        printf '  %s corvin-preset-setup not found (preset not configured, will use default)\n' "$(_yellow '⚠')"
    fi
fi

# ─────────────────────────────────────────────────────────────────────────────
# Phase 3d: Watchdog setup (systemd service installation) [ADR-0867]
# ─────────────────────────────────────────────────────────────────────────────
echo ""
echo "  Setting up watchdog service (health monitoring) ..."
SETUP_SCRIPT="${REPO_DIR}/scripts/setup.sh"

# The watchdog is a systemd user unit. macOS (launchd keeps the console alive
# itself, KeepAlive in the LaunchAgent) and a Linux without a user session
# have nothing to register — until 2026-10-21 setup.sh then failed on
# `systemctl` and every such install printed "Watchdog setup encountered an
# error" for a non-error.
if ! { command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; }; then
    printf '  %s No systemd user session here — the watchdog is not needed (launchd / the init system keeps the console alive).\n' "$(_dim 'ℹ')"
elif [ -f "$SETUP_SCRIPT" ]; then
    # Started now, not "at next login": it stands down while this script holds
    # the setup lock, then guards the console from the first minute on.
    if bash "$SETUP_SCRIPT"; then
        printf '  %s Watchdog service installed and running.\n' "$(_green '✓')"
    else
        printf '  %s Watchdog setup encountered an error — continuing anyway.\n' "$(_yellow '⚠')"
    fi
else
    printf '  %s Watchdog setup script not found at %s (skipping)\n' "$(_dim 'ℹ')" "$SETUP_SCRIPT"
fi

# ─────────────────────────────────────────────────────────────────────────────
# Phase 3b: Always-on mode (optional, survives reboot)
# ─────────────────────────────────────────────────────────────────────────────
if [ "$ALWAYS_ON" = "1" ]; then
    echo ""
    echo "  Setting up always-on mode (survives reboot with no login) ..."
    CORVIN_SERVICE_BIN="$(command -v corvin-service 2>/dev/null || true)"
    [ -n "$CORVIN_SERVICE_BIN" ] || CORVIN_SERVICE_BIN="corvin-service"
    if command -v sudo >/dev/null 2>&1; then
        if sudo "$CORVIN_SERVICE_BIN" install; then
            printf '  %s Always-on mode active.\n' "$(_green '✓')"
        else
            printf '  %s Could not enable always-on mode automatically.\n    Run manually: %s\n' \
                "$(_yellow '⚠')" "$(_bold "sudo $CORVIN_SERVICE_BIN install")"
        fi
    else
        printf '  %s sudo not found — run as root manually: %s\n' \
            "$(_yellow '⚠')" "$(_bold "$CORVIN_SERVICE_BIN install")"
    fi
fi

# ─────────────────────────────────────────────────────────────────────────────
# Phase 3c: Firewall configuration (Linux ufw, optional)
# ─────────────────────────────────────────────────────────────────────────────
if [ "$OPEN_LAN" = "1" ] && [ "$(uname -s 2>/dev/null || echo unknown)" = "Linux" ] && command -v ufw >/dev/null 2>&1; then
    if ufw status 2>/dev/null | grep -q "Status: active"; then
        if ufw allow 8765/tcp comment "CorvinOS console/A2A" >/dev/null 2>&1; then
            printf '  %s ufw: allowed inbound TCP 8765 for pairing with devices on this network.\n' "$(_green '✓')"
        else
            printf '  %s ufw is active but this account cannot add rules — if pairing with another device on your network shows the peer as "unreachable", run: %s\n' \
                "$(_yellow '⚠')" "$(_bold 'sudo ufw allow 8765/tcp')"
        fi
    fi
elif [ "$OPEN_LAN" != "1" ]; then
    printf '  %s Firewall untouched (console listens on 127.0.0.1). For A2A pairing over your LAN re-run with %s or open TCP 8765 yourself.\n' \
        "$(_dim 'ℹ')" "$(_bold '--lan')"
fi

# ─────────────────────────────────────────────────────────────────────────────
# Phase 4: Start console server & launch browser
# ─────────────────────────────────────────────────────────────────────────────
# "Up" means the SPA answers 200 on /console/ — not merely /healthz. A console
# that booted while web-next/dist/ was empty keeps serving the 503 "build
# failed" fallback until it is restarted, even after the build lands, and its
# healthz stays green the whole time.
CONSOLE_URL="http://localhost:8765/console/"
HEALTHZ_URL="http://localhost:8765/v1/console/healthz"
SERVER_PID=""
USE_SYSTEMD=0
if [ "$(uname -s 2>/dev/null)" = "Linux" ] && command -v systemctl >/dev/null 2>&1 \
   && systemctl --user cat corvin-webui.service >/dev/null 2>&1; then
    USE_SYSTEMD=1
fi

_console_code() { _http_code "$CONSOLE_URL"; }
# macOS: corvin-install registered a LaunchAgent (RunAtLoad + KeepAlive) for
# the console. Killing its child and starting a second corvinos-serve here made
# launchd respawn the first one and the two fight for the port — restart it
# through launchd instead, as update.sh does.
_launchd_webui() {
    [ "$(uname -s 2>/dev/null)" = "Darwin" ] && [ -f "$HOME/Library/LaunchAgents/com.corvin.webui.plist" ]
}

_wait_console() {
    _wc_i=0
    printf '  %s waiting for the console ' "$(_dim '⏳')"
    while [ "$_wc_i" -lt "$1" ]; do
        _wc_code="$(_console_code)"
        if [ "$_wc_code" = "200" ]; then printf ' %s (%ss)\n' "$(_green '✓')" "$_wc_i"; return 0; fi
        _wc_i=$((_wc_i + 1)); printf '.'; sleep 1
    done
    printf ' %s (last HTTP status: %s)\n' "$(_red '✗')" "${_wc_code:-none}"
    return 1
}

_start_console() {
    if [ "$USE_SYSTEMD" = "1" ]; then
        systemctl --user restart corvin-webui.service
    elif _launchd_webui; then
        launchctl kickstart -k "gui/$(id -u)/com.corvin.webui" 2>/dev/null \
            || { launchctl unload "$HOME/Library/LaunchAgents/com.corvin.webui.plist" 2>/dev/null; \
                 launchctl load "$HOME/Library/LaunchAgents/com.corvin.webui.plist" 2>/dev/null; }
    else
        pkill -f corvinos-serve 2>/dev/null || true
        # --no-browser: this script opens the tab itself below; without it the
        # operator gets two tabs.
        nohup corvinos-serve --no-browser >>"$INSTALL_LOG" 2>&1 &
        SERVER_PID=$!
    fi
}

# The SPA must be built before the console boots. corvin-install builds it;
# if that step was skipped (no npm, build error), build it here once.
_tool_py="$(uv tool dir 2>/dev/null)/${PKG}/bin/python"
SPA_DIR=""
if [ -x "$_tool_py" ]; then
    SPA_DIR="$("$_tool_py" -c 'import corvin_console, os; print(os.path.join(os.path.dirname(corvin_console.__file__), "web-next"))' 2>/dev/null || true)"
fi
if [ -n "$SPA_DIR" ] && [ -f "$SPA_DIR/package.json" ] && [ ! -f "$SPA_DIR/dist/index.html" ]; then
    if command -v npm >/dev/null 2>&1; then
        _await "Building the console frontend (one-time, ~1-2 min)" \
            sh -c "cd '$SPA_DIR' && rm -rf node_modules/.vite && npm install --no-audit --no-fund && npm run build" \
            || die "console frontend build failed — see $INSTALL_LOG"
    else
        die "the console frontend is not built and npm is unavailable. Install Node.js 20+ and re-run."
    fi
fi

echo ""
echo "  Starting CorvinOS console server ..."
if [ "$(_console_code)" = "200" ]; then
    printf '  %s Console already running.\n' "$(_green '✓')"
else
    _start_console
fi

if ! _wait_console 90; then
    # One restart covers the "booted before dist/ existed" case.
    printf '  %s Console not serving the UI yet — restarting it once ...\n' "$(_yellow '⚠')"
    _start_console
    if ! _wait_console 90; then
        printf '%s — the console did not come up at %s\n' "$(_red 'Error')" "$CONSOLE_URL"
        if [ "$USE_SYSTEMD" = "1" ]; then
            printf '  Logs: %s\n' "$(_bold 'journalctl --user -u corvin-webui -n 100')"
        else
            printf '  Logs: %s\n' "$(_bold "$INSTALL_LOG")"
        fi
        exit 2
    fi
fi
[ "$(_http_code "$HEALTHZ_URL")" = "200" ] \
    || printf '  %s %s did not answer — the UI loads, but check the console logs.\n' "$(_yellow '⚠')" "$HEALTHZ_URL"

# The README's promise: an HTTP 200 with the app shell AND a working local
# login, over the wire, like a browser (scripts/verify_install.py — the same
# proof update.sh runs). Until 2026-10-21 install.sh stopped at "/console/
# answers 200"; the login half was never proven at install time.
_vpy="$_tool_py"; [ -x "$_vpy" ] || _vpy="$(command -v python3 || true)"
if [ -n "$_vpy" ] && [ -f "$REPO_DIR/scripts/verify_install.py" ]; then
    _vdist=""; [ -n "$SPA_DIR" ] && [ -f "$SPA_DIR/dist/index.html" ] && _vdist="$SPA_DIR/dist"
    if ! "$_vpy" "$REPO_DIR/scripts/verify_install.py" --url "http://127.0.0.1:8765" ${_vdist:+--dist "$_vdist"} --wait 60; then
        printf '%s — the console is up but did not pass its install proof (above).\n' "$(_red 'Error')"
        printf '  Logs: %s\n' "$(_bold 'journalctl --user -u corvin-webui -n 100')"
        exit 2
    fi
fi

if [ -t 1 ] || [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
    echo "  Launching CorvinOS console in your browser ..."
    if command -v open >/dev/null 2>&1 && [ "$(uname -s)" = "Darwin" ]; then
        open "$CONSOLE_URL" 2>/dev/null || true
    elif command -v xdg-open >/dev/null 2>&1; then
        xdg-open "$CONSOLE_URL" >/dev/null 2>&1 || true
    elif command -v wslview >/dev/null 2>&1; then
        wslview "$CONSOLE_URL" 2>/dev/null || true
    fi
fi

if [ "$USE_SYSTEMD" = "1" ]; then
    RUN_INFO="systemd user service corvin-webui"
    STOP_CMD="systemctl --user stop corvin-webui"
elif _launchd_webui; then
    RUN_INFO="LaunchAgent com.corvin.webui"
    STOP_CMD="launchctl unload ~/Library/LaunchAgents/com.corvin.webui.plist"
else
    RUN_INFO="background PID ${SERVER_PID:-$(pgrep -f corvinos-serve 2>/dev/null | head -1)}"
    STOP_CMD="pkill -f corvinos-serve"
fi

# ─────────────────────────────────────────────────────────────────────────────
# Summary & Quick Start Guide
# ─────────────────────────────────────────────────────────────────────────────
cat <<EOF

$(_bold "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
 $(_green "$(_bold 'CorvinOS is ready!')")
$(_bold "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")

 $(_bold 'Your console is running:')

     $(_dim '→ http://localhost:8765/console/')
     $(_dim "→ $RUN_INFO")

 $(_dim 'To stop the server:')

     $(_bold "$STOP_CMD")

$(_bold "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
 $(_bold 'Commands')
$(_bold "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")

   $(_bold 'corvinos-serve')      Start the web console
   $(_bold 'corvin-install')      Setup wizard (bridges, tokens, voice)
   $(_bold 'corvin-uninstall')    Remove CorvinOS
   $(_bold 'corvin-a2a')          Agent-to-agent pairing and messaging

 $(_dim 'Installation is fast (~30 MB with voice models).')

$(_bold "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")

EOF
