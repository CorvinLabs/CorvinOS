#!/bin/bash
# chaos.sh - container plumbing for the install chaos harness (see README.md).
#
#   chaos.sh up NAME            # bare Ubuntu 24.04 + systemd, user tester, shared download cache
#   chaos.sh sync NAME          # copy the LOCAL worktree (tracked + modified files) to ~/CorvinOS
#   chaos.sh ex NAME 'cmd'      # run cmd as tester (working systemctl --user), login shell
#   chaos.sh exroot NAME 'cmd'  # run cmd as root
#   chaos.sh rm NAME...         # tear down (containers named ci-core-* only)
#
# Names must start with "ci-core-" (or CORVIN_CHAOS_PREFIX): the harness never touches
# any other container.
set -eu
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../.." && pwd)"
IMG="${CORVIN_FRESH_IMAGE:-corvin-fresh:base}"
CACHE="${CORVIN_CHAOS_CACHE:-/tmp/ci-cache-core}"
PREFIX="${CORVIN_CHAOS_PREFIX:-ci-core-}"
MIN_FREE_GB="${CORVIN_CHAOS_MIN_FREE_GB:-12}"

_guard() { case "$1" in "$PREFIX"*) ;; *) echo "refusing container '$1': name must start with $PREFIX" >&2; exit 2;; esac; }
_free_gb() { df -BG --output=avail / | tail -1 | tr -dc 0-9; }

_ex() {  # _ex NAME cmd...  (as tester)
    local n="$1"; shift
    docker exec -u tester -w /home/tester \
      -e HOME=/home/tester -e USER=tester -e LANG=en_US.UTF-8 \
      -e XDG_RUNTIME_DIR=/run/user/1000 -e DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus \
      -e UV_CACHE_DIR=/cache/uv -e UV_PYTHON_CACHE_DIR=/cache/uvpy -e npm_config_cache=/cache/npm \
      -e PATH=/home/tester/.local/bin:/home/tester/CorvinOS/.corvin/node/bin:/usr/local/bin:/usr/bin:/bin \
      "$n" bash -lc "$*"
}

cmd="${1:-}"; shift || true
case "$cmd" in
  up)
    n="$1"; _guard "$n"
    [ "$(_free_gb)" -ge "$MIN_FREE_GB" ] || { echo "free space on / is $(_free_gb) GB < $MIN_FREE_GB GB - stop" >&2; exit 3; }
    mkdir -p "$CACHE" "$CACHE/apt-archives" "$CACHE/apt-lists"; chmod 777 "$CACHE"
    docker rm -f "$n" >/dev/null 2>&1 || true
    docker run -d --name "$n" --hostname "$n" --privileged --cgroupns=host \
      -v /sys/fs/cgroup:/sys/fs/cgroup:rw -v "$CACHE:/cache" \
      -v "$CACHE/apt-archives:/var/cache/apt/archives" -v "$CACHE/apt-lists:/var/lib/apt/lists" \
      --tmpfs /run --tmpfs /run/lock --tmpfs /tmp:exec "$IMG" >/dev/null
    # keep downloaded .debs (the base image's docker-clean would delete them): repeated installs stay fast
    docker exec "$n" bash -c 'rm -f /etc/apt/apt.conf.d/docker-clean; echo "Binary::apt::APT::Keep-Downloaded-Packages \"true\"; APT::Keep-Downloaded-Packages \"true\";" > /etc/apt/apt.conf.d/99keep'
    for _ in $(seq 1 60); do docker exec "$n" test -S /run/user/1000/bus 2>/dev/null && break; sleep 1; done
    docker exec "$n" test -S /run/user/1000/bus || { echo "user session did not come up in $n" >&2; exit 1; }
    echo "$n up" ;;
  sync)
    n="$1"; _guard "$n"
    docker exec "$n" rm -rf /home/tester/CorvinOS
    TREE="${CORVIN_CHAOS_TREE:-$REPO}"   # a pristine copy for the baseline run
    { if git -C "$TREE" rev-parse --git-dir >/dev/null 2>&1; then
          ( cd "$TREE" && git ls-files -z --cached --others --exclude-standard | tar --null -T - -cf - )
      else tar -C "$TREE" -cf - . ; fi; } \
      | docker exec -i -u tester "$n" bash -c 'mkdir -p /home/tester/CorvinOS && tar -xf - -C /home/tester/CorvinOS'
    # a real repo inside, as a clone would be (the worktree's own .git is a host path)
    docker exec -u tester "$n" bash -c 'cd ~/CorvinOS && git init -q && git config user.email t@t && git config user.name t && git add -A >/dev/null 2>&1 && git commit -qm local >/dev/null 2>&1; true'
    echo "$n synced" ;;
  ex) n="$1"; shift; _guard "$n"; _ex "$n" "$@" ;;
  exroot) n="$1"; shift; _guard "$n"; docker exec -u root "$n" bash -lc "$*" ;;
  rm) for n in "$@"; do _guard "$n"; docker rm -f "$n" >/dev/null 2>&1 && echo "$n removed"; done ;;
  *) sed -n 2,12p "$0"; exit 2 ;;
esac
