#!/bin/sh
# Mendicant per-task sandbox init. Runs directly as UID 10001:10001 (no root or
# gosu privilege drop needed, so it works under cap_drop=ALL and
# no-new-privileges). Never writes to the read-only root filesystem.
set -eu

if [ "$(id -u)" = "0" ]; then
    echo "sandbox-init: refusing to run as root (expected container user 10001:10001)" >&2
    exit 70
fi

if [ -n "${MENDICANT_CA_CERT_PEM:-}" ]; then
    case "$MENDICANT_CA_CERT_PEM" in
        *"PRIVATE KEY"*)
            echo "sandbox-init: refusing private key material in CA env" >&2
            exit 70
            ;;
    esac
fi

BUNDLE_DIR="${MENDICANT_CA_BUNDLE_DIR:-/tmp/mendicant-ca}"
SYS_CA="${MENDICANT_SYSTEM_CA_BUNDLE:-/etc/ssl/certs/ca-certificates.crt}"
mkdir -p "$BUNDLE_DIR"

if [ -r "$SYS_CA" ]; then
    cat "$SYS_CA" > "$BUNDLE_DIR/ca-certificates.crt"
else
    : > "$BUNDLE_DIR/ca-certificates.crt"
fi

if [ -n "${MENDICANT_CA_CERT_PEM:-}" ]; then
    printf '%s\n' "$MENDICANT_CA_CERT_PEM" > "$BUNDLE_DIR/mendicant-proxy.crt"
    chmod 0644 "$BUNDLE_DIR/mendicant-proxy.crt" 2>/dev/null || true
    printf '\n' >> "$BUNDLE_DIR/ca-certificates.crt"
    cat "$BUNDLE_DIR/mendicant-proxy.crt" >> "$BUNDLE_DIR/ca-certificates.crt"
fi
chmod 0644 "$BUNDLE_DIR/ca-certificates.crt" 2>/dev/null || true

# Exports below apply to PID 1; build_container_spec and sidecar /exec also set
# these vars on every exec process because docker exec does not inherit PID 1 env.
export SSL_CERT_FILE="$BUNDLE_DIR/ca-certificates.crt"
export CURL_CA_BUNDLE="$BUNDLE_DIR/ca-certificates.crt"
export REQUESTS_CA_BUNDLE="$BUNDLE_DIR/ca-certificates.crt"
export HOME="${HOME:-/home/sandbox}"
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# Never emit NO_PROXY exclusions that could bypass the recording proxy.
export NO_PROXY=""
export no_proxy=""

# Readiness marker written last so the sidecar probe never observes a half-written bundle.
: > "$BUNDLE_DIR/.ready"

if [ "$#" -eq 0 ]; then
    set -- /usr/bin/sleep infinity
fi
exec "$@"
