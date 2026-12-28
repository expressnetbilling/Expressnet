#!/bin/sh
set -eu

require_env() {
    var_name="$1"
    eval "var_value=\${$var_name:-}"
    if [ -z "$var_value" ]; then
        echo "ERROR: $var_name must be set." >&2
        exit 64
    fi
}

require_env SSTP_USER
require_env SSTP_PASSWORD
require_env VPN_SERVER_PASSWORD
require_env SSTP_HUB_PASSWORD

SSTP_HUB="${SSTP_HUB:-EXPRESSNET}"
SSTP_SUBNET="${SSTP_SUBNET:-10.10.10.0/24}"
SSTP_GATEWAY_IP="${SSTP_GATEWAY_IP:-10.10.10.1}"
MIKROTIK_STATIC_IP="${MIKROTIK_STATIC_IP:-10.10.10.2}"
SSTP_PORT="${SSTP_PORT:-443}"

case "$SSTP_PORT" in
    *[!0-9]*|'') echo "ERROR: SSTP_PORT must be numeric." >&2; exit 64 ;;
esac

# Validate all three addresses as a single network and obtain the mask used by
# SecureNAT. Python is already present in the runtime for test_api.py.
SSTP_NETMASK="$(python3 - "$SSTP_SUBNET" "$SSTP_GATEWAY_IP" "$MIKROTIK_STATIC_IP" <<'PY'
import ipaddress
import sys

network = ipaddress.ip_network(sys.argv[1], strict=True)
gateway = ipaddress.ip_address(sys.argv[2])
router = ipaddress.ip_address(sys.argv[3])
if gateway not in network or router not in network or gateway == router:
    raise SystemExit("SSTP_GATEWAY_IP and MIKROTIK_STATIC_IP must be distinct addresses inside SSTP_SUBNET")
print(network.netmask)
PY
)" || {
    echo "ERROR: invalid SSTP_SUBNET/SSTP_GATEWAY_IP/MIKROTIK_STATIC_IP combination." >&2
    exit 64
}

VPN_SERVER_DIR="${SOFTETHER_STATE_DIR}/vpnserver"
VPNCMD="${SOFTETHER_STATE_DIR}/vpncmd/vpncmd"
VPNSERVER="${VPN_SERVER_DIR}/vpnserver"
# Caddy owns the public HTTPS socket on this host.  SoftEther's default
# ``vpncmd localhost`` therefore reaches Caddy on 443 and fails with a
# protocol error.  Keep management local and use SoftEther's own 5555
# listener; SSTP itself continues to use the configured public port.
VPNCMD_HOST="${SOFTETHER_MANAGEMENT_HOST:-localhost:5555}"
export VPNCMD VPNCMD_HOST
CERT_DIR="${SOFTETHER_STATE_DIR}/certs"
CERT_FILE="${CERT_DIR}/server.crt"
KEY_FILE="${CERT_DIR}/server.key"

mkdir -p "$CERT_DIR"

if [ -n "${TLS_CERT_PEM:-}" ] || [ -n "${TLS_KEY_PEM:-}" ]; then
    if [ -z "${TLS_CERT_PEM:-}" ] || [ -z "${TLS_KEY_PEM:-}" ]; then
        echo "ERROR: set both TLS_CERT_PEM and TLS_KEY_PEM, or neither to generate a self-signed certificate." >&2
        exit 64
    fi
    umask 077
    printf '%s\n' "$TLS_CERT_PEM" > "$CERT_FILE"
    printf '%s\n' "$TLS_KEY_PEM" > "$KEY_FILE"
elif [ ! -s "$CERT_FILE" ] || [ ! -s "$KEY_FILE" ]; then
    echo "No TLS_CERT_PEM/TLS_KEY_PEM supplied; generating a self-signed SSTP certificate."
    umask 077
    openssl req -x509 -newkey rsa:3072 -nodes -sha256 -days 825 \
        -subj "/CN=${TLS_CERT_COMMON_NAME:-sstp-relay}" \
        -keyout "$KEY_FILE" -out "$CERT_FILE"
fi

if [ ! -x "$VPNSERVER" ] || [ ! -x "$VPNCMD" ]; then
    echo "ERROR: SoftEther binaries are missing from $SOFTETHER_STATE_DIR." >&2
    exit 70
fi

"$VPNSERVER" start

# vpnserver returns before its local management listener has finished
# initialising.  On a new volume it also persists RSA material, which can take
# several seconds.  Waiting here avoids racing the first administrator probe.
sleep 15

# SoftEther has an interactive password creation flow only on its first run.
# First probe the configured administrator password; only a pristine state
# needs the two prompted values (password and confirmation).  This avoids
# feeding a blank value into the fresh-server password prompt and also fails
# closed when an existing state uses a different administrator password.
if ! timeout 10 "$VPNCMD" "$VPNCMD_HOST" /SERVER "/PASSWORD:${VPN_SERVER_PASSWORD}" /CMD ServerInfoGet >/dev/null 2>&1; then
    if ! timeout 40 expect <<'EXPECT' >/dev/null 2>&1
set timeout 30
spawn $env(VPNCMD) $env(VPNCMD_HOST) /SERVER /CMD:ServerPasswordSet
expect {
    "Password:" { send -- "$env(VPN_SERVER_PASSWORD)\r" }
    timeout { exit 1 }
}
expect {
    "Confirm input:" { send -- "$env(VPN_SERVER_PASSWORD)\r" }
    timeout { exit 1 }
}
expect {
    "command completed successfully." {}
    timeout { exit 1 }
}
send -- "exit\r"
expect eof
EXPECT
    then
        echo "ERROR: unable to initialise or authenticate the SoftEther administrator password." >&2
        exit 70
    fi
fi

server_cmd() {
    # vpncmd accepts /CMD followed by a command and its individual arguments.
    # Keep the timeout so a malformed persisted config cannot leave a relay
    # permanently half-started.
    timeout 30 "$VPNCMD" "$VPNCMD_HOST" /SERVER "/PASSWORD:${VPN_SERVER_PASSWORD}" /CMD "$@"
}

hub_cmd() {
    # Selecting /HUB switches vpncmd to virtual-hub administrator mode, which
    # authenticates with that hub's password rather than the server-wide
    # administrator password.
    timeout 30 "$VPNCMD" "$VPNCMD_HOST" /SERVER "/PASSWORD:${SSTP_HUB_PASSWORD}" "/HUB:${SSTP_HUB}" /CMD "$@"
}

# HubCreate is deliberately idempotent.  The following password and DHCP
# commands must still succeed, so an unexpected creation failure is not hidden.
server_cmd HubCreate "$SSTP_HUB" "/PASSWORD:${SSTP_HUB_PASSWORD}" >/dev/null 2>&1 || true
hub_cmd UserCreate "$SSTP_USER" /GROUP:none /REALNAME:none /NOTE:Expressnet-MikroTik >/dev/null 2>&1 || true
hub_cmd UserPasswordSet "$SSTP_USER" "/PASSWORD:${SSTP_PASSWORD}" >/dev/null

# One router account and a one-address pool deliberately make the address
# stable. Do not reuse this relay for additional routers without a distinct hub
# and non-overlapping pool.
hub_cmd SecureNatHostSet /MAC:00AC00000001 "/IP:${SSTP_GATEWAY_IP}" "/MASK:${SSTP_NETMASK}" >/dev/null
hub_cmd DhcpSet "/START:${MIKROTIK_STATIC_IP}" "/END:${MIKROTIK_STATIC_IP}" "/MASK:${SSTP_NETMASK}" /EXPIRE:7200 "/GW:${SSTP_GATEWAY_IP}" "/DNS:${SSTP_GATEWAY_IP}" /DOMAIN:sstp.local /LOG:yes >/dev/null
hub_cmd SecureNatEnable >/dev/null

server_cmd SstpEnable yes >/dev/null
server_cmd ListenerCreate "$SSTP_PORT" >/dev/null 2>&1 || true
server_cmd ListenerEnable "$SSTP_PORT" >/dev/null
server_cmd ServerCertSet "/LOADCERT:${CERT_FILE}" "/LOADKEY:${KEY_FILE}" >/dev/null

if [ "${RELAY_MODE:-direct-api}" = "direct-api" ]; then
    # A Linux SoftEther local bridge with /TAP:yes creates a host-visible TAP
    # adapter named tap_<device>.  That is the route used by the local socat
    # listeners; a SecureNAT-only hub is not enough for another Railway service
    # to reach the router address.
    TAP_NAME="${SSTP_TAP_NAME:-sstpapi}"
    server_cmd BridgeCreate "$SSTP_HUB" "/DEVICE:${TAP_NAME}" /TAP:yes >/dev/null 2>&1 || true
fi

echo "SoftEther configured: hub=${SSTP_HUB}, pool=${MIKROTIK_STATIC_IP}, SSTP port=${SSTP_PORT}."

