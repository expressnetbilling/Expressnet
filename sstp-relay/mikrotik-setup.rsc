# Expressnet SSTP client for one MikroTik router (RouterOS v6 and v7).
#
# Before importing, replace the four values below.  railwayHost is the hostname
# and railwayPort is the port assigned by Railway's TCP Proxy, NOT the Railway
# HTTPS domain.  Keep only this router's SSTP_USER/SSTP_PASSWORD in this file.

:local railwayHost "REPLACE_WITH_RAILWAY_TCP_PROXY_HOST"
:local railwayPort  "REPLACE_WITH_RAILWAY_TCP_PROXY_PORT"
:local sstpUser    "REPLACE_WITH_SSTP_USER"
:local sstpPass    "REPLACE_WITH_SSTP_PASSWORD"
:local sstpIf      "sstp-expressnet"
:local sstpSubnet  "10.10.10.0/24"

# Remove an older relay client with the same name, then create an always-on
# outbound client.  add-default-route=no ensures the ISP WAN stays the router's
# default route.  keepalive-timeout makes RouterOS reconnect after a failed ISP
# TCP session; disabled=no starts it now and also after reboot.
:do { /interface sstp-client remove [find where name=$sstpIf] } on-error={}
/interface sstp-client add name=$sstpIf connect-to=$railwayHost port=$railwayPort \
    user=$sstpUser password=$sstpPass profile=default-encryption \
    verify-server-certificate=no add-default-route=no dial-on-demand=no \
    keepalive-timeout=60 max-mtu=1400 max-mru=1400 disabled=no

# RouterOS API is available only over the SSTP address space.  API is plaintext
# but remains encrypted by SSTP; it must never be exposed on the WAN.
/ip service set api disabled=no port=8728 address=$sstpSubnet

# Allow the SSTP-side gateway to reach API before any broad input drop rule.
:do { /ip firewall filter remove [find where comment="Expressnet SSTP RouterOS API"] } on-error={}
/ip firewall filter add chain=input action=accept protocol=tcp dst-port=8728,8729 \
    src-address=$sstpSubnet in-interface=$sstpIf comment="Expressnet SSTP RouterOS API" \
    place-before=0

# Optional API-SSL (port 8729): create/import a RouterOS certificate first,
# then uncomment and set its exact certificate name.  Do not enable API-SSL
# without a certificate.
# /ip service set api-ssl disabled=no port=8729 address=$sstpSubnet certificate=YOUR_ROUTEROS_CERTIFICATE_NAME

# Status checks after import:
# /interface sstp-client monitor $sstpIf once
# /ip address print where interface=$sstpIf
# /log print where topics~"sstp"

# If TLS_CERT_PEM is a certificate trusted by the router and its name matches
# railwayHost, import the issuing CA into RouterOS and change the client setting:
# /interface sstp-client set $sstpIf verify-server-certificate=yes
# Keep verify-server-certificate=no only for the generated self-signed test
# certificate; pin/trust a CA-signed certificate for production.

