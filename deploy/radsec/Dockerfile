FROM python:3.13-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . ./
COPY deploy/radsec/entrypoint.sh /usr/local/bin/expressnet-radsec
COPY deploy/radsec/prepare-pki.sh /usr/local/bin/expressnet-prepare-radsec-pki

RUN apt-get update \
    && apt-get install -y --no-install-recommends openssl \
    && rm -rf /var/lib/apt/lists/* \
    && sed -i 's/\r$//' /usr/local/bin/expressnet-radsec /usr/local/bin/expressnet-prepare-radsec-pki \
    && chmod 0755 /usr/local/bin/expressnet-radsec /usr/local/bin/expressnet-prepare-radsec-pki

EXPOSE 2083/tcp

# Railway's TCP proxy needs a live listener, not an HTTP endpoint.  A raw TCP
# connect is enough to prove that the native RadSec process accepted its port.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD python -c "import os,socket; s=socket.create_connection(('127.0.0.1', int(os.getenv('RADIUS_RADSEC_LISTEN_PORT', '2083'))), 3); s.close()"

CMD ["/usr/local/bin/expressnet-radsec"]
