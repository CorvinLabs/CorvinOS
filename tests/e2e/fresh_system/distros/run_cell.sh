#!/bin/bash
# run_cell.sh — one cell of the Linux-distribution install matrix.
#
#   CORVIN_DISTRO_E2E=1 tests/e2e/fresh_system/distros/run_cell.sh IMAGE NAME [options]
#
# Starts ONE container (named ci-distro-NAME) from a bare IMAGE, installs only what that
# distro's users install by hand (git, curl, CA certificates), copies a clone of THIS
# worktree into it (with .git, as after `git clone`), runs ./install.sh, then the install
# proof, then ./install.sh a second time (idempotence). Everything happens inside the
# container: install.sh never touches the host HOME.
#
# Options (environment):
#   AS_USER=tester|root      who runs the installer (default tester, no sudo)
#   PRE='shell'              extra root-side setup run before the install (variants)
#   POST='shell'             root-side setup AFTER the checkout was copied in (CRLF, read-only mount, ...)
#   CHECKOUT_NAME='dir'      directory name of the checkout under HOME (default CorvinOS)
#   RUN_ENV='A=b C=d'        environment for the installer run
#   SHELL_CMD='sh'           how to start it (default ./install.sh; try 'sh install.sh', 'dash install.sh')
#   SECOND=0                 skip the idempotence run
#   KEEP=1                   keep the container afterwards
#   PLATFORM=linux/arm64     docker --platform (needs qemu-user binfmt on the host)
#   NO_PREREQ=1              do not install git/curl (prove the error messages)
#   STOP_AFTER='regex'       a variant about an EARLY phase: stop (docker kill) as soon as the install
#                            output matches, report exit 0; no install proof, no second run
#   DOCKER_ARGS='...'        extra `docker run` arguments (--tmpfs, --read-only, --dns ...)
#
# Logs: /tmp/ci-distro-logs/NAME.log. Exit 0 = both runs succeeded and the proof passed.
set -u
[ "${CORVIN_DISTRO_E2E:-}" = 1 ] || { echo "set CORVIN_DISTRO_E2E=1 (opt-in: needs Docker and network)"; exit 77; }
IMAGE="${1:?image}"; NAME="ci-distro-${2:?name}"
HERE="$(cd "$(dirname "$0")" && pwd)"; ROOT="$(cd "$HERE/../../../.." && pwd)"
CACHE="${CORVIN_DISTRO_CACHE:-/tmp/ci-cache-distro}"; LOGDIR="${CORVIN_DISTRO_LOGS:-/tmp/ci-distro-logs}"
mkdir -p "$CACHE/uv" "$LOGDIR"
LOG="$LOGDIR/${NAME#ci-distro-}.log"; : >"$LOG"
AS_USER="${AS_USER:-tester}"; SHELL_CMD="${SHELL_CMD:-./install.sh}"
free_gb=$(df -BG --output=avail / | tail -1 | tr -dc 0-9)
[ "$free_gb" -ge 12 ] || { echo "only ${free_gb} GB free on / (< 12) - stopping" | tee -a "$LOG"; exit 3; }

SRC="$(mktemp -d /tmp/ci-distro-src.XXXXXX)"
git clone -q --local --no-hardlinks "$ROOT" "$SRC/CorvinOS" && git -C "$ROOT" diff --quiet HEAD 2>/dev/null
# the worktree's uncommitted files go along (so a test can run before the commit)
git -C "$ROOT" diff HEAD | git -C "$SRC/CorvinOS" apply 2>/dev/null || true
trap 'rm -rf "$SRC"; [ "${KEEP:-0}" = 1 ] || docker rm -f "$NAME" >/dev/null 2>&1' EXIT

docker rm -f "$NAME" >/dev/null 2>&1
docker run -d --name "$NAME" ${PLATFORM:+--platform "$PLATFORM"} -v "$CACHE:/cache" \
    ${DOCKER_ARGS:-} "$IMAGE" sleep 100000 >/dev/null || { echo "docker run failed" | tee -a "$LOG"; exit 4; }
X() { docker exec -i "$NAME" "$@"; }

# distro-specific prerequisites, the way the distro's own docs say
PREREQ='
if command -v apt-get >/dev/null; then export DEBIAN_FRONTEND=noninteractive; apt-get update -qq && apt-get install -y -qq git curl ca-certificates sudo >/dev/null
elif command -v dnf >/dev/null; then dnf install -y -q --allowerasing git curl ca-certificates shadow-utils sudo >/dev/null
elif command -v microdnf >/dev/null; then microdnf install -y git curl ca-certificates shadow-utils sudo >/dev/null
elif command -v pacman >/dev/null; then pacman -Sy --noconfirm git curl ca-certificates sudo >/dev/null
elif command -v zypper >/dev/null; then zypper -q --non-interactive install git curl ca-certificates sudo shadow tar gzip >/dev/null
elif command -v apk >/dev/null; then apk add -q git curl ca-certificates shadow sudo >/dev/null
fi'
[ "${NO_PREREQ:-0}" = 1 ] || X sh -c "$PREREQ" >>"$LOG" 2>&1 || echo "WARN prerequisites failed" | tee -a "$LOG"
X sh -c 'id tester >/dev/null 2>&1 || useradd -m tester 2>/dev/null || adduser -D tester' >>"$LOG" 2>&1
[ -n "${PRE:-}" ] && { X sh -c "$PRE" >>"$LOG" 2>&1 || echo "WARN PRE failed" | tee -a "$LOG"; }
X sh -c 'mkdir -p /cache/uv && chmod -R a+rwX /cache 2>/dev/null; true'

TARGET_HOME=$(X sh -c "getent passwd $AS_USER | cut -d: -f6")
DIRN="${CHECKOUT_NAME:-CorvinOS}"     # CHECKOUT_NAME='Corvin OS ünï' proves spaces / non-ASCII paths
docker cp "$SRC/CorvinOS" "$NAME:$TARGET_HOME/$DIRN" >>"$LOG" 2>&1
X chown -R "$AS_USER" "$TARGET_HOME/$DIRN" 2>/dev/null
# git refuses a repo owned by someone else (docker cp keeps root); chown above fixes it.

[ -n "${POST:-}" ] && { X env CELL_HOME="$TARGET_HOME" sh -c "$POST" >>"$LOG" 2>&1 || echo "WARN POST failed" | tee -a "$LOG"; }
RUN() { # RUN 'command' - as AS_USER, login-less, clean env + RUN_ENV
    X su "$AS_USER" -s /bin/sh -c "cd '$TARGET_HOME/$DIRN' && env HOME=$TARGET_HOME UV_CACHE_DIR=/cache/uv ${RUN_ENV:-} $1"; }
rc=0
echo "=== run 1: $SHELL_CMD" | tee -a "$LOG"
if [ -n "${STOP_AFTER:-}" ]; then
    RUN "$SHELL_CMD" >>"$LOG" 2>&1 & rp=$!
    until grep -Eq "$STOP_AFTER" "$LOG" || ! kill -0 "$rp" 2>/dev/null; do sleep 2; done
    if grep -Eq "$STOP_AFTER" "$LOG"; then echo "STOP_AFTER matched: $STOP_AFTER" | tee -a "$LOG"; rc=0
    else echo "install ended without matching: $STOP_AFTER" | tee -a "$LOG"; rc=1; fi
    docker kill "$NAME" >/dev/null 2>&1; wait "$rp" 2>/dev/null; tail -25 "$LOG"; exit $rc
fi
RUN "$SHELL_CMD" >>"$LOG" 2>&1; r1=$?; echo "run1 exit=$r1" | tee -a "$LOG"
if [ "$r1" = 0 ]; then
    RUN 'sh -c "p=\$(command -v python3 || ls \$HOME/.local/share/uv/tools/corvinos/bin/python); \$p scripts/verify_install.py --url http://127.0.0.1:8765 --wait 60"' >>"$LOG" 2>&1
    echo "verify exit=$?" | tee -a "$LOG"
    if [ "${SECOND:-1}" = 1 ]; then
        echo "=== run 2 (idempotence)" | tee -a "$LOG"
        RUN "$SHELL_CMD" >>"$LOG" 2>&1; r2=$?; echo "run2 exit=$r2" | tee -a "$LOG"; [ "$r2" = 0 ] || rc=1
    fi
else rc=1; fi
tail -25 "$LOG"; exit $rc
