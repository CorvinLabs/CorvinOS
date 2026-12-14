#!/bin/sh
# install_preflight.sh - "can this machine install CorvinOS at all?" before anything is
# downloaded. POSIX sh (it runs on busybox ash / dash, where bash may not exist yet).
#
#   sh scripts/install_preflight.sh        exit 0 = go ahead, exit 1 = a blocker (message on stderr)
#
# What it refuses, each with the exact command that fixes it where one exists:
#   * a libc the Python wheels cannot use: musl (Alpine) has no onnxruntime wheel, glibc < 2.28
#     has no manylinux_2_28 wheel (CentOS 7, Ubuntu 18.04)
#   * a CPU architecture other than x86_64 / aarch64
#   * a missing `tar` or `gzip` (the uv installer and the Node.js archive need them)
#   * a missing, read-only or unusable HOME
# What it only warns about: no bash (the Node.js bootstrap, the repair check and the watchdog
# setup are bash scripts and are skipped).
#
# Never runs a package manager - it only prints the command for the distro it recognises.
# Tests source it with CORVIN_PREFLIGHT_SOURCE_ONLY=1 and fake `uname`/`ldd` through the
# CORVIN_PREFLIGHT_* variables below (tests/test_install_preflight.py).

CORVIN_MIN_GLIBC_MAJOR=2
CORVIN_MIN_GLIBC_MINOR=28

_pf_err()  { printf '  Error: %s\n' "$*" >&2; }
_pf_note() { printf '  %s\n' "$*" >&2; }

# corvin_pm - the package manager this system uses (apt, dnf, yum, apk, pacman, zypper), "" if none.
corvin_pm() {
    for _pm in apt-get dnf microdnf yum apk pacman zypper; do
        command -v "$_pm" >/dev/null 2>&1 && { printf '%s' "$_pm"; return 0; }
    done
    return 1
}

# corvin_install_hint PACKAGE... - the command that installs them, for the package manager found.
corvin_install_hint() {
    case "$(corvin_pm)" in
        apt-get)  printf 'sudo apt-get install %s' "$*" ;;
        dnf)      printf 'sudo dnf install %s' "$*" ;;
        microdnf) printf 'microdnf install %s' "$*" ;;
        yum)      printf 'sudo yum install %s' "$*" ;;
        apk)      printf 'apk add %s' "$*" ;;
        pacman)   printf 'sudo pacman -S %s' "$*" ;;
        zypper)   printf 'sudo zypper install %s' "$*" ;;
        *)        printf 'install %s with your package manager' "$*" ;;
    esac
}

# corvin_libc - "musl", "glibc <major>.<minor>" or "unknown".
# CORVIN_PREFLIGHT_LDD_OUTPUT (text) replaces the real `ldd --version` + getconf probes in tests.
corvin_libc() {
    _out="${CORVIN_PREFLIGHT_LDD_OUTPUT-}"
    if [ -z "$_out" ] && [ -z "${CORVIN_PREFLIGHT_FAKE+x}" ]; then
        _out="$({ ldd --version 2>&1 || true; getconf GNU_LIBC_VERSION 2>&1 || true; } | head -n 6)"
    fi
    case "$_out" in
        *[Mm]usl*) printf 'musl'; return 0 ;;
    esac
    # "ldd (Ubuntu GLIBC 2.39-0ubuntu8) 2.39" / "ldd (GNU libc) 2.34" / "glibc 2.39"
    _v="$(printf '%s\n' "$_out" | sed -n -e 's/.*[Gg][Ll][Ii][Bb][Cc] \([0-9][0-9]*\.[0-9][0-9]*\).*/\1/p' \
        -e 's/^ldd .* \([0-9][0-9]*\.[0-9][0-9]*\)$/\1/p' | head -n 1)"
    if [ -n "$_v" ]; then printf 'glibc %s' "$_v"; return 0; fi
    # No output at all but the dynamic loader is musl's (ldd missing on a minimal image)
    if [ -z "${CORVIN_PREFLIGHT_FAKE+x}" ]; then
        for _f in /lib/ld-musl-*.so.1; do [ -e "$_f" ] && { printf 'musl'; return 0; }; done
    fi
    printf 'unknown'
}

# corvin_preflight_problems - prints one line per blocker; empty output = fine.
corvin_preflight_problems() {
    _os="${CORVIN_PREFLIGHT_UNAME_S:-$(uname -s 2>/dev/null || echo unknown)}"
    _arch="${CORVIN_PREFLIGHT_UNAME_M:-$(uname -m 2>/dev/null || echo unknown)}"
    case "$_os" in Linux|Darwin) ;; *) printf 'unsupported operating system: %s (this installer is for Linux and macOS; Windows uses install.ps1)\n' "$_os"; return 0 ;; esac
    case "$_arch" in
        x86_64|amd64|aarch64|arm64) ;;
        *) printf 'unsupported CPU architecture: %s (CorvinOS needs x86_64 or aarch64/arm64: no Python wheels or Node.js build exist for it)\n' "$_arch" ;;
    esac
    if [ "$_os" = "Linux" ]; then
        _libc="$(corvin_libc)"
        case "$_libc" in
            musl)
                printf 'this system uses musl libc (Alpine Linux and similar): CorvinOS depends on onnxruntime, which publishes no musl (musllinux) wheel, so the Python environment cannot be built here. Use a glibc based distribution (Debian, Ubuntu, Fedora, RHEL family, Arch, openSUSE) - in a container: debian:12-slim or ubuntu:24.04\n' ;;
            "glibc "*)
                _ver="${_libc#glibc }"; _maj="${_ver%%.*}"; _min="${_ver#*.}"
                if [ "$_maj" -lt "$CORVIN_MIN_GLIBC_MAJOR" ] || { [ "$_maj" -eq "$CORVIN_MIN_GLIBC_MAJOR" ] && [ "$_min" -lt "$CORVIN_MIN_GLIBC_MINOR" ]; }; then
                    printf 'glibc %s is too old: the Python wheels CorvinOS needs (onnxruntime) require glibc %s.%s or newer (RHEL/CentOS 8+, Debian 10+, Ubuntu 20.04+). Upgrade the distribution\n' \
                        "$_ver" "$CORVIN_MIN_GLIBC_MAJOR" "$CORVIN_MIN_GLIBC_MINOR"
                fi ;;
        esac
    fi
    for _t in tar gzip; do
        command -v "$_t" >/dev/null 2>&1 || printf 'required tool not found: %s - %s\n' "$_t" "$(corvin_install_hint "$_t")"
    done
    if [ -z "${HOME:-}" ]; then
        printf 'HOME is not set: the installer keeps its state in $HOME/.local (set HOME or XDG_STATE_HOME to a directory you own)\n'
    elif [ ! -d "$HOME" ]; then
        printf 'HOME does not exist: %s\n' "$HOME"
    elif [ ! -w "$HOME" ] && [ -z "${XDG_STATE_HOME:-}" ]; then
        printf 'HOME is not writable: %s (the installer puts uv in $HOME/.local/bin and its state in $HOME/.local/state; make it writable or run as another user)\n' "$HOME"
    fi
}

corvin_preflight() {
    _probs="$(corvin_preflight_problems)"
    if [ -n "$_probs" ]; then
        printf '%s\n' "$_probs" | while IFS= read -r _l; do _pf_err "$_l"; done
        return 1
    fi
    if ! command -v bash >/dev/null 2>&1; then
        _pf_note "note: bash not found - the Node.js bootstrap, the repair check and the watchdog setup are skipped. $(corvin_install_hint bash)"
    fi
    return 0
}

if [ -z "${CORVIN_PREFLIGHT_SOURCE_ONLY:-}" ]; then
    corvin_preflight
fi
