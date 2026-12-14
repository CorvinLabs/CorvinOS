# install_netenv.sh - make the network environment of the CALLER reach every tool the installer
# runs (curl, wget, git, uv, Node.js/npm). POSIX sh, meant to be SOURCED (`. scripts/install_netenv.sh`);
# it only exports variables that are unset, it never overrides an explicit choice.
#
# Why: the tools do not read the same variables. A corporate TLS-inspecting proxy needs its CA
# in each of them, and an operator who set only one of the well-known variables (usually
# SSL_CERT_FILE or REQUESTS_CA_BUNDLE) got "certificate verify failed" from the others:
#   curl  reads CURL_CA_BUNDLE and ignores SSL_CERT_FILE      git  reads GIT_SSL_CAINFO
#   Node  reads NODE_EXTRA_CA_CERTS only                      uv   reads SSL_CERT_FILE (UV_NATIVE_TLS)
# and wget / curl read the lower-case proxy variables where the rest read the upper-case ones.

_corvin_ca=""
for _v in "${SSL_CERT_FILE:-}" "${REQUESTS_CA_BUNDLE:-}" "${CURL_CA_BUNDLE:-}" "${NODE_EXTRA_CA_CERTS:-}" "${GIT_SSL_CAINFO:-}"; do
    if [ -n "$_v" ] && [ -f "$_v" ]; then _corvin_ca="$_v"; break; fi
done
if [ -n "$_corvin_ca" ]; then
    export SSL_CERT_FILE="${SSL_CERT_FILE:-$_corvin_ca}"
    export CURL_CA_BUNDLE="${CURL_CA_BUNDLE:-$_corvin_ca}"
    export NODE_EXTRA_CA_CERTS="${NODE_EXTRA_CA_CERTS:-$_corvin_ca}"
    export GIT_SSL_CAINFO="${GIT_SSL_CAINFO:-$_corvin_ca}"
    export REQUESTS_CA_BUNDLE="${REQUESTS_CA_BUNDLE:-$_corvin_ca}"
fi
unset _corvin_ca _v

# Proxy variables: whichever spelling the operator used, set the other one.
if [ -n "${HTTPS_PROXY:-}" ] && [ -z "${https_proxy:-}" ]; then export https_proxy="$HTTPS_PROXY"; fi
if [ -n "${https_proxy:-}" ] && [ -z "${HTTPS_PROXY:-}" ]; then export HTTPS_PROXY="$https_proxy"; fi
if [ -n "${HTTP_PROXY:-}" ] && [ -z "${http_proxy:-}" ]; then export http_proxy="$HTTP_PROXY"; fi
if [ -n "${http_proxy:-}" ] && [ -z "${HTTP_PROXY:-}" ]; then export HTTP_PROXY="$http_proxy"; fi
if [ -n "${NO_PROXY:-}" ] && [ -z "${no_proxy:-}" ]; then export no_proxy="$NO_PROXY"; fi
if [ -n "${no_proxy:-}" ] && [ -z "${NO_PROXY:-}" ]; then export NO_PROXY="$no_proxy"; fi
# The installer talks to its own console on localhost: a proxy must never see that.
case ",${NO_PROXY:-}," in *,127.0.0.1,*|*,localhost,*) ;; *)
    if [ -n "${HTTP_PROXY:-}${HTTPS_PROXY:-}" ]; then
        export NO_PROXY="${NO_PROXY:+$NO_PROXY,}127.0.0.1,localhost,::1"; export no_proxy="$NO_PROXY"
    fi ;;
esac
