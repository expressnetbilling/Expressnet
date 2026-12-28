#!/bin/sh
set -eu

# SSTP itself can run using SoftEther SecureNAT in user space.  Reaching the
# MikroTik *from another Railway service*, however, requires a host-visible TAP
# interface and a route into the virtual hub.  Do not silently start a broken
# direct API relay when Railway has not granted those capabilities.

mode="${RELAY_MODE:-direct-api}"

if [ "$mode" = "sstp-only" ]; then
    echo "RELAY_MODE=sstp-only: starting SSTP only; API forwarding is intentionally disabled."
    exit 0
fi

if [ "$mode" != "direct-api" ]; then
    echo "ERROR: RELAY_MODE must be direct-api or sstp-only, not '$mode'." >&2
    exit 64
fi

if [ ! -c /dev/net/tun ]; then
    echo "ERROR: /dev/net/tun is unavailable. Railway cannot create the TAP interface required for direct API relay mode." >&2
    echo "Set RELAY_MODE=sstp-only only to test the SSTP handshake, or deploy this service on a runtime with /dev/net/tun and CAP_NET_ADMIN." >&2
    exit 78
fi

# Linux interface names are limited to 15 characters. Keep this transient TAP
# probe short so an overlong name is never misreported as a missing capability.
probe="stp$$"
if ! ip tuntap add dev "$probe" mode tap 2>/dev/null; then
    echo "ERROR: CAP_NET_ADMIN is unavailable. Railway cannot create the TAP interface required for direct API relay mode." >&2
    echo "Set RELAY_MODE=sstp-only only to test the SSTP handshake, or deploy this service on a runtime with /dev/net/tun and CAP_NET_ADMIN." >&2
    exit 78
fi
ip link delete "$probe" 2>/dev/null || true

echo "Network capability preflight passed: TUN/TAP and CAP_NET_ADMIN are available."

