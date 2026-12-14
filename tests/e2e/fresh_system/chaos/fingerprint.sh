#!/bin/sh
# fingerprint.sh - print the install's observable state, one line per entry, sorted.
#   usage: fingerprint.sh CHECKOUT_DIR
# Line format:  KIND<TAB>PATH<TAB>MODE<TAB>DETAIL   (DETAIL = sha256 for config-class files)
# What is covered (and what a convergent re-run must therefore leave unchanged):
#   * CORVIN_HOME (<checkout>/.corvin): file list + modes; sha256 of config-class files
#   * the checkout: file list + modes (no .git / node_modules / caches); sha256 of dist/index.html
#   * the uv tool environment: receipt + pyvenv.cfg hashes, bin/ listing
#   * ~/.local/bin, ~/.config/systemd/user (units + wants symlinks), shell rc files, crontab
# What is EXCLUDED because it legitimately changes at runtime: logs, caches, *.jsonl
# (append-only records - proven separately by the data-integrity scenario), pid/sock/lock
# files, sqlite journals, __pycache__, timestamps.
set -u
CK="${1:?checkout dir}"
CH="${CORVIN_HOME:-$CK/.corvin}"
UVT="$(uv tool dir 2>/dev/null || echo "$HOME/.local/share/uv/tools")"
_sha() { sha256sum "$1" 2>/dev/null | cut -d' ' -f1; }
_emit() {  # _emit KIND PATH [hash]
    _m="$(stat -c '%a' "$2" 2>/dev/null || echo '?')"
    _t="$(stat -c '%F' "$2" 2>/dev/null | tr ' ' '_')"
    if [ -L "$2" ]; then _d="-> $(readlink "$2")"
    elif [ "${3:-}" = hash ] && [ -f "$2" ]; then _d="$(_sha "$2")"
    else _d="-"; fi
    printf '%s\t%s\t%s\t%s %s\n' "$1" "$2" "$_m" "$_t" "$_d"
}
_cfg() { case "$1" in *.yaml|*.yml|*.json|*.toml|*.env|*.service|*.conf|*.cfg|*.ini|*.plist|*.pth|*.sh) return 0;; esac; return 1; }

{
# CORVIN_HOME: only what the INSTALLER owns - the top-level layout, config/, the
# secrets/identity files, the Node runtime listing and the completion marker.
# Everything else under it is runtime state the running console rewrites on its own
# (sessions, telemetry, learning state, caches) and user data (tenants/, audit chain,
# ledgers) - the data-integrity scenario proves those separately, byte for byte.
if [ -d "$CH" ]; then
    find "$CH" -maxdepth 1 -mindepth 1 -print 2>/dev/null | while IFS= read -r p; do
        case "$p" in */logs|*/cache|*/run|*/tmp) continue;; esac
        _emit HOME "$p"
    done
    [ -d "$CH/config" ] && find "$CH/config" -print 2>/dev/null | while IFS= read -r p; do
        if [ -f "$p" ]; then _emit HOME "$p" hash; else _emit HOME "$p"; fi
    done
    for f in "$CH/instance_id" "$CH/.tenant-migrated" "$CH/.install-complete" "$CH/global/instance_seed.key"; do
        [ -e "$f" ] && _emit HOME "$f" hash
    done
    for f in "$CH"/tenants/*/global/tenant.corvin.yaml; do [ -e "$f" ] && _emit HOME "$f" hash; done
    [ -d "$CH/node/bin" ] && find "$CH/node/bin" -maxdepth 1 -print 2>/dev/null | while IFS= read -r p; do _emit NODE "$p"; done
    [ -x "$CH/node/bin/node" ] && printf 'NODEV\t-\t-\t%s\n' "$("$CH/node/bin/node" --version 2>/dev/null)"
fi
# checkout (tracked layout; build output only by its index)
[ -d "$CK" ] && find "$CK" \( -name .git -o -name node_modules -o -name __pycache__ -o -name .corvin -o -name '*.egg-info' -o -name .pytest_cache -o -name .ruff_cache -o -name .vite \) -prune -o \
    \( -type f -o -type l \) -print 2>/dev/null | while IFS= read -r p; do
    case "$p" in *.pyc) continue;; */web-next/dist/*) case "$p" in */dist/index.html) _emit CK "$p" hash;; esac; continue;; esac
    _emit CK "$p"
done
# uv tool environment
[ -d "$UVT/corvinos" ] && {
    for f in "$UVT/corvinos/uv-receipt.toml" "$UVT/corvinos/pyvenv.cfg"; do [ -e "$f" ] && _emit UVT "$f" hash; done
    [ -d "$UVT/corvinos/bin" ] && find "$UVT/corvinos/bin" -maxdepth 1 -print 2>/dev/null | while IFS= read -r p; do _emit UVT "$p"; done
}
[ -d "$HOME/.local/bin" ] && find "$HOME/.local/bin" -maxdepth 1 -print 2>/dev/null | while IFS= read -r p; do _emit BIN "$p"; done
# systemd user units
[ -d "$HOME/.config/systemd/user" ] && find "$HOME/.config/systemd/user" -print 2>/dev/null | while IFS= read -r p; do
    if [ -f "$p" ] && [ ! -L "$p" ]; then _emit UNIT "$p" hash; else _emit UNIT "$p"; fi
done
# shell rc files
for f in .bashrc .bash_profile .profile .zshrc .zprofile .zshenv .config/fish/config.fish; do
    [ -e "$HOME/$f" ] && _emit RC "$HOME/$f" hash
done
# cron
printf 'CRON\t-\t-\t%s\n' "$(crontab -l 2>/dev/null | sha256sum | cut -d' ' -f1)"
# the installer's state dir: what is LEFT (a lock must never remain; logs/backups are excluded)
SD="${XDG_STATE_HOME:-$HOME/.local/state}/corvinos"
[ -d "$SD" ] && find "$SD" -maxdepth 1 \( -name '*.lock' -o -name '*.tmp' -o -name '*.new' \) -print 2>/dev/null | while IFS= read -r p; do _emit STATE "$p"; done
} | LC_ALL=C sort
