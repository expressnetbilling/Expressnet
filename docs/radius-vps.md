# RADIUS transport

Expressnet uses native RadSec, not public UDP RADIUS. See
[Native RadSec on Railway](radsec-vps.md) for the deployment, RouterOS
provisioning, accounting, and CGNAT disconnect guidance.

Do not open UDP 1812, 1813, or 3799 on Railway. The supported router-to-cloud
AAA transport is mutually authenticated TLS over the Railway TCP Proxy.
