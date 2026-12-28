# Expressnet SSTP RouterOS API relay

This directory is a separate Railway service.  It accepts an outbound MikroTik
SSTP connection, then publishes private TCP listeners on its Railway private
network:

```
main backend ── sstp-relay.railway.internal:8728 ── SSTP ── MikroTik:8728
                                                   (10.10.10.2)
```

It never opens the RouterOS API to the public Internet.  Railway's public TCP
Proxy is used only for the router's outbound SSTP connection.

## Important Railway capability gate

This architecture needs a host-visible TAP interface and an OS route from the
relay container to the SSTP virtual hub.  `RELAY_MODE=direct-api` (the default)
checks both `/dev/net/tun` and `CAP_NET_ADMIN`, then fails with a clear deploy
error if either is unavailable.  That is intentional: SoftEther's user-space
SecureNAT can accept SSTP without those privileges, but it cannot make a
separate Railway service transparently reach the router API by itself.

Set `RELAY_MODE=sstp-only` only to prove the SSTP client handshake.  It does
not expose ports 8728/8729 and is not a substitute for direct RouterOS API
access.  If the direct-mode preflight fails on Railway Hobby, run this exact
container on a small VPS or another runtime that provides `/dev/net/tun` and
`CAP_NET_ADMIN`; keep the backend on Railway and point it at that private relay
over a secured network.  Do not describe a `sstp-only` deployment as synced.

Also validate that the assigned Railway TCP Proxy is true TCP/TLS pass-through
for SSTP before production.  SSTP carries its own TLS handshake; a proxy that
terminates or rewrites TLS cannot relay SSTP.  The router connection test in
step 6 is the authoritative check.

## 1. Deploy the standalone service

1. Commit this `sstp-relay/` directory.  In the same Railway project as the
   backend, create **New Service → GitHub Repo**.
2. In the service settings set **Root Directory** to `/sstp-relay` (Railway UI
   versions that reject a leading slash use `sstp-relay`).  The included
   `railway.toml` builds its local `Dockerfile`.
3. Add a Railway Volume mounted at `/var/lib/softether`.  This preserves the
   SoftEther configuration and generated self-signed certificate across
   deploys.  Do not share this volume with the backend.
4. Create a **TCP Proxy** that forwards to the service's internal port `443`.
   Railway will display a hostname and a TCP port.  Record both exactly; the
   port can be something other than 443.  Use them in `mikrotik-setup.rsc`.
   Do not add a normal HTTPS domain for SSTP.
5. Configure the variables below, deploy, and read the first deploy log.  It
   must contain `Network capability preflight passed` followed by
   `Starting private RouterOS API relays`.  Any TUN/TAP error means this
   Railway runtime cannot satisfy the direct-relay requirement.

### Required Railway variables

| Variable | Example / purpose |
| --- | --- |
| `SSTP_USER` | `router-citynet-01` |
| `SSTP_PASSWORD` | Long unique router password |
| `VPN_SERVER_PASSWORD` | Long unique SoftEther server-admin password |
| `SSTP_HUB_PASSWORD` | Long unique virtual-hub password |
| `SSTP_SUBNET` | `10.10.10.0/24` |
| `SSTP_GATEWAY_IP` | `10.10.10.1` |
| `MIKROTIK_STATIC_IP` | `10.10.10.2` |
| `RELAY_MODE` | `direct-api` |

Optional variables:

| Variable | Meaning |
| --- | --- |
| `TLS_CERT_PEM` and `TLS_KEY_PEM` | Matching PEM certificate/key. Set both for production. If neither is set, a self-signed certificate is generated in the mounted volume. |
| `TLS_CERT_COMMON_NAME` | CN only for the generated test certificate. |
| `SSTP_PORT` | Container listener; leave as `443` for the TCP Proxy target. |
| `SSTP_HUB` | Hub name, defaults to `EXPRESSNET`. |
| `SSTP_TAP_NAME` | SoftEther TAP bridge suffix, defaults to `sstpapi` (device `tap_sstpapi`). |
| `SSTP_TAP_DEVICE` | Only if your verified SoftEther runtime gives the TAP adapter a non-default name. |

Treat all passwords and PEM values as Railway secrets.  Do not put them in a
Git commit, RouterOS export shared with others, or a frontend environment
variable.  `VPN_SERVER_PASSWORD` is persisted in the SoftEther configuration;
do not rotate that variable by itself. Rotate it through the SoftEther admin
command in a planned maintenance window, then update the Railway secret.

## 2. Configure the MikroTik

1. Copy `mikrotik-setup.rsc` to the router and replace its four `REPLACE_*`
   values, including the TCP Proxy host **and** TCP Proxy port.
2. Import it in a terminal with `/import mikrotik-setup.rsc`, or paste the
   commands after reviewing existing firewall ordering.  It only creates the
   `sstp-expressnet` client and one labelled firewall rule.
3. Verify the client:

   ```routeros
   /interface sstp-client monitor sstp-expressnet once
   /ip address print where interface=sstp-expressnet
   ```

   It should show the router address `10.10.10.2` and an established session.
   `keepalive-timeout=60` plus `disabled=no` provides persistent reconnect after
   an ISP drop/reboot; RouterOS always initiates the connection outbound, so no
   public router IP or inbound WAN port forwarding is needed.

The generated self-signed certificate requires
`verify-server-certificate=no`, which is acceptable only for a controlled
initial test.  For production, provide a certificate whose name matches the
TCP Proxy hostname (normally via a custom TCP proxy domain), import the issuing
CA into RouterOS, and set `verify-server-certificate=yes` as documented in the
script.

## 3. Verify from the backend private network

From a shell in the main backend Railway service (not your laptop), copy or run
the standalone test script with its own temporary API credential:

```sh
export ROUTER_API_HOST='sstp-relay.railway.internal'
export ROUTER_API_PORT=8728
export ROUTER_API_USER='router-api-test'
export ROUTER_API_PASSWORD='a-long-temporary-password'
python3 sstp-relay/test_api.py
```

Expected result:

```
OK: authenticated to RouterOS API at sstp-relay.railway.internal:8728
```

For API-SSL set `ROUTER_API_PORT=8729 ROUTER_API_TLS=true`.  Set
`ROUTER_API_TLS_VERIFY=true` only after installing a certificate that the
backend trusts.  Keep the existing app unchanged until this test succeeds;
then configure its router host to `sstp-relay.railway.internal` and API port
`8728` (or 8729 with its TLS settings).

## Operations and limits

- This relay intentionally supports one static router address per virtual hub.
  Create a separate service/hub and non-overlapping subnet per router unless
  you extend address allocation and routing deliberately.
- The TCP Proxy must remain mapped to container port 443.  Port 8728/8729 are
  private Railway listeners only; never create public TCP proxies for them.
- A normal Railway public HTTPS domain is not an SSTP endpoint.  Only the TCP
  Proxy host/port belongs in the MikroTik `connect-to`/`port` fields.
- The system's existing RADIUS service is deliberately not changed by this
  isolated relay.  Remove it in Railway only after identifying its exact
  service, confirming it has no active subscribers/dependencies, and taking a
  backup; that operational deletion cannot safely be inferred from this repo.

