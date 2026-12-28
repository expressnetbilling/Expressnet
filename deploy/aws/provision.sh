#!/usr/bin/env bash
set -Eeuo pipefail

if [[ $# -ne 1 ]]; then
  echo "Usage: $0 <public-hostname>" >&2
  exit 64
fi

public_host="$1"
env_file=".env"

if [[ ! -f "$env_file" ]]; then
  echo "Missing $env_file. Upload the approved production environment file first." >&2
  exit 66
fi

upsert_env() {
  local key="$1"
  local value="$2"
  python3 - "$env_file" "$key" "$value" <<'PY'
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
key = sys.argv[2]
value = sys.argv[3]
prefix = f"{key}="
lines = path.read_text(encoding="utf-8").splitlines()
lines = [line for line in lines if not line.startswith(prefix)]
lines.append(f"{key}={value}")
path.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
}

random_secret() {
  openssl rand -hex 24
}

db_password="$(random_secret)"
sstp_password="$(random_secret)"
vpn_password="$(random_secret)"
hub_password="$(random_secret)"

upsert_env POSTGRES_DB expressnet
upsert_env POSTGRES_USER expressnet
upsert_env POSTGRES_PASSWORD "$db_password"
upsert_env DATABASE_URL "postgresql://expressnet:${db_password}@postgres:5432/expressnet"
upsert_env DATABASE_SSL_REQUIRE false
upsert_env REDIS_PUBLIC_URL ''
upsert_env REDIS_URL redis://redis:6379/0
upsert_env PUBLIC_HOST "$public_host"
upsert_env PUBLIC_BASE_DOMAIN "$public_host"
upsert_env TENANT_BASE_DOMAIN "$public_host"
# Caddy uses the Docker service name when it asks Django whether an
# on-demand tenant certificate may be issued.  It is an internal-only host,
# not a public route, but Django must accept the request before it can apply
# the registered-tenant check.
upsert_env ALLOWED_HOSTS "$public_host,app.${public_host},admin.${public_host},localhost,127.0.0.1,web"
upsert_env CSRF_TRUSTED_ORIGINS "https://${public_host},https://app.${public_host},https://admin.${public_host}"
upsert_env PUBLIC_APP_URL "https://${public_host}"
upsert_env VITE_API_BASE_URL '/api'
upsert_env DARAJA_CALLBACK_BASE_URL "https://${public_host}"
upsert_env PAYSTACK_CALLBACK_BASE_URL "https://${public_host}"
upsert_env SECURE_HSTS_PRELOAD false
upsert_env ROUTER_API_HOST host.docker.internal
upsert_env ROUTER_API_PORT 8728
upsert_env SSTP_USER router-expressnet
upsert_env SSTP_PASSWORD "$sstp_password"
upsert_env VPN_SERVER_PASSWORD "$vpn_password"
upsert_env SSTP_HUB_PASSWORD "$hub_password"
upsert_env SSTP_PORT 4443
upsert_env TLS_CERT_COMMON_NAME "$public_host"
upsert_env RELAY_MODE direct-api

if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | sh
fi

docker compose --env-file .env -f deploy/aws/docker-compose.yml up -d --build
