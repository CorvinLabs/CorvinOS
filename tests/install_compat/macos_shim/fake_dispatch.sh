#!/bin/bash
# fake_dispatch.sh - recording fakes for the Darwin-only commands. Every call is
# appended to $MAC_SHIM_LOG ("<tool> <argv>"), and the fake answers the way macOS
# does, including its refusals, so idempotency logic is exercised for real.
#
#   MAC_FAKE_ARCH       arm64 (default) | x86_64      uname -m
#   MAC_FAKE_TRANSLATED 1 = pretend the shell runs under Rosetta
#                       (uname -m says x86_64, sysctl hw.optional.arm64=1)
#   MAC_FAKE_MACOS      product version (default 14.5)
#   MAC_FAKE_NO_GUI     1 = no gui/<uid> launchd domain (ssh-only session)
#   MAC_SHIM_STATE      directory holding the fake launchd state
tool="${0##*/}"
PY="${MAC_REAL_PYTHON:-}"
STATE="${MAC_SHIM_STATE:-${TMPDIR:-/tmp}/mac-shim-state}"
mkdir -p "$STATE/loaded" "$STATE/disabled" 2>/dev/null
ARCH="${MAC_FAKE_ARCH:-arm64}"
VER="${MAC_FAKE_MACOS:-14.5}"
darwin_major() { case "$VER" in 12.*) echo 21 ;; 13.*) echo 22 ;; 14.*) echo 23 ;; 15.*) echo 24 ;; *) echo 23 ;; esac; }
_log() { [ -n "${MAC_SHIM_LOG:-}" ] && printf '%s\n' "$*" >>"$MAC_SHIM_LOG"; return 0; }
_log "$tool $(printf '%s ' "$@")"
uid="$(/usr/bin/id -u)"

case "$tool" in
uname)
    m="$ARCH"; [ "${MAC_FAKE_TRANSLATED:-0}" = 1 ] && m=x86_64
    p=arm; [ "$m" = x86_64 ] && p=i386
    flags="${1-}"; flags="${flags#-}"; [ $# -eq 0 ] && flags=s
    out=""
    while [ -n "$flags" ]; do
        c="${flags:0:1}"; flags="${flags:1}"
        case "$c" in
            s) out="$out Darwin" ;;
            m) out="$out $m" ;;
            p) out="$out $p" ;;
            r) out="$out $(darwin_major).4.0" ;;
            n) out="$out mac-fake.local" ;;
            a) out="$out Darwin mac-fake.local $(darwin_major).4.0 Darwin-Kernel-Version-$(darwin_major).4.0 $m" ;;
            *) echo "uname: illegal option -- $c" >&2; exit 1 ;;
        esac
    done
    echo "${out# }" ;;
sw_vers)
    case "${1-}" in
        -productVersion) echo "$VER" ;;
        -productName) echo macOS ;;
        -buildVersion) echo 23F79 ;;
        *) printf 'ProductName:\t\tmacOS\nProductVersion:\t\t%s\nBuildVersion:\t\t23F79\n' "$VER" ;;
    esac ;;
sysctl)
    case "$*" in
        *hw.optional.arm64*)
            if [ "$ARCH" = arm64 ]; then [ "${1-}" = -n ] && echo 1 || echo "hw.optional.arm64: 1"; else echo "sysctl: unknown oid 'hw.optional.arm64'" >&2; exit 1; fi ;;
        *sysctl.proc_translated*)
            if [ "$ARCH" = arm64 ]; then [ "${1-}" = -n ] && echo "${MAC_FAKE_TRANSLATED:-0}" || echo "sysctl.proc_translated: ${MAC_FAKE_TRANSLATED:-0}"; else echo "sysctl: unknown oid 'sysctl.proc_translated'" >&2; exit 1; fi ;;
        *hw.ncpu*) echo 8 ;;
        *hw.memsize*) echo 17179869184 ;;
        *machdep.cpu.brand_string*) [ "$ARCH" = arm64 ] && echo "Apple M2" || echo "Intel(R) Core(TM) i7" ;;
        *) echo "sysctl: unknown oid '$*'" >&2; exit 1 ;;
    esac ;;
xattr)
    # xattr -d/-dr com.apple.quarantine PATH : succeeds (also when absent, with -r)
    exit 0 ;;
open)  exit 0 ;;
osascript) exit 0 ;;
security) echo "security: SecKeychainSearchCopyNext: The specified item could not be found in the keychain." >&2; exit 44 ;;
xcode-select)
    if [ "${MAC_FAKE_NO_CLT:-0}" = 1 ]; then echo "xcode-select: error: unable to get active developer directory, use sudo xcode-select --switch path/to/Xcode.app to set one (or see man xcode-select)" >&2; exit 2; fi
    echo /Library/Developer/CommandLineTools ;;
lsof) [ "${MAC_FAKE_PORT_BUSY:-0}" = 1 ] && exit 0; exit 1 ;;   # the host's own listeners must not leak in
pkill|killall) exit 1 ;;   # never signal the host's processes from a test; "nothing matched"
brew)  echo "brew: fake - not installed for real" >&2; exit 1 ;;
plutil)
    # plutil -extract KEYPATH raw -o - FILE   |   plutil -lint FILE
    if [ "${1-}" = -lint ]; then
        "$PY" -c 'import plistlib,sys; plistlib.load(open(sys.argv[1],"rb"))' "$2" 2>/dev/null && { echo "$2: OK"; exit 0; }
        echo "$2: Property List error: malformed" >&2; exit 1
    fi
    if [ "${1-}" = -extract ]; then
        kp="$2"; file="${@: -1}"
        [ -f "$file" ] || { echo "$file: file does not exist" >&2; exit 1; }
        # keypath a.b -> nested dict lookup via python3 (host-side helper)
        "$PY" - "$kp" "$file" <<'PY' || exit 1
import plistlib, sys
kp, f = sys.argv[1], sys.argv[2]
d = plistlib.load(open(f, "rb"))
for k in kp.split("."):
    if not isinstance(d, dict) or k not in d:
        sys.stderr.write("Could not extract value, error: No value at that key path or invalid key path: %s\n" % kp); sys.exit(1)
    d = d[k]
print(d)
PY
        exit 0
    fi
    echo "plutil: unsupported by fake: $*" >&2; exit 1 ;;
launchctl)
    sub="${1-}"; [ $# -gt 0 ] && shift
    gui_ok() { [ "${MAC_FAKE_NO_GUI:-0}" != 1 ]; }
    label_of() { "$PY" -c 'import plistlib,sys; print(plistlib.load(open(sys.argv[1],"rb"))["Label"])' "$1" 2>/dev/null; }
    validate() {  # real launchd refuses a malformed plist with "Input/output error"
        [ -f "$1" ] || { echo "Bootstrap failed: 2: No such file or directory" >&2; return 2; }
        if [ -n "$PY" ]; then
            "$PY" - "$1" <<'PY' || { echo "Bootstrap failed: 5: Input/output error" >&2; return 5; }
import plistlib, sys, os
d = plistlib.load(open(sys.argv[1], "rb"))
assert d.get("Label"), "no Label"
pa = d.get("ProgramArguments") or ([d["Program"]] if d.get("Program") else None)
assert pa and os.path.isabs(pa[0]), "ProgramArguments[0] must be absolute"
for k in ("StandardOutPath", "StandardErrorPath"):
    if k in d: assert os.path.isdir(os.path.dirname(d[k])), k + " dir missing"
PY
        fi
        return 0
    }
    domain_check() {  # $1 = domain (gui/UID | user/UID | system)
        case "$1" in
            gui/*) gui_ok || { echo "Bootstrap failed: 125: Domain does not support specified action" >&2; return 125; } ;;
            user/*|system|"") ;;
            *) echo "Unrecognized target specifier." >&2; return 64 ;;
        esac
    }
    case "$sub" in
        bootstrap)
            dom="${1-}"; plist="${2-}"
            domain_check "$dom" || exit $?
            validate "$plist" || exit $?
            lbl="$(label_of "$plist")"; lbl="${lbl:-$(basename "$plist" .plist)}"
            [ -e "$STATE/disabled/$lbl" ] && { echo "Bootstrap failed: 5: Input/output error" >&2; exit 5; }
            [ -e "$STATE/loaded/$lbl" ] && { echo "Bootstrap failed: 5: Input/output error" >&2; exit 5; }
            printf '%s\n' "$plist" >"$STATE/loaded/$lbl"
            case "$lbl" in *webui) : >"$STATE/console_up" ;; esac   # the console agent "starts"
            exit 0 ;;
        bootout)
            tgt="${1-}"; path="${2-}"
            if [ -n "$path" ]; then lbl="$(label_of "$path")"; else lbl="${tgt##*/}"; fi
            domain_check "${tgt%%/*}/${uid}" >/dev/null 2>&1 || true
            [ -e "$STATE/loaded/$lbl" ] || { echo "Boot-out failed: 3: No such process" >&2; exit 3; }
            rm -f "$STATE/loaded/$lbl"
            case "$lbl" in *webui) rm -f "$STATE/console_up" ;; esac
            exit 0 ;;
        kickstart)
            [ "${1-}" = -k ] && shift; [ "${1-}" = -p ] && shift
            lbl="${1##*/}"
            [ -e "$STATE/loaded/$lbl" ] || { echo "Could not find service \"$lbl\" in domain for user gui: $uid" >&2; exit 113; }
            case "$lbl" in *webui) : >"$STATE/console_up" ;; esac
            exit 0 ;;
        enable)  lbl="${1##*/}"; rm -f "$STATE/disabled/$lbl"; exit 0 ;;
        disable) lbl="${1##*/}"; : >"$STATE/disabled/$lbl"; exit 0 ;;
        print-disabled)   # what launchd keeps for `launchctl disable`: one `"label" => disabled` line per label
            printf 'disabled services = {\n'
            for f in "$STATE"/disabled/*; do [ -e "$f" ] && printf '\t"%s" => disabled\n' "$(basename "$f")"; done
            printf '}\n'; exit 0 ;;
        print)
            lbl="${1##*/}"; [ -e "$STATE/loaded/$lbl" ] || { echo "Could not find service \"$lbl\" in domain for port" >&2; exit 113; }
            printf '%s = {\n\tstate = running\n}\n' "$1"; exit 0 ;;
        list)
            if [ -n "${1-}" ]; then
                [ -e "$STATE/loaded/$1" ] || { echo "Could not find service \"$1\" in domain for port" >&2; exit 113; }
                printf '{\n\t"Label" = "%s";\n\t"PID" = 123;\n};\n' "$1"; exit 0
            fi
            printf 'PID\tStatus\tLabel\n'
            for f in "$STATE"/loaded/*; do [ -e "$f" ] && printf '123\t0\t%s\n' "$(basename "$f")"; done; exit 0 ;;
        load)  # legacy: -w optional
            [ "${1-}" = -w ] && shift
            validate "$1" || exit 0   # legacy load prints the error but exits 0 for a bad path
            lbl="$(label_of "$1")"
            if [ -e "$STATE/loaded/$lbl" ]; then echo "$1: service already loaded" >&2; exit 0; fi
            printf '%s\n' "$1" >"$STATE/loaded/$lbl"
            case "$lbl" in *webui) : >"$STATE/console_up" ;; esac
            exit 0 ;;
        unload)
            [ "${1-}" = -w ] && shift
            lbl="$(label_of "$1")"
            [ -e "$STATE/loaded/$lbl" ] || { echo "$1: Could not find specified service" >&2; exit 0; }
            rm -f "$STATE/loaded/$lbl"
            case "$lbl" in *webui) rm -f "$STATE/console_up" ;; esac
            exit 0 ;;
        start|stop)
            [ -e "$STATE/loaded/${1-}" ] || { echo "Could not find service \"${1-}\"" >&2; exit 3; }
            exit 0 ;;
        *) echo "launchctl: unsupported by fake: $sub $*" >&2; exit 64 ;;
    esac ;;
python3|git)
    # fakes-noclt/: /usr/bin/python3 and git on a Mac WITHOUT the Command Line
    # Tools are stubs that pop a GUI installer dialog and fail.
    echo "xcode-select: note: No developer tools were found, requesting install." >&2
    _log "POPUP-XCODE-SELECT-INSTALL ($tool)"
    exit 1 ;;
*) echo "fake_dispatch.sh: no fake for '$tool'" >&2; exit 127 ;;
esac
