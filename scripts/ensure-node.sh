#!/bin/bash
# ensure-node.sh — Bootstrap local Node.js runtime (<CORVIN_HOME>/node/)
# Idempotent, self-contained, no sudo needed.
#
# Usage: bash scripts/ensure-node.sh
# Sets: $CORVIN_NODE_BIN (full path to node), exports in PATH

set -eu

# CA bundle / proxy spellings for curl, wget and Node (same file install.sh sources).
_en_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
[ -f "${_en_dir}/install_netenv.sh" ] && . "${_en_dir}/install_netenv.sh"

# ─────────────────────────────────────────────────────────────────────────────
# Configuration
# ─────────────────────────────────────────────────────────────────────────────
# Read .nvmrc from repo root if present
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# The runtime root of this checkout, as corvinOS/shared/paths.py resolves it
# (CORVIN_HOME → <checkout>/.corvin → ~/.corvin). Defaulting to ~/.corvin here
# put the Node runtime into a second root the services never used (F10).
if [ -z "${CORVIN_HOME:-}" ]; then
    if [ -f "${REPO_ROOT}/.corvin_repo" ]; then CORVIN_HOME="${REPO_ROOT}/.corvin"; else CORVIN_HOME="${HOME}/.corvin"; fi
fi
NODE_ROOT="${CORVIN_HOME}/node"
NODE_BIN="${NODE_ROOT}/bin"
if [ -f "${REPO_ROOT}/.nvmrc" ]; then
    NODE_VERSION=$(cat "${REPO_ROOT}/.nvmrc" | tr -d ' \n')
else
    NODE_VERSION="v24.18.0"
fi

# Strip 'v' prefix if present
NODE_VERSION="${NODE_VERSION#v}"

# Detect platform
UNAME_S=$(uname -s)
UNAME_M=$(uname -m)
case "${UNAME_S}" in
    Linux*)     PLATFORM="linux" ;;
    Darwin*)    PLATFORM="darwin" ;;
    *)          echo "Error: unsupported OS: $UNAME_S" >&2; exit 1 ;;
esac

case "${UNAME_M}" in
    x86_64)  ARCH="x64" ;;
    arm64|aarch64) ARCH="arm64" ;;
    *)       echo "Error: unsupported architecture: $UNAME_M (nodejs.org publishes Linux/macOS builds for x86_64 and arm64 only; install Node.js 20+ from your distribution)" >&2; exit 1 ;;
esac

# nodejs.org's Linux builds are glibc only: on musl (Alpine) the binary does not even start
# ("not found" for the dynamic loader). Say so instead of installing a runtime that cannot run.
if [ "${PLATFORM}" = "linux" ]; then
    for _musl in /lib/ld-musl-*.so.1; do
        if [ -e "${_musl}" ] && [ ! -e /lib64/ld-linux-x86-64.so.2 ] && [ ! -e /lib/ld-linux-aarch64.so.1 ]; then
            echo "Error: this system uses musl libc (Alpine): the official Node.js builds need glibc. Install Node.js 20+ from your distribution (apk add nodejs npm) and re-run; CorvinOS itself needs a glibc distribution (see docs/claude-ref/install-platforms-linux.md)." >&2
            exit 1
        fi
    done
fi
if [ "${PLATFORM}" = "darwin" ]; then
    # Rosetta: a shell (or terminal) started as x86_64 on an Apple-Silicon Mac
    # makes `uname -m` say x86_64 although the machine is arm64. The native
    # arm64 Node runs fine from such a shell and is far faster than the x64
    # build under translation. hw.optional.arm64 is 1 on every Apple-Silicon Mac
    # (translated or not) and does not exist on Intel.
    if [ "${ARCH}" = "x64" ] && [ "$(sysctl -n hw.optional.arm64 2>/dev/null || echo 0)" = "1" ]; then
        ARCH="arm64"
    fi
    # Node 24 binaries are built for macOS >= 13.5 (nodejs/node BUILDING.md);
    # on macOS 12 they die in dyld. Node 22 LTS supports macOS >= 11 and builds
    # the console just as well - take it there (Darwin 21 = macOS 12, 22 = 13).
    _darwin_major="$(uname -r | cut -d. -f1)"
    _macos_ver="$(sw_vers -productVersion 2>/dev/null || echo "")"
    _legacy=0
    case "${_macos_ver}" in
        "") [ "${_darwin_major:-99}" -lt 22 ] && _legacy=1 ;;
        10.*|11.*|12.*) _legacy=1 ;;
        13.[0-4]|13.[0-4].*) _legacy=1 ;;
    esac
    if [ "${_legacy}" = "1" ]; then
        NODE_VERSION="${CORVIN_NODE_LEGACY_MACOS_VERSION:-22.23.1}"
        echo "  macOS ${_macos_ver:-(Darwin ${_darwin_major})} is older than 13.5 - using Node.js ${NODE_VERSION} (Node 24 needs macOS 13.5+)" >&2
    fi
fi

NODE_FILENAME="node-v${NODE_VERSION}-${PLATFORM}-${ARCH}"
# nodejs.org ships every build as .tar.xz AND .tar.gz. A minimal Debian/Ubuntu
# (containers, cloud-minimal images) has no `xz`, and tar cannot extract .tar.xz
# without it — measured 2026-10-21 on a fresh ubuntu:24.04: "xz: Cannot exec",
# twice, then "falling back to system Node.js" which does not exist, so the
# console had no SPA build. gzip is everywhere; take .tar.gz when xz is missing.
if command -v xz >/dev/null 2>&1; then
    ARCHIVE_EXT="tar.xz"
else
    ARCHIVE_EXT="tar.gz"
fi
DOWNLOAD_URL="https://nodejs.org/dist/v${NODE_VERSION}/${NODE_FILENAME}.${ARCHIVE_EXT}"
# nodejs.org publishes one SHASUMS256.txt per release next to the archives.
# The archive is verified against it BEFORE anything is extracted — until
# 2026-10-21 (round 2) `_sha256_of` below was defined and never called, so
# the only unpinned, unverified download of the whole install was the Node
# runtime that builds and serves the console.
SHASUMS_URL="https://nodejs.org/dist/v${NODE_VERSION}/SHASUMS256.txt"

# ─────────────────────────────────────────────────────────────────────────────
# Helper functions
# ─────────────────────────────────────────────────────────────────────────────
_log()    { printf '  %s\n' "$*" >&2; }
_ok()     { printf '  \033[32m✓\033[0m %s\n' "$*" >&2; }
_warn()   { printf '  \033[33m⚠\033[0m %s\n' "$*" >&2; }
_fail()   { printf '  \033[31mError:\033[0m %s\n' "$*" >&2; exit 1; }

_sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | awk '{print $1}'
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$1" | awk '{print $1}'
    elif command -v openssl >/dev/null 2>&1; then
        openssl dgst -sha256 "$1" | awk '{print $NF}'
    else
        echo ""
    fi
}

# ─────────────────────────────────────────────────────────────────────────────
# Main logic
# ─────────────────────────────────────────────────────────────────────────────

_log "Node.js local runtime (v${NODE_VERSION})"

# Check if node already installed
if [ -x "${NODE_BIN}/node" ]; then
    _installed_version=$("${NODE_BIN}/node" --version 2>/dev/null || echo "")
    if [ "${_installed_version#v}" = "${NODE_VERSION}" ]; then
        _ok "Node.js v${NODE_VERSION} already available at ${NODE_ROOT}"
        export CORVIN_NODE_BIN="${NODE_BIN}/node"
        export PATH="${NODE_BIN}:${PATH}"
        exit 0
    fi
fi

# Ensure CORVIN_HOME exists and is writable
if [ ! -d "${CORVIN_HOME}" ]; then
    mkdir -p "${CORVIN_HOME}" 2>/dev/null || _fail "Cannot create ${CORVIN_HOME} (write permission required)"
fi
if [ ! -w "${CORVIN_HOME}" ]; then
    _fail "Cannot write to ${CORVIN_HOME} (permissions issue)"
fi

_log "Downloading Node.js from ${DOWNLOAD_URL} ..."

# Create temp directory
# A template is mandatory: BSD/macOS mktemp rejects a bare `mktemp -d`.
_tmp_dir=$(mktemp -d "${TMPDIR:-/tmp}/corvin-node.XXXXXX") || _fail "mktemp -d failed in ${TMPDIR:-/tmp} (unwritable or full: set TMPDIR to a directory you own with ~300 MB free)"
trap "rm -rf '$_tmp_dir'" EXIT

_archive="${_tmp_dir}/${NODE_FILENAME}.${ARCHIVE_EXT}"
_sums="${_tmp_dir}/SHASUMS256.txt"

_download() {  # _download URL DEST - the reason of a failure stays in ${_tmp_dir}/dl.err
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --connect-timeout 20 --max-time 300 -o "$2" "$1" 2>"${_tmp_dir}/dl.err"
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$2" -T 60 "$1" 2>"${_tmp_dir}/dl.err"
    else
        _fail "curl or wget required (not found)"
    fi
}
_dl_fail() {  # _dl_fail URL - name the URL, the tool's own reason and the usual remedies
    _reason="$(tail -n 2 "${_tmp_dir}/dl.err" 2>/dev/null | tr '\n' ' ')"
    _fail "Failed to download $1 ${_reason:+(${_reason% })}. Behind a proxy set HTTPS_PROXY; with a TLS-inspecting proxy set SSL_CERT_FILE to its CA bundle."
}
_download "${DOWNLOAD_URL}" "${_archive}" || _dl_fail "${DOWNLOAD_URL}"
[ -f "${_archive}" ] || _fail "Download resulted in no file"

# Verify against the release's SHASUMS256.txt (fail-closed: no checksum file,
# no tool to hash with, or a mismatch all stop here with nothing extracted).
_download "${SHASUMS_URL}" "${_sums}" || _dl_fail "${SHASUMS_URL}"
_want="$(grep -E "[[:space:]](\./)?${NODE_FILENAME}\.${ARCHIVE_EXT}\$" "${_sums}" 2>/dev/null | awk '{print $1}' | head -1)"
[ -n "${_want}" ] || _fail "no entry for ${NODE_FILENAME}.${ARCHIVE_EXT} in ${SHASUMS_URL}"
_got="$(_sha256_of "${_archive}")"
[ -n "${_got}" ] || _fail "no sha256sum/shasum/openssl available to verify the Node.js archive"
[ "${_got}" = "${_want}" ] || _fail "Node.js archive checksum mismatch (expected ${_want}, got ${_got}) — refusing to extract it"
_ok "Node.js archive verified against SHASUMS256.txt"

_log "Extracting to ${NODE_ROOT} ..."

# Staged beside the final location (same filesystem => the swap below is two
# atomic renames) and PROVEN to run before it replaces anything: a corrupt
# download, a full disk or a kill mid-way leaves the existing runtime exactly as
# it was. Leftovers of a run that was killed are removed first.
command -v tar >/dev/null 2>&1 || _fail "tar not found (required for extraction)"
rm -rf "${CORVIN_HOME}"/.node-stage.* "${NODE_ROOT}".old.* 2>/dev/null || true
_stage="${CORVIN_HOME}/.node-stage.$$"
mkdir -p "${_stage}" || _fail "Cannot create ${_stage}"
# -xf autodetects gzip and xz; the archive format was chosen above to match the
# decompressor this system has.
tar -xf "${_archive}" -C "${_stage}" || { rm -rf "${_stage}"; _fail "tar extraction failed (disk full? the archive is in ${_tmp_dir} on the filesystem of TMPDIR=${TMPDIR:-/tmp}, it is unpacked into ${_stage}; keep ~300 MB free on both)"; }
_extract_tmp="${_stage}/${NODE_FILENAME}"
[ -d "${_extract_tmp}" ] || { rm -rf "${_stage}"; _fail "Extraction directory not found"; }
# A tarball that went through a browser or a mail client carries Gatekeeper's quarantine flag, and macOS then
# refuses to run the binaries - also the verification run below. curl never sets it; clearing it is a no-op then.
if [ "${PLATFORM}" = "darwin" ] && command -v xattr >/dev/null 2>&1; then
    xattr -dr com.apple.quarantine "${_extract_tmp}" 2>/dev/null || true
fi
_new_version="$("${_extract_tmp}/bin/node" --version 2>/dev/null || true)"
[ "${_new_version#v}" = "${NODE_VERSION}" ] || { rm -rf "${_stage}"; _fail "the extracted Node.js does not run (got '${_new_version}', want v${NODE_VERSION}) - existing runtime left untouched"; }

# Swap: old aside, new in, old removed. Restore the old one if the move fails.
mkdir -p "$(dirname "${NODE_ROOT}")"
_old=""
if [ -e "${NODE_ROOT}" ]; then
    _old="${NODE_ROOT}.old.$$"
    mv "${NODE_ROOT}" "${_old}" || { rm -rf "${_stage}"; _fail "Cannot move the old runtime aside (${NODE_ROOT})"; }
fi
if ! mv "${_extract_tmp}" "${NODE_ROOT}"; then
    [ -n "${_old}" ] && mv "${_old}" "${NODE_ROOT}"
    rm -rf "${_stage}"
    _fail "Cannot move to ${NODE_ROOT} - previous runtime restored"
fi
rm -rf "${_old:-/nonexistent-node-old}" "${_stage}"

# Verify installation
if [ ! -x "${NODE_BIN}/node" ]; then
    _fail "Node.js binary not executable at ${NODE_BIN}/node"
fi

_installed=$("${NODE_BIN}/node" --version)
_ok "Node.js ${_installed} installed to ${NODE_ROOT}"

# Export for this and any child processes
export CORVIN_NODE_BIN="${NODE_BIN}/node"
export PATH="${NODE_BIN}:${PATH}"

_ok "PATH updated: ${NODE_BIN} now first"
