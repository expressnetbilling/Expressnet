"""
RADIUS and RadSec server built on pyrad, running inside the Django process.

Handles:
  - Access-Request  (PPPoE / Hotspot auth)
  - Accounting-Request  (Start / Interim-Update / Stop)

Run via:  python manage.py runradius
"""

import logging
import os
import secrets
import socket
import ssl
import struct
import threading
import time
from datetime import timedelta

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.db import close_old_connections
from django.db.models import Q, Sum
import pyrad.packet
from pyrad.server import Server, RemoteHost
from pyrad.dictionary import Dictionary

from billing_api.models import Customer, InternetPackage, RadiusNasClient, RadiusSession, Voucher

logger = logging.getLogger(__name__)

# RADIUS attribute constants used for MikroTik vendor-specific attributes
MIKROTIK_VENDOR_ID = 14988
ATTR_MIKROTIK_RATE_LIMIT = "Mikrotik-Rate-Limit"
ATTR_MIKROTIK_GROUP = "Mikrotik-Group"

# Standard RADIUS attribute names expected from pyrad dictionary
ATTR_USER_NAME = "User-Name"
ATTR_USER_PASSWORD = "User-Password"
ATTR_NAS_IP_ADDRESS = "NAS-IP-Address"
ATTR_NAS_IDENTIFIER = "NAS-Identifier"
ATTR_CALLED_STATION_ID = "Called-Station-Id"
ATTR_ACCT_STATUS_TYPE = "Acct-Status-Type"
ATTR_ACCT_SESSION_ID = "Acct-Session-Id"
ATTR_ACCT_INPUT_OCTETS = "Acct-Input-Octets"
ATTR_ACCT_OUTPUT_OCTETS = "Acct-Output-Octets"
ATTR_ACCT_INPUT_GIGAWORDS = "Acct-Input-Gigawords"
ATTR_ACCT_OUTPUT_GIGAWORDS = "Acct-Output-Gigawords"
ATTR_ACCT_SESSION_TIME = "Acct-Session-Time"
ATTR_FRAMED_IP_ADDRESS = "Framed-IP-Address"
ATTR_SESSION_TIMEOUT = "Session-Timeout"
ATTR_IDLE_TIMEOUT = "Idle-Timeout"
ATTR_TERMINATE_CAUSE = "Acct-Terminate-Cause"
ATTR_SERVICE_TYPE = "Service-Type"
ATTR_MIKROTIK_TOTAL_LIMIT = "Mikrotik-Total-Limit"
ATTR_MIKROTIK_TOTAL_LIMIT_GIGAWORDS = "Mikrotik-Total-Limit-Gigawords"
ATTR_MIKROTIK_RECV_LIMIT = "Mikrotik-Recv-Limit"
ATTR_MIKROTIK_XMIT_LIMIT = "Mikrotik-Xmit-Limit"

ACCT_START = 1
ACCT_INTERIM_UPDATE = 3
ACCT_STOP = 2


def _load_or_create_dictionary():
    """Load the local dictionary so MikroTik VSAs are always available."""
    dict_path = os.path.join(os.path.dirname(__file__), "radius_dictionary.dict")
    if os.path.exists(dict_path):
        try:
            return Dictionary(dict_path)
        except Exception:
            logger.exception("RADIUS: failed to load local dictionary %s", dict_path)
    try:
        return Dictionary("dictionary")
    except Exception:
        logger.warning("RADIUS: falling back to empty dictionary; named attributes may fail")
        return Dictionary()


def _get_radius_host():
    """Return the IP the RADIUS server should bind to."""
    return os.getenv("RADIUS_HOST", "0.0.0.0")


def _get_radius_auth_port():
    """Return the auth port (default 1812)."""
    return int(os.getenv("RADIUS_AUTH_PORT", "1812"))


def _get_radius_acct_port():
    """Return the accounting port (default 1813)."""
    return int(os.getenv("RADIUS_ACCT_PORT", "1813"))


def _packet_nas_candidates(pkt):
    """Return source and NAS-IP-Address candidates for a RADIUS request."""
    candidates = []
    source = str((pkt.source or ("",))[0] or "").strip()
    if source:
        candidates.append(source)
    nas_attr = str(_attr(pkt, ATTR_NAS_IP_ADDRESS, "") or "").strip()
    if nas_attr and nas_attr not in candidates:
        candidates.append(nas_attr)
    return candidates


def _nas_client_for_packet(pkt):
    """Resolve the tenant NAS from a direct UDP or native RadSec request."""
    candidates = _packet_nas_candidates(pkt)
    nas_identifier = str(_attr(pkt, ATTR_NAS_IDENTIFIER, "") or "").strip()
    lookup = Q(nas_ip__in=candidates)
    if nas_identifier:
        lookup |= Q(identifier=nas_identifier)
    return RadiusNasClient.objects.select_related("tenant").filter(lookup).first()


def _attr(pkt, name, default=""):
    value = pkt.GetAttribute(name)
    if isinstance(value, (list, tuple)):
        value = value[0] if value else default
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="ignore")
    return value if value is not None else default


def _reject(server, pkt, reason, **metadata):
    username = metadata.pop("username", _attr(pkt, ATTR_USER_NAME, ""))
    nas_ip = metadata.pop("nas_ip", pkt.source[0] if pkt.source else "")
    logger.info("RADIUS Access-Reject: user=%s nas=%s reason=%s metadata=%s", username, nas_ip, reason, metadata)
    reply = server.CreateReplyPacket(pkt, **{"Reply-Message": str(reason)})
    reply.code = pyrad.packet.AccessReject
    return _send_reply(pkt, reply)


def _send_reply(pkt, reply):
    """Send a RADIUS reply over either UDP or an RFC 6613 TLS stream."""
    wire_packet = reply.ReplyPacket()
    stream_sender = getattr(pkt, "radsec_reply_sender", None)
    if stream_sender:
        stream_sender(wire_packet)
        return
    pkt.fd.sendto(wire_packet, pkt.source)


def _request_id():
    return secrets.token_hex(4)


def _parse_datetime(value):
    if not value:
        return None
    if hasattr(value, "tzinfo"):
        parsed = value
    else:
        parsed = parse_datetime(str(value))
    if parsed and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


def _positive_int(*values):
    for value in values:
        if value in (None, ""):
            continue
        try:
            number = int(float(value))
        except (TypeError, ValueError):
            continue
        if number > 0:
            return number
    return None


def _bytes_from_value(value):
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return int(value) if value > 0 else None
    raw = str(value).strip().lower().replace(" ", "")
    multipliers = {
        "kb": 1000, "k": 1000,
        "mb": 1000 ** 2, "m": 1000 ** 2,
        "gb": 1000 ** 3, "g": 1000 ** 3,
        "tb": 1000 ** 4, "t": 1000 ** 4,
        "kib": 1024, "mib": 1024 ** 2, "gib": 1024 ** 3, "tib": 1024 ** 4,
    }
    for suffix, multiplier in sorted(multipliers.items(), key=lambda item: len(item[0]), reverse=True):
        if raw.endswith(suffix):
            try:
                return int(float(raw[:-len(suffix)]) * multiplier)
            except ValueError:
                return None
    try:
        number = int(float(raw))
        return number if number > 0 else None
    except ValueError:
        return None


def _package_policy(package):
    if not package:
        return {}
    # The native RouterOS service owns rate-limit parsing.  This used to be a
    # relative import before the RADIUS engine was moved into ``network``;
    # keeping it relative makes every paid Access-Request fail at policy load.
    from network.services.provisioning import normalize_rate_limit

    extra = package.extra or {}
    duration_hours = _positive_int(extra.get("duration_hours"), extra.get("duration_value") if extra.get("duration_unit") == "hours" else None)
    session_timeout = _positive_int(extra.get("session_timeout"), extra.get("session_timeout_seconds"), extra.get("limit_seconds"))
    if not session_timeout:
        if duration_hours:
            session_timeout = duration_hours * 3600
        elif package.duration_days:
            session_timeout = int(timedelta(days=package.duration_days).total_seconds())
    return {
        "profile": package.name,
        "rate_limit": normalize_rate_limit(package.speed or "") if package.speed else None,
        "session_timeout": session_timeout,
        "idle_timeout": _positive_int(extra.get("idle_timeout"), extra.get("idle_timeout_seconds"), 300),
        "data_quota": _bytes_from_value(extra.get("data_quota") or extra.get("data_limit") or extra.get("limit_bytes") or extra.get("quota_bytes")),
    }


def _usage_bytes(tenant, username):
    """Return usage without transferring every historical session to Python.

    RADIUS authentication is on the critical path.  The former implementation
    fetched every matching accounting row and summed it in Python, making an
    old customer's login progressively slower as session history accumulated.
    PostgreSQL can perform the aggregate using the session indexes instead.
    """
    totals = RadiusSession.objects.filter(
        tenant=tenant,
        customer__username=username,
    ).aggregate(
        input_total=Sum("input_octets"),
        output_total=Sum("output_octets"),
    )
    return int(totals["input_total"] or 0) + int(totals["output_total"] or 0)


def _customer_usage_bytes(customer):
    return _usage_bytes(customer.tenant, customer.username)


def _voucher_usage_bytes(voucher):
    username = voucher.username or voucher.code
    return _usage_bytes(voucher.tenant, username)


def _find_voucher(tenant, username, password):
    candidates = Voucher.objects.filter(tenant=tenant, service_type__iexact="hotspot")
    return candidates.filter(username__iexact=username).first() or candidates.filter(code__iexact=username).first() or candidates.filter(code__iexact=password).first()


def _password_matches(pkt, plain_password, expected_password):
    if not expected_password:
        return False
    if plain_password:
        return plain_password == expected_password
    try:
        return bool(pkt.VerifyChapPasswd(expected_password))
    except Exception:
        return False


def _validate_voucher(voucher, pkt, password):
    if not voucher:
        return False, "voucher not found", None
    if str(voucher.status or "").lower() != "active":
        return False, f"voucher is {voucher.status or 'inactive'}", None
    expected_passwords = {str(voucher.password or ""), str(voucher.code or "")}
    if not any(_password_matches(pkt, password, expected) for expected in expected_passwords if expected):
        return False, "voucher password mismatch", None
    expires_at = _parse_datetime((voucher.extra or {}).get("expires_at") or (voucher.extra or {}).get("expiry_date"))
    if expires_at and timezone.now() >= expires_at:
        voucher.status = "expired"
        voucher.save(update_fields=["status"])
        return False, "voucher expired", None
    package = None
    if voucher.package_id and str(voucher.package_id).isdigit():
        package = InternetPackage.objects.filter(tenant=voucher.tenant, pk=voucher.package_id).first()
    if not package and voucher.package:
        package = InternetPackage.objects.filter(tenant=voucher.tenant, name=voucher.package).first()
    if package and not package.is_active:
        return False, "voucher package is inactive", None
    policy = _package_policy(package)
    voucher_extra = voucher.extra or {}
    data_quota = _bytes_from_value(voucher_extra.get("data_quota") or voucher_extra.get("data_limit") or voucher_extra.get("limit_bytes"))
    if data_quota:
        policy["data_quota"] = data_quota
    used_bytes = _voucher_usage_bytes(voucher)
    if policy.get("data_quota") and used_bytes >= policy["data_quota"]:
        voucher.status = "used"
        voucher.save(update_fields=["status"])
        return False, "voucher data quota exhausted", None
    policy["data_quota_remaining"] = max(0, int(policy["data_quota"] - used_bytes)) if policy.get("data_quota") else None
    return True, "accepted", policy


def _validate_customer(customer):
    if not customer:
        return False, "customer not found", {}
    if customer.status == "expired" and str(customer.service_type or "").lower() == "pppoe":
        # Renewable PPPoE accounts must be able to establish the restricted
        # profile; Access-Reject would leave them with no path to renewal.
        return True, "expired renewal access", {
            "profile": "Expressnet-expired",
            "rate_limit": "64k/64k",
            "session_timeout": None,
            "idle_timeout": 300,
            "expired_renewal": True,
        }
    if customer.status != "active":
        return False, f"user is {customer.status or 'inactive'}", {}
    expires_at = _parse_datetime(customer.expiry_date)
    if expires_at and timezone.now() >= expires_at:
        customer.status = "expired"
        customer.save(update_fields=["status", "updated_at"])
        return False, "paid access expired", {}
    package = InternetPackage.objects.filter(tenant=customer.tenant, name=customer.package, is_active=True).first()
    if package:
        from network.services.provisioning import package_service_type

        customer_service_type = str(customer.service_type or "").strip().lower()
        package_data = package.as_dict()
        package_type = package_service_type(package_data)
        if customer_service_type in {"hotspot", "pppoe"} and package_type != customer_service_type:
            return False, f"{customer_service_type.upper()} user is assigned a {package_type.upper()} package", {}
    policy = _package_policy(package)
    used_bytes = _customer_usage_bytes(customer)
    if policy.get("data_quota") and used_bytes >= policy["data_quota"]:
        customer.status = "expired"
        customer.save(update_fields=["status", "updated_at"])
        return False, "paid access data quota exhausted", policy
    policy["data_quota_remaining"] = max(0, int(policy["data_quota"] - used_bytes)) if policy.get("data_quota") else None
    policy["used_bytes"] = used_bytes
    return True, "accepted", policy


def _add_mikrotik_limit(reply, attr_name, gigaword_attr_name, value, username):
    if not value or value <= 0:
        return
    try:
        value = int(value)
        low = value % (2 ** 32)
        high = value // (2 ** 32)
        reply.AddAttribute(attr_name, str(low))
        if high and gigaword_attr_name:
            reply.AddAttribute(gigaword_attr_name, str(high))
    except Exception:
        logger.warning("RADIUS: could not add %s=%s for user=%s", attr_name, value, username, exc_info=True)


def _customer_from_voucher(voucher):
    username = voucher.username or voucher.code
    password = voucher.password or voucher.code
    customer, _ = Customer.objects.update_or_create(
        tenant=voucher.tenant,
        username=username,
        defaults={
            "name": f"Voucher {voucher.code}",
            "password": password,
            "radius_secret": password,
            "package": voucher.package or "",
            "service_type": "hotspot",
            "status": "active",
        },
    )
    return customer


class BillingRadiusServer(Server):
    """
    RADIUS server that authenticates MikroTik PPPoE/Hotspot users
    against the Django billing database.
    """

    def HandleAuthPacket(self, pkt):
        """Process an Access-Request from a MikroTik NAS."""
        rid = _request_id()
        nas_ip = pkt.source[0]
        username = str(_attr(pkt, ATTR_USER_NAME, "") or "").strip()
        password = ""
        try:
            encrypted_password = _attr(pkt, ATTR_USER_PASSWORD, "")
            password = pkt.PwDecrypt(encrypted_password) if encrypted_password else ""
        except Exception as exc:
            logger.debug("RADIUS password decrypt skipped: user=%s nas=%s error=%s", username, nas_ip, exc)

        logger.info(
            "RADIUS[%s] Access-Request received user=%s nas_source=%s nas_ip_attr=%s called=%s service=%s framed_ip=%s",
            rid,
            username,
            nas_ip,
            _attr(pkt, ATTR_NAS_IP_ADDRESS, ""),
            _attr(pkt, ATTR_CALLED_STATION_ID, ""),
            _attr(pkt, ATTR_SERVICE_TYPE, ""),
            _attr(pkt, ATTR_FRAMED_IP_ADDRESS, ""),
        )

        if not username:
            return _reject(self, pkt, "missing username", nas_ip=nas_ip, request_id=rid)

        # 1. Look up NAS client to validate shared secret
        try:
            nas_client = _nas_client_for_packet(pkt)
            if not nas_client:
                raise RadiusNasClient.DoesNotExist()
        except RadiusNasClient.DoesNotExist:
            return _reject(self, pkt, "unknown NAS", username=username, nas_ip=nas_ip, request_id=rid)

        tenant = nas_client.tenant
        logger.info("RADIUS[%s] NAS matched tenant=%s nas_client=%s identifier=%s", rid, tenant.id, nas_client.nas_ip, nas_client.identifier)

        customer = Customer.objects.filter(tenant=tenant, username=username).first()
        source = "customer"
        policy = {}
        if customer:
            accepted, reason, policy = _validate_customer(customer)
            if not accepted:
                return _reject(self, pkt, reason, username=username, nas_ip=nas_ip, request_id=rid, source="paid_user", customer_id=customer.id)
            radius_secret = customer.radius_secret or customer.password or ""
            if not radius_secret:
                return _reject(self, pkt, "user has no RADIUS secret", username=username, nas_ip=nas_ip, request_id=rid, customer_id=customer.id)
            if not _password_matches(pkt, password, radius_secret):
                return _reject(self, pkt, "password mismatch", username=username, nas_ip=nas_ip, request_id=rid, customer_id=customer.id)
            source = "paid_user" if customer.last_payment_id else "customer"
        else:
            voucher = _find_voucher(tenant, username, password)
            accepted, reason, policy = _validate_voucher(voucher, pkt, password)
            if not accepted:
                return _reject(self, pkt, reason, username=username, nas_ip=nas_ip, request_id=rid, source="voucher")
            customer = _customer_from_voucher(voucher)
            source = "voucher"

        reply = self.CreateReplyPacket(pkt, **{
            "Service-Type": "Framed-User",
        })

        rate_limit = policy.get("rate_limit")
        profile = policy.get("profile") or customer.package if customer else ""
        session_timeout = policy.get("session_timeout")
        idle_timeout = policy.get("idle_timeout")
        data_quota = policy.get("data_quota_remaining") or policy.get("data_quota")

        if profile:
            try:
                reply.AddAttribute(ATTR_MIKROTIK_GROUP, str(profile))
            except Exception:
                logger.warning("RADIUS[%s] Could not add Mikrotik-Group=%s for user=%s", rid, profile, username, exc_info=True)

        if rate_limit:
            try:
                reply.AddAttribute(ATTR_MIKROTIK_RATE_LIMIT, rate_limit)
            except Exception:
                logger.warning("RADIUS[%s] Could not add Mikrotik-Rate-Limit attribute for user %s", rid, username, exc_info=True)

        if session_timeout and session_timeout > 0:
            reply.AddAttribute(ATTR_SESSION_TIMEOUT, str(session_timeout))
        if idle_timeout and idle_timeout > 0:
            reply.AddAttribute(ATTR_IDLE_TIMEOUT, str(idle_timeout))
        if data_quota and data_quota > 0:
            _add_mikrotik_limit(reply, ATTR_MIKROTIK_TOTAL_LIMIT, ATTR_MIKROTIK_TOTAL_LIMIT_GIGAWORDS, int(data_quota), username)

        logger.info(
            "RADIUS[%s] Access-Accept sent user=%s tenant=%s nas=%s source=%s profile=%s rate_limit=%s session_timeout=%s idle_timeout=%s data_quota=%s used_bytes=%s customer_id=%s note=%s",
            rid,
            username,
            tenant.id,
            nas_ip,
            source,
            profile,
            rate_limit,
            session_timeout,
            idle_timeout,
            data_quota,
            policy.get("used_bytes"),
            customer.id if customer else None,
            "MikroTik keeps DHCP IP and creates Hotspot session after Access-Accept",
        )
        return _send_reply(pkt, reply)

    def HandleAcctPacket(self, pkt):
        """Process an Accounting-Request (Start / Interim-Update / Stop)."""
        nas_ip = pkt.source[0]
        username = str(_attr(pkt, ATTR_USER_NAME, "") or "").strip()
        session_id = str(_attr(pkt, ATTR_ACCT_SESSION_ID, "") or "")
        status_type = _attr(pkt, ATTR_ACCT_STATUS_TYPE, "")

        logger.debug("RADIUS Accounting: user=%s session=%s status=%s nas=%s", username, session_id, status_type, nas_ip)

        if not session_id or not username:
            # Acknowledge but skip processing
            reply = self.CreateReplyPacket(pkt)
            reply.code = pyrad.packet.AccountingResponse
            return _send_reply(pkt, reply)

        # Look up NAS client to find the tenant
        try:
            nas_client = _nas_client_for_packet(pkt)
            if not nas_client:
                raise RadiusNasClient.DoesNotExist()
        except RadiusNasClient.DoesNotExist:
            logger.warning("RADIUS Accounting: unknown NAS source=%s attribute=%s, skipping", nas_ip, _attr(pkt, ATTR_NAS_IP_ADDRESS, ""))
            reply = self.CreateReplyPacket(pkt)
            reply.code = pyrad.packet.AccountingResponse
            return _send_reply(pkt, reply)

        tenant = nas_client.tenant
        recorded_nas_ip = nas_client.nas_ip

        try:
            customer = Customer.objects.get(tenant=tenant, username=username)
        except Customer.DoesNotExist:
            logger.warning("RADIUS Accounting: user %s not found for tenant %s", username, tenant.id)
            reply = self.CreateReplyPacket(pkt)
            reply.code = pyrad.packet.AccountingResponse
            return _send_reply(pkt, reply)

        input_octets = int(_attr(pkt, ATTR_ACCT_INPUT_OCTETS, 0) or 0) + (int(_attr(pkt, ATTR_ACCT_INPUT_GIGAWORDS, 0) or 0) * (2 ** 32))
        output_octets = int(_attr(pkt, ATTR_ACCT_OUTPUT_OCTETS, 0) or 0) + (int(_attr(pkt, ATTR_ACCT_OUTPUT_GIGAWORDS, 0) or 0) * (2 ** 32))
        framed_ip = _attr(pkt, ATTR_FRAMED_IP_ADDRESS, "") or None
        terminate_cause = _attr(pkt, ATTR_TERMINATE_CAUSE, "") or ""
        service_type = customer.service_type or ""

        try:
            status_int = int(status_type) if status_type else 0
        except (ValueError, TypeError):
            status_int = 0

        now = timezone.now()
        session_defaults = {
            "customer": customer,
            "nas_ip": recorded_nas_ip,
            "framed_ip": framed_ip,
            "service_type": service_type,
            "started_at": now,
            "last_interim_at": now,
            "input_octets": input_octets,
            "output_octets": output_octets,
            "terminate_cause": "",
        }

        if status_int == ACCT_START:
            # Create a new session record
            RadiusSession.objects.update_or_create(
                tenant=tenant,
                acct_session_id=session_id,
                defaults={**session_defaults, "stopped_at": None},
            )
            logger.info("RADIUS Accounting Start: user=%s session=%s", username, session_id)

        elif status_int == ACCT_INTERIM_UPDATE:
            # Update existing session with new data usage
            updated = RadiusSession.objects.filter(
                tenant=tenant,
                acct_session_id=session_id,
                stopped_at__isnull=True,
            ).update(
                input_octets=input_octets,
                output_octets=output_octets,
                framed_ip=framed_ip,
                last_interim_at=now,
            )
            # A reboot or packet loss can produce an Interim-Update without
            # the corresponding Start. Preserve that live usage/session.
            if not updated:
                RadiusSession.objects.update_or_create(
                    tenant=tenant,
                    acct_session_id=session_id,
                    defaults={**session_defaults, "stopped_at": None},
                )
            logger.debug("RADIUS Accounting Interim: user=%s session=%s in=%s out=%s", username, session_id, input_octets, output_octets)

        elif status_int == ACCT_STOP:
            # Close the session
            updated = RadiusSession.objects.filter(
                tenant=tenant,
                acct_session_id=session_id,
                stopped_at__isnull=True,
            ).update(
                input_octets=input_octets,
                output_octets=output_octets,
                framed_ip=framed_ip,
                last_interim_at=now,
                stopped_at=now,
                terminate_cause=terminate_cause,
            )
            if not updated:
                RadiusSession.objects.update_or_create(
                    tenant=tenant,
                    acct_session_id=session_id,
                    defaults={**session_defaults, "stopped_at": now, "terminate_cause": terminate_cause},
                )
            logger.info("RADIUS Accounting Stop: user=%s session=%s cause=%s", username, session_id, terminate_cause)

        reply = self.CreateReplyPacket(pkt)
        reply.code = pyrad.packet.AccountingResponse
        return _send_reply(pkt, reply)


def _register_nas_clients(server):
    """Register all NAS clients from the database as allowed RADIUS clients."""
    for nas_client in RadiusNasClient.objects.select_related("tenant").all():
        try:
            server.hosts[nas_client.nas_ip] = RemoteHost(
                nas_client.nas_ip,
                nas_client.shared_secret.encode("utf-8"),
                nas_client.shared_secret.encode("utf-8"),
            )
            logger.info("RADIUS: registered NAS client %s (%s) for tenant %s",
                        nas_client.nas_ip, nas_client.identifier, nas_client.tenant_id)
        except Exception as exc:
            logger.error("RADIUS: failed to register NAS client %s: %s", nas_client.nas_ip, exc)
def _start_nas_refresh_loop(server, interval=30):
    """Background thread that periodically re-reads NAS clients from the DB
    so that newly provisioned routers are recognized without a server restart."""
    def loop():
        while True:
            time.sleep(interval)
            try:
                _register_nas_clients(server)
            except Exception:
                logger.exception("Failed to refresh RADIUS NAS client list")
    threading.Thread(target=loop, daemon=True).start()


def run_radius_server(host=None, auth_port=None, acct_port=None):
    """
    Start the RADIUS server. Blocks forever.
    Intended to be called from the management command or Celery worker.
    """
    host = host or _get_radius_host()
    auth_port = auth_port or _get_radius_auth_port()
    acct_port = acct_port or _get_radius_acct_port()

    # Ensure Django is set up when running standalone
    import django
    django.setup()

    dict_obj = _load_or_create_dictionary()

    server = BillingRadiusServer(
        addresses=[host],
        authport=auth_port,
        acctport=acct_port,
        dict=dict_obj,
    )

    _register_nas_clients(server)
    _start_nas_refresh_loop(server)

    logger.info(
        "RADIUS server starting on %s (auth=%d, acct=%d) with %d NAS clients registered",
        host, auth_port, acct_port, len(server.hosts),
    )

    try:
        server.Run()
    except KeyboardInterrupt:
        logger.info("RADIUS server shutting down")


def _radsec_setting(name, default=""):
    return str(os.getenv(name, default) or default).strip()


def _read_stream_exact(connection, length):
    """Read exactly ``length`` bytes or return ``None`` at clean EOF."""
    chunks = []
    remaining = length
    while remaining:
        chunk = connection.recv(remaining)
        if not chunk:
            if not chunks:
                return None
            raise ConnectionError("RadSec connection closed mid-packet")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _certificate_common_name(certificate):
    for subject_part in certificate.get("subject", ()):
        for key, value in subject_part:
            if key == "commonName" and value:
                return str(value)
    return ""


class NativeRadSecServer:
    """Small mutually-authenticated TLS listener for RADIUS-over-TCP (RFC 6613).

    It intentionally dispatches to ``BillingRadiusServer`` so the existing
    payment, expiry, PPPoE, Hotspot, and accounting policy remains the single
    source of truth. A RadSec record has the normal RADIUS header; its length
    field frames the stream, so no additional proxy protocol is used.
    """

    max_packet_size = 8192

    def __init__(self, host, port, certificate_file, private_key_file, ca_file, shared_secret, *, max_connections=256, idle_timeout=360):
        self.host = host
        self.port = int(port)
        self.certificate_file = certificate_file
        self.private_key_file = private_key_file
        self.ca_file = ca_file
        self.shared_secret = shared_secret.encode("utf-8")
        self.max_connections = max(1, int(max_connections))
        self.idle_timeout = max(30, int(idle_timeout))
        self._connection_slots = threading.BoundedSemaphore(self.max_connections)
        self.radius = BillingRadiusServer(addresses=[], dict=_load_or_create_dictionary())
        _register_nas_clients(self.radius)
        _start_nas_refresh_loop(self.radius)

    def _tls_context(self):
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(self.certificate_file, self.private_key_file)
        context.load_verify_locations(cafile=self.ca_file)
        context.verify_mode = ssl.CERT_REQUIRED
        return context

    @staticmethod
    def _enable_tcp_keepalive(connection):
        """Keep long-lived RadSec connections alive through Railway's proxy."""
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for option_name, value in (("TCP_KEEPIDLE", 60), ("TCP_KEEPINTVL", 30), ("TCP_KEEPCNT", 3)):
            option = getattr(socket, option_name, None)
            if option is not None:
                try:
                    connection.setsockopt(socket.IPPROTO_TCP, option, value)
                except OSError:
                    pass

    @staticmethod
    def _inject_nas_identifier(pkt, common_name):
        # The client certificate is authenticated by TLS. Do not trust a
        # router-supplied NAS-Identifier to select a tenant under RadSec.
        if "NAS-Identifier" in pkt:
            del pkt["NAS-Identifier"]
        pkt["NAS-Identifier"] = common_name

    def _handle_packet(self, connection, peer, common_name, packet_bytes):
        if len(packet_bytes) < 20:
            raise pyrad.packet.PacketError("RADIUS packet is shorter than its header")

        code = packet_bytes[0]
        if code == pyrad.packet.AccessRequest:
            pkt = self.radius.CreateAuthPacket(packet=packet_bytes)
        elif code == pyrad.packet.AccountingRequest:
            pkt = self.radius.CreateAcctPacket(packet=packet_bytes)
        else:
            logger.warning("RadSec: ignoring unsupported packet code=%s client=%s", code, common_name)
            return

        pkt.source = peer
        pkt.fd = connection
        pkt.secret = self.shared_secret
        pkt.radsec_reply_sender = connection.sendall
        self._inject_nas_identifier(pkt, common_name)

        if code == pyrad.packet.AccessRequest:
            self.radius.HandleAuthPacket(pkt)
        else:
            self.radius.HandleAcctPacket(pkt)

    def _serve_connection(self, raw_connection, peer, context):
        close_old_connections()
        try:
            self._enable_tcp_keepalive(raw_connection)
            raw_connection.settimeout(20)
            with context.wrap_socket(raw_connection, server_side=True) as connection:
                connection.settimeout(self.idle_timeout)
                common_name = _certificate_common_name(connection.getpeercert())
                if not common_name.startswith("expressnet-radsec-"):
                    raise ssl.SSLError("unrecognized RadSec client certificate")
                logger.info("RadSec: accepted mutually authenticated client=%s source=%s", common_name, peer[0])

                while True:
                    header = _read_stream_exact(connection, 4)
                    if header is None:
                        return
                    _, _, packet_length = struct.unpack("!BBH", header)
                    if packet_length < 20 or packet_length > self.max_packet_size:
                        raise ValueError(f"invalid RADIUS packet length {packet_length}")
                    remainder = _read_stream_exact(connection, packet_length - 4)
                    if remainder is None:
                        raise ConnectionError("RadSec connection closed mid-packet")
                    self._handle_packet(connection, peer, common_name, header + remainder)
        except (ConnectionError, OSError, ssl.SSLError, ValueError, pyrad.packet.PacketError) as exc:
            logger.info("RadSec: closed connection source=%s reason=%s", peer[0], exc)
        except Exception:
            logger.exception("RadSec: unhandled client error source=%s", peer[0])
        finally:
            close_old_connections()
            try:
                raw_connection.close()
            except OSError:
                pass
            self._connection_slots.release()

    def serve_forever(self):
        context = self._tls_context()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((self.host, self.port))
            listener.listen(self.max_connections)
            logger.info("Native RadSec server listening on %s:%s max_connections=%s idle_timeout=%ss", self.host, self.port, self.max_connections, self.idle_timeout)
            while True:
                connection, peer = listener.accept()
                if not self._connection_slots.acquire(blocking=False):
                    logger.warning("RadSec: rejecting source=%s because the connection limit is reached", peer[0])
                    connection.close()
                    continue
                threading.Thread(
                    target=self._serve_connection,
                    args=(connection, peer, context),
                    daemon=True,
                ).start()


def run_radsec_server(host=None, port=None):
    """Start the application-native RadSec service on a TLS/TCP port."""
    import django

    django.setup()
    host = host or _radsec_setting("RADIUS_RADSEC_BIND_HOST", "0.0.0.0")
    port = port or int(_radsec_setting("RADIUS_RADSEC_LISTEN_PORT", "2083"))
    certificate_file = _radsec_setting("RADIUS_RADSEC_TLS_CERT_FILE")
    private_key_file = _radsec_setting("RADIUS_RADSEC_TLS_KEY_FILE")
    ca_file = _radsec_setting("RADIUS_RADSEC_TLS_CA_FILE")
    missing = [name for name, value in {
        "RADIUS_RADSEC_TLS_CERT_FILE": certificate_file,
        "RADIUS_RADSEC_TLS_KEY_FILE": private_key_file,
        "RADIUS_RADSEC_TLS_CA_FILE": ca_file,
    }.items() if not value or not os.path.isfile(value)]
    if missing:
        raise RuntimeError("RadSec TLS material is unavailable: " + ", ".join(missing))

    shared_secret = _radsec_setting("RADIUS_RADSEC_SECRET", "radsec")
    max_connections = int(_radsec_setting("RADIUS_RADSEC_MAX_CONNECTIONS", "256"))
    idle_timeout = int(_radsec_setting("RADIUS_RADSEC_IDLE_TIMEOUT_SECONDS", "360"))
    NativeRadSecServer(
        host=host,
        port=port,
        certificate_file=certificate_file,
        private_key_file=private_key_file,
        ca_file=ca_file,
        shared_secret=shared_secret,
        max_connections=max_connections,
        idle_timeout=idle_timeout,
    ).serve_forever()
