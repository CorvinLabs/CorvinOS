#!/bin/bash
# make_path.sh DEST - build the "pretend macOS" PATH directory DEST.
#
# DEST ends up holding ONLY commands a stock macOS 12+ has: the GNU-only tools
# (sha256sum, md5sum, timeout, flock, setsid, ss, ip, realpath, nproc, wget,
# systemctl, journalctl, xdg-open, ...) are simply absent, so `command -v`
# and a bare call behave as on a Mac. Precedence per name:
#   fakes/ (uname, launchctl, sw_vers, ...)  >  bin/ (GNU wrappers that reject
#   GNU-only usage)  >  the real tool.
# bash and sh point at a real bash 3.2.57 ($MAC_BASH32, $MAC_SH32 = the same
# source built with xpg_echo + strict POSIX default like macOS /bin/sh).
#
#   MAC_BASH32  default /tmp/ci-cache-macos/bash-3.2
#   MAC_SH32    default /tmp/ci-cache-macos/sh-3.2
#   MAC_BSDTAR  optional path of a real bsdtar to expose as `tar`
set -eu
HOME="${HOME:-/nonexistent}"
dest="${1:?usage: make_path.sh DEST}"
here="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$dest"; rm -f "$dest"/* 2>/dev/null || true
real() { for d in /usr/local/bin /usr/bin /bin /usr/sbin /sbin "$HOME/.local/bin" "$HOME/anaconda3/bin" "$HOME/.nvm/versions/node/v22.23.1/bin"; do [ -x "$d/$1" ] && { printf '%s' "$d/$1"; return 0; }; done; return 1; }
# present on stock macOS (and used by the install path); everything else is absent
passthrough="basename cat chmod chown cp cut date dd df dirname du env expr false find grep gunzip gzip head hostname id kill ln ls mkdir mktemp mv nohup od openssl perl printf ps pgrep pkill rm rmdir sed shasum sleep sort stat tail tar tee touch tr true tty uniq wc which whoami xargs xxd diff cmp base64 install getopt awk curl git python3 uv node npm npx file readlink sync test [ id"
for t in $passthrough; do
    if [ -e "$here/fakes/$t" ]; then ln -sf "$here/fakes/$t" "$dest/$t"
    elif [ -e "$here/bin/$t" ]; then ln -sf "$here/bin/$t" "$dest/$t"
    elif r="$(real "$t")"; then ln -sf "$r" "$dest/$t"
    fi
done
for t in uname sw_vers sysctl xattr open osascript security xcode-select plutil launchctl brew pkill lsof; do ln -sf "$here/fakes/$t" "$dest/$t"; done
# `brew` exists only when a test says so
[ "${MAC_FAKE_BREW:-0}" = 1 ] || rm -f "$dest/brew"
ln -sf "${MAC_BASH32:-/tmp/ci-cache-macos/bash-3.2}" "$dest/bash"
ln -sf "${MAC_SH32:-/tmp/ci-cache-macos/sh-3.2}" "$dest/sh"
[ -n "${MAC_BSDTAR:-}" ] && ln -sf "$MAC_BSDTAR" "$dest/tar"
printf '%s\n' "$dest"
