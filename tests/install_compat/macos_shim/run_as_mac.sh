#!/bin/bash
# run_as_mac.sh [--arch arm64|x86_64] [--rosetta] [--macos 12.7] [--no-gui] [--no-clt]
#               [--extra-path DIR] -- COMMAND [ARGS...]
#
# Runs COMMAND with an environment that looks like a Mac to a shell script:
# PATH = the make_path.sh farm only (BSD-rejecting wrappers + recording fakes),
# bash = 3.2.57, sh = bash 3.2 in POSIX mode with xpg_echo, uname = Darwin/<arch>.
# HOME and TMPDIR are throw-away directories (override with MAC_HOME / MAC_TMP):
# NEVER point them at a real home. Calls to fakes land in $MAC_SHIM_LOG.
set -eu
here="$(cd "$(dirname "$0")" && pwd)"
arch=arm64; extra=""; ros=0; ver=14.5; nogui=0; noclt=0
while [ $# -gt 0 ]; do
    case "$1" in
        --arch) arch="$2"; shift 2 ;;
        --rosetta) ros=1; shift ;;
        --macos) ver="$2"; shift 2 ;;
        --no-gui) nogui=1; shift ;;
        --no-clt) noclt=1; shift ;;
        --extra-path) extra="$2"; shift 2 ;;
        --) shift; break ;;
        *) break ;;
    esac
done
MAC_REAL_PYTHON="$(command -v python3 || true)"; export MAC_REAL_PYTHON
work="${MAC_WORK:-$(mktemp -d /tmp/ci-macos-run.XXXXXX)}"
export MAC_HOME="${MAC_HOME:-$work/home}"; export MAC_TMP="${MAC_TMP:-$work/tmp}"
mkdir -p "$MAC_HOME" "$MAC_TMP"
farm="${MAC_FARM:-/tmp/ci-cache-macos/farm}"
"$here/make_path.sh" "$farm" >/dev/null
P="$farm"
pass=()
[ "$noclt" = 1 ] && { P="$here/fakes-noclt:$P"; pass+=("CORVIN_MACOS_STUB_PYTHON=$here/fakes-noclt/python3"); }
[ -n "$extra" ] && P="$extra:$P"
for v in $(compgen -e); do
    case "$v" in CORVIN_*|XDG_*|UV_*|VOICE_*|PERL_BADLANG|MAC_FAKE_BREW|MAC_FAKE_PORT_BUSY|MAC_HOME|MAC_REAL_PYTHON) pass+=("$v=${!v}") ;; esac
done
exec /usr/bin/env -i ${pass[@]+"${pass[@]}"} \
    PATH="$P" HOME="$MAC_HOME" TMPDIR="$MAC_TMP/" USER=macuser LOGNAME=macuser SHELL=/bin/zsh LANG=en_US.UTF-8 \
    TERM=xterm MAC_FAKE_ARCH="$arch" MAC_FAKE_TRANSLATED="$ros" MAC_FAKE_MACOS="$ver" MAC_FAKE_NO_GUI="$nogui" MAC_FAKE_NO_CLT="$noclt" \
    MAC_SHIM_LOG="${MAC_SHIM_LOG:-$work/calls.log}" MAC_SHIM_STATE="${MAC_SHIM_STATE:-$work/launchd}" \
    "$@"
