import atexit
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import threading
import uuid
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlparse, urlsplit, urlunsplit

import bcrypt
import jwt
import requests
from django.conf import settings
from routeros_api import RouterOsApiPool
from routeros_api.exceptions import (
    RouterOsApiCommunicationError,
    RouterOsApiConnectionError,
    RouterOsApiError,
    RouterOsApiFatalCommunicationError,
)

from billing_api.models import AdminAuditLog, AdminUser, Customer, InternetPackage, Payment, SiteSettings, Tenant, Ticket, Voucher


PROJECT_ROOT = Path(__file__).resolve().parents[2]
logger = logging.getLogger(__name__)



from core.services.shared import *

def _tenant_value(tenant, name, default=None):
    """Read router configuration from either a tenant dict or Django model."""
    if tenant is None:
        return default
    if hasattr(tenant, "get"):
        return tenant.get(name, default)
    return getattr(tenant, name, default)


def _tenant_router_option(tenant, name, default=None):
    """Read optional RouterOS settings, including ``Tenant.extra`` values."""
    value = _tenant_value(tenant, name, None)
    if value is not None:
        return value
    extra = _tenant_value(tenant, "extra", {}) or {}
    return extra.get(name, default) if hasattr(extra, "get") else default


def _radsec_public_host():
    """Resolve the public RadSec name without a second deployment setting."""
    explicit = str(
        os.getenv("RADIUS_RADSEC_HOST")
        or os.getenv("RADSEC_PUBLIC_HOST")
        or os.getenv("RAILWAY_TCP_PROXY_DOMAIN")
        or os.getenv("RAILWAY_PUBLIC_DOMAIN")
        or ""
    ).strip()
    if explicit:
        return explicit
    return str(urlparse(str(os.getenv("PUBLIC_APP_URL") or "")).hostname or "").strip()


def _radsec_platform_pki_ready():
    """Accept legacy base64 secrets or Docker's shared, generated PKI files."""
    if str(os.getenv("RADSEC_CA_CERT_PEM_B64") or "").strip() and str(os.getenv("RADSEC_CA_KEY_PEM_B64") or "").strip():
        return True
    certificate_file = Path(str(os.getenv("RADSEC_CA_CERT_FILE") or ""))
    key_file = Path(str(os.getenv("RADSEC_CA_KEY_FILE") or ""))
    return certificate_file.is_file() and certificate_file.stat().st_size > 0 and key_file.is_file() and key_file.stat().st_size > 0


def _router_api_tls_context():
    """Trust only the platform CA that provisions RouterOS API-SSL.

    Each router receives a short-lived server certificate during the normal
    provisioning script.  Supplying this context avoids any per-tenant CA
    installation while retaining certificate and hostname verification.
    """
    certificate_b64 = str(os.getenv("ROUTER_API_CA_CERT_PEM_B64") or os.getenv("RADSEC_CA_CERT_PEM_B64") or "").strip()
    if certificate_b64:
        certificate_pem = base64.b64decode(certificate_b64)
    else:
        certificate_file = Path(str(os.getenv("RADSEC_CA_CERT_FILE") or ""))
        if not certificate_file.is_file():
            raise RouterOSAPIError("Router API TLS CA is unavailable; rerun automatic router provisioning.")
        certificate_pem = certificate_file.read_bytes()
    try:
        context = ssl.create_default_context()
        context.load_verify_locations(cadata=certificate_pem.decode("utf-8"))
        return context
    except Exception as exc:
        raise RouterOSAPIError("Router API TLS CA is invalid; rerun automatic router provisioning.") from exc


def has_mikrotik_credentials(tenant):
    return bool(
        _tenant_value(tenant, "mikrotik_host")
        and _tenant_value(tenant, "mikrotik_user")
        and _tenant_value(tenant, "mikrotik_pass")
    )


def remote_radius_auth_enabled(tenant):
    """Return whether remote RADIUS authentication was explicitly enabled.

    Local RouterOS users are the safe default while the cloud RadSec endpoint
    is being set up. A tenant's historic ``radius_enabled`` value alone must
    never make a router wait on an unreachable RADIUS server.
    """
    globally_enabled = str(os.getenv("RADIUS_REMOTE_AUTH_ENABLED", "")).strip().lower()
    if globally_enabled not in {"1", "true", "yes", "on"}:
        return False
    return bool(_tenant_value(tenant, "radius_enabled", False))


def radius_client_enabled(tenant):
    """Return whether this router has a complete RadSec configuration.

    Do not enable a RouterOS RADIUS client until both the public TLS endpoint
    and platform CA are present. The provisioning command imports a unique
    client certificate automatically. Enabling
    ``use-radius`` with an unreachable UDP endpoint leaves paid users unable
    to log in, which is why this used to be hard-disabled.
    """
    transport = str(
        _tenant_router_option(tenant, "radius_transport", os.getenv("RADIUS_TRANSPORT", "radsec"))
    ).strip().lower()
    radsec_host = str(_tenant_router_option(tenant, "radius_radsec_host", _radsec_public_host())).strip()
    platform_ca_ready = _radsec_platform_pki_ready()
    configured = transport == "radsec" and bool(radsec_host and platform_ca_ready)
    return configured and remote_radius_auth_enabled(tenant)


# This is also the tag used by the bootstrap script.  Keeping one tag across
# direct API and agent provisioning prevents two competing /radius entries.
RADIUS_CLIENT_COMMENT = "Expressnet radius"


def _radius_client_settings(tenant):
    """Collect the values needed to create the router's RADIUS client entry."""
    host = str(_tenant_router_option(tenant, "radius_radsec_host", _radsec_public_host()) or "").strip()
    try:
        port = int(_tenant_router_option(tenant, "radius_radsec_port", os.getenv("RADIUS_RADSEC_PORT", 2083)) or 2083)
    except (TypeError, ValueError):
        port = 2083
    services = str(_tenant_router_option(tenant, "radius_services", "hotspot,ppp") or "hotspot,ppp").strip()
    # RouterOS' RadSec default shared secret is the literal string "radsec".
    secret = str(_tenant_router_option(tenant, "radius_secret", os.getenv("RADIUS_RADSEC_SECRET", "radsec")) or "radsec")
    # Full router provisioning imports a uniquely named client certificate.
    # An optional explicit name can be supplied for installations that manage
    # their own PKI; otherwise it is discovered by its Expressnet CN below.
    certificate = str(
        _tenant_router_option(tenant, "radius_client_certificate", os.getenv("RADIUS_CLIENT_CERTIFICATE", ""))
        or ""
    ).strip()
    return {
        "host": host,
        "port": port,
        "services": services,
        "secret": secret,
        "certificate": certificate,
        "coa_port": 3799,
    }


def radsec_dns_refresh_script(tenant):
    """Create the RouterOS job that follows a changed Railway proxy address."""
    config = _radius_client_settings(tenant)
    if not config["host"]:
        return ""
    host = _rsc_escape(config["host"])
    comment = _rsc_escape(RADIUS_CLIENT_COMMENT)
    script_name = "Expressnet-radsec-dns-refresh"
    scheduler_name = "Expressnet-radsec-dns-refresh-every-5m"
    source = f'''
        :local billingRadiusAddress "";
        :do {{ :set billingRadiusAddress [:resolve "{host}"] }} on-error={{ :log warning "Expressnet: RadSec endpoint DNS refresh failed" }};
        :if ([:len $billingRadiusAddress] > 0) do={{
            :foreach billingRadius in=[/radius find where comment="{comment}"] do={{
                :local billingCurrentAddress [/radius get $billingRadius address];
                :if ($billingCurrentAddress != $billingRadiusAddress) do={{
                    /radius set $billingRadius address=$billingRadiusAddress;
                    :log info ("Expressnet: RadSec endpoint updated to " . $billingRadiusAddress);
                }};
            }};
        }} else={{ :log warning "Expressnet: RadSec endpoint DNS refresh kept the current address" }};
    '''
    return f'''
        :if ([:len [/system script find where name="{script_name}"]] = 0) do={{
            /system script add name="{script_name}" policy=read,write,test source={{ {source} }};
        }} else={{
            /system script set [find where name="{script_name}"] policy=read,write,test source={{ {source} }};
        }};
        :if ([:len [/system scheduler find where name="{scheduler_name}"]] = 0) do={{
            /system scheduler add name="{scheduler_name}" interval=5m on-event="/system script run {script_name}" comment="Expressnet RadSec DNS refresh";
        }} else={{
            /system scheduler set [find where name="{scheduler_name}"] interval=5m on-event="/system script run {script_name}" disabled=no;
        }};
    '''


def ensure_radius_client(api, tenant):
    """Create or update the RouterOS ``/radius`` client entry (RadSec).

    Setting ``use-radius=yes`` on a Hotspot profile does nothing useful
    unless the router has a RADIUS client entry to send requests to. This is
    idempotent: an existing entry tagged with ``RADIUS_CLIENT_COMMENT`` is
    updated, otherwise a new one is added. Incoming CoA/Disconnect is also
    enabled so ``radius_disconnect_customer`` can reach the router.
    """
    config = _radius_client_settings(tenant)
    if not config["host"]:
        raise RouterOSAPIError("RADIUS client not created: no public RadSec host is configured")
    try:
        radius_address = socket.gethostbyname(config["host"])
    except OSError as exc:
        raise RouterOSAPIError(
            f"RADIUS client not created: could not resolve RadSec host {config['host']}"
        ) from exc

    fields = {
        "service": config["services"],
        # RouterOS rejects a DNS name here; it needs an IPv4/IPv6 literal.
        "address": radius_address,
        "protocol": "radsec",
        "secret": config["secret"],
        "authentication-port": str(config["port"]),
        "accounting-port": str(config["port"]),
        "timeout": "3s",
        "comment": RADIUS_CLIENT_COMMENT,
        "disabled": "no",
    }

    # RadSec requires the private client key.  The provisioning command gives
    # each router a certificate whose CN starts ``expressnet-radsec-``; its
    # RouterOS import name is deliberately not fixed, so find it by CN rather
    # than assuming a name which does not exist.  Never create a half-configured
    # RadSec entry without this certificate: local Hotspot authentication is a
    # safe fallback until the bootstrap command imports it.
    try:
        certificates = list(api.path("certificate").select(
            proplist=(".id", "name", "common-name", "private-key")
        ))
    except Exception as exc:
        raise RouterOSAPIError("RADIUS client not created: could not inspect router certificates") from exc
    certificate_name = ""
    for certificate in certificates:
        name = str(certificate.get("name") or "")
        common_name = str(certificate.get("common-name") or "")
        has_private_key = str(certificate.get("private-key") or "").lower() in {"true", "yes"}
        if not has_private_key:
            continue
        if config["certificate"] and name == config["certificate"]:
            certificate_name = name
            break
        if not config["certificate"] and common_name.startswith("expressnet-radsec-"):
            certificate_name = name
            break
    if not certificate_name:
        raise RouterOSAPIError(
            "RADIUS client not created: the Expressnet RadSec client certificate is not imported"
        )
    fields["certificate"] = certificate_name

    # Remove only the obsolete tag emitted by older agent versions.  Leaving
    # both records active makes RouterOS send duplicate authentication requests.
    try:
        legacy_clients = api.path("radius").select(proplist=(".id", "comment"))
        for client in legacy_clients:
            if client.get("comment") == "billing-saas radius" and client.get(".id"):
                api.path("radius").remove(client[".id"])
    except Exception as exc:
        logger.warning("Could not remove legacy RADIUS client tenant=%s: %s", _tenant_value(tenant, "id"), exc)

    result = upsert_router_item(api, ("radius",), {"comment": RADIUS_CLIENT_COMMENT}, fields)

    return result


def _radius_client_script(tenant):
    """RouterOS script fragment that creates the RADIUS client entry."""
    config = _radius_client_settings(tenant)
    if not config["host"]:
        return ""
    host = _rsc_escape(config["host"])
    secret = _rsc_escape(config["secret"])
    services = _rsc_escape(config["services"])
    port = int(config["port"])
    comment = _rsc_escape(RADIUS_CLIENT_COMMENT)
    legacy_comment = "billing-saas radius"
    base = (
        f'service={services} address=$billingRadiusAddress protocol=radsec secret="{secret}" '
        f'authentication-port={port} accounting-port={port} timeout=3s comment="{comment}" disabled=no'
    )
    script = (
        ':local billingRadiusReady no; '
        ':local billingRadSecCert ""; '
        f':do {{ /radius remove [find comment="{legacy_comment}"] }} on-error={{}}; '
    )
    if config["certificate"]:
        certificate = _rsc_escape(config["certificate"])
        script += (
            f':if ([:len [/certificate find name="{certificate}" private-key=yes]] > 0) do={{ '
            f':set billingRadSecCert "{certificate}" '
            '}; '
        )
    else:
        script += (
            ':foreach billingClientCert in=[/certificate find] do={ '
            ':local billingClientCn ""; '
            ':do { :set billingClientCn [/certificate get $billingClientCert common-name] } on-error={}; '
            ':if (([:find $billingClientCn "expressnet-radsec-"] = 0) && [/certificate get $billingClientCert private-key]) do={ '
            ':set billingRadSecCert [/certificate get $billingClientCert name] '
            '} }; '
        )
    script += (
        f':local billingRadiusAddress ""; '
        f':do {{ :set billingRadiusAddress [:resolve "{host}"] }} on-error={{ :log warning "Expressnet: RadSec endpoint DNS resolution failed" }}; '
        ':if (([:len $billingRadiusAddress] > 0) && ([:len $billingRadSecCert] > 0)) do={ '
        f':do {{ /radius add {base} certificate=$billingRadSecCert }} on-error={{}}; '
        f':do {{ /radius set [find comment="{comment}"] {base} certificate=$billingRadSecCert }} on-error={{ :log warning "Expressnet: failed to update RadSec client" }}; '
        f':if ([:len [/radius find comment="{comment}"]] > 0) do={{ :set billingRadiusReady yes }} else={{ :log warning "Expressnet: RadSec client was not created" }} '
        '} else={ :log warning "Expressnet: RadSec certificate or endpoint address is unavailable; using local Hotspot authentication" }; '
    )
    script += radsec_dns_refresh_script(tenant)
    return script


def normalize_rate_limit(speed):
    value = str(speed or "").strip()
    if not value:
        return None
    value = value.replace("\\", "/")
    # RouterOS rate-limit accepts rx/tx. Keep only the first token so user
    # input cannot accidentally enable burst fields that exceed the package.

    def normalize_side(raw):
        part = str(raw or "").strip().lower()
        if not part:
            return ""
        number = "".join(ch for ch in part if ch.isdigit() or ch == ".")
        if not number:
            return part.replace(" ", "")
        unit = "".join(ch for ch in part if ch.isalpha())
        if unit.startswith("g"):
            router_unit = "G"
        elif unit.startswith("k"):
            router_unit = "K"
        else:
            router_unit = "M"
        return f"{number}{router_unit}"

    rate_pair = re.match(r"^\s*([0-9.]+\s*[a-zA-Z]*)\s*/\s*([0-9.]+\s*[a-zA-Z]*)", value)
    if rate_pair:
        parts = [normalize_side(rate_pair.group(1)), normalize_side(rate_pair.group(2))]
        if parts[0] and parts[1]:
            return f"{parts[0]}/{parts[1]}"
    side = normalize_side(value)
    return f"{side}/{side}" if side else None


def pppoe_simple_queue_address(customer):
    """Return the fixed tunnel address used to shape a PPPoE account.

    A simple queue needs an address target. PPPoE customers that previously
    used a dynamic address from the shared Hotspot pool had no reliable
    per-customer queue, so accounts without an explicit IPv4 address receive
    a stable address in the dedicated 172.31.0.0/16 PPPoE range.
    """
    raw_address = str((customer or {}).get("ip_address") or "").strip()
    try:
        address = ipaddress.ip_address(raw_address)
        if address.version == 4 and not address.is_unspecified and not address.is_multicast:
            return str(address)
    except ValueError:
        pass

    username = str((customer or {}).get("username") or "").strip().casefold()
    if not username:
        return ""
    host = int.from_bytes(hashlib.sha256(username.encode("utf-8")).digest()[:4], "big") % 65534 + 1
    return str(ipaddress.IPv4Address(int(ipaddress.IPv4Address("172.31.0.0")) + host))


def routeros_duration(value):
    """Format seconds/timedelta as a RouterOS duration such as 6h or 30d."""
    if value in {None, ""}:
        return None
    try:
        total_seconds = int(value.total_seconds()) if hasattr(value, "total_seconds") else int(float(value))
    except (TypeError, ValueError):
        return None
    total_seconds = max(1, total_seconds)
    days, remainder = divmod(total_seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if seconds or not parts:
        parts.append(f"{seconds}s")
    return "".join(parts)


class RouterOSAPIError(RuntimeError):
    pass


# routeros-api reports RouterOS !trap replies as RouterOsApiCommunicationError.
# Keep the name explicit in this module because callers need to distinguish a
# command rejection from a dropped TCP connection.
TrapError = RouterOsApiCommunicationError


@dataclass(frozen=True)
class RouterCredentials:
    """Connection settings derived at call time from one tenant/router record."""

    tenant_key: str
    host: str
    username: str
    password_fingerprint: str
    port: int
    use_ssl: bool
    ssl_verify: bool
    plaintext_login: bool
    timeout: float


@dataclass
class _RouterConnection:
    pool: RouterOsApiPool
    lock: threading.RLock


class RouterConnectionManager:
    """Process-local, per-router pool for the native RouterOS binary API.

    `routeros-api` keeps a connected socket in ``RouterOsApiPool``.  A router
    cannot safely service simultaneous sentence readers on that socket, so an
    RLock serialises use of each tenant's connection while allowing nested
    provisioning helpers in the same request.  Credentials are never used as
    cache keys in plaintext; a fingerprint makes a password change create a
    fresh connection.
    """

    def __init__(self):
        self._connections = {}
        self._lock = threading.RLock()

    @staticmethod
    def _bool(value, default=False):
        if value is None:
            return default
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    def credentials_for(self, tenant):
        if not has_mikrotik_credentials(tenant):
            raise RouterOSAPIError("Router API credentials are not configured")
        host = str(_tenant_value(tenant, "mikrotik_host")).strip()
        username = str(_tenant_value(tenant, "mikrotik_user")).strip()
        password = str(_tenant_value(tenant, "mikrotik_pass"))
        raw_port = _tenant_value(tenant, "mikrotik_port", None)
        # Paid-access provisioning carries customer credentials and must never
        # fall back to RouterOS' clear-text API (8728).  API-SSL is the
        # default, including for older tenant records that did not yet store
        # the explicit security flags.
        use_ssl = self._bool(_tenant_router_option(tenant, "mikrotik_use_ssl"), default=True)
        ssl_verify = self._bool(_tenant_router_option(tenant, "mikrotik_ssl_verify"), default=True)
        if not use_ssl:
            raise RouterOSAPIError("Unencrypted RouterOS API connections are disabled. Enable API-SSL on the router.")
        if not ssl_verify:
            raise RouterOSAPIError("RouterOS API certificate verification is required for encrypted provisioning.")
        # Legacy records stored the clear-text default (8728) even when no
        # direct API connection had ever been configured. Do not reuse it.
        port = 8729 if raw_port in {None, "", 8728, "8728"} else int(raw_port)
        timeout = float(_tenant_router_option(tenant, "mikrotik_timeout", 20) or 20)
        tenant_id = _tenant_value(tenant, "id", None) or _tenant_value(tenant, "pk", None) or host
        password_fingerprint = hashlib.sha256(password.encode("utf-8")).hexdigest()
        return RouterCredentials(
            tenant_key=str(tenant_id),
            host=host,
            username=username,
            password_fingerprint=password_fingerprint,
            port=port,
            use_ssl=use_ssl,
            ssl_verify=ssl_verify,
            # RouterOS' challenge-response login keeps the password out of
            # the API sentence as a second layer of protection inside TLS.
            plaintext_login=False,
            timeout=max(1.0, timeout),
        ), password

    @staticmethod
    def _key(credentials):
        return (
            credentials.tenant_key,
            credentials.host,
            credentials.username,
            credentials.password_fingerprint,
            credentials.port,
            credentials.use_ssl,
            credentials.ssl_verify,
            credentials.plaintext_login,
        )

    def acquire(self, tenant):
        credentials, password = self.credentials_for(tenant)
        key = self._key(credentials)
        with self._lock:
            entry = self._connections.get(key)
            if entry is None:
                pool = RouterOsApiPool(
                    credentials.host,
                    username=credentials.username,
                    password=password,
                    port=credentials.port,
                    plaintext_login=credentials.plaintext_login,
                    use_ssl=credentials.use_ssl,
                    ssl_verify=credentials.ssl_verify,
                    ssl_verify_hostname=credentials.ssl_verify,
                    ssl_context=_router_api_tls_context(),
                )
                # routeros-api has one socket timeout for connect/read. Use
                # the tenant's configured timeout for both operations.
                pool.socket_timeout = credentials.timeout
                entry = _RouterConnection(pool=pool, lock=threading.RLock())
                self._connections[key] = entry
        entry.lock.acquire()
        try:
            return _ManagedRouterOSAPI(self, key, entry, entry.pool.get_api())
        except _ROUTER_API_ERRORS as exc:
            entry.lock.release()
            self.invalidate(key, entry)
            raise RouterOSAPIError(
                f"Could not connect or authenticate to RouterOS at {credentials.host}:{credentials.port}: {exc}"
            ) from exc
        except Exception:
            entry.lock.release()
            raise

    def invalidate(self, key, entry=None):
        with self._lock:
            current = self._connections.get(key)
            if current is None or (entry is not None and current is not entry):
                return
            self._connections.pop(key, None)
        try:
            current.pool.disconnect()
        except Exception:
            logger.debug("RouterOS pool disconnect failed", exc_info=True)

    def close_all(self):
        """Disconnect every cached socket; useful from worker shutdown hooks."""
        with self._lock:
            entries = list(self._connections.values())
            self._connections.clear()
        for entry in entries:
            try:
                entry.pool.disconnect()
            except Exception:
                logger.debug("RouterOS pool disconnect failed", exc_info=True)


_ROUTER_CONNECTION_ERRORS = (
    RouterOsApiConnectionError,
    RouterOsApiFatalCommunicationError,
    TimeoutError,
    OSError,
)
_ROUTER_API_ERRORS = _ROUTER_CONNECTION_ERRORS + (RouterOsApiError,)
router_connection_manager = RouterConnectionManager()
atexit.register(router_connection_manager.close_all)


class RouterOSPath:
    def __init__(self, api, path):
        self.api = api
        self.path = path

    @property
    def command_base(self):
        return "/" + "/".join(self.path)

    @property
    def resource(self):
        # Deliberately use the native resource API rather than REST endpoints.
        return self.api._api.get_resource(self.command_base)

    def select(self, proplist=None, **filters):
        """Fetch rows, optionally with RouterOS server-side filters/proplist."""
        arguments = {}
        if proplist:
            arguments[".proplist"] = ",".join(proplist) if not isinstance(proplist, str) else proplist
        return self.api._call(self.resource.call, "print", arguments, filters)

    def add(self, **fields):
        response = self.api._call(self.resource.call, "add", fields)
        return getattr(response, "done_message", {}).get("ret")

    def update(self, **fields):
        item_id = fields.pop(".id", None) or fields.pop("id", None)
        if not item_id:
            raise RouterOSAPIError("RouterOS item id is required")
        return self.api._call(self.resource.call, "set", {".id": item_id, **fields})

    def remove(self, item_id):
        return self.api._call(self.resource.call, "remove", {".id": item_id})


class _ManagedRouterOSAPI:
    """Compatibility facade over routeros-api's ``get_resource`` interface."""

    def __init__(self, manager, key, entry, api):
        self._manager = manager
        self._key = key
        self._entry = entry
        self._api = api
        self._closed = False

    def _call(self, operation, *args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except _ROUTER_CONNECTION_ERRORS as exc:
            self._manager.invalidate(self._key, self._entry)
            raise RouterOSAPIError(f"RouterOS connection lost: {exc}") from exc
        except (TrapError, RouterOsApiError) as exc:
            raise RouterOSAPIError(f"RouterOS rejected command: {exc}") from exc

    def path(self, *path):
        return RouterOSPath(self, tuple(path))

    def command(self, command, attrs=None, queries=None):
        """Execute a native API command for legacy callers of this service."""
        command = str(command).strip("/")
        if "/" in command:
            resource_path, action = command.rsplit("/", 1)
        else:
            resource_path, action = "", command
        resource = self._api.get_resource("/" + resource_path)
        return self._call(resource.call, action, attrs or {}, queries or {})

    def close(self):
        """Release this borrower without destroying the cached TCP socket."""
        if not self._closed:
            self._closed = True
            self._entry.lock.release()


def router_connect(tenant):
    return router_connection_manager.acquire(tenant)


def router_items(tenant, *path):
    if not has_mikrotik_credentials(tenant):
        return []
    api = router_connect(tenant)
    try:
        return list(api.path(*path).select())
    finally:
        api.close()


def router_first(tenant, *path):
    items = router_items(tenant, *path)
    return items[0] if items else {}


def router_update_item(tenant, path, item_id, fields):
    api = router_connect(tenant)
    try:
        return api.path(*path).update(**{".id": item_id, **fields})
    finally:
        api.close()


def router_add_item(tenant, path, fields):
    api = router_connect(tenant)
    try:
        return api.path(*path).add(**fields)
    finally:
        api.close()


def find_router_item_by_fields(api, path, fields):
    # RouterOS evaluates the equality query, and .proplist keeps the reply to
    # the identifier plus the requested fields. This replaces a full-table
    # transfer followed by Python-side filtering.
    return next(iter(api.path(*path).select(proplist=(".id", *fields.keys()), **fields)), None)


def find_router_item(api, path, name):
    return next(iter(api.path(*path).select(proplist=(".id", "name"), name=name)), None)


def upsert_router_profile(tenant, path, name, speed, session_timeout=None):
    if not has_mikrotik_credentials(tenant):
        return None
    api = router_connect(tenant)
    try:
        router_path = api.path(*path)
        existing = find_router_item(api, path, name)
        fields = {"name": name}
        rate_limit = normalize_rate_limit(speed)
        fields["rate-limit"] = rate_limit or ""
        if path == ("ppp", "profile"):
            fields.setdefault("local-address", "192.168.88.1")
            fields.setdefault("remote-address", "Expressnet-pool")
        timeout = routeros_duration(session_timeout)
        if timeout and path in {("ppp", "profile"), ("ip", "hotspot", "user", "profile")}:
            fields["session-timeout"] = timeout
        if existing and existing.get(".id"):
            router_path.update(**{".id": existing[".id"], **fields})
            return existing[".id"]
        return router_path.add(**fields)
    finally:
        api.close()


def create_ppp_profile(tenant, name, speed, session_timeout=None):
    return upsert_router_profile(tenant, ("ppp", "profile"), name, speed, session_timeout)


def create_hotspot_profile(tenant, name, speed, session_timeout=None):
    # PPP and Hotspot profiles are different RouterOS object types and may
    # legitimately share the package name.  Removing a PPP profile during a
    # Hotspot payment added a second API connection to every checkout and
    # could disrupt an already-working PPPoE package.
    return upsert_router_profile(
        tenant, ("ip", "hotspot", "user", "profile"), name, speed, session_timeout
    )


def ensure_rate_limit_fasttrack_exemptions(api):
    """Keep capped customer connections out of FastTrack, which bypasses queues."""
    firewall = api.path("ip", "firewall", "filter")
    comments = {
        "billing-saas rate-limit bypass fasttrack src",
        "billing-saas rate-limit bypass fasttrack dst",
        "billing-saas static bypass fasttrack src",
        "billing-saas static bypass fasttrack dst",
    }
    items = list(firewall.select())
    fasttrack_item = next((item for item in items if item.get("action") == "fasttrack-connection" and item.get(".id")), None)
    if not fasttrack_item:
        return
    managed_rules = [item for item in items if item.get("comment") in comments]
    fasttrack_index = items.index(fasttrack_item)
    if len(managed_rules) == len(comments) and all(items.index(item) < fasttrack_index for item in managed_rules):
        return
    for item in items:
        if item.get("comment") in comments and item.get(".id"):
            try:
                firewall.remove(item[".id"])
            except Exception:
                pass
    fasttrack = fasttrack_item.get(".id")
    rules = (
        ("src-address", "172.30.0.0/15", "billing-saas rate-limit bypass fasttrack src"),
        ("dst-address", "172.30.0.0/15", "billing-saas rate-limit bypass fasttrack dst"),
        ("src-address-list", "Expressnet-bandwidth-clients", "billing-saas static bypass fasttrack src"),
        ("dst-address-list", "Expressnet-bandwidth-clients", "billing-saas static bypass fasttrack dst"),
    )
    for address_field, address_value, comment in rules:
        firewall.add(**{
            "chain": "forward",
            "action": "accept",
            "connection-state": "established,related",
            address_field: address_value,
            "comment": comment,
            "place-before": fasttrack,
        })


def ensure_customer_service_forwarding(api):
    """Keep PPPoE and static-IP customer traffic routable outside the LAN list.

    Customer ports are intentionally removed from the router's management LAN
    list. That protects the router, but the default firewall no longer
    guarantees forwarding for the dynamic ``all-ppp`` interface list or a
    static subscriber subnet. The latter can also be assigned to a fixed-IP
    PPPoE secret, so it needs its own source NAT rule. Router input remains
    isolated.
    """
    firewall = api.path("ip", "firewall", "filter")
    rules = (
        (
            {"chain": "forward", "comment": "billing-saas allow pppoe internet"},
            {"chain": "forward", "action": "accept", "in-interface-list": "all-ppp", "comment": "billing-saas allow pppoe internet"},
        ),
        (
            {"chain": "forward", "comment": "billing-saas allow static internet"},
            {"chain": "forward", "action": "accept", "src-address": "172.30.0.0/16", "comment": "billing-saas allow static internet"},
        ),
    )
    for match_fields, fields in rules:
        existing = find_router_item_by_fields(api, ("ip", "firewall", "filter"), match_fields)
        if existing and existing.get(".id"):
            firewall.update(**{".id": existing[".id"], **fields})
        else:
            firewall.add(**fields)

    upsert_router_item(
        api,
        ("ip", "firewall", "nat"),
        {"chain": "srcnat", "src-address": "172.30.0.0/16", "comment": "billing-saas static masquerade"},
        {"chain": "srcnat", "src-address": "172.30.0.0/16", "action": "masquerade", "comment": "billing-saas static masquerade"},
    )
    upsert_router_item(
        api,
        ("ip", "firewall", "nat"),
        {"chain": "srcnat", "src-address": "172.31.0.0/16", "comment": "billing-saas pppoe masquerade"},
        {"chain": "srcnat", "src-address": "172.31.0.0/16", "action": "masquerade", "comment": "billing-saas pppoe masquerade"},
    )


def ensure_router_security_hardening(api):
    """Apply safe management-plane hardening without changing operator access.

    Customer bridges are deliberately outside the operator LAN, but a router
    may still retain factory WebFig, FTP, or Telnet services.  None of those
    services are needed by Expressnet; Winbox, SSH, and the RouterOS API are
    intentionally left alone so an ISP cannot be locked out of its router.
    """
    warnings = []
    try:
        services = api.path("ip", "service")
        for service in list(services.select()):
            if service.get("name") not in {"telnet", "ftp", "www", "www-ssl"}:
                continue
            if not service.get(".id"):
                continue
            services.update(**{".id": service[".id"], "disabled": "yes"})
    except Exception as exc:
        warnings.append(f"legacy service lockdown: {exc}")
        logger.warning("Router security hardening warning step=legacy-services error=%s", exc)

    try:
        api.path("tool", "mac-server").update(**{"allowed-interface-list": "LAN"})
        api.path("tool", "mac-server", "mac-winbox").update(**{"allowed-interface-list": "LAN"})
    except Exception as exc:
        warnings.append(f"MAC server lockdown: {exc}")
        logger.warning("Router security hardening warning step=mac-server error=%s", exc)
    return warnings


def package_service_type(package):
    raw = str(
        (package or {}).get("service_type")
        or (package or {}).get("package_type")
        or (package or {}).get("type")
        or ""
    ).strip().lower()
    if raw in {"hotspot", "voucher", "wifi"}:
        return "hotspot"
    if raw in {"pppoe", "ppoe", "ppp", "broadband"}:
        return "pppoe"
    if raw == "static":
        return "static"

    # Legacy packages often missed service_type even though this product sells
    # Hotspot vouchers by default. Only explicit PPP/PPPoE values go to /ppp.
    duration_unit = str((package or {}).get("duration_unit") or "").strip().lower()
    try:
        duration_hours = float((package or {}).get("duration_hours") or 0)
    except (TypeError, ValueError):
        duration_hours = 0
    if duration_unit == "hours" or (duration_hours and duration_hours < 24):
        return "hotspot"
    return "hotspot"


_TENANT_SUBDOMAIN_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def tenant_subdomain_label(tenant):
    """Return a stable, DNS-safe subdomain for a tenant provisioning run.

    Tenant registration has assigned a subdomain for some time, but routers
    can also be provisioned for accounts created before that field existed.
    Never leave those legacy accounts on a shared, anonymous portal host.
    Existing valid tenant choices are preserved; otherwise append the tenant
    ID to a business-name label so the generated hostname is unique without a
    database lookup or a race between simultaneous provisioning requests.
    """
    tenant = tenant or {}
    extra = tenant.get("extra") or {}
    configured = str(
        tenant.get("subdomain")
        or (extra.get("subdomain") if isinstance(extra, dict) else "")
        or ""
    ).strip().lower()
    if _TENANT_SUBDOMAIN_RE.fullmatch(configured):
        return configured

    tenant_id = re.sub(r"[^a-z0-9]+", "-", str(tenant.get("id") or "").lower()).strip("-")[:40]
    source = str(
        tenant.get("business_name")
        or tenant.get("business")
        or tenant.get("email")
        or "tenant"
    ).lower()
    stem = re.sub(r"[^a-z0-9]+", "-", source).strip("-") or "tenant"
    suffix = f"-{tenant_id}" if tenant_id else ""
    # A DNS label is limited to 63 characters. Keep the ID suffix whenever
    # one is available: it makes a backfilled legacy account deterministic
    # and prevents two similarly named businesses from sharing a portal host.
    return f"{stem[:max(1, 63 - len(suffix))].rstrip('-') or 'tenant'}{suffix}"[:63].strip("-")


def captive_portal_url(tenant, base_url=None):
    """Build the URL the router should use to fetch hotspot files / redirect users to.

    Local development follows the live request host. In production each
    tenant's router points to that tenant's public workspace subdomain, so the
    captive browser remains in the ISP's branded workspace. A tenant-specific
    override and then the platform URL remain safe fallbacks for older tenants
    without a subdomain.
    """
    tenant = tenant or {}
    tenant_id = tenant.get("id")
    tenant_extra = tenant.get("extra") or {}
    tenant_override = tenant.get("captive_portal_public_url") or (
        tenant_extra.get("captive_portal_public_url") if isinstance(tenant_extra, dict) else ""
    )

    # Tenant subdomains are generated as DNS-safe labels at registration.
    # Validate again before using one in a URL because this value may also
    # originate from legacy tenant JSON.
    subdomain = tenant_subdomain_label(tenant)
    valid_subdomain = _TENANT_SUBDOMAIN_RE.fullmatch(subdomain)
    tenant_subdomain_url = ""
    if valid_subdomain:
        base_domain = str(
            getattr(settings, "TENANT_BASE_DOMAIN", "")
            or os.getenv("TENANT_BASE_DOMAIN")
            or os.getenv("PUBLIC_BASE_DOMAIN")
            or ""
        ).strip().rstrip("/")
        base_domain = base_domain.removeprefix("https://").removeprefix("http://").split("/", 1)[0].strip(".")
        if base_domain:
            hostname = base_domain.split(":", 1)[0].lower()
            scheme = "http" if hostname == "localhost" or hostname.endswith(".localhost") else "https"
            tenant_subdomain_url = f"{scheme}://{subdomain}.{base_domain}"

    # A DNS CNAME alone does not make a Railway custom domain routable. A
    # router must never be provisioned with an unverified tenant hostname:
    # that turns the Hotspot redirect into a connection timeout. Keep the
    # public application domain as the safe default and opt in only after a
    # wildcard/custom-domain route has been configured on the hosting edge.
    tenant_subdomains_enabled = str(
        getattr(settings, "CAPTIVE_PORTAL_TENANT_SUBDOMAINS_ENABLED", "")
        or os.getenv("CAPTIVE_PORTAL_TENANT_SUBDOMAINS_ENABLED")
        or ""
    ).strip().lower() in {"1", "true", "yes", "on"}
    configured = (
        tenant_override
        or ("" if settings.DEBUG or not tenant_subdomains_enabled else tenant_subdomain_url)
        or os.getenv("CAPTIVE_PORTAL_PUBLIC_URL")
        or ("" if settings.DEBUG else getattr(settings, "PUBLIC_APP_URL", ""))
        or os.getenv("SAAS_PORTAL_HOST")
        or ""
    )
    if settings.DEBUG and base_url:
        base = normalize_public_url(base_url)
    else:
        base = normalize_public_url(configured) or normalize_public_url(base_url) or get_public_base_url()
    path = urlparse(base).path.rstrip("/")
    if "{tenant_id}" in base:
        return base.replace("{tenant_id}", str(tenant_id))
    if path.endswith(("/api/captive", "/portal")):
        return f"{base}/{tenant_id}"
    if f"/api/captive/{tenant_id}" in path or f"/portal/{tenant_id}" in path:
        return base
    return f"{base}/api/captive/{tenant_id}"


def captive_portal_host(tenant, base_url=None):
    return urlparse(captive_portal_url(tenant, base_url)).netloc.split("@")[-1].split(":")[0]


def tenant_workspace_url(tenant, base_url=None):
    """Return the tenant-owned HTTPS origin selected for router provisioning.

    The captive URL includes a tenant ID path, while provisioning, callbacks,
    and the outbound connector need only the hostname.  Deriving both from
    the same source prevents a router from opening one tenant portal while
    polling another hostname.
    """
    portal = urlparse(captive_portal_url(tenant, base_url))
    if portal.scheme and portal.netloc:
        return f"{portal.scheme}://{portal.netloc}"
    return normalize_public_url(base_url) or get_public_base_url()


def mikrotik_managed_bridge_name(tenant=None):
    return str(
        os.getenv("MIKROTIK_BRIDGE_NAME")
        or (tenant or {}).get("mikrotik_bridge_name")
        or "Expressnet-bridge"
    ).strip() or "Expressnet-bridge"


def upsert_router_item(api, path, match_fields, fields):
    router_path = api.path(*path)
    existing = find_router_item_by_fields(api, path, match_fields)
    if existing and existing.get(".id"):
        router_path.update(**{".id": existing[".id"], **fields})
        return existing[".id"]
    return router_path.add(**fields)


def hotspot_portal_target(portal_url, extra_param):
    separator = "&" if "?" in str(portal_url or "") else "?"
    host = urlparse(str(portal_url or "")).netloc.lower()
    ngrok_param = "ngrok-skip-browser-warning=true&" if host.endswith("ngrok-free.dev") else ""
    return f"{portal_url}{separator}{ngrok_param}{extra_param}"


EXPRESSNET_PORTAL_PLACEHOLDER = "https://expressnet.app/api/captive"
LEGACY_PORTAL_PLACEHOLDER = "https://expressnetbilling.com/buy/packages"
LEGACY_ROUTER_PLACEHOLDER = "71785"


def _strip_external_beacon(content):
    marker = '<script defer src="https://static.cloudflareinsights.com'
    start = content.find(marker)
    if start == -1:
        return content
    end = content.find("</script>", start)
    if end == -1:
        return content[:start]
    return content[:start] + content[end + len("</script>"):]


def expressnet_hotspot_file_html(page, portal_url):
    page_name = str(page or "").strip().lower()
    source_name = page_name
    if source_name in {"status.html", "radvert.html"}:
        source_name = "rlogin.html"
    template_path = PROJECT_ROOT / "expressnetbilling" / "expressnetbilling-hotspot" / source_name
    if not template_path.exists():
        return None

    content = template_path.read_text(encoding="utf-8", errors="ignore")
    content = _strip_external_beacon(content)
    target = str(portal_url or "").rstrip("/")
    content = content.replace(LEGACY_PORTAL_PLACEHOLDER, target)
    content = content.replace(EXPRESSNET_PORTAL_PLACEHOLDER, target)
    content = content.replace(f"router={LEGACY_ROUTER_PLACEHOLDER}", "router_ip=$(server-address)&link_login=$(link-login)")
    content = content.replace(f"router={LEGACY_ROUTER_PLACEHOLDER}&", "router_ip=$(server-address)&link_login=$(link-login)&")
    content = content.replace(f'"router=71785"', '"router_ip=$(server-address)&link_login=$(link-login)"')
    content = content.replace("router=71785", "router_ip=$(server-address)&link_login=$(link-login)")
    content = content.replace('name="router"', 'name="router_ip"')
    content = content.replace('value="71785"', 'value="$(server-address)"')
    content = content.replace('name="mikrotik_error"', 'name="error"')
    content = content.replace("mikrotik_error=$(error)", "error=$(error)")
    if "link-orig" not in content and "name=\"dst\"" not in content:
        content = content.replace(
            '<input name="link_login" type="hidden" value="$(link-login)" />',
            '<input name="link_login" type="hidden" value="$(link-login)" />\n'
            '            <input name="dst" type="hidden" value="$(link-orig)" />',
        )
        content = content.replace(
            "&link_login=$(link-login)&error=$(error)",
            "&link_login=$(link-login)&dst=$(link-orig)&error=$(error)",
        )
    if 'name="link_login"' not in content:
        content = content.replace(
            '<input name="router_ip" type="hidden" value="$(server-address)" />',
            '<input name="router_ip" type="hidden" value="$(server-address)" />\n'
            '            <input name="link_login" type="hidden" value="$(link-login)" />',
        )
    return content

def hotspot_login_redirect_html(portal_url):
    target = hotspot_portal_target(portal_url, "ip=$(ip)&mac=$(mac)&router_ip=$(server-address)&link_login=$(link-login)&dst=$(link-orig)&error=$(error)")
    return hotspot_portal_landing_html(target, "Internet Access")


def hotspot_error_redirect_html(portal_url):
    target = hotspot_portal_target(portal_url, "ip=$(ip)&mac=$(mac)&router_ip=$(server-address)&link_login=$(link-login)&dst=$(link-orig)&error=$(error)")
    return hotspot_portal_landing_html(target, "Internet Access")


def hotspot_alogin_redirect_html(portal_url):
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>Authorized</title></head><body>"
        "<div style='padding:20px; font-family:sans-serif; text-align:center;'>"
        "<h3>Access Granted</h3>"
        "<p>Please wait while your connection initializes...</p>"
        "</div>"
        "<script>"
        "var dest = '$(link-orig)';"
        f"window.location.replace(dest ? dest : '{portal_url}');"
        "</script>"
        f"<noscript><a href='{portal_url}'>Continue</a></noscript>"
        "</body></html>"
    )


def hotspot_redirect_html(portal_url=None):
    if portal_url:
        target = hotspot_portal_target(portal_url, "ip=$(ip)&mac=$(mac)&error=$(error)")
        return hotspot_portal_landing_html(target, "Internet Packages")
    return (
        "<!doctype html><html><head>"
        "<meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<meta http-equiv='refresh' content='1; url=$(link-orig)'>"
        "<title>Redirecting...</title>"
        "</head><body>"
        "<p style='font-family:Arial,sans-serif;text-align:center;padding:20px'>Connecting...</p>"
        "<script>setTimeout(function(){window.location.href='$(link-orig)';},300);</script>"
        "</body></html>"
    )


def hotspot_portal_landing_html(target, title):
    parsed = urlsplit(str(target or ""))
    action = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    fields = parse_qsl(parsed.query, keep_blank_values=True)
    target_json = json.dumps(str(target or ""))
    action_json = json.dumps(action)
    escaped_target = str(target or "").replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")
    escaped_action = action.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")
    hidden_fields = "".join(
        f"<input type='hidden' name='{str(name).replace('&', '&amp;').replace(chr(34), '&quot;').replace('<', '&lt;').replace('>', '&gt;')}' value='{str(value).replace('&', '&amp;').replace(chr(34), '&quot;').replace('<', '&lt;').replace('>', '&gt;')}'>"
        for name, value in fields
    )
    return (
        "<!doctype html><html><head>"
        "<meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<meta http-equiv='refresh' content='0; url={escaped_target}'>"
        f"<title>{title}</title>"
        "<script>"
        f"window.__portalTarget={target_json};"
        "try{window.top.location.replace(window.__portalTarget);}catch(e){}"
        "try{window.location.replace(window.__portalTarget);}catch(e){}"
        "</script>"
        "<style>body{margin:0;background:#f8fafc;font-family:Arial,sans-serif;color:#0f172a}"
        ".wrap{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px}"
        ".card{max-width:360px;width:100%;background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:18px;text-align:center}"
        "a,button{display:block;width:100%;box-sizing:border-box;border:0;border-radius:8px;background:#f97316;color:#fff;padding:12px 14px;font-weight:700;text-decoration:none;cursor:pointer}"
        "p{font-size:14px;color:#475569}</style>"
        "</head><body>"
        "<div class='wrap'><div class='card'><h2>Internet Access</h2><p>Opening your internet packages...</p>"
        f"<form id='portal-form' method='get' action='{escaped_action}'>{hidden_fields}<button id='open' type='submit'>Open packages</button></form>"
        f"<p><a target='_self' rel='noreferrer' href='{escaped_target}'>Open in browser</a></p></div></div>"
        "<script>"
        f"var target=window.__portalTarget||{target_json};"
        f"var action={action_json};"
        "var form=document.getElementById('portal-form');"
        "function go(){"
        "try{if(form){form.submit();return;}}catch(e){}"
        "try{window.location.replace(target);return;}catch(e){}"
        "try{window.location.href=target;return;}catch(e){}"
        "try{window.top.location.href=target;return;}catch(e){}"
        "}"
        "setTimeout(go,100);setTimeout(go,900);setTimeout(go,2500);"
        "</script>"
        "</body></html>"
    )


def routeros_hotspot_file_script(files, log_prefix="Billing SaaS"):
    parts = []
    for index, (name, contents) in enumerate(files.items()):
        var_name = f"billingHotspotFile{index}"
        escaped_contents = _rsc_escape(contents)
        for target_name in (name, f"flash/{name}"):
            parts.append(
                f':local {var_name} "{escaped_contents}"; '
                f':local {var_name}Id [/file find name="{target_name}"]; '
                f':if ([:len ${var_name}Id] > 0) do={{ '
                f':do {{ /file set ${var_name}Id contents=${var_name} }} '
                f'on-error={{ :log warning "{log_prefix}: failed to update {target_name}" }} '
                f'}} else={{ '
                f':do {{ /file add name="{target_name}" contents=${var_name} }} '
                f'on-error={{ :log warning "{log_prefix}: failed to write {target_name}" }} '
                f'}};'
            )
    return " ".join(parts)


def routeros_hotspot_fetch_script(portal_url, log_prefix="Billing SaaS"):
    parsed = urlsplit(str(portal_url or ""))
    template_path = parsed.path.rstrip("/") + "/hotspot-file"
    portal_base = urlunsplit((parsed.scheme, parsed.netloc, template_path, parsed.query, ""))
    skip_warning = "ngrok-skip-browser-warning=true" if parsed.netloc.lower().endswith("ngrok-free.dev") else ""
    pages = ["login.html", "alogin.html", "redirect.html", "error.html", "status.html", "rlogin.html", "radvert.html"]
    parts = []
    for page in pages:
        src_url = f"{portal_base}/{page}" if not parsed.query else urlunsplit((parsed.scheme, parsed.netloc, f"{template_path}/{page}", parsed.query, ""))
        if skip_warning:
            src_url = f"{src_url}{'&' if '?' in src_url else '?'}{skip_warning}"
        src = _rsc_escape(src_url)
        for target_name in (
            f"Expressnet-hotspot/{page}",
            f"flash/Expressnet-hotspot/{page}",
            f"hotspot/{page}",
            f"flash/hotspot/{page}",
        ):
            dst = _rsc_escape(target_name)
            # Retry-once with 3s delay — a flaky first connection silently
            # leaves the captive portal broken until the next full re-sync.
            parts.append(
                f':do {{ /tool fetch check-certificate=yes url="{src}" dst-path="{dst}" }} '
                f'on-error={{ '
                f'  :log warning "{log_prefix}: first fetch failed for {dst}, retrying in 3s"; '
                f'  :delay 3s; '
                f'  :do {{ /tool fetch check-certificate=yes url="{src}" dst-path="{dst}" }} '
                f'  on-error={{ :log warning "{log_prefix}: retry also failed for {dst}" }} '
                f'}};'
            )
    return " ".join(parts)


def ensure_hotspot_login_redirect(api, portal_url):
    fallback_redirect_html = hotspot_redirect_html(portal_url)
    files_to_push = {
        "Expressnet-hotspot/login.html": expressnet_hotspot_file_html("login.html", portal_url) or hotspot_login_redirect_html(portal_url),
        "Expressnet-hotspot/alogin.html": expressnet_hotspot_file_html("alogin.html", portal_url) or hotspot_alogin_redirect_html(portal_url),
        "Expressnet-hotspot/redirect.html": expressnet_hotspot_file_html("redirect.html", portal_url) or fallback_redirect_html,
        "Expressnet-hotspot/error.html": expressnet_hotspot_file_html("error.html", portal_url) or hotspot_error_redirect_html(portal_url),
        "Expressnet-hotspot/status.html": expressnet_hotspot_file_html("status.html", portal_url) or fallback_redirect_html,
        "Expressnet-hotspot/rlogin.html": expressnet_hotspot_file_html("rlogin.html", portal_url) or fallback_redirect_html,
        "Expressnet-hotspot/radvert.html": expressnet_hotspot_file_html("radvert.html", portal_url) or fallback_redirect_html,
        "hotspot/login.html": expressnet_hotspot_file_html("login.html", portal_url) or hotspot_login_redirect_html(portal_url),
        "hotspot/alogin.html": expressnet_hotspot_file_html("alogin.html", portal_url) or hotspot_alogin_redirect_html(portal_url),
        "hotspot/redirect.html": expressnet_hotspot_file_html("redirect.html", portal_url) or fallback_redirect_html,
        "hotspot/error.html": expressnet_hotspot_file_html("error.html", portal_url) or hotspot_error_redirect_html(portal_url),
        "hotspot/status.html": expressnet_hotspot_file_html("status.html", portal_url) or fallback_redirect_html,
        "hotspot/rlogin.html": expressnet_hotspot_file_html("rlogin.html", portal_url) or fallback_redirect_html,
        "hotspot/radvert.html": expressnet_hotspot_file_html("radvert.html", portal_url) or fallback_redirect_html,
    }
    existing_files = list(api.path("file").select())
    pushed = {}
    for name, contents in files_to_push.items():
        for target_name in (name, f"flash/{name}"):
            existing = next((item for item in existing_files if item.get("name") == target_name), None)
            try:
                if existing and existing.get(".id"):
                    api.path("file").update(**{".id": existing[".id"], "contents": contents})
                    pushed[target_name] = "updated"
                else:
                    api.path("file").add(**{"name": target_name, "contents": contents})
                    pushed[target_name] = "created"
            except Exception:
                pushed[target_name] = "skipped"
    return pushed


def walled_garden_hosts(tenant, portal_host=None):
    """Return the list of dst-host entries for the hotspot walled garden.

    Derives the list from the tenant's configured payment provider when
    possible (stored in tenant.extra["payment_provider"]), and always
    includes the captive portal host plus Cloudflare challenges domain
    .

    Supported payment_provider values:
      - "mpesa"      (M-Pesa STK push; no external hosts needed)
      - "pesapal"
      - "flutterwave"
      - "paypal"
      - "monnify"
      - "payfast"
    Falls back to a broad East-African default set when the provider is
    unrecognised or not set.
    """
    if not portal_host:
        portal_host = captive_portal_host(tenant)

    provider = ""
    if isinstance(tenant, dict):
        provider = str(tenant.get("payment_provider") or tenant.get("extra", {}).get("payment_provider") or "").strip().lower()
    else:
        provider = str(getattr(tenant, "extra", None) and (getattr(tenant, "extra") or {}).get("payment_provider") or "").strip().lower()
    # Always include these
    hosts = [portal_host] if portal_host else []
    # The captive portal can use the apex domain while the tenant dashboard
    # lives on a different Railway edge IP. Wildcard DNS names are not valid
    # substitutes for a concrete address-list entry in RouterOS.
    base_domain = str(
        getattr(settings, "TENANT_BASE_DOMAIN", "")
        or os.getenv("TENANT_BASE_DOMAIN")
        or os.getenv("PUBLIC_BASE_DOMAIN")
        or ""
    ).strip()
    if base_domain:
        parsed_base = urlparse(base_domain if "://" in base_domain else "https://" + base_domain)
        base_host = parsed_base.hostname or ""
        label = tenant_subdomain_label(tenant or {})
        if label and base_host:
            hosts.append(f"{label}.{base_host}")
    # Some hosted portals redirect through a subdomain/CDN hostname during
    # TLS or platform routing. Keep the configured host and its subdomains
    # reachable before Hotspot authentication.
    if portal_host and not portal_host.startswith("*."):
        hosts.append(f"*.{portal_host}")
        parts = portal_host.split(".")
        if len(parts) > 2:
            hosts.append(f"*.{'.'.join(parts[-2:])}")
        if portal_host.endswith(".up.railway.app"):
            hosts.extend(["up.railway.app", "*.up.railway.app", "railway.app", "*.railway.app"])
    hosts.append("challenges.cloudflare.com")

    gateway_hosts = {
        "pesapal": [
            "*.pesapal.com",
        ],
        "flutterwave": [
            "checkout.flutterwave.com",
            "api.flutterwave.com",
            "*.flutterwave.com",
        ],
        "paypal": [
            "*.paypal.com",
        ],
        "monnify": [
            "api.monnify.com",
            "*.monnify.com",
        ],
        "payfast": [
            "*.payfast.co.za",
            "www.payfast.co.za",
        ],
        "mpesa": [
            # M-Pesa STK push is mobile-initiated — no browser-based
            # checkout hosts to whitelist.
        ],
    }

    if provider in gateway_hosts:
        hosts.extend(gateway_hosts[provider])
    else:
        # Broad default: include all common East-African gateways so no
        # tenant is blocked regardless of which provider they pick later.
        for gw_list in gateway_hosts.values():
            hosts.extend(gw_list)

    # Deduplicate while preserving order
    seen = set()
    unique = []
    for h in hosts:
        if h and h not in seen:
            seen.add(h)
            unique.append(h)
    return unique


def _upsert_forward_rule_before_default_drop(api, fields):
    """Replace a managed forward rule ahead of RouterOS's default LAN drop.

    Customer ports intentionally live outside the operator's ``LAN`` list.
    RouterOS's stock ``drop all not coming from LAN`` forward rule therefore
    also matches an unauthenticated device trying to reach the hosted portal.
    Updating an existing rule preserves its old position, so explicitly
    replace it in front of that drop instead of relying on a normal upsert.
    """
    comment = str(fields.get("comment") or "").strip()
    if not comment:
        raise ValueError("A managed firewall rule requires a comment")
    path = ("ip", "firewall", "filter")
    router_path = api.path(*path)
    items = list(router_path.select())
    existing = next((item for item in items if item.get("comment") == comment and item.get(".id")), None)
    default_drop = next(
        (
            item.get(".id")
            for item in items
            if item.get("comment") == "defconf: drop all not coming from LAN" and item.get(".id")
        ),
        None,
    )
    if existing:
        try:
            router_path.remove(existing[".id"])
        except Exception:
            # Keep an existing allow rule enabled even on older RouterOS
            # versions that reject removal while a connection is active.
            return router_path.update(**{".id": existing[".id"], **fields})
    if default_drop:
        fields = {**fields, "place-before": default_drop}
    return router_path.add(**fields)


def ensure_hotspot_captive_portal(tenant, base_url=None, radius_enabled=None):
    if not has_mikrotik_credentials(tenant):
        return None

    portal_url = captive_portal_url(tenant, base_url)
    portal_host = captive_portal_host(tenant, base_url)
    profile_name = "Expressnet-profile"
    use_radius = radius_client_enabled(tenant) if radius_enabled is None else bool(radius_enabled)
    api = router_connect(tenant)
    try:
        try:
            api.command("/ip/dns/set", {"allow-remote-requests": "yes"})
        except Exception:
            pass
        # The Hotspot profile below only talks to RADIUS if the router has a
        # RADIUS client entry. Create it first so use-radius=yes is backed by
        # a real /radius server. A failure here must not break the portal.
        radius_client_error = None
        if use_radius:
            try:
                ensure_radius_client(api, tenant)
            except Exception as exc:
                radius_client_error = str(exc)
                # Do not leave Hotspot attempting a remote AAA server that
                # could not be created. Local accounts keep captive login and
                # paid-access activation working while RadSec is repaired.
                use_radius = False
                logger.warning(
                    "RADIUS client setup failed tenant=%s error=%s",
                    _tenant_value(tenant, "id"), exc,
                )
        upsert_router_item(
            api,
            ("ip", "firewall", "nat"),
            {"chain": "srcnat", "src-address": "192.168.88.0/24", "comment": "billing-saas hotspot masquerade"},
            {"chain": "srcnat", "src-address": "192.168.88.0/24", "action": "masquerade", "comment": "billing-saas hotspot masquerade"},
        )
        upsert_router_item(
            api,
            ("ip", "hotspot", "profile"),
            {"name": profile_name},
            {
                "name": profile_name,
                "hotspot-address": "192.168.88.1",
                "dns-name": "hot.spot",
                "login-by": "cookie,http-pap,trial,mac-cookie",
                "use-radius": "yes" if use_radius else "no",
                "radius-accounting": "yes" if use_radius else "no",
                "html-directory": "Expressnet-hotspot",
                "comment": f"Expressnet captive portal: {portal_url}",
            },
        )
        # Defconf commonly drops traffic arriving from a bridge that is not in
        # its LAN interface list.  Hotspot needs local DHCP, DNS and proxy
        # traffic before it can send the unauthenticated browser to login.html.
        managed_bridge = mikrotik_managed_bridge_name(tenant)
        for suffix, protocol, ports in (
            ("dns-udp", "udp", "53"),
            ("dns-tcp", "tcp", "53"),
            ("dhcp", "udp", "67,68"),
            ("web", "tcp", "80,443,64872-64875"),
        ):
            comment = f"billing-saas allow hotspot {suffix}"
            upsert_router_item(
                api,
                ("ip", "firewall", "filter"),
                {"comment": comment},
                {
                    "chain": "input",
                    "action": "accept",
                    "in-interface": managed_bridge,
                    "protocol": protocol,
                    "dst-port": ports,
                    "comment": comment,
                },
            )
        # A Hotspot walled-garden entry controls authentication, but a
        # customer bridge outside the router's LAN list can still be dropped
        # by the forward firewall before the hosted portal is reached. Keep a
        # narrow FQDN-backed address list and permit only HTTP(S) to it.
        if portal_host:
            upsert_router_item(
                api,
                ("ip", "firewall", "address-list"),
                {"list": "Expressnet-portal-ips", "address": portal_host},
                {
                    "list": "Expressnet-portal-ips",
                    "address": portal_host,
                    "comment": "billing-saas captive portal access",
                },
            )
            for port in ("80", "443"):
                upsert_router_item(
                    api,
                    ("ip", "hotspot", "walled-garden", "ip"),
                    {"dst-address-list": "Expressnet-portal-ips", "dst-port": port, "protocol": "tcp"},
                    {
                        "action": "accept",
                        "dst-address-list": "Expressnet-portal-ips",
                        "dst-port": port,
                        "protocol": "tcp",
                        "comment": "billing-saas captive portal access",
                    },
                )
                _upsert_forward_rule_before_default_drop(
                    api,
                    {
                        "chain": "forward",
                        "action": "accept",
                        "in-interface": managed_bridge,
                        "dst-address-list": "Expressnet-portal-ips",
                        "protocol": "tcp",
                        "dst-port": port,
                        "comment": f"billing-saas allow captive portal {port}",
                    },
                )
        for host in walled_garden_hosts(tenant, portal_host):
            if not host:
                continue
            upsert_router_item(
                api,
                ("ip", "hotspot", "walled-garden"),
                {"dst-host": host, "comment": "billing-saas captive portal access"},
                {
                    "action": "allow",
                    "dst-host": host,
                    "comment": "billing-saas captive portal access",
                    "disabled": "no",
                },
            )
        login_page = None
        try:
            login_page = ensure_hotspot_login_redirect(api, portal_url)
        except Exception:
            login_page = None
        # A profile alone is not enough: an absent or disabled Hotspot server
        # means clients receive neither the DNS interception nor login.html,
        # so they simply time out instead of being redirected to the portal.
        # Recreate the server on the managed customer bridge when necessary.
        try:
            hotspot_servers = api.path("ip", "hotspot").select()
            managed_server = next(
                (
                    server for server in hotspot_servers
                    if server.get("interface") == managed_bridge
                    or server.get("name") == "Expressnet-hotspot"
                ),
                None,
            )
            server_fields = {
                "name": "Expressnet-hotspot",
                "interface": managed_bridge,
                "address-pool": "Expressnet-pool",
                "profile": profile_name,
                "disabled": "no",
                "comment": f"Expressnet captive portal: {portal_url}",
            }
            if managed_server and managed_server.get(".id"):
                api.path("ip", "hotspot").update(**{".id": managed_server[".id"], **server_fields})
            else:
                api.path("ip", "hotspot").add(**server_fields)
            for server in hotspot_servers:
                if (
                    server.get(".id")
                    and managed_server
                    and server.get(".id") != managed_server.get(".id")
                    and server.get("name") == "Expressnet-hotspot"
                ):
                    api.path("ip", "hotspot").update(**{".id": server[".id"], "disabled": "yes"})
        except Exception:
            logger.exception(
                "Could not ensure Hotspot server tenant=%s bridge=%s",
                _tenant_value(tenant, "id"), managed_bridge,
            )
        result = {"profile": profile_name, "portal_url": portal_url, "portal_host": portal_host, "login_page": login_page}
        if radius_client_error:
            result["radius_client"] = "error"
            result["radius_client_error"] = radius_client_error
        elif use_radius:
            result["radius_client"] = "ok"
        return result
    finally:
        api.close()


def router_interface_status(tenant):
    if not has_mikrotik_credentials(tenant):
        return {}

    api = router_connect(tenant)
    try:
        def items(*path, proplist=None):
            return list(api.path(*path).select(proplist=proplist))

        def command_rows(command, attrs=None):
            try:
                return list(api.command(command, attrs or {}))
            except Exception:
                return []

        def first_numeric(row, *keys):
            for key in keys:
                value = row.get(key)
                if value not in {None, ""}:
                    try:
                        return int(float(value))
                    except (TypeError, ValueError):
                        return value
            return None

        resource = (items("system", "resource", proplist=("board-name", "version", "uptime", "cpu-load", "free-memory", "total-memory", "architecture-name")) or [{}])[0]
        routerboard = (items("system", "routerboard", proplist=("model",)) or [{}])[0]
        interfaces = items("interface", proplist=(".id", "name", "type", "running", "disabled", "mac-address", "comment", "mtu"))
        pppoe_servers = items("interface", "pppoe-server", "server", proplist=(".id", "service-name", "name", "interface", "default-profile", "disabled"))
        hotspot_servers = items("ip", "hotspot", proplist=(".id", "name", "interface", "profile", "disabled"))
        ppp_profiles = items("ppp", "profile", proplist=("name", "rate-limit"))
        hotspot_profiles = items("ip", "hotspot", "user", "profile", proplist=("name", "rate-limit"))
        active_hotspot = items("ip", "hotspot", "active", proplist=("user", "name", "mac-address", "address", "uptime", "bytes-in", "bytes-out", "acct-input-octets", "acct-output-octets", "server"))
        active_ppp = items("ppp", "active", proplist=("name", "user", "caller-id", "address", "uptime", "bytes-in", "bytes-out", "acct-input-octets", "acct-output-octets", "service", "interface"))

        traffic_by_name = {}
        for interface in interfaces:
            name = interface.get("name")
            if not name:
                continue
            rows = command_rows("/interface/monitor-traffic", {"interface": name, "once": ""})
            row = rows[0] if rows else {}
            traffic_by_name[name] = {
                "rx_bps": first_numeric(row, "rx-bits-per-second"),
                "tx_bps": first_numeric(row, "tx-bits-per-second"),
                "rx_packet_rate": first_numeric(row, "rx-packets-per-second"),
                "tx_packet_rate": first_numeric(row, "tx-packets-per-second"),
            }

        wireless_by_interface = {}
        for row in command_rows("/interface/wireless/registration-table/print", {".proplist": "interface,mac-address,signal-strength,tx-rate,rx-rate,uptime"}):
            interface_name = row.get("interface")
            if not interface_name:
                continue
            signal = first_numeric(row, "signal-strength")
            current = wireless_by_interface.get(interface_name)
            if current is None or (isinstance(signal, int) and signal > int(current.get("signal_strength") or -999)):
                wireless_by_interface[interface_name] = {
                    "client_mac": row.get("mac-address"),
                    "signal_strength": signal,
                    "tx_rate": row.get("tx-rate"),
                    "rx_rate": row.get("rx-rate"),
                    "uptime": row.get("uptime"),
                }

        total_rx_bps = sum(int(v.get("rx_bps") or 0) for v in traffic_by_name.values() if isinstance(v.get("rx_bps"), int))
        total_tx_bps = sum(int(v.get("tx_bps") or 0) for v in traffic_by_name.values() if isinstance(v.get("tx_bps"), int))
    finally:
        api.close()

    def session_bytes(row):
        total = 0
        for key in ("bytes-in", "bytes-out", "acct-input-octets", "acct-output-octets"):
            try:
                total += int(float(row.get(key) or 0))
            except (TypeError, ValueError):
                pass
        return total

    session_rows = [
        {
            "service_type": "hotspot",
            "username": item.get("user") or item.get("name") or item.get("mac-address"),
            "address": item.get("address"),
            "mac_address": item.get("mac-address"),
            "uptime": item.get("uptime"),
            "data_used": session_bytes(item),
            "server": item.get("server"),
        }
        for item in active_hotspot
    ] + [
        {
            "service_type": "pppoe",
            "username": item.get("name") or item.get("user"),
            "address": item.get("address") or item.get("caller-id"),
            "mac_address": item.get("caller-id"),
            "uptime": item.get("uptime"),
            "data_used": session_bytes(item),
            "server": item.get("service") or item.get("interface"),
        }
        for item in active_ppp
    ]
    session_rows = sorted(session_rows, key=lambda item: item["data_used"], reverse=True)

    return {
        "device": {
            "board_name": resource.get("board-name") or routerboard.get("model"),
            "version": resource.get("version"),
            "uptime": resource.get("uptime"),
            "cpu_load": resource.get("cpu-load"),
            "free_memory": resource.get("free-memory"),
            "total_memory": resource.get("total-memory"),
            "architecture": resource.get("architecture-name"),
        },
        "traffic": {
            "rx_bps": total_rx_bps,
            "tx_bps": total_tx_bps,
            "sampled_at": datetime.now(timezone.utc).isoformat(),
        },
        "active_sessions": {
            "hotspot": len(active_hotspot),
            "pppoe": len(active_ppp),
            "total": len(active_hotspot) + len(active_ppp),
            "items": session_rows[:20],
        },
        "interfaces": [
            {
                "id": item.get(".id"),
                "name": item.get("name"),
                "type": item.get("type"),
                "running": item.get("running") in {True, "true", "yes"},
                "disabled": item.get("disabled") in {True, "true", "yes"},
                "mac_address": item.get("mac-address"),
                "comment": item.get("comment", ""),
                "mtu": item.get("mtu"),
                "traffic": traffic_by_name.get(item.get("name")) or {},
                "wireless": wireless_by_interface.get(item.get("name")) or {},
                "signal_strength": (wireless_by_interface.get(item.get("name")) or {}).get("signal_strength"),
            }
            for item in interfaces
        ],
        "pppoe_servers": [
            {
                "id": item.get(".id"),
                "name": item.get("service-name") or item.get("name"),
                "interface": item.get("interface"),
                "default_profile": item.get("default-profile"),
                "disabled": item.get("disabled") in {True, "true", "yes"},
            }
            for item in pppoe_servers
        ],
        "hotspot_servers": [
            {
                "id": item.get(".id"),
                "name": item.get("name"),
                "interface": item.get("interface"),
                "profile": item.get("profile"),
                "disabled": item.get("disabled") in {True, "true", "yes"},
            }
            for item in hotspot_servers
        ],
        "profiles": {
            "pppoe": [{"name": item.get("name"), "rate_limit": item.get("rate-limit")} for item in ppp_profiles],
            "hotspot": [{"name": item.get("name"), "rate_limit": item.get("rate-limit")} for item in hotspot_profiles],
        },
    }


def _remove_port_from_any_bridge(api, interface_name):
    """Finds if an interface is inside any bridge port configuration and completely removes it."""
    for port in api.path("interface", "bridge", "port").select():
        if port.get("interface") == interface_name:
            try:
                api.path("interface", "bridge", "port").remove(port[".id"])
            except Exception:
                pass


def _clear_wireless_password_for_hotspot(api, interface_name, tenant=None):
    """Set the tenant SSID and make an assigned WLAN open for Hotspot auth."""
    ssid = str((tenant or {}).get("business_name") or "Expressnet")[:32]
    try:
        wireless_rows = list(api.path("interface", "wireless").select())
    except Exception:
        wireless_rows = []

    wireless = next((item for item in wireless_rows if item.get("name") == interface_name), None)
    if wireless and wireless.get(".id"):
        profile_name = "billing-saas-open"
        try:
            profiles_path = api.path("interface", "wireless", "security-profiles")
            profiles = list(profiles_path.select())
            existing = next((item for item in profiles if item.get("name") == profile_name), None)
            fields = {
                "name": profile_name,
                "mode": "none",
                "authentication-types": "",
                "wpa-pre-shared-key": "",
                "wpa2-pre-shared-key": "",
                "supplicant-identity": "billing-saas",
            }
            if existing and existing.get(".id"):
                profiles_path.update(**{".id": existing[".id"], **fields})
            else:
                profiles_path.add(**fields)
            api.path("interface", "wireless").update(**{
                ".id": wireless[".id"],
                "ssid": ssid,
                "security-profile": profile_name,
                # Hotspot clients authenticate individually. Do not allow
                # one associated device to send layer-2 traffic directly to
                # another device on the same public WLAN.
                "default-forwarding": "no",
                "disabled": "no",
            })
            # Existing WPA associations retain dynamic keys until clients are
            # disconnected. Remove only registrations on the WLAN explicitly
            # converted to the open Hotspot profile so users do not need to
            # clear those entries manually in Winbox.
            try:
                registrations = api.path("interface", "wireless", "registration-table")
                for registration in list(registrations.select()):
                    if registration.get("interface") == interface_name and registration.get(".id"):
                        registrations.remove(registration[".id"])
            except Exception:
                pass
            return profile_name
        except Exception:
            pass

    # RouterOS 7's newer wifi package uses the /interface/wifi menu.
    try:
        wifi_rows = list(api.path("interface", "wifi").select())
        wifi = next((item for item in wifi_rows if item.get("name") == interface_name), None)
        if wifi and wifi.get(".id"):
            api.path("interface", "wifi").update(**{
                ".id": wifi[".id"],
                "configuration.ssid": ssid,
                "security.authentication-types": "",
                "security.passphrase": "",
                "disabled": "no",
            })
            try:
                registrations = api.path("interface", "wifi", "registration-table")
                for registration in list(registrations.select()):
                    if registration.get("interface") == interface_name and registration.get(".id"):
                        registrations.remove(registration[".id"])
            except Exception:
                pass
            return "open"
    except Exception:
        pass
    return None


def _enable_router_interface(api, interface):
    if not interface or not interface.get(".id"):
        return
    try:
        api.path("interface").update(**{".id": interface[".id"], "disabled": "no"})
    except Exception:
        pass


def _ensure_managed_hotspot_address(api, bridge_name):
    """Move the Hotspot gateway from a default bridge onto Expressnet's bridge.

    A fresh MikroTik normally already owns 192.168.88.1/24 on ``bridge``.
    Adding the same address to Expressnet-bridge then fails silently, leaving
    the assigned customer port without the gateway that Hotspot interception
    requires.  Reuse that address instead of creating a duplicate.
    """
    path = ("ip", "address")
    fields = {
        "address": "192.168.88.1/24",
        "interface": bridge_name,
        "comment": "Added by Expressnet",
    }
    existing = find_router_item_by_fields(api, path, {"address": fields["address"]})
    if existing and existing.get(".id"):
        return api.path(*path).update(**{".id": existing[".id"], **fields})
    return api.path(*path).add(**fields)


def configure_router_port(tenant, interface_name, service_type, profile_name="default", base_url=None):
    service_type = str(service_type or "").lower().strip()
    if service_type not in {"pppoe", "hotspot"}:
        raise ValueError("Port service must be either pppoe or hotspot")
    if service_type == "pppoe" and str(interface_name or "").lower().startswith(("wlan", "wifi", "wireless")):
        service_type = "hotspot"

    api = router_connect(tenant)
    try:
        warnings = []

        def supporting_step(label, operation):
            try:
                return operation()
            except Exception as exc:
                warning = f"{label}: {exc}"
                warnings.append(warning)
                logger.warning(
                    "Router port setup warning tenant=%s interface=%s step=%s error=%s",
                    tenant.get("id"), interface_name, label, exc,
                )
                return None

        interfaces = list(api.path("interface").select())
        interface = next((item for item in interfaces if item.get("name") == interface_name), None)
        if not interface or not interface.get(".id"):
            raise ValueError("Router interface not found")
        _enable_router_interface(api, interface)

        # Prepare the managed bridge before moving the port.  These supporting
        # services must not disconnect a customer port if one of their upserts
        # cannot be completed on this RouterOS version.
        managed_bridge = mikrotik_managed_bridge_name(tenant)
        existing_bridges = list(api.path("interface", "bridge").select())
        if not any(b.get("name") == managed_bridge for b in existing_bridges):
            api.path("interface", "bridge").add(name=managed_bridge, comment="Created by Expressnet")
        supporting_step("IP pool setup", lambda: upsert_router_item(
            api, ("ip", "pool"), {"name": "Expressnet-pool"},
            {"name": "Expressnet-pool", "ranges": "192.168.88.2-192.168.88.254", "comment": "IP Pool created by Expressnet"},
        ))
        supporting_step("bridge address setup", lambda: _ensure_managed_hotspot_address(api, managed_bridge))
        supporting_step("DHCP server setup", lambda: upsert_router_item(
            api, ("ip", "dhcp-server"), {"name": "Expressnet-dhcp"},
            {"name": "Expressnet-dhcp", "interface": managed_bridge, "address-pool": "Expressnet-pool", "lease-time": "4h", "disabled": "no"},
        ))
        supporting_step("DHCP network setup", lambda: upsert_router_item(
            api, ("ip", "dhcp-server", "network"), {"address": "192.168.88.0/24"},
            {"address": "192.168.88.0/24", "gateway": "192.168.88.1", "dns-server": "192.168.88.1"},
        ))
        supporting_step("NAT setup", lambda: upsert_router_item(
            api, ("ip", "firewall", "nat"),
            {"chain": "srcnat", "src-address": "192.168.88.0/24", "comment": "billing-saas hotspot masquerade"},
            {"chain": "srcnat", "src-address": "192.168.88.0/24", "action": "masquerade", "comment": "billing-saas hotspot masquerade"},
        ))
        # Create the router's RADIUS client entry (RadSec) when RADIUS is
        # enabled for this tenant. Without it, use-radius=yes on the Hotspot
        # profile has no server to talk to.
        radsec_ready = False
        if radius_client_enabled(tenant):
            # ``ensure_radius_client`` validates both the resolved endpoint
            # and the imported private client certificate.  Only enable
            # remote AAA below after that has actually succeeded.
            radsec_ready = supporting_step(
                "RADIUS client setup", lambda: ensure_radius_client(api, tenant)
            ) is not None
        isolation_warnings = supporting_step(
            "customer bridge isolation",
            lambda: _isolate_customer_bridge_from_router_management(api, managed_bridge),
        ) or []
        warnings.extend(isolation_warnings)
        warnings.extend(supporting_step(
            "router security hardening",
            lambda: ensure_router_security_hardening(api),
        ) or [])

        # Only remove the old bridge membership immediately before adding the
        # managed one, so a supporting-service failure cannot strand the port.
        _remove_port_from_any_bridge(api, interface_name)
        bridge_add_error = None
        try:
            api.path("interface", "bridge", "port").add(
                bridge=managed_bridge,
                interface=interface_name,
                horizon="1",
            )
        except Exception as exc:
            # A binary API reply can be lost after RouterOS has already applied
            # the add. Confirm the actual bridge state before treating it as a
            # failed assignment.
            bridge_add_error = exc
        managed_port_present = False
        for port in api.path("interface", "bridge", "port").select():
            if port.get("interface") == interface_name and port.get("bridge") == managed_bridge:
                managed_port_present = True
            if port.get("interface") == interface_name and port.get("bridge") == managed_bridge and port.get(".id"):
                try:
                    api.path("interface", "bridge", "port").update(**{
                        ".id": port[".id"],
                        "disabled": "no",
                        # Customer ports on the same bridge must not switch
                        # frames between each other. The bridge CPU remains
                        # reachable for DHCP/Hotspot, while subscribers stay
                        # isolated at layer 2.
                        "horizon": "1",
                    })
                except Exception as exc:
                    warnings.append(f"bridge port enable: {exc}")
                    logger.warning("Router port setup warning tenant=%s interface=%s step=bridge-port-enable error=%s", tenant.get("id"), interface_name, exc)
        if not managed_port_present:
            detail = f": {bridge_add_error}" if bridge_add_error else ""
            raise RouterOSAPIError(f"Router did not add {interface_name} to managed bridge {managed_bridge}{detail}")
        if bridge_add_error:
            warnings.append(f"bridge port add response: {bridge_add_error}")
        bind_interface = managed_bridge

        wireless_security_profile = None
        if service_type == "hotspot":
            wireless_security_profile = _clear_wireless_password_for_hotspot(api, interface_name, tenant)

        bridge_note = f"Interface '{interface_name}' successfully moved into Expressnet managed bridge '{managed_bridge}'."
        if warnings:
            bridge_note += " Warnings: " + "; ".join(warnings)

        if service_type == "pppoe":
            _set_bridge_port_pppoe_only(api, interface_name)
            api.path("interface").update(**{".id": interface[".id"], "comment": f"billing-saas:{service_type}:profile={profile_name or 'default'}"})
            servers = list(api.path("interface", "pppoe-server", "server").select())
            existing = next((item for item in servers if item.get("interface") == bind_interface), None)
            fields = {
                "service-name": "Expressnet-pppoe",
                "interface": bind_interface,
                "default-profile": profile_name or "INTERNET",
                "authentication": "pap,chap,mschap1,mschap2",
                "one-session-per-host": "yes",
                "disabled": "no",
            }
            if existing and existing.get(".id"):
                api.path("interface", "pppoe-server", "server").update(**{".id": existing[".id"], **fields})
                return {"updated": True, "service_type": service_type, "interface": interface_name, "bound_interface": bind_interface, "note": bridge_note}
            api.path("interface", "pppoe-server", "server").add(**fields)
            return {"created": True, "service_type": service_type, "interface": interface_name, "bound_interface": bind_interface, "note": bridge_note}

        captive = ensure_hotspot_captive_portal(tenant, base_url, radius_enabled=radsec_ready) or {}
        _clear_bridge_port_pppoe_only(api, interface_name)
        hotspot_profile = captive.get("profile") or "Expressnet-profile"
        api.path("interface").update(**{".id": interface[".id"], "comment": f"billing-saas:hotspot:portal={captive.get('portal_url') or ''}".strip()})
        
        servers = list(api.path("ip", "hotspot").select())
        existing = next((item for item in servers if item.get("interface") == bind_interface), None)
        if not existing:
            existing = next((item for item in servers if item.get("name") == "Expressnet-hotspot"), None)
        fields = {
            "name": "Expressnet-hotspot",
            "interface": bind_interface,
            "address-pool": "Expressnet-pool",
            "profile": hotspot_profile,
            "disabled": "no",
            "comment": f"Expressnet captive portal: {captive.get('portal_url') or ''}".strip(),
        }
        if existing and existing.get(".id"):
            api.path("ip", "hotspot").update(**{".id": existing[".id"], **fields})
            for server in servers:
                if server.get(".id") and server.get(".id") != existing[".id"] and server.get("name") == "Expressnet-hotspot":
                    try:
                        api.path("ip", "hotspot").update(**{".id": server[".id"], "disabled": "yes"})
                    except Exception:
                        pass
            return {"updated": True, "service_type": service_type, "interface": interface_name, "bound_interface": bind_interface, "profile": hotspot_profile, "portal_url": captive.get("portal_url"), "wireless_security_profile": wireless_security_profile, "note": bridge_note}
        api.path("ip", "hotspot").add(**fields)
        return {"created": True, "service_type": service_type, "interface": interface_name, "bound_interface": bind_interface, "profile": hotspot_profile, "portal_url": captive.get("portal_url"), "wireless_security_profile": wireless_security_profile, "note": bridge_note}
    finally:
        api.close()


def _clear_bridge_port_pppoe_only(api, interface_name):
    for item in list(api.path("interface", "bridge", "filter").select()):
        if item.get("comment") == f"billing-saas pppoe-only {interface_name}" and item.get(".id"):
            try:
                api.path("interface", "bridge", "filter").remove(item[".id"])
            except Exception:
                pass


def _set_bridge_port_pppoe_only(api, interface_name):
    _clear_bridge_port_pppoe_only(api, interface_name)
    bridge_filter = api.path("interface", "bridge", "filter")
    comment = f"billing-saas pppoe-only {interface_name}"
    for chain in ("input", "forward"):
        bridge_filter.add(chain=chain, **{"in-interface": interface_name, "mac-protocol": "pppoe-discovery", "action": "accept", "comment": comment})
        bridge_filter.add(chain=chain, **{"in-interface": interface_name, "mac-protocol": "pppoe", "action": "accept", "comment": comment})
        bridge_filter.add(chain=chain, **{"in-interface": interface_name, "action": "drop", "comment": comment})
    bridge_filter.add(chain="output", **{"out-interface": interface_name, "mac-protocol": "pppoe-discovery", "action": "accept", "comment": comment})
    bridge_filter.add(chain="output", **{"out-interface": interface_name, "mac-protocol": "pppoe", "action": "accept", "comment": comment})
    bridge_filter.add(chain="output", **{"out-interface": interface_name, "action": "drop", "comment": comment})


def _isolate_customer_bridge_from_router_management(api, bridge_name):
    """Allow captive network services, then drop all other router input from customer ports."""
    warnings = []
    for item in list(api.path("interface", "list", "member").select()):
        if item.get("interface") == bridge_name and item.get(".id"):
            try:
                api.path("interface", "list", "member").remove(item[".id"])
            except Exception as exc:
                warning = f"customer bridge-list cleanup: {exc}"
                warnings.append(warning)
                logger.warning("Router customer bridge isolation warning bridge=%s error=%s", bridge_name, exc)
    try:
        upsert_router_item(
            api,
            ("interface", "list"),
            {"name": "EXPRESSNET-CUSTOMER"},
            {"name": "EXPRESSNET-CUSTOMER", "comment": "Expressnet customer-only interfaces"},
        )
        upsert_router_item(
            api,
            ("interface", "list", "member"),
            {"interface": bridge_name},
            {"list": "EXPRESSNET-CUSTOMER", "interface": bridge_name, "comment": "billing-saas customer bridge"},
        )
    except Exception as exc:
        warning = f"customer interface-list setup: {exc}"
        warnings.append(warning)
        logger.warning("Router customer bridge isolation warning bridge=%s error=%s", bridge_name, exc)

    comments = {
        "billing-saas allow customer dns",
        "billing-saas allow customer dhcp",
        "billing-saas allow customer hotspot service",
        "billing-saas allow hotspot internet",
        "billing-saas block customer router access",
    }
    for item in list(api.path("ip", "firewall", "filter").select()):
        if item.get("comment") in comments and item.get(".id"):
            try:
                api.path("ip", "firewall", "filter").remove(item[".id"])
            except Exception as exc:
                warning = f"customer firewall cleanup: {exc}"
                warnings.append(warning)
                logger.warning("Router customer bridge isolation warning bridge=%s error=%s", bridge_name, exc)

    firewall = api.path("ip", "firewall", "filter")
    before = next((item.get(".id") for item in firewall.select() if item.get("comment") == "defconf: drop all not coming from LAN" and item.get(".id")), None)

    def add_customer_rule(**fields):
        if before:
            fields["place-before"] = before
        return firewall.add(**fields)

    add_customer_rule(chain="input", action="accept", **{"in-interface": bridge_name, "protocol": "udp", "dst-port": "53", "comment": "billing-saas allow customer dns"})
    add_customer_rule(chain="input", action="accept", **{"in-interface": bridge_name, "protocol": "tcp", "dst-port": "53", "comment": "billing-saas allow customer dns"})
    add_customer_rule(chain="input", action="accept", **{"in-interface": bridge_name, "protocol": "udp", "dst-port": "67,68", "comment": "billing-saas allow customer dhcp"})
    add_customer_rule(chain="input", action="accept", **{"in-interface": bridge_name, "protocol": "tcp", "dst-port": "80,443,64872-64875", "comment": "billing-saas allow customer hotspot service"})
    # The customer bridge is intentionally not a member of the operator LAN
    # list.  Do not rely on a router's default LAN-to-WAN rule in that case:
    # explicitly pass only authenticated Hotspot sessions to the forward
    # chain.  Unauthenticated devices remain governed by Hotspot interception
    # and the walled garden.
    add_customer_rule(chain="forward", action="accept", **{"in-interface": bridge_name, "hotspot": "auth", "comment": "billing-saas allow hotspot internet"})
    add_customer_rule(chain="input", action="drop", **{"in-interface": bridge_name, "comment": "billing-saas block customer router access"})

    try:
        ensure_customer_service_forwarding(api)
    except Exception as exc:
        warning = f"customer service forwarding: {exc}"
        warnings.append(warning)
        logger.warning("Router customer forwarding warning bridge=%s error=%s", bridge_name, exc)

    return warnings


def _rsc_escape(value):
    return str(value or "").replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")


def _build_port_command_script(interface_name, service_type, profile_name, portal_url, bridge_name=None, tenant=None, lan_config=None, wan_interface="ether1", radius_enabled=False):
    interface_lower = str(interface_name or "").lower()
    service_type = str(service_type or "").lower().strip()
    if service_type == "pppoe" and interface_lower.startswith(("wlan", "wifi", "wireless")):
        service_type = "hotspot"
        portal_url = portal_url or captive_portal_url(tenant)
    bridge_name = bridge_name or mikrotik_managed_bridge_name()
    lan_config = lan_config or {}
    lan_cidr = str(lan_config.get("lan_cidr") or "192.168.88.1/24")
    lan_gateway = str(lan_config.get("lan_gateway") or "192.168.88.1")
    lan_network = str(lan_config.get("lan_network") or "192.168.88.0/24")
    dhcp_pool = str(lan_config.get("dhcp_pool") or "192.168.88.2-192.168.88.254")
    wan_interface = _rsc_escape(wan_interface or "ether1")
    # Create the RADIUS client entry on the router itself. The Hotspot profile
    # below enables remote AAA only after this entry is confirmed.  The local
    # variable also ensures an agent command with no imported client cert
    # still brings up a working captive portal with local accounts.
    radius_client_block = (
        _radius_client_script(tenant)
        if radius_enabled
        else ':local billingRadiusReady no; '
    )
    portal_comment = portal_url or ""
    portal_host = urlparse(portal_url or "").netloc.split("@")[-1].split(":")[0]
    company_ssid = _rsc_escape(str((tenant or {}).get("business_name") or "Expressnet")[:32])
    wireless_setup = (
        f':do {{ /interface wireless security-profiles add name="billing-saas-open" mode=none authentication-types="" wpa-pre-shared-key="" wpa2-pre-shared-key="" supplicant-identity="billing-saas" }} on-error={{ /interface wireless security-profiles set [find name="billing-saas-open"] mode=none authentication-types="" wpa-pre-shared-key="" wpa2-pre-shared-key="" supplicant-identity="billing-saas" }}; '
        f':do {{ /interface wireless set [find name="{_rsc_escape(interface_name)}"] ssid="{company_ssid}" security-profile="billing-saas-open" default-forwarding=no disabled=no }} on-error={{}}; '
        f':do {{ /interface wifi set [find name="{_rsc_escape(interface_name)}"] configuration.ssid="{company_ssid}" security.authentication-types="" security.passphrase="" disabled=no }} on-error={{}}; '
    ) if interface_lower.startswith(("wlan", "wifi", "wireless")) else ""

    # --- Hotspot file writes with LOGGED errors and verification ---
    hotspot_file_writes = ""
    if portal_url:
        hotspot_file_writes = routeros_hotspot_fetch_script(portal_url)

    customer_bridge_isolation = (
        f':do {{ /interface list member remove [find interface="{_rsc_escape(bridge_name)}"] }} on-error={{}}; '
        f':do {{ /interface list add name=EXPRESSNET-CUSTOMER comment="Expressnet customer-only interfaces" }} on-error={{}}; '
        f':do {{ /interface list member add list=EXPRESSNET-CUSTOMER interface="{_rsc_escape(bridge_name)}" comment="billing-saas customer bridge" }} on-error={{ /interface list member set [find interface="{_rsc_escape(bridge_name)}"] list=EXPRESSNET-CUSTOMER comment="billing-saas customer bridge" }}; '
        f':do {{ /ip firewall filter remove [find comment="billing-saas allow customer dns"] }} on-error={{}}; '
        f':do {{ /ip firewall filter remove [find comment="billing-saas allow customer dhcp"] }} on-error={{}}; '
        f':do {{ /ip firewall filter remove [find comment="billing-saas allow customer hotspot service"] }} on-error={{}}; '
        f':do {{ /ip firewall filter remove [find comment="billing-saas allow hotspot internet"] }} on-error={{}}; '
        f':do {{ /ip firewall filter remove [find comment="billing-saas block customer router access"] }} on-error={{}}; '
        f':local billingInputDrop [/ip firewall filter find comment="defconf: drop all not coming from LAN"]; '
        f':if ([:len $billingInputDrop] > 0) do={{ '
        f'/ip firewall filter add chain=input action=accept in-interface="{_rsc_escape(bridge_name)}" protocol=udp dst-port=53 place-before=$billingInputDrop comment="billing-saas allow customer dns"; '
        f'/ip firewall filter add chain=input action=accept in-interface="{_rsc_escape(bridge_name)}" protocol=tcp dst-port=53 place-before=$billingInputDrop comment="billing-saas allow customer dns"; '
        f'/ip firewall filter add chain=input action=accept in-interface="{_rsc_escape(bridge_name)}" protocol=udp dst-port=67,68 place-before=$billingInputDrop comment="billing-saas allow customer dhcp"; '
        f'/ip firewall filter add chain=input action=accept in-interface="{_rsc_escape(bridge_name)}" protocol=tcp dst-port=80,443,64872-64875 place-before=$billingInputDrop comment="billing-saas allow customer hotspot service"; '
        f'/ip firewall filter add chain=forward action=accept in-interface="{_rsc_escape(bridge_name)}" hotspot=auth place-before=$billingInputDrop comment="billing-saas allow hotspot internet"; '
        f'/ip firewall filter add chain=input action=drop in-interface="{_rsc_escape(bridge_name)}" place-before=$billingInputDrop comment="billing-saas block customer router access"; '
        f'}} else={{ '
        f'/ip firewall filter add chain=input action=accept in-interface="{_rsc_escape(bridge_name)}" protocol=udp dst-port=53 comment="billing-saas allow customer dns"; '
        f'/ip firewall filter add chain=input action=accept in-interface="{_rsc_escape(bridge_name)}" protocol=tcp dst-port=53 comment="billing-saas allow customer dns"; '
        f'/ip firewall filter add chain=input action=accept in-interface="{_rsc_escape(bridge_name)}" protocol=udp dst-port=67,68 comment="billing-saas allow customer dhcp"; '
        f'/ip firewall filter add chain=input action=accept in-interface="{_rsc_escape(bridge_name)}" protocol=tcp dst-port=80,443,64872-64875 comment="billing-saas allow customer hotspot service"; '
        f'/ip firewall filter add chain=forward action=accept in-interface="{_rsc_escape(bridge_name)}" hotspot=auth comment="billing-saas allow hotspot internet"; '
        f'/ip firewall filter add chain=input action=drop in-interface="{_rsc_escape(bridge_name)}" comment="billing-saas block customer router access"; '
        f'}}; '
        f':do {{ /tool mac-server set allowed-interface-list=LAN }} on-error={{}}; '
        f':do {{ /tool mac-server mac-winbox set allowed-interface-list=LAN }} on-error={{}}; '
        f':do {{ /ip service set [find name=telnet] disabled=yes }} on-error={{}}; '
        f':do {{ /ip service set [find name=ftp] disabled=yes }} on-error={{}}; '
        f':do {{ /ip service set [find name=www] disabled=yes }} on-error={{}}; '
        f':do {{ /ip service set [find name=www-ssl] disabled=yes }} on-error={{}}; '
        f':do {{ /ip neighbor discovery-settings set discover-interface-list=LAN }} on-error={{}}; '
        f':do {{ /ip ssh set strong-crypto=yes }} on-error={{}}; '
        f':do {{ /ip settings set tcp-syncookies=yes }} on-error={{}}; '
    )

    hotspot_setup = ""
    if portal_url:
        hotspot_setup = (
            f':do {{ /ip dns set allow-remote-requests=yes }} on-error={{ :log warning "Billing SaaS: failed to enable DNS for hotspot clients" }}; '
            f':do {{ /interface list member remove [find interface="{_rsc_escape(bridge_name)}"] }} on-error={{}}; '
            f':do {{ /interface list add name=EXPRESSNET-CUSTOMER comment="Expressnet customer-only interfaces" }} on-error={{}}; '
            f':do {{ /interface list member add list=EXPRESSNET-CUSTOMER interface="{_rsc_escape(bridge_name)}" comment="billing-saas captive customer" }} on-error={{ /interface list member set [find interface="{_rsc_escape(bridge_name)}"] list=EXPRESSNET-CUSTOMER comment="billing-saas captive customer" }}; '
            f':do {{ /ip firewall filter remove [find comment="billing-saas allow hotspot dns"] }} on-error={{}}; '
            f':do {{ /ip firewall filter remove [find comment="billing-saas allow hotspot dhcp"] }} on-error={{}}; '
            f':do {{ /ip firewall filter remove [find comment="billing-saas allow hotspot web-proxy"] }} on-error={{}}; '
            f':do {{ /ip firewall filter remove [find comment="billing-saas allow hotspot internet"] }} on-error={{}}; '
            f':do {{ /ip firewall filter add chain=input action=accept in-interface="{_rsc_escape(bridge_name)}" protocol=udp dst-port=53 place-before=[find comment="defconf: drop all not coming from LAN"] comment="billing-saas allow hotspot dns" }} on-error={{ /ip firewall filter add chain=input action=accept in-interface="{_rsc_escape(bridge_name)}" protocol=udp dst-port=53 comment="billing-saas allow hotspot dns" }}; '
            f':do {{ /ip firewall filter add chain=input action=accept in-interface="{_rsc_escape(bridge_name)}" protocol=tcp dst-port=53 place-before=[find comment="defconf: drop all not coming from LAN"] comment="billing-saas allow hotspot dns" }} on-error={{ /ip firewall filter add chain=input action=accept in-interface="{_rsc_escape(bridge_name)}" protocol=tcp dst-port=53 comment="billing-saas allow hotspot dns" }}; '
            f':do {{ /ip firewall filter add chain=input action=accept in-interface="{_rsc_escape(bridge_name)}" protocol=udp dst-port=67,68 place-before=[find comment="defconf: drop all not coming from LAN"] comment="billing-saas allow hotspot dhcp" }} on-error={{ /ip firewall filter add chain=input action=accept in-interface="{_rsc_escape(bridge_name)}" protocol=udp dst-port=67,68 comment="billing-saas allow hotspot dhcp" }}; '
            f':do {{ /ip firewall filter add chain=input action=accept in-interface="{_rsc_escape(bridge_name)}" protocol=tcp dst-port=80,443,64872-64875 place-before=[find comment="defconf: drop all not coming from LAN"] comment="billing-saas allow hotspot web-proxy" }} on-error={{ /ip firewall filter add chain=input action=accept in-interface="{_rsc_escape(bridge_name)}" protocol=tcp dst-port=80,443,64872-64875 comment="billing-saas allow hotspot web-proxy" }}; '
            f':do {{ /ip firewall filter add chain=forward action=accept in-interface="{_rsc_escape(bridge_name)}" hotspot=auth comment="billing-saas allow hotspot internet" }} on-error={{}}; '
            f':do {{ /ip hotspot profile add name="Expressnet-profile" hotspot-address={_rsc_escape(lan_gateway)} dns-name=hot.spot login-by=cookie,http-pap,trial,mac-cookie use-radius=$billingRadiusReady radius-accounting=$billingRadiusReady html-directory=Expressnet-hotspot radius-interim-update=5m comment="Expressnet captive portal: {portal_comment}" }} '
            f'on-error={{ /ip hotspot profile set [find name="Expressnet-profile"] hotspot-address={_rsc_escape(lan_gateway)} dns-name=hot.spot login-by=cookie,http-pap,trial,mac-cookie use-radius=$billingRadiusReady radius-accounting=$billingRadiusReady html-directory=Expressnet-hotspot radius-interim-update=5m comment="Expressnet captive portal: {portal_comment}" }}; '
            f':do {{ /ip firewall nat remove [find comment="billing-saas hotspot masquerade"] }} on-error={{}}; '
            f':do {{ /ip firewall nat add chain=srcnat src-address={_rsc_escape(lan_network)} action=masquerade comment="billing-saas hotspot masquerade" }} on-error={{ :log warning "Billing SaaS: failed to add hotspot masquerade" }}; '
            + "".join(
                f':do {{ /ip hotspot walled-garden add action=allow dst-host="{_rsc_escape(h)}" comment="billing-saas captive portal access" }} on-error={{ :log warning "Billing SaaS: walled-garden add failed" }}; '
                for h in walled_garden_hosts(tenant, portal_host)
            ) + ' '
            f':local billingPortalIp ""; '
            f':do {{ :set billingPortalIp [:resolve "{portal_host}"] }} on-error={{ :log warning "Billing SaaS portal DNS resolve failed" }}; '
            f':if ([:len $billingPortalIp] > 0) do={{ '
            f':do {{ /ip dns static remove [find name="{portal_host}" comment="billing-saas captive portal dns"] }} on-error={{}}; '
            f':do {{ /ip dns static add name="{portal_host}" address=$billingPortalIp comment="billing-saas captive portal dns" }} on-error={{}}; '
            f':do {{ /ip hotspot walled-garden ip add action=accept dst-address=$billingPortalIp protocol=tcp dst-port=80 comment="billing-saas captive portal access" }} on-error={{ :log warning "Billing SaaS: walled-garden ip add failed" }}; '
            f':do {{ /ip hotspot walled-garden ip add action=accept dst-address=$billingPortalIp protocol=tcp dst-port=443 comment="billing-saas captive portal access" }} on-error={{ :log warning "Billing SaaS: walled-garden ip add failed" }}; '
            f'}}; '
            f'{hotspot_file_writes}'
        )

    # --- Default PPPoE server creation (at provisioning time, not lazy per-port) ---
    pppoe_server_block = (
        f'  :do {{ /interface bridge filter remove [find comment="billing-saas pppoe-only {interface_name}"] }} on-error={{}}; '
        f'  :foreach billingChain in={{"input";"forward"}} do={{ '
        f'    :do {{ /interface bridge filter add chain=$billingChain in-interface="{interface_name}" mac-protocol=pppoe-discovery action=accept comment="billing-saas pppoe-only {interface_name}" }} on-error={{}}; '
        f'    :do {{ /interface bridge filter add chain=$billingChain in-interface="{interface_name}" mac-protocol=pppoe action=accept comment="billing-saas pppoe-only {interface_name}" }} on-error={{}}; '
        f'    :do {{ /interface bridge filter add chain=$billingChain in-interface="{interface_name}" action=drop comment="billing-saas pppoe-only {interface_name}" }} on-error={{}}; '
        f'  }}; '
        f'  :do {{ /interface bridge filter add chain=output out-interface="{interface_name}" mac-protocol=pppoe-discovery action=accept comment="billing-saas pppoe-only {interface_name}" }} on-error={{}}; '
        f'  :do {{ /interface bridge filter add chain=output out-interface="{interface_name}" mac-protocol=pppoe action=accept comment="billing-saas pppoe-only {interface_name}" }} on-error={{}}; '
        f'  :do {{ /interface bridge filter add chain=output out-interface="{interface_name}" action=drop comment="billing-saas pppoe-only {interface_name}" }} on-error={{}}; '
        f'  :local billingSvc [/interface pppoe-server server find interface="{bridge_name}"]; '
        f'  :if ([:len $billingSvc] > 0) do={{ /interface pppoe-server server set $billingSvc service-name="billing-{interface_name}" authentication=pap,chap,mschap1,mschap2 default-profile="{profile_name}" one-session-per-host=yes disabled=no }} else={{ /interface pppoe-server server add service-name="billing-{interface_name}" authentication=pap,chap,mschap1,mschap2 interface="{bridge_name}" default-profile="{profile_name}" one-session-per-host=yes disabled=no }}; '
    )

    # --- Hotspot server creation ---
    hotspot_server_block = (
        f'  :do {{ /interface bridge filter remove [find comment="billing-saas pppoe-only {interface_name}"] }} on-error={{}}; '
        f'  {hotspot_setup}'
        f'  {wireless_setup}'
        f'  :local billingHs [/ip hotspot find interface="{bridge_name}"]; '
        f'  :if ([:len $billingHs] = 0) do={{ :set billingHs [/ip hotspot find name="Expressnet-hotspot"] }}; '
        f'  :if ([:len $billingHs] > 0) do={{ /ip hotspot set $billingHs name="Expressnet-hotspot" interface="{bridge_name}" address-pool=Expressnet-pool profile="Expressnet-profile" disabled=no }} else={{ /ip hotspot add name="Expressnet-hotspot" interface="{bridge_name}" address-pool=Expressnet-pool profile="Expressnet-profile" disabled=no }}; '
        f'  :foreach hs in=[/ip hotspot find name="Expressnet-hotspot"] do={{ :if ([/ip hotspot get $hs interface] != "{bridge_name}") do={{ /ip hotspot disable $hs }} }}; '
        f'  :if ([:len [/ip hotspot find interface="{bridge_name}" disabled=no]] = 0) do={{ :log error "Billing SaaS: Hotspot server is not active on billing bridge"; :error "Hotspot server missing on billing bridge" }}; '
    )

    cleanup_block = ':log info "Billing SaaS: preserving existing PPP secrets and Hotspot users"; '
    outbound_access_script = (
        f':do {{ /ip dhcp-client add interface="{wan_interface}" add-default-route=yes use-peer-dns=yes disabled=no comment="billing-saas wan" }} '
        f'on-error={{ :do {{ /ip dhcp-client set [find interface="{wan_interface}"] add-default-route=yes use-peer-dns=yes disabled=no comment="billing-saas wan" }} on-error={{}} }}; '
        f':do {{ /ip dns set allow-remote-requests=yes }} on-error={{}}; '
        f':do {{ /ip firewall nat remove [find comment="billing-saas masquerade"] }} on-error={{}}; '
        f':do {{ /ip firewall nat add chain=srcnat action=masquerade out-interface="{wan_interface}" comment="billing-saas masquerade" }} on-error={{ :log warning "Billing SaaS: WAN masquerade setup failed" }}; '
    )

    return (
        f':do {{ /interface enable [find name="{interface_name}"] }} on-error={{ :log warning "Billing SaaS: failed to enable interface {interface_name}" }}; '
        f'{outbound_access_script}'
        f'{radius_client_block}'
        # A newly discovered customer port is commonly not in any bridge yet.
        # RouterOS raises "no such item" for a bare remove in that case, which
        # aborts the agent command before it can acknowledge the assignment.
        f':do {{ /interface bridge port remove [find interface="{interface_name}"] }} on-error={{}}; '
        f':if ([:len [/interface bridge find name="{bridge_name}"]] = 0) do={{ /interface bridge add name="{bridge_name}" comment="Created by Expressnet" }}; '
        f':do {{ /ip pool add name=Expressnet-pool ranges={_rsc_escape(dhcp_pool)} comment="IP Pool created by Expressnet" }} on-error={{ /ip pool set [find name=Expressnet-pool] ranges={_rsc_escape(dhcp_pool)} comment="IP Pool created by Expressnet" }}; '
        # A reset RB951 already has the gateway on its default bridge.  Do
        # not set the address value again after ``add`` reports a duplicate:
        # RouterOS rejects that as "already have such address" and aborts an
        # imported agent command.  Move the existing address by interface.
        f':do {{ /ip address add address={_rsc_escape(lan_cidr)} interface="{bridge_name}" comment="Added by Expressnet" }} on-error={{ :do {{ /ip address set [find address={_rsc_escape(lan_cidr)}] interface="{bridge_name}" comment="Added by Expressnet" }} on-error={{ :log warning "Billing SaaS: gateway move failed" }} }}; '
        f':do {{ /ip dhcp-server add name=Expressnet-dhcp interface="{bridge_name}" address-pool=Expressnet-pool lease-time=4h disabled=no }} on-error={{ /ip dhcp-server set [find name=Expressnet-dhcp] interface="{bridge_name}" address-pool=Expressnet-pool lease-time=4h disabled=no }}; '
        f':do {{ /ip dhcp-server network add address={_rsc_escape(lan_network)} gateway={_rsc_escape(lan_gateway)} dns-server={_rsc_escape(lan_gateway)} }} on-error={{ /ip dhcp-server network set [find address={_rsc_escape(lan_network)}] gateway={_rsc_escape(lan_gateway)} dns-server={_rsc_escape(lan_gateway)} }}; '
        f'{customer_bridge_isolation}'
        f'/interface bridge port add bridge="{bridge_name}" interface="{interface_name}" horizon=1; '
        f':do {{ /interface bridge port set [find interface="{interface_name}"] horizon=1 disabled=no }} on-error={{}}; '
        f':do {{ /interface set [find name="{interface_name}"] comment="billing-saas:{service_type}:portal={portal_comment}" }} on-error={{ :log warning "Billing SaaS: failed to set interface comment" }}; '
        f':if ([:len [/interface bridge port find interface="{interface_name}" bridge="{bridge_name}" disabled=no]] = 0) do={{ :log error "Billing SaaS: {interface_name} is not active on {bridge_name}"; :error "Customer interface not active on billing bridge" }}; '
        f'{cleanup_block}'
        f':if ("{service_type}" = "pppoe") do={{ '
        f'  {pppoe_server_block}'
        f'}} else={{ '
        f'  {hotspot_server_block}'
        f'}}; '
        f'{customer_bridge_isolation}'
    )


def upsert_customer_access(tenant, customer, disabled=False):
    service_type = customer.get("service_type") or "hotspot"
    if not has_mikrotik_credentials(tenant):
        return None
    api = router_connect(tenant)
    try:
        ensure_rate_limit_fasttrack_exemptions(api)
        ensure_customer_service_forwarding(api)
        if not remote_radius_auth_enabled(tenant):
            # A previous RadSec bootstrap can leave RouterOS waiting for an
            # unreachable server before it checks the local users below.
            try:
                api.command("/ppp/aaa/set", {"use-radius": "no", "accounting": "no"})
            except Exception:
                logger.warning("Could not disable PPP RADIUS for local authentication", exc_info=True)
        if service_type == "hotspot":
            radius_client = find_router_item_by_fields(
                api, ("radius",), {"comment": RADIUS_CLIENT_COMMENT}
            )
            use_local_hotspot_auth = not radius_client_enabled(tenant) or not radius_client
        else:
            use_local_hotspot_auth = False
        if use_local_hotspot_auth:
            # A previous RADIUS deployment can leave the active Expressnet
            # profile set to use-radius=yes.  When RADIUS is NOT enabled for
            # this router, ensure that a payment always authenticates against
            # the Hotspot user we create below.  When RADIUS is enabled the
            # profile must keep use-radius=yes, otherwise the RADIUS client
            # created by ensure_radius_client would never be used.
            servers = list(api.path("ip", "hotspot").select(proplist=("profile",)))
            profile_names = {"Expressnet-profile"}
            profile_names.update(str(server.get("profile") or "") for server in servers)
            for profile in api.path("ip", "hotspot", "profile").select(proplist=(".id", "name", "use-radius", "radius-accounting")):
                if profile.get(".id") and profile.get("name") in profile_names:
                    try:
                        api.path("ip", "hotspot", "profile").update(**{
                            ".id": profile[".id"],
                            "use-radius": "no",
                            "radius-accounting": "no",
                        })
                    except RouterOSAPIError:
                        # Some RouterOS versions do not expose
                        # radius-accounting on every profile. Local auth is
                        # still the essential setting for paid users.
                        api.path("ip", "hotspot", "profile").update(**{
                            ".id": profile[".id"],
                            "use-radius": "no",
                        })
        if service_type == "tv":
            mac_address = str(customer.get("mac_address") or customer.get("username") or "").strip().upper()
            if not mac_address:
                return None
            path = ("ip", "hotspot", "ip-binding")
            router_path = api.path(*path)
            existing = find_router_item_by_fields(api, path, {"mac-address": mac_address})
            fields = {
                "mac-address": mac_address,
                "type": "bypassed",
                "comment": f"billing-saas tv access: {customer.get('package_name') or customer.get('package') or ''}".strip(),
                "disabled": "yes" if disabled else "no",
            }
            if existing and existing.get(".id"):
                router_path.update(**{".id": existing[".id"], **fields})
                return existing[".id"]
            return router_path.add(**fields)
        if service_type == "static":
            managed_bridge = mikrotik_managed_bridge_name(tenant)
            bridge_path = api.path("interface", "bridge")
            if not find_router_item(api, ("interface", "bridge"), managed_bridge):
                bridge_path.add(name=managed_bridge, comment="Created by Expressnet")
            pool_path = api.path("ip", "pool")
            static_pool = find_router_item(api, ("ip", "pool"), "Expressnet-static-pool")
            pool_fields = {"name": "Expressnet-static-pool", "ranges": "172.30.0.2-172.30.255.254", "comment": "Expressnet static customer pool"}
            if static_pool and static_pool.get(".id"):
                pool_path.update(**{".id": static_pool[".id"], **pool_fields})
            else:
                pool_path.add(**pool_fields)
            upsert_router_item(
                api,
                ("ip", "address"),
                {"interface": managed_bridge, "comment": "Expressnet static gateway"},
                {"address": "172.30.0.1/16", "interface": managed_bridge, "comment": "Expressnet static gateway"},
            )
            upsert_router_item(
                api,
                ("ip", "dhcp-server", "network"),
                {"address": "172.30.0.0/16"},
                {"address": "172.30.0.0/16", "gateway": "172.30.0.1", "dns-server": "172.30.0.1"},
            )
            upsert_router_item(
                api,
                ("ip", "firewall", "nat"),
                {"chain": "srcnat", "src-address": "172.30.0.0/16", "comment": "billing-saas static masquerade"},
                {"chain": "srcnat", "src-address": "172.30.0.0/16", "action": "masquerade", "comment": "billing-saas static masquerade"},
            )
            # Static subscribers use the same customer bridge isolation as
            # Hotspot/PPPoE. Explicit forwarding keeps their fixed subnet
            # routable on stock MikroTik firewalls where that bridge is not a
            # member of the operator LAN list.
            ensure_customer_service_forwarding(api)
            binding_path = api.path("ip", "hotspot", "ip-binding")
            gateway_binding = find_router_item_by_fields(api, ("ip", "hotspot", "ip-binding"), {"address": "172.30.0.1"})
            if gateway_binding and gateway_binding.get(".id"):
                try:
                    binding_path.remove(gateway_binding[".id"])
                except Exception:
                    pass
            if customer.get("ip_address"):
                if str(customer.get("ip_address") or "").strip() == "172.30.0.1":
                    return True
                address_list_path = api.path("ip", "firewall", "address-list")
                address_list_item = find_router_item_by_fields(
                    api,
                    ("ip", "firewall", "address-list"),
                    {"list": "Expressnet-bandwidth-clients", "address": customer["ip_address"]},
                )
                address_list_fields = {
                    "list": "Expressnet-bandwidth-clients",
                    "address": customer["ip_address"],
                    "comment": "billing-saas static bandwidth",
                }
                if address_list_item and address_list_item.get(".id"):
                    address_list_path.update(**{".id": address_list_item[".id"], **address_list_fields})
                else:
                    address_list_path.add(**address_list_fields)
                binding = find_router_item_by_fields(api, ("ip", "hotspot", "ip-binding"), {"address": customer["ip_address"]})
                binding_fields = {
                    "address": customer["ip_address"],
                    "type": "bypassed",
                    "comment": f"Expressnet-static-pool: {customer.get('name') or customer.get('phone') or customer.get('username') or ''}".strip(),
                    "disabled": "yes" if disabled else "no",
                }
                if binding and binding.get(".id"):
                    binding_path.update(**{".id": binding[".id"], **binding_fields})
                else:
                    binding_path.add(**binding_fields)
                queue_path = api.path("queue", "simple")
                queue_name = f"Expressnet-static-{customer['ip_address']}"
                existing_queue = find_router_item(api, ("queue", "simple"), queue_name)
                rate_limit = normalize_rate_limit(customer.get("speed") or customer.get("rate_limit") or "")
                if existing_queue and existing_queue.get(".id") and not rate_limit:
                    queue_path.remove(existing_queue[".id"])
                elif existing_queue and existing_queue.get(".id"):
                    queue_fields = {
                        "name": queue_name,
                        "target": f"{customer['ip_address']}/32",
                        "disabled": "yes" if disabled else "no",
                        "comment": "billing-saas static bandwidth",
                    }
                    if rate_limit:
                        queue_fields["max-limit"] = rate_limit
                    queue_path.update(**{".id": existing_queue[".id"], **queue_fields})
                elif rate_limit:
                    queue_path.add(**{
                        "name": queue_name,
                        "target": f"{customer['ip_address']}/32",
                        "max-limit": rate_limit,
                        "disabled": "yes" if disabled else "no",
                        "comment": "billing-saas static bandwidth",
                    })
            # A static subscriber bypasses the Hotspot while paid.  Schedule
            # the same wall-clock expiry used by PPPoE/Hotspot so removing the
            # bypass returns the device to the captive payment page promptly,
            # rather than waiting for the periodic expiry worker.
            _sync_customer_access_expiry(api, customer, "static", disabled)
            return True
        path = ("ppp", "secret") if service_type == "pppoe" else ("ip", "hotspot", "user")
        router_path = api.path(*path)
        existing = find_router_item(api, path, customer.get("username"))
        
        # Explicit password stripping or validation logic per specifications
        password = str(customer.get("password") or customer.get("radius_secret") or "").strip()
        fields = {
            "name": customer.get("username"),
            "password": password,
            "profile": customer.get("package_name") or customer.get("package"),
            "disabled": "yes" if disabled else "no",
            "comment": f"billing-saas access expires: {customer.get('expires_at') or customer.get('expiry_date') or ''}".strip(),
        }
        if service_type in {"pppoe", "static"}:
            fields["service"] = "pppoe"
            if service_type == "pppoe":
                remote_address = pppoe_simple_queue_address(customer)
                if remote_address:
                    fields["remote-address"] = remote_address
            elif customer.get("ip_address"):
                fields["remote-address"] = customer["ip_address"]
        else:
            if customer.get("ip_address"):
                fields["address"] = str(customer.get("ip_address") or "").strip()
            limit_uptime = routeros_duration(customer.get("duration_seconds") or customer.get("limit_seconds"))
            if limit_uptime:
                fields["limit-uptime"] = limit_uptime
            try:
                limit_bytes_total = int(float(customer.get("limit_bytes_total") or customer.get("data_limit_bytes") or 0))
            except (TypeError, ValueError):
                limit_bytes_total = 0
            if limit_bytes_total > 0:
                fields["limit-bytes-total"] = str(limit_bytes_total)
        if existing and existing.get(".id"):
            router_path.update(**{".id": existing[".id"], **fields})
            if service_type == "hotspot":
                _upsert_hotspot_simple_queue(api, customer, disabled)
                _upsert_paid_hotspot_binding(api, customer, disabled)
                if customer.get("auto_authorize_mac") and not disabled and not _router_customer_access_ready(api, customer):
                    raise RouterOSAPIError("RouterOS did not confirm the paid Hotspot MAC authorization")
            if service_type == "pppoe":
                _upsert_pppoe_simple_queue(api, customer, disabled)
            if service_type in {"hotspot", "pppoe"}:
                _sync_customer_access_expiry(api, customer, service_type, disabled)
            if service_type == "hotspot" and not disabled and (customer.get("duration_seconds") or customer.get("limit_seconds")):
                try:
                    api.command("/ip/hotspot/user/reset-counters", {"numbers": existing[".id"]})
                except Exception:
                    pass
            return existing[".id"]
        item_id = router_path.add(**fields)
        if service_type == "hotspot":
            _upsert_hotspot_simple_queue(api, customer, disabled)
            _upsert_paid_hotspot_binding(api, customer, disabled)
            if customer.get("auto_authorize_mac") and not disabled and not _router_customer_access_ready(api, customer):
                raise RouterOSAPIError("RouterOS did not confirm the paid Hotspot MAC authorization")
        if service_type == "pppoe":
            _upsert_pppoe_simple_queue(api, customer, disabled)
        if service_type in {"hotspot", "pppoe"}:
            _sync_customer_access_expiry(api, customer, service_type, disabled)
        if service_type == "hotspot" and item_id and not disabled and (customer.get("duration_seconds") or customer.get("limit_seconds")):
            try:
                api.command("/ip/hotspot/user/reset-counters", {"numbers": item_id})
            except Exception:
                pass
        return item_id
    finally:
        api.close()


def hotspot_bypass_eligible(customer):
    """True when a payment identifies the Hotspot device to authorize locally.

    A MAC binding is the reliable local RouterOS path for a captive device
    whose browser cannot post to the router's HTTP login endpoint. A client
    IP is useful for a simple-queue speed cap, but must never delay paid
    connectivity: RouterOS can still apply the Hotspot account and binding by
    MAC while the next host update supplies the address.
    """
    mac_address = str((customer or {}).get("router_client_mac") or (customer or {}).get("mac_address") or "").strip().upper()
    return bool(re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", mac_address))


def _router_customer_access_ready(api, customer):
    """Verify the RouterOS objects required for a paid access session."""
    service_type = str((customer or {}).get("service_type") or "hotspot").lower()
    username = str((customer or {}).get("username") or "").strip()
    if not username:
        return False
    path = ("ppp", "secret") if service_type == "pppoe" else ("ip", "hotspot", "user")
    user = next(iter(api.path(*path).select(proplist=(".id", "name", "disabled"), name=username)), None)
    if not user or str(user.get("disabled") or "").lower() in {"yes", "true", "1"}:
        return False
    if service_type != "hotspot" or not (customer or {}).get("auto_authorize_mac"):
        return True
    binding = next(
        iter(
            api.path("ip", "hotspot", "ip-binding").select(
                proplist=(".id", "comment", "disabled"),
                comment=_paid_hotspot_binding_comment(username),
            )
        ),
        None,
    )
    return bool(binding and str(binding.get("disabled") or "").lower() not in {"yes", "true", "1"})


def router_customer_access_ready(tenant, customer):
    """Read-only readiness probe used to avoid trusting stale DB status."""
    if not has_mikrotik_credentials(tenant):
        return None
    api = router_connect(tenant)
    try:
        return _router_customer_access_ready(api, customer)
    finally:
        api.close()


def _upsert_pppoe_simple_queue(api, customer, disabled=False):
    """Remove legacy PPPoE queues; the PPP profile is the sole shaper.

    RouterOS applies ``rate-limit`` from the customer's PPP profile. Applying
    a simple queue at the same rate made each packet traverse two shapers and
    reduced delivered package speeds on constrained routers. Keeping this
    compatibility function lets any normal customer sync remove the older
    duplicate queue and address-list entry.
    """
    username = str((customer or {}).get("username") or "").strip()
    queue_name = f"Expressnet-pppoe-{username}"[:120]
    address_comment = f"billing-saas pppoe bandwidth:{username}"[:250]
    queue_path = api.path("queue", "simple")
    address_list_path = api.path("ip", "firewall", "address-list")

    queue = find_router_item(api, ("queue", "simple"), queue_name)
    if queue and queue.get(".id"):
        queue_path.remove(queue[".id"])
    address_item = find_router_item_by_fields(
        api, ("ip", "firewall", "address-list"), {"comment": address_comment}
    )
    if address_item and address_item.get(".id"):
        address_list_path.remove(address_item[".id"])
    return None


def _upsert_hotspot_simple_queue(api, customer, disabled=False):
    """Shape only an auto-authorized Hotspot MAC-bypass client.

    Standard Hotspot logins are already limited by their user-profile
    ``rate-limit``.  Applying a simple queue to those same sessions makes
    RouterOS classify every packet twice and can make a busy RB951 feel slow.
    A bypass binding skips that native Hotspot profile, so it alone needs the
    per-IP queue below.
    """
    username = str(customer.get("username") or "").strip()
    queue_name = f"Expressnet-hotspot-{username}"[:120]
    bandwidth_comment = f"billing-saas hotspot bandwidth:{username}"[:250]
    queue_path = api.path("queue", "simple")
    if not customer.get("auto_authorize_mac") or disabled:
        existing = find_router_item(api, ("queue", "simple"), queue_name)
        if existing and existing.get(".id"):
            try:
                queue_path.remove(existing[".id"])
            except RouterOSAPIError:
                logger.warning("Could not remove unused Hotspot queue username=%s", username, exc_info=True)
        address_item = find_router_item_by_fields(
            api,
            ("ip", "firewall", "address-list"),
            {"comment": bandwidth_comment},
        )
        if address_item and address_item.get(".id"):
            try:
                api.path("ip", "firewall", "address-list").remove(address_item[".id"])
            except RouterOSAPIError:
                logger.warning("Could not remove unused Hotspot bandwidth address username=%s", username, exc_info=True)
        return None
    raw_address = str(
        customer.get("router_client_ip")
        or customer.get("client_ip")
        or customer.get("ip_address")
        or customer.get("ip")
        or ""
    ).strip()
    try:
        address = ipaddress.ip_address(raw_address)
    except ValueError:
        return None
    if address.version != 4 or address.is_unspecified or address.is_multicast:
        return None
    rate_limit = normalize_rate_limit(customer.get("speed") or customer.get("rate_limit") or "")
    if not rate_limit or not username:
        return None
    path = ("queue", "simple")
    fields = {
        "name": queue_name,
        "target": f"{address}/32",
        "max-limit": rate_limit,
        "disabled": "yes" if disabled else "no",
        "comment": bandwidth_comment,
    }
    existing = find_router_item(api, path, queue_name)
    try:
        # The bypass binding deliberately avoids Hotspot processing. Keep its
        # queue visible to the existing FastTrack-exemption rules so the
        # package cap is enforced without slowing unrelated traffic.
        upsert_router_item(
            api,
            ("ip", "firewall", "address-list"),
            {"list": "Expressnet-bandwidth-clients", "address": str(address)},
            {
                "list": "Expressnet-bandwidth-clients",
                "address": str(address),
                "comment": bandwidth_comment,
            },
        )
        if existing and existing.get(".id"):
            return queue_path.update(**{".id": existing[".id"], **fields})
        return queue_path.add(**fields)
    except Exception as exc:
        # The Hotspot profile rate-limit remains active if a queue cannot be
        # created. Shaping must never prevent a customer from authenticating.
        logger.warning("Could not sync Hotspot simple queue username=%s address=%s: %s", username, address, exc)
        return None


def _paid_hotspot_binding_comment(username):
    return f"billing-saas paid hotspot:{str(username or '').strip()}"


def _access_expiry_scheduler_name(username):
    """Return a short, stable RouterOS scheduler name for a customer."""
    digest = hashlib.sha256(str(username or "").encode("utf-8")).hexdigest()[:20]
    return f"billing-exp-{digest}"


def _parse_access_expiry(value):
    """Parse the database/Firebase expiry representation as an aware UTC time."""
    if isinstance(value, datetime):
        parsed = value
    else:
        raw = str(value or "").strip()
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _sync_customer_access_expiry(api, customer, service_type, disabled=False):
    """Enforce a paid package expiry locally on the router.

    A Hotspot ``limit-uptime`` only counts time actually spent online.  That
    is correct for a voucher, but it is not enough for a paid captive device
    authorized with an IP binding: that binding deliberately skips the login
    profile.  A one-shot router scheduler is therefore the authoritative
    wall-clock expiry.  It continues to work if a worker, webhook, or the
    application server is temporarily unavailable.
    """
    username = str(customer.get("username") or "").strip()
    if not username:
        return None

    scheduler_name = _access_expiry_scheduler_name(username)
    scheduler_path = api.path("system", "scheduler")
    existing = find_router_item(api, ("system", "scheduler"), scheduler_name)
    if existing and existing.get(".id"):
        try:
            scheduler_path.remove(existing[".id"])
        except RouterOSAPIError:
            logger.warning("Could not replace access expiry scheduler username=%s", username, exc_info=True)
            return None

    expires_at = _parse_access_expiry(customer.get("expires_at") or customer.get("expiry_date"))
    if disabled or not expires_at:
        return None

    # RouterOS stores scheduler clock times in its configured local timezone.
    # Provisioning configures Africa/Nairobi; using an explicit EAT offset
    # keeps expiry correct on routers that do not report their clock timezone.
    router_time = expires_at.astimezone(timezone(timedelta(hours=3)))
    if router_time <= datetime.now(timezone(timedelta(hours=3))):
        logger.warning("Refusing to create already-expired access username=%s", username)
        return None

    escaped_username = _rsc_escape(username)
    escaped_scheduler_name = _rsc_escape(scheduler_name)
    expired_restriction = (
        ':do { /ip firewall filter remove [find comment="billing-saas expired portal http"] } on-error={}; '
        ':do { /ip firewall filter remove [find comment="billing-saas expired portal https"] } on-error={}; '
        ':do { /ip firewall filter remove [find comment="billing-saas expired internet block"] } on-error={}; '
        ':do { /ip firewall nat remove [find comment="billing-saas expired dns udp"] } on-error={}; '
        ':do { /ip firewall nat remove [find comment="billing-saas expired dns tcp"] } on-error={}; '
        ':do { /ip firewall nat add chain=dstnat src-address-list=Expressnet-expired protocol=udp dst-port=53 action=redirect to-ports=53 comment="billing-saas expired dns udp" } on-error={}; '
        ':do { /ip firewall nat add chain=dstnat src-address-list=Expressnet-expired protocol=tcp dst-port=53 action=redirect to-ports=53 comment="billing-saas expired dns tcp" } on-error={}; '
        ':do { /ip firewall filter add chain=forward action=accept src-address-list=Expressnet-expired dst-address-list=Expressnet-portal-ips protocol=tcp dst-port=80 place-before=[find comment="billing-saas allow pppoe internet"] comment="billing-saas expired portal http" } on-error={}; '
        ':do { /ip firewall filter add chain=forward action=accept src-address-list=Expressnet-expired dst-address-list=Expressnet-portal-ips protocol=tcp dst-port=443 place-before=[find comment="billing-saas allow pppoe internet"] comment="billing-saas expired portal https" } on-error={}; '
        ':do { /ip firewall filter add chain=forward action=drop src-address-list=Expressnet-expired place-before=[find comment="billing-saas allow pppoe internet"] comment="billing-saas expired internet block" } on-error={}; '
    )
    if service_type == "pppoe":
        on_event = (
            expired_restriction
            + f':do {{ /ppp profile add name="Expressnet-expired" local-address=192.168.88.1 remote-address=Expressnet-pool rate-limit="64k/64k" address-list="Expressnet-expired" comment="billing-saas expired renewal" }} on-error={{}}; '
            f':do {{ /ppp profile set [find name="Expressnet-expired"] rate-limit="64k/64k" address-list="Expressnet-expired" }} on-error={{}}; '
            f':do {{ /ppp secret set [find name="{escaped_username}"] profile="Expressnet-expired" disabled=no }} on-error={{}}; '
            f':do {{ /ppp active remove [find name="{escaped_username}"] }} on-error={{}}; '
            f':do {{ /queue simple disable [find name="Expressnet-pppoe-{escaped_username}"] }} on-error={{}}; '
            f':do {{ /system scheduler remove [find name="{escaped_scheduler_name}"] }} on-error={{}};'
        )
    elif service_type == "static":
        static_ip = _rsc_escape(str(customer.get("ip_address") or "").strip())
        if not static_ip:
            return None
        static_queue = _rsc_escape(f"Expressnet-static-{static_ip}"[:120])
        on_event = (
            expired_restriction
            + f':do {{ /ip firewall address-list add list="Expressnet-expired" address="{static_ip}" comment="billing-saas expired static" }} on-error={{}}; '
            f':do {{ /ip hotspot ip-binding set [find address="{static_ip}"] type=regular disabled=no }} on-error={{}}; '
            f':do {{ /ip hotspot user enable [find name="{escaped_username}"] }} on-error={{}}; '
            f':do {{ /queue simple disable [find name="{static_queue}"] }} on-error={{}}; '
            f':do {{ /ip hotspot active remove [find address="{static_ip}"] }} on-error={{}}; '
            f':do {{ /system scheduler remove [find name="{escaped_scheduler_name}"] }} on-error={{}};'
        )
    else:
        binding_comment = _rsc_escape(_paid_hotspot_binding_comment(username))
        queue_name = _rsc_escape(f"Expressnet-hotspot-{username}"[:120])
        on_event = (
            f':do {{ /ip hotspot user disable [find name="{escaped_username}"] }} on-error={{}}; '
            f':do {{ /ip hotspot ip-binding disable [find comment="{binding_comment}"] }} on-error={{}}; '
            f':do {{ /queue simple disable [find name="{queue_name}"] }} on-error={{}}; '
            f':do {{ /ip hotspot active remove [find user="{escaped_username}"] }} on-error={{}}; '
            f':do {{ /system scheduler remove [find name="{escaped_scheduler_name}"] }} on-error={{}};'
        )
    fields = {
        "name": scheduler_name,
        "start-date": router_time.strftime("%b/%d/%Y").lower(),
        "start-time": router_time.strftime("%H:%M:%S"),
        "interval": "0s",
        "on-event": on_event,
        "comment": f"billing-saas {service_type} expiry:{username}"[:250],
        "disabled": "no",
    }
    try:
        return scheduler_path.add(**fields)
    except RouterOSAPIError:
        logger.warning("Could not create access expiry scheduler username=%s", username, exc_info=True)
        return None


def _upsert_paid_hotspot_binding(api, customer, disabled=False):
    """Authorize the paying captive device immediately, with its simple queue.

    The Hotspot login form is still posted by the captive browser, but Android
    and iOS can close or block that form after a successful STK push.  A
    short-lived, payment-owned MAC binding makes the already-present device
    eligible for internet straight away.  It is disabled together with the
    customer at expiry, while the per-IP simple queue created above continues
    to enforce the bought package speed.
    """
    if not customer.get("auto_authorize_mac"):
        return None
    username = str(customer.get("username") or "").strip()
    mac_address = str(customer.get("router_client_mac") or customer.get("mac_address") or "").strip().upper()
    if not username or not re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", mac_address):
        return None
    # A router-reported client IP permits a simple queue, but absence of that
    # field must not make an already-paid device wait for its browser to post
    # credentials to RouterOS. The user profile is still created above and a
    # later customer sync can attach the per-IP queue when the address is
    # available.
    if not hotspot_bypass_eligible(customer):
        logger.warning("Skipping Hotspot MAC bypass without a valid client MAC username=%s", username)
        return None
    path = ("ip", "hotspot", "ip-binding")
    router_path = api.path(*path)
    comment = _paid_hotspot_binding_comment(username)
    existing = find_router_item_by_fields(api, path, {"comment": comment})
    fields = {
        "mac-address": mac_address,
        "type": "bypassed",
        "disabled": "yes" if disabled else "no",
        "comment": comment,
    }
    if existing and existing.get(".id"):
        result = router_path.update(**{".id": existing[".id"], **fields})
    else:
        result = router_path.add(**fields)

    # Re-evaluate the current captive session after adding the binding.  This
    # is what turns a completed payment into live connectivity without waiting
    # for a browser retry, a Celery worker, or a RADIUS request.
    if not disabled:
        # A saved Hotspot cookie can retain the pre-payment captive state.
        # Clear it alongside the active record so RouterOS uses the new paid
        # binding for this exact device immediately.
        try:
            for cookie in api.path("ip", "hotspot", "cookie").select(
                proplist=(".id", "mac-address"), **{"mac-address": mac_address}
            ):
                if cookie.get(".id"):
                    api.path("ip", "hotspot", "cookie").remove(cookie[".id"])
        except RouterOSAPIError:
            logger.warning("Could not clear paid Hotspot cookie username=%s", username, exc_info=True)
        for active in api.path("ip", "hotspot", "active").select(
            proplist=(".id", "mac-address"), **{"mac-address": mac_address}
        ):
            if active.get(".id"):
                try:
                    api.path("ip", "hotspot", "active").remove(active[".id"])
                except RouterOSAPIError:
                    logger.warning("Could not refresh paid Hotspot session username=%s", username, exc_info=True)
    return result


def set_customer_enabled(tenant, username, service_type="hotspot", enabled=True):
    # The RouterOS API path is primary; UDP CoA is only a public-router fallback.
    tenant_id = tenant.get("id") if isinstance(tenant, dict) else str(tenant.id)
    tenant_radius_enabled = remote_radius_auth_enabled(tenant)

    if tenant_radius_enabled and not enabled:
        tenant_obj = tenant
        try:
            from billing_api.models import Tenant as TenantModel, Customer as CustomerModel

            tenant_obj = TenantModel.objects.get(pk=tenant_id) if isinstance(tenant, dict) else tenant
            # Also update Postgres Customer.status so the RADIUS server
            # rejects future Access-Requests for this user.
            CustomerModel.objects.filter(tenant=tenant_obj, username=username).update(status="inactive")
        except Exception:
            pass
        if not has_mikrotik_credentials(tenant):
            try:
                from network.radius.coa import radius_disconnect_customer

                return radius_disconnect_customer(tenant_obj, username)
            except Exception:
                return None

    if tenant_radius_enabled and enabled:
        try:
            from billing_api.models import Tenant as TenantModel, Customer as CustomerModel
            tenant_obj = TenantModel.objects.get(pk=tenant_id) if isinstance(tenant, dict) else tenant
            CustomerModel.objects.filter(
                tenant=tenant_obj, username=username
            ).update(status="active")
        except Exception:
            pass

    if not has_mikrotik_credentials(tenant):
        return None
    api = router_connect(tenant)
    try:
        if service_type == "tv":
            path = ("ip", "hotspot", "ip-binding")
            existing = find_router_item_by_fields(api, path, {"mac-address": str(username or "").strip().upper()})
            if not existing or not existing.get(".id"):
                return None
            return api.path(*path).update(**{".id": existing[".id"], "disabled": "no" if enabled else "yes"})
        path = ("ppp", "secret") if service_type == "pppoe" else ("ip", "hotspot", "user")
        existing = find_router_item(api, path, username)
        if not existing or not existing.get(".id"):
            return None
        result = api.path(*path).update(**{".id": existing[".id"], "disabled": "no" if enabled else "yes"})

        if service_type == "hotspot":
            # Captive-payment MAC bypass is strictly tied to the customer
            # lifecycle.  Turning a user off must turn off its immediate
            # access binding too, including after package expiry.
            binding_path = api.path("ip", "hotspot", "ip-binding")
            binding = find_router_item_by_fields(
                api,
                ("ip", "hotspot", "ip-binding"),
                {"comment": _paid_hotspot_binding_comment(username)},
            )
            if binding and binding.get(".id"):
                binding_path.update(**{".id": binding[".id"], "disabled": "no" if enabled else "yes"})
        if service_type == "pppoe":
            queue = find_router_item(api, ("queue", "simple"), f"Expressnet-pppoe-{username}"[:120])
            if queue and queue.get(".id"):
                api.path("queue", "simple").update(**{".id": queue[".id"], "disabled": "no" if enabled else "yes"})
        if service_type in {"hotspot", "pppoe"} and not enabled:
            scheduler = find_router_item(api, ("system", "scheduler"), _access_expiry_scheduler_name(username))
            if scheduler and scheduler.get(".id"):
                try:
                    api.path("system", "scheduler").remove(scheduler[".id"])
                except RouterOSAPIError:
                    logger.warning("Could not remove access expiry scheduler username=%s", username, exc_info=True)

        active_path = ("ppp", "active") if service_type == "pppoe" else ("ip", "hotspot", "active")
        match_field = "name" if service_type == "pppoe" else "user"
        active = find_router_item_by_fields(api, active_path, {match_field: username})
        if not enabled:
            if active and active.get(".id"):
                try:
                    api.path(*active_path).remove(active[".id"])
                except Exception:
                    pass
        elif active and active.get(".id") and service_type == "hotspot":
            try:
                api.path(*active_path).remove(active[".id"])
            except Exception:
                pass

        return result
    finally:
        api.close()


def set_customer_expired_access(tenant, customer):
    """Keep renewable PPPoE/static customers connected only to renewal paths.

    This is the direct-API counterpart to the compact agent command. It never
    disables the PPP secret or static Hotspot user, so a later renewal can
    restore service without an operator recreating credentials.
    """
    service_type = str(customer.get("service_type") or "hotspot").lower()
    username = str(customer.get("username") or "").strip()
    if service_type not in {"pppoe", "static"} or not has_mikrotik_credentials(tenant):
        return None
    api = router_connect(tenant)
    try:
        if service_type == "pppoe":
            profile_path = api.path("ppp", "profile")
            profile = find_router_item(api, ("ppp", "profile"), "Expressnet-expired")
            profile_fields = {
                "name": "Expressnet-expired",
                "local-address": "192.168.88.1",
                "remote-address": "Expressnet-pool",
                "rate-limit": "64k/64k",
                "address-list": "Expressnet-expired",
                "comment": "billing-saas expired renewal",
            }
            if profile and profile.get(".id"):
                profile_path.update(**{".id": profile[".id"], **profile_fields})
            else:
                profile_path.add(**profile_fields)
            secret = find_router_item(api, ("ppp", "secret"), username)
            if secret and secret.get(".id"):
                api.path("ppp", "secret").update(**{".id": secret[".id"], "profile": "Expressnet-expired", "disabled": "no"})
            queue = find_router_item(api, ("queue", "simple"), f"Expressnet-pppoe-{username}"[:120])
            if queue and queue.get(".id"):
                api.path("queue", "simple").update(**{".id": queue[".id"], "disabled": "yes"})
            for active in api.path("ppp", "active").select(proplist=(".id", "name"), name=username):
                if active.get(".id"):
                    api.path("ppp", "active").remove(active[".id"])
            return True

        ip_address = str(customer.get("ip_address") or "").strip()
        if not ip_address:
            return None
        address_path = api.path("ip", "firewall", "address-list")
        existing = find_router_item_by_fields(api, ("ip", "firewall", "address-list"), {"list": "Expressnet-expired", "address": ip_address})
        if not existing:
            address_path.add(list="Expressnet-expired", address=ip_address, comment="billing-saas expired static")
        binding = find_router_item_by_fields(api, ("ip", "hotspot", "ip-binding"), {"address": ip_address})
        if binding and binding.get(".id"):
            api.path("ip", "hotspot", "ip-binding").update(**{".id": binding[".id"], "type": "regular", "disabled": "no"})
        queue = find_router_item(api, ("queue", "simple"), f"Expressnet-static-{ip_address}"[:120])
        if queue and queue.get(".id"):
            api.path("queue", "simple").update(**{".id": queue[".id"], "disabled": "yes"})
        for active in api.path("ip", "hotspot", "active").select(proplist=(".id", "address"), address=ip_address):
            if active.get(".id"):
                api.path("ip", "hotspot", "active").remove(active[".id"])
        return True
    finally:
        api.close()


def disconnect_customer_session(tenant, username, service_type="hotspot"):
    """Disconnect through RouterOS API first, then public-UDP CoA if allowed.

    For a CGNAT/Starlink router, store its WireGuard address as
    ``mikrotik_host``. The existing binary API client then removes the active
    PPP or Hotspot session without requiring public UDP.
    """
    if not username:
        return None
    tenant_id = tenant.get("id") if isinstance(tenant, dict) else str(tenant.id)
    tenant_radius_enabled = remote_radius_auth_enabled(tenant)
    result = None
    if has_mikrotik_credentials(tenant):
        try:
            api = router_connect(tenant)
            try:
                active_path = ("ppp", "active") if service_type == "pppoe" else ("ip", "hotspot", "active")
                match_field = "name" if service_type == "pppoe" else "user"
                for active in list(api.path(*active_path).select()):
                    if str(active.get(match_field) or "") != str(username) or not active.get(".id"):
                        continue
                    api.path(*active_path).remove(active[".id"])
                    result = {"success": True, "message": "Active session disconnected via RouterOS API"}
            finally:
                api.close()
        except Exception:
            logger.warning("RouterOS API disconnect failed tenant=%s username=%s", tenant_id, username, exc_info=True)
    if result or not tenant_radius_enabled or service_type not in {"hotspot", "pppoe"}:
        return result
    try:
        from billing_api.models import Tenant as TenantModel
        from network.radius.coa import radius_disconnect_customer

        tenant_obj = TenantModel.objects.get(pk=tenant_id) if isinstance(tenant, dict) else tenant
        return radius_disconnect_customer(tenant_obj, username)
    except Exception:
        logger.warning("CoA fallback failed tenant=%s username=%s", tenant_id, username, exc_info=True)
        return result


def delete_router_customer(tenant, username, service_type="pppoe"):
    if not has_mikrotik_credentials(tenant) or not username:
        return None
    api = router_connect(tenant)
    try:
        if service_type == "tv":
            path = ("ip", "hotspot", "ip-binding")
            existing = find_router_item_by_fields(api, path, {"mac-address": str(username or "").strip().upper()})
            if not existing or not existing.get(".id"):
                return None
            return api.path(*path).remove(existing[".id"])
        path = ("ppp", "secret") if service_type == "pppoe" else ("ip", "hotspot", "user")
        existing = find_router_item(api, path, username)
        result = api.path(*path).remove(existing[".id"]) if existing and existing.get(".id") else None
        if service_type == "hotspot":
            binding_path = api.path("ip", "hotspot", "ip-binding")
            binding = find_router_item_by_fields(
                api,
                ("ip", "hotspot", "ip-binding"),
                {"comment": _paid_hotspot_binding_comment(username)},
            )
            if binding and binding.get(".id"):
                binding_path.remove(binding[".id"])
        if service_type == "pppoe":
            queue = find_router_item(api, ("queue", "simple"), f"Expressnet-pppoe-{username}"[:120])
            if queue and queue.get(".id"):
                api.path("queue", "simple").remove(queue[".id"])
        if service_type in {"hotspot", "pppoe"}:
            scheduler = find_router_item(api, ("system", "scheduler"), _access_expiry_scheduler_name(username))
            if scheduler and scheduler.get(".id"):
                try:
                    api.path("system", "scheduler").remove(scheduler[".id"])
                except RouterOSAPIError:
                    logger.warning("Could not remove access expiry scheduler username=%s", username, exc_info=True)
        return result
    finally:
        api.close()
