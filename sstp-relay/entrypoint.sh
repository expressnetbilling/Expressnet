#!/bin/sh
set -eu

STATE_DIR="${SOFTETHER_STATE_DIR:-/var/lib/softether}"
SOURCE_DIR="${SOFTETHER_SOURCE_DIR:-/opt/softether}"
SSTP_HUB="${SSTP_HUB:-EXPRESSNET}"
SSTP_SUBNET="${SSTP_SUBNET:-10.10.10.0/24}"
SSTP_GATEWAY_IP="${SSTP_GATEWAY_IP:-10.10.10.1}"
MIKROTIK_STATIC_IP="${MIKROTIK_STATIC_IP:-10.10.10.2}"
RELAY_MODE="${RELAY_MODE:-direct-api}"

if [ ! -x "${STATE_DIR}/vpnserver/vpnserver" ]; then
    echo "Initialising persistent SoftEther state in ${STATE_DIR}."
    mkdir -p "$STATE_DIR"
    cp -a "${SOURCE_DIR}/." "$STATE_DIR/"
fi

export SOFTETHER_STATE_DIR="$STATE_DIR"
/usr/local/bin/preflight.sh
/usr/local/bin/configure-softether.sh

cleanup() {
    "${STATE_DIR}/vpnserver/vpnserver" stop >/dev/null 2>&1 || true
    exit 0
}
trap cleanup INT TERM

if [ "$RELAY_MODE" = "sstp-only" ]; then
    echo "SSTP server is running in sstp-only mode. No RouterOS API listener will be exposed."
    while :; do sleep 3600 & wait $!; done
fi

TAP_DEVICE="${SSTP_TAP_DEVICE:-tap_${SSTP_TAP_NAME:-sstpapi}}"
PREFIX="${SSTP_SUBNET#*/}"

if ! ip link show dev "$TAP_DEVICE" >/dev/null 2>&1; then
    echo "ERROR: expected SoftEther TAP device '$TAP_DEVICE' was not created." >&2
    echo "This runtime cannot provide a host-routable SSTP hub; direct API forwarding is unsafe to advertise." >&2
    cleanup
    exit 78
fi

ip link set dev "$TAP_DEVICE" up
ip addr replace "${SSTP_GATEWAY_IP}/${PREFIX}" dev "$TAP_DEVICE"

# Refuse to create listeners until the OS route actually points into the hub.
if ! ip route get "$MIKROTIK_STATIC_IP" | grep -q "dev ${TAP_DEVICE}"; then
    echo "ERROR: ${MIKROTIK_STATIC_IP} is not routed through ${TAP_DEVICE}." >&2
    echo "SSTP may be connected, but the backend-to-router API path is not available." >&2
    cleanup
    exit 78
fi

echo "Starting private RouterOS API relays to ${MIKROTIK_STATIC_IP}:8728 and :8729."
socat TCP-LISTEN:8728,reuseaddr,fork,keepalive,nodelay TCP:"${MIKROTIK_STATIC_IP}":8728,connect-timeout=10 &
api_pid=$!
socat TCP-LISTEN:8729,reuseaddr,fork,keepalive,nodelay TCP:"${MIKROTIK_STATIC_IP}":8729,connect-timeout=10 &
api_ssl_pid=$!

wait "$api_pid" "$api_ssl_pid"

