# Native RadSec on Railway

Expressnet terminates mutually authenticated RadSec directly in its native
Django listener. It does not use FreeRADIUS and it does not expose UDP RADIUS.

```text
MikroTik RouterOS 7 -- mTLS / TCP --> Railway TCP Proxy --> native runradsec --> PostgreSQL
```

## Deployment checklist

1. Create a separate Railway service from `deploy/radsec/Dockerfile`.
2. Add a persistent volume at `/run/expressnet-radsec` if the service creates
   its own CA. Do not delete it: deleting it invalidates every router client
   certificate signed by that CA.
3. In Railway Networking, create a **TCP Proxy** to service port `2083`.
   Railway supplies `RAILWAY_TCP_PROXY_DOMAIN` and
   `RAILWAY_TCP_PROXY_PORT`; the port is deliberately not assumed to be 2083
   outside the service.
4. Give the web service and RadSec service the same PostgreSQL `DATABASE_URL`.
   When they are separate Railway services, give both the same
   `RADSEC_CA_CERT_PEM_B64` and `RADSEC_CA_KEY_PEM_B64`, so the web service can
   issue router client certificates and the listener can verify them.
5. Redeploy the RadSec service after the proxy exists. Its startup script
   creates or validates the root CA, reissues the server certificate when the
   proxy hostname changes, and listens on TCP 2083 internally.
6. Re-run **RadSec bootstrap** for existing routers. New routers receive a
   unique `expressnet-radsec-...` client certificate and create a `/radius`
   entry using the proxy host and external proxy port.

The CA private key is supplied at runtime or stored on the mounted volume; it
is never included in the Docker image. Key files are mode `0400`, certificates
are mode `0444`, and the PKI directory is mode `0700`.

## RouterOS provisioning behavior

The generated script imports `ca.pem` and the router-specific PKCS#12 bundle,
trusts the CA, finds the private client certificate by its unique CN, and
configures `/radius service=ppp,hotspot protocol=radsec secret=radsec` with the
external TCP-proxy port. It enables PPP and Hotspot accounting with five-minute
interim updates, enables NTP, and installs a five-minute DNS refresh scheduler.
The scheduler changes `/radius address` only after a non-empty successful DNS
lookup, so a temporary resolver failure cannot remove the last working address.

**VERIFY ON HARDWARE:** RouterOS releases vary in the exact acceptance of the
`/radius certificate=`, `protocol=radsec`, `radsec-timeout=`, and Hotspot
`radius-interim-update=` parameters. Verify them on the target RouterOS 7.x
device with `/radius print detail`, `/ppp aaa print`, and
`/ip hotspot profile print detail` after import.

## Disconnects and speed changes behind CGNAT

RadSec is outbound TCP from the router. It cannot make Railway reach a router
on UDP 3799 when that router is behind CGNAT or Starlink. The primary immediate
disconnect path is the existing RouterOS API client over the router management
address (normally a WireGuard address): it removes matching PPP active and
Hotspot active sessions. Restrict RouterOS API/REST access to the WireGuard
subnet with a firewall rule; do not expose it to the Internet.

For a hub with WireGuard subnet `10.77.0.0/24`, allocate one `/32` to each
router and set that router's `mikrotik_host` to its WireGuard address. The hub
peer must include the router management address in `AllowedIPs`; the RouterOS
peer must include only the hub management address/subnet. On RouterOS, permit
only the hub source before the general input drop rule, for example:

```routeros
/ip firewall filter add chain=input action=accept src-address=10.77.0.1 protocol=tcp dst-port=8728 comment="Expressnet API over WireGuard"
/ip service set api address=10.77.0.1/32 disabled=no
```

The hub creates one WireGuard peer per router with that router's public key and
`allowed-ips=10.77.0.2/32`. The router creates one peer pointing to the hub's
public endpoint, with `allowed-address=10.77.0.1/32` and persistent keepalive
enabled when it is behind NAT. Never reuse a private key or assign the same
WireGuard IP to two routers.

**VERIFY ON HARDWARE:** Use the API port actually selected for the installed
RouterOS version (binary API `8728`, or REST only when explicitly enabled),
and test the rule from the hub before closing an existing management session.

Set the tenant `radius_disconnect_strategy` to `router_api,coa` only when the
router API management path is available. CoA is attempted only as a fallback
for a globally routable NAS address; it is never useful for a private,
CGNAT, or synthetic RadSec NAS address. If the router is offline, the safe
fallback is the next re-auth: five-minute interim accounting plus the package
Session-Timeout bounds how long an old policy can remain active.

## Verification and troubleshooting

```bash
docker compose up -d --build radius
docker compose logs -f radius
```

The service log must show `Native RadSec server listening` and, when a router
connects, `accepted mutually authenticated client=expressnet-radsec-...`.
On the router, check the client certificate has a private key, the system clock
is synchronized, and `/radius monitor` reports a TLS connection. A successful
customer login produces an Access-Request, Access-Accept/Reject, then
Accounting-Start and five-minute Interim-Updates in the RadSec service logs.
