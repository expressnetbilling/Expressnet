# Standalone SSTP relay.  Build this directory as an independent Railway service.
FROM debian:bookworm-slim AS builder

ARG SOFTETHER_VERSION=v4.44-9807-rtm

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential ca-certificates git libncurses-dev libreadline-dev \
    libssl-dev make zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
RUN git clone --depth 1 --branch "${SOFTETHER_VERSION}" \
    https://github.com/SoftEtherVPN/SoftEtherVPN_Stable.git . \
    && ./configure \
    && make -j"$(nproc)"

FROM debian:bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates iproute2 libncurses6 libncursesw6 libreadline8 libssl3 \
    expect openssl python3 socat tini zlib1g \
    && rm -rf /var/lib/apt/lists/*

# SoftEther keeps its configuration beside the vpnserver executable.  At first
# boot the entrypoint copies this immutable installation into the mounted state
# directory, so vpn_server.config and generated certificates survive redeploys.
COPY --from=builder /src/bin /opt/softether
COPY entrypoint.sh configure-softether.sh preflight.sh /usr/local/bin/

RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh /usr/local/bin/configure-softether.sh /usr/local/bin/preflight.sh \
    && chmod 0755 /usr/local/bin/entrypoint.sh /usr/local/bin/configure-softether.sh /usr/local/bin/preflight.sh \
    && mkdir -p /var/lib/softether

ENV SOFTETHER_STATE_DIR=/var/lib/softether \
    SOFTETHER_SOURCE_DIR=/opt/softether

EXPOSE 443 8728 8729
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]

