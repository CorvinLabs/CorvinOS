#!/bin/bash
# bsd_dispatch.sh - ONE script behind every symlink in bin/ that wraps a
# GNU tool. It rejects the GNU-only usage macOS (BSD userland) would reject or
# interpret differently, then hands over to the real tool. See README.md.
#
# Rejections print "<tool>: <what> (macos-shim: ...)" on stderr, append to
# $MAC_SHIM_LOG when set, and exit 1 - the way BSD fails, so a script's own
# error handling runs exactly as it would on a Mac.
tool="${0##*/}"

_real() {
    for d in /usr/bin /bin /usr/local/bin /usr/sbin /sbin; do
        [ -x "$d/$1" ] && [ "$d/$1" != "$0" ] && { printf '%s' "$d/$1"; return 0; }
    done
    return 1
}
_log() { [ -n "${MAC_SHIM_LOG:-}" ] && printf '%s\n' "$*" >>"$MAC_SHIM_LOG"; return 0; }
reject() {
    printf '%s: %s\nmacos-shim: GNU-only usage - BSD %s fails or behaves differently here\n' "$tool" "$1" "$tool" >&2
    _log "REJECT $tool: $1 [argv: $*]"
    exit "${2:-1}"
}
pass() { _log "$tool $(printf '%s ' "$@")"; exec "$(_real "$tool")" "$@"; }
# the script argument(s) of sed/awk may contain anything: keep them intact
long_opts() {  # reject any --long option (BSD tools take none of the GNU ones)
    for a in "$@"; do
        case "$a" in --) return 0 ;; --*) reject "illegal option -- ${a#--} ($a)" ;; esac
    done
}

case "$tool" in
sed)
    ere=0; inplace_suffix_next=0; scripts=(); i=0; args=("$@"); out=(); noscript=1
    while [ $i -lt ${#args[@]} ]; do
        a="${args[$i]}"
        case "$a" in
            --) out+=("$a"); i=$((i+1)); while [ $i -lt ${#args[@]} ]; do out+=("${args[$i]}"); i=$((i+1)); done; break ;;
            --*) reject "illegal option -- ${a#--}" ;;
            -i)  # GNU: no suffix. BSD: the NEXT argument is the backup suffix.
                nxt="${args[$((i+1))]-__none__}"
                if [ "$nxt" = "" ]; then out+=("-i"); i=$((i+2)); continue
                else reject "-i needs a backup-suffix argument: BSD sed would take '$nxt' as the suffix (use: sed -i '' ...)"; fi ;;
            -i*) out+=("$a") ;;       # -i.bak : same on both
            -e) scripts+=("${args[$((i+1))]-}"); out+=("$a" "${args[$((i+1))]-}"); noscript=0; i=$((i+2)); continue ;;
            -f) out+=("$a" "${args[$((i+1))]-}"); noscript=0; i=$((i+2)); continue ;;
            -E) ere=1; out+=("$a") ;;
            -r) reject "illegal option -- r (use -E)" ;;
            -z|-s) reject "illegal option -- ${a#-}" ;;
            -n|-u|-l) out+=("$a") ;;
            -[a-zA-Z]*)  # clustered flags, e.g. -ne SCRIPT
                rest="${a#-}"; ok=1
                while [ -n "$rest" ]; do
                    c="${rest:0:1}"; rest="${rest:1}"
                    case "$c" in
                        n|u|l) ;; E) ere=1 ;;
                        e) if [ -n "$rest" ]; then scripts+=("$rest"); rest=""; noscript=0; else scripts+=("${args[$((i+1))]-}"); out+=("${args[$((i+1))]-}"); noscript=0; i=$((i+1)); fi ;;
                        i) ;; r|z|s) reject "illegal option -- $c" ;;
                        *) reject "illegal option -- $c" ;;
                    esac
                done
                out+=("$a") ;;
            *)  if [ $noscript = 1 ]; then scripts+=("$a"); noscript=0; fi; out+=("$a") ;;
        esac
        i=$((i+1))
    done
    for s in "${scripts[@]}"; do
        msg="$(S="$s" ERE="$ere" perl -e '
            my $s=$ENV{S}; my $ere=$ENV{ERE}; my @m;
            while ($s =~ /(?:^|[;{}\n])\s*(?:[0-9\$,\/ ]*)?s(.)((?:\\.|(?!\1).)*)\1((?:\\.|(?!\1).)*)\1(\w*)/g) {
                my ($pat,$rep,$fl)=($2,$3,$4);
                push @m, "\\n or \\t in the replacement (BSD sed prints a literal n/t)" if $rep =~ /\\[nt]/;
                push @m, "s///I flag (GNU only)" if $fl =~ /[iI]/;
                push @m, "\\+ \\? or \\| in a basic regex (BSD sed matches them literally; use -E)" if !$ere && $pat =~ /\\[+?|]/;
                push @m, "\\t, \\s, \\w, \\d or \\b in the regex (not portable; use [[:space:]] etc.)" if $pat =~ /\\[tswdbSWD]/;
            }
            push @m, "GNU one-line a/i/c text (BSD needs a\\ + newline)" if $s =~ /(?:^|[;{}\n])\s*(?:[0-9\$,\/ ]*)?[aic]\s+[^\\\s]/;
            push @m, "0,/re/ or first~step address (GNU only)" if $s =~ /(?:^|[;\n])\s*(?:0,\/|\d+~\d+)/;
            print join("; ",@m);' 2>/dev/null)"
        [ -z "$msg" ] || reject "$msg: $s"
    done
    pass "${out[@]}" ;;
grep)
    for a in "$@"; do
        case "$a" in
            --) break ;;
            --perl-regexp) reject "illegal option -- perl-regexp (grep -P)" ;;
            --*) ;;
            -[a-zA-Z]*) case "${a#-}" in *P*) reject "invalid option -- P (grep -P / -oP is GNU only)" ;; esac ;;
        esac
    done
    pass "$@" ;;
date)
    prev=""
    for a in "$@"; do
        case "$a" in
            -d|-d*|--date|--date=*) reject "illegal option -- d (use date -j -f / date -r / date -v)" ;;
            -I|-I*|--iso-8601*|--rfc-*|-R|--utc|--universal|--*) reject "illegal option -- ${a#-} ($a)" ;;
            +*%N*|+*%-*|+*%\^*) reject "format uses a GNU extension (%N, %-x, %^x): $a" ;;
            -j|-v*|-f) reject "BSD date option '$a' cannot be emulated by the shim - fake it" ;;
        esac
    done
    pass "$@" ;;
stat)
    args=(); mode=gnu
    while [ $# -gt 0 ]; do
        case "$1" in
            -c|--format*|--printf*|-c*|--terse|-t|--file-system|--dereference) reject "illegal option -- ${1#-} (stat -c is GNU only; BSD uses stat -f FORMAT)" ;;
            -f) mode=bsd; fmt="${2-}"; shift ;;
            *) args+=("$1") ;;
        esac
        shift
    done
    if [ $mode = bsd ]; then
        g="$fmt"
        g="${g//%m/%Y}"; g="${g//%z/%s}"; g="${g//%Lp/%a}"; g="${g//%Sp/%A}"; g="${g//%N/%n}"
        g="${g//%u/%u}"; g="${g//%g/%g}"; g="${g//%Su/%U}"; g="${g//%Sg/%G}"
        case "$g" in *%[^YsaAnuUgG%]*) reject "BSD stat format '$fmt' cannot be emulated by the shim" ;; esac
        _log "stat -f $fmt (emulated as -c '$g') ${args[*]}"
        exec "$(_real stat)" -c "$g" "${args[@]}"
    fi
    pass "${args[@]}" ;;
readlink)
    for a in "$@"; do
        case "$a" in
            -f|-e|-m|-z|-q|-s|-v|--*) reject "illegal option -- ${a#-} (readlink -f does not exist before macOS 12.3; resolve in a loop or with cd/pwd -P)" ;;
            -[a-zA-Z]*) case "${a#-}" in *[femzqsv]*) reject "illegal option -- ${a#-}" ;; esac ;;
        esac
    done
    pass "$@" ;;
realpath) reject "command not found (macOS before 13 has no realpath)" 127 ;;
xargs)
    for a in "$@"; do
        case "$a" in
            -r|--no-run-if-empty|--*|-d|-a|-i|-e) reject "illegal option -- ${a#-} (BSD xargs: no -r/-d/-a/-i/long options; use -0 / -I)" ;;
            -[0-9A-Za-z]*) case "${a#-}" in *r*|*d*|*a*) case "${a#-}" in [IJLnPRSsEe]*) ;; *) reject "illegal option in $a" ;; esac ;; esac ;;
            --) break ;;
            [!-]*) break ;;
        esac
    done
    pass "$@" ;;
mktemp)
    has_t=0; has_tpl=0; pre=""; d=0; i=0; args=("$@")
    while [ $i -lt ${#args[@]} ]; do
        a="${args[$i]}"
        case "$a" in
            -d) d=1 ;;
            -u|-q) ;;
            -t) has_t=1; pre="${args[$((i+1))]-}"; i=$((i+1)) ;;
            --*|-p|--tmpdir*|--suffix*) reject "illegal option -- ${a#-} (BSD mktemp has -d -q -t -u only)" ;;
            -*) reject "illegal option -- ${a#-}" ;;
            *) has_tpl=1; tpl="$a" ;;
        esac
        i=$((i+1))
    done
    [ $has_t = 1 ] && [ -z "$pre" ] && reject "usage: -t needs a prefix"
    if [ $has_t = 0 ] && [ $has_tpl = 0 ]; then reject "usage: mktemp [-d] [-q] [-t prefix] [-u] template ... (BSD mktemp needs a template or -t)"; fi
    if [ $has_t = 1 ]; then
        set -- "${TMPDIR:-/tmp}/${pre}.XXXXXXXX"; [ $d = 1 ] && set -- -d "$@"; pass "$@"
    fi
    case "$tpl" in *XXX) ;; *) reject "template must end with X's: $tpl" ;; esac
    pass "$@" ;;
sort)
    for a in "$@"; do case "$a" in --parallel*|--batch-size*|-S|--buffer-size*|--compress*|--random-source*|--files0-from*) reject "illegal option -- ${a#-}" ;; esac; done
    pass "$@" ;;
cp|mv)
    for a in "$@"; do
        case "$a" in
            --) break ;;
            --*|-t|-T|-u) reject "illegal option -- ${a#-} (BSD $tool has no GNU long options, -t, -T, -u)" ;;
        esac
    done
    pass "$@" ;;
rm)
    for a in "$@"; do case "$a" in --) break ;; --*) reject "illegal option -- ${a#-} ($a)" ;; esac; done; pass "$@" ;;
ln)
    for a in "$@"; do case "$a" in --) break ;; --*|-r|-T|-t) reject "illegal option -- ${a#-} (ln -r/-T/-t and long options are GNU only)" ;; esac; done; pass "$@" ;;
chmod|chown)
    for a in "$@"; do case "$a" in --) break ;; --reference*|--*|-c) reject "illegal option -- ${a#-}" ;; esac; done; pass "$@" ;;
find)
    # BSD find needs a path first; GNU-only primaries are errors.
    first="${1-}"
    case "$first" in
        -H|-L|-P|-E|-X|-d|-s|-x|-f) ;;
        -*|"(" ) [ $# -gt 0 ] && reject "illegal option -- ${first#-} (BSD find needs a path before the expression: find . $first ...)" ;;
    esac
    for a in "$@"; do
        case "$a" in
            -printf|-fprintf|-regextype|-xtype|-executable|-readable|-writable|-quit|-ignore_readdir_race|-noignore_readdir_race|-files0-from|--*)
                reject "unknown primary or operator: $a" ;;
        esac
    done
    pass "$@" ;;
tar)
    for a in "$@"; do
        case "$a" in
            --xattrs*|--no-xattrs|--selinux|--acls|--transform*|--wildcards|--no-wildcards|--anchored|--no-anchored|--occurrence*|--overwrite|--warning*|--sparse|--totals|--checkpoint*|--one-file-system|--owner=*|--group=*|--mtime=*|--sort=*|--null|--files-from=*|--add-file*|--show-transformed*|--use-compress-program=*)
                reject "unrecognized option '$a' (bsdtar)" ;;
        esac
    done
    pass "$@" ;;
head)
    args=("$@"); i=0
    while [ $i -lt ${#args[@]} ]; do
        a="${args[$i]}"
        case "$a" in
            -n|-c) n="${args[$((i+1))]-}"; case "$n" in -[0-9]*) reject "illegal line count -- $n (head -n -N is GNU only)" ;; esac; i=$((i+1)) ;;
            -n-*|-c-*|-n\ -*) reject "illegal line count -- $a (head -n -N is GNU only)" ;;
            --*) reject "illegal option -- ${a#-}" ;;
            -q|-v|-z) reject "illegal option -- ${a#-}" ;;
        esac
        i=$((i+1))
    done
    pass "$@" ;;
tail)
    for a in "$@"; do case "$a" in --*) reject "illegal option -- ${a#-}" ;; -q|-s|-z|--pid*) reject "illegal option -- ${a#-}" ;; esac; done; pass "$@" ;;
base64)
    for a in "$@"; do
        case "$a" in
            -w|-w*|--wrap*|--ignore-garbage|-i) reject "illegal option -- ${a#-} (BSD base64: no -w; output is unwrapped by default)" ;;
            -d) reject "illegal option -- d (macOS < 13 base64 decodes with -D)" ;;
        esac
    done
    pass "$@" ;;
install)
    for a in "$@"; do case "$a" in -D|--*|-t|-T|-v) reject "illegal option -- ${a#-} (BSD install has no -D/-t/-T/-v; mkdir -p first)" ;; esac; done; pass "$@" ;;
ls)
    for a in "$@"; do
        case "$a" in
            --) break ;;
            --color*|--time-style*|--group-directories-first|--full-time|--human-readable|--sort*|--ignore*|--hide*|-v|-X|-N|-I) reject "illegal option -- ${a#-} (GNU ls only)" ;;
        esac
    done
    pass "$@" ;;
du)
    for a in "$@"; do case "$a" in --*|-b|--apparent-size) reject "illegal option -- ${a#-}" ;; esac; done; pass "$@" ;;
getopt)
    case "${1-}" in
        -o|-l|-n|-u|-q|-Q|-s|-T|--*|-a*|-[a-zA-Z]*) case "$1" in -o|-l|-n|--*|-u|-q|-Q|-s|-T|-a) reject "BSD getopt takes 'getopt optstring args' - GNU options (-o/-l/-n/--long) are not supported" ;; esac ;;
    esac
    pass "$@" ;;
wc)
    # BSD wc right-aligns counts to 8 columns when reading stdin - scripts that
    # compare the output as a string break only on a Mac. Reproduce that.
    case "$*" in
        ""|"-l"|"-c"|"-w"|"-m")
            n="$("$(_real wc)" "$@")"; printf '%8d\n' "$n"; exit 0 ;;
    esac
    pass "$@" ;;
awk)
    S="$*" perl -e 'exit(($ENV{S} =~ /\b(gensub|strftime|systime|PROCINFO|asorti?|patsplit|BEGINFILE|ENDFILE|FPAT|IGNORECASE|RT|toupper_|and|or|xor|lshift|rshift|compl|mktime|strtonum|isarray|typeof)\s*\(|\@include|--re-interval|\\[<>y]/) ? 1 : 0)' \
        || reject "gawk-only feature in the awk program (macOS awk is the one-true-awk)"
    pass "$@" ;;
cut)
    for a in "$@"; do case "$a" in --complement|--output-delimiter*|--*) reject "illegal option -- ${a#-}" ;; esac; done; pass "$@" ;;
sleep)
    case "${1-}" in infinity|*[smhd]) reject "invalid time interval '$1' (BSD sleep takes seconds only)" ;; esac; pass "$@" ;;
touch)
    for a in "$@"; do case "$a" in --*|-d) reject "illegal option -- ${a#-} (use touch -t / -r)" ;; esac; done; pass "$@" ;;
ps)
    for a in "$@"; do case "$a" in --*|-C|-H|-j) reject "illegal option -- ${a#-}" ;; esac; done
    # SAFETY: a whole-system listing would let uninstall.sh / update.sh `kill` the
    # HOST's real services (it happened once: the live console was restarted).
    # Listings of all processes come back empty; ps -p PID still works.
    case " $* " in *" -e"*|*" -A"*|*" -ax"*|*" ax"*) _log "ps $* (hidden: whole-system listing)"; exit 0 ;; esac
    pass "$@" ;;
env)
    for a in "$@"; do case "$a" in -S|--*|-C|-0) reject "illegal option -- ${a#-}" ;; -*) ;; *) break ;; esac; done; pass "$@" ;;
hostname)
    for a in "$@"; do case "$a" in -I|-i|--*|-A) reject "illegal option -- ${a#-}" ;; esac; done; pass "$@" ;;
*)
    echo "bsd_dispatch.sh: no rule for '$tool'" >&2; exit 127 ;;
esac
