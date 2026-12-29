import base64
import json
import html
import hashlib
import hmac
import ipaddress
import logging
import os
import re
import secrets
import socket
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from io import StringIO
from pathlib import Path
from urllib.parse import urlencode, urlparse

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from django.conf import settings
from django.core.cache import cache
from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.core.mail import send_mail
from django.core.paginator import Paginator
from django.db import close_old_connections, connection, transaction
from django.db.utils import OperationalError
from django.db.models import Count, Q, Sum
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from rest_framework.decorators import api_view, permission_classes, renderer_classes
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.permissions import AllowAny

from billing_api.auth import admin_required, tenant_required
from billing_api.models import AdminUser, Customer, InternetPackage, Payment, SubscriptionPayment, Tenant, TenantSubscription, Ticket, User, Voucher
from network.realtime import publish_realtime_event
from network.services.provisioning import RouterOSAPIError, radsec_dns_refresh_script, tenant_workspace_url
from billing_api.services import (
    admin_token,
    check_password,
    create_hotspot_profile,
    create_ppp_profile,
    configure_router_port,
    selected_daraja_method,
    selected_collection_provider,
    initiate_daraja_payment,
    tenant_payment_collection_config,
    query_daraja_stk_payment,
    tenant_payout_details,
    make_daraja_callback_token,
    verify_daraja_callback_token,
    make_payment_access_token,
    verify_payment_access_token,
    _build_port_command_script,
    delete_router_customer,
    disconnect_customer_session,
    ensure_rate_limit_fasttrack_exemptions,
    captive_portal_url,
    ensure_hotspot_captive_portal,
    find_child_by_field,
    has_mikrotik_credentials,
    hash_password,
    hotspot_portal_target,
    hotspot_alogin_redirect_html,
    expressnet_hotspot_file_html,
    hotspot_error_redirect_html,
    hotspot_login_redirect_html,
    hotspot_redirect_html,
    routeros_hotspot_file_script,
    routeros_hotspot_fetch_script,
    initiate_daraja_stk,
    iso_now,
    walled_garden_hosts,
    list_children,
    mikrotik_managed_bridge_name,
    normalize_public_url,
    normalize_phone,
    normalize_rate_limit,
    routeros_duration,
    package_service_type,
    PaymentProviderError,
    pppoe_simple_queue_address,
    ref,
    _rsc_escape,
    _get_jwt_secret,
    router_connect,
    router_interface_status,
    router_items,
    send_sms_message,
    send_whatsapp_message,
    set_customer_enabled,
    tenant_subdomain_label,
    tenant_token,
    upsert_customer_access,
    utcnow,
    write_audit_log,
)

logger = logging.getLogger(__name__)

# Bump this whenever the compact RadSec bootstrap changes in a way that must
# be applied to routers which had already acknowledged an earlier version.
# In particular, a Railway TCP proxy port can be rotated independently of a
# router's initial provisioning.  A timestamp alone cannot distinguish that
# old configuration from the current one.
RADSEC_BOOTSTRAP_REVISION = "2026-12-18.1"

# A bridge-only agent assignment leaves a physical customer port able to pass
# ordinary DHCP/NAT traffic.  Bump this whenever the compact Hotspot baseline
# needs to be replayed to routers that already acknowledged such an assignment.
HOTSPOT_AGENT_BASELINE_REVISION = "2026-12-23.1"

from network.services.tr069 import (
    Tr069Error,
    find_device_by_serial,
    public_device,
    queue_task as queue_tr069_task,
    validate_parameter_name,
    writable_parameter_names,
)


def sanitize_router_login_url(value):
    raw = str(value or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        return ""
    if not (address.is_private or address.is_link_local or address.is_loopback):
        return ""
    path = parsed.path or ""
    if path and not path.endswith("/login"):
        return ""
    return raw


DEFAULT_SITE = {
    "brand_name": "Expressnetbilling",
    "headline": "Internet billing built for hotspot businesses",
    "subheadline": "Sell packages, collect M-Pesa payments, and activate MikroTik users automatically.",
    "about": "We help hotspot operators manage customers, packages, payments, and access control from one secure platform.",
    "phone": "+254 701396967/+254 729 281669",
    "email": "expressnet.support@gmail.com",
    "location": "Thika , Kenya",
    "address": "Nairobi, Kenya",
    "cta_label": "Register",
    "cta_url": "/register",
}
MASKED = "••••••••"
SENSITIVE_FIELDS = {"password", "mikrotik_pass", }


def body(request):
    if hasattr(request, "data"):
        if hasattr(request.data, "dict"):
            return request.data.dict()
        return request.data if isinstance(request.data, dict) else dict(request.data)
    if not request.body:
        return {}
    try:
        return json.loads(request.body.decode("utf-8"))
    except json.JSONDecodeError:
        return {}


def ok(data=None, status=200):
    return Response(data if data is not None else {}, status=status)


def err(message, status=400):
    return Response({"error": message}, status=status)


def admin_notification_recipients():
    configured = list(getattr(settings, "ADMIN_NOTIFICATION_EMAILS", []))
    stored_admins = [admin.get("email") for admin in list_children("admins") if admin.get("email")]
    django_admins = list(User.objects.filter(is_staff=True, is_active=True).values_list("email", flat=True))
    return sorted({email for email in [*configured, *stored_admins, *django_admins] if email})


def send_system_email(subject, message, recipients):
    recipients = [email for email in recipients if email]
    if not recipients:
        return 0
    try:
        return send_mail(subject, message, settings.DEFAULT_FROM_EMAIL, recipients, fail_silently=True)
    except Exception:
        return 0


def notify_admins_tenant_signup(tenant_id, tenant):
    default_dashboard_url = f"/{settings.ADMIN_FRONTEND_PATH}/tenants"
    dashboard_url = os.getenv("ADMIN_TENANTS_URL", default_dashboard_url)
    send_system_email(
        "New tenant account pending activation",
        (
            f"A new tenant account is waiting for activation.\n\n"
            f"Business: {tenant.get('business_name')}\n"
            f"Owner: {tenant.get('owner_name')}\n"
            f"Email: {tenant.get('email')}\n"
            f"Phone: {tenant.get('phone')}\n"
            f"Tenant ID: {tenant_id}\n\n"
            f"Review and activate it here: {dashboard_url}"
        ),
        admin_notification_recipients(),
    )


def notify_tenant_activated(tenant):
    send_system_email(
        "Your Billing SaaS account is active",
        (
            f"Hello {tenant.get('owner_name') or tenant.get('business_name')},\n\n"
            f"Your {tenant.get('business_name') or 'Billing SaaS'} account has been activated. "
            "You can now sign in and finish setting up your workspace.\n\n"
            "Login: /login"
        ),
        [tenant.get("email")],
    )


def method(request, *allowed):
    return request.method.upper() in allowed


def parse_page(request):
    try:
        page = max(1, int(request.GET.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = min(200, max(1, int(request.GET.get("page_size", 50))))
    except (TypeError, ValueError):
        page_size = 50
    return page, page_size


def paginate_items(request, items):
    page, page_size = parse_page(request)
    paginator = Paginator(list(items), page_size)
    current = paginator.get_page(page)
    path = request.path
    next_url = f"{path}?page={current.next_page_number()}&page_size={page_size}" if current.has_next() else None
    prev_url = f"{path}?page={current.previous_page_number()}&page_size={page_size}" if current.has_previous() else None
    return {"results": list(current.object_list), "count": paginator.count, "pages": paginator.num_pages, "next": next_url, "previous": prev_url}


def as_collection_response(request, items):
    if request.GET.get("all") == "1" or request.GET.get("format") == "legacy":
        return ok(list(items))
    return ok(paginate_items(request, items))


def parse_date(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def payment_date(payment):
    return parse_date(payment.get("paid_at") or payment.get("initiated_at") or payment.get("created_at"))


def package_duration_delta(package):
    unit = str((package or {}).get("duration_unit") or "").strip().lower()
    if unit in {"month", "months"}:
        try:
            return timedelta(days=31 * float((package or {}).get("duration_value") or (package or {}).get("duration_months") or 1))
        except (TypeError, ValueError):
            return timedelta(days=31)
    hours = (package or {}).get("duration_hours")
    if hours not in {None, ""}:
        try:
            return timedelta(hours=float(hours))
        except (TypeError, ValueError):
            pass
    if unit in {"hour", "hours"}:
        try:
            return timedelta(hours=float((package or {}).get("duration_value") or (package or {}).get("duration_days") or 1))
        except (TypeError, ValueError):
            return timedelta(hours=1)
    try:
        return timedelta(days=int((package or {}).get("duration_days") or 1))
    except (TypeError, ValueError):
        return timedelta(days=1)


def _add_calendar_months(start, months):
    whole_months = max(1, int(months))
    month_index = start.month - 1 + whole_months
    year = start.year + month_index // 12
    month = month_index % 12 + 1
    next_month_index = month if month < 12 else 0
    next_month_year = year if month < 12 else year + 1
    last_day = (datetime(next_month_year, next_month_index + 1, 1) - timedelta(days=1)).day
    return start.replace(year=year, month=month, day=min(start.day, last_day))


def package_expiry_date(start, package):
    unit = str((package or {}).get("duration_unit") or "").strip().lower()
    if unit in {"month", "months"}:
        try:
            return _add_calendar_months(start, float((package or {}).get("duration_value") or (package or {}).get("duration_months") or 1))
        except (TypeError, ValueError):
            return _add_calendar_months(start, 1)
    return start + package_duration_delta(package)


def normalized_package_payload(data, default_service_type="hotspot", include_service_type=True):
    service_type = package_service_type(data or {})
    if service_type not in {"hotspot", "pppoe", "static"}:
        service_type = default_service_type if default_service_type in {"hotspot", "pppoe", "static"} else "hotspot"
    raw_unit = str((data or {}).get("duration_unit") or "").lower()
    if raw_unit.startswith("hour"):
        duration_unit = "hours"
    elif raw_unit.startswith("month"):
        duration_unit = "months"
    else:
        duration_unit = "days"
    if duration_unit == "months":
        duration_value = float((data or {}).get("duration_value") or (data or {}).get("duration_months") or 1)
    elif duration_unit == "hours":
        duration_value = float((data or {}).get("duration_value") or (data or {}).get("duration_hours") or 1)
    else:
        duration_value = float((data or {}).get("duration_value") or (data or {}).get("duration_days") or 1)
    if service_type == "pppoe" and duration_value < 1:
        duration_value = 1
    if duration_unit == "hours":
        duration_days = 1
        duration_hours = duration_value
    elif duration_unit == "months":
        duration_days = int(duration_value * 31)
        duration_hours = duration_days * 24
    else:
        duration_days = int(duration_value)
        duration_hours = duration_value * 24
    payload = {
        "duration_unit": duration_unit,
        "duration_value": duration_value,
        "duration_days": duration_days,
        "duration_hours": duration_hours,
        "duration_months": duration_value if duration_unit == "months" else "",
    }
    if include_service_type:
        payload["service_type"] = service_type
    return payload


def normalized_package_extras(data):
    payload = {}
    kind = str((data or {}).get("package_kind") or (data or {}).get("access_model") or "standard").strip().lower()
    payload["package_kind"] = "bundle" if kind == "bundle" else "standard"
    if payload["package_kind"] == "bundle":
        try:
            payload["data_limit_mb"] = max(0, float((data or {}).get("data_limit_mb") or 0))
        except (TypeError, ValueError):
            payload["data_limit_mb"] = 0
        payload["fup_speed"] = normalize_rate_limit((data or {}).get("fup_speed")) or str((data or {}).get("fup_speed") or "").strip()
    else:
        payload["data_limit_mb"] = ""
        payload["fup_speed"] = ""
    return payload


def package_is_bundle(package):
    return str((package or {}).get("package_kind") or (package or {}).get("access_model") or "").strip().lower() == "bundle"


def package_data_limit_bytes(package):
    try:
        limit_mb = float((package or {}).get("data_limit_mb") or 0)
    except (TypeError, ValueError):
        return 0
    return int(limit_mb * 1024 * 1024) if limit_mb > 0 else 0


def sync_package_profile(tenant, package):
    service_type = package_service_type(package)
    duration_seconds = None if package_is_bundle(package) else int(package_duration_delta(package).total_seconds())
    if service_type == "pppoe":
        return create_ppp_profile(tenant, package.get("name"), package.get("speed"), duration_seconds)
    if service_type == "static":
        return None
    return create_hotspot_profile(tenant, package.get("name"), package.get("speed"), duration_seconds)


def _package_sync_script_for_request(request, package):
    script = _package_profile_script(package)
    if script and package_service_type(package) == "hotspot":
        script = _hotspot_captive_file_script(
            {"id": request.tenant["id"], **request.tenant},
            public_base_url(request).rstrip("/"),
        ) + script
    return script

#u
def package_duration_label(package):
    unit = str((package or {}).get("duration_unit") or "").strip().lower()
    if unit in {"month", "months"}:
        value = float(package.get("duration_value") or 1)
        return f"{value:g} month{'s' if value != 1 else ''}"
    delta = package_duration_delta(package)
    total_seconds = int(delta.total_seconds())
    if total_seconds < 86400:
        hours = max(1, round(total_seconds / 3600))
        return f"{hours} hour{'s' if hours != 1 else ''}"
    days = max(1, round(total_seconds / 86400))
    return f"{days} day{'s' if days != 1 else ''}"


def normalize_mac(value):
    raw = "".join(ch for ch in str(value or "").upper() if ch in "0123456789ABCDEF")
    if len(raw) != 12:
        return ""
    return ":".join(raw[index : index + 2] for index in range(0, 12, 2))


def format_money(value):
    return float(Decimal(str(value or 0)))


def health_payload():
    checks = {}
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        checks["db"] = "ok"
    except Exception as exc:
        checks["db"] = "error"
        checks["dbError"] = f"{exc.__class__.__name__}: {str(exc)[:240]}"
    try:
        import redis
        from django.conf import settings as django_settings
        redis.Redis.from_url(django_settings.REDIS_URL, socket_connect_timeout=0.5, socket_timeout=0.5).ping()
        checks["redis"] = "ok"
    except Exception as exc:
        checks["redis"] = "error"
        checks["redisError"] = f"{exc.__class__.__name__}: {str(exc)[:160]}"
    checks["status"] = "healthy" if checks["db"] == "ok" and checks["redis"] == "ok" else "degraded"
    return checks


def ensure_subscription(tenant, plan="basic"):
    plan_amounts = {"basic": 1500, "pro": 3500, "enterprise": 8000}
    now = timezone.now()
    subscription, _ = TenantSubscription.objects.get_or_create(
        tenant=tenant,
        defaults={
            "plan": plan if plan in plan_amounts else "basic",
            "amount": plan_amounts.get(plan, 1500),
            "started_at": now,
            "expires_at": now + timedelta(days=30),
        },
    )
    return subscription


def subscription_payload(subscription, include_payments=False):
    data = subscription.as_dict()
    if include_payments:
        data["payments"] = [payment.as_dict() for payment in subscription.payments.order_by("-paid_at")]
    return data


def record_subscription_payment(subscription, data, admin_email=""):
    now = timezone.now()
    current_expiry = subscription.expires_at if subscription.expires_at and subscription.expires_at > now else now
    period_start = current_expiry
    period_end = period_start + timedelta(days=subscription.billing_cycle_days)
    payment = SubscriptionPayment.objects.create(
        subscription=subscription,
        amount=Decimal(str(data.get("amount") or subscription.amount or 0)),
        currency=data.get("currency") or subscription.currency,
        method=data.get("method") or "manual",
        reference=data.get("reference") or "",
        notes=data.get("notes") or "",
        period_start=period_start,
        period_end=period_end,
        recorded_by=admin_email or "",
    )
    subscription.last_paid_at = payment.paid_at
    subscription.expires_at = period_end
    subscription.save(update_fields=["last_paid_at", "expires_at", "updated_at"])
    if subscription.tenant.status == "suspended":
        subscription.tenant.status = "active"
        subscription.tenant.save(update_fields=["status", "updated_at"])
    return payment


def react_app(request):
    index = Path(settings.BASE_DIR) / "frontend" / "dist" / "index.html"
    if not index.exists():
        raise Http404("Build the React app first with npm --prefix frontend run build")
    return FileResponse(index.open("rb"), content_type="text/html")


def react_asset(request, asset_path):
    assets_dir = (Path(settings.BASE_DIR) / "frontend" / "dist" / "assets").resolve()
    requested = (assets_dir / asset_path).resolve()
    if assets_dir not in requested.parents or not requested.exists() or not requested.is_file():
        raise Http404("Asset not found")
    content_types = {
        ".css": "text/css",
        ".js": "application/javascript",
        ".map": "application/json",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".ico": "image/x-icon",
        ".woff": "font/woff",
        ".woff2": "font/woff2",
    }
    return FileResponse(requested.open("rb"), content_type=content_types.get(requested.suffix.lower(), "application/octet-stream"))


def public_base_url(request):
    host = request.get_host()
    if "://" in host:
        host = host.split("://", 1)[1]
    forwarded_proto = (request.META.get("HTTP_X_FORWARDED_PROTO") or request.scheme or "https").split(",")[0].strip()
    request_url = normalize_public_url(f"{forwarded_proto}://{host}")

    # In local development the request host identifies the interface the user
    # opened the app through (localhost, LAN IP, or a tunnel). Use it so the
    # router can reach this running instance.
    if settings.DEBUG:
        return request_url

    # Routers and captive clients must use the stable public app host. A tenant
    # subdomain can be routed separately or be unavailable to RouterOS even
    # while the apex application host is healthy.
    configured_public_url = normalize_public_url(
        os.getenv("PUBLIC_APP_URL") or getattr(settings, "PUBLIC_APP_URL", "")
    )
    if configured_public_url and "localhost" not in configured_public_url and "127.0.0.1" not in configured_public_url:
        return configured_public_url

    candidates = [request_url]
    configured = next((item for item in candidates if item), "")
    return normalize_public_url(configured or request_url)


def tenant_theme_payload(tenant):
    return {
        "business_name": tenant.get("business_name") or "",
        "owner_name": tenant.get("owner_name") or "",
        "phone": tenant.get("phone") or "",
        "support_email": tenant.get("support_email") or tenant.get("email") or "",
        "theme_color": tenant.get("theme_color") or "#fa8200",
        "font": tenant.get("font") or "Work Sans",
        "dark_mode": bool(tenant.get("dark_mode")),
        "theme_mode": tenant.get("theme_mode") or ("dark" if tenant.get("dark_mode") else "dark"),
        "business_number": tenant.get("business_number") or "",
        "bank_code": tenant.get("bank_code") or "",
        "bank_name": tenant.get("bank_name") or "",
        "bank_account_number": tenant.get("bank_account_number") or "",
        "payment_methods": tenant.get("payment_methods") if isinstance(tenant.get("payment_methods"), list) else ["bank"],
        "has_daraja_consumer_key": bool(tenant.get("daraja_consumer_key")),
        "has_daraja_consumer_secret": bool(tenant.get("daraja_consumer_secret")),
        "daraja_shortcode": tenant.get("daraja_shortcode") or "",
        "has_daraja_passkey": bool(tenant.get("daraja_passkey")),
        "daraja_till_number": tenant.get("daraja_till_number") or "",
        "daraja_shortcode_type": tenant.get("daraja_shortcode_type") or "CustomerBuyGoodsOnline",
        "daraja_environment": tenant.get("daraja_environment") or "production",
    }



@csrf_exempt
@api_view(["GET"])
def public_packages(request, tenant_id):
    tenant = ref(f"tenants/{tenant_id}").get()
    if not tenant:
        return ok({"message": "Tenant not found"}, 404)
    if tenant.get("status") == "suspended":
        return ok({"message": "Tenant is not accepting payments"}, 403)
    requested_service = str(request.GET.get("service_type") or "").strip().lower()
    packages = _public_packages_for_tenant(tenant_id, requested_service)
    if requested_service in {"hotspot", "pppoe", "static", "tv"} and not packages:
        packages = _public_packages_for_tenant(tenant_id)
    return ok(sorted(packages, key=lambda item: float(item.get("price") or 0)))


@csrf_exempt
@api_view(["GET"])
def public_pppoe_profile(request, tenant_id):
    username = str(request.GET.get("username") or "").strip()
    if not username:
        return ok({"message": "PPPoE username is required"}, 400)
    tenant = ref(f"tenants/{tenant_id}").get()
    customer = next((item for item in list_children(f"tenants/{tenant_id}/customers") if str(item.get("username") or "").lower() == username.lower()), None)
    if not tenant or not customer or str(customer.get("service_type") or "pppoe").lower() != "pppoe":
        return ok({"message": "PPPoE customer profile not found"}, 404)
    usage_bytes = 0
    active_sessions = 0
    try:
        from billing_api.models import RadiusSession as RadiusSessionModel
        from django.db.models import Sum
        sessions = RadiusSessionModel.objects.filter(tenant_id=tenant_id, customer__username__iexact=username)
        usage_bytes = int(sessions.aggregate(total=Sum("input_octets") + Sum("output_octets")).get("total") or 0)
        active_sessions = sessions.filter(stopped_at__isnull=True).count()
    except Exception:
        pass
    return ok({"tenant": {"id": tenant_id, "business_name": tenant.get("business_name"), "logo_url": tenant.get("logo_url") or ""}, "customer": {"name": customer.get("name"), "username": customer.get("username"), "phone": customer.get("phone"), "package": customer.get("package"), "status": customer.get("status"), "expiry_date": customer.get("expiry_date")}, "usage": {"bytes": usage_bytes, "megabytes": round(usage_bytes / 1048576, 2), "active_sessions": active_sessions}})


def _public_package_payload(pkg):
    amount_payable = float(pkg.get("amount_payable") or pkg.get("price") or 0)
    return {
        **{key: pkg.get(key) for key in ["id", "name", "speed", "duration_days", "duration_unit", "duration_value", "duration_hours", "price", "service_type", "package_kind", "data_limit_mb", "fup_speed"]},
        "amount_payable": amount_payable,
        "service_type": package_service_type(pkg),
        "duration_label": package_duration_label(pkg),
    }


def _public_packages_for_tenant(tenant_id, requested_service=""):
    if requested_service == "tv":
        requested_service = "hotspot"
    return [
        _public_package_payload(pkg)
        for pkg in list_children(f"tenants/{tenant_id}/packages")
        if pkg.get("is_active") is not False
        # Static packages are not advertised on the anonymous Wi-Fi portal,
        # but are available from the verified subscriber renewal page.
        and (requested_service == "static" or package_service_type(pkg) != "static")
        and (requested_service not in {"hotspot", "pppoe", "static"} or package_service_type(pkg) == requested_service)
    ]


def _captive_packages(tenant_id):
    hotspot_packages = _public_packages_for_tenant(tenant_id, "hotspot")
    if hotspot_packages:
        return hotspot_packages
    return _public_packages_for_tenant(tenant_id)


def _subscriber_customer(tenant_id, username, phone):
    """Return a PPPoE/static subscriber after username and phone verification."""
    username = str(username or "").strip()
    phone = normalize_phone(phone)
    if not username or not phone:
        return None
    for customer in list_children(f"tenants/{tenant_id}/customers"):
        service_type = str(customer.get("service_type") or "pppoe").strip().lower()
        if (
            service_type in {"pppoe", "static"}
            and str(customer.get("username") or "").strip().lower() == username.lower()
            and normalize_phone(customer.get("phone")) == phone
        ):
            return customer
    return None


def _probe_tenant_id(request):
    requested = str(request.GET.get("tenant_id") or request.GET.get("tenant") or "").strip()
    if requested:
        return requested

    host = request.get_host().split(":", 1)[0].lower()
    for tenant in list_children("tenants"):
        tenant_host = str(tenant.get("captive_portal_host") or tenant.get("portal_host") or "").strip().lower()
        if tenant_host and tenant_host == host:
            return str(tenant.get("id") or "")

    active_tenants = [
        tenant
        for tenant in list_children("tenants")
        if tenant.get("status") not in {"suspended", "pending_setup"}
    ]
    if len(active_tenants) == 1:
        return str(active_tenants[0].get("id") or "")
    return ""


def _html_page(title, body, status=200):
    return HttpResponse(
        f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)}</title>
  <style>
    *{{box-sizing:border-box}}
    html,body{{min-height:100%;background:#02080e}}
    body{{min-height:100dvh;margin:0;font-family:"Inter","Segoe UI",Roboto,Arial,sans-serif;background:radial-gradient(circle at 50% -10%,#152233 0,#06101a 46%,#02080e 100%);background-size:cover;background-position:center;background-repeat:no-repeat;background-attachment:scroll;color:#fff;line-height:1.25;overflow-x:hidden;font-weight:400;letter-spacing:0}}
    header{{position:relative;overflow:hidden;width:min(100% - 24px,760px);margin:8px auto 0;background:linear-gradient(135deg,#ff7800 0%,#ff8a00 48%,#ff7000 100%);color:white;padding:16px 18px 18px;border-radius:8px;text-align:center;box-shadow:0 16px 34px rgba(255,120,0,.20)}}
    header:before{{content:"";position:absolute;left:-6%;right:-6%;bottom:-44px;height:104px;background:radial-gradient(ellipse at 20% 10%,rgba(255,224,120,.20),transparent 55%);transform:rotate(8deg);pointer-events:none}}
    header:after{{content:"";position:absolute;right:-20px;top:16px;width:154px;height:154px;border-radius:50%;background:repeating-radial-gradient(circle at 50% 50%,transparent 0 20px,rgba(255,184,62,.24) 22px 34px,transparent 36px 52px);opacity:.65;pointer-events:none}}
    header h1{{position:relative;margin:4px 0 0;font-size:clamp(23px,6vw,30px);font-weight:700;line-height:.98;overflow-wrap:anywhere;text-transform:uppercase}}
    header .brand-sub{{position:relative;margin:0;color:#fff;font-size:clamp(13px,3.3vw,16px);font-weight:700;letter-spacing:.04em;text-transform:uppercase}}
    main{{width:100%;max-width:760px;margin:0 auto;padding:12px clamp(12px,3vw,16px) 30px}}
    .hero-logo{{position:relative;width:52px;height:38px;margin:0 auto 2px;border-radius:9px;background:rgba(255,255,255,.12);border:1px solid rgba(255,255,255,.32);display:flex;align-items:center;justify-content:center;overflow:hidden;font-size:0;font-weight:600}}
    .hero-logo:before{{content:"";width:24px;height:18px;background:no-repeat center/contain url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 24'%3E%3Cpath d='M4 9a18 18 0 0 1 24 0' fill='none' stroke='white' stroke-width='4' stroke-linecap='round'/%3E%3Cpath d='M9 14a10 10 0 0 1 14 0' fill='none' stroke='white' stroke-width='4' stroke-linecap='round'/%3E%3Cpath d='M14 19a3 3 0 0 1 4 0' fill='none' stroke='white' stroke-width='4' stroke-linecap='round'/%3E%3C/svg%3E")}}
    .hero-logo.has-logo:before{{display:none}}
    .hero-logo img{{width:100%;height:100%;object-fit:cover;display:block}}
    .steps{{display:flex;align-items:center;justify-content:center;gap:9px;margin-top:12px;font-size:16px;font-weight:800}}
    .chev{{opacity:.75}}
    .call{{position:relative;display:inline-flex;align-items:center;gap:7px;margin-top:9px;min-height:27px;border-radius:5px;background:rgba(111,51,0,.76);padding:6px 15px;color:#fff;text-decoration:none;font-size:12px;font-weight:700;letter-spacing:0;box-shadow:0 8px 16px rgba(111,51,0,.24)}}
    .call:before{{content:"";width:13px;height:13px;background:no-repeat center/contain url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='white'%3E%3Cpath d='M6.6 10.8c1.5 3 3.6 5.1 6.6 6.6l2.2-2.2c.3-.3.8-.4 1.2-.3 1.3.4 2.6.6 4 .6.7 0 1.2.5 1.2 1.2v3.5c0 .7-.5 1.2-1.2 1.2C10.5 21.4 2.6 13.5 2.6 3.4c0-.7.5-1.2 1.2-1.2h3.5c.7 0 1.2.5 1.2 1.2 0 1.4.2 2.7.6 4 .1.4 0 .8-.3 1.2l-2.2 2.2z'/%3E%3C/svg%3E")}}
    .card{{background:linear-gradient(120deg,rgba(23,35,48,.96),rgba(12,23,34,.96));border:1px solid rgba(158,177,198,.14);border-radius:8px;padding:12px;margin:8px 0;box-shadow:0 10px 24px rgba(0,0,0,.28);min-width:0}}
    .card strong{{font-size:15px;color:#fff;font-weight:650}}
    .quick{{display:grid;gap:10px}}
    .quick form{{display:grid;grid-template-columns:1fr;gap:8px}}
    .pkg{{display:grid;grid-template-columns:56px minmax(0,1fr) auto;gap:12px;align-items:center;min-height:64px;padding:9px 9px 9px 10px}}
    .pkg > *{{min-width:0}}
    .pkg-icon{{width:41px;height:41px;border-radius:8px;background:linear-gradient(135deg,#ff9300,#ff7800);display:flex;align-items:center;justify-content:center;box-shadow:0 8px 16px rgba(255,120,0,.20)}}
    .pkg-icon:before{{content:"";width:25px;height:20px;background:no-repeat center/contain url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 24'%3E%3Cpath d='M4 9a18 18 0 0 1 24 0' fill='none' stroke='white' stroke-width='4' stroke-linecap='round'/%3E%3Cpath d='M9 14a10 10 0 0 1 14 0' fill='none' stroke='white' stroke-width='4' stroke-linecap='round'/%3E%3Cpath d='M14 19a3 3 0 0 1 4 0' fill='none' stroke='white' stroke-width='4' stroke-linecap='round'/%3E%3C/svg%3E")}}
    .pkg-info{{border-left:1px solid rgba(185,204,224,.25);padding-left:12px}}
    .pkg-actions{{display:flex;flex-direction:column;gap:8px;align-items:stretch;flex-shrink:0}}
    .pkg-title{{font-size:13px;font-weight:700;text-transform:uppercase;line-height:1.08;overflow-wrap:anywhere}}
    .pkg-meta{{margin-top:4px;font-size:12px;color:#b7c7d8;font-weight:400}}
    .pkg-speed{{margin-top:2px;display:flex;align-items:center;gap:6px;color:#c7d8e8;font-size:11px;font-weight:400}}
    .pkg-speed:before{{content:"";width:14px;height:12px;background:no-repeat center/contain url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 18'%3E%3Cpath d='M4 14a8 8 0 1 1 16 0' fill='none' stroke='%239cc9e8' stroke-width='2' stroke-linecap='round'/%3E%3Cpath d='M12 14l4-6' stroke='%239cc9e8' stroke-width='2' stroke-linecap='round'/%3E%3C/svg%3E")}}
    form{{width:100%}}
    input,select,button,.buy-btn,.close-link{{width:100%;min-height:42px;font:inherit;border-radius:7px;border:1px solid rgba(255,255,255,.12);padding:10px 12px;text-decoration:none;display:inline-flex;align-items:center;justify-content:center}}
    input,select{{background:#000;color:#fff;outline:none}}
    input::placeholder{{color:#8b93a1}}
    input:focus{{border-color:var(--portal-accent,#2600d8)}}
    button,.buy-btn{{background:linear-gradient(135deg,#ff9400,#ff7800);color:#fff;border-color:#ff8700;font-weight:700;cursor:pointer;box-shadow:0 8px 18px rgba(255,120,0,.22)}}
    .secondary,.close-link{{background:transparent;border-color:#ff8700;color:#fff;box-shadow:none}}
    .muted{{color:#b7c7d8;font-size:12px}} .price{{font-weight:700;color:#fff}}
    .section-title{{position:relative;display:flex;align-items:center;gap:10px;margin:14px 0 9px;font-size:19px;font-weight:650;color:#fff}}
    .section-title:before{{content:"";width:22px;height:22px;background:no-repeat center/contain url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'%3E%3Cpath d='M12 2l9 5-9 5-9-5 9-5z' fill='%23ff9800'/%3E%3Cpath d='M3 9l9 5 9-5v8l-9 5-9-5V9z' fill='%23f59e0b'/%3E%3Cpath d='M12 14v8' stroke='%230b1220' stroke-opacity='.25'/%3E%3C/svg%3E")}}
    .section-title:after{{content:"";height:1px;background:#ff8700;flex:1;margin-left:18px;max-width:96px}}
    .alert{{background:#2b1806;border:1px solid #9a5b16;color:#fed7aa;border-radius:8px;padding:12px;margin:12px 0}}
    .connect-card{{text-align:center}}
    .spinner{{width:48px;height:48px;margin:0 auto 14px;border:4px solid rgba(255,255,255,.16);border-top-color:var(--portal-accent,#2600d8);border-radius:999px;animation:spin .8s linear infinite}}
    .access-grid{{display:grid;gap:8px;margin-top:14px;text-align:left}}
    .access-row{{display:flex;align-items:center;justify-content:space-between;gap:12px;border:1px solid rgba(255,255,255,.1);border-radius:8px;background:rgba(0,0,0,.22);padding:10px 12px}}
    .access-row span{{color:#cbd5e1;font-size:12px;font-weight:700}}
    .access-row strong{{overflow-wrap:anywhere;text-align:right;font-size:13px}}
    @keyframes spin{{to{{transform:rotate(360deg)}}}}
    .buy-btn{{width:auto;min-width:67px;min-height:28px;padding:7px 11px;border-radius:6px;font-size:12px}}
    .buy-btn:before{{content:"";width:14px;height:14px;margin-right:5px;background:no-repeat center/contain url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='white'%3E%3Cpath d='M7 18c-1.1 0-2 .9-2 2s.9 2 2 2 2-.9 2-2-.9-2-2-2zm10 0c-1.1 0-2 .9-2 2s.9 2 2 2 2-.9 2-2-.9-2-2-2zM7.2 14.8h7.5c.8 0 1.5-.4 1.9-1.1L21 6H6.2L5.6 3H2v2h2l3.1 10.2c.1.4.5.6.9.6z'/%3E%3C/svg%3E")}}
    .pay-modal{{position:fixed;inset:0;display:none;align-items:center;justify-content:center;background:rgba(0,0,0,.72);padding:18px;z-index:20}}
    .pay-modal:target{{display:flex}}
    .pay-box{{width:min(100%,420px);background:#242424;border:1px solid rgba(255,255,255,.14);border-radius:10px;padding:18px;box-shadow:0 24px 60px rgba(0,0,0,.6)}}
    .pay-head{{display:flex;align-items:start;justify-content:space-between;gap:12px;margin-bottom:14px}}
    .pay-head h2{{margin:0;font-size:17px;font-weight:750}}
    .pay-head p{{margin:4px 0 0;color:#cbd5e1;font-size:13px}}
    .close-btn{{width:38px;min-width:38px;min-height:38px;padding:0;background:transparent;border:1px solid rgba(255,255,255,.16);box-shadow:none;font-size:22px;line-height:1;color:#fff;text-decoration:none;display:inline-flex;align-items:center;justify-content:center;border-radius:7px}}
    .modal-actions{{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:12px}}
    @media(min-width:600px){{header{{width:min(100% - 20px,590px);padding-top:14px;padding-bottom:13px}}main{{max-width:590px;padding-top:10px}}.quick form.row{{grid-template-columns:1fr auto}} .quick form.credentials{{grid-template-columns:1fr 1fr auto}} .quick button{{width:auto;min-width:118px}}.pkg{{min-height:58px;padding:8px 9px 8px 12px;grid-template-columns:54px minmax(0,1fr) auto}}.pkg-icon{{width:39px;height:39px}}.pkg-title{{font-size:12px}}.pkg-meta{{font-size:11px}}.pkg-speed{{font-size:10px}}}}
    @media(max-width:520px){{header{{width:calc(100% - 22px);margin-top:2px;border-radius:0 0 14px 14px;padding-top:20px;padding-bottom:12px}}main{{padding-left:18px;padding-right:18px}}.modal-actions{{grid-template-columns:1fr}}}}
  </style>
</head>
<body>{body}</body>
</html>""",
        status=status,
        content_type="text/html",
    )


def _portal_theme_vars(tenant):
    color = str((tenant or {}).get("theme_color") or (tenant or {}).get("dashboard_color") or "#2600d8").strip()
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        color = "#2600d8"
    red = int(color[1:3], 16)
    green = int(color[3:5], 16)
    blue = int(color[5:7], 16)
    luminance = (0.299 * red + 0.587 * green + 0.114 * blue) / 255
    contrast = "#111827" if luminance > 0.62 else "#ffffff"
    return (
        f"--portal-accent:{color};"
        f"--portal-accent-contrast:{contrast};"
        f"--portal-accent-shadow:rgba({red},{green},{blue},.28);"
    )


def _router_is_agent_linked(tenant):
    return bool((tenant or {}).get("mikrotik_last_seen_at") or (tenant or {}).get("mikrotik_router_snapshot") or (tenant or {}).get("mikrotik_provisioning_status") in {"script_downloaded", "completed"})


def _uses_outbound_router_connector(tenant):
    """Whether this router is managed through its NAT-safe HTTPS connector."""
    return str((tenant or {}).get("mikrotik_transport") or "").strip().lower() == "outbound_https_connector"


def _router_connection_status(tenant, live=False):
    if (tenant or {}).get("mikrotik_router_suspended"):
        return "suspended"
    if live:
        return "online"
    last_seen = parse_date((tenant or {}).get("mikrotik_last_seen_at"))
    if last_seen and utcnow() - last_seen <= timedelta(minutes=3):
        return "online"
    return "offline"


def _router_login_form_html(username, password, router_ip="", link_login="", dst="", delay_ms=800):
    router_ip_value = str(router_ip or "").strip()
    safe_router_ip = ""
    if router_ip_value:
        try:
            address = ipaddress.ip_address(router_ip_value)
            if address.is_private or address.is_link_local or address.is_loopback:
                safe_router_ip = router_ip_value
        except ValueError:
            safe_router_ip = ""
    login_action_value = sanitize_router_login_url(link_login) or (f"http://{safe_router_ip}/login" if safe_router_ip else "")
    if not login_action_value:
        return ""
    username_value = html.escape(str(username or ""), quote=True)
    password_value = html.escape(str(password or ""), quote=True)
    action_value = html.escape(login_action_value, quote=True)
    dst_value = html.escape(str(dst or "http://connectivitycheck.gstatic.com/generate_204"), quote=True)
    try:
        delay_ms = max(0, int(delay_ms))
    except (TypeError, ValueError):
        delay_ms = 800
    return (
        f"<form id='login' method='post' action='{action_value}'>"
        f"<input type='hidden' name='username' value='{username_value}'>"
        f"<input type='hidden' name='password' value='{password_value}'>"
        f"<input type='hidden' name='dst' value='{dst_value}'>"
        "</form>"
        f"<script>setTimeout(function(){{document.getElementById('login').submit();}}, {delay_ms});</script>"
        "<noscript><button form='login' type='submit'>Connect now</button></noscript>"
    )


def _router_ip_from_captive_data(data, tenant=None, fallback_payment=None):
    """Return the MikroTik login host, never the client's leased hotspot IP."""
    return str(
        data.get("router_ip")
        or data.get("server-address")
        or (fallback_payment or {}).get("router_ip")
        or (tenant or {}).get("mikrotik_hotspot_address")
        or "192.168.88.1"
    ).strip()


def _is_captive_form_request(request, data=None):
    data = data or {}
    content_type = str(request.META.get("CONTENT_TYPE") or "").lower()
    return (
        request.method.upper() == "POST"
        and (
            "application/x-www-form-urlencoded" in content_type
            or "multipart/form-data" in content_type
            or data.get("link_login")
            or data.get("link-login")
            or data.get("router_ip")
            or data.get("ip")
        )
    )


def _limited_router_status_payload(snapshot, assignments=None, source="provisioning_snapshot", message="Showing the latest configuration reported by the router agent.", tenant=None, live=False):
    payload = {**_empty_router_snapshot(), **(snapshot or {})}
    bridge_ports = payload.get("bridge_ports") or []
    addresses = payload.get("addresses") or []
    bridge_by_interface = {
        str(item.get("interface") or item.get("name") or ""): str(item.get("bridge") or "")
        for item in bridge_ports
    }
    address_by_interface = defaultdict(list)
    for item in addresses:
        if item.get("interface") and item.get("address"):
            address_by_interface[str(item.get("interface"))].append(str(item.get("address")))

    def port_rank(item):
        name = str(item.get("name") or "").lower()
        if name.startswith("ether"):
            return (0, name)
        if name.startswith(("wlan", "wifi")):
            return (1, name)
        return (2, name)

    interfaces = sorted(
        [
            item
            for item in list(payload.get("interfaces") or [])
            if (
                str(item.get("type") or "").lower() in {"ether", "ethernet", "wlan", "wifi", "wireless"}
                or str(item.get("name") or "").lower().startswith(("ether", "wlan", "wifi"))
            )
            and "bridge" not in str(item.get("name") or "").lower()
        ],
        key=port_rank,
    )
    wan_interface = str((tenant or {}).get("mikrotik_wan_interface") or "ether1")
    for item in interfaces:
        name = str(item.get("name") or "")
        item["bridge"] = bridge_by_interface.get(name, item.get("bridge") or "")
        item["addresses"] = address_by_interface.get(name, [])
        item["customer_assignable"] = name != wan_interface and name.lower() != "ether1"
        if not item["customer_assignable"]:
            item["assignment_warning"] = "WAN/uplink port"
    payload["interfaces"] = interfaces
    payload["assignments"] = assignments or {}
    payload["source"] = source
    payload["message"] = message
    payload["live"] = bool(live)
    payload["sampled_at"] = iso_now() if live else (payload.get("sampled_at") or "")
    if tenant is not None:
        payload["connection_status"] = _router_connection_status(tenant, live=live)
        payload["last_seen_at"] = (tenant or {}).get("mikrotik_last_seen_at") or ""
        payload["last_seen_ip"] = (tenant or {}).get("mikrotik_last_seen_ip") or ""
    return payload


def _snapshot_has_physical_interfaces(snapshot):
    """Return whether an agent snapshot can populate the customer-port picker.

    A provisioning callback can report only its managed bridge.  That is a
    valid non-empty snapshot, but it is not an interface inventory: the UI
    correctly filters bridges out and would otherwise show no assignable
    physical ports forever.
    """
    for item in (snapshot or {}).get("interfaces") or []:
        name = str((item or {}).get("name") or "").lower()
        interface_type = str((item or {}).get("type") or "").lower()
        if interface_type in {"ether", "ethernet", "wlan", "wifi", "wireless"} or name.startswith(("ether", "wlan", "wifi")):
            return True
    return False


def _linked_router_from_tenant(tenant):
    snapshot = (tenant or {}).get("mikrotik_router_snapshot") or {}
    device = snapshot.get("device") or {}
    addresses = snapshot.get("addresses") or []
    bridge_name = (tenant or {}).get("mikrotik_bridge_name") or mikrotik_managed_bridge_name(tenant)
    lan_ip = next(
        (
            str(item.get("address") or "").split("/", 1)[0]
            for item in addresses
            if str(item.get("interface") or "") == bridge_name and item.get("address")
        ),
        "",
    )
    wan_interface = (tenant or {}).get("mikrotik_wan_interface") or "ether1"
    wan_ip = next(
        (
            str(item.get("address") or "").split("/", 1)[0]
            for item in addresses
            if str(item.get("interface") or "") == wan_interface and item.get("address")
        ),
        "",
    )
    return {
        "id": "primary",
        "name": (tenant or {}).get("mikrotik_name") or (tenant or {}).get("router_name") or "",
        "board_name": device.get("board_name") or (tenant or {}).get("mikrotik_detected_board") or "MikroTik Router",
        "identity": (tenant or {}).get("mikrotik_detected_identity") or "",
        "version": device.get("version") or (tenant or {}).get("mikrotik_detected_version") or "",
        "status": _router_connection_status(tenant),
        "provisioning_status": (tenant or {}).get("mikrotik_provisioning_status") or "",
        "last_seen_at": (tenant or {}).get("mikrotik_last_seen_at") or "",
        "last_seen_ip": (tenant or {}).get("mikrotik_last_seen_ip") or "",
        "tunnel_ip": (tenant or {}).get("mikrotik_vpn_tunnel_ip") or (tenant or {}).get("mikrotik_host") or "",
        "wan_ip": wan_ip,
        "lan_ip": lan_ip,
        "cpu_load": device.get("cpu_load"),
        "free_memory": device.get("free_memory"),
        "interface_count": len((snapshot or {}).get("interfaces") or []),
    }


def _router_match_key(router):
    identity = str((router or {}).get("identity") or "").strip().lower()
    if identity:
        return ("identity", identity)
    tunnel_ip = str((router or {}).get("tunnel_ip") or "").strip()
    if tunnel_ip:
        return ("tunnel_ip", tunnel_ip)
    last_seen_ip = str((router or {}).get("last_seen_ip") or "").strip()
    if last_seen_ip:
        return ("last_seen_ip", last_seen_ip)
    return None


def _normalize_linked_routers(tenant_data, allow_multiple=False):
    existing = dict((tenant_data or {}).get("linked_routers") or {})
    current = _linked_router_from_tenant(tenant_data)
    if not existing:
        return {"primary": {**current, "id": "primary"}} if _router_is_agent_linked(tenant_data) else {}

    normalized = {}
    seen = set()
    for key, item in existing.items():
        router = {**item, "id": key}
        match_key = _router_match_key(router)
        if match_key and match_key in seen:
            continue
        if match_key:
            seen.add(match_key)
        normalized[key] = router

    if not allow_multiple:
        primary = normalized.get("primary")
        current_key = _router_match_key(current)
        if current_key:
            primary = next((item for item in normalized.values() if _router_match_key(item) == current_key), primary)
        primary = {**(primary or {}), **current, "id": "primary"}
        return {"primary": primary}

    return normalized


def _update_linked_router(tenant_id, tenant_data, allow_new=False, router_id="", **updates):
    router = {**_linked_router_from_tenant(tenant_data), **updates}
    router_id = str(router_id or "").strip()
    existing = _normalize_linked_routers(tenant_data, allow_multiple=allow_new or bool(router_id))
    if router_id:
        existing[router_id] = {**existing.get(router_id, {}), **router, "id": router_id}
        ref(f"tenants/{tenant_id}").update({"linked_routers": existing})
        return existing[router_id]
    identity = str(router.get("identity") or "").strip().lower()
    ip = str(router.get("last_seen_ip") or "").strip()
    key = next((name for name, item in existing.items() if identity and str(item.get("identity") or "").strip().lower() == identity), None)
    key = key or next((name for name, item in existing.items() if ip and item.get("last_seen_ip") == ip), None)
    if not key:
        key = "primary" if (not existing or not allow_new) else f"router-{len(existing) + 1}"
    existing[key] = {**existing.get(key, {}), **router, "id": key}
    ref(f"tenants/{tenant_id}").update({"linked_routers": existing})
    return existing[key]



def _refresh_captive_daraja_payment(tenant_id, tenant, payment_id, payment):
    if not payment_id or not payment:
        return payment
    access_status = str(payment.get("access_status") or "").lower()
    if payment.get("status") == "success" and payment.get("access_username") and access_status not in {"", "pending", "activation_pending", "activation_failed"}:
        return payment
    if payment.get("status") != "success":
        checkout_request_id = payment.get("daraja_checkout_request_id") or payment.get("checkout_request_id")
        if not checkout_request_id:
            return payment
        # The captive browser refreshes every 1.5 seconds. A complete Daraja
        # status query can take longer than that, so querying every refresh
        # fills the browser connection pool and looks like a portal timeout.
        # Provider callbacks remain primary; this is a bounded fallback.
        query_key = f"captive-daraja-query:{tenant_id}:{payment_id}"
        if not cache.add(query_key, True, timeout=5):
            return payment
        try:
            result = query_daraja_stk_payment(
                tenant,
                checkout_request_id,
                payment.get("payment_method"),
                timeout_seconds=3,
            )
        except PaymentProviderError as exc:
            logger.info("Captive Daraja query pending tenant=%s payment=%s detail=%s", tenant_id, payment_id, exc.detail)
            return payment
        except Exception as exc:
            logger.warning("Captive Daraja query failed tenant=%s payment=%s error=%s", tenant_id, payment_id, exc, exc_info=True)
            return payment
        result_code = str(result.get("ResultCode") if result.get("ResultCode") is not None else "")
        if result_code == "0":
            from tenant_portal.api.v1.views import complete_daraja_payment

            receipt = payment.get("daraja_receipt_number") or payment.get("payment_code") or checkout_request_id
            complete_daraja_payment(
                tenant_id,
                payment_id,
                {},
                payment.get("amount") or payment.get("amount_payable"),
                receipt,
                iso_now(),
                payment.get("phone"),
            )
        elif result_code:
            ref(f"tenants/{tenant_id}/payments/{payment_id}").update({
                "status": "failed",
                "failed_at": iso_now(),
                "callback_result_code": result_code,
                "callback_result_desc": result.get("ResultDesc") or "M-Pesa payment was not successful",
            })
    refreshed = ref(f"tenants/{tenant_id}/payments/{payment_id}").get() or payment
    refreshed_access_status = str(refreshed.get("access_status") or "").lower()
    if refreshed.get("status") == "success" and (
        not refreshed.get("access_username")
        or refreshed_access_status in {"", "pending", "activation_pending", "activation_failed", "activation_processing"}
    ):
        from tenant_portal.api.v1.views import _activate_paid_access_from_portal

        try:
            _activate_paid_access_from_portal(tenant_id, payment_id)
        except Exception as exc:
            logger.warning("Captive paid access activation failed tenant=%s payment=%s error=%s", tenant_id, payment_id, exc, exc_info=True)
            ref(f"tenants/{tenant_id}/payments/{payment_id}").update({
                "access_status": "activation_failed",
                "access_error": str(exc),
                "updated_at": iso_now(),
            })
        refreshed = ref(f"tenants/{tenant_id}/payments/{payment_id}").get() or refreshed
    return refreshed


def _refresh_captive_paystack_payment(tenant_id, tenant, payment_id, payment):
    if not payment_id or not payment:
        return payment
    from tenant_portal.api.v1.views import _activate_paid_access_from_portal, complete_paystack_payment
    from tenant_portal.payments.providers import verify_paystack_transaction

    if payment.get("status") != "success":
        reference = payment.get("paystack_reference")
        if not reference:
            return payment
        try:
            transaction_data = verify_paystack_transaction(reference)
            if transaction_data.get("status") == "success":
                complete_paystack_payment(tenant_id, payment_id, transaction_data)
        except PaymentProviderError as exc:
            logger.info("Captive Paystack verification pending tenant=%s payment=%s detail=%s", tenant_id, payment_id, exc.detail)
        except Exception as exc:
            logger.warning("Captive Paystack verification failed tenant=%s payment=%s error=%s", tenant_id, payment_id, exc, exc_info=True)

    refreshed = ref(f"tenants/{tenant_id}/payments/{payment_id}").get() or payment
    access_status = str(refreshed.get("access_status") or "").lower()
    if refreshed.get("status") == "success" and (
        not refreshed.get("access_username")
        or access_status in {"", "pending", "activation_pending", "activation_failed", "activation_processing"}
    ):
        try:
            _activate_paid_access_from_portal(tenant_id, payment_id)
        except Exception as exc:
            logger.warning("Captive Paystack access activation failed tenant=%s payment=%s error=%s", tenant_id, payment_id, exc, exc_info=True)
            ref(f"tenants/{tenant_id}/payments/{payment_id}").update({"access_status": "activation_failed", "access_error": str(exc), "updated_at": iso_now()})
        refreshed = ref(f"tenants/{tenant_id}/payments/{payment_id}").get() or refreshed
    return refreshed


def _active_captive_payment_for_device(tenant_id, router_mac):
    """Find a still-valid paid Hotspot session for the trapped device.

    A MikroTik reconnect opens ``login.html`` without the previous browser
    query string.  The payment ID is therefore absent even though payment and
    access are valid.  The router supplies the device MAC again, so use that
    router-scoped value to resume only that device's latest paid session.
    """
    router_mac = normalize_mac(router_mac)
    if not router_mac:
        return None
    candidates = Payment.objects.filter(
        tenant_id=tenant_id,
        status__iexact="success",
        service_type__iexact="hotspot",
    ).order_by("-id")[:50]
    for record in candidates:
        payment = record.as_dict()
        if str(payment.get("access_status") or "").lower() != "active":
            continue
        if not payment.get("access_username") or not payment.get("access_password"):
            continue
        payment_mac = normalize_mac(
            payment.get("router_client_mac")
            or payment.get("router_mac")
            or payment.get("access_mac_address")
            or payment.get("mac_address")
        )
        if payment_mac != router_mac:
            continue
        expiry = parse_date(payment.get("access_expires_at"))
        if not expiry:
            continue
        if timezone.is_naive(expiry):
            expiry = timezone.make_aware(expiry, dt_timezone.utc)
        if expiry <= utcnow():
            continue
        return str(record.pk)
    return None


@csrf_exempt
@api_view(["GET"])
def captive_portal_page(request, tenant_id):
    tenant = ref(f"tenants/{tenant_id}").get()
    if not tenant:
        return _html_page("Portal unavailable", "<main><div class='alert'>Tenant not found.</div></main>", 404)
    if tenant.get("status") == "suspended":
        return _html_page("Portal unavailable", "<main><div class='alert'>This provider is not accepting payments.</div></main>", 403)

    # A static subscriber whose bypass was removed at expiry now passes
    # through the managed Hotspot. Send that captive request straight to the
    # renewal flow; the registered phone is still required before any account
    # or payment detail is shown.
    client_ip = str(request.GET.get("ip") or "").strip()
    if client_ip and str(tenant_id).isdigit():
        expired_static = Customer.objects.filter(
            tenant_id=tenant_id,
            service_type="static",
            status="expired",
            ip_address=client_ip,
        ).only("username").first()
        if expired_static and expired_static.username:
            query = urlencode({"username": expired_static.username})
            return redirect(f"/api/subscriber/{tenant_id}?{query}")

    payment_id = request.GET.get("payment_id") or request.GET.get("paymentId")
    if not payment_id:
        # A reconnect returns to the router's plain captive URL and drops the
        # old payment query. Recover the active session by the MAC received
        # from RouterOS so a paid customer is not shown package choices or
        # left loading indefinitely.
        payment_id = _active_captive_payment_for_device(
            tenant_id,
            request.GET.get("mac") or request.GET.get("router_mac"),
        )
    payment_notice = ""
    if payment_id:
        if payment_id:
            payment = ref(f"tenants/{tenant_id}/payments/{payment_id}").get()
        payment = _refresh_captive_daraja_payment(tenant_id, {"id": tenant_id, **tenant}, payment_id, payment)
        if payment and payment.get("status") == "success":
            router_ip = _router_ip_from_captive_data(request.GET, tenant, payment)
            link_login = sanitize_router_login_url(payment.get("link_login") or request.GET.get("link_login") or request.GET.get("link-login") or "")
            dst = payment.get("dst") or request.GET.get("dst") or request.GET.get("link-orig") or "http://connectivitycheck.gstatic.com/generate_204"
            username = payment.get("access_username") or payment.get("username") or ""
            password = payment.get("access_password") or ""
            expires_at = payment.get("access_expires_at") or payment.get("expiry_date") or ""
            access_status = str(payment.get("access_status") or "").lower()
            # The paid device's MAC is locally authorized by the command the
            # connector has acknowledged. Avoid posting credentials to the
            # router's optional HTTP service: many secure RouterOS installs
            # disable it, which previously produced "connection refused"
            # after a successful payment.
            paid_mac = normalize_mac(
                payment.get("router_client_mac")
                or payment.get("router_mac")
                or payment.get("access_mac_address")
                or payment.get("mac_address")
            )
            requesting_mac = normalize_mac(request.GET.get("mac") or request.GET.get("router_mac"))
            local_mac_authorized = bool(payment.get("auto_authorize_mac") and paid_mac and paid_mac == requesting_mac)
            login_action = "" if local_mac_authorized else (link_login or (f"http://{router_ip}/login" if router_ip else ""))
            if not username or not password or access_status != "active":
                retry_query = dict(request.GET.items())
                retry_url = f"/api/captive/{html.escape(str(tenant_id))}?{urlencode(retry_query)}" if retry_query else f"/api/captive/{html.escape(str(tenant_id))}"
                access_error = payment.get("access_error")
                detail = f"<p class='muted'>{html.escape(str(access_error))}</p>" if access_error else "<p class='muted'>Preparing your internet access now.</p>"
                payment_notice = f"""
                  <div class="card connect-card">
                    <div class="spinner" aria-hidden="true"></div>
                    <strong>Payment successful.</strong>
                    {detail}
                  </div>
                  <script>setTimeout(function(){{window.location.href='{retry_url}';}}, 1500);</script>
                """
            else:
                payment_notice = _paid_access_html(
                    "Payment successful. Internet access is ready.",
                    {
                        "package_name": payment.get("package_name"),
                        "username": username,
                        "password": password,
                        "expires_at": expires_at,
                        "dst": dst,
                    },
                    login_action,
                    auto_submit=True,
                ).replace("<main>", "").replace("</main>", "")
        else:
            retry_query = dict(request.GET.items())
            retry_url = f"/api/captive/{html.escape(str(tenant_id))}?{urlencode(retry_query)}" if retry_query else f"/api/captive/{html.escape(str(tenant_id))}"
            provider_label = "M-Pesa"
            payment_notice = f"""
              <div class="card connect-card">
                <div class="spinner" aria-hidden="true"></div>
                <strong>Waiting for {provider_label} confirmation.</strong>
                <p class="muted">If you have paid, keep this page open. We will show your username, password, and expiry time once confirmation arrives.</p>
              </div>
              <script>setTimeout(function(){{window.location.replace('{retry_url}');}}, 1500);</script>
            """

    packages = sorted(_captive_packages(tenant_id), key=lambda item: float(item.get("price") or 0))
    router_ip_context = request.GET.get("router_ip") or request.GET.get("server-address") or ""
    hidden_js = json.dumps([
        {"name": key, "value": str(value)}
        for key, value in [
            ("ip", request.GET.get("ip")),
            ("mac", request.GET.get("mac")),
            ("router_ip", router_ip_context),
            ("link_login", request.GET.get("link_login") or request.GET.get("link-login")),
            ("dst", request.GET.get("dst") or request.GET.get("link-orig")),
        ]
        if value
    ]).replace("</", "<\\/")
    hidden = "".join(
        f"<input type='hidden' name='{html.escape(key)}' value='{html.escape(str(value), quote=True)}'>"
        for key, value in [
            ("ip", request.GET.get("ip")),
            ("mac", request.GET.get("mac")),
            ("router_ip", router_ip_context),
            ("link_login", request.GET.get("link_login") or request.GET.get("link-login")),
            ("dst", request.GET.get("dst") or request.GET.get("link-orig")),
            ("error", request.GET.get("error")),
        ]
        if value
    )
    configured_methods = tenant.get("payment_methods") if isinstance(tenant.get("payment_methods"), list) else []
    payment_methods = []
    for configured_method in configured_methods:
        method = str(configured_method or "").strip().lower()
        method = {"paybill": "daraja_paybill", "mpesa_paybill": "daraja_paybill", "buygoods": "daraja_buygoods", "buy_goods": "daraja_buygoods", "mpesa_buygoods": "daraja_buygoods"}.get(method, method)
        # Captive access must use an STK push so the payment provider can
        # confirm it and activate the connected device automatically. Direct
        # till/phone collection cannot do that safely.
        if method in {"daraja_paybill", "daraja_buygoods"} and method not in payment_methods:
            payment_methods.append(method)
    if not payment_methods:
        payment_methods = [selected_daraja_method(tenant)]
    selected_payment_method = payment_methods[0]
    payment_labels = {
        "daraja_paybill": "M-Pesa prompt (Paybill)",
        "daraja_buygoods": "M-Pesa prompt (Buy Goods)",
    }
    if len(payment_methods) == 1:
        payment_method_control = f"<input type='hidden' name='payment_method' value='{html.escape(selected_payment_method)}'>"
    else:
        options = "".join(
            f"<option value='{html.escape(method)}'>{html.escape(payment_labels[method])}</option>"
            for method in payment_methods
        )
        payment_method_control = f"<select name='payment_method' required aria-label='Payment method'>{options}</select>"
    tv_packages = [pkg for pkg in packages if pkg.get("service_type") == "hotspot"]
    if packages:
        package_html_v2 = "".join(
            f"""
            <div class="card pkg">
              <div class="pkg-icon" aria-hidden="true"></div>
              <div class="pkg-info">
                <div class="pkg-title">{html.escape(str(pkg.get('name') or 'Package'))}</div>
                <div class="pkg-meta"><span class="price">Ksh {html.escape(str(pkg.get('amount_payable') or pkg.get('price') or 0))}</span> for {html.escape(str(pkg.get('duration_label') or ''))}</div>
                {f"<div class='pkg-speed'>{html.escape(str(pkg.get('speed') or ''))}</div>" if pkg.get('speed') else ""}
              </div>
              <div class="pkg-actions">
                <a class="buy-btn" href="#pay-{html.escape(str(pkg.get('id')), quote=True)}">Buy</a>
              </div>
            </div>"""
            for pkg in packages
        )
        payment_modals_v2 = "".join(
            f"""
            <div id="pay-{html.escape(str(pkg.get('id')), quote=True)}" class="pay-modal" aria-hidden="true">
              <form class="pay-box" method="post" action="/api/captive/{html.escape(str(tenant_id))}/pay">
                <div class="pay-head">
                  <div>
                    <h2>{html.escape(str(pkg.get('name') or 'Buy package'))}</h2>
                    <p>Choose how you want to pay, then enter your M-Pesa phone number.</p>
                  </div>
                  <a class="close-btn" href="#" aria-label="Close">x</a>
                </div>
                <input type="hidden" name="package_id" value="{html.escape(str(pkg.get('id')))}">
                <input type="hidden" name="service_type" value="{html.escape(str(pkg.get('service_type') or 'hotspot'))}">
                {payment_method_control}
                {hidden}
                {('<input name="username" required placeholder="PPPoE username">' if pkg.get('service_type') == 'pppoe' else '')}
                <input name="phone" inputmode="tel" required placeholder="M-Pesa/phone number" autocomplete="tel">
                <div class="modal-actions">
                  <a class="secondary close-link" href="#">Cancel</a>
                  <button type="submit">Buy</button>
                </div>
              </form>
            </div>"""
            for pkg in packages
        )
        if tv_packages:
            tv_options = "".join(
                f"<option value='{html.escape(str(pkg.get('id')), quote=True)}'>{html.escape(str(pkg.get('name') or 'Package'))} - Ksh {html.escape(str(pkg.get('amount_payable') or pkg.get('price') or 0))}</option>"
                for pkg in tv_packages
            )
            tv_purchase_html_v2 = f"""
              <div class="card quick">
                <strong>Buy internet for TV</strong>
                <p class="muted">Select a package, then enter the TV MAC address and your M-Pesa phone number.</p>
                <form method="post" action="/api/captive/{html.escape(str(tenant_id))}/pay">
                  <input type="hidden" name="service_type" value="tv">
                  {payment_method_control}
                  {hidden}
                  <select name="package_id" required aria-label="TV package">
                    <option value="">Select a package</option>
                    {tv_options}
                  </select>
                  <input name="mac_address" required placeholder="TV MAC address e.g. AA:BB:CC:DD:EE:FF" autocomplete="off">
                  <input name="phone" inputmode="tel" required placeholder="M-Pesa/phone number" autocomplete="tel">
                  <button type="submit">Buy for TV</button>
                </form>
              </div>
            """
        else:
            tv_purchase_html_v2 = ""
    else:
        total_packages = len(list_children(f"tenants/{tenant_id}/packages"))
        package_html_v2 = (
            "<div class='alert'>Packages exist, but none are active. Please contact the provider.</div>"
            if total_packages
            else "<div class='alert'>No packages are configured yet. Please contact the provider.</div>"
        )
        payment_modals_v2 = ""
        tv_purchase_html_v2 = ""

    link_login_v2 = str(request.GET.get("link_login") or request.GET.get("link-login") or "").strip()
    voucher_autocomplete = ' autocomplete="one-time-code"' if link_login_v2 else ""
    voucher_html_v2 = f"""
      <div class="card quick">
        <strong>Quick access</strong>
        <p class="muted">Use a voucher, M-Pesa code, or your username and password.</p>
        <form class="row" method="post" action="/api/public/{html.escape(str(tenant_id))}/voucher-login">
          {hidden}
          <input name="code" required placeholder="Voucher code"{voucher_autocomplete}>
          <button type="submit">Login</button>
        </form>
        <form class="row" method="post" action="/api/public/{html.escape(str(tenant_id))}/redeem">
          {hidden}
          <input name="phone" required inputmode="tel" placeholder="Phone number used to pay">
          <input name="receipt_code" required placeholder="M-Pesa code"{voucher_autocomplete}>
          <button class="secondary" type="submit">Connect</button>
        </form>
        <form class="credentials" method="post" action="/api/public/{html.escape(str(tenant_id))}/voucher-login">
          {hidden}
          <input name="username" required placeholder="Username">
          <input name="password" required type="password" placeholder="Password">
          <button class="secondary" type="submit">Sign in</button>
        </form>
      </div>
    """    
    logo_url = html.escape(str(tenant.get("logo_url") or ""), quote=True)
    phone_value = html.escape(str(tenant.get("phone") or tenant.get("support_phone") or "0797443584"), quote=True)
    logo_html = f"<img src='{logo_url}' alt=''>" if logo_url else ""
    hero_logo_class = "hero-logo has-logo" if logo_url else "hero-logo"
    brand_name = html.escape(str(tenant.get('business_name') or 'CITYNET'))
    theme_vars = html.escape(_portal_theme_vars(tenant), quote=True)
    body_html_v3 = f"""
      <div style="{theme_vars}">
      <header>
        <div class="{hero_logo_class}">{logo_html}</div>
        <h1>WiFi</h1>
        <p class="brand-sub">{brand_name}</p>
        <a class="call" href="tel:{phone_value}">Call {phone_value}</a>
      </header>
      <main>
        {payment_notice}
        <div class="section-title">Unlimited packages</div>
        {package_html_v2}
        {tv_purchase_html_v2}
        {voucher_html_v2}
        {payment_modals_v2}
      </main>
      </div>
    """
    response = _html_page(f"{tenant.get('business_name') or 'Hotspot'} packages", body_html_v3)
    response["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response["Pragma"] = "no-cache"
    return response

    body_html_v2 = f"""
      <div style="{theme_vars}">
      <header>
        <div class="hero-logo">{logo_html}</div>
        <h1>{html.escape(str(tenant.get('business_name') or 'Internet packages'))}</h1>
        <div class="steps"><span>Select</span><span class="chev">›</span><span>Pay</span><span class="chev">›</span><span>Connect</span></div>
        <a class="call" href="tel:{phone_value}">☎ {phone_value}</a>
      </header>
      <main>
        {payment_notice}
        <div class="section-title">Unlimited packages</div>
        {package_html_v2}
        {voucher_html_v2}
        <div id="pay-modal" class="pay-modal" aria-hidden="true">
          <form id="pay-form" class="pay-box" method="post" action="/api/captive/{html.escape(str(tenant_id))}/pay">
            <div class="pay-head">
              <div>
                <h2 id="pay-title">Buy package</h2>
                <p>Enter your M-Pesa phone number.</p>
              </div>
              <button class="close-btn" type="button" id="pay-close" aria-label="Close">×</button>
            </div>
            <input type="hidden" name="package_id" id="pay-package-id">
            <input type="hidden" name="service_type" id="pay-service-type" value="hotspot">
            <input type="hidden" name="payment_method" value="{html.escape(selected_payment_method)}">
            <span id="pay-hidden-fields"></span>
            <input name="phone" inputmode="tel" required placeholder="M-Pesa/phone number" autocomplete="tel">
            <div class="modal-actions">
              <button class="secondary" type="button" id="pay-cancel">Cancel</button>
              <button type="submit">Buy</button>
            </div>
          </form>
        </div>
        <script>
          (function() {{
            var modal = document.getElementById('pay-modal');
            var form = document.getElementById('pay-form');
            var title = document.getElementById('pay-title');
            var packageId = document.getElementById('pay-package-id');
            var serviceType = document.getElementById('pay-service-type');
            var hiddenFields = document.getElementById('pay-hidden-fields');
            var hiddenHtml = {hidden_js};
            function close() {{
              modal.className = 'pay-modal';
              modal.setAttribute('aria-hidden', 'true');
            }}
            function open(button) {{
              packageId.value = button.getAttribute('data-package-id') || '';
              serviceType.value = button.getAttribute('data-service-type') || 'hotspot';
              title.textContent = button.getAttribute('data-package-name') || 'Buy package';
              hiddenFields.innerHTML = hiddenHtml;
              modal.className = 'pay-modal open';
              modal.setAttribute('aria-hidden', 'false');
              setTimeout(function() {{
                var phone = form.querySelector('input[name="phone"]');
                if (phone) phone.focus();
              }}, 40);
            }}
            var buttons = document.querySelectorAll('.buy-btn');
            for (var i = 0; i < buttons.length; i++) {{
              buttons[i].onclick = function() {{ open(this); }};
            }}
            document.getElementById('pay-close').onclick = close;
            document.getElementById('pay-cancel').onclick = close;
            modal.onclick = function(event) {{ if (event.target === modal) close(); }};
          }})();
        </script>
      </main>
      </div>
    """
    response = _html_page(f"{tenant.get('business_name') or 'Hotspot'} packages", body_html_v2)
    response["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response["Pragma"] = "no-cache"
    return response

    if packages:
        selected_payment_method = selected_daraja_method(tenant)
        package_html = "".join(
            f"""
            <form class="card pkg" method="post" action="/api/captive/{html.escape(str(tenant_id))}/pay">
              <input type="hidden" name="package_id" value="{html.escape(str(pkg.get('id')))}">
              <input type="hidden" name="service_type" value="{html.escape(str(pkg.get('service_type') or 'hotspot'))}">
              <input type="hidden" name="payment_method" value="{html.escape(selected_payment_method)}">
              {hidden}
              <div>
                <strong>{html.escape(str(pkg.get('name') or 'Package'))}</strong>
                <div class="muted">{html.escape(str(pkg.get('speed') or ''))} · {html.escape(str(pkg.get('duration_label') or ''))}</div>
              </div>
              <div class="price">KES {html.escape(str(pkg.get('amount_payable') or pkg.get('price') or 0))}</div>
              {('<input name="username" required placeholder="PPPoE username">' if pkg.get('service_type') == 'pppoe' else '')}
              <input name="phone" inputmode="tel" required placeholder="M-Pesa/phone number">
              <button type="submit">Buy</button>
            </form>"""
            for pkg in packages
        )
    else:
        total_packages = len(list_children(f"tenants/{tenant_id}/packages"))
        if total_packages:
            package_html = "<div class='alert'>Packages exist, but none are active. Please contact the provider.</div>"
        else:
            package_html = "<div class='alert'>No packages are configured yet. Please contact the provider.</div>"

    link_login = str(request.GET.get("link_login") or request.GET.get("link-login") or "").strip()
    dst_value = str(request.GET.get("dst") or request.GET.get("link-orig") or "").strip()
    if link_login:
        voucher_html = f"""
      <div class="card">
        <strong>Use a voucher</strong>
        <p class="muted">Enter the voucher code provided by your provider.</p>
        <form method="post" action="/api/public/{html.escape(str(tenant_id))}/voucher-login">
          {hidden}
          <input name="code" required placeholder="Voucher code" autocomplete="one-time-code">
          <button type="submit">Login with voucher</button>
        </form>
        <p class="muted">Already bought a package? Sign in with the username and password sent to you.</p>
        <form method="post" action="/api/public/{html.escape(str(tenant_id))}/voucher-login">
          {hidden}
          <div style="display:flex;flex-direction;row; align-items:center;justify-content:center;justify-content:space-around;">
          <input name="username" required placeholder="Username">
          <input name="password" required type="password" placeholder="Password">
          </div>
          <button type="submit">Sign in</button>
        </form>
        <p class="muted">Disconnected after paying? Enter your M-Pesa confirmation code.</p>
        <form method="post" action="/api/public/{html.escape(str(tenant_id))}/redeem">
          {hidden}
          <input name="phone" required inputmode="tel" placeholder="Phone number used to pay">
          <input name="receipt_code" required placeholder="M-Pesa code e.g. RAB12C3D4E" autocomplete="one-time-code">
          <button type="submit">Sign in with M-Pesa code</button>
        </form>
      </div>
    """
    else:
        voucher_html = f"""
      <div class="card">
        <strong>Use a voucher</strong>
        <p class="muted">Enter the voucher code provided by your provider.</p>
        <form method="post" action="/api/public/{html.escape(str(tenant_id))}/voucher-login">
          {hidden}
          <input name="code" required placeholder="Voucher code">
          <button type="submit">Login with voucher</button>
        </form>
        <p class="muted">Already bought a package? Sign in with the username and password sent to you.</p>
        <form method="post" action="/api/public/{html.escape(str(tenant_id))}/voucher-login">
          {hidden}
          <div style="display:flex;flex-direction;row; align-items:center;justify-content:center;justify-content:space-around;">
          <input name="username" required placeholder="Username">
          <input name="password" required type="password" placeholder="Password">
          </div>
          <button type="submit">Sign in</button>
        </form>
        <p class="muted">Disconnected after paying? Enter your M-Pesa confirmation code.</p>
        <form method="post" action="/api/public/{html.escape(str(tenant_id))}/redeem">
          {hidden}
          <input name="phone" required inputmode="tel" placeholder="Phone number used to pay">
          <input name="receipt_code" required placeholder="M-Pesa code e.g. RAB12C3D4E">
          <button type="submit">Sign in with M-Pesa code</button>
        </form>
      </div>
    """
    body_html = f"""
      <header><h1>{html.escape(str(tenant.get('business_name') or 'Internet packages'))}</h1><p>Choose a package and pay to access the internet.</p></header>
      <main>
        <div class="card">
          <strong>Captive portal</strong>
          <p class="muted">You are connected to the billing network. Internet access is enabled after successful payment.</p>
        </div>
        {payment_notice}
        {voucher_html}
        {package_html}
      </main>
    """
    response = _html_page(f"{tenant.get('business_name') or 'Hotspot'} packages", body_html)
    response["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response["Pragma"] = "no-cache"
    return response


@csrf_exempt
@api_view(["GET"])
def captive_hotspot_file(request, tenant_id, page):
    tenant = ref(f"tenants/{tenant_id}").get()
    if not tenant:
        return HttpResponse("Not found", status=404, content_type="text/plain")

    portal_url = captive_portal_url({"id": tenant_id, **tenant}, public_base_url(request).rstrip("/"))
    redirect_html = hotspot_redirect_html(portal_url)
    files = {
        "login.html": expressnet_hotspot_file_html("login.html", portal_url) or hotspot_login_redirect_html(portal_url),
        "alogin.html": expressnet_hotspot_file_html("alogin.html", portal_url) or hotspot_alogin_redirect_html(portal_url),
        "redirect.html": expressnet_hotspot_file_html("redirect.html", portal_url) or redirect_html,
        "error.html": expressnet_hotspot_file_html("error.html", portal_url) or hotspot_error_redirect_html(portal_url),
        "status.html": expressnet_hotspot_file_html("status.html", portal_url) or redirect_html,
        "rlogin.html": expressnet_hotspot_file_html("rlogin.html", portal_url) or redirect_html,
        "radvert.html": expressnet_hotspot_file_html("radvert.html", portal_url) or redirect_html,
    }
    content = files.get(str(page or "").strip().lower())
    if not content:
        return HttpResponse("Not found", status=404, content_type="text/plain")
    response = HttpResponse(content, content_type="text/html")
    response["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response["Pragma"] = "no-cache"
    return response


@csrf_exempt
@api_view(["POST"])
def captive_portal_pay(request, tenant_id):
    data = body(request)
    try:
        response = _public_pay_impl(getattr(request, "_request", request), tenant_id, data=data)
    except Exception as exc:
        logger.exception("Captive portal payment failed before provider response tenant=%s error=%s", tenant_id, exc)
        return _html_page(
            "Payment unavailable",
            "<main><div class='alert'>Payment could not be started. Please try again. If the issue continues, contact the provider.</div></main>",
            503,
        )
    payload = getattr(response, "data", {}) or {}
    if response.status_code >= 400:
        back = f"/api/captive/{html.escape(str(tenant_id))}"
        if data.get("ip"):
            back = f"{back}?ip={html.escape(str(data.get('ip')))}"
        return _html_page("Payment unavailable", f"<main><div class='alert'>{html.escape(str(payload.get('message') or payload.get('error') or 'Could not start payment'))}</div><p><a href='{back}'>Back to packages</a></p></main>", response.status_code)
    if payload.get("provider") == "mpesa":
        query = {
            "payment_id": payload.get("paymentId"),
            "ip": data.get("ip") or data.get("router_ip") or "",
            "mac": data.get("mac") or data.get("router_mac") or "",
            "router_ip": data.get("router_ip") or data.get("server-address") or "",
            "link_login": data.get("link_login") or data.get("link-login") or "",
            "dst": data.get("dst") or data.get("link-orig") or "",
        }
        refresh_url = f"/api/captive/{html.escape(str(tenant_id))}?{urlencode({key: value for key, value in query.items() if value})}"
        provider_label = "M-Pesa"
        return _html_page(
            "Confirm payment",
            f"""
            <main>
              <div class="card connect-card">
                <div class="spinner" aria-hidden="true"></div>
                <strong>Prompt sent. Check your phone and enter your M-Pesa PIN.</strong>
                <p class="muted">Waiting for {provider_label} to confirm your payment. This page will connect your device automatically when payment is confirmed.</p>
              </div>
              <script>setTimeout(function(){{window.location.replace('{refresh_url}');}}, 1500);</script>
            </main>
            """,
            201,
        )
    return _html_page("Payment unavailable", "<main><div class='alert'>Payment checkout was not returned. Please try again.</div></main>", 502)


@csrf_exempt
@api_view(["GET"])
def subscriber_portal_page(request, tenant_id):
    """Self-service renewal page for expired PPPoE and static subscribers."""
    tenant = ref(f"tenants/{tenant_id}").get()
    if not tenant or tenant.get("status") == "suspended":
        return _html_page("Portal unavailable", "<main><div class='alert'>This provider is not accepting payments.</div></main>", 404)

    username = str(request.GET.get("username") or "").strip()
    phone = str(request.GET.get("phone") or "").strip()
    customer = _subscriber_customer(tenant_id, username, phone)
    if not customer:
        return _html_page(
            "Renew internet",
            f"""<main><div class='card connect-card'><strong>Renew or change your package</strong>
            <p class='muted'>Enter the PPPoE/static username and registered phone number to view eligible packages.</p>
            <form method='get' action='/api/subscriber/{html.escape(str(tenant_id), quote=True)}'>
              <input name='username' required placeholder='PPPoE or static username' autocomplete='username'>
              <input name='phone' required inputmode='tel' placeholder='Registered phone number' autocomplete='tel'>
              <button type='submit'>Continue</button>
            </form></div></main>""",
        )

    service_type = str(customer.get("service_type") or "pppoe").lower()
    payment_id = str(request.GET.get("payment_id") or "").strip()
    payment_notice = ""
    if payment_id:
        payment = ref(f"tenants/{tenant_id}/payments/{payment_id}").get()
        payment = _refresh_captive_daraja_payment(tenant_id, {"id": tenant_id, **tenant}, payment_id, payment)
        access_status = str((payment or {}).get("access_status") or "").lower()
        if payment and payment.get("status") == "success" and access_status in {"active", "queued"}:
            payment_notice = "<div class='card connect-card'><strong>Payment successful.</strong><p class='muted'>Your service is active. Your PPPoE router will reconnect automatically; reconnect it once if needed.</p></div>"
        elif payment and payment.get("status") == "failed":
            payment_notice = "<div class='alert'>Payment was not completed. Choose a package and try again.</div>"
        else:
            retry = urlencode({"username": username, "phone": phone, "payment_id": payment_id})
            payment_notice = f"<div class='card connect-card'><div class='spinner'></div><strong>Waiting for payment confirmation.</strong><p class='muted'>Enter your M-Pesa PIN to continue.</p></div><script>setTimeout(function(){{window.location.replace('/api/subscriber/{html.escape(str(tenant_id), quote=True)}?{retry}');}},1500);</script>"

    packages = _public_packages_for_tenant(tenant_id, service_type)
    package_rows = "".join(
        f"""<div class='card pkg'><div class='pkg-info'><div class='pkg-title'>{html.escape(str(pkg.get('name') or 'Package'))}</div>
        <div class='pkg-meta'><span class='price'>Ksh {html.escape(str(pkg.get('amount_payable') or pkg.get('price') or 0))}</span> for {html.escape(str(pkg.get('duration_label') or ''))}</div>
        <div class='pkg-speed'>{html.escape(str(pkg.get('speed') or ''))}</div></div>
        <form method='post' action='/api/subscriber/{html.escape(str(tenant_id), quote=True)}/pay'><input type='hidden' name='username' value='{html.escape(username, quote=True)}'><input type='hidden' name='phone' value='{html.escape(phone, quote=True)}'><input type='hidden' name='service_type' value='{service_type}'><input type='hidden' name='package_id' value='{html.escape(str(pkg.get('id')), quote=True)}'><button type='submit'>Select</button></form></div>"""
        for pkg in packages
    ) or "<div class='alert'>No active packages are available for this connection type.</div>"
    brand = html.escape(str(tenant.get("business_name") or "Internet"))
    return _html_page(
        "Renew internet",
        f"<main><div class='card connect-card'><strong>{brand} {service_type.upper()} renewal</strong><p class='muted'>Current package: {html.escape(str(customer.get('package') or '-'))}. Select a package to renew, upgrade, or downgrade.</p></div>{payment_notice}<div class='section-title'>Available packages</div>{package_rows}</main>",
    )


@csrf_exempt
@api_view(["POST"])
def subscriber_portal_pay(request, tenant_id):
    data = body(request)
    username = str(data.get("username") or "").strip()
    phone = str(data.get("phone") or "").strip()
    customer = _subscriber_customer(tenant_id, username, phone)
    if not customer:
        return _html_page("Payment unavailable", "<main><div class='alert'>Subscriber verification failed.</div></main>", 403)
    data["service_type"] = str(customer.get("service_type") or "pppoe").lower()
    data["username"] = customer.get("username")
    data["phone"] = customer.get("phone")
    try:
        response = _public_pay_impl(getattr(request, "_request", request), tenant_id, data=data)
    except Exception:
        logger.exception("Subscriber renewal payment failed tenant=%s username=%s", tenant_id, username)
        return _html_page("Payment unavailable", "<main><div class='alert'>Payment could not be started. Please try again.</div></main>", 503)
    payload = getattr(response, "data", {}) or {}
    if response.status_code >= 400:
        return _html_page("Payment unavailable", f"<main><div class='alert'>{html.escape(str(payload.get('message') or 'Could not start payment'))}</div></main>", response.status_code)
    query = urlencode({"username": customer.get("username"), "phone": customer.get("phone"), "payment_id": payload.get("paymentId")})
    return _html_page(
        "Confirm payment",
        f"<main><div class='card connect-card'><div class='spinner'></div><strong>Prompt sent. Enter your M-Pesa PIN.</strong><p class='muted'>Your connection will be restored automatically once payment is confirmed.</p></div><script>setTimeout(function(){{window.location.replace('/api/subscriber/{html.escape(str(tenant_id), quote=True)}?{query}');}},1500);</script></main>",
        201,
    )


def _paid_access_html(title, payload, login_action="", auto_submit=True):
    username = html.escape(str(payload.get("username") or ""), quote=True)
    password = html.escape(str(payload.get("password") or ""), quote=True)
    package_name = html.escape(str(payload.get("package_name") or ""), quote=True)
    expires_at = html.escape(str(payload.get("expires_at") or payload.get("expiry_date") or ""), quote=True)
    dst = html.escape(str(payload.get("dst") or "http://connectivitycheck.gstatic.com/generate_204"), quote=True)
    form = ""
    if login_action and payload.get("username") and payload.get("password"):
        # Android's captive-browser WebView can refuse a script-initiated form
        # navigation from this public HTTPS portal to RouterOS' local HTTP
        # ``/login`` endpoint.  When that happens RouterOS never receives the
        # credentials and therefore never sends an Access-Request over RadSec.
        #
        # Do not claim that access is already connected in that case.  A real
        # tap on the form button is a user-initiated navigation, which Android
        # permits, keeps the credentials out of the URL, and causes the
        # RouterOS HotSpot to perform the normal RADIUS/RadSec authentication.
        login_is_insecure = str(login_action).lower().startswith("http://")
        requires_user_submit = login_is_insecure
        connection_message = (
            "Tap Connect to securely complete sign-in with the router."
            if requires_user_submit
            else "Connecting you to the router now."
        )
        button_label = "Connect to the internet" if requires_user_submit else "Continue to the internet"
        submit_script = ""
        if auto_submit and not requires_user_submit:
            submit_script = "<script>(function(){var f=document.getElementById('paid-login'); if(f) f.submit();})();</script>"
        form = (
            f"<form id='paid-login' method='post' action='{html.escape(str(login_action), quote=True)}'>"
            f"<input type='hidden' name='username' value='{username}'>"
            f"<input type='hidden' name='password' value='{password}'>"
            f"<input type='hidden' name='dst' value='{dst}'>"
            "</form>"
            f"<p class='muted router-login-message'>{connection_message}</p>"
            f"<button form='paid-login' type='submit'>{button_label}</button>"
            + submit_script
        )
    elif auto_submit:
        # A paid MAC binding can already have authorized the device without a
        # Hotspot form. Go straight to the original requested browser page.
        form = f"<script>window.location.replace({json.dumps(str(payload.get('dst') or 'http://connectivitycheck.gstatic.com/generate_204'))});</script>"
    return f"""
      <main>
        <div class="card connect-card">
          <strong>{html.escape(str(title))}</strong>
          <p class="muted">Your payment has been confirmed. Internet access will start after router sign-in.</p>
          <div class="access-grid">
            {f"<div class='access-row'><span>Package</span><strong>{package_name}</strong></div>" if package_name else ""}
            <div class="access-row"><span>Username</span><strong>{username or "-"}</strong></div>
            <div class="access-row"><span>Password</span><strong>{password or "-"}</strong></div>
            <div class="access-row"><span>Expires</span><strong>{expires_at or "-"}</strong></div>
          </div>
          {form}
        </div>
      </main>
    """


@csrf_exempt
@api_view(["POST"])
def _public_pay_impl(request, tenant_id, data=None):
    data = body(request) if data is None else data
    if not data.get("package_id") or not data.get("phone"):
        return ok({"message": "Package and phone number are required"}, 400)
    tenant_data = ref(f"tenants/{tenant_id}").get()
    if not tenant_data:
        return ok({"message": "Tenant not found"}, 404)
    if tenant_data.get("status") == "suspended":
        return ok({"message": "Tenant is not accepting payments"}, 403)
    pkg = ref(f"tenants/{tenant_id}/packages/{data['package_id']}").get()
    if not pkg or pkg.get("is_active") is False:
        return ok({"message": "Package not found"}, 404)
    tenant = {"id": tenant_id, **tenant_data}
    phone = normalize_phone(data["phone"])
    router_ip = _router_ip_from_captive_data(data, tenant)
    router_client_ip = str(data.get("ip") or data.get("client_ip") or "").strip()
    router_mac = str(data.get("mac") or data.get("router_mac") or "").strip()
    router_client_mac = normalize_mac(router_mac)
    link_login = sanitize_router_login_url(data.get("link_login") or data.get("link-login"))
    dst = str(data.get("dst") or data.get("link-orig") or "").strip()
    service_type = str(data.get("service_type") or "hotspot").strip().lower()
    if service_type not in {"hotspot", "pppoe", "static", "tv"}:
        return ok({"message": "Invalid service type"}, 400)
    package_type = package_service_type(pkg)
    if service_type in {"hotspot", "pppoe", "static"} and service_type != package_type:
        return ok({"message": f"This package is only available for {package_type.upper()} customers"}, 400)
    if service_type == "tv" and package_type != "hotspot":
        return ok({"message": "TV MAC access is only available for hotspot packages"}, 400)
    amount_payable = float(pkg.get("amount_payable") or pkg.get("price") or 0)
    customer = None
    username = ""
    mac_address = router_client_mac if service_type == "hotspot" else ""
    if service_type in {"pppoe", "static"}:
        username = str(data.get("username") or "").strip()
        if username:
            customer = next(
                (
                    item
                    for item in list_children(f"tenants/{tenant_id}/customers")
                    if str(item.get("username") or "").lower() == username.lower()
                ),
                None,
            )
        phone = normalize_phone(data.get("phone") or (customer or {}).get("phone"))
        if service_type == "static" and (
            not customer or normalize_phone(customer.get("phone")) != phone
        ):
            return ok({"message": "Enter the existing static username and registered phone number"}, 403)
    elif service_type == "tv":
        mac_address = normalize_mac(data.get("mac_address"))
        if not mac_address:
            return ok({"message": "Enter a valid TV MAC address"}, 400)
    access_username = mac_address if service_type == "tv" else ((customer or {}).get("username") or username or "".join(ch for ch in str(phone or "") if ch.isdigit()))
    pending_access_password = str((customer or {}).get("password") or secrets.token_hex(3).upper())
    platform_default = str((ref("site_settings").get() or {}).get("collection_provider") or "daraja")
    collection_provider = selected_collection_provider(tenant, platform_default=platform_default)
    # Paynecta does not support phone-number payouts, so that specific
    # settlement method remains a deliberate Daraja B2C path. All bank, till,
    # and Paybill tenants must use the provider selected by the platform.
    if tenant_payout_details(tenant).get("settlement_destination_type") == "phone":
        collection_provider = "daraja"
    if collection_provider == "paynecta":
        if not bool(tenant.get("paynecta_tapflow_can_collect")):
            return ok(
                {
                    "success": False,
                    # Captive users should not see merchant configuration
                    # details. The provider remains selected; no Daraja
                    # fallback is attempted while setup is incomplete.
                    "message": "Payment checkout is being prepared. Please try again shortly or contact the internet provider.",
                },
                409,
            )
        # Keep captive, PPPoE, and static renewal payments on the same direct
        # Paynecta STK and webhook activation flow as the web portal.
        # A local import avoids a module-import cycle while public routes load.
        from tenant_portal.api.v1.views import _start_public_paynecta_checkout

        return _start_public_paynecta_checkout(
            request, tenant, tenant_id, data, pkg, amount_payable, phone,
            service_type, customer, access_username, pending_access_password,
            mac_address, router_ip, router_client_ip, router_client_mac,
            router_mac, link_login, dst,
        )
    requested_method = str(data.get("payment_method") or "").strip().lower()
    # Treat legacy direct-payment values as a request for the configured STK
    # method. This prevents stale portal pages from falling back to manual
    # Send Money/till instructions after this deployment.
    if requested_method in {"till", "phone"}:
        requested_method = ""
    daraja_method = selected_daraja_method(tenant, requested_method)
    try:
        daraja_config = tenant_payment_collection_config(tenant, daraja_method)
    except PaymentProviderError as exc:
        return ok({"success": False, "message": exc.public_message}, exc.status_code)
    daraja_source = "platform"
    collection_account = "platform_daraja"
    # A captive browser can resubmit a form while the M-Pesa prompt is still
    # being displayed (or when Android re-opens the sign-in tab). Reuse the
    # recent live STK request so one customer is never sent duplicate prompts
    # or left with several pending payment records for the same purchase.
    pending_cutoff = timezone.now() - timedelta(minutes=5)
    existing_payment = None
    for candidate in reversed(list_children(f"tenants/{tenant_id}/payments")):
        if str(candidate.get("status") or "").lower() != "pending":
            continue
        if str(candidate.get("provider") or "mpesa").lower() != "mpesa":
            continue
        if str(candidate.get("package_id") or "") != str(data["package_id"]):
            continue
        if str(candidate.get("service_type") or "hotspot").lower() != service_type:
            continue
        if normalize_phone(candidate.get("phone")) != phone:
            continue
        if service_type == "hotspot" and router_client_mac and normalize_mac(candidate.get("router_client_mac") or candidate.get("router_mac")) != router_client_mac:
            continue
        if service_type in {"pppoe", "static"} and access_username and str(candidate.get("username") or "") != access_username:
            continue
        if not candidate.get("daraja_checkout_request_id"):
            continue
        try:
            initiated_at = datetime.fromisoformat(str(candidate.get("initiated_at") or "").replace("Z", "+00:00"))
            if timezone.is_naive(initiated_at):
                initiated_at = timezone.make_aware(initiated_at, timezone.get_current_timezone())
        except (TypeError, ValueError):
            continue
        if initiated_at >= pending_cutoff:
            existing_payment = candidate
            break
    if existing_payment:
        payment_id = str(existing_payment.get("id") or "")
        access_token = str(existing_payment.get("access_verify_token") or make_payment_access_token(tenant_id, payment_id))
        if payment_id and not existing_payment.get("access_verify_token"):
            ref(f"tenants/{tenant_id}/payments/{payment_id}").update({"access_verify_token": access_token})
        logger.info("Reusing pending captive M-Pesa prompt tenant=%s payment=%s", tenant_id, payment_id)
        return ok({
            "success": True,
            "status": "pending",
            "message": "An M-Pesa prompt is already waiting on this phone. Enter your PIN; do not submit another payment.",
            "paymentId": payment_id,
            "verifyToken": access_token,
            "provider": "mpesa",
            "checkoutRequestId": existing_payment.get("daraja_checkout_request_id"),
        }, 202)
    payment_ref = ref(f"tenants/{tenant_id}/payments").push(
        {
            "customer_id": customer.get("id") if customer else None,
            "customer_name": customer.get("name") if customer else None,
            "package_id": data["package_id"],
            "package_name": pkg.get("name"),
            "amount": amount_payable,
            "amount_payable": amount_payable,
            "payment_code": None,
            "phone": phone,
            "status": "pending",
            "paid_at": None,
            "initiated_at": iso_now(),
            "service_type": service_type,
            "username": access_username,
            "pending_access_password": pending_access_password,
            "mac_address": mac_address,
            "router_ip": router_ip,
            "router_client_ip": router_client_ip,
            "router_client_mac": router_client_mac,
            "router_mac": router_mac,
            "link_login": link_login,
            "dst": dst,
            "source": "customer_portal",
            "provider": "mpesa",
            "payment_method": daraja_method,
            "collection_account": collection_account,
            "daraja_credential_source": daraja_source,
            "tenant_settlement_status": "not_required" if collection_account == "tenant_daraja" else "pending_payment",
            "tenant_payout": tenant_payout_details(tenant),
        }
    )

    try:
        checkout = initiate_daraja_payment(
            daraja_config,
            payment_ref.key,
            amount_payable,
            phone=phone,
            description=f"{pkg.get('name')} internet package",
            metadata={
                "package_id": data["package_id"],
                "package_name": pkg.get("name"),
                "service_type": service_type,
                "username": access_username,
                "pending_access_password": pending_access_password,
                "mac_address": mac_address,
                "router_ip": router_ip,
                "router_client_ip": router_client_ip,
                "router_client_mac": router_client_mac,
                "router_mac": router_mac,
                "link_login": link_login,
                "dst": dst,
            },
            payment_method=daraja_method,
        )
        access_token = make_payment_access_token(tenant_id, payment_ref.key)
        payment_ref.update({"daraja_checkout_request_id": checkout.get("checkout_request_id"), "daraja_merchant_request_id": checkout.get("merchant_request_id"), "daraja_callback_url": checkout.get("callback_url"), "checkout_requested_at": iso_now(), "access_verify_token": access_token})
        return ok({
            "success": True,
            "message": checkout.get("customer_message") or "Check your phone and enter your M-Pesa PIN to complete payment.",
            "paymentId": payment_ref.key,
            "verifyToken": access_token,
            "provider": "mpesa",
            "checkoutRequestId": checkout.get("checkout_request_id"),
        }, 201)
    except PaymentProviderError as exc:
        logger.warning(
            "Daraja payment provider error for tenant=%s payment=%s detail=%s",
            tenant_id,
            payment_ref.key,
            exc.detail,
        )
        payment_ref.update({"status": "failed", "failed_at": iso_now(), "callback_result_desc": exc.detail})
        return ok({"success": False, "message": exc.public_message, "paymentId": payment_ref.key}, exc.status_code)
    except Exception as exc:
        logger.exception(
            "Unexpected Daraja payment initiation error for tenant=%s payment=%s",
            tenant_id,
            payment_ref.key,
        )
        payment_ref.update({"status": "failed", "failed_at": iso_now(), "callback_result_desc": str(exc)})
        return ok({"success": False, "message": "M-Pesa payment could not be started. Please confirm the phone number and try again. If it continues, contact support.", "paymentId": payment_ref.key}, 503)


@csrf_exempt
@api_view(["POST"])
def public_pay(request, tenant_id):
    """Keep every public checkout failure as a useful API response."""
    try:
        return _public_pay_impl(request, tenant_id)
    except PaymentProviderError as exc:
        return ok({"success": False, "message": exc.public_message}, exc.status_code)
    except Exception:
        return ok({"success": False, "message": "M-Pesa payment could not be started. Please confirm the phone number and try again. If it continues, contact support."}, 503)


@csrf_exempt
@api_view(["POST"])
def public_redeem(request, tenant_id):
    data = body(request)
    receipt_code = data.get("receipt_code") or data.get("payment_code")
    verify_token = str(data.get("verify_token") or data.get("verifyToken") or "")
    phone = normalize_phone(data.get("phone"))
    if not receipt_code:
        return ok({"message": "Payment reference is required"}, 400)
    payment = None
    payment_id = ""
    for item in list_children(f"tenants/{tenant_id}/payments"):
        candidates = [item.get("payment_code"), item.get("daraja_receipt_number"), item.get("mpesa_receipt_number"), None]
        if any(str(candidate or "").upper() == str(receipt_code).strip().upper() for candidate in candidates):
            payment = item
            payment_id = str(item.get("id") or "")
            break
    if not payment or payment.get("status") != "success":
        return ok({"message": "Paid transaction not found"}, 404)
    token_valid = bool(payment_id and verify_token and verify_payment_access_token(tenant_id, payment_id, verify_token))
    phone_valid = bool(phone and normalize_phone(payment.get("phone")) == phone)
    if not token_valid and not phone_valid:
        return ok({"message": "Invalid payment verification token"}, 403)
    if not payment.get("access_expires_at") or str(payment["access_expires_at"]) <= iso_now():
        return ok({"message": "This package has expired"}, 410)
    tenant = {"id": tenant_id, **(ref(f"tenants/{tenant_id}").get() or {})}
    if payment.get("access_username"):
        set_customer_enabled(tenant, payment["access_username"], payment.get("service_type", "hotspot"), True)
    payload = {
            "success": True,
            "package_name": payment.get("package_name"),
            "service_type": payment.get("service_type"),
            "phone": payment.get("phone"),
            "username": payment.get("access_username"),
            "password": payment.get("access_password"),
            "mac_address": payment.get("access_mac_address") or payment.get("mac_address"),
            "router_ip": _router_ip_from_captive_data(data, tenant, payment),
            "router_mac": payment.get("router_mac"),
            "link_login": sanitize_router_login_url(data.get("link_login") or data.get("link-login") or payment.get("link_login")),
            "dst": data.get("dst") or data.get("link-orig") or payment.get("dst"),
            "expires_at": payment.get("access_expires_at"),
        }
    accept_header = str(request.headers.get("Accept") or "")
    wants_html = _is_captive_form_request(request, data) or ("text/html" in accept_header and not request.headers.get("X-Requested-With"))
    if wants_html:
        link_login = payload.get("link_login") or (f"http://{payload.get('router_ip')}/login" if payload.get("router_ip") else "")
        if link_login and payload.get("username") and payload.get("password"):
            return _html_page(
                "Access restored",
                _paid_access_html("Payment found. Internet access is ready.", payload, link_login, auto_submit=True),
            )
        return _html_page("Access restored", _paid_access_html("Payment found. Your access is active.", payload, "", auto_submit=False))
    return ok(payload)


@csrf_exempt
@api_view(["POST"])
@renderer_classes([JSONRenderer])
def public_voucher_login(request, tenant_id):
    data = body(request)
    code = str(data.get("code") or "").strip()
    username = str(data.get("username") or "").strip()
    password = str(data.get("password") or "").strip()
    if not code and (not username or not password):
        return ok({"message": "Voucher code is required"}, 400)
    tenant_obj = Tenant.objects.filter(pk=tenant_id).first()
    if not tenant_obj:
        return ok({"message": "Tenant not found"}, 404)
    tenant = {"id": str(tenant_obj.pk), **tenant_obj.as_dict()}
    if code:
        voucher_obj = Voucher.objects.filter(tenant=tenant_obj, code__iexact=code).first()
    else:
        voucher_obj = Voucher.objects.filter(tenant=tenant_obj, username__iexact=username, password=password).first()
    voucher = voucher_obj.as_dict() if voucher_obj else None
    access_payload = None
    package = None
    credential_kind = "voucher"
    credential_label = code or username
    reject_reason = "not_found"
    if voucher and str(voucher.get("status") or "").strip().lower() == "active":
        package_obj = None
        if voucher_obj and voucher_obj.package_id and str(voucher_obj.package_id).isdigit():
            package_obj = InternetPackage.objects.filter(tenant=tenant_obj, pk=voucher_obj.package_id).first()
        if not package_obj and voucher.get("package"):
            package_obj = InternetPackage.objects.filter(tenant=tenant_obj, name=voucher.get("package")).first()
        package = package_obj.as_dict() if package_obj else None
        expires_at = package_expiry_date(utcnow(), package)
        access_payload = {
            "name": voucher.get("username"),
            "phone": data.get("phone") or "",
            "username": voucher.get("username"),
            "password": voucher.get("password"),
            "package": voucher.get("package"),
            "package_name": voucher.get("package"),
            "service_type": "hotspot",
            "status": "active",
            "speed": (package or {}).get("speed"),
            "expiry_date": expires_at.isoformat(),
            "provisioning_status": "radius_ready" if _remote_radius_auth_enabled(tenant) else "active",
            "provisioning_message": "Voucher validated by captive portal",
        }
    elif not code:
        customer_obj = Customer.objects.filter(tenant=tenant_obj, username__iexact=username).first()
        customer = None
        if customer_obj and str(customer_obj.password or "").strip() == password:
            customer = customer_obj.as_dict()
            customer_service_type = str(customer_obj.service_type or "hotspot").strip().lower()
            customer_status = str(customer_obj.status or "").strip().lower()
            if customer_service_type != "hotspot":
                reject_reason = f"service_type_is_{customer_service_type or 'missing'}"
                customer = None
            elif customer_status != "active":
                reject_reason = f"status_is_{customer_status or 'missing'}"
                customer = None
            else:
                expiry = parse_date(customer.get("expiry_date"))
                now = utcnow()
                if expiry and expiry.tzinfo is None:
                    now = now.replace(tzinfo=None)
                if expiry and expiry < now:
                    reject_reason = "expired"
                    customer = None
        else:
            reject_reason = "password_mismatch" if customer_obj else "customer_not_found"
        if customer:
            package_obj = InternetPackage.objects.filter(tenant=tenant_obj, name=customer.get("package")).first()
            package = package_obj.as_dict() if package_obj else None
            access_payload = {
                "name": customer.get("name"),
                "phone": customer.get("phone") or "",
                "username": customer.get("username"),
                "password": customer.get("password"),
                "package": customer.get("package"),
                "package_name": customer.get("package"),
                "service_type": "hotspot",
                "status": "active",
                "expiry_date": customer.get("expiry_date"),
                "speed": (package or {}).get("speed"),
            }
            credential_kind = "customer"
        else:
            payment_obj = (
                Payment.objects.filter(
                    tenant=tenant_obj,
                    access_password=password,
                    status__iexact="success",
                    service_type__iexact="hotspot",
                )
                .filter(Q(access_username__iexact=username) | Q(extra__username__iexact=username))
                .order_by("-id")
                .first()
            )
            payment = payment_obj.as_dict() if payment_obj else None
            if payment:
                expiry = parse_date(payment.get("access_expires_at"))
                now = utcnow()
                if expiry and expiry.tzinfo is None:
                    now = now.replace(tzinfo=None)
                if expiry and expiry < now:
                    reject_reason = "paid_access_expired"
                    payment = None
            if payment:
                package_obj = InternetPackage.objects.filter(tenant=tenant_obj, name=payment.get("package_name")).first()
                package = package_obj.as_dict() if package_obj else None
                access_payload = {
                    "name": payment.get("customer_name") or payment.get("phone") or username,
                    "phone": payment.get("phone") or "",
                    "username": payment.get("access_username") or payment.get("username"),
                    "password": payment.get("access_password"),
                    "package": payment.get("package_name"),
                    "package_name": payment.get("package_name"),
                    "service_type": "hotspot",
                    "status": "active",
                    "expiry_date": payment.get("access_expires_at"),
                    "speed": (package or {}).get("speed"),
                    "last_payment_id": payment.get("id"),
                    "last_payment_code": payment.get("payment_code") or payment.get("daraja_receipt_number") or payment.get("mpesa_receipt_number"),
                    "provisioning_status": "radius_ready" if _remote_radius_auth_enabled(tenant) else "active",
                    "provisioning_message": "Paid access recovered from payment record",
                }
                credential_kind = "paid_access"
    if not access_payload:
        logger.info("Captive login rejected tenant=%s kind=%s code=%s username=%s reason=%s", tenant_id, credential_kind, code, username, reject_reason)
        wants_html = _is_captive_form_request(request, data) or ("text/html" in str(request.headers.get("Accept") or "") and not request.headers.get("X-Requested-With"))
        back = f"/api/captive/{html.escape(str(tenant_id))}"
        if code:
            if wants_html:
                return _html_page("Wrong voucher code", f"<main><div class='alert'>Voucher code is wrong, inactive, or expired.</div><p><a href='{back}'>Back to portal</a></p></main>", 401)
            return ok({"message": "Voucher code is wrong, inactive, or expired"}, 401)
        if wants_html:
            return _html_page("Wrong credentials", f"<main><div class='alert'>Username or password is wrong, inactive, or expired.</div><p><a href='{back}'>Back to portal</a></p></main>", 401)
        return ok({"message": "Username or password is wrong, inactive, or expired"}, 401)

    access_payload["duration_seconds"] = None if package_is_bundle(package) else int(package_duration_delta(package).total_seconds()) if package else None
    access_payload["limit_bytes_total"] = package_data_limit_bytes(package)
    router_status = "radius_ready" if _remote_radius_auth_enabled(tenant) else "pending"
    if _remote_radius_auth_enabled(tenant):
        try:
            from network.radius.provisioning import sync_radius_customer, upsert_pg_customer, upsert_pg_package

            if package:
                upsert_pg_package(tenant_obj, package)
            pg_customer = upsert_pg_customer(tenant_obj, access_payload)
            if pg_customer:
                sync_radius_customer(tenant_obj, pg_customer)
            logger.info(
                "Captive login prepared for RADIUS tenant=%s kind=%s username=%s package=%s expires_at=%s",
                tenant_id,
                credential_kind,
                access_payload.get("username"),
                access_payload.get("package"),
                access_payload.get("expiry_date"),
            )
        except Exception as exc:
            logger.warning("Captive RADIUS sync failed tenant=%s kind=%s credential=%s error=%s", tenant_id, credential_kind, credential_label, exc, exc_info=True)
            return ok({"message": "Credentials were accepted, but authentication could not be prepared. Please contact support."}, 503)
    if has_mikrotik_credentials(tenant):
        try:
            profile_name = str((package or {}).get("name") or access_payload.get("package") or "").strip()
            if profile_name:
                create_hotspot_profile({"id": tenant_id, **tenant}, profile_name, (package or {}).get("speed"), access_payload.get("duration_seconds"))
            upsert_customer_access({"id": tenant_id, **tenant}, access_payload, disabled=False)
            set_customer_enabled({"id": tenant_id, **tenant}, access_payload.get("username"), "hotspot", True)
            router_status = "active"
        except Exception as exc:
            if _is_captive_form_request(request, data) or ("text/html" in str(request.headers.get("Accept") or "") and not request.headers.get("X-Requested-With")):
                return _html_page("Login unavailable", f"<main><div class='alert'>Credentials were accepted, but router access could not be prepared: {html.escape(str(exc))}</div><p><a href='/api/captive/{html.escape(str(tenant_id))}'>Back to portal</a></p></main>", 503)
            return ok({"message": f"Credentials were accepted, but router access could not be prepared: {exc}"}, 503)
    elif _router_is_agent_linked(tenant):
        script = _customer_secret_script(
            {
                **access_payload,
                "router_client_ip": data.get("ip") or "",
                "router_client_mac": data.get("mac") or "",
            }
        )
        if script:
            try:
                _queue_router_command_for_tenant(tenant_id, {"type": "sync_hotspot_login", "script": script}, tenant)
                router_status = "queued"
                if voucher_obj:
                    voucher_obj.router_status = "queued"
                    voucher_obj.router_error = ""
                    voucher_obj.save(update_fields=["router_status", "router_error"])
            except Exception as exc:
                logger.warning("Captive router queue failed tenant=%s kind=%s credential=%s error=%s", tenant_id, credential_kind, credential_label, exc)
    result = {
        "success": True,
        "username": access_payload.get("username"),
        "password": access_payload.get("password"),
        "router_ip": _router_ip_from_captive_data(data, tenant),
        "link_login": sanitize_router_login_url(data.get("link_login") or data.get("link-login")),
        "dst": data.get("dst") or data.get("link-orig") or "http://connectivitycheck.gstatic.com/generate_204",
        "package_name": access_payload.get("package"),
        "credential_type": credential_kind,
        "router_status": router_status,
    }
    # Captive requests are browser form posts from MikroTik. Return a page
    # that submits the actual credentials to the router, rather than JSON.
    # MikroTik submits application/x-www-form-urlencoded and often sends
    # Accept: */*. Do not return JSON for that captive-browser request.
    accept_header = str(request.headers.get("Accept") or "")
    wants_html = (
        _is_captive_form_request(request, data)
        or (
            not request.headers.get("X-Requested-With")
            and (
                "text/html" in accept_header
                or "application/json" not in accept_header
            )
        )
    )
    if wants_html:
        accepted_label = "Voucher accepted" if credential_kind == "voucher" else "Login accepted"
        logger.info(
            "Hotspot login accepted tenant=%s kind=%s username=%s mode=%s link_login_present=%s",
            tenant_id,
            credential_kind,
            result.get("username"),
            "radius" if _remote_radius_auth_enabled(tenant) else "local_router",
            bool(result.get("link_login")),
        )
        login_form = _router_login_form_html(
            result.get("username"),
            result.get("password"),
            router_ip=result.get("router_ip"),
            link_login=result.get("link_login"),
            dst=result.get("dst"),
            # Submit after the next agent poll rather than holding every
            # paying customer for the old fixed twelve-second delay.
            delay_ms=min(
                5000,
                max(600, int(getattr(settings, "ROUTER_AGENT_POLL_SECONDS", 1) or 1) * 1000 + 500),
            ) if result.get("router_status") == "queued" else 300,
        )
        if not login_form:
            return _html_page(accepted_label, f"<main><div class='card'>{accepted_label}. Please open the router login page to connect.</div></main>")
        return _html_page("Connecting", f"<main><div class='card'>{accepted_label}. Connecting you to the internet...</div>{login_form}</main>")
    return ok(result)


def captive_probe(request):
    tenant_id = _probe_tenant_id(request)
    if tenant_id:
        request.GET = request.GET.copy()
        request.GET["probe"] = "1"
        return captive_portal_page(request, tenant_id)
    return HttpResponse("", status=204)




@csrf_exempt
@api_view(["POST"])
@tenant_required
def customer_provision(request, customer_id):
    customer = ref(f"tenants/{request.tenant['id']}/customers/{customer_id}").get()
    if not customer:
        return ok({"message": "Customer not found"}, 404)
    if not has_mikrotik_credentials(request.tenant) and not _router_is_agent_linked(request.tenant):
        return ok({"message": "Link a MikroTik router before provisioning customers"}, 400)
    service_type = customer.get("service_type") or "hotspot"
    if service_type == "static":
        customer = {
            **customer,
            "subnet_mask": customer.get("subnet_mask") or "255.255.0.0",
            "gateway": customer.get("gateway") or "172.30.0.1",
            "preferred_dns": customer.get("preferred_dns") or "172.30.0.1",
        }
    pkg = find_child_by_field(f"tenants/{request.tenant['id']}/packages", "name", customer.get("package"))
    provisioning_status = "queued"
    provisioning_message = f"{service_type.upper()} access queued for MikroTik sync"
    if has_mikrotik_credentials(request.tenant):
        try:
            if pkg:
                if service_type == "pppoe":
                    create_ppp_profile(request.tenant, pkg["name"], pkg.get("speed"))
                elif service_type == "hotspot":
                    create_hotspot_profile(request.tenant, pkg["name"], pkg.get("speed"))
            upsert_customer_access(request.tenant, {**customer, "package_name": customer.get("package"), "speed": (pkg or {}).get("speed"), "service_type": service_type}, disabled=customer.get("status") != "active")
            provisioning_status = "provisioned"
            provisioning_message = f"{service_type.upper()} access synced on MikroTik"
        except (TimeoutError, OSError, RouterOSAPIError) as exc:
            # Direct API-SSL is optional when the router has the outbound
            # connector installed. A NATed/temporarily unreachable API must
            # not turn a recoverable agent sync into a 500 response.
            if not _router_is_agent_linked(request.tenant):
                logger.warning(
                    "Customer provision failed without an agent fallback tenant=%s customer=%s error=%s",
                    request.tenant["id"], customer_id, exc,
                )
                return ok({
                    "message": "Could not reach the MikroTik API. Reconnect the router or run the provisioning command to enable the secure outbound connector.",
                }, 503)
            _queue_router_command(request, {
                "type": "sync_secrets",
                "customer_ids": [customer_id],
                "script": _customer_secret_script({**customer, "package_name": customer.get("package"), "speed": (pkg or {}).get("speed"), "service_type": service_type, "mikrotik_bridge_name": mikrotik_managed_bridge_name(request.tenant)}),
            })
    else:
        _queue_router_command(request, {
            "type": "sync_secrets",
            "customer_ids": [customer_id],
            "script": _customer_secret_script({**customer, "package_name": customer.get("package"), "speed": (pkg or {}).get("speed"), "service_type": service_type, "mikrotik_bridge_name": mikrotik_managed_bridge_name(request.tenant)}),
        })
    provisioning_updates = {
        "provisioning_status": provisioning_status,
        "service_type": service_type,
        "auto_reconnect": True,
        "provisioning_message": provisioning_message,
        **({"subnet_mask": customer.get("subnet_mask"), "gateway": customer.get("gateway"), "preferred_dns": customer.get("preferred_dns")} if service_type == "static" else {}),
    }
    if provisioning_status == "provisioned":
        provisioning_updates["provisioned_at"] = iso_now()
    else:
        provisioning_updates["provisioning_queued_at"] = iso_now()
    ref(f"tenants/{request.tenant['id']}/customers/{customer_id}").update(provisioning_updates)
    # Sync to Postgres + RADIUS if tenant has RADIUS enabled --
    if _remote_radius_auth_enabled(request.tenant) and service_type in {"hotspot", "pppoe"}:
        try:
            from network.radius.provisioning import upsert_pg_customer, sync_radius_customer
            from billing_api.models import Tenant as TenantModel
            tenant_obj = TenantModel.objects.get(pk=request.tenant["id"])
            pg_customer = upsert_pg_customer(
                tenant_obj,
                {
                    **customer,
                    "service_type": service_type,
                    "status": customer.get("status") or "active",
                    "provisioning_status": provisioning_status,
                    "provisioning_message": provisioning_message,
                },
            )
            if pg_customer:
                sync_radius_customer(tenant_obj, pg_customer)
        except Exception:
            pass
    return ok({
        "success": True,
        "queued": provisioning_status == "queued",
        "message": provisioning_message,
    }, 202 if provisioning_status == "queued" else 200)


@csrf_exempt
@api_view(["POST"])
@tenant_required
def customer_provision_bulk(request):
    data = body(request)
    customer_ids = data.get("customer_ids") or data.get("customerIds") or []
    if not isinstance(customer_ids, list):
        return ok({"message": "customer_ids must be a list"}, 400)
    customer_ids = [str(customer_id).strip() for customer_id in customer_ids if str(customer_id).strip()]
    if not customer_ids:
        return ok({"message": "Select at least one customer"}, 400)
    if len(customer_ids) > 100:
        return ok({"message": "You can provision up to 100 customers at a time"}, 400)
    if not has_mikrotik_credentials(request.tenant) and not _router_is_agent_linked(request.tenant):
        return ok({"message": "Link a MikroTik router before provisioning customers"}, 400)

    tenant_id = request.tenant["id"]
    results = []
    queued_scripts = []
    queued_customer_ids = []
    for customer_id in customer_ids:
        customer = ref(f"tenants/{tenant_id}/customers/{customer_id}").get()
        if not customer:
            results.append({"id": customer_id, "success": False, "message": "Customer not found"})
            continue
        service_type = customer.get("service_type") or "hotspot"
        if service_type == "static":
            customer = {
                **customer,
                "subnet_mask": customer.get("subnet_mask") or "255.255.0.0",
                "gateway": customer.get("gateway") or "172.30.0.1",
                "preferred_dns": customer.get("preferred_dns") or "172.30.0.1",
            }
        pkg = find_child_by_field(f"tenants/{tenant_id}/packages", "name", customer.get("package"))
        provisioning_status = "queued"
        provisioning_message = f"{service_type.upper()} access queued for MikroTik sync"
        try:
            if has_mikrotik_credentials(request.tenant):
                try:
                    if pkg:
                        if service_type == "pppoe":
                            create_ppp_profile(request.tenant, pkg["name"], pkg.get("speed"))
                        elif service_type == "hotspot":
                            create_hotspot_profile(request.tenant, pkg["name"], pkg.get("speed"))
                    upsert_customer_access(request.tenant, {**customer, "package_name": customer.get("package"), "speed": (pkg or {}).get("speed"), "service_type": service_type}, disabled=customer.get("status") != "active")
                    provisioning_status = "provisioned"
                    provisioning_message = f"{service_type.upper()} access synced on MikroTik"
                except (TimeoutError, OSError, RouterOSAPIError):
                    if not _router_is_agent_linked(request.tenant):
                        raise
                    script = _customer_secret_script({
                        **customer,
                        "package_name": customer.get("package"),
                        "speed": (pkg or {}).get("speed"),
                        "service_type": service_type,
                        "mikrotik_bridge_name": mikrotik_managed_bridge_name(request.tenant),
                    })
                    if script:
                        queued_scripts.append(script)
                        queued_customer_ids.append(customer_id)
            else:
                script = _customer_secret_script({
                    **customer,
                    "package_name": customer.get("package"),
                    "speed": (pkg or {}).get("speed"),
                    "service_type": service_type,
                    "mikrotik_bridge_name": mikrotik_managed_bridge_name(request.tenant),
                })
                if script:
                    queued_scripts.append(script)
                    queued_customer_ids.append(customer_id)
            updates = {
                "provisioning_status": provisioning_status,
                "service_type": service_type,
                "auto_reconnect": True,
                "provisioning_message": provisioning_message,
                **({"provisioned_at": iso_now()} if provisioning_status == "provisioned" else {"provisioning_queued_at": iso_now()}),
            }
            if service_type == "static":
                updates.update({
                    "subnet_mask": customer.get("subnet_mask"),
                    "gateway": customer.get("gateway"),
                    "preferred_dns": customer.get("preferred_dns"),
                })
            ref(f"tenants/{tenant_id}/customers/{customer_id}").update(updates)
            results.append({"id": customer_id, "success": True, "status": provisioning_status, "message": provisioning_message})
        except Exception as exc:
            logger.exception("Bulk customer provision failed tenant=%s customer=%s", tenant_id, customer_id)
            results.append({"id": customer_id, "success": False, "message": str(exc)})

    if queued_scripts:
        _queue_router_command(request, {
            "type": "sync_secrets",
            "customer_ids": queued_customer_ids,
            "script": "".join(queued_scripts),
        })
    success_count = sum(1 for item in results if item.get("success"))
    failed_count = len(results) - success_count
    return ok({
        "success": failed_count == 0,
        "message": f"Provisioned {success_count} customer{'s' if success_count != 1 else ''}" + (f"; {failed_count} failed" if failed_count else ""),
        "results": results,
    }, 200 if success_count else 400)


@csrf_exempt
@api_view(["GET"])
@tenant_required
def customer_hotspot_portal(request):
    tenant_id = request.tenant["id"]
    tenant = {"id": tenant_id, **request.tenant}
    portal_url = captive_portal_url(tenant, public_base_url(request).rstrip("/"))
    return ok(
        {
            "tenant_id": tenant_id,
            "portal_url": portal_url,
            "fallback_portal_url": portal_url,
            "hotspot_url": portal_url,
            "hotspot_profile": "Expressnet-profile",
            "description": "Assign the customer-facing router port as Hotspot. The Expressnet-profile redirects unpaid users to this portal so they can select a package and pay before access is activated.",
        }
    )


@csrf_exempt
@api_view(["GET", "PATCH", "DELETE"])
@tenant_required
def packages(request, package_id=None):
    tenant_id = request.tenant["id"]
    if method(request, "GET") and not package_id:
        packages = list_children(f"tenants/{tenant_id}/packages")
        return as_collection_response(request, packages)
    if method(request, "PATCH") and package_id:
        data = body(request)
        existing = ref(f"tenants/{tenant_id}/packages/{package_id}").get()
        if not existing:
            return ok({"message": "Package not found"}, 404)
        updates = {key: data[key] for key in ["name", "speed", "duration_days", "duration_unit", "duration_value", "duration_hours", "price", "amount_payable", "is_active", "service_type", "package_kind", "data_limit_mb", "fup_speed"] if key in data}
        if not updates:
            return ok({"message": "No package fields provided"}, 400)
        if "service_type" in updates:
            requested_service_type = str(updates["service_type"] or "").strip().lower()
            if requested_service_type not in {"hotspot", "pppoe", "static"}:
                return ok({"message": "Package type must be Hotspot, PPPoE, or Static"}, 400)
            updates["service_type"] = requested_service_type
        if "speed" in updates:
            updates["speed"] = normalize_rate_limit(updates["speed"]) or str(updates["speed"] or "").strip()
        if "price" in updates:
            updates["price"] = float(updates["price"])
        if "amount_payable" in updates:
            updates["amount_payable"] = float(updates["amount_payable"])
        elif "price" in updates:
            updates["amount_payable"] = updates["price"]
        if "is_active" in updates:
            updates["is_active"] = bool(updates["is_active"])
        if any(key in data for key in ["package_kind", "data_limit_mb", "fup_speed"]):
            updates.update(normalized_package_extras({**existing, **data, **updates}))
        if any(key in data for key in ["service_type", "duration_unit", "duration_value", "duration_days", "duration_hours"]):
            updates.update(normalized_package_payload(
                {**existing, **data, **updates},
                package_service_type(existing),
                include_service_type="service_type" in data,
            ))
        router_updates = {"updated_at": iso_now()}
        if has_mikrotik_credentials(request.tenant) or _router_is_agent_linked(request.tenant):
            package_for_router = {"id": package_id, **existing, **updates}
            if _router_is_agent_linked(request.tenant) or request.tenant.get("mikrotik_provisioning_status") in {"script_downloaded", "completed"} or request.tenant.get("mikrotik_last_seen_at"):
                script = _package_sync_script_for_request(request, package_for_router)
                if script:
                    _queue_router_command(request, {
                        "type": "sync_packages",
                        "script": script,
                        "package_ids": [package_id],
                        # Repeated dashboard saves must not build an endless
                        # backlog ahead of a later payment activation.
                        "dedupe_key": f"package-sync:{package_id}",
                    })
                    router_updates.update({"ppp_profile_status": "queued", "ppp_profile_queued_at": iso_now(), "ppp_profile_error": None})
            else:
                try:
                    if package_service_type(package_for_router) == "hotspot":
                        ensure_hotspot_captive_portal({"id": tenant_id, **request.tenant}, public_base_url(request).rstrip("/"))
                    sync_package_profile(request.tenant, package_for_router)
                    router_updates.update({"ppp_profile_status": "synced", "ppp_profile_synced_at": iso_now(), "ppp_profile_error": None})
                except Exception as exc:
                    router_updates.update({"ppp_profile_status": "failed", "ppp_profile_error": str(exc)})
        else:
            router_updates.update({"ppp_profile_status": "pending"})
        ref(f"tenants/{tenant_id}/packages/{package_id}").update({**updates, **router_updates})
        if _remote_radius_auth_enabled(request.tenant) and package_service_type({**existing, **updates}) in {"hotspot", "pppoe"}:
            try:
                from network.radius.provisioning import upsert_pg_package

                upsert_pg_package(Tenant.objects.get(pk=tenant_id), {"id": package_id, **existing, **updates, **router_updates})
            except Exception:
                logger.warning("RADIUS package mirror failed tenant=%s package=%s", tenant_id, package_id, exc_info=True)
        updated_package = {"id": package_id, **existing, **updates}
        updated_service_type = package_service_type(updated_package)
        if updated_service_type in {"hotspot", "pppoe", "static"} and any(key in updates for key in {"name", "speed", "service_type"}):
            package_names = {str(existing.get("name") or "").strip(), str(updated_package.get("name") or "").strip()}
            for customer in list_children(f"tenants/{tenant_id}/customers"):
                if str(customer.get("service_type") or "hotspot").strip().lower() != updated_service_type:
                    continue
                if str(customer.get("package") or "").strip() not in package_names:
                    continue
                try:
                    if updated_service_type == "static":
                        static_customer = {
                            **customer,
                            "package_name": updated_package.get("name"),
                            "speed": updated_package.get("speed"),
                            "service_type": "static",
                        }
                        if has_mikrotik_credentials(request.tenant):
                            upsert_customer_access(
                                request.tenant,
                                static_customer,
                                disabled=customer.get("status") != "active",
                            )
                        elif _router_is_agent_linked(request.tenant):
                            static_script = _customer_secret_script({
                                **static_customer,
                                "mikrotik_bridge_name": mikrotik_managed_bridge_name(request.tenant),
                            })
                            if static_script:
                                _queue_router_command(request, {
                                    "type": "sync_secrets",
                                    "customer_ids": [customer.get("id")],
                                    "script": static_script,
                                })
                    else:
                        disconnect_customer_session(request.tenant, customer.get("username"), updated_service_type)
                except Exception:
                    logger.warning("Failed to disconnect customer after package speed update tenant=%s customer=%s", tenant_id, customer.get("id"), exc_info=True)
        queued = router_updates.get("ppp_profile_status") == "queued"
        return ok({
            "success": True,
            "queued": queued,
            "package": {"id": package_id, **(ref(f"tenants/{tenant_id}/packages/{package_id}").get() or {})},
            "message": "Package profile sync queued for the secure router connector" if queued else "Package and MikroTik profile updated",
        })
    if method(request, "DELETE") and package_id:
        existing = ref(f"tenants/{tenant_id}/packages/{package_id}").get()
        if not existing:
            return ok({"message": "Package not found"}, 404)
        router_error = None
        package_for_router = {"id": package_id, **existing}
        try:
            _delete_package_profile_from_router(request.tenant, package_for_router)
        except Exception as exc:
            router_error = str(exc)
            script = _package_profile_delete_script(package_for_router)
            if script and _router_is_agent_linked(request.tenant):
                try:
                    _queue_router_command(request, {"type": "delete_package_profile", "script": script, "package_ids": [package_id]})
                except Exception as queue_exc:
                    router_error = f"{router_error}; queue failed: {queue_exc}"
        if not has_mikrotik_credentials(request.tenant) and _router_is_agent_linked(request.tenant):
            script = _package_profile_delete_script(package_for_router)
            if script:
                try:
                    _queue_router_command(request, {"type": "delete_package_profile", "script": script, "package_ids": [package_id]})
                except Exception as queue_exc:
                    router_error = str(queue_exc)
        ref(f"tenants/{tenant_id}/packages/{package_id}").delete()
        response = {"success": True, "message": "Package deleted"}
        if router_error:
            response["router_error"] = router_error
        return ok(response)
    return ok({"message": "Method not allowed"}, 405)


@csrf_exempt
@api_view(["POST"])
@tenant_required
def package_add(request):
    data = body(request)
    if any(not data.get(field) for field in ["name", "speed", "price"]):
        return ok({"message": "All package fields are required"}, 400)
    package_payload = normalized_package_payload(data)
    package_payload.update(normalized_package_extras(data))
    speed = normalize_rate_limit(data["speed"]) or str(data["speed"] or "").strip()
    if find_child_by_field(f"tenants/{request.tenant['id']}/packages", "name", data["name"]):
        return ok({"message": "A package with this name already exists"}, 409)
    service_type = package_service_type({**data, **package_payload})
    router_synced = False
    router_queued = False
    router_error = None
    if service_type == "static":
        router_synced = True
    elif has_mikrotik_credentials(request.tenant) or _router_is_agent_linked(request.tenant):
        if _router_is_agent_linked(request.tenant) or request.tenant.get("mikrotik_provisioning_status") in {"script_downloaded", "completed"} or request.tenant.get("mikrotik_last_seen_at"):
            router_queued = True
        else:
            try:
                if service_type == "hotspot":
                    ensure_hotspot_captive_portal({"id": request.tenant["id"], **request.tenant}, public_base_url(request).rstrip("/"))
                sync_package_profile(request.tenant, {**data, **package_payload, "speed": speed})
                router_synced = True
            except Exception as exc:
                router_error = str(exc)
    new_ref = ref(f"tenants/{request.tenant['id']}/packages").push(
        {
            "name": data["name"],
            "speed": speed,
            **package_payload,
            "price": float(data["price"]),
            "amount_payable": float(data.get("amount_payable") or data["price"]),
            "is_active": data.get("is_active") is not False,
            "ppp_profile_status": "synced" if router_synced else "queued" if router_queued else "pending",
            "ppp_profile_synced_at": iso_now() if router_synced else "",
            "ppp_profile_queued_at": iso_now() if router_queued else "",
            "ppp_profile_error": router_error,
            "created_at": iso_now(),
        }
    )
    if router_queued:
        script = _package_sync_script_for_request(request, {"id": new_ref.key, **data, **package_payload, "speed": speed})
        if script:
            _queue_router_command(request, {
                "type": "sync_packages",
                "script": script,
                "package_ids": [new_ref.key],
                "dedupe_key": f"package-sync:{new_ref.key}",
            })
    if _remote_radius_auth_enabled(request.tenant) and service_type in {"hotspot", "pppoe"}:
        try:
            from network.radius.provisioning import upsert_pg_package

            upsert_pg_package(Tenant.objects.get(pk=request.tenant["id"]), {"id": new_ref.key, **data, **package_payload, "speed": speed})
        except Exception:
            logger.warning("RADIUS package mirror failed tenant=%s package=%s", request.tenant["id"], new_ref.key, exc_info=True)
    message = "Static package created" if service_type == "static" else "Package and MikroTik profile created" if router_synced else "Package created and queued for MikroTik sync" if router_queued else "Package created. Sync router after MikroTik is connected."
    return ok({"success": True, "queued": router_queued, "message": message, "packageId": new_ref.key}, 201)


@csrf_exempt
@api_view(["GET", "POST", "PATCH", "DELETE"])
@tenant_required
def vouchers(request, voucher_id=None):
    tenant_id = request.tenant["id"]
    voucher_path = f"tenants/{tenant_id}/vouchers"
    if method(request, "GET") and not voucher_id:
        return ok(list_children(voucher_path))
    if method(request, "PATCH") and voucher_id:
        voucher = ref(f"{voucher_path}/{voucher_id}").get()
        if not voucher:
            return ok({"message": "Voucher not found"}, 404)
        data = body(request)
        status = str(data.get("status") or "").strip().lower()
        if status not in {"expired", "inactive"}:
            return ok({"message": "Voucher status must be expired or inactive"}, 400)
        updates = {"status": status, "expired_at": iso_now(), "router_status": "expired"}
        try:
            _disable_voucher_on_router(request, voucher)
            updates.update({"router_error": ""})
        except Exception as exc:
            updates.update({"router_status": "queued", "router_error": str(exc)})
            try:
                _queue_router_command(request, {"type": "expire_voucher", "script": _voucher_disable_script(voucher)})
            except Exception as queue_exc:
                updates["router_error"] = f"{updates['router_error']}; queue failed: {queue_exc}"
        ref(f"{voucher_path}/{voucher_id}").update(updates)
        return ok({"success": True, "message": "Voucher expired", "voucher": {"id": voucher_id, **voucher, **updates}})
    if method(request, "DELETE") and voucher_id:
        voucher_obj = Voucher.objects.filter(tenant_id=tenant_id, pk=voucher_id).first()
        if not voucher_obj:
            return ok({"message": "Voucher not found"}, 404)
        voucher = voucher_obj.as_dict()
        router_error = None
        router_queued = False
        script = _voucher_delete_script(voucher)
        try:
            voucher_obj.delete()
        except Exception as exc:
            logger.exception("Voucher database delete failed tenant=%s voucher=%s", tenant_id, voucher_id)
            return ok({"message": f"Voucher could not be deleted: {exc}"}, 500)
        if _router_is_agent_linked(request.tenant) and script:
            try:
                _queue_router_command(request, {"type": "delete_voucher", "script": script, "voucher_id": voucher_id})
                router_queued = True
            except Exception as queue_exc:
                router_error = str(queue_exc)
        elif has_mikrotik_credentials(request.tenant):
            try:
                _delete_voucher_from_router(request, voucher)
            except Exception as exc:
                router_error = str(exc)
        response = {"success": True, "message": "Voucher deleted"}
        if router_queued:
            response["router_status"] = "queued"
        if router_error:
            response["router_error"] = router_error
            response["message"] = "Voucher deleted, but router cleanup could not be completed automatically."
        return ok(response)
    data = body(request)
    package_id = str(data.get("package_id") or "")
    package = ref(f"tenants/{tenant_id}/packages/{package_id}").get() if package_id else None
    if not package or package_service_type(package) != "hotspot":
        return ok({"message": "Select a valid Hotspot package"}, 400)
    code = secrets.token_hex(4).upper()
    while find_child_by_field(voucher_path, "code", code):
        code = secrets.token_hex(4).upper()
    voucher_username = f"vch-{secrets.token_hex(4).lower()}"
    voucher_password = secrets.token_urlsafe(8)
    voucher = {"code": code, "username": voucher_username, "password": voucher_password, "package": package.get("name"), "package_id": package_id, "price": float(package.get("price") or 0), "status": "active", "service_type": "hotspot", "router_status": "pending", "created_at": iso_now()}
    if not has_mikrotik_credentials(request.tenant) and not _router_is_agent_linked(request.tenant):
        return ok({"message": "Configure MikroTik credentials before creating vouchers"}, 400)
    saved = ref(voucher_path).push(voucher)
    voucher_id = saved.key
    try:
        ensure_hotspot_captive_portal({"id": tenant_id, **request.tenant}, public_base_url(request).rstrip("/"))
        api = router_connect(request.tenant)
        try:
            profile_name = str(package.get("name") or "default")
            try:
                create_hotspot_profile(request.tenant, profile_name, package.get("speed"))
            except Exception:
                # A missing/invalid profile must not prevent the credential
                # itself from reaching the router.
                profile_name = "default"
            users = api.path("ip", "hotspot", "user")
            existing = next(iter(users.select(proplist=(".id", "name"), name=voucher_username)), None)
            if existing and existing.get(".id"):
                users.update(**{".id": existing[".id"], "name": voucher_username, "password": voucher_password, "profile": profile_name, "disabled": "no", "comment": f"billing-saas-voucher:{code}"})
            else:
                users.add(name=voucher_username, password=voucher_password, profile=profile_name, disabled="no", comment=f"billing-saas-voucher:{code}")
        finally:
            api.close()
        voucher["router_status"] = "provisioned"
        ref(f"{voucher_path}/{voucher_id}").update({"router_status": voucher["router_status"], "router_synced_at": iso_now(), "router_error": ""})
    except Exception as exc:
        # Live push failed (e.g. WireGuard tunnel temporarily down) — still
        # save the voucher and queue the router-side creation for the
        # agent's next ~30s poll, instead of losing the voucher entirely.
        voucher["router_status"] = "queued"
        voucher["router_error"] = str(exc)
        script = _voucher_hotspot_user_script(voucher, package)
        try:
            _queue_router_command(request, {"type": "sync_voucher", "voucher_id": voucher_id, "script": script})
        except Exception as queue_exc:
            voucher["router_error"] = f"{voucher['router_error']}; queue failed: {queue_exc}"
        ref(f"{voucher_path}/{voucher_id}").update({"router_status": voucher["router_status"], "router_error": voucher.get("router_error")})
    message = "Hotspot voucher created" if voucher["router_status"] == "provisioned" else "Voucher created and queued — it will be active on the router within about 30 seconds."
    return ok({"success": True, "message": message, "voucher": {"id": saved.key, **voucher}}, 201)


@csrf_exempt
@api_view(["GET"])
@tenant_required
def router_profiles(request):
    if not has_mikrotik_credentials(request.tenant):
        return ok({"message": "Configure MikroTik credentials before viewing router profiles"}, 400)
    profiles = router_items(request.tenant, "ppp", "profile")
    return ok([{"id": p.get(".id"), "name": p.get("name"), "rate_limit": p.get("rate-limit"), "local_address": p.get("local-address"), "remote_address": p.get("remote-address")} for p in profiles])


def _queue_router_inventory_pull(tenant_id, tenant):
    """Ask a polling-only router for its physical interface inventory.

    Provisioning normally queues this after its completion callback, but an
    interrupted callback used to leave the dashboard permanently empty. This
    lightweight command is safe to request from the status endpoint and is
    deduplicated while it is pending or awaiting acknowledgement.
    """
    # A legacy tenant can retain a ``primary`` record alongside the generated
    # router ID used by its outbound connector.  Inventory must be addressed
    # to the router that is actually polling, otherwise the dashboard keeps
    # receiving a successful "pull requested" response with no report back.
    router_id = str((tenant or {}).get("mikrotik_agent_router_id") or "").strip()
    response = _queue_router_command_for_tenant(
        tenant_id,
        {
            # Port selection only needs the physical-interface inventory. A
            # full configuration dump can time out on smaller routers before
            # it reaches the interface section.
            "type": "pull_interfaces",
            "router_id": router_id or _default_router_command_id(tenant),
            "priority": "inventory",
            "dedupe_key": "router-interface-inventory",
            "script": ':log info "Billing SaaS agent: pulling router interface inventory";',
        },
        tenant,
    )
    return getattr(response, "data", {}) or {}


@csrf_exempt
@api_view(["GET", "POST"])
@tenant_required
def router_status(request):
    tenant = {**request.tenant, **body(request)} if method(request, "POST") else request.tenant
    assignments = request.tenant.get("router_port_assignments") or {}
    snapshot = request.tenant.get("mikrotik_router_snapshot") or {}
    inventory_missing = not _snapshot_has_physical_interfaces(snapshot)
    connector_mode = _uses_outbound_router_connector(tenant)
    # A directly reachable API-SSL tenant must always use its live inventory
    # first. A router detected behind an upstream NAT uses its outbound HTTPS
    # connector instead; attempting inbound API-SSL there only wastes a
    # browser request timeout.
    # previous ordering chose the legacy polling path whenever its snapshot
    # was empty, which made the port picker remain blank even though the
    # newly-provisioned router had direct credentials.
    if has_mikrotik_credentials(tenant) and not connector_mode:
        try:
            status = router_interface_status(tenant)
            checked_at = iso_now()
            direct_updates = {
                "mikrotik_last_seen_at": checked_at,
                "mikrotik_direct_api_verified_at": checked_at,
                "mikrotik_direct_api_error": "",
            }
            # Direct API-SSL has no polling heartbeat. Persist the successful
            # live check so the router list reflects a real connection rather
            # than treating a completed provisioning callback as stale after
            # three minutes.
            try:
                ref(f"tenants/{request.tenant['id']}").update(direct_updates)
                tenant_for_status = {**request.tenant, **direct_updates}
                _update_linked_router(request.tenant["id"], tenant_for_status, status="online")
            except Exception:
                logger.warning("Could not persist direct RouterOS API health tenant=%s", request.tenant["id"], exc_info=True)
                tenant_for_status = {**request.tenant, **direct_updates}
            return ok(_limited_router_status_payload(status, assignments, "routeros_api", "Physical ports loaded through the live RouterOS API-SSL connection.", tenant_for_status, live=True))
        except (TimeoutError, OSError) as exc:
            message = f"Unable to pull physical ports through RouterOS API-SSL on port {tenant.get('mikrotik_port') or 8729}: {exc}"
        except Exception as exc:
            message = f"Unable to pull physical ports through RouterOS API-SSL: {exc}"
        # Public API reachability can disappear after provisioning (for
        # example when an upstream modem starts NATing a router). A fresh
        # outbound connector is authoritative in that case and avoids taking
        # an otherwise healthy tenant offline merely because the optional
        # inbound transport failed.
        if _router_is_agent_linked(request.tenant) and _agent_is_fresh(request.tenant):
            connector_snapshot = request.tenant.get("mikrotik_router_snapshot") or {}
            connector_updates = {
                "mikrotik_transport": "outbound_https_connector",
                "mikrotik_direct_api_checked_at": iso_now(),
                "mikrotik_direct_api_error": message[:500],
            }
            try:
                ref(f"tenants/{request.tenant['id']}").update(connector_updates)
                _update_linked_router(
                    request.tenant["id"],
                    {**request.tenant, **connector_updates},
                    status="online",
                )
            except Exception:
                logger.warning("Could not persist RouterOS connector failover tenant=%s", request.tenant["id"], exc_info=True)
            if not _snapshot_has_physical_interfaces(connector_snapshot):
                queued = _queue_router_inventory_pull(request.tenant["id"], request.tenant)
                payload = _limited_router_status_payload(
                    connector_snapshot,
                    assignments,
                    "outbound_connector_inventory_pending",
                    "Direct API-SSL is unavailable; the secure outbound router connector is collecting physical ports.",
                    request.tenant,
                    live=True,
                )
                payload["refresh_queued"] = bool(queued.get("success"))
                payload["router_command_id"] = queued.get("command_id") or ""
                return ok(payload, 202)
            return ok(_limited_router_status_payload(
                connector_snapshot,
                assignments,
                "outbound_https_connector",
                "Direct API-SSL is unavailable; the secure outbound router connector is online.",
                request.tenant,
                live=True,
            ))
        try:
            failure_updates = {
                "mikrotik_direct_api_checked_at": iso_now(),
                "mikrotik_direct_api_error": message[:500],
            }
            ref(f"tenants/{request.tenant['id']}").update(failure_updates)
            _update_linked_router(request.tenant["id"], {**request.tenant, **failure_updates}, status="offline")
        except Exception:
            logger.warning("Could not persist direct RouterOS API failure tenant=%s", request.tenant["id"], exc_info=True)
        return ok({"message": message}, 503)

    # The outbound HTTPS connector is the automatic path for NATed routers.
    # Older router records without direct credentials use it as well.
    if _router_is_agent_linked(request.tenant):
        if inventory_missing:
            queued = _queue_router_inventory_pull(request.tenant["id"], request.tenant)
            payload = _limited_router_status_payload(
                snapshot,
                assignments,
                "outbound_connector_inventory_pending" if connector_mode else "agent_inventory_pending",
                "Requesting physical ports through the secure outbound router connector. This page will refresh automatically." if connector_mode else "Requesting physical ports from the linked MikroTik agent. This page will refresh automatically.",
                request.tenant,
                live=_agent_is_fresh(request.tenant),
            )
            payload["refresh_queued"] = bool(queued.get("success"))
            payload["router_command_id"] = queued.get("command_id") or ""
            return ok(payload, 202)
        return ok(_limited_router_status_payload(
            snapshot,
            assignments,
            "outbound_https_connector" if connector_mode else "agent_report",
            "Showing the latest configuration reported by the secure outbound router connector." if connector_mode else "Showing the latest configuration reported by the linked MikroTik agent.",
            request.tenant,
            live=_agent_is_fresh(request.tenant),
        ))
    return ok({"message": "Live physical port discovery requires reachable RouterOS API-SSL credentials. Run the provisioning command again."}, 503)


@csrf_exempt
@api_view(["POST"])
@tenant_required
def router_ports(request):
    if not has_mikrotik_credentials(request.tenant) and not _router_is_agent_linked(request.tenant):
        return ok({"message": "Run the MikroTik provisioning command before assigning router ports"}, 400)
    data = body(request)
    requested_interfaces = data.get("interfaces")
    if requested_interfaces is None:
        requested_interfaces = [data.get("interface")]
    if not isinstance(requested_interfaces, list):
        return ok({"message": "Interfaces must be a list of router port names"}, 400)
    interface_names = list(dict.fromkeys(str(name or "").strip() for name in requested_interfaces if str(name or "").strip()))
    if not interface_names or len(interface_names) > 32:
        return ok({"message": "Select between 1 and 32 router ports"}, 400)
    service_type = str(data.get("service_type") or "").strip().lower()
    profile_name = str(data.get("profile") or "default").strip() or "default"
    if service_type not in {"pppoe", "hotspot", "both"}:
        return ok({"message": "Port service must be PPPoE, Hotspot, or both"}, 400)
    wan_interface = str(request.tenant.get("mikrotik_wan_interface") or "ether1").strip()
    # A linked agent is the fallback when the direct binary API is not
    # available.  Do not needlessly wait for its next poll when the dashboard
    # can reach RouterOS directly, including for a port that needs both
    # services.
    if _router_is_agent_linked(request.tenant) and (_uses_outbound_router_connector(request.tenant) or not has_mikrotik_credentials(request.tenant)):
        eligible_interfaces = []
        results = []
        for interface_name in interface_names:
            if interface_name == wan_interface or interface_name.lower() == "ether1":
                results.append({"interface": interface_name, "success": False, "message": f"{interface_name} looks like the WAN/uplink port. Choose a customer LAN port instead."})
                continue
            eligible_interfaces.append(interface_name)
        if eligible_interfaces:
            response = _queue_router_ports_command(request, eligible_interfaces, service_type, profile_name)
            result_data = getattr(response, "data", {})
            queued_ok = bool(result_data.get("success"))
            results.extend({"interface": name, "success": queued_ok, "queued": bool(result_data.get("queued")), "message": result_data.get("message")} for name in eligible_interfaces)
            if queued_ok:
                request.tenant["router_port_assignments"] = result_data.get("assignments") or request.tenant.get("router_port_assignments") or {}
        assignments = dict(request.tenant.get("router_port_assignments") or {})
        succeeded = [item for item in results if item.get("success")]
        failures = [item for item in results if not item.get("success")]
        if len(interface_names) == 1:
            item = results[0]
            if not item["success"]:
                return ok({"message": item.get("message") or "Unable to assign router port"}, 400)
            return ok({"success": True, "queued": item.get("queued", False), "message": item.get("message"), "assignments": assignments})
        return ok({
            "success": bool(succeeded),
            "message": f"{len(succeeded)} of {len(interface_names)} ports assigned; {len(failures)} failed.",
            "results": results,
            "assignments": assignments,
        }, 200 if succeeded else 400)

    results = []
    for interface_name in interface_names:
        port_service = service_type
        port_profile = profile_name
        if interface_name == wan_interface or interface_name.lower() == "ether1":
            results.append({"interface": interface_name, "success": False, "message": f"{interface_name} looks like the WAN/uplink port. Choose a customer LAN port instead."})
            continue
        if port_service in {"pppoe", "both"} and interface_name.lower().startswith(("wlan", "wifi", "wireless")):
            port_service = "hotspot"
            port_profile = "Expressnet-profile"
        if _router_is_agent_linked(request.tenant) and (_uses_outbound_router_connector(request.tenant) or not has_mikrotik_credentials(request.tenant)):
            response = _queue_router_port_command(request, interface_name, port_service, port_profile)
            result_data = getattr(response, "data", {})
            success = bool(result_data.get("success"))
            results.append({"interface": interface_name, "success": success, "queued": bool(result_data.get("queued")), "message": result_data.get("message")})
            if success:
                request.tenant["router_port_assignments"] = result_data.get("assignments") or request.tenant.get("router_port_assignments") or {}
            continue
        try:
            logger.info("Router port assignment using direct RouterOS API tenant=%s interface=%s", request.tenant["id"], interface_name)
            if port_service == "both":
                # configure_router_port deliberately accepts one service at a
                # time. Applying the two idempotent configurations through
                # the binary API makes a wired "both" port immediate instead
                # of artificially queueing it for the agent.
                pppoe_result = configure_router_port(
                    request.tenant,
                    interface_name,
                    "pppoe",
                    port_profile,
                    base_url=public_base_url(request).rstrip("/"),
                )
                hotspot_result = configure_router_port(
                    request.tenant,
                    interface_name,
                    "hotspot",
                    "Expressnet-profile",
                    base_url=public_base_url(request).rstrip("/"),
                )
                result = {
                    **hotspot_result,
                    "service_type": "both",
                    "pppoe": pppoe_result,
                    "hotspot": hotspot_result,
                }
            else:
                result = configure_router_port(request.tenant, interface_name, port_service, port_profile, base_url=public_base_url(request).rstrip("/"))
            assignments = dict(request.tenant.get("router_port_assignments") or {})
            assignments[interface_name] = {
                "service_type": port_service,
                "profile": result.get("profile") or port_profile,
                "portal_url": result.get("portal_url"),
                "updated_at": iso_now(),
                "status": "applied",
            }
            ref(f"tenants/{request.tenant['id']}").update({"router_port_assignments": assignments})
            request.tenant["router_port_assignments"] = assignments
            results.append({"interface": interface_name, "success": True, "queued": False, "result": result})
        except (TimeoutError, OSError, RouterOSAPIError) as exc:
            failure_message = f"Direct RouterOS API assignment failed: {exc}"
            _record_port_assignment_failure(request, interface_name, port_service, port_profile, failure_message)
            logger.warning("Direct RouterOS API assignment failed tenant=%s interface=%s error=%s", request.tenant["id"], interface_name, exc)
            results.append({"interface": interface_name, "success": False, "queued": False, "message": failure_message})
        except Exception as exc:
            failure_message = f"Direct RouterOS API assignment failed: {exc}"
            _record_port_assignment_failure(request, interface_name, port_service, port_profile, failure_message)
            logger.warning("Direct RouterOS API assignment failed tenant=%s interface=%s error=%s", request.tenant["id"], interface_name, exc)
            results.append({"interface": interface_name, "success": False, "queued": False, "message": failure_message})

    assignments = dict(request.tenant.get("router_port_assignments") or {})
    succeeded = [item for item in results if item.get("success")]
    failures = [item for item in results if not item.get("success")]
    if len(interface_names) == 1:
        item = results[0]
        if not item["success"]:
            return ok({"message": item.get("message") or "Unable to assign router port"}, 400)
        return ok({"success": True, "queued": item.get("queued", False), "message": item.get("message") or f"{item['interface']} assigned to {service_type.upper()}", "result": item.get("result"), "assignments": assignments})
    return ok({
        "success": bool(succeeded),
        "message": f"{len(succeeded)} of {len(interface_names)} ports assigned; {len(failures)} failed.",
        "results": results,
        "assignments": assignments,
    }, 200 if succeeded else 400)

def _queue_router_port_command(request, interface_name, service_type, profile_name, failure_message=""):
    return _queue_router_ports_command(request, [interface_name], service_type, profile_name, failure_message=failure_message)


def _record_port_assignment_failure(request, interface_name, service_type, profile_name, message):
    assignments = dict(request.tenant.get("router_port_assignments") or {})
    assignment = assignments.get(interface_name) or {}
    assignment.update({
        "service_type": assignment.get("service_type") or service_type,
        "profile": assignment.get("profile") or profile_name,
        "bridge": assignment.get("bridge") or mikrotik_managed_bridge_name(request.tenant),
        "status": "failed",
        "message": str(message)[:500],
        "updated_at": iso_now(),
    })
    assignments[interface_name] = assignment
    ref(f"tenants/{request.tenant['id']}").update({"router_port_assignments": assignments})
    request.tenant["router_port_assignments"] = assignments


def _repair_legacy_router_port_script(script):
    """Make port removal safe in commands queued before the RouterOS fix.

    The command payload is persisted before the router polls.  Repairing it
    when it is delivered lets existing "Pending confirmation" assignments
    retry successfully without asking the tenant to select every port again.
    """
    return re.sub(
        r'/interface bridge port remove \[find interface="([^"\\]+)"\];',
        r':do { /interface bridge port remove [find interface="\1"] } on-error={};',
        str(script or ""),
    )


def _portal_bootstrap_ips(tenant, portal_host):
    """Return explicit public portal IPs for RouterOS pre-auth bootstrap.

    RouterOS keeps the FQDN address-list entry refreshed after it has working
    DNS. These optional addresses only cover first contact after WAN/DNS
    recovery, when an unauthenticated customer must still reach the captive
    portal. They are configuration, not a synchronous DNS lookup, so command
    generation can never stall on a resolver outage.
    """
    tenant = tenant or {}
    extra = tenant.get("extra") or {}
    configured = (
        tenant.get("captive_portal_bootstrap_ips")
        or (extra.get("captive_portal_bootstrap_ips") if isinstance(extra, dict) else None)
        or getattr(settings, "CAPTIVE_PORTAL_BOOTSTRAP_IPS", "")
        or os.getenv("CAPTIVE_PORTAL_BOOTSTRAP_IPS", "")
    )
    values = configured if isinstance(configured, (list, tuple, set)) else str(configured or "").split(",")
    addresses = []
    for value in values:
        try:
            address = ipaddress.ip_address(str(value).strip())
        except ValueError:
            continue
        if address.version == 4 and address.is_global and str(address) not in addresses:
            addresses.append(str(address))
    return addresses


def _current_portal_ipv4s(tenant, portal_host):
    """Return safe, current IPv4 addresses for the hosted captive portal.

    A Hotspot client has no general internet access before login.  It cannot
    depend on the router resolving the portal hostname at that point, and a
    Railway edge address is not permanent.  Resolve it server-side and cache
    the result briefly, then send only literal, global IPv4 addresses to the
    router agent.  A DNS outage here preserves any configured bootstrap IPs
    instead of breaking an already-working portal path.
    """
    addresses = _portal_bootstrap_ips(tenant, portal_host)
    hostname = str(portal_host or "").strip().lower()
    if not hostname:
        return addresses
    cache_key = f"captive-portal-ipv4:{hashlib.sha256(hostname.encode()).hexdigest()[:24]}"
    resolved = None
    try:
        resolved = cache.get(cache_key)
    except Exception:
        logger.warning("Could not read captive portal DNS cache", exc_info=True)
    if not isinstance(resolved, (list, tuple)):
        try:
            resolved = sorted({
                item[4][0]
                for item in socket.getaddrinfo(hostname, 443, socket.AF_INET, socket.SOCK_STREAM)
                if item and item[4]
            })
            try:
                cache.set(cache_key, resolved, timeout=300)
            except Exception:
                logger.warning("Could not write captive portal DNS cache", exc_info=True)
        except OSError:
            logger.warning("Could not resolve captive portal host=%s", hostname)
            resolved = []
    for value in resolved:
        try:
            address = ipaddress.ip_address(str(value).strip())
        except ValueError:
            continue
        if address.version == 4 and address.is_global and str(address) not in addresses:
            addresses.append(str(address))
    return addresses


def _agent_captive_portal_connectivity_script(tenant, base_url, bridge_name=""):
    """Keep the small pre-login path alive without full router provisioning.

    This intentionally touches only records owned by the billing agent.  It
    does not move ports, restart Hotspot, download portal files, or alter
    customer accounts.  Therefore it is safe to deliver from an idle agent
    poll and fixes clients that otherwise see only "No internet" before the
    captive redirect can open.
    """
    portal_url = captive_portal_url(tenant, base_url)
    portal_host = urlparse(portal_url).hostname or ""
    portal_ips = _current_portal_ipv4s(tenant, portal_host)
    if not portal_host or not portal_ips:
        return ""
    # The dashboard host can have a different Railway edge address from the
    # captive portal. Allow only this tenant's hostname before login.
    base_domain = str(getattr(settings, "TENANT_BASE_DOMAIN", "") or os.getenv("TENANT_BASE_DOMAIN") or os.getenv("PUBLIC_BASE_DOMAIN") or "").strip()
    base_host = urlparse(base_domain if "://" in base_domain else "https://" + base_domain).hostname if base_domain else urlparse(base_url).hostname
    tenant_label = tenant_subdomain_label(tenant or {})
    tenant_host = f"{tenant_label}.{base_host}" if tenant_label and base_host else ""
    tenant_ips = _current_portal_ipv4s(tenant, tenant_host) if tenant_host and tenant_host != portal_host else []
    try:
        customer_network = _router_lan_config(tenant).get("lan_network") or "192.168.88.0/24"
    except ValueError:
        customer_network = "192.168.88.0/24"
    host = _rsc_escape(portal_host)
    network = _rsc_escape(customer_network)
    bridge = _rsc_escape(bridge_name)
    lines = [
        # Replace only our old static record.  The fresh server-side lookup
        # avoids depending on RouterOS DNS while the customer is unauthenticated.
        ':do { /ip dns static remove [find comment="billing-saas captive portal dns"] } on-error={};',
        ':do { /ip dns static remove [find comment="billing-saas captive portal dynamic dns"] } on-error={};',
        ':do { /ip hotspot walled-garden ip remove [find comment="billing-saas captive portal dynamic IP"] } on-error={};',
        ':do { /ip firewall filter remove [find comment~"billing-saas allow captive portal dynamic"] } on-error={};',
        ':do { /ip firewall filter remove [find comment~"billing-saas allow captive portal bridge dynamic"] } on-error={};',
        ':do { /ip hotspot walled-garden ip remove [find comment="billing-saas tenant portal dynamic IP"] } on-error={};',
        ':do { /ip firewall filter remove [find comment~"billing-saas tenant portal forward"] } on-error={};',
    ]
    if bridge:
        # A port move intentionally keeps the customer bridge outside the
        # operator LAN list.  Recreate only the local services Hotspot needs
        # before authentication.  Without these permits a phone can receive
        # DHCP but its DNS or Hotspot interception request is dropped by the
        # stock ``drop all not coming from LAN`` input rule.
        lines.extend((
            ':do { /ip dns set allow-remote-requests=yes } on-error={};',
            ':do { /ip firewall raw remove [find comment~"Expressnet-hotspot"] } on-error={};',
            ':do { /ip firewall filter remove [find comment="billing-saas captive portal client dns"] } on-error={};',
            f':do {{ /ip firewall filter add chain=input action=accept in-interface="{bridge}" protocol=udp dst-port=53 place-before=[find comment="defconf: drop all not coming from LAN"] comment="billing-saas captive portal client dns" }} on-error={{ /ip firewall filter add chain=input action=accept in-interface="{bridge}" protocol=udp dst-port=53 comment="billing-saas captive portal client dns" }};',
            f':do {{ /ip firewall filter add chain=input action=accept in-interface="{bridge}" protocol=tcp dst-port=53 place-before=[find comment="defconf: drop all not coming from LAN"] comment="billing-saas captive portal client dns" }} on-error={{ /ip firewall filter add chain=input action=accept in-interface="{bridge}" protocol=tcp dst-port=53 comment="billing-saas captive portal client dns" }};',
            ':do { /ip firewall filter remove [find comment="billing-saas captive portal hotspot proxy"] } on-error={};',
            f':do {{ /ip firewall filter add chain=input action=accept in-interface="{bridge}" protocol=tcp dst-port=80,443,64872-64875 place-before=[find comment="defconf: drop all not coming from LAN"] comment="billing-saas captive portal hotspot proxy" }} on-error={{ /ip firewall filter add chain=input action=accept in-interface="{bridge}" protocol=tcp dst-port=80,443,64872-64875 comment="billing-saas captive portal hotspot proxy" }};',
        ))
    for address in tenant_ips:
        ip = _rsc_escape(address)
        for port in (80, 443):
            lines.append(f':do {{ /ip hotspot walled-garden ip add action=accept dst-address="{ip}" protocol=tcp dst-port={port} comment="billing-saas tenant portal dynamic IP" }} on-error={{}};')
            lines.append(f':do {{ /ip firewall filter add chain=forward action=accept src-address="{network}" dst-address="{ip}" protocol=tcp dst-port={port} place-before=0 comment="billing-saas tenant portal forward {port}" }} on-error={{ /ip firewall filter add chain=forward action=accept src-address="{network}" dst-address="{ip}" protocol=tcp dst-port={port} comment="billing-saas tenant portal forward {port}" }};')
    for address in portal_ips:
        ip = _rsc_escape(address)
        lines.extend((
            f':do {{ /ip dns static add name="{host}" address="{ip}" comment="billing-saas captive portal dynamic dns" }} on-error={{}};',
            f':do {{ /ip hotspot walled-garden ip add action=accept dst-address="{ip}" protocol=tcp dst-port=80 comment="billing-saas captive portal dynamic IP" }} on-error={{}};',
            f':do {{ /ip hotspot walled-garden ip add action=accept dst-address="{ip}" protocol=tcp dst-port=443 comment="billing-saas captive portal dynamic IP" }} on-error={{}};',
            f':do {{ /ip firewall filter add chain=forward action=accept src-address="{network}" dst-address="{ip}" protocol=tcp dst-port=80 place-before=0 comment="billing-saas allow captive portal dynamic 80" }} on-error={{ /ip firewall filter add chain=forward action=accept src-address="{network}" dst-address="{ip}" protocol=tcp dst-port=80 comment="billing-saas allow captive portal dynamic 80" }};',
            f':do {{ /ip firewall filter add chain=forward action=accept src-address="{network}" dst-address="{ip}" protocol=tcp dst-port=443 place-before=0 comment="billing-saas allow captive portal dynamic 443" }} on-error={{ /ip firewall filter add chain=forward action=accept src-address="{network}" dst-address="{ip}" protocol=tcp dst-port=443 comment="billing-saas allow captive portal dynamic 443" }};',
        ))
        if bridge:
            lines.extend((
                f':do {{ /ip firewall filter add chain=forward action=accept in-interface="{bridge}" dst-address="{ip}" protocol=tcp dst-port=80 place-before=0 comment="billing-saas allow captive portal bridge dynamic 80" }} on-error={{ /ip firewall filter add chain=forward action=accept in-interface="{bridge}" dst-address="{ip}" protocol=tcp dst-port=80 comment="billing-saas allow captive portal bridge dynamic 80" }};',
                f':do {{ /ip firewall filter add chain=forward action=accept in-interface="{bridge}" dst-address="{ip}" protocol=tcp dst-port=443 place-before=0 comment="billing-saas allow captive portal bridge dynamic 443" }} on-error={{ /ip firewall filter add chain=forward action=accept in-interface="{bridge}" dst-address="{ip}" protocol=tcp dst-port=443 comment="billing-saas allow captive portal bridge dynamic 443" }};',
            ))
    return "\n".join(lines)


def _agent_hotspot_redirect_setup(portal_url, bridge_name="", tenant=None):
    """Return the small, import-safe part of captive setup needed by agents.

    The full provisioning command writes every Hotspot page, but an agent-only
    router can receive a port assignment without that command ever running.
    In that case DHCP and a Hotspot server exist, yet RouterOS serves its
    default login page (or simply reports no internet) because the custom
    login page and walled-garden entry are absent.  ``login.html`` is the page
    that handles unauthenticated interception.  Install a compact local page
    instead of downloading it during repair: a transient fetch timeout can
    otherwise leave RouterOS serving an empty captive-browser page.
    """
    portal_url = str(portal_url or "").strip()
    parsed = urlparse(portal_url)
    if not portal_url or parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return []
    host = _rsc_escape(parsed.hostname)
    bridge = _rsc_escape(bridge_name)
    # RouterOS normally refreshes FQDN address-list entries itself. Some
    # older agents/routers, however, leave that entry unresolved during WAN
    # or DNS recovery, so the first unauthenticated HTTPS connection simply
    # times out. Include the currently public IPv4 addresses as a narrow
    # bootstrap allowance too. The FQDN entry remains for future IP changes.
    portal_ips = _portal_bootstrap_ips(tenant, parsed.hostname)
    try:
        customer_network = _router_lan_config(tenant).get("lan_network")
    except ValueError:
        customer_network = "192.168.88.0/24"
    customer_network = _rsc_escape(customer_network)
    redirect_target = hotspot_portal_target(
        portal_url,
        "ip=$(ip)&mac=$(mac)&router_ip=$(server-address)&link_login=$(link-login)&dst=$(link-orig)",
    )
    # Keep the emergency HTML and the RouterOS command deliberately small.
    # Agent imports are one-line .rsc commands, and the prior full-page
    # download/retry command was large enough to fail parsing on RB951 units.
    local_login = (
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<meta http-equiv=refresh content='0;url={html.escape(redirect_target, quote=True)}'>"
        "<title>Opening internet packages</title><p>Opening internet packages...</p>"
    )
    escaped_login = _rsc_escape(local_login)
    local_login_script = (
        f':local billingHotspotLogin "{escaped_login}"; '
        ':local billingHotspotLoginId [/file find name="Expressnet-hotspot/login.html"]; '
        ':if ([:len $billingHotspotLoginId] > 0) do={ '
        ':do { /file set $billingHotspotLoginId contents=$billingHotspotLogin } on-error={} '
        '} else={ :do { /file add name="Expressnet-hotspot/login.html" contents=$billingHotspotLogin } on-error={} }; '
        ':local billingFlashLoginId [/file find name="flash/Expressnet-hotspot/login.html"]; '
        ':if ([:len $billingFlashLoginId] > 0) do={ '
        ':do { /file set $billingFlashLoginId contents=$billingHotspotLogin } on-error={} '
        '} else={ :do { /file add name="flash/Expressnet-hotspot/login.html" contents=$billingHotspotLogin } on-error={} }; '
    )
    rules = [
        # A port move is deliberately separate from service setup.  Still,
        # the portal repair must make the existing managed Hotspot serve the
        # local redirect page; otherwise RouterOS can retain a default
        # profile directory after a restore and never open the tenant portal.
        ':do { /ip hotspot profile set [find name="Expressnet-profile"] html-directory=Expressnet-hotspot } on-error={};',
        f':do {{ /ip hotspot set [find name="Expressnet-hotspot"] interface="{bridge}" profile=Expressnet-profile disabled=no }} on-error={{}};' if bridge else '',
        ':do { /ip dns static remove [find comment="billing-saas captive portal redirect dns"] } on-error={};',
        f':do {{ /ip hotspot walled-garden add action=allow dst-host="{host}" comment="billing-saas captive portal access" }} on-error={{}};',
        # Hotspot's dst-host rule handles the authentication bypass.  Add an
        # FQDN address list and a narrow forward permit too: customer bridges
        # are intentionally outside the router's LAN list and otherwise a
        # default forward drop can time out the redirected HTTPS request.
        f':do {{ /ip firewall address-list add list=Expressnet-portal-ips address="{host}" comment="billing-saas captive portal access" }} on-error={{}};',
        ':do { /ip hotspot walled-garden ip remove [find comment="billing-saas captive portal access"] } on-error={};',
        ':do { /ip hotspot walled-garden ip remove [find comment="billing-saas captive portal bootstrap IP"] } on-error={};',
        ':do { /ip firewall filter remove [find comment="billing-saas allow captive portal 80"] } on-error={};',
        ':do { /ip firewall filter remove [find comment="billing-saas allow captive portal 443"] } on-error={};',
        ':do { /ip firewall filter remove [find comment~"billing-saas allow captive portal bootstrap"] } on-error={};',
        ':do { /ip hotspot walled-garden ip add action=accept dst-address-list=Expressnet-portal-ips protocol=tcp dst-port=80 comment="billing-saas captive portal access" } on-error={};',
        ':do { /ip hotspot walled-garden ip add action=accept dst-address-list=Expressnet-portal-ips protocol=tcp dst-port=443 comment="billing-saas captive portal access" } on-error={};',
    ]
    for address in portal_ips:
        escaped_address = _rsc_escape(address)
        rules.extend([
            f':do {{ /ip dns static add name="{host}" address="{escaped_address}" comment="billing-saas captive portal redirect dns" }} on-error={{}};',
            f':do {{ /ip firewall address-list add list=Expressnet-portal-ips address="{escaped_address}" '
            'comment="billing-saas captive portal bootstrap IP" }} on-error={};',
            # Do not depend on the router resolving its FQDN address list on
            # the first customer request. A literal walled-garden entry and a
            # first-position forward rule keep only this portal HTTPS path
            # open while the client remains unauthenticated.
            f':do {{ /ip hotspot walled-garden ip add action=accept dst-address="{escaped_address}" protocol=tcp dst-port=80 comment="billing-saas captive portal bootstrap IP" }} on-error={{}};',
            f':do {{ /ip hotspot walled-garden ip add action=accept dst-address="{escaped_address}" protocol=tcp dst-port=443 comment="billing-saas captive portal bootstrap IP" }} on-error={{}};',
            f':do {{ /ip firewall filter add chain=forward action=accept src-address="{customer_network}" dst-address="{escaped_address}" protocol=tcp dst-port=80 place-before=0 comment="billing-saas allow captive portal bootstrap 80" }} on-error={{ /ip firewall filter add chain=forward action=accept src-address="{customer_network}" dst-address="{escaped_address}" protocol=tcp dst-port=80 comment="billing-saas allow captive portal bootstrap 80" }};',
            f':do {{ /ip firewall filter add chain=forward action=accept src-address="{customer_network}" dst-address="{escaped_address}" protocol=tcp dst-port=443 place-before=0 comment="billing-saas allow captive portal bootstrap 443" }} on-error={{ /ip firewall filter add chain=forward action=accept src-address="{customer_network}" dst-address="{escaped_address}" protocol=tcp dst-port=443 comment="billing-saas allow captive portal bootstrap 443" }};',
        ])
    if bridge:
        rules.extend([
            f':do {{ /ip firewall filter add chain=forward action=accept in-interface="{bridge}" dst-address-list=Expressnet-portal-ips protocol=tcp dst-port=80 place-before=[find comment="defconf: drop all not coming from LAN"] comment="billing-saas allow captive portal 80" }} on-error={{ /ip firewall filter add chain=forward action=accept in-interface="{bridge}" dst-address-list=Expressnet-portal-ips protocol=tcp dst-port=80 comment="billing-saas allow captive portal 80" }};',
            f':do {{ /ip firewall filter add chain=forward action=accept in-interface="{bridge}" dst-address-list=Expressnet-portal-ips protocol=tcp dst-port=443 place-before=[find comment="defconf: drop all not coming from LAN"] comment="billing-saas allow captive portal 443" }} on-error={{ /ip firewall filter add chain=forward action=accept in-interface="{bridge}" dst-address-list=Expressnet-portal-ips protocol=tcp dst-port=443 comment="billing-saas allow captive portal 443" }};',
        ])
    rules.append(local_login_script)
    return rules


def _agent_hotspot_redirect_repair_script(portal_url, bridge_name="", tenant=None):
    """Return the smallest parser-safe recovery for an existing Hotspot.

    This is intentionally distinct from the normal service setup.  A repair
    runs in a fetched RouterOS script, where a long nested ``:local``/``:if``
    block can prevent the acknowledgement line from being reached on older
    routers.  Every statement below is independent and it never changes a
    bridge port, DHCP lease, customer account, or Hotspot session.
    """
    portal_url = str(portal_url or "").strip()
    parsed = urlparse(portal_url)
    if not portal_url or parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return []
    host = _rsc_escape(parsed.hostname)
    bridge = _rsc_escape(bridge_name)
    redirect_target = hotspot_portal_target(
        portal_url,
        "ip=$(ip)&mac=$(mac)&router_ip=$(server-address)&link_login=$(link-login)&dst=$(link-orig)",
    )
    login = _rsc_escape(
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<meta http-equiv=refresh content='0;url={html.escape(redirect_target, quote=True)}'>"
        "<title>Opening internet packages</title><p>Opening internet packages...</p>"
    )
    lines = [
        ':do { /ip hotspot profile set [find name="Expressnet-profile"] html-directory=Expressnet-hotspot } on-error={};',
        f':do {{ /ip hotspot set [find name="Expressnet-hotspot"] interface="{bridge}" profile=Expressnet-profile disabled=no }} on-error={{}};' if bridge else '',
        f':do {{ /file set [find name="Expressnet-hotspot/login.html"] contents="{login}" }} on-error={{}};',
        f':do {{ /file add name="Expressnet-hotspot/login.html" contents="{login}" }} on-error={{}};',
        f':do {{ /file set [find name="flash/Expressnet-hotspot/login.html"] contents="{login}" }} on-error={{}};',
        f':do {{ /file add name="flash/Expressnet-hotspot/login.html" contents="{login}" }} on-error={{}};',
        f':do {{ /ip hotspot walled-garden add action=allow dst-host="{host}" comment="billing-saas captive portal access" }} on-error={{}};',
        ':do { /ip dns static remove [find comment="billing-saas captive portal redirect dns"] } on-error={};',
    ]
    for address in _portal_bootstrap_ips(tenant, parsed.hostname):
        ip = _rsc_escape(address)
        lines.extend((
            f':do {{ /ip dns static add name="{host}" address="{ip}" comment="billing-saas captive portal redirect dns" }} on-error={{}};',
            f':do {{ /ip hotspot walled-garden ip add action=accept dst-address="{ip}" protocol=tcp dst-port=80 comment="billing-saas captive portal bootstrap IP" }} on-error={{}};',
            f':do {{ /ip hotspot walled-garden ip add action=accept dst-address="{ip}" protocol=tcp dst-port=443 comment="billing-saas captive portal bootstrap IP" }} on-error={{}};',
        ))
    return [line for line in lines if line]


def _queue_agent_captive_portal_repair(tenant_id, tenant, base_url):
    """Queue a safe periodic repair for agent-managed customer ports."""
    forced_tenants = {
        value.strip()
        for value in str(os.getenv("ROUTER_AGENT_FORCE_PORTAL_REPAIR_TENANTS", "")).split(",")
        if value.strip()
    }
    force_existing_bridge = str(tenant_id) in forced_tenants
    assignments = (tenant or {}).get("router_port_assignments") or {}
    interfaces = [
        str(name)
        for name, assignment in assignments.items()
        if isinstance(assignment, dict)
        and str(assignment.get("service_type") or "").lower() in {"pppoe", "hotspot", "both"}
        and str(assignment.get("status") or "").lower() == "applied"
    ]
    hotspot_assigned = any(
        isinstance(assignment, dict)
        and str(assignment.get("service_type") or "").lower() in {"hotspot", "both"}
        and str(assignment.get("status") or "").lower() == "applied"
        for assignment in assignments.values()
    )
    snapshot = ((tenant or {}).get("extra") or {}).get("mikrotik_router_snapshot") or {}
    snapshot_hotspots = (snapshot.get("hotspot_servers") if isinstance(snapshot, dict) else None) or []
    snapshot_bridge = next(
        (
            str(server.get("interface") or "").strip()
            for server in snapshot_hotspots
            if isinstance(server, dict) and str(server.get("interface") or "").strip()
        ),
        "",
    )
    # Router resets or an interrupted provisioning run can leave the Hotspot
    # active while the dashboard has no applied port record. Its agent must
    # still receive the portal-host repair; otherwise it keeps redirecting to
    # the retired hostname forever.
    if not interfaces and not snapshot_bridge and not force_existing_bridge:
        return False
    repaired_at = str((tenant or {}).get("mikrotik_captive_portal_repair_queued_at") or "")
    try:
        repaired_time = datetime.fromisoformat(repaired_at.replace("Z", "+00:00"))
        if timezone.is_naive(repaired_time):
            repaired_time = timezone.make_aware(repaired_time, timezone.get_current_timezone())
        if repaired_time > timezone.now() - timedelta(minutes=5):
            return False
    except (TypeError, ValueError):
        pass
    bridge = next(
        (
            str(assignment.get("bridge") or "").strip()
            for assignment in assignments.values()
            if isinstance(assignment, dict) and assignment.get("bridge")
        ),
        snapshot_bridge or mikrotik_managed_bridge_name(tenant),
    )
    portal_url = captive_portal_url({"id": tenant_id, **tenant}, base_url)
    # Keep the emergency repair small enough for RouterOS' fetched .rsc parser.
    # The previous full Hotspot rebuild could be delivered but never reach its
    # acknowledgement on smaller routers. Idle polling already maintains the
    # precise walled-garden rules; add only the customer subnet masquerade
    # needed for the browser's pre-login HTTPS flow.
    try:
        customer_network = _router_lan_config(tenant).get("lan_network") or "192.168.88.0/24"
    except ValueError:
        customer_network = "192.168.88.0/24"
    script_parts = [
        # This repair intentionally does not change bridge membership or an
        # assigned interface.  It restores only the local Hotspot redirect,
        # the managed Hotspot profile and the narrow pre-login portal route.
        *_agent_hotspot_redirect_repair_script(portal_url, bridge, tenant=tenant),
        f':do {{ /ip firewall nat add chain=srcnat src-address="{_rsc_escape(customer_network)}" action=masquerade comment="billing-saas captive portal masquerade" }} on-error={{}};',
    ]
    script = "\n".join(part for part in script_parts if part)
    if not script:
        return False
    _queue_router_command_for_tenant(
        tenant_id,
        {
            "type": "repair_captive_portal",
            "priority": "captive_portal",
            "interfaces": interfaces,
            "service_type": "hotspot",
            "bridge": bridge,
            "portal_url": portal_url,
            "script": script,
            # A router can have a second scheduler run during a deployment.
            # Deduplicate inside the row-locked queue so those overlapping
            # polls cannot deliver the same repair twice.
            "dedupe_key": "captive-portal-repair",
        },
        tenant,
    )
    ref(f"tenants/{tenant_id}").update({"mikrotik_captive_portal_repair_queued_at": iso_now()})
    logger.info("Queued captive portal repair tenant=%s interfaces=%s", tenant_id, ",".join(interfaces))
    return True


def _queue_agent_hotspot_baseline_repair(tenant_id, tenant, base_url):
    """Queue one service-baseline repair after a safe bridge-port move."""
    if str((tenant or {}).get("mikrotik_hotspot_baseline_revision") or "") == HOTSPOT_AGENT_BASELINE_REVISION:
        return False
    commands = (tenant or {}).get("pending_router_commands") or []
    if any(
        command.get("type") == "repair_hotspot_baseline"
        and command.get("status") in {"pending", "delivered"}
        for command in commands
    ):
        return False
    assignments = (tenant or {}).get("router_port_assignments") or {}
    assigned = [
        (str(name), assignment)
        for name, assignment in assignments.items()
        if isinstance(assignment, dict)
        and str(assignment.get("service_type") or "").lower() in {"hotspot", "pppoe", "both"}
        # A bridge-only command can be acknowledged before the service exists.
        # Treat every non-failed assignment as repairable so an older
        # acknowledgement cannot suppress the corrective service baseline.
        and str(assignment.get("status") or "").lower() != "failed"
    ]
    snapshot = ((tenant or {}).get("extra") or {}).get("mikrotik_router_snapshot") or {}
    snapshot_hotspots = (snapshot.get("hotspot_servers") if isinstance(snapshot, dict) else None) or []
    snapshot_bridge = next(
        (
            str(server.get("interface") or "").strip()
            for server in snapshot_hotspots
            if isinstance(server, dict) and str(server.get("interface") or "").strip()
        ),
        "",
    )
    forced_tenants = {
        value.strip()
        for value in str(os.getenv("ROUTER_AGENT_FORCE_HOTSPOT_BASELINE_TENANTS", "")).split(",")
        if value.strip()
    }
    force_existing_bridge = str(tenant_id) in forced_tenants
    if not assigned and not snapshot_bridge and not force_existing_bridge:
        return False
    interfaces = [name for name, _ in assigned]
    first_assignment = assigned[0][1] if assigned else {}
    bridge = str(first_assignment.get("bridge") or snapshot_bridge or mikrotik_managed_bridge_name(tenant)).strip()
    assigned_services = {
        str(assignment.get("service_type") or "").lower()
        for _, assignment in assigned
    }
    service_type = (
        "both" if force_existing_bridge or "both" in assigned_services or {"hotspot", "pppoe"}.issubset(assigned_services)
        else "pppoe" if "pppoe" in assigned_services
        else "hotspot"
    )
    profile = str(first_assignment.get("profile") or "default")
    portal_url = captive_portal_url({"id": tenant_id, **tenant}, base_url)
    script = _build_agent_port_service_script(
        interfaces,
        bridge,
        service_type,
        profile,
        tenant,
        portal_url,
    )
    if not script:
        return False
    _queue_router_command_for_tenant(
        tenant_id,
        {
            "type": "repair_hotspot_baseline",
            "priority": "captive_portal",
            "interfaces": interfaces,
            "service_type": service_type,
            "profile": profile,
            "bridge": bridge,
            "portal_url": portal_url,
            "hotspot_baseline_revision": HOTSPOT_AGENT_BASELINE_REVISION,
            "script": script,
        },
        tenant,
    )
    logger.info("Queued compact Hotspot baseline repair tenant=%s interfaces=%s", tenant_id, ",".join(interfaces))
    return True


def _router_hardening_script():
    """Safe RouterOS management-plane hardening for provisioned routers.

    Keep Winbox, SSH and the API available to the operator.  Customer bridges
    are already denied router input by the provisioning firewall; these rules
    remove factory services and L2 discovery paths that can otherwise expose
    the router to a customer segment.
    """
    return [
        ':do { /ip service set [find name=telnet] disabled=yes } on-error={};',
        ':do { /ip service set [find name=ftp] disabled=yes } on-error={};',
        ':do { /ip service set [find name=www] disabled=yes } on-error={};',
        ':do { /ip service set [find name=www-ssl] disabled=yes } on-error={};',
        ':do { /tool mac-server set allowed-interface-list=LAN } on-error={};',
        ':do { /tool mac-server mac-winbox set allowed-interface-list=LAN } on-error={};',
        ':do { /ip neighbor discovery-settings set discover-interface-list=LAN } on-error={};',
        ':do { /ip ssh set strong-crypto=yes } on-error={};',
        ':do { /ip settings set tcp-syncookies=yes } on-error={};',
    ]


def _build_agent_port_move_script(interface_names, bridge_name, service_type=""):
    """Build the small, acknowledgement-safe part of a port assignment.

    A RouterOS agent imports its response as an ``.rsc`` file. Combining
    bridge moves, DHCP, Hotspot files, firewall rules and Wi-Fi reconfiguration
    in one response can make an older RouterOS parser stop before it reaches
    the command acknowledgement. The Hotspot baseline is created by router
    provisioning; a later dashboard port assignment only needs this compact,
    idempotent bridge operation.
    """
    bridge = _rsc_escape(bridge_name or "Expressnet-bridge")
    names = list(dict.fromkeys(
        str(value or "").strip()
        for value in (interface_names or [])
        if str(value or "").strip()
    ))
    lines = [f':do {{ /interface bridge add name="{bridge}" comment="Created by Expressnet" }} on-error={{}};']
    for interface_name in names:
        port = _rsc_escape(interface_name)
        # Keep this intentionally limited to the bridge move. Wi-Fi setup,
        # DHCP, Hotspot pages and firewall repair have independent commands;
        # adding them here made RouterOS reject the whole agent response.
        lines.extend([
            f':do {{ /interface bridge port remove [find interface="{port}"] }} on-error={{}};',
            f':do {{ /interface bridge port add bridge="{bridge}" interface="{port}" horizon=1 disabled=no comment="billing-saas customer port" }} on-error={{}};',
        ])
    return "\n".join(lines)


def _build_agent_port_service_script(interface_names, bridge_name, service_type, profile_name, tenant, portal_url):
    """Build the import-safe service baseline for an agent-managed port.

    A bridge move alone is not a Hotspot configuration.  In particular it
    lets a DHCP client use the existing NAT route directly, which defeats the
    captive portal.  Keep this intentionally small (no file downloads and no
    broad firewall rewrites) so it can safely be imported by an RB951 agent.
    The normal idle poll owns the portal IP/walled-garden rules separately.
    """
    bridge = _rsc_escape(bridge_name or "Expressnet-bridge")
    tenant = tenant or {}
    service_type = str(service_type or "").lower().strip()
    hotspot_requested = service_type in {"hotspot", "both"}
    pppoe_requested = service_type in {"pppoe", "both"}
    try:
        lan_config = _router_lan_config(tenant)
    except ValueError:
        lan_config = {
            "lan_cidr": "192.168.88.1/24",
            "lan_gateway": "192.168.88.1",
            "lan_network": "192.168.88.0/24",
            "dhcp_pool": "192.168.88.2-192.168.88.254",
        }
    gateway = _rsc_escape(lan_config["lan_gateway"])
    cidr = _rsc_escape(lan_config["lan_cidr"])
    network = _rsc_escape(lan_config["lan_network"])
    pool_range = _rsc_escape(lan_config["dhcp_pool"])
    profile = _rsc_escape(profile_name or "default")
    lines = [_build_agent_port_move_script(interface_names, bridge)]

    if pppoe_requested:
        lines.append(
            f':local billingPppoe [/interface pppoe-server server find interface="{bridge}"]; '
            f':if ([:len $billingPppoe] > 0) do={{ /interface pppoe-server server set $billingPppoe service-name="Expressnet-pppoe" interface="{bridge}" default-profile="{profile}" authentication=pap,chap,mschap1,mschap2 one-session-per-host=yes disabled=no }} '
            f'else={{ /interface pppoe-server server add service-name="Expressnet-pppoe" interface="{bridge}" default-profile="{profile}" authentication=pap,chap,mschap1,mschap2 one-session-per-host=yes disabled=no }};'
        )

    if hotspot_requested:
        hotspot_dns_name = _rsc_escape(
            str(tenant.get("mikrotik_hotspot_dns_name") or "hot.spot").strip() or "hot.spot"
        )
        redirect_target = hotspot_portal_target(
            portal_url,
            "ip=$(ip)&mac=$(mac)&router_ip=$(server-address)&link_login=$(link-login)&dst=$(link-orig)",
        )
        login_html = (
            "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<meta http-equiv=refresh content='0;url={html.escape(redirect_target, quote=True)}'>"
            "<title>Opening internet packages</title><p>Opening internet packages...</p>"
        )
        login = _rsc_escape(login_html)
        lines.extend((
            ':do { /ip dns set allow-remote-requests=yes } on-error={};',
            f':do {{ /ip pool add name=Expressnet-pool ranges="{pool_range}" comment="IP Pool created by Expressnet" }} on-error={{}};',
            f':do {{ /ip pool set [find name=Expressnet-pool] ranges="{pool_range}" }} on-error={{}};',
            f':do {{ /ip address add address="{cidr}" interface="{bridge}" comment="Added by Expressnet" }} on-error={{ :do {{ /ip address set [find address="{cidr}"] interface="{bridge}" comment="Added by Expressnet" }} on-error={{}} }};',
            f':do {{ /ip dhcp-server add name=Expressnet-dhcp interface="{bridge}" address-pool=Expressnet-pool lease-time=4h disabled=no }} on-error={{}};',
            f':do {{ /ip dhcp-server set [find name=Expressnet-dhcp] interface="{bridge}" address-pool=Expressnet-pool lease-time=4h disabled=no }} on-error={{}};',
            f':do {{ /ip dhcp-server network add address="{network}" gateway="{gateway}" dns-server="{gateway}" }} on-error={{}};',
            f':do {{ /ip dhcp-server network set [find address="{network}"] gateway="{gateway}" dns-server="{gateway}" }} on-error={{}};',
            f':do {{ /ip hotspot profile add name=Expressnet-profile hotspot-address="{gateway}" dns-name="{hotspot_dns_name}" login-by=cookie,http-pap,trial,mac-cookie use-radius=no radius-accounting=no html-directory=Expressnet-hotspot }} on-error={{}};',
            f':do {{ /ip hotspot profile set [find name="Expressnet-profile"] hotspot-address="{gateway}" dns-name="{hotspot_dns_name}" login-by=cookie,http-pap,trial,mac-cookie use-radius=no radius-accounting=no html-directory=Expressnet-hotspot }} on-error={{}};',
            f':do {{ /ip hotspot add name=Expressnet-hotspot interface="{bridge}" address-pool=Expressnet-pool profile=Expressnet-profile disabled=no }} on-error={{}};',
            f':do {{ /ip hotspot set [find name="Expressnet-hotspot"] interface="{bridge}" address-pool=Expressnet-pool profile=Expressnet-profile disabled=no }} on-error={{}};',
            f':do {{ /file set [find name="Expressnet-hotspot/login.html"] contents="{login}" }} on-error={{ :do {{ /file add name="Expressnet-hotspot/login.html" contents="{login}" }} on-error={{}} }};',
            f':do {{ /file set [find name="flash/Expressnet-hotspot/login.html"] contents="{login}" }} on-error={{ :do {{ /file add name="flash/Expressnet-hotspot/login.html" contents="{login}" }} on-error={{}} }};',
            ':do { /ip firewall filter remove [find comment="billing-saas allow hotspot internet"] } on-error={};',
            f':do {{ /ip firewall filter add chain=forward action=accept in-interface="{bridge}" hotspot=auth comment="billing-saas allow hotspot internet" }} on-error={{}};',
            ':do { /ip firewall nat remove [find comment="billing-saas hotspot masquerade"] } on-error={};',
            f':do {{ /ip firewall nat add chain=srcnat src-address="{network}" action=masquerade comment="billing-saas hotspot masquerade" }} on-error={{}};',
        ))
    return "\n".join(line for line in lines if line)


def _build_agent_port_assignment_script(interface_names, bridge_name, service_type="", tenant=None, portal_url="", repair=False):
    """Return an idempotent agent script for a customer port assignment.

    This is imported by RouterOS as a .rsc file. It must therefore remain
    deliberately parser-conservative, with one complete operation per line.
    In addition to bridge membership, a
    Hotspot assignment repairs the Hotspot service on that bridge.  Moving a
    WLAN into the bridge alone gives clients DHCP but leaves them with "No
    internet" instead of a captive redirect.

    ``repair=True`` is the periodic health re-apply. It must never disconnect
    customers: it does not clear the wireless registration table and only adds
    a bridge port when it is missing, instead of removing and re-adding it.
    """
    bridge = _rsc_escape(bridge_name or "Expressnet-bridge")
    lines = [
        f':do {{ /interface bridge add name="{bridge}" comment="Created by Expressnet" }} on-error={{}};',
        # Upgrade existing agents too; otherwise routers provisioned before
        # the 10-second interval would retain their old 30-second scheduler.
        f':do {{ /system scheduler set [find name="billing-saas-agent"] interval={_agent_poll_interval()} }} on-error={{}};',
        # The customer bridge stays outside the operator LAN list.  Explicit
        # forwarding for PPP sessions and fixed-IP subscribers is therefore
        # required on routers using the stock defconf firewall.
        ':do { /ip firewall filter remove [find comment="billing-saas allow pppoe internet"] } on-error={};',
        ':do { /ip firewall filter add chain=forward action=accept in-interface-list=all-ppp comment="billing-saas allow pppoe internet" } on-error={};',
        ':do { /ip firewall filter remove [find comment="billing-saas allow static internet"] } on-error={};',
        ':do { /ip firewall filter add chain=forward action=accept src-address=172.30.0.0/16 comment="billing-saas allow static internet" } on-error={};',
        ':do { /ip firewall nat remove [find comment="billing-saas static masquerade"] } on-error={};',
        ':do { /ip firewall nat add chain=srcnat src-address=172.30.0.0/16 action=masquerade comment="billing-saas static masquerade" } on-error={};',
        ':do { /ip firewall nat remove [find comment="billing-saas pppoe masquerade"] } on-error={};',
        ':do { /ip firewall nat add chain=srcnat src-address=172.31.0.0/16 action=masquerade comment="billing-saas pppoe masquerade" } on-error={};',
        *_router_hardening_script(),
    ]
    hotspot_requested = str(service_type or "").lower() in {"hotspot", "both"}
    tenant = tenant or {}
    try:
        lan_config = _router_lan_config(tenant)
    except ValueError:
        # The main provisioning endpoint validates the configured LAN values.
        # Keep an already-linked agent recoverable even if a later settings
        # change contains an invalid value.
        lan_config = {
            "lan_cidr": "192.168.88.1/24",
            "lan_gateway": "192.168.88.1",
            "lan_network": "192.168.88.0/24",
            "dhcp_pool": "192.168.88.2-192.168.88.254",
        }
    hotspot_gateway = _rsc_escape(lan_config["lan_gateway"])
    hotspot_cidr = _rsc_escape(lan_config["lan_cidr"])
    hotspot_network = _rsc_escape(lan_config["lan_network"])
    hotspot_pool_range = _rsc_escape(lan_config["dhcp_pool"])
    hotspot_pool = "Expressnet-pool"
    hotspot_dns_name = _rsc_escape(str(tenant.get("mikrotik_hotspot_dns_name") or "hot.spot").strip() or "hot.spot")
    names = dict.fromkeys(
        str(value or "").strip()
        for value in (interface_names or [])
        if str(value or "").strip()
    )
    for interface_name in names:
        port = _rsc_escape(interface_name)
        wireless = str(interface_name or "").lower().startswith(("wlan", "wifi", "wireless"))
        lines.extend((
            f':do {{ /interface enable [find name="{port}"] }} on-error={{ :log warning "Billing SaaS: customer interface {port} was not found" }};',
        ))
        if wireless:
            ssid = _rsc_escape(str(tenant.get("business_name") or "Expressnet")[:32])
            # An assigned WLAN is always an open Expressnet access point. The
            # Hotspot portal, not a WPA key, controls customer access.
            lines.extend((
                f':do {{ /interface wireless security-profiles add name="billing-saas-open" mode=none authentication-types="" wpa-pre-shared-key="" wpa2-pre-shared-key="" supplicant-identity="billing-saas" }} on-error={{}};',
                f':do {{ /interface wireless security-profiles set [find name="billing-saas-open"] mode=none authentication-types="" wpa-pre-shared-key="" wpa2-pre-shared-key="" supplicant-identity="billing-saas" }} on-error={{}};',
                f':do {{ /interface wireless set [find name="{port}"] ssid="{ssid}" security-profile="billing-saas-open" default-forwarding=no disabled=no }} on-error={{}};',
                # RB951Ui-2Hn routers use the legacy wireless menu. Emitting
                # /interface wifi for wlan1 on RouterOS 7.12 aborts the entire
                # import before bridge membership can be changed.
            ))
            if not repair:
                lines.extend((
                    f':do {{ /interface wireless registration-table remove [find interface="{port}"] }} on-error={{}};',
                    f':log info "Billing SaaS: cleared WLAN security and reconnected clients on {port}";',
                ))
        if repair:
            lines.extend((
                f':if ([:len [/interface bridge port find interface="{port}" bridge="{bridge}"]] = 0) do={{ :do {{ /interface bridge port remove [find interface="{port}"] }} on-error={{}}; :do {{ /interface bridge port add bridge="{bridge}" interface="{port}" horizon=1 disabled=no comment="billing-saas customer port" }} on-error={{}} }};',
                f':do {{ /interface bridge port set [find interface="{port}" bridge="{bridge}"] horizon=1 disabled=no }} on-error={{}};',
            ))
        else:
            lines.extend((
                f':do {{ /interface bridge port remove [find interface="{port}"] }} on-error={{}};',
                f':do {{ /interface bridge port add bridge="{bridge}" interface="{port}" horizon=1 disabled=no comment="billing-saas customer port" }} on-error={{}};',
                f':do {{ /interface bridge port set [find interface="{port}" bridge="{bridge}"] horizon=1 disabled=no }} on-error={{}};',
                f':log info "Billing SaaS: assigned customer port {port} to {bridge}";',
            ))
    # With no assigned interface this is a harmless portal-file repair. Do
    # not move the factory LAN gateway to an empty customer bridge: doing so
    # takes Ether2 and the untouched production LAN offline.
    # A repair may be triggered from a router inventory that has lost its
    # historical assignment records. It must still restore the Hotspot
    # server, portal files and pre-auth firewall path on the known bridge;
    # moving interfaces is intentionally skipped when ``names`` is empty.
    if hotspot_requested and (names or repair):
        # Keep this repair small enough for RouterOS's scheduler/import parser.
        # The complete provisioning routine owns files and walled-garden rules;
        # these commands make the configured bridge immediately captive again.
        lines.extend((
            ':do { /ip dns set allow-remote-requests=yes } on-error={};',
            f':do {{ /ip pool add name={hotspot_pool} ranges="{hotspot_pool_range}" comment="Created by Expressnet" }} on-error={{}};',
            f':do {{ /ip pool set [find name={hotspot_pool}] ranges="{hotspot_pool_range}" }} on-error={{}};',
            # A freshly reset router already has this gateway on its defconf
            # bridge. Move it to the managed bridge if the add reports a
            # duplicate address; otherwise Hotspot has no local gateway on
            # the selected customer port and cannot redirect clients.
            f':do {{ /ip address add address="{hotspot_cidr}" interface="{bridge}" comment="Added by Expressnet" }} on-error={{ :do {{ /ip address set [find address="{hotspot_cidr}"] interface="{bridge}" comment="Added by Expressnet" }} on-error={{}} }};',
            f':do {{ /ip dhcp-server add name=Expressnet-dhcp interface="{bridge}" address-pool={hotspot_pool} disabled=no lease-time=4h }} on-error={{}};',
            f':do {{ /ip dhcp-server set [find name=Expressnet-dhcp] interface="{bridge}" address-pool={hotspot_pool} disabled=no lease-time=4h }} on-error={{}};',
            f':do {{ /ip dhcp-server network add address="{hotspot_network}" gateway="{hotspot_gateway}" dns-server="{hotspot_gateway}" }} on-error={{}};',
            f':do {{ /ip dhcp-server network set [find address="{hotspot_network}"] gateway="{hotspot_gateway}" dns-server="{hotspot_gateway}" }} on-error={{}};',
            f':do {{ /ip hotspot profile add name=Expressnet-profile hotspot-address="{hotspot_gateway}" dns-name="{hotspot_dns_name}" login-by=cookie,http-pap,trial,mac-cookie use-radius=no radius-accounting=no html-directory=Expressnet-hotspot }} on-error={{}};',
            f':do {{ /ip hotspot profile set [find name="Expressnet-profile"] hotspot-address="{hotspot_gateway}" dns-name="{hotspot_dns_name}" login-by=cookie,http-pap,trial,mac-cookie use-radius=no radius-accounting=no html-directory=Expressnet-hotspot }} on-error={{}};',
            f':do {{ /ip hotspot add name=Expressnet-hotspot interface="{bridge}" address-pool={hotspot_pool} profile=Expressnet-profile disabled=no }} on-error={{}};',
            f':do {{ /ip hotspot set [find name="Expressnet-hotspot"] interface="{bridge}" address-pool={hotspot_pool} profile=Expressnet-profile disabled=no }} on-error={{}};',
            # Agent-only port assignments do not run the full provisioning
            # firewall block.  These two idempotent rules are therefore
            # essential: paid Hotspot sessions need forwarding and source NAT
            # even when the customer bridge is deliberately outside `LAN`.
            ':do { /ip firewall filter remove [find comment="billing-saas allow hotspot internet"] } on-error={};',
            f':do {{ /ip firewall filter add chain=forward action=accept in-interface="{bridge}" hotspot=auth comment="billing-saas allow hotspot internet" }} on-error={{}};',
            ':do { /ip firewall filter remove [find comment="billing-saas allow hotspot dns"] } on-error={};',
            f':do {{ /ip firewall filter add chain=input action=accept in-interface="{bridge}" protocol=udp dst-port=53 place-before=[find comment="defconf: drop all not coming from LAN"] comment="billing-saas allow hotspot dns" }} on-error={{ /ip firewall filter add chain=input action=accept in-interface="{bridge}" protocol=udp dst-port=53 comment="billing-saas allow hotspot dns" }};',
            f':do {{ /ip firewall filter add chain=input action=accept in-interface="{bridge}" protocol=tcp dst-port=53 place-before=[find comment="defconf: drop all not coming from LAN"] comment="billing-saas allow hotspot dns" }} on-error={{ /ip firewall filter add chain=input action=accept in-interface="{bridge}" protocol=tcp dst-port=53 comment="billing-saas allow hotspot dns" }};',
            ':do { /ip firewall filter remove [find comment="billing-saas allow hotspot dhcp"] } on-error={};',
            f':do {{ /ip firewall filter add chain=input action=accept in-interface="{bridge}" protocol=udp dst-port=67,68 place-before=[find comment="defconf: drop all not coming from LAN"] comment="billing-saas allow hotspot dhcp" }} on-error={{ /ip firewall filter add chain=input action=accept in-interface="{bridge}" protocol=udp dst-port=67,68 comment="billing-saas allow hotspot dhcp" }};',
            ':do { /ip firewall filter remove [find comment="billing-saas allow hotspot web-proxy"] } on-error={};',
            f':do {{ /ip firewall filter add chain=input action=accept in-interface="{bridge}" protocol=tcp dst-port=80,443,64872-64875 place-before=[find comment="defconf: drop all not coming from LAN"] comment="billing-saas allow hotspot web-proxy" }} on-error={{ /ip firewall filter add chain=input action=accept in-interface="{bridge}" protocol=tcp dst-port=80,443,64872-64875 comment="billing-saas allow hotspot web-proxy" }};',
            ':do { /ip firewall nat remove [find comment="billing-saas hotspot masquerade"] } on-error={};',
            f':do {{ /ip firewall nat add chain=srcnat src-address="{hotspot_network}" action=masquerade comment="billing-saas hotspot masquerade" }} on-error={{}};',
            ':log info "Billing SaaS: Hotspot service is active on the Expressnet bridge.";',
        ))
        lines.extend(_agent_hotspot_redirect_setup(portal_url, bridge, tenant=tenant))
    return "\n".join(lines)


def _queue_router_ports_command(request, interface_names, service_type, profile_name, failure_message=""):
    if service_type not in {"pppoe", "hotspot", "both"}:
        return ok({"message": "Port service must be PPPoE, Hotspot, or both"}, 400)

    tenant_id = request.tenant["id"]
    tenant_subdomain = tenant_subdomain_label({"id": tenant_id, **request.tenant})
    if str(request.tenant.get("subdomain") or "").strip().lower() != tenant_subdomain:
        ref(f"tenants/{tenant_id}").update({
            "subdomain": tenant_subdomain,
            "subdomain_assigned_at": iso_now(),
        })
        request.tenant["subdomain"] = tenant_subdomain
    portal_url = captive_portal_url({"id": tenant_id, **request.tenant}, public_base_url(request).rstrip("/")) if service_type in {"hotspot", "both"} else None
    bridge_name = mikrotik_managed_bridge_name(request.tenant)
    per_interface = {}
    for interface_name in interface_names:
        port_service = service_type
        port_profile = profile_name
        if port_service in {"pppoe", "both"} and str(interface_name or "").lower().startswith(("wlan", "wifi", "wireless")):
            port_service = "hotspot"
            port_profile = "Expressnet-profile"
        if port_service == "both":
            per_interface[interface_name] = {"service_type": "both", "profile": profile_name}
        else:
            per_interface[interface_name] = {"service_type": port_service, "profile": port_profile}
    script = _build_agent_port_assignment_script(
        interface_names,
        bridge_name,
        service_type=service_type,
        tenant=request.tenant,
        portal_url=portal_url,
    )

    # The dashboard request, Celery and the agent poll can arrive together.
    # Serialise edits to the legacy JSON command list so an old poll cannot
    # overwrite a newly selected port before the router gets it.
    with transaction.atomic():
        locked_tenant = Tenant.objects.select_for_update().get(pk=tenant_id)
        locked_data = locked_tenant.as_dict(include_id=True)
        commands = [
            command for command in (locked_data.get("pending_router_commands") or [])
            if command.get("status") in {"pending", "delivered"}
        ][-30:]
        command_id = secrets.token_hex(8)
        commands.append({
            "id": command_id,
            "type": "configure_ports",
            "router_id": _default_router_command_id(locked_data),
            "interface": interface_names[0] if len(interface_names) == 1 else None,
            "interfaces": list(interface_names),
            "service_type": service_type,
            "profile": profile_name,
            "tenant_subdomain": tenant_subdomain,
            "portal_url": portal_url,
            "bridge": bridge_name,
            "port_assignments": per_interface,
            "script": script,
            "status": "pending",
            "created_at": iso_now(),
        })
        assignments = dict(locked_data.get("router_port_assignments") or {})
        for interface_name, service in per_interface.items():
            assignments[interface_name] = {
                **service,
                "portal_url": portal_url,
                "bridge": bridge_name,
                "updated_at": iso_now(),
                "status": "queued",
                "command_id": command_id,
                "message": failure_message or "Queued for MikroTik agent sync.",
            }
        locked_tenant.apply_data({
            "pending_router_commands": commands,
            "router_port_assignments": assignments,
        })
        locked_tenant.save()
    request.tenant["pending_router_commands"] = commands
    logger.info(
        "Router port assignment queued for agent tenant=%s command=%s interfaces=%s direct_error=%s",
        tenant_id, command_id, ",".join(interface_names), failure_message or "none",
    )

    request.tenant["router_port_assignments"] = assignments

    return ok({
        "success": True,
        "queued": True,
        "message": f"{len(interface_names)} port{'s' if len(interface_names) != 1 else ''} queued together and will be applied automatically the next time the router checks in (usually within 30s).",
        "assignments": assignments,
    })


@csrf_exempt
@api_view(["POST"])
@tenant_required
def router_suspend(request):
    if not _router_is_agent_linked(request.tenant):
        return ok({"message": "No linked MikroTik router was found"}, 404)
    script = (
        ':do { /ip hotspot disable [find name~"billing"] } on-error={}; '
        ':do { /interface pppoe-server server disable [find service-name~"billing"] } on-error={}; '
        ':log warning "Billing SaaS: router services suspended from dashboard";'
    )
    _queue_router_command(request, {"type": "suspend_router", "script": script})
    _update_linked_router(request.tenant["id"], request.tenant, status="suspended", suspended_at=iso_now())
    ref(f"tenants/{request.tenant['id']}").update({"mikrotik_router_suspended": True})
    return ok({"success": True, "message": "Router suspension queued. The router will apply it on the next agent check-in."})


@csrf_exempt
@api_view(["DELETE"])
@tenant_required
def router_delete(request):
    data = body(request)
    password = str(data.get("current_password") or "")
    if not password or not check_password(password, request.tenant.get("password")):
        return ok({"message": "Enter your account password to delete the linked MikroTik router."}, 403)
    updates = {
        "linked_routers": {},
        "mikrotik_router_snapshot": {},
        "mikrotik_provisioning_status": "",
        "mikrotik_last_seen_at": "",
        "mikrotik_last_seen_ip": "",
        "mikrotik_detected_identity": "",
        "mikrotik_detected_version": "",
        "mikrotik_detected_board": "",
        "mikrotik_router_suspended": False,
        "router_port_assignments": {},
        "pending_router_commands": [],
    }
    ref(f"tenants/{request.tenant['id']}").update(updates)
    return ok({"success": True, "message": "Linked MikroTik router deleted from this account."})


def _access_expiry_scheduler_script(customer, username, service_type, disabled):
    """Build the agent-side equivalent of the native RouterOS expiry timer.

    Agent mode must enforce the exact same wall-clock expiry as direct binary
    API mode.  This is particularly important for an auto-authorized captive
    MAC, because a bypass binding does not consume a Hotspot user's
    ``limit-uptime`` counter.
    """
    scheduler_name = f"billing-exp-{hashlib.sha256(str(username).encode('utf-8')).hexdigest()[:20]}"
    scheduler_name = _rsc_escape(scheduler_name)
    cleanup = f':do {{ /system scheduler remove [find name="{scheduler_name}"] }} on-error={{}};'
    if disabled == "yes":
        return [cleanup]

    raw_expiry = customer.get("expires_at") or customer.get("expiry_date")
    try:
        expires_at = datetime.fromisoformat(str(raw_expiry or "").replace("Z", "+00:00"))
    except ValueError:
        return [cleanup]
    if timezone.is_naive(expires_at):
        expires_at = timezone.make_aware(expires_at, timezone.get_current_timezone())
    expires_at = timezone.localtime(expires_at)
    if expires_at <= timezone.now():
        return [cleanup]

    escaped_username = _rsc_escape(username)
    if service_type == "pppoe":
        on_event = (
            _expired_access_restriction_script()
            + f':do {{ /ppp profile add name="Expressnet-expired" local-address=192.168.88.1 remote-address=Expressnet-pool rate-limit="64k/64k" address-list="Expressnet-expired" comment="billing-saas expired renewal" }} on-error={{}}; '
            f':do {{ /ppp profile set [find name="Expressnet-expired"] rate-limit="64k/64k" address-list="Expressnet-expired" }} on-error={{}}; '
            f':do {{ /ppp secret set [find name="{escaped_username}"] profile="Expressnet-expired" disabled=no }} on-error={{}}; '
            f':do {{ /ppp active remove [find name="{escaped_username}"] }} on-error={{}}; '
            f':do {{ /queue simple disable [find name="Expressnet-pppoe-{escaped_username}"] }} on-error={{}}; '
            f':do {{ /system scheduler remove [find name="{scheduler_name}"] }} on-error={{}};'
        )
    elif service_type == "static":
        static_ip = _rsc_escape(str(customer.get("ip_address") or "").strip())
        static_queue = _rsc_escape(f"Expressnet-static-{static_ip}"[:120])
        static_binding = (
            f':do {{ /ip firewall address-list add list="Expressnet-expired" address="{static_ip}" comment="billing-saas expired static" }} on-error={{}}; '
            f':do {{ /ip hotspot ip-binding set [find address="{static_ip}"] type=regular disabled=no }} on-error={{}}; '
            if static_ip
            else ""
        )
        static_active = (
            f':do {{ /ip hotspot active remove [find address="{static_ip}"] }} on-error={{}}; '
            if static_ip
            else ""
        )
        on_event = (
            _expired_access_restriction_script()
            + static_binding
            + f':do {{ /ip hotspot user enable [find name="{escaped_username}"] }} on-error={{}}; '
            + f':do {{ /queue simple disable [find name="{static_queue}"] }} on-error={{}}; '
            + static_active
            + f':do {{ /system scheduler remove [find name="{scheduler_name}"] }} on-error={{}};'
        )
    else:
        binding_comment = _rsc_escape(f"billing-saas paid hotspot:{username}")
        queue_name = _rsc_escape(f"Expressnet-hotspot-{username}"[:120])
        on_event = (
            f':do {{ /ip hotspot user disable [find name="{escaped_username}"] }} on-error={{}}; '
            f':do {{ /ip hotspot ip-binding disable [find comment="{binding_comment}"] }} on-error={{}}; '
            f':do {{ /queue simple disable [find name="{queue_name}"] }} on-error={{}}; '
            f':do {{ /ip hotspot active remove [find user="{escaped_username}"] }} on-error={{}}; '
            f':do {{ /system scheduler remove [find name="{scheduler_name}"] }} on-error={{}};'
        )
    return [
        cleanup,
        f'/system scheduler add name="{scheduler_name}" start-date={expires_at.strftime("%b/%d/%Y").lower()} '
        f'start-time={expires_at.strftime("%H:%M:%S")} interval=0s '
        f'on-event="{_rsc_escape(on_event)}" comment="billing-saas {service_type} expiry" disabled=no;',
    ]


def _expired_access_restriction_script():
    """Return idempotent DNS/portal-only rules for expired PPPoE/static users.

    HTTPS is never intercepted: clients keep a valid TLS path to the payment
    portal and ordinary forwarding is blocked. RouterOS can still trigger a
    captive assistant from an HTTP connectivity probe on managed Hotspot
    static networks.
    """
    return (
        ':do { /ip firewall filter remove [find comment="billing-saas expired portal http"] } on-error={};'
        ':do { /ip firewall filter remove [find comment="billing-saas expired portal https"] } on-error={};'
        ':do { /ip firewall filter remove [find comment="billing-saas expired internet block"] } on-error={};'
        ':do { /ip firewall nat remove [find comment="billing-saas expired dns udp"] } on-error={};'
        ':do { /ip firewall nat remove [find comment="billing-saas expired dns tcp"] } on-error={};'
        ':do { /ip firewall nat add chain=dstnat src-address-list=Expressnet-expired protocol=udp dst-port=53 action=redirect to-ports=53 comment="billing-saas expired dns udp" } on-error={};'
        ':do { /ip firewall nat add chain=dstnat src-address-list=Expressnet-expired protocol=tcp dst-port=53 action=redirect to-ports=53 comment="billing-saas expired dns tcp" } on-error={};'
        ':do { /ip firewall filter add chain=forward action=accept src-address-list=Expressnet-expired dst-address-list=Expressnet-portal-ips protocol=tcp dst-port=80 place-before=[find comment="billing-saas allow pppoe internet"] comment="billing-saas expired portal http" } on-error={};'
        ':do { /ip firewall filter add chain=forward action=accept src-address-list=Expressnet-expired dst-address-list=Expressnet-portal-ips protocol=tcp dst-port=443 place-before=[find comment="billing-saas allow pppoe internet"] comment="billing-saas expired portal https" } on-error={};'
        ':do { /ip firewall filter add chain=forward action=drop src-address-list=Expressnet-expired place-before=[find comment="billing-saas allow pppoe internet"] comment="billing-saas expired internet block" } on-error={};'
    )


def _paid_local_customer_script(customer):
    """Build a compact local-auth payload for a confirmed payment."""
    service_type = str(customer.get("service_type") or "hotspot").strip().lower()
    if service_type not in {"pppoe", "hotspot"}:
        service_type = "hotspot"
    username_raw = str(customer.get("username") or "").strip()
    password_raw = str(customer.get("password") or customer.get("radius_secret") or "").strip()
    if not username_raw or not password_raw:
        return ""
    username = _rsc_escape(username_raw)
    password = _rsc_escape(password_raw)
    profile = _rsc_escape(str(customer.get("package") or customer.get("package_name") or "default").strip() or "default")
    lines = [
        ':do { /radius remove [find comment="Expressnet radius"] } on-error={};',
        ':do { /ppp aaa set use-radius=no accounting=no } on-error={};',
        ':do { /ip hotspot profile set [find name="Expressnet-profile"] use-radius=no radius-accounting=no } on-error={};',
    ]
    if service_type == "pppoe":
        lines.extend([
            f':do {{ /ppp secret remove [find name="{username}"] }} on-error={{}};',
            f':do {{ /ppp secret add name="{username}" password="{password}" service=pppoe profile="{profile}" disabled=no comment="billing-saas-managed" }} on-error={{}};',
            f':do {{ /ppp active remove [find name="{username}"] }} on-error={{}};',
        ])
        return "\n".join(lines)

    if profile != "default":
        lines.append(f':do {{ /ip hotspot user profile add name="{profile}" }} on-error={{}};')
    lines.extend([
        f':do {{ /ip hotspot user remove [find name="{username}"] }} on-error={{}};',
        f':do {{ /ip hotspot user add name="{username}" password="{password}" profile="{profile}" disabled=no comment="billing-saas-managed" }} on-error={{}};',
    ])
    raw_client_mac = normalize_mac(customer.get("router_client_mac") or customer.get("mac_address") or customer.get("mac") or "")
    if raw_client_mac:
        mac = _rsc_escape(raw_client_mac)
        binding_comment = _rsc_escape(f"billing-saas paid hotspot:{username_raw}")
        lines.extend([
            f':do {{ /ip hotspot active remove [find mac-address="{mac}"] }} on-error={{}};',
            f':do {{ /ip hotspot cookie remove [find mac-address="{mac}"] }} on-error={{}};',
            f':do {{ /ip hotspot ip-binding remove [find comment="{binding_comment}"] }} on-error={{}};',
        ])
        if customer.get("auto_authorize_mac") is not False:
            lines.append(f':do {{ /ip hotspot ip-binding add mac-address="{mac}" type=bypassed disabled=no comment="{binding_comment}" }} on-error={{}};')
    return "\n".join(lines)


def _customer_secret_script(customer, include_network_baseline=True):
    """Generate an .rsc snippet that upserts a single customer into /ppp secret or /ip hotspot user."""
    if customer.get("paid_access"):
        return _paid_local_customer_script(customer)
    service_type = customer.get("service_type") or "hotspot"
    expiry_service_type = service_type
    # Simple queues are bypassed by FastTrack. Keep the agent-side variant
    # short and idempotent so an imported customer command remains parseable
    # on RouterOS 7 while static and fixed-IP PPPoE queues can take effect.
    # Expressnet customer authentication is local-only. Remove any stale
    # managed RADIUS entry before creating the local PPPoE/Hotspot account.
    local_auth_preamble = (
        ':do { /radius remove [find comment="Expressnet radius"] } on-error={};'
        ':do { /ppp aaa set use-radius=no accounting=no } on-error={};'
        ':do { /ip hotspot profile set [find name="Expressnet-profile"] use-radius=no radius-accounting=no } on-error={};'
    )
    fasttrack_script = (
        local_auth_preamble +
        ':do { /ip firewall filter remove [find comment="billing-saas customer queue bypass fasttrack src"] } on-error={};'
        ':do { /ip firewall filter remove [find comment="billing-saas customer queue bypass fasttrack dst"] } on-error={};'
        ':do { /ip firewall filter add chain=forward action=accept connection-state=established,related src-address-list=Expressnet-bandwidth-clients place-before=[find action=fasttrack-connection] comment="billing-saas customer queue bypass fasttrack src" } on-error={};'
        ':do { /ip firewall filter add chain=forward action=accept connection-state=established,related dst-address-list=Expressnet-bandwidth-clients place-before=[find action=fasttrack-connection] comment="billing-saas customer queue bypass fasttrack dst" } on-error={};'
        ':do { /ip firewall filter remove [find comment="billing-saas allow pppoe internet"] } on-error={};'
        ':do { /ip firewall filter add chain=forward action=accept in-interface-list=all-ppp comment="billing-saas allow pppoe internet" } on-error={};'
        ':do { /ip firewall filter remove [find comment="billing-saas allow static internet"] } on-error={};'
        ':do { /ip firewall filter add chain=forward action=accept src-address=172.30.0.0/16 comment="billing-saas allow static internet" } on-error={};'
        ':do { /ip firewall nat remove [find comment="billing-saas static masquerade"] } on-error={};'
        ':do { /ip firewall nat add chain=srcnat src-address=172.30.0.0/16 action=masquerade comment="billing-saas static masquerade" } on-error={};'
        ':do { /ip firewall nat remove [find comment="billing-saas pppoe masquerade"] } on-error={};'
        ':do { /ip firewall nat add chain=srcnat src-address=172.31.0.0/16 action=masquerade comment="billing-saas pppoe masquerade" } on-error={};'
    )
    if not include_network_baseline:
        fasttrack_script = ""
    static_setup_script = ""
    if service_type == "static":
        ip_address = _rsc_escape(customer.get("ip_address") or "")
        bridge_name = _rsc_escape(customer.get("mikrotik_bridge_name") or customer.get("bridge_name") or "Expressnet-bridge")
        if not ip_address:
            return ""
        gateway_cleanup = ':do { /ip hotspot ip-binding remove [find address=172.30.0.1] } on-error={};'
        status = str(customer.get("status") or "active").strip().lower()
        restricted = status == "expired"
        disabled = "no" if status in {"active", "expired"} else "yes"
        comment_name = _rsc_escape(customer.get("name") or customer.get("phone") or customer.get("username") or "")
        rate_limit = _rsc_escape(normalize_rate_limit(customer.get("speed") or customer.get("rate_limit") or "") or "")
        queue_name = _rsc_escape(f"Expressnet-static-{ip_address}")
        static_address_list_script = (
            f':do {{ /ip firewall address-list remove [find list="Expressnet-bandwidth-clients" address="{ip_address}/32"] }} on-error={{}};'
            f'/ip firewall address-list add list="Expressnet-bandwidth-clients" address="{ip_address}/32" comment="billing-saas static bandwidth";'
        )
        expired_state_script = (
            _expired_access_restriction_script()
            + f':do {{ /ip firewall address-list remove [find list="Expressnet-expired" address="{ip_address}"] }} on-error={{}};'
            + f'/ip firewall address-list add list="Expressnet-expired" address="{ip_address}" comment="billing-saas expired static";'
            if restricted else
            f':do {{ /ip firewall address-list remove [find list="Expressnet-expired" address="{ip_address}"] }} on-error={{}};'
        )
        queue_script = (
            f':if ([:len [/queue simple find name="{queue_name}"]] = 0) do={{'
            f' /queue simple add name="{queue_name}" target="{ip_address}/32" max-limit="{rate_limit}" disabled={"yes" if restricted else disabled} comment="billing-saas static bandwidth" }} '
            f'else={{ /queue simple set [find name="{queue_name}"] target="{ip_address}/32" max-limit="{rate_limit}" disabled={"yes" if restricted else disabled} comment="billing-saas static bandwidth" }};'
            if rate_limit
            else f':do {{ /queue simple remove [find name="{queue_name}"] }} on-error={{}};'
        )
        if ip_address == "172.30.0.1":
            return fasttrack_script + (
                f':local billingBridge "{bridge_name}";'
                ':do { /interface bridge add name=$billingBridge comment="Created by Expressnet" } on-error={};'
                ':do { /ip address add address=172.30.0.1/16 interface=$billingBridge comment="Expressnet static gateway" } '
                'on-error={ /ip address set [find interface=$billingBridge comment="Expressnet static gateway"] address=172.30.0.1/16 interface=$billingBridge comment="Expressnet static gateway" };'
                f'{gateway_cleanup}'
            )
        return fasttrack_script + (
            f':local billingBridge "{bridge_name}";'
            ':do { /interface bridge add name=$billingBridge comment="Created by Expressnet" } on-error={};'
            ':do { /ip pool add name=Expressnet-static-pool ranges=172.30.0.2-172.30.255.254 comment="Expressnet static customer pool" } '
            'on-error={ /ip pool set [find name=Expressnet-static-pool] ranges=172.30.0.2-172.30.255.254 comment="Expressnet static customer pool" };'
            ':do { /ip address add address=172.30.0.1/16 interface=$billingBridge comment="Expressnet static gateway" } '
            'on-error={ /ip address set [find interface=$billingBridge comment="Expressnet static gateway"] address=172.30.0.1/16 interface=$billingBridge comment="Expressnet static gateway" };'
            ':do { /ip dhcp-server network add address=172.30.0.0/16 gateway=172.30.0.1 dns-server=172.30.0.1 } '
            'on-error={ /ip dhcp-server network set [find address=172.30.0.0/16] gateway=172.30.0.1 dns-server=172.30.0.1 };'
            ':do { /ip firewall nat add chain=srcnat src-address=172.30.0.0/16 action=masquerade comment="billing-saas static masquerade" } '
            'on-error={ /ip firewall nat set [find comment="billing-saas static masquerade"] chain=srcnat src-address=172.30.0.0/16 action=masquerade comment="billing-saas static masquerade" };'
            f'{gateway_cleanup}'
            f'{static_address_list_script}'
            f':do {{ /ip hotspot ip-binding remove [find address="{ip_address}"] }} on-error={{}};'
            f'/ip hotspot ip-binding add address="{ip_address}" type={"regular" if restricted else "bypassed"} disabled={disabled} comment="Expressnet-static-pool: {comment_name}";'
            f'{expired_state_script}'
            f'{queue_script}'
        )
    if service_type not in {"pppoe", "hotspot"}:
        service_type = "hotspot"
    raw_username = str(customer.get("username") or "")
    username = _rsc_escape(raw_username)
    password = _rsc_escape(customer.get("password") or customer.get("radius_secret") or "")
    profile = _rsc_escape(customer.get("package") or customer.get("package_name") or "default")
    client_ip_raw = str(customer.get("router_client_ip") or customer.get("client_ip") or customer.get("ip") or "").strip()
    client_mac = _rsc_escape(normalize_mac(customer.get("router_client_mac") or customer.get("mac_address") or customer.get("mac") or ""))
    if not username:
        return ""
    status = str(customer.get("status") or "active").strip().lower()
    restricted = service_type == "pppoe" and status == "expired"
    if service_type == "pppoe":
        disabled = "yes" if status in {"inactive", "paused", "suspended"} else "no"
    else:
        disabled = "no" if status == "active" else "yes"
    rate_limit = _rsc_escape(normalize_rate_limit(customer.get("speed")) or "")
    rate_limit_field = f' rate-limit="{rate_limit}"'
    simple_queue_lines = []
    queue_cleanup_lines = []
    bypass_queue_ready = False
    queue_name = _rsc_escape(f"Expressnet-hotspot-{username}"[:120])
    if service_type == "hotspot":
        queue_cleanup_lines = [
            f':do {{ /queue simple remove [find name="{queue_name}"] }} on-error={{}};',
            f':do {{ /ip firewall address-list remove [find comment="billing-saas hotspot bandwidth:{username}"] }} on-error={{}};',
        ]
    if service_type == "hotspot" and rate_limit and customer.get("auto_authorize_mac") and disabled == "no":
        try:
            queue_address = ipaddress.ip_address(client_ip_raw)
            if queue_address.version == 4 and not queue_address.is_unspecified and not queue_address.is_multicast:
                queue_target = _rsc_escape(f"{queue_address}/32")
                bypass_queue_ready = True
                simple_queue_lines = [
                    *queue_cleanup_lines,
                    f':do {{ /ip firewall address-list add list=Expressnet-bandwidth-clients address="{_rsc_escape(queue_address)}" comment="billing-saas hotspot bandwidth:{username}" }} on-error={{}};',
                    ':do { /ip firewall filter remove [find comment="billing-saas hotspot bypass fasttrack src"] } on-error={};',
                    ':do { /ip firewall filter remove [find comment="billing-saas hotspot bypass fasttrack dst"] } on-error={};',
                    ':do { /ip firewall filter add chain=forward action=accept connection-state=established,related src-address-list=Expressnet-bandwidth-clients place-before=[find action=fasttrack-connection] comment="billing-saas hotspot bypass fasttrack src" } on-error={};',
                    ':do { /ip firewall filter add chain=forward action=accept connection-state=established,related dst-address-list=Expressnet-bandwidth-clients place-before=[find action=fasttrack-connection] comment="billing-saas hotspot bypass fasttrack dst" } on-error={};',
                    f'/queue simple add name="{queue_name}" target="{queue_target}" max-limit="{rate_limit}" disabled={disabled} comment="billing-saas hotspot bandwidth";',
                ]
        except ValueError:
            pass
    limit_uptime = _rsc_escape(routeros_duration(customer.get("duration_seconds") or customer.get("limit_seconds")) or "")
    limit_uptime_field = f' limit-uptime="{limit_uptime}"' if limit_uptime and service_type == "hotspot" else ""
    try:
        limit_bytes_total = int(float(customer.get("limit_bytes_total") or customer.get("data_limit_bytes") or 0))
    except (TypeError, ValueError):
        limit_bytes_total = 0
    limit_bytes_field = f' limit-bytes-total="{limit_bytes_total}"' if limit_bytes_total > 0 and service_type == "hotspot" else ""
    address = _rsc_escape(customer.get("ip_address") or "")
    address_field = f' address="{address}"' if address and service_type == "hotspot" else ""
    # The router agent imports this payload as an .rsc file.  RouterOS 7
    # rejects the previous single, nested ``:if ... else`` command once a
    # normal payment field pushes it past roughly 1 KB.  That left the payment
    # in ``queued`` and the captive portal polling forever.  Keep every
    # RouterOS statement short and independent instead.  ``add`` errors are
    # harmless when the profile already exists; a later ``set`` updates it.
    profile_lines = []
    if profile != "default":
        if service_type == "pppoe":
            profile_lines.append(
                f':do {{ /ppp profile add name="{profile}" local-address=192.168.88.1 remote-address=Expressnet-pool{rate_limit_field} }} on-error={{}};'
            )
            if rate_limit:
                profile_lines.append(
                    f'/ppp profile set [find name="{profile}"] local-address=192.168.88.1 remote-address=Expressnet-pool rate-limit="{rate_limit}";'
                )
        else:
            profile_lines.append(
                f':do {{ /ip hotspot user profile add name="{profile}"{rate_limit_field} }} on-error={{}};'
            )
            if rate_limit:
                profile_lines.append(
                    f'/ip hotspot user profile set [find name="{profile}"] rate-limit="{rate_limit}";'
                )
    if service_type == "pppoe":
        if restricted:
            profile = "Expressnet-expired"
            profile_lines = [
                ':do { /ppp profile add name="Expressnet-expired" local-address=192.168.88.1 remote-address=Expressnet-pool rate-limit="64k/64k" address-list="Expressnet-expired" comment="billing-saas expired renewal" } on-error={};',
                ':do { /ppp profile set [find name="Expressnet-expired"] rate-limit="64k/64k" address-list="Expressnet-expired" } on-error={};',
            ]
        lines = [part for part in (fasttrack_script, *profile_lines) if part]
        if restricted:
            lines.append(_expired_access_restriction_script())
        pppoe_remote_address = ""
        pppoe_queue_cleanup_lines = []
        try:
            pppoe_address = ipaddress.ip_address(pppoe_simple_queue_address(customer))
            if pppoe_address.version == 4 and not pppoe_address.is_unspecified and not pppoe_address.is_multicast:
                pppoe_remote_address = f' remote-address="{_rsc_escape(pppoe_address)}"'
                pppoe_queue_name = _rsc_escape(f"Expressnet-pppoe-{raw_username}"[:120])
                pppoe_queue_cleanup_lines = [
                    f':do {{ /ip firewall address-list remove [find comment="billing-saas pppoe bandwidth:{username}"] }} on-error={{}};',
                    f':do {{ /queue simple remove [find name="{pppoe_queue_name}"] }} on-error={{}};',
                ]
        except ValueError:
            pass
        # A remove of a missing item is safe. Re-add rather than nested
        # conditional upsert so the import stays parseable and deterministic.
        lines.extend([
            f'/ppp secret remove [find name="{username}"];',
            f'/ppp secret add name="{username}" password="{password}" service=pppoe profile="{profile}"{pppoe_remote_address} disabled={disabled} comment="billing-saas-managed";',
            *pppoe_queue_cleanup_lines,
            f':do {{ /ppp active remove [find name="{username}"] }} on-error={{}};',
        ])
        lines.extend(_access_expiry_scheduler_script(customer, raw_username, service_type, disabled))
        return "\n".join(lines)
    lines = [part for part in (fasttrack_script, static_setup_script, *profile_lines) if part]
    lines.extend([
        f'/ip hotspot user remove [find name="{username}"];',
        f'/ip hotspot user add name="{username}" password="{password}" profile="{profile}" disabled={disabled}{address_field}{limit_uptime_field}{limit_bytes_field} comment="billing-saas-managed";',
        *(queue_cleanup_lines if queue_cleanup_lines and not simple_queue_lines else []),
        *simple_queue_lines,
    ])
    # Do not depend on Android/iOS keeping the captive browser open long
    # enough to submit the RouterOS login form.  For a paid portal checkout,
    # the router-provided client MAC is authorized immediately.  The binding
    # is disabled by the normal customer expiry flow and the simple queue
    # above keeps the purchased speed limit in effect.
    raw_client_mac = normalize_mac(customer.get("router_client_mac") or customer.get("mac_address") or customer.get("mac") or "")
    if raw_client_mac:
        binding_comment = _rsc_escape(f"billing-saas paid hotspot:{customer.get('username') or ''}")
        lines.append(f':do {{ /ip hotspot ip-binding remove [find comment="{binding_comment}"] }} on-error={{}};')
        # Local MAC authorization is the payment completion path. Do not
        # depend on the captive browser being able to reach RouterOS /login;
        # an IP-less first redirect can receive its queue on the next sync.
        if customer.get("auto_authorize_mac") and disabled == "no":
            lines.extend([
                f'/ip hotspot ip-binding add mac-address="{_rsc_escape(raw_client_mac)}" type=bypassed disabled=no comment="{binding_comment}";',
                f':do {{ /ip hotspot cookie remove [find mac-address="{_rsc_escape(raw_client_mac)}"] }} on-error={{}};',
                f':do {{ /ip hotspot active remove [find mac-address="{_rsc_escape(raw_client_mac)}"] }} on-error={{}};',
            ])
    lines.extend(_access_expiry_scheduler_script(customer, raw_username, expiry_service_type, disabled))
    return "\n".join(lines)


def _migration_export_items(tenant):
    snapshot = (tenant or {}).get("mikrotik_router_snapshot") or {}
    migration = (tenant or {}).get("mikrotik_migration_export") or snapshot.get("migration_export") or {}
    if not isinstance(migration, dict):
        return {}
    return migration


def _migration_secret_script(item, service_type):
    username = _rsc_escape((item or {}).get("name") or (item or {}).get("username") or (item or {}).get("user") or "")
    password = _rsc_escape((item or {}).get("password") or "")
    profile = _rsc_escape((item or {}).get("profile") or "default")
    disabled_value = str((item or {}).get("disabled") or "").lower()
    disabled = "yes" if disabled_value in {"yes", "true", "1"} else "no"
    if not username:
        return ""
    if not password or password in {"*", "**", "***", "****", "*****", "******"}:
        return f':log warning "Billing SaaS migration: skipped {username}; router did not expose a readable password";'
    if service_type == "pppoe":
        return (
            f':if ([:len [/ppp secret find name="{username}"]] = 0) do={{'
            f' /ppp secret add name="{username}" password="{password}" service=pppoe profile="{profile}" disabled={disabled} comment="billing-saas-migrated" }} '
            f'else={{ /ppp secret set [find name="{username}"] password="{password}" service=pppoe profile="{profile}" disabled={disabled} comment="billing-saas-migrated" }};'
        )
    limit_uptime = _rsc_escape((item or {}).get("limit_uptime") or (item or {}).get("session_timeout") or "")
    limit_uptime_field = f' limit-uptime="{limit_uptime}"' if limit_uptime else ""
    return (
        f':if ([:len [/ip hotspot user find name="{username}"]] = 0) do={{'
        f' /ip hotspot user add name="{username}" password="{password}" profile="{profile}" disabled={disabled}{limit_uptime_field} comment="billing-saas-migrated" }} '
        f'else={{ /ip hotspot user set [find name="{username}"] password="{password}" profile="{profile}" disabled={disabled}{limit_uptime_field} comment="billing-saas-migrated" }};'
    )


def _migration_profile_script(item, service_type):
    name = _rsc_escape((item or {}).get("name") or "")
    if not name:
        return ""
    rate_limit = _rsc_escape((item or {}).get("rate_limit") or "")
    rate_field = f' rate-limit="{rate_limit}"' if rate_limit else ""
    if service_type == "pppoe":
        local_address = _rsc_escape((item or {}).get("local_address") or "")
        remote_address = _rsc_escape((item or {}).get("remote_address") or "")
        local_field = f' local-address="{local_address}"' if local_address else ""
        remote_field = f' remote-address="{remote_address}"' if remote_address else ""
        return (
            f':if ([:len [/ppp profile find name="{name}"]] = 0) do={{ /ppp profile add name="{name}"{local_field}{remote_field}{rate_field} comment="billing-saas-migrated" }} '
            f'else={{ /ppp profile set [find name="{name}"]{local_field}{remote_field}{rate_field} comment="billing-saas-migrated" }};'
        )
    shared_users = _rsc_escape((item or {}).get("shared_users") or "")
    session_timeout = _rsc_escape((item or {}).get("session_timeout") or "")
    shared_field = f' shared-users="{shared_users}"' if shared_users else ""
    session_field = f' session-timeout="{session_timeout}"' if session_timeout else ""
    return (
        f':if ([:len [/ip hotspot user profile find name="{name}"]] = 0) do={{ /ip hotspot user profile add name="{name}"{rate_field}{shared_field}{session_field} comment="billing-saas-migrated" }} '
        f'else={{ /ip hotspot user profile set [find name="{name}"]{rate_field}{shared_field}{session_field} comment="billing-saas-migrated" }};'
    )


def _migration_export_provisioning_script(tenant):
    migration = _migration_export_items(tenant)
    if not migration:
        return ""
    scripts = []
    for item in migration.get("pppoe_profiles") or []:
        scripts.append(_migration_profile_script(item, "pppoe"))
    for item in migration.get("hotspot_profiles") or []:
        scripts.append(_migration_profile_script(item, "hotspot"))
    for item in migration.get("ppp_secrets") or []:
        scripts.append(_migration_secret_script(item, "pppoe"))
    for item in migration.get("hotspot_users") or []:
        scripts.append(_migration_secret_script(item, "hotspot"))
    script = "".join(part for part in scripts if part)
    if not script:
        return ':log info "Billing SaaS: migration export exists but has no provisionable records";'
    return script


def _import_mikrotik_migration_customers(tenant_id, migration):
    """Upsert readable PPPoE and Hotspot credentials into tenant customers."""
    if not isinstance(migration, dict):
        migration = {}
    summary = {"created": 0, "updated": 0, "skipped": 0, "conflicts": 0}
    tenant = Tenant.objects.filter(pk=tenant_id).first()
    if not tenant:
        return summary

    queues = {
        str(item.get("name") or "").strip().casefold(): item
        for item in migration.get("simple_queues") or []
        if isinstance(item, dict) and str(item.get("name") or "").strip()
    }
    for queue in migration.get("simple_queues") or []:
        if isinstance(queue, dict):
            comment = str(queue.get("comment") or "").strip().casefold()
            if comment:
                queues.setdefault(comment, queue)
    secret_sets = (
        ("ppp_secrets", "pppoe"),
        ("hotspot_users", "hotspot"),
    )
    with transaction.atomic():
        for collection, service_type in secret_sets:
            for item in migration.get(collection) or []:
                if not isinstance(item, dict):
                    summary["skipped"] += 1
                    continue
                username = str(item.get("name") or item.get("username") or item.get("user") or "").strip()
                password = str(item.get("password") or "")
                if not username or not password or password.strip() in {"*", "**", "***", "****", "*****", "******"}:
                    summary["skipped"] += 1
                    continue

                customer = Customer.objects.filter(tenant_id=tenant_id, username__iexact=username).first()
                if customer and str(customer.service_type or "pppoe").lower() not in {service_type, ""}:
                    summary["conflicts"] += 1
                    continue

                queue = queues.get(username.casefold()) or {}
                profile = str(item.get("profile") or "").strip()
                disabled = item.get("disabled") in (True, 1) or str(item.get("disabled") or "").lower() in {"yes", "true", "1"}
                status = "inactive" if disabled else "active"
                if customer:
                    customer.password = password
                    customer.service_type = service_type
                    customer.status = status
                    if not customer.name:
                        customer.name = username
                    if profile and not customer.package:
                        customer.package = profile
                    customer_extra = dict(customer.extra or {})
                    if queue.get("max_limit"):
                        customer_extra["speed"] = queue["max_limit"]
                    customer_extra.update({
                        "mikrotik_profile": profile,
                        "migration_source": "mikrotik",
                        "migration_comment": str(item.get("comment") or ""),
                    })
                    customer.extra = customer_extra
                    customer.save()
                    summary["updated"] += 1
                else:
                    extra = {
                        "mikrotik_profile": profile,
                        "migration_source": "mikrotik",
                        "migration_comment": str(item.get("comment") or ""),
                    }
                    if queue.get("max_limit"):
                        extra["speed"] = queue["max_limit"]
                    Customer.objects.create(
                        tenant=tenant,
                        name=username,
                        username=username,
                        password=password,
                        package=profile,
                        service_type=service_type,
                        status=status,
                        provisioning_status="imported",
                        provisioning_message="Imported from MikroTik migration",
                        extra=extra,
                    )
                    summary["created"] += 1
    return summary


def _router_migration_export_script(snapshot_url, callback_url):
    ppp_secret_url = f"{snapshot_url}/ppp-secret"
    hotspot_user_url = f"{snapshot_url}/hotspot-user"
    ppp_profile_url = f"{snapshot_url}/migration-pppoe-profile"
    hotspot_profile_url = f"{snapshot_url}/migration-hotspot-profile"
    ppp_active_url = f"{snapshot_url}/ppp-active"
    hotspot_active_url = f"{snapshot_url}/hotspot-active"
    hotspot_host_url = f"{snapshot_url}/hotspot-host"
    simple_queue_url = f"{snapshot_url}/simple-queue"
    return f""":log info "Billing SaaS migration: exporting existing router users, packages, and sessions";
        {_router_snapshot_fetch_script(snapshot_url)}
        :foreach p in=[/ppp profile find] do={{
            :local n [/ppp profile get $p name]; :local r ""; :local la ""; :local ra "";
            :do {{ :set r [/ppp profile get $p rate-limit] }} on-error={{}}
            :do {{ :set la [/ppp profile get $p local-address] }} on-error={{}}
            :do {{ :set ra [/ppp profile get $p remote-address] }} on-error={{}}
            :do {{ /tool fetch keep-result=no url=("{ppp_profile_url}?name=" . $n . "&rate_limit=" . $r . "&local_address=" . $la . "&remote_address=" . $ra) }} on-error={{ :log warning "Billing SaaS migration: PPP profile export failed" }}
        }}
        :foreach p in=[/ip hotspot user profile find] do={{
            :local n [/ip hotspot user profile get $p name]; :local r ""; :local s ""; :local t "";
            :do {{ :set r [/ip hotspot user profile get $p rate-limit] }} on-error={{}}
            :do {{ :set s [/ip hotspot user profile get $p shared-users] }} on-error={{}}
            :do {{ :set t [/ip hotspot user profile get $p session-timeout] }} on-error={{}}
            :do {{ /tool fetch keep-result=no url=("{hotspot_profile_url}?name=" . $n . "&rate_limit=" . $r . "&shared_users=" . $s . "&session_timeout=" . $t) }} on-error={{ :log warning "Billing SaaS migration: Hotspot profile export failed" }}
        }}
        :foreach s in=[/ppp secret find] do={{
            :local n [/ppp secret get $s name]; :local pw ""; :local pr ""; :local sv ""; :local dis ""; :local c "";
            :do {{ :set pw [/ppp secret get $s password] }} on-error={{}}
            :do {{ :set pr [/ppp secret get $s profile] }} on-error={{}}
            :do {{ :set sv [/ppp secret get $s service] }} on-error={{}}
            :do {{ :set dis [/ppp secret get $s disabled] }} on-error={{}}
            :do {{ :set c [/ppp secret get $s comment] }} on-error={{}}
            :local record {{"name"=$n;"password"=$pw;"profile"=$pr;"service"=$sv;"disabled"=$dis;"comment"=$c}};
            :local payload [:serialize to=json value=$record];
            :do {{ /tool fetch keep-result=no http-method=post http-header-field="Content-Type:application/json" http-data=$payload url="{ppp_secret_url}" }} on-error={{ :log warning "Billing SaaS migration: PPP secret export failed" }}
        }}
        :foreach u in=[/ip hotspot user find] do={{
            :local n [/ip hotspot user get $u name]; :local pw ""; :local pr ""; :local dis ""; :local lim ""; :local up ""; :local bin ""; :local bout "";
            :do {{ :set pw [/ip hotspot user get $u password] }} on-error={{}}
            :do {{ :set pr [/ip hotspot user get $u profile] }} on-error={{}}
            :do {{ :set dis [/ip hotspot user get $u disabled] }} on-error={{}}
            :do {{ :set lim [/ip hotspot user get $u limit-uptime] }} on-error={{}}
            :do {{ :set up [/ip hotspot user get $u uptime] }} on-error={{}}
            :do {{ :set bin [/ip hotspot user get $u bytes-in] }} on-error={{}}
            :do {{ :set bout [/ip hotspot user get $u bytes-out] }} on-error={{}}
            :local record {{"name"=$n;"password"=$pw;"profile"=$pr;"disabled"=$dis;"limit_uptime"=$lim;"uptime"=$up;"bytes_in"=$bin;"bytes_out"=$bout}};
            :local payload [:serialize to=json value=$record];
            :do {{ /tool fetch keep-result=no http-method=post http-header-field="Content-Type:application/json" http-data=$payload url="{hotspot_user_url}" }} on-error={{ :log warning "Billing SaaS migration: Hotspot user export failed" }}
        }}
        :foreach q in=[/queue simple find] do={{
            :local n [/queue simple get $q name]; :local target ""; :local max ""; :local dis ""; :local c "";
            :do {{ :set target [/queue simple get $q target] }} on-error={{}}
            :do {{ :set max [/queue simple get $q max-limit] }} on-error={{}}
            :do {{ :set dis [/queue simple get $q disabled] }} on-error={{}}
            :do {{ :set c [/queue simple get $q comment] }} on-error={{}}
            :local record {{"name"=$n;"target"=$target;"max_limit"=$max;"disabled"=$dis;"comment"=$c}};
            :local payload [:serialize to=json value=$record];
            :do {{ /tool fetch keep-result=no http-method=post http-header-field="Content-Type:application/json" http-data=$payload url="{simple_queue_url}" }} on-error={{ :log warning "Billing SaaS migration: simple queue export failed" }}
        }}
        :foreach a in=[/ppp active find] do={{
            :local n [/ppp active get $a name]; :local addr ""; :local caller ""; :local up ""; :local svc "";
            :do {{ :set addr [/ppp active get $a address] }} on-error={{}}
            :do {{ :set caller [/ppp active get $a caller-id] }} on-error={{}}
            :do {{ :set up [/ppp active get $a uptime] }} on-error={{}}
            :do {{ :set svc [/ppp active get $a service] }} on-error={{}}
            :do {{ /tool fetch keep-result=no url=("{ppp_active_url}?name=" . $n . "&address=" . $addr . "&caller_id=" . $caller . "&uptime=" . $up . "&service=" . $svc) }} on-error={{}}
        }}
        :foreach a in=[/ip hotspot active find] do={{
            :local u [/ip hotspot active get $a user]; :local addr ""; :local mac ""; :local up ""; :local bin ""; :local bout "";
            :do {{ :set addr [/ip hotspot active get $a address] }} on-error={{}}
            :do {{ :set mac [/ip hotspot active get $a mac-address] }} on-error={{}}
            :do {{ :set up [/ip hotspot active get $a uptime] }} on-error={{}}
            :do {{ :set bin [/ip hotspot active get $a bytes-in] }} on-error={{}}
            :do {{ :set bout [/ip hotspot active get $a bytes-out] }} on-error={{}}
            :do {{ /tool fetch keep-result=no url=("{hotspot_active_url}?user=" . $u . "&address=" . $addr . "&mac_address=" . $mac . "&uptime=" . $up . "&bytes_in=" . $bin . "&bytes_out=" . $bout) }} on-error={{}}
        }}
        :foreach h in=[/ip hotspot host find] do={{
            :local addr ""; :local mac ""; :local to ""; :local auth "";
            :do {{ :set addr [/ip hotspot host get $h address] }} on-error={{}}
            :do {{ :set mac [/ip hotspot host get $h mac-address] }} on-error={{}}
            :do {{ :set to [/ip hotspot host get $h to-address] }} on-error={{}}
            :do {{ :set auth [/ip hotspot host get $h authorized] }} on-error={{}}
            :do {{ /tool fetch keep-result=no url=("{hotspot_host_url}?address=" . $addr . "&mac_address=" . $mac . "&to_address=" . $to . "&authorized=" . $auth) }} on-error={{}}
        }}
        :do {{ /tool fetch keep-result=no url=("{callback_url}?mode=migration&identity=" . [/system identity get name] . "&version=" . [/system resource get version] . "&board=" . [/system resource get board-name]) }} on-error={{ :log warning "Billing SaaS migration callback failed" }}
        :put "Migration export completed. Return to Expressnet and run normal provisioning when ready.";
        """


def _voucher_hotspot_user_script(voucher, package=None):
    profile_name = _rsc_escape((package or {}).get("name") or voucher.get("package") or "default")
    username = _rsc_escape(voucher.get("username") or "")
    password = _rsc_escape(voucher.get("password") or "")
    code = _rsc_escape(voucher.get("code") or "")
    speed = normalize_rate_limit((package or {}).get("speed")) or ""
    rate_limit = f' rate-limit="{_rsc_escape(speed)}"' if speed else ""
    if not username:
        return ""
    lines = []
    if profile_name != "default":
        lines.append(f':do {{ /ip hotspot user profile add name="{profile_name}"{rate_limit} }} on-error={{}};')
        if speed:
            lines.append(f'/ip hotspot user profile set [find name="{profile_name}"] rate-limit="{_rsc_escape(speed)}";')
    lines.extend([
        f'/ip hotspot user remove [find name="{username}"];',
        f'/ip hotspot user add name="{username}" password="{password}" profile="{profile_name}" disabled=no comment="billing-saas-voucher:{code}";',
    ])
    return "\n".join(lines)


def _voucher_disable_script(voucher):
    username = _rsc_escape(voucher.get("username") or "")
    if not username:
        return ""
    return f':do {{ /ip hotspot user set [find name="{username}"] disabled=yes }} on-error={{}};'


def _voucher_delete_script(voucher):
    username = _rsc_escape(voucher.get("username") or "")
    code = _rsc_escape(voucher.get("code") or "")
    if not username:
        return f':do {{ /ip hotspot user remove [find comment="billing-saas-voucher:{code}"] }} on-error={{}};' if code else ""
    return (
        f':do {{ /ip hotspot active remove [find user="{username}"] }} on-error={{}};'
        f':do {{ /ip hotspot user remove [find name="{username}"] }} on-error={{}};'
        f':do {{ /ip hotspot user remove [find comment="billing-saas-voucher:{code}"] }} on-error={{}};'
    )


def _disable_voucher_on_router(request, voucher):
    if not has_mikrotik_credentials(request.tenant):
        raise RuntimeError("Router API credentials are not configured")
    username = str(voucher.get("username") or "").strip()
    if not username:
        return
    api = router_connect(request.tenant)
    try:
        users = api.path("ip", "hotspot", "user")
        existing = next(iter(users.select(proplist=(".id", "name"), name=username)), None)
        if existing and existing.get(".id"):
            users.update(**{".id": existing[".id"], "disabled": "yes"})
    finally:
        api.close()


def _delete_voucher_from_router(request, voucher):
    if not has_mikrotik_credentials(request.tenant):
        raise RuntimeError("Router API credentials are not configured")
    username = str(voucher.get("username") or "").strip()
    comment = f"billing-saas-voucher:{voucher.get('code') or ''}".strip()
    if not username and not voucher.get("code"):
        return
    api = router_connect(request.tenant)
    try:
        active = api.path("ip", "hotspot", "active")
        if username:
            for item in active.select(proplist=(".id", "user"), user=username):
                if item.get(".id"):
                    try:
                        active.remove(item[".id"])
                    except Exception:
                        pass
        users = api.path("ip", "hotspot", "user")
        matched = {}
        if username:
            matched.update({item.get(".id"): item for item in users.select(proplist=(".id", "name"), name=username)})
        if voucher.get("code"):
            matched.update({item.get(".id"): item for item in users.select(proplist=(".id", "comment"), comment=comment)})
        for item in matched.values():
            if item.get(".id"):
                try:
                    users.remove(item[".id"])
                except Exception:
                    pass
    finally:
        api.close()


def _rate_limit_fasttrack_exemption_script():
    """Compatibility placeholder for legacy agent payloads.

    FastTrack ordering is maintained through the native binary API in
    ``ensure_rate_limit_fasttrack_exemptions``.  Keeping its old deeply nested
    RouterOS script in customer/package imports caused ``expected end of
    command`` errors and prevented access activation entirely.
    """
    return ""


def _package_profile_script(package):
    """Generate an .rsc snippet that upserts one PPPoE or Hotspot package profile."""
    name = _rsc_escape(package.get("name") or "")
    if not name:
        return ""
    fasttrack_script = ""
    service_type = package_service_type(package)
    if service_type == "static":
        return fasttrack_script
    rate_limit = _rsc_escape(normalize_rate_limit(package.get("speed")) or "")
    rate_limit_field = f' rate-limit="{rate_limit}"'
    session_timeout = "" if package_is_bundle(package) else _rsc_escape(routeros_duration(package_duration_delta(package)) or "")
    session_timeout_field = f' session-timeout="{session_timeout}"' if session_timeout else ""
    if service_type == "pppoe":
        return (
            fasttrack_script
            + f':do {{ '
            f':if ([:len [/ppp profile find name="{name}"]] = 0) do={{'
            f' /ppp profile add name="{name}" local-address=192.168.88.1 remote-address=Expressnet-pool{rate_limit_field}{session_timeout_field} comment="billing-saas-package" }} '
            f'else={{ /ppp profile set [find name="{name}"] local-address=192.168.88.1 remote-address=Expressnet-pool{rate_limit_field}{session_timeout_field} comment="billing-saas-package" }}; '
            f'}} on-error={{ :log warning "Billing SaaS agent: PPPoE profile sync failed for {name}"; :error "PPPoE profile sync failed for {name}" }};'
            f':if ([:len [/ppp profile find name="{name}"]] = 0) do={{ :error "PPPoE profile missing after sync: {name}" }};'
        )
    return (
        fasttrack_script
        + f':do {{ /ppp profile remove [find name="{name}" comment="billing-saas-package"] }} on-error={{}};'
        f':do {{ '
        f':if ([:len [/ip hotspot user profile find name="{name}"]] = 0) do={{'
        f' /ip hotspot user profile add name="{name}"{rate_limit_field}{session_timeout_field} }} '
        f'else={{ /ip hotspot user profile set [find name="{name}"]{rate_limit_field}{session_timeout_field} }}; '
        f'}} on-error={{ :log warning "Billing SaaS agent: Hotspot profile sync failed for {name}"; :error "Hotspot profile sync failed for {name}" }};'
        f':if ([:len [/ip hotspot user profile find name="{name}"]] = 0) do={{ :error "Hotspot profile missing after sync: {name}" }};'
    )


def _package_profile_delete_script(package):
    """Generate an .rsc snippet that removes the package profile from the right RouterOS store."""
    name = _rsc_escape(package.get("name") or "")
    if not name:
        return ""
    if package_service_type(package) == "static":
        return ""
    if package_service_type(package) == "pppoe":
        return f':do {{ /ppp profile remove [find name="{name}" comment="billing-saas-package"] }} on-error={{}};'
    return f':do {{ /ip hotspot user profile remove [find name="{name}"] }} on-error={{}};'


def _delete_package_profile_from_router(tenant, package):
    if not has_mikrotik_credentials(tenant):
        return None
    name = str(package.get("name") or "").strip()
    if not name:
        return None
    service_type = package_service_type(package)
    if service_type == "static":
        return None
    api = router_connect(tenant)
    try:
        path = ("ppp", "profile") if service_type == "pppoe" else ("ip", "hotspot", "user", "profile")
        router_path = api.path(*path)
        for item in router_path.select(proplist=(".id", "name", "comment"), name=name):
            if not item.get(".id"):
                continue
            if service_type == "pppoe" and str(item.get("comment") or "") != "billing-saas-package":
                continue
            router_path.remove(item[".id"])
        return True
    finally:
        api.close()


def _hotspot_captive_file_script(tenant, base_url=None):
    """Install a local payment-portal redirect before refreshing templates.

    A customer must still reach the payment page if a transient HTTPS fetch
    fails while the router is provisioning. The local files carry the
    RouterOS client context (IP, MAC and login URL); the verified fetch below
    may then replace them with the richer hosted templates.
    """
    portal_url = captive_portal_url(tenant, base_url)
    fallback_files = {
        "Expressnet-hotspot/login.html": expressnet_hotspot_file_html("login.html", portal_url) or hotspot_login_redirect_html(portal_url),
        "Expressnet-hotspot/alogin.html": expressnet_hotspot_file_html("alogin.html", portal_url) or hotspot_alogin_redirect_html(portal_url),
        "Expressnet-hotspot/redirect.html": expressnet_hotspot_file_html("redirect.html", portal_url) or hotspot_redirect_html(portal_url),
        "Expressnet-hotspot/error.html": expressnet_hotspot_file_html("error.html", portal_url) or hotspot_error_redirect_html(portal_url),
    }
    return (
        routeros_hotspot_file_script(fallback_files, "Expressnet captive portal")
        + " "
        + routeros_hotspot_fetch_script(portal_url, "Expressnet captive portal")
    )


def _queue_all_customer_secrets(request):
    """Queue a sync-secrets command that pushes every existing customer to the router."""
    tenant_id = request.tenant["id"]
    customers = list_children(f"tenants/{tenant_id}/customers")
    packages = {
        str(package.get("name") or ""): package
        for package in list_children(f"tenants/{tenant_id}/packages")
        if package.get("name")
    }
    customers = [
        {**customer, "speed": (packages.get(str(customer.get("package") or "")) or {}).get("speed")}
        for customer in customers
    ]
    script = "".join(_customer_secret_script(c) for c in customers)
    if script:
        _queue_router_command(request, {
            "type": "sync_secrets",
            "script": script,
            "customer_ids": [customer.get("id") for customer in customers if customer.get("id")],
        })


def _queue_router_command(request, command_data):
    tenant_id = request.tenant["id"]
    return _queue_router_command_for_tenant(tenant_id, command_data, request.tenant)


def _agent_poll_interval():
    """RouterOS scheduler interval for the cloud agent poll (e.g. ``2s``).

    The agent is how a paid customer's access reaches the router, so this is
    the worst-case activation delay. Clamped to 2-60 seconds to prevent
    overlapping RouterOS fetch/import jobs.
    """
    seconds = max(2, min(60, int(getattr(settings, "ROUTER_AGENT_POLL_SECONDS", 2) or 2)))
    return f"{seconds}s"


def _router_connector_token(tenant_id, router_id="primary"):
    """Issue a scoped, expiring credential for one router's HTTPS connector."""
    try:
        token_days = max(1, int(os.getenv("ROUTER_AGENT_TOKEN_DAYS", "30")))
    except ValueError:
        token_days = 30
    return jwt.encode(
        {
            "purpose": "mikrotik_agent",
            "tenant_id": str(tenant_id),
            "router_id": str(router_id or "primary"),
            "exp": utcnow() + timedelta(days=token_days),
        },
        _get_jwt_secret("JWT_SECRET"),
        algorithm="HS256",
    )


def _router_connector_scheduler_event(poll_url):
    """Return the small RouterOS event body used by each tenant router.

    Keeping it separate lets the watchdog recreate the polling scheduler with
    the exact same signed, certificate-checked URL if an operator disables or
    deletes it.  That is essential for NATed routers: the platform has no
    inbound path with which to repair a missing scheduler.
    """
    return (
        ':do { /file remove [find name="billing-saas-cmd.rsc"] } on-error={}; '
        f':do {{ /tool fetch check-certificate=yes url="{_rsc_escape(poll_url)}" dst-path=billing-saas-cmd.rsc }} '
        'on-error={ :log warning "Expressnet connector: command fetch failed" }; '
        ':if ([:len [/file find name="billing-saas-cmd.rsc"]] > 0) do={ :do { /import billing-saas-cmd.rsc } '
        'on-error={ :log warning "Expressnet connector: command import failed" } };'
    )


def _router_connector_scheduler_script(poll_url, replace=True):
    """Install a self-healing, certificate-checked outbound router agent.

    Every router receives two independent scheduler entries.  The worker
    performs the short poll; the watchdog runs less frequently and recreates
    the worker if it was removed, or re-enables it if it was disabled.  The
    watchdog remains entirely local to RouterOS, so it works behind NAT and
    continues to use the tenant/router-scoped signed URL.
    """
    interval = _agent_poll_interval()
    worker_name = "billing-saas-agent"
    watchdog_name = "billing-saas-agent-watchdog"
    worker_event = _router_connector_scheduler_event(poll_url)
    escaped_worker_event = _rsc_escape(worker_event)
    worker_add = (
        f'/system scheduler add name="{worker_name}" interval={interval} '
        'comment="Expressnet secure outbound connector" '
        f'on-event="{escaped_worker_event}"'
    )
    # RouterOS stores the event body as a local string before re-adding the
    # worker; this avoids deeply nested quoted on-event blocks and keeps the
    # recovery action parser-safe on RouterOS v6 and v7.
    watchdog_event = (
        f':local billingAgentEvent "{escaped_worker_event}"; '
        f':local billingAgent [/system scheduler find where name="{worker_name}"]; '
        ':if ([:len $billingAgent] = 0) do={ '
        f'/system scheduler add name="{worker_name}" interval={interval} '
        'comment="Expressnet secure outbound connector" on-event=$billingAgentEvent; '
        f'}} else={{ /system scheduler enable $billingAgent; /system scheduler set $billingAgent interval={interval}; }};'
    )
    replace_script = ""
    if replace:
        replace_script = (
            f':do {{ /system scheduler remove [find name="{worker_name}"] }} on-error={{}}; '
            f':do {{ /system scheduler remove [find name="{watchdog_name}"] }} on-error={{}}; '
        )
    return (
        replace_script
        + worker_add
        + '; '
        + f'/system scheduler add name="{watchdog_name}" interval=1m start-time=startup '
        'comment="Expressnet agent self-healing watchdog" '
        f'on-event="{_rsc_escape(watchdog_event)}";'
    )


def _router_connector_watchdog_ensure_script(poll_url):
    """Install or re-enable the local watchdog without disturbing the worker.

    This is returned on an ordinary empty poll so routers provisioned before
    the watchdog rollout receive it automatically.  The worker itself is not
    removed or replaced while it is executing its own scheduled poll.
    """
    worker_name = "billing-saas-agent"
    watchdog_name = "billing-saas-agent-watchdog"
    interval = _agent_poll_interval()
    worker_event = _router_connector_scheduler_event(poll_url)
    escaped_worker_event = _rsc_escape(worker_event)
    watchdog_event = (
        f':local billingAgentEvent "{escaped_worker_event}"; '
        f':local billingAgent [/system scheduler find where name="{worker_name}"]; '
        ':if ([:len $billingAgent] = 0) do={ '
        f'/system scheduler add name="{worker_name}" interval={interval} '
        'comment="Expressnet secure outbound connector" on-event=$billingAgentEvent; '
        f'}} else={{ /system scheduler enable $billingAgent; /system scheduler set $billingAgent interval={interval}; }};'
    )
    return (
        f':local billingWatchdog [/system scheduler find where name="{watchdog_name}"]; '
        ':if ([:len $billingWatchdog] = 0) do={ '
        f'/system scheduler add name="{watchdog_name}" interval=1m start-time=startup '
        'comment="Expressnet agent self-healing watchdog" '
        f'on-event="{_rsc_escape(watchdog_event)}"; '
        '} else={ /system scheduler enable $billingWatchdog; };'
    )


def _agent_liveness_cache_key(tenant_id):
    return f"router-agent-live:{tenant_id}"


def _agent_fresh_seconds():
    """Keep the payment freshness window safely above the poll interval."""
    configured = int(getattr(settings, "ROUTER_AGENT_FRESH_SECONDS", 10) or 10)
    poll_seconds = max(2, min(60, int(getattr(settings, "ROUTER_AGENT_POLL_SECONDS", 2) or 2)))
    return max(configured, poll_seconds * 3 + 1)


def _agent_is_fresh(tenant):
    """Return recent agent liveness without requiring a tenant JSON write."""
    tenant_id = str((tenant or {}).get("id") or "")
    if tenant_id:
        try:
            if cache.get(_agent_liveness_cache_key(tenant_id)):
                return True
        except Exception:
            logger.warning("Router agent liveness cache unavailable tenant=%s", tenant_id, exc_info=True)
    last_seen = parse_datetime(str((tenant or {}).get("mikrotik_last_seen_at") or ""))
    if last_seen and timezone.is_naive(last_seen):
        last_seen = timezone.make_aware(last_seen, timezone.get_current_timezone())
    return bool(last_seen and (timezone.now() - last_seen).total_seconds() <= _agent_fresh_seconds())


def _command_targets_router(command, router_id, allow_legacy_primary=False):
    """Keep one router's agent from consuming another router's work.

    Untargeted legacy commands remain assigned to the original primary router
    rather than being broadcast to every router in a growing tenant. A
    one-router installation may have been provisioned with an older,
    non-primary connector token; that sole agent can safely claim its legacy
    commands when ``allow_legacy_primary`` is explicit.
    """
    target = str((command or {}).get("router_id") or "").strip()
    return target == str(router_id or "primary") if target else (
        str(router_id or "primary") == "primary" or allow_legacy_primary
    )


def _single_router_agent_can_claim_legacy_commands(tenant, router_id):
    """Allow a renamed connector to recover primary commands for one router."""
    if str(router_id or "primary") == "primary":
        return False
    return len(dict((tenant or {}).get("linked_routers") or {})) <= 1


def _default_router_command_id(tenant):
    """Resolve the one router that should receive an unscoped command."""
    linked_routers = dict((tenant or {}).get("linked_routers") or {})
    agent_router_id = str((tenant or {}).get("mikrotik_agent_router_id") or "").strip()
    if agent_router_id and len(linked_routers) <= 1:
        return agent_router_id
    if len(linked_routers) == 1:
        return str(next(iter(linked_routers)))
    return "primary"


def _queue_router_command_for_tenant(tenant_id, command_data, tenant_data=None):
    # See _queue_router_ports_command: use a row lock for every command type,
    # not just port assignments, because all of them share the same JSON list.
    with transaction.atomic():
        locked_tenant = Tenant.objects.select_for_update().get(pk=tenant_id)
        locked_data = locked_tenant.as_dict(include_id=True)
        tenant_subdomain = tenant_subdomain_label(locked_data)
        if str(locked_data.get("subdomain") or "").strip().lower() != tenant_subdomain:
            # Backfill legacy accounts at the same point their command is
            # created. This keeps every agent command tied to a tenant-owned
            # hostname, rather than relying on a one-off migration or a
            # later dashboard visit.
            locked_tenant.apply_data({
                "subdomain": tenant_subdomain,
                "subdomain_assigned_at": iso_now(),
            })
            locked_data["subdomain"] = tenant_subdomain
        commands = [
            command for command in (locked_data.get("pending_router_commands") or [])
            if command.get("status") in {"pending", "delivered"}
        ][-30:]
        dedupe_key = str(command_data.get("dedupe_key") or "").strip()
        command_router_id = str(command_data.get("router_id") or _default_router_command_id(locked_data)).strip() or "primary"
        if dedupe_key:
            existing = next((
                command for command in commands
                if command.get("dedupe_key") == dedupe_key
                and command.get("status") in {"pending", "delivered"}
                and _command_targets_router(command, command_router_id)
            ), None)
            if existing:
                return ok({
                    "success": True,
                    "queued": True,
                    "deduplicated": True,
                    "message": "An equivalent router command is already queued.",
                    "command_id": existing.get("id") or "",
                })
        command_id = secrets.token_hex(8)
        if command_data.get("type") == "reboot":
            script = '/system reboot;'
        else:
            script = command_data.get("script", "")
        commands.append({
            "id": command_id,
            **command_data,
            "router_id": command_router_id,
            "tenant_subdomain": tenant_subdomain,
            "script": script,
            "status": "pending",
            "created_at": iso_now(),
        })
        locked_tenant.apply_data({"pending_router_commands": commands})
        locked_tenant.save()
    logger.info("Router command queued tenant=%s command=%s type=%s", tenant_id, command_id, command_data.get("type") or "router")
    publish_realtime_event(
        tenant_id,
        "router.command.queued",
        {
            "command_id": command_id,
            "command_type": command_data.get("type") or "router",
            "status": "pending",
        },
    )
    return ok({
        "success": True,
        "queued": True,
        "message": "Command queued and will be applied on next router poll (usually within 30s).",
        "command_id": command_id,
    })


def _recover_stale_agent_port_assignment(tenant_id):
    """Recreate an unacknowledged port move with the compact agent script."""
    with transaction.atomic():
        locked_tenant = Tenant.objects.select_for_update().get(pk=tenant_id)
        tenant = locked_tenant.as_dict(include_id=True)
        commands = list(tenant.get("pending_router_commands") or [])
        assignments = dict(tenant.get("router_port_assignments") or {})
        stale_command_ids = {
            str(command.get("id"))
            for command in commands
            if command.get("type") == "configure_ports"
            and command.get("status") == "delivered"
            and int(command.get("delivery_attempts") or 0) >= 3
            and command.get("id")
        }
        interfaces = [
            str(name)
            for name, assignment in assignments.items()
            if isinstance(assignment, dict)
            and str(assignment.get("status") or "").lower() == "delivered"
            and str(assignment.get("command_id") or "") in stale_command_ids
        ]
        if not interfaces:
            return False
        if any(
            command.get("type") == "configure_ports"
            and command.get("status") == "pending"
            and set(command.get("interfaces") or []) == set(interfaces)
            for command in commands
        ):
            return False

        bridge = next(
            (
                str((assignments.get(name) or {}).get("bridge") or "").strip()
                for name in interfaces
                if (assignments.get(name) or {}).get("bridge")
            ),
            mikrotik_managed_bridge_name(tenant),
        )
        service_type = "both" if any(
            str((assignments.get(name) or {}).get("service_type") or "").lower() == "both"
            for name in interfaces
        ) else "hotspot"
        command_id = secrets.token_hex(8)
        command = {
            "id": command_id,
            "type": "configure_ports",
            "router_id": _default_router_command_id(tenant),
            "interfaces": interfaces,
            "interface": interfaces[0] if len(interfaces) == 1 else None,
            "service_type": service_type,
            "bridge": bridge,
            "priority": "port_recovery",
            "script": _build_agent_port_move_script(interfaces, bridge, service_type),
            "status": "pending",
            "created_at": iso_now(),
        }
        commands.append(command)
        for name in interfaces:
            assignment = dict(assignments.get(name) or {})
            assignment.update({"status": "queued", "command_id": command_id, "updated_at": iso_now()})
            assignments[name] = assignment
        locked_tenant.apply_data({
            "pending_router_commands": commands[-40:],
            "router_port_assignments": assignments,
        })
        locked_tenant.save()
    logger.info("Queued compact recovery port assignment tenant=%s interfaces=%s", tenant_id, ",".join(interfaces))
    return True


def _rebuild_agent_sync_script(tenant_id, command):
    """Replace legacy oversized package/customer commands before import.

    Pending commands are persisted in Tenant.extra.  Without rebuilding them,
    routers continue fetching the old nested FastTrack/autologin payload even
    after the server has been upgraded, which is exactly the parse error seen
    in the supplied RouterOS log.
    """
    command_type = command.get("type")
    if command_type == "sync_packages":
        package_ids = [str(value) for value in (command.get("package_ids") or []) if str(value)]
        packages = InternetPackage.objects.filter(tenant_id=tenant_id)
        if package_ids:
            packages = packages.filter(pk__in=package_ids)
        rebuilt = "".join(_package_profile_script(package.as_dict()) for package in packages)
        if rebuilt:
            logger.info(
                "Rebuilt legacy MikroTik package command tenant=%s command=%s packages=%s",
                tenant_id,
                command.get("id"),
                packages.count(),
            )
        return rebuilt or str(command.get("script") or "")
    if command_type != "sync_secrets":
        return str(command.get("script") or "")
    customer_ids = [str(value) for value in (command.get("customer_ids") or []) if str(value)]
    if not customer_ids:
        return str(command.get("script") or "")
    customers = Customer.objects.filter(tenant_id=tenant_id, pk__in=customer_ids)
    packages = {
        str(package.name or "").strip().casefold(): package.as_dict()
        for package in InternetPackage.objects.filter(tenant_id=tenant_id)
    }
    parts = []
    for customer in customers:
        payload = customer.as_dict()
        payload["paid_access"] = bool(command.get("paid_access"))
        package = packages.get(str(payload.get("package") or "").strip().casefold()) or {}
        payload["speed"] = package.get("speed") or payload.get("speed")
        parts.append(_customer_secret_script(
            payload,
            include_network_baseline=not bool(command.get("paid_access")),
        ))
    rebuilt = "".join(part for part in parts if part)
    if rebuilt:
        logger.info(
            "Rebuilt legacy MikroTik customer command tenant=%s command=%s customers=%s",
            tenant_id,
            command.get("id"),
            len(parts),
        )
    return rebuilt or str(command.get("script") or "")


def _tenant_value(tenant, *keys):
    for key in keys:
        value = (tenant or {}).get(key)
        if value not in (None, ""):
            return str(value).strip()
    extra = (tenant or {}).get("extra") or {}
    if isinstance(extra, dict):
        for key in keys:
            value = extra.get(key)
            if value not in (None, ""):
                return str(value).strip()
    return ""


def _config_value(tenant, env_names, tenant_keys=(), default=""):
    for name in env_names:
        value = os.getenv(name)
        if value not in (None, ""):
            return str(value).strip()
    value = _tenant_value(tenant, *tenant_keys)
    return value if value else default


def _default_wireguard_endpoint(base_url=""):
    configured = os.getenv("PUBLIC_BASE_URL") or os.getenv("APP_BASE_URL") or base_url
    host = urlparse(str(configured or "")).netloc.split("@")[-1].split(":")[0]
    return host or ""


def _default_wireguard_router_tunnel_ip(tenant):
    seed = str((tenant or {}).get("id") or "expressnet")
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    third_octet = 10 + (digest[0] % 220)
    fourth_octet = 2 + (digest[1] % 240)
    return f"10.9.{third_octet}.{fourth_octet}/16"


def _router_api_allowed_sources():
    """Return validated platform egress networks allowed to reach API-SSL."""
    values = []
    for value in str(os.getenv("ROUTER_API_ALLOWED_SOURCES") or "").split(","):
        value = value.strip()
        if not value:
            continue
        try:
            values.append(str(ipaddress.ip_network(value, strict=False)))
        except ValueError:
            logger.warning("Ignoring invalid ROUTER_API_ALLOWED_SOURCES entry: %s", value)
    return values


def _router_api_public_host(value):
    """Return a safe public DNS name or IP reported by a provisioned router."""
    candidate = str(value or "").strip().lower().rstrip(".")
    if not candidate or len(candidate) > 253:
        return ""
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        pass
    labels = candidate.split(".")
    if len(labels) < 2 or any(
        not label
        or len(label) > 63
        or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
        for label in labels
    ):
        return ""
    return candidate


def _is_non_public_ip(value):
    """Return True for addresses that need an explicit private-network route."""
    try:
        address = ipaddress.ip_address(str(value or "").strip().split("/", 1)[0])
    except ValueError:
        return False
    return (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_unspecified
    )


def _radsec_platform_pki_ready():
    """Whether the platform can issue a router-specific client bundle."""
    try:
        _radsec_ca_material()
    except (OSError, ValueError):
        return False
    return True


def _radsec_ca_material():
    """Load legacy secret-store material or Docker-generated PKI files."""
    certificate_b64 = str(os.getenv("RADSEC_CA_CERT_PEM_B64") or "").strip()
    key_b64 = str(os.getenv("RADSEC_CA_KEY_PEM_B64") or "").strip()
    if certificate_b64 or key_b64:
        if not certificate_b64 or not key_b64:
            raise ValueError("both RadSec CA values are required")
        return base64.b64decode(certificate_b64), base64.b64decode(key_b64)

    certificate_file = Path(str(os.getenv("RADSEC_CA_CERT_FILE") or ""))
    key_file = Path(str(os.getenv("RADSEC_CA_KEY_FILE") or ""))
    if not certificate_file.is_file() or not key_file.is_file():
        raise ValueError("RadSec platform CA is not configured")
    return certificate_file.read_bytes(), key_file.read_bytes()


def _radsec_public_host():
    """Use the platform domain by default so no RADIUS-host variable is needed."""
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


def _remote_radius_auth_enabled(tenant=None):
    """Keep all customer authentication on local RouterOS accounts."""
    return False


def _radsec_client_common_name(provision_payload):
    client_id = re.sub(r"[^a-zA-Z0-9-]", "", str((provision_payload or {}).get("radsec_client_id") or ""))
    if not client_id:
        return ""
    return f"expressnet-radsec-{client_id[:32]}"


def _radsec_nas_placeholder(provision_payload):
    """Return a stable, non-routable NAS address for one RadSec identity.

    RadSec tenant selection is based on the client-certificate CN injected by
    the native RadSec listener, not on the router's public (and often CGNAT) address.  The
    model still requires an IP address and requires it to be unique per
    tenant, so use a deterministic address from the RFC 2544 benchmarking
    range.  This record exists before the router's first Access-Request.
    """
    common_name = _radsec_client_common_name(provision_payload)
    if not common_name:
        raise ValueError("Provisioning token is missing its RadSec client identity")
    # 198.18.0.0/15 has 131,070 usable addresses. Do not use a router's WAN
    # address here: it can change or be shared by several routers behind NAT.
    offset = int.from_bytes(hashlib.sha256(common_name.encode("utf-8")).digest()[:4], "big") % 131070 + 1
    return str(ipaddress.IPv4Address(int(ipaddress.IPv4Address("198.18.0.0")) + offset))


def _ensure_radsec_nas_client(tenant_obj, provision_payload, shared_secret="radsec"):
    """Register the client identity before its RouterOS RadSec config is sent."""
    from billing_api.models import RadiusNasClient

    common_name = _radsec_client_common_name(provision_payload)
    placeholder_ip = _radsec_nas_placeholder(provision_payload)
    nas_client, _ = RadiusNasClient.objects.update_or_create(
        tenant=tenant_obj,
        nas_ip=placeholder_ip,
        defaults={"shared_secret": shared_secret, "identifier": common_name},
    )
    return nas_client


def _radsec_client_bundle(provision_payload):
    """Issue a per-router PKCS#12 client certificate from platform CA secrets."""
    if not _radsec_platform_pki_ready():
        raise ValueError("RadSec platform CA is not configured")
    try:
        certificate_pem, private_key_pem = _radsec_ca_material()
        ca_certificate = x509.load_pem_x509_certificate(certificate_pem)
        key_password = str(os.getenv("RADSEC_CA_KEY_PASSWORD") or "").encode() or None
        ca_private_key = serialization.load_pem_private_key(
            private_key_pem,
            password=key_password,
        )
    except Exception as exc:
        raise ValueError("RadSec platform CA material is invalid") from exc
    common_name = _radsec_client_common_name(provision_payload)
    if not common_name:
        raise ValueError("Provisioning token is missing its RadSec client identity")
    now = datetime.now(dt_timezone.utc)
    client_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    client_certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
        .issuer_name(ca_certificate.subject)
        .public_key(client_private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .sign(ca_private_key, hashes.SHA256())
    )
    return pkcs12.serialize_key_and_certificates(
        common_name.encode(), client_private_key, client_certificate, [ca_certificate], serialization.NoEncryption()
    )


def _router_api_ssl_common_name(provision_payload):
    tenant_id = str((provision_payload or {}).get("tenant_id") or "").strip()
    router_id = str((provision_payload or {}).get("router_id") or "primary").strip()
    if not tenant_id:
        raise ValueError("Provisioning token is missing its tenant identity")
    return f"expressnet-router-{tenant_id}-{router_id}"[:64]


def _router_api_ca_material():
    """Load the API CA without changing the existing RadSec trust chain."""
    try:
        api_cert = str(os.getenv("ROUTER_API_CA_CERT_PEM_B64") or "").strip()
        api_key = str(os.getenv("ROUTER_API_CA_KEY_PEM_B64") or "").strip()
        if api_cert or api_key:
            if not api_cert or not api_key:
                raise ValueError("both router API CA values are required")
            certificate_pem, private_key_pem = base64.b64decode(api_cert), base64.b64decode(api_key)
        else:
            certificate_pem, private_key_pem = _radsec_ca_material()
        ca_certificate = x509.load_pem_x509_certificate(certificate_pem)
        key_password = str((os.getenv("ROUTER_API_CA_KEY_PASSWORD") if api_cert else os.getenv("RADSEC_CA_KEY_PASSWORD")) or "").encode() or None
        ca_private_key = serialization.load_pem_private_key(private_key_pem, password=key_password)
    except Exception as exc:
        raise ValueError("platform CA material is invalid") from exc
    return ca_certificate, ca_private_key


def _sign_router_api_csr(provision_payload, csr_pem, verified_host):
    """Sign a router-generated public key using an independently verified host.

    The caller must bind verified_host to this router's authenticated enrollment.
    CSR-supplied identity and extensions are deliberately not copied.
    """
    if not isinstance(csr_pem, bytes) or len(csr_pem) > 16384:
        raise ValueError("invalid router CSR")
    try:
        csr = x509.load_pem_x509_csr(csr_pem)
        if not csr.is_signature_valid:
            raise ValueError("invalid CSR signature")
        public_key = csr.public_key()
        if not isinstance(public_key, rsa.RSAPublicKey) or public_key.key_size < 2048:
            raise ValueError("router CSR requires an RSA key of at least 2048 bits")
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid router CSR") from exc
    host = _router_api_public_host(verified_host)
    if not host or _is_non_public_ip(host):
        raise ValueError("a verified public router hostname or IP is required")
    try:
        san = x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        san = x509.DNSName(host)
    ca_certificate, ca_private_key = _router_api_ca_material()
    now = datetime.now(dt_timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, _router_api_ssl_common_name(provision_payload))]))
        .issuer_name(ca_certificate.subject)
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([san]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_private_key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM)


def _router_api_ssl_bundle(provision_payload):
    """Issue the legacy API-SSL bundle during existing provisioning."""
    tenant_id = str(provision_payload.get("tenant_id") or "")
    tenant = ref(f"tenants/{tenant_id}").get() or {}
    ca_certificate, ca_private_key = _router_api_ca_material()
    names = []
    for candidate in {
        str(tenant.get("mikrotik_host") or "").split("/", 1)[0],
        str(tenant.get("mikrotik_vpn_tunnel_ip") or "").split("/", 1)[0],
        _default_wireguard_router_tunnel_ip({"id": tenant_id}).split("/", 1)[0],
    }:
        if not candidate:
            continue
        try:
            names.append(x509.IPAddress(ipaddress.ip_address(candidate)))
        except ValueError:
            names.append(x509.DNSName(candidate))
    if not names:
        raise ValueError("router has no address for API-SSL certificate")
    now = datetime.now(dt_timezone.utc)
    common_name = _router_api_ssl_common_name(provision_payload)
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
        .issuer_name(ca_certificate.subject)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_private_key, hashes.SHA256())
    )
    return common_name, pkcs12.serialize_key_and_certificates(
        common_name.encode(), private_key, certificate, [ca_certificate], serialization.NoEncryption()
    )


def _radsec_ca_certificate():
    if not _radsec_platform_pki_ready():
        raise ValueError("RadSec platform CA is not configured")
    try:
        certificate_pem, _ = _radsec_ca_material()
        return x509.load_pem_x509_certificate(certificate_pem)
    except Exception as exc:
        raise ValueError("RadSec platform CA certificate is invalid") from exc


def _provision_payload_or_response(token):
    try:
        payload = jwt.decode(token, _get_jwt_secret("JWT_SECRET"), algorithms=["HS256"])
    except jwt.ExpiredSignatureError:
        return None, HttpResponse("Provisioning token expired", status=401, content_type="text/plain")
    except jwt.InvalidTokenError:
        return None, HttpResponse("Invalid provisioning token", status=401, content_type="text/plain")
    if payload.get("purpose") != "mikrotik_provision":
        return None, HttpResponse("Invalid provisioning token purpose", status=403, content_type="text/plain")
    return payload, None


def _provision_bootstrap_token(payload):
    """Issue a credential for completion only after the command is fetched."""
    bootstrap_payload = {**payload, "bootstrap_only": True, "enrollment_id": secrets.token_urlsafe(24), "exp": utcnow() + timedelta(hours=2)}
    return jwt.encode(bootstrap_payload, _get_jwt_secret("JWT_SECRET"), algorithm="HS256")


def _router_enrollment_cache_key(payload):
    enrollment_id = str(payload.get("enrollment_id") or "")
    if not payload.get("bootstrap_only") or not enrollment_id:
        raise ValueError("router enrollment credential required")
    return "router-api-enrollment:" + hashlib.sha256(enrollment_id.encode()).hexdigest()


def _router_enrollment_peer(request):
    """Read Railway's client IP only for requests arriving via its private proxy."""
    try:
        remote = ipaddress.ip_address(str(request.META.get("REMOTE_ADDR") or ""))
        forwarded = str(request.META.get("HTTP_X_REAL_IP") or "").strip()
        trusted_proxies = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fc00::/7"))
        if forwarded and any(remote.version == subnet.version and remote in subnet for subnet in trusted_proxies):
            return str(ipaddress.ip_address(forwarded))
        return str(remote)
    except ValueError:
        return ""


def _router_enrollment_public_host(host, peer):
    """Bind a public IP or MikroTik Cloud name to the requesting public IP."""
    host = _router_api_public_host(host)
    try:
        address = ipaddress.ip_address(peer)
        if not address.is_global:
            return ""
        try:
            return host if ipaddress.ip_address(host) == address else ""
        except ValueError:
            if not host.endswith(".sn.mynetname.net"):
                return ""
            resolved = {item[4][0] for item in socket.getaddrinfo(host, None, 0, socket.SOCK_STREAM)}
            return host if str(address) in resolved else ""
    except (ValueError, OSError):
        return ""


def _provision_command_expiry():
    return utcnow() + timedelta(minutes=10)


def _wireguard_server_config(tenant, base_url=""):
    public_key = _config_value(
        tenant,
        ("WG_SERVER_PUBLIC_KEY", "WG_PUBLIC_KEY", "WIREGUARD_SERVER_PUBLIC_KEY", "WIREGUARD_PUBLIC_KEY", "VPN_SERVER_PUBLIC_KEY"),
        ("wg_server_public_key", "wireguard_server_public_key", "vpn_server_public_key"),
    )
    endpoint = _config_value(
        tenant,
        ("WG_SERVER_ENDPOINT", "WG_SERVER_PUBLIC_IP", "WIREGUARD_SERVER_ENDPOINT", "WIREGUARD_ENDPOINT", "VPN_SERVER_ENDPOINT"),
        ("wg_server_endpoint", "wg_server_public_ip", "wireguard_server_endpoint", "vpn_server_endpoint"),
        _default_wireguard_endpoint(base_url),
    )
    port = _config_value(
        tenant,
        ("WG_SERVER_PORT", "WIREGUARD_SERVER_PORT", "WIREGUARD_PORT", "VPN_SERVER_PORT"),
        ("wg_server_port", "wireguard_server_port", "vpn_server_port"),
        "51820",
    )
    tunnel_ip = _config_value(
        tenant,
        ("WG_SERVER_TUNNEL_IP", "WIREGUARD_SERVER_TUNNEL_IP", "VPN_SERVER_TUNNEL_IP"),
        ("wg_server_tunnel_ip", "wireguard_server_tunnel_ip", "vpn_server_tunnel_ip"),
        "10.9.0.1",
    ).split("/")[0]
    missing = []
    if not public_key:
        missing.append("WG_SERVER_PUBLIC_KEY")
    if not endpoint:
        missing.append("WG_SERVER_ENDPOINT")
    # A private endpoint is valid only when the deployment explicitly opts in.
    # Otherwise RouterOS may stall while resolving/reaching an address that is
    # only available inside the server's private network.
    allow_private_endpoint = str(os.getenv("ALLOW_PRIVATE_WG_ENDPOINT", "")).lower() in {"1", "true", "yes", "on"}
    if endpoint and _is_non_public_ip(endpoint) and not allow_private_endpoint:
        missing.append("WG_SERVER_ENDPOINT_PUBLIC")
        endpoint = ""
    if not tunnel_ip:
        missing.append("WG_SERVER_TUNNEL_IP")
    return {
        "public_key": public_key,
        "endpoint": endpoint,
        "port": port,
        "tunnel_ip": tunnel_ip,
        "missing": missing,
        "ready": not missing,
    }


def _radius_server_config(tenant, wg_config=None, base_url=""):
    wg_config = wg_config or _wireguard_server_config(tenant, base_url)
    # Use RadSec (RADIUS over mutually authenticated TLS) for router-to-cloud
    # AAA. The internal Django policy process remains UDP on loopback only;
    # RouterOS reaches the public endpoint through mutually authenticated TLS.
    transport = _config_value(
        tenant,
        ("RADIUS_TRANSPORT",),
        ("radius_transport",),
        "radsec",
    ).lower()
    radsec = transport == "radsec"
    server_ip = _config_value(
        tenant,
        ("RADIUS_RADSEC_HOST", "RADIUS_SERVER_IP", "RADIUS_SERVER_HOST", "RADIUS_HOST_IP") if radsec else ("RADIUS_SERVER_IP", "RADIUS_SERVER_HOST", "RADIUS_HOST_IP"),
        ("radius_radsec_host", "radius_server_ip", "radius_server_host", "radius_host_ip") if radsec else ("radius_server_ip", "radius_server_host", "radius_host_ip"),
        _radsec_public_host() if radsec else "",
    )
    platform_pki_ready = _radsec_platform_pki_ready() if radsec else True
    source_ip = _config_value(
        tenant,
        ("RADIUS_SOURCE_IP", "RADIUS_CLIENT_SOURCE_IP"),
        ("radius_source_ip", "radius_client_source_ip"),
    )
    configured_auth_port = _config_value(
        tenant,
        ("RADIUS_RADSEC_PORT", "RAILWAY_TCP_PROXY_PORT", "RADIUS_AUTH_PORT") if radsec else ("RADIUS_AUTH_PORT",),
        ("radius_radsec_port", "radius_auth_port") if radsec else ("radius_auth_port",),
        "2083" if radsec else "1812",
    )
    auth_port = configured_auth_port
    acct_port = auth_port if radsec else _config_value(tenant, ("RADIUS_ACCT_PORT",), ("radius_acct_port",), "1813")
    private_without_tunnel = False
    if _is_non_public_ip(server_ip):
        tunnel_ip = str(wg_config.get("tunnel_ip") or "").split("/", 1)[0]
        if wg_config.get("ready") and tunnel_ip:
            if str(server_ip).split("/", 1)[0] != tunnel_ip:
                logger.warning("Ignoring private RADIUS host %s because it does not match the configured WireGuard RADIUS address", server_ip)
                server_ip = ""
                private_without_tunnel = True
            else:
                source_ip = source_ip or str((tenant or {}).get("wg_tunnel_ip") or os.getenv("WG_ROUTER_TUNNEL_IP") or os.getenv("WIREGUARD_ROUTER_TUNNEL_IP") or _default_wireguard_router_tunnel_ip(tenant)).split("/", 1)[0]
        else:
            logger.warning("Ignoring private RADIUS host %s because no WireGuard route is ready", server_ip)
            server_ip = ""
            private_without_tunnel = True
    return {
        "server_ip": server_ip,
        "source_ip": source_ip,
        "auth_port": auth_port,
        "acct_port": acct_port,
        "transport": "radsec" if radsec else "udp",
        "ready": bool(server_ip) and not private_without_tunnel and platform_pki_ready,
        "disabled_reason": (
            "private RADIUS address requires a ready WireGuard tunnel"
            if private_without_tunnel
            else "platform RadSec certificate authority is not configured"
            if radsec and not platform_pki_ready
            else "RADIUS_SERVER_IP is not configured"
            if not server_ip
            else ""
        ),
        "mode": "radsec" if radsec else "wireguard" if wg_config.get("ready") and server_ip == wg_config.get("tunnel_ip") else "direct",
    }


def _router_lan_config(tenant):
    """Resolve and validate the LAN settings embedded in a RouterOS script."""
    lan_cidr = str(
        os.getenv("MIKROTIK_LAN_CIDR")
        or (tenant or {}).get("mikrotik_lan_cidr")
        or "192.168.88.1/24"
    ).strip()
    try:
        interface = ipaddress.ip_interface(lan_cidr)
    except ValueError as exc:
        raise ValueError("MIKROTIK_LAN_CIDR must be a valid IPv4 interface, for example 192.168.88.1/24") from exc
    if interface.version != 4 or interface.ip not in interface.network or interface.ip in {interface.network.network_address, interface.network.broadcast_address}:
        raise ValueError("MIKROTIK_LAN_CIDR must use a usable IPv4 host address")

    lan_gateway = str(interface.ip)
    lan_network = str(
        os.getenv("MIKROTIK_LAN_NETWORK")
        or (tenant or {}).get("mikrotik_lan_network")
        or interface.network
    ).strip()
    try:
        network = ipaddress.ip_network(lan_network, strict=False)
    except ValueError as exc:
        raise ValueError("MIKROTIK_LAN_NETWORK must be a valid IPv4 network") from exc
    if network.version != 4 or interface.ip not in network:
        raise ValueError("MIKROTIK_LAN_CIDR gateway must belong to MIKROTIK_LAN_NETWORK")

    dhcp_pool = str(
        os.getenv("MIKROTIK_DHCP_POOL")
        or (tenant or {}).get("mikrotik_dhcp_pool")
        or f"{network.network_address + 2}-{network.broadcast_address - 1}"
    ).strip()
    pool_ips = []
    try:
        for part in dhcp_pool.split(","):
            part = part.strip()
            if "-" in part:
                start_text, end_text = (item.strip() for item in part.split("-", 1))
                start_ip, end_ip = ipaddress.ip_address(start_text), ipaddress.ip_address(end_text)
                if start_ip.version != 4 or end_ip.version != 4 or int(start_ip) > int(end_ip):
                    raise ValueError
                pool_ips.extend((start_ip, end_ip))
            else:
                address = ipaddress.ip_address(part)
                if address.version != 4:
                    raise ValueError
                pool_ips.append(address)
    except ValueError as exc:
        raise ValueError("MIKROTIK_DHCP_POOL must contain IPv4 addresses or start-end ranges") from exc
    for address in pool_ips:
        if address not in network or address == interface.ip or address in {network.network_address, network.broadcast_address}:
            raise ValueError("MIKROTIK_DHCP_POOL addresses must be usable hosts in the LAN network and must exclude the gateway")
    return {"lan_cidr": lan_cidr, "lan_gateway": lan_gateway, "lan_network": str(network), "dhcp_pool": dhcp_pool}


@csrf_exempt
@api_view(["GET"])
@tenant_required
def router_provision_command(request):
    tenant_subdomain = tenant_subdomain_label({"id": request.tenant["id"], **request.tenant})
    if str(request.tenant.get("subdomain") or "").strip().lower() != tenant_subdomain:
        ref(f"tenants/{request.tenant['id']}").update({
            "subdomain": tenant_subdomain,
            "subdomain_assigned_at": iso_now(),
        })
        request.tenant["subdomain"] = tenant_subdomain
    fresh_router = request.GET.get("fresh") == "1"
    migration_mode = request.GET.get("migrate") == "1" or request.GET.get("migration") == "1"
    prepare_provisioning = request.GET.get("prepare") == "1"
    requested_router_name = str(request.GET.get("name") or "").strip()[:120]
    requested_router_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(request.GET.get("router_id") or "").strip())[:64]
    # Reprovisioning an existing connector must keep its router scope. Using
    # the legacy ``primary`` ID here strands customer-sync commands when the
    # router was originally enrolled with a generated ID.
    router_id = requested_router_id or (
        f"router-{secrets.token_hex(6)}"
        if fresh_router
        else _default_router_command_id(request.tenant)
    )
    if requested_router_name:
        ref(f"tenants/{request.tenant['id']}").update({
            "mikrotik_name": requested_router_name,
            "router_name": requested_router_name,
            "mikrotik_updated_at": iso_now(),
        })
    expires_at = _provision_command_expiry()
    payload = {
        "purpose": "mikrotik_provision",
        "tenant_id": request.tenant["id"],
        "tenant_subdomain": tenant_subdomain,
        "router_id": router_id,
        "fresh_router": fresh_router,
        "migration_mode": migration_mode,
        # Keep the operator's provisioning-time label with this command.  A
        # callback can arrive after another router is being linked, so reading
        # only the tenant-wide name at that time can label the wrong router.
        "router_name": requested_router_name or str(request.tenant.get("mikrotik_name") or request.tenant.get("router_name") or "").strip()[:120],
        # This identity is generated by the platform and becomes the
        # certificate common name and RADIUS NAS identifier. Tenants never
        # see or configure it.
        "radsec_client_id": secrets.token_urlsafe(18),
        "exp": expires_at,
    }
    token = jwt.encode(payload, _get_jwt_secret("JWT_SECRET"), algorithm="HS256")
    # Rendering the MikroTik page asks for the current command. It must be
    # read-only: previously that harmless request reset an already-completed
    # router to ``pending`` and requeued its entire customer inventory.
    if migration_mode and prepare_provisioning:
        migration_snapshot = dict(request.tenant.get("mikrotik_router_snapshot") or _empty_router_snapshot())
        migration_snapshot["migration_export"] = {}
        ref(f"tenants/{request.tenant['id']}").update({
            "provision_token_expires_at": expires_at.isoformat(),
            "mikrotik_migration_status": "pending",
            "mikrotik_migration_started_at": iso_now(),
            "mikrotik_migration_export": {},
            "mikrotik_migration_import_summary": {},
            "mikrotik_router_snapshot": migration_snapshot,
        })
    elif prepare_provisioning and not fresh_router:
        ref(f"tenants/{request.tenant['id']}").update({
            "provision_token_expires_at": expires_at.isoformat(),
            "mikrotik_provisioning_status": "pending",
        })
    # Ensure existing SQL customer and package records are ready for RADIUS.
    try:
        from network.radius.provisioning import backfill_radius_data
        from billing_api.models import Tenant as TenantModel
        tenant_obj = TenantModel.objects.get(pk=request.tenant["id"])
        backfill_radius_data(tenant_obj, request.tenant["id"])
    except Exception:
        pass
    # Re-queue all existing customer secrets so the router picks them up
    # after the provisioning script runs (the script purges non-managed secrets).
    # A newly added router must start with its own provisioning state. Do not
    # replay the existing router's customer secrets onto it.
    if prepare_provisioning and not fresh_router and not migration_mode:
        _queue_all_customer_secrets(request)
    tenant_workspace = tenant_workspace_url(
        {"id": request.tenant["id"], **request.tenant},
        public_base_url(request),
    ).rstrip("/")
    script_url = f"{tenant_workspace}/api/router/provision/{token}"
    radsec_script_url = f"{script_url}?radsec_only=1"
    callback_url = f"{tenant_workspace}/api/router/provision/{token}/complete"
    script_host = urlparse(script_url).netloc.split("@")[-1].split(":")[0]
    wg_config = _wireguard_server_config(request.tenant, public_base_url(request))
    # NOTE: the imported .rsc script (router_provision_script) already performs
    # the full device/interface/profile snapshot AND calls the /complete
    # callback internally. Do not duplicate that work here — doing so doubles
    # the number of sequential HTTPS/TLS handshakes the router has to make,
    # which is enough to exhaust RouterOS's SSL session pool on low-resource
    # hardware (RB9xx-class devices) and surfaces as "SSL: internal error (6)".
    command = (
        f'/tool fetch check-certificate=yes url="{script_url}" dst-path=billing-saas.rsc; '
        ':delay 2s; '
        '/import billing-saas.rsc;'
    )
    radsec_command = (
        f'/tool fetch check-certificate=yes url="{radsec_script_url}" dst-path=billing-saas-radsec.rsc; '
        ':delay 1s; '
        '/import billing-saas-radsec.rsc;'
    )
    return ok({
        "command": command,
        "radsec_command": radsec_command,
        "mode": "migration" if migration_mode else "provision",
        "tenant_subdomain": tenant_subdomain,
        "tenant_workspace_url": tenant_workspace,
        "captive_portal_url": captive_portal_url(
            {"id": request.tenant["id"], **request.tenant}, public_base_url(request).rstrip("/")
        ),
        "script_url": script_url,
        "script_host": script_host,
        "callback_url": callback_url,
        "vpn_ready": wg_config["ready"],
        "missing_vpn_settings": wg_config["missing"],
        "vpn_message": (
            "WireGuard server configuration is ready."
            if wg_config["ready"]
            else "WireGuard is not configured; Expressnet will provision the router automatically using cloud agent mode."
        ),
        "expires_in_minutes": 120,
        "expires_at": expires_at.isoformat(),
    })


@csrf_exempt
@api_view(["POST"])
@tenant_required
def router_radsec_bootstrap(request):
    """Queue only the managed RadSec client setup for an existing router."""
    tenant = request.tenant
    queued, message, status_code = _queue_radsec_bootstrap_for_tenant(tenant, public_base_url(request))
    return ok({
        "success": status_code < 400,
        "queued": queued,
        "message": message,
    }, status_code)


def _queue_radsec_bootstrap_for_tenant(tenant, base_url):
    """Queue a compact, idempotent RadSec client bootstrap for one router."""
    if not _remote_radius_auth_enabled(tenant):
        return False, "Remote RADIUS is disabled; this router is using local RouterOS authentication.", 409
    radius_config = _radius_server_config(tenant, _wireguard_server_config(tenant, base_url), base_url)
    if not radius_config.get("ready") or radius_config.get("transport") != "radsec":
        return False, radius_config.get("disabled_reason") or "The RadSec platform is not ready.", 409

    tenant_id = str(tenant["id"])
    token = jwt.encode(
        {
            "purpose": "mikrotik_provision",
            "tenant_id": tenant_id,
            "tenant_subdomain": tenant_subdomain_label({"id": tenant_id, **tenant}),
            "radsec_client_id": secrets.token_urlsafe(18),
            "exp": utcnow() + timedelta(hours=2),
        },
        _get_jwt_secret("JWT_SECRET"),
        algorithm="HS256",
    )
    script_url = f"{base_url.rstrip('/')}/api/router/provision/{token}?radsec_only=1"
    # Apply the endpoint/timeout correction *before* fetching a fresh client
    # bundle.  A certificate import can fail independently on RouterOS, but a
    # failed import must never leave the existing managed RADIUS entries on an
    # obsolete TCP proxy port or the old three-second timeout.
    radius_port = _rsc_escape(radius_config["auth_port"])
    command = (
        f'/radius set [find comment="Expressnet radius"] authentication-port={radius_port} '
        f'accounting-port={radius_port} timeout=10s; '
        f'/tool fetch check-certificate=yes url="{script_url}" dst-path=billing-saas-radsec.rsc; '
        ':delay 1s; '
        '/import billing-saas-radsec.rsc;'
    )
    queued = _queue_router_command_for_tenant(
        tenant_id,
        {
            "type": "radsec_bootstrap",
            "priority": "paid_access",
            "dedupe_key": "radsec-bootstrap-current",
            "radsec_bootstrap_revision": RADSEC_BOOTSTRAP_REVISION,
            "script": command,
            "description": "Install the managed RadSec certificate and configure AAA only",
        },
        tenant,
    )
    response = getattr(queued, "data", {}) or {}
    return bool(response.get("queued")), "RadSec bootstrap queued for the MikroTik agent.", 200


def _queue_local_auth_fallback_for_tenant(tenant):
    """Disable stale remote AAA settings on an already-linked router."""
    if _remote_radius_auth_enabled(tenant) or tenant.get("local_auth_fallback_at"):
        return False
    tenant_id = str(tenant["id"])
    command = _queue_router_command_for_tenant(
        tenant_id,
        {
            "type": "local_auth_fallback",
            "priority": "paid_access",
            "dedupe_key": "local-router-authentication",
            "description": "Use local PPPoE and Hotspot credentials",
            "script": (
                ':do { /radius remove [find comment="Expressnet radius"] } on-error={}; '
                ':do { /ppp aaa set use-radius=no accounting=no } on-error={}; '
                ':do { /ip hotspot profile set [find name="Expressnet-profile"] use-radius=no radius-accounting=no } on-error={}; '
                ':log info "Expressnet: local RouterOS authentication enabled";'
            ),
        },
        tenant,
    )
    response = getattr(command, "data", {}) or {}
    if response.get("queued"):
        ref(f"tenants/{tenant_id}").update({
            "radius_enabled": False,
            "radius_nas_configured": False,
            "local_auth_fallback_at": iso_now(),
        })
        return True
    return False


def _router_dns_bootstrap(host, wan_interface="ether1"):
    """RouterOS snippet making a factory-fresh router able to reach Expressnet.

    A new router often has no DNS servers, so ``/tool fetch`` fails with
    "resolving error". Enable the local resolver and let the WAN DHCP lease
    supply upstream DNS rather than pinning public resolver addresses.
    """
    host = _rsc_escape(host)
    wan_interface = _rsc_escape(wan_interface or "ether1")
    return (
        f':do {{ /ip dhcp-client set [find interface="{wan_interface}"] add-default-route=yes use-peer-dns=yes disabled=no }} '
        f'on-error={{ :do {{ /ip dhcp-client add interface="{wan_interface}" add-default-route=yes use-peer-dns=yes disabled=no comment="billing-saas wan" }} on-error={{}} }}; '
        ':do { /ip dns set allow-remote-requests=yes } on-error={}; '
        ':delay 2s; '
        f':do {{ :resolve "{host}" }} on-error={{ :log warning "Billing SaaS: WAN DNS has not resolved the portal host yet" }}; '
    )


@csrf_exempt
@api_view(["POST"])
@tenant_required
def router_reboot(request):
    if not has_mikrotik_credentials(request.tenant):
        return ok({"message": "Configure MikroTik credentials before rebooting"}, 400)
    try:
        api = router_connect(request.tenant)
        try:
            api.command("/system/reboot")
        finally:
            api.close()
        return ok({"success": True, "message": "Reboot command sent"})
    except (TimeoutError, OSError):
        return _queue_router_command(request, {"type": "reboot"})
    except Exception as exc:
        if request.tenant.get("mikrotik_last_seen_at"):
            return _queue_router_command(request, {"type": "reboot"})
        return ok({"message": f"Unable to reboot router: {exc}"}, 400)


@csrf_exempt
@api_view(["GET"])
@tenant_required
def router_resources(request):
    def snapshot_active_sessions(status):
        migration = ((status or {}).get("migration_export") or {})
        ppp_rows = migration.get("ppp_active_sessions") or []
        hotspot_rows = migration.get("hotspot_active_sessions") or []

        def numeric_bytes(item):
            total = 0
            for key in ("bytes_in", "bytes_out", "bytes-in", "bytes-out", "input_octets", "output_octets"):
                try:
                    total += int(float((item or {}).get(key) or 0))
                except (TypeError, ValueError):
                    pass
            return total

        items = [
            {
                "username": item.get("name") or item.get("user") or "-",
                "service_type": "pppoe",
                "address": item.get("address") or item.get("caller_id") or "",
                "mac_address": item.get("caller_id") or "",
                "uptime": item.get("uptime") or "",
                "data_used": numeric_bytes(item),
                "server": item.get("service") or "",
            }
            for item in ppp_rows
            if isinstance(item, dict)
        ] + [
            {
                "username": item.get("user") or item.get("name") or item.get("mac_address") or "-",
                "service_type": "hotspot",
                "address": item.get("address") or "",
                "mac_address": item.get("mac_address") or "",
                "uptime": item.get("uptime") or "",
                "data_used": numeric_bytes(item),
                "server": item.get("server") or "",
            }
            for item in hotspot_rows
            if isinstance(item, dict)
        ]
        items = sorted(items, key=lambda item: item["data_used"], reverse=True)
        return {"pppoe": len(ppp_rows), "hotspot": len(hotspot_rows), "total": len(items), "items": items}

    def resource_payload(status, source="routeros_api", message="Live MikroTik resource sample."):
        device = status.get("device", {})
        total = float(device.get("total_memory") or 0)
        free = float(device.get("free_memory") or 0)
        traffic = status.get("traffic") or {}
        rx_bps = int(traffic.get("rx_bps") or 0)
        tx_bps = int(traffic.get("tx_bps") or 0)
        wireless_signals = [
            item.get("signal_strength")
            for item in status.get("interfaces", [])
            if item.get("signal_strength") not in {None, ""}
        ]
        numeric_signals = []
        for signal in wireless_signals:
            try:
                numeric_signals.append(int(float(signal)))
            except (TypeError, ValueError):
                pass
        strongest_signal = max(numeric_signals) if numeric_signals else None
        internet_strength_source = "wireless_signal" if strongest_signal is not None else "router_link"
        if strongest_signal is not None:
            internet_strength = max(0, min(100, round((strongest_signal + 90) / 40 * 100)))
        else:
            enabled_interfaces = [
                item for item in status.get("interfaces", [])
                if not item.get("disabled")
            ]
            running_interfaces = [
                item for item in enabled_interfaces
                if item.get("running")
            ]
            internet_strength = round((len(running_interfaces) / len(enabled_interfaces)) * 100) if enabled_interfaces else (100 if source == "routeros_api" else 0)
        active_sessions = status.get("active_sessions") if isinstance(status.get("active_sessions"), dict) else snapshot_active_sessions(status)
        active_session_items = active_sessions.get("items") if isinstance(active_sessions, dict) else []
        return {
            "cpu_load_percent": device.get("cpu_load"),
            "uptime": device.get("uptime"),
            "memory_used_bytes": max(0, total - free),
            "memory_total_bytes": total,
            "memory_used_percent": round((1 - free / total) * 100, 1) if total else None,
            "traffic": traffic,
            "network_traffic_bps": rx_bps + tx_bps,
            "network_rx_bps": rx_bps,
            "network_tx_bps": tx_bps,
            "traffic_percent": round(min(((rx_bps + tx_bps) / 1_000_000), 100), 1) if rx_bps or tx_bps else 0,
            "active_sessions": active_sessions,
            "top_active_sessions": active_session_items[:5] if isinstance(active_session_items, list) else [],
            "wireless_signal_strength": strongest_signal,
            "internet_strength_percent": internet_strength,
            "internet_strength_source": internet_strength_source,
            "interfaces": [
                {
                    "name": item.get("name"),
                    "type": item.get("type"),
                    "running": item.get("running"),
                    "traffic": item.get("traffic") or {},
                    "signal_strength": item.get("signal_strength"),
                    "wireless": item.get("wireless") or {},
                }
                for item in status.get("interfaces", [])
            ],
            "board_name": device.get("board_name"),
            "version": device.get("version"),
            "source": source,
            "live": source == "routeros_api",
            "sampled_at": iso_now(),
            "message": message,
        }

    if not has_mikrotik_credentials(request.tenant):
        snapshot = request.tenant.get("mikrotik_router_snapshot") or {}
        if _router_is_agent_linked(request.tenant) and snapshot:
            return ok(resource_payload(snapshot, "agent_report", "Showing the latest resource snapshot reported by the linked MikroTik agent."))
        return ok({"message": "Live MikroTik resources require reachable RouterOS API credentials or a linked router agent."}, 503)

    # A live sample makes several RouterOS calls, including one traffic
    # monitor command per interface.  Coalesce simultaneous dashboard polls
    # across browser tabs/users for the same tenant.
    cache_key = f"router-status:{request.tenant['id']}"
    cached = cache.get(cache_key)
    if cached:
        return ok({**cached, "cached": True})
    try:
        status = router_interface_status(request.tenant)
        payload = resource_payload(status)
        cache.set(cache_key, payload, timeout=max(1, settings.ROUTER_STATUS_CACHE_SECONDS))
        return ok(payload)
    except (TimeoutError, OSError) as exc:
        snapshot = request.tenant.get("mikrotik_router_snapshot") or {}
        return ok(resource_payload(snapshot, "provisioning_snapshot", f"Live API unreachable, showing last snapshot: {exc}"))
    except Exception as exc:
        snapshot = request.tenant.get("mikrotik_router_snapshot") or {}
        return ok(resource_payload(snapshot, "provisioning_snapshot", f"Live API failed, showing last snapshot: {exc}"))


def _empty_router_snapshot():
    return {
        "device": {},
        "interfaces": [],
        "bridge_ports": [],
        "addresses": [],
        "dhcp_servers": [],
        "pools": [],
        "pppoe_servers": [],
        "hotspot_servers": [],
        "profiles": {"pppoe": [], "hotspot": []},
        "migration_export": {
            "pppoe_profiles": [],
            "hotspot_profiles": [],
            "ppp_secrets": [],
            "hotspot_users": [],
            "simple_queues": [],
            "ppp_active_sessions": [],
            "hotspot_active_sessions": [],
            "hotspot_hosts": [],
        },
    }


def _router_bool(value):
    return str(value or "").lower() in {"true", "yes", "1"}


def _snapshot_item(request, keys):
    source = body(request) if request.method == "POST" else request.GET
    return {key: str(source.get(key) or "").strip() for key in keys}


def _snapshot_bool(request, key):
    source = body(request) if request.method == "POST" else request.GET
    return _router_bool(source.get(key))


def _append_unique(items, item, key="name"):
    value = item.get(key)
    if not value:
        return items
    return [existing for existing in items if existing.get(key) != value] + [item]


def _router_snapshot_fetch_script(snapshot_url):
    return f"""
        :local billingSnapshot "{snapshot_url}";
        :do {{ /tool fetch keep-result=no url=($billingSnapshot . "/marker") }} on-error={{}}
        :do {{ /tool fetch keep-result=no url=($billingSnapshot . "/device?board_name=" . [/system resource get board-name] . "&version=" . [/system resource get version] . "&uptime=" . [/system resource get uptime] . "&cpu_load=" . [/system resource get cpu-load] . "&free_memory=" . [/system resource get free-memory] . "&total_memory=" . [/system resource get total-memory] . "&architecture=" . [/system resource get architecture-name]) }} on-error={{ :log warning "Billing SaaS device snapshot failed" }}
        :foreach i in=[/interface find] do={{
            :local billingInterfaceMac "";
            :do {{ :set billingInterfaceMac [/interface get $i mac-address] }} on-error={{}};
            :do {{ /tool fetch keep-result=no url=($billingSnapshot . "/interface?name=" . [/interface get $i name] . "&type=" . [/interface get $i type] . "&running=" . [/interface get $i running] . "&disabled=" . [/interface get $i disabled] . "&mac_address=" . $billingInterfaceMac) }} on-error={{}}
        }}
        :foreach p in=[/interface bridge port find] do={{ :do {{ /tool fetch check-certificate=yes keep-result=no url=($billingSnapshot . "/bridge-port?name=" . [/interface bridge port get $p interface] . "&interface=" . [/interface bridge port get $p interface] . "&bridge=" . [/interface bridge port get $p bridge] . "&disabled=" . [/interface bridge port get $p disabled]) }} on-error={{}} }}
        :foreach a in=[/ip address find] do={{ :do {{ /tool fetch keep-result=no url=($billingSnapshot . "/address?name=" . [/ip address get $a address] . "&address=" . [/ip address get $a address] . "&interface=" . [/ip address get $a interface] . "&disabled=" . [/ip address get $a disabled]) }} on-error={{}} }}
        :foreach p in=[/ip pool find] do={{ :do {{ /tool fetch keep-result=no url=($billingSnapshot . "/pool?name=" . [/ip pool get $p name] . "&ranges=" . [/ip pool get $p ranges]) }} on-error={{}} }}
        :foreach d in=[/ip dhcp-server find] do={{ :do {{ /tool fetch keep-result=no url=($billingSnapshot . "/dhcp-server?name=" . [/ip dhcp-server get $d name] . "&interface=" . [/ip dhcp-server get $d interface] . "&address_pool=" . [/ip dhcp-server get $d address-pool] . "&disabled=" . [/ip dhcp-server get $d disabled]) }} on-error={{}} }}
        :foreach p in=[/ppp profile find] do={{ :do {{ /tool fetch keep-result=no url=($billingSnapshot . "/pppoe-profile?name=" . [/ppp profile get $p name] . "&rate_limit=" . [/ppp profile get $p rate-limit]) }} on-error={{}} }}
        :foreach p in=[/ip hotspot user profile find] do={{ :do {{ /tool fetch keep-result=no url=($billingSnapshot . "/hotspot-profile?name=" . [/ip hotspot user profile get $p name] . "&rate_limit=" . [/ip hotspot user profile get $p rate-limit]) }} on-error={{}} }}
        :foreach s in=[/interface pppoe-server server find] do={{ :do {{ /tool fetch keep-result=no url=($billingSnapshot . "/pppoe-server?name=" . [/interface pppoe-server server get $s service-name] . "&interface=" . [/interface pppoe-server server get $s interface] . "&default_profile=" . [/interface pppoe-server server get $s default-profile] . "&disabled=" . [/interface pppoe-server server get $s disabled]) }} on-error={{}} }}
        :foreach h in=[/ip hotspot find] do={{ :do {{ /tool fetch keep-result=no url=($billingSnapshot . "/hotspot-server?name=" . [/ip hotspot get $h name] . "&interface=" . [/ip hotspot get $h interface] . "&profile=" . [/ip hotspot get $h profile] . "&address_pool=" . [/ip hotspot get $h address-pool] . "&disabled=" . [/ip hotspot get $h disabled]) }} on-error={{}} }}
    """


def _router_interface_snapshot_fetch_script(snapshot_url):
    """Return the smallest reliable agent command for the port picker."""
    return f"""
        :local billingSnapshot "{snapshot_url}";
        :foreach i in=[/interface find] do={{
            :local billingInterfaceMac "";
            :do {{ :set billingInterfaceMac [/interface get $i mac-address] }} on-error={{}};
            :do {{ /tool fetch check-certificate=yes keep-result=no url=($billingSnapshot . "/interface?name=" . [/interface get $i name] . "&type=" . [/interface get $i type] . "&running=" . [/interface get $i running] . "&disabled=" . [/interface get $i disabled] . "&mac_address=" . $billingInterfaceMac) }} on-error={{ :log warning "Billing SaaS interface snapshot failed" }}
        }}
    """


@csrf_exempt
@api_view(["GET"])
@permission_classes([AllowAny])  # Safely opens the wall for MikroTik requests
def router_provision_radsec_ca(request, token):
    """Return the platform CA only to a short-lived router provisioning token."""
    payload, error_response = _provision_payload_or_response(token)
    if error_response:
        return error_response
    try:
        certificate = _radsec_ca_certificate()
    except ValueError as exc:
        logger.error("RadSec CA download unavailable tenant=%s: %s", payload.get("tenant_id"), exc)
        return HttpResponse("RadSec is not configured", status=503, content_type="text/plain")
    return HttpResponse(
        certificate.public_bytes(serialization.Encoding.PEM),
        content_type="application/x-pem-file",
        headers={"Content-Disposition": "attachment; filename=expressnet-radsec-ca.pem"},
    )


@csrf_exempt
@api_view(["GET"])
@permission_classes([AllowAny])  # The signed, two-hour provisioning token is authorization.
def router_provision_radsec_client(request, token):
    """Issue one certificate bundle for the router running this provision command."""
    payload, error_response = _provision_payload_or_response(token)
    if error_response:
        return error_response
    try:
        bundle = _radsec_client_bundle(payload)
    except ValueError as exc:
        logger.error("RadSec client bundle unavailable tenant=%s: %s", payload.get("tenant_id"), exc)
        return HttpResponse("RadSec is not configured", status=503, content_type="text/plain")
    return HttpResponse(
        bundle,
        content_type="application/x-pkcs12",
        headers={"Content-Disposition": "attachment; filename=expressnet-radsec-client.p12"},
    )


@csrf_exempt
@api_view(["GET"])
@permission_classes([AllowAny])  # The signed provisioning token scopes this one-time bundle.
def router_provision_api_ssl_certificate(request, token):
    """Support only already-started legacy enrollments during their expiry."""
    payload, error_response = _provision_payload_or_response(token)
    if error_response:
        return error_response
    if not payload.get("bootstrap_only") or payload.get("enrollment_id"):
        return HttpResponse("Use router-local CSR enrollment", status=410, content_type="text/plain")
    try:
        common_name, bundle = _router_api_ssl_bundle(payload)
    except ValueError:
        return HttpResponse("Router API-SSL is not configured", status=503, content_type="text/plain")
    response = HttpResponse(bundle, content_type="application/x-pkcs12")
    response["Content-Disposition"] = f"attachment; filename={common_name}.p12"
    response["Cache-Control"] = "no-store"
    return response


@csrf_exempt
@api_view(["POST"])
@permission_classes([AllowAny])
def router_provision_api_ssl_csr(request):
    """Sign a router-local key only for the host bound to this enrollment."""
    header = str(request.META.get("HTTP_AUTHORIZATION") or "")
    if not header.startswith("Bearer "):
        return HttpResponse("Enrollment credential required", status=401, content_type="text/plain")
    try:
        payload = jwt.decode(header[7:], _get_jwt_secret("JWT_SECRET"), algorithms=["HS256"])
    except jwt.InvalidTokenError:
        return HttpResponse("Invalid enrollment credential", status=401, content_type="text/plain")
    if payload.get("purpose") != "router_api_csr":
        return HttpResponse("Invalid enrollment purpose", status=403, content_type="text/plain")
    try:
        binding = cache.get(_router_enrollment_cache_key(payload))
    except Exception:
        logger.exception("Router enrollment binding is unavailable")
        return HttpResponse("Enrollment temporarily unavailable", status=503, content_type="text/plain")
    if not isinstance(binding, dict) or binding.get("tenant_id") != str(payload.get("tenant_id") or "") or binding.get("router_id") != str(payload.get("router_id") or "primary") or binding.get("peer") != _router_enrollment_peer(request):
        return HttpResponse("Router enrollment has not been bound", status=403, content_type="text/plain")
    try:
        signed = _sign_router_api_csr(payload, request.body, binding.get("host"))
    except ValueError:
        return HttpResponse("Invalid router signing request", status=400, content_type="text/plain")
    response = HttpResponse(signed, content_type="application/x-pem-file")
    response["Cache-Control"] = "no-store"
    return response


@csrf_exempt
@api_view(["GET"])
@permission_classes([AllowAny])  # Safely opens the wall for MikroTik requests
def router_provision_script(request, token):
    user_agent = request.META.get("HTTP_USER_AGENT", "")
    # RouterOS does not guarantee a stable User-Agent across RouterOS versions
    # and may omit it entirely. The signed, short-lived provisioning token is
    # the actual authentication mechanism for this public bootstrap endpoint.
    if user_agent and "Mikrotik" not in user_agent and "RouterOS" not in user_agent and "curl" not in user_agent.lower():
        logger.info("Provisioning request has an unexpected User-Agent: %s", user_agent[:120])

    try:
        payload = jwt.decode(token, _get_jwt_secret("JWT_SECRET"), algorithms=["HS256"])
    except jwt.ExpiredSignatureError:
        return HttpResponse(':error "Billing SaaS: provisioning token expired. Generate a fresh MikroTik provisioning command from the dashboard and run it again.";\n', content_type="text/plain")
    except jwt.InvalidTokenError:
        return HttpResponse(':error "Billing SaaS: provisioning token is invalid. Make sure the command was generated by this exact deployed app and JWT_SECRET has not changed.";\n', content_type="text/plain")

    if payload.get("purpose") != "mikrotik_provision":
        return HttpResponse(':error "Billing SaaS: invalid provisioning token purpose.";\n', content_type="text/plain")
    if payload.get("bootstrap_only"):
        return HttpResponse(':error "Billing SaaS: this credential cannot start provisioning.";\n', status=403, content_type="text/plain")

    tenant_id = str(payload.get("tenant_id") or "")
    router_id = str(payload.get("router_id") or "primary").strip() or "primary"
    try:
        tenant_data = ref(f"tenants/{tenant_id}").get()
    except OperationalError:
        close_old_connections()
        try:
            tenant_data = ref(f"tenants/{tenant_id}").get()
        except OperationalError:
            return HttpResponse(':log warning "Billing SaaS provisioning: app database is temporarily unreachable";\n', content_type="text/plain")
    if not tenant_data:
        return HttpResponse("Not Found: Tenant account profile was not located.", status=404, content_type="text/plain")

    # Exchange a command that was used before expiry for a credential that
    # permits the already-started router to finish its callbacks and fetch
    # certificates. It cannot be used to download another provisioning script.
    token = _provision_bootstrap_token(payload)
    bootstrap_claims = jwt.decode(token, _get_jwt_secret("JWT_SECRET"), algorithms=["HS256"])
    csr_token = jwt.encode({**bootstrap_claims, "purpose": "router_api_csr"}, _get_jwt_secret("JWT_SECRET"), algorithm="HS256")
    csr_passphrase = secrets.token_urlsafe(32)
    csr_suffix = secrets.token_hex(6)

    tenant = {"id": tenant_id, **tenant_data}
    # Direct RouterOS API is the primary realtime transport. Provision a
    # per-router, high-entropy account instead of asking a tenant to create
    # or disclose a RouterOS administrator password.
    api_identity = hashlib.sha256(f"{tenant_id}:{router_id}".encode("utf-8")).hexdigest()[:16]
    platform_api_user = f"expressnet-api-{api_identity}"
    platform_api_password = str(tenant_data.get("mikrotik_platform_api_password") or "")
    if (
        str(tenant_data.get("mikrotik_platform_api_user") or "") != platform_api_user
        or len(platform_api_password) < 32
    ):
        platform_api_password = secrets.token_hex(32)
    token_subdomain = str(payload.get("tenant_subdomain") or "").strip().lower()
    if token_subdomain and tenant_subdomain_label({**tenant, "subdomain": token_subdomain}) == token_subdomain:
        # Keep a downloaded script attached to the same tenant hostname that
        # was recorded when the operator generated the command.
        tenant["subdomain"] = token_subdomain
    business_ssid = _rsc_escape(str(tenant_data.get("business_name") or "Expressnet")[:32])
    wireless_provision_script = f'''
        :log info "Billing SaaS: setting customer Wi-Fi name and removing wireless password";
        :do {{ /interface wireless security-profiles add name="billing-saas-open" mode=none authentication-types="" wpa-pre-shared-key="" wpa2-pre-shared-key="" supplicant-identity="billing-saas" }} on-error={{ /interface wireless security-profiles set [find name="billing-saas-open"] mode=none authentication-types="" wpa-pre-shared-key="" wpa2-pre-shared-key="" supplicant-identity="billing-saas" }};
        :do {{ :foreach billingWifi in=[/interface wireless find] do={{ /interface wireless set $billingWifi ssid="{business_ssid}" security-profile="billing-saas-open" disabled=no }} }} on-error={{}};
        :do {{ :foreach billingWifi in=[/interface wifi find] do={{ /interface wifi set $billingWifi configuration.ssid="{business_ssid}" security.authentication-types="" security.passphrase="" disabled=no }} }} on-error={{}};
        '''
    # The signed command is served from the tenant hostname.  Keep every
    # RouterOS callback, agent poll and Hotspot redirect on that same tenant
    # origin instead of falling back to the shared application host.
    app_base_url = tenant_workspace_url(tenant, public_base_url(request)).rstrip("/")
    portal_url = captive_portal_url(tenant, app_base_url)
    portal_host = urlparse(portal_url).netloc.split("@")[-1].split(":")[0]
    portal_wg_hosts = [h for h in walled_garden_hosts(tenant, portal_host) if h]
    captive_hosts_script = "".join(
        f':do {{ /ip hotspot walled-garden add action=allow dst-host="{_rsc_escape(host)}" comment="billing-saas captive portal access" }} on-error={{}}\n'
        for host in portal_wg_hosts
    )
    callback_base_url = f"{app_base_url}/api/router/provision/{token}/complete"
    snapshot_url = f"{app_base_url}/api/router/provision/{token}/snapshot"
    snapshot_interface_url = f"{app_base_url}/api/router/provision/{token}/snapshot/interface"
    snapshot_pppoe_profile_url = f"{app_base_url}/api/router/provision/{token}/snapshot/pppoe-profile"
    snapshot_hotspot_profile_url = f"{app_base_url}/api/router/provision/{token}/snapshot/hotspot-profile"
    snapshot_pppoe_server_url = f"{app_base_url}/api/router/provision/{token}/snapshot/pppoe-server"
    snapshot_hotspot_server_url = f"{app_base_url}/api/router/provision/{token}/snapshot/hotspot-server"

    if payload.get("migration_mode"):
        try:
            ref(f"tenants/{tenant_id}").update({
                "mikrotik_migration_status": "exporting",
                "mikrotik_migration_script_downloaded_at": iso_now(),
                "mikrotik_migration_export": {},
            })
        except OperationalError:
            close_old_connections()
        return HttpResponse(_router_migration_export_script(snapshot_url, callback_base_url), content_type="text/plain")

    agent_token = _router_connector_token(tenant_id, router_id)
    agent_poll_url = f"{app_base_url}/api/router/agent/{agent_token}/poll"
    api_ssl_csr_url = f"{app_base_url}/api/router/enroll/api-ssl-csr"
    api_ssl_common_name = _router_api_ssl_common_name(payload)

    hotspot_file_script = _hotspot_captive_file_script(tenant, app_base_url)
    tenant_packages = [pkg for pkg in list_children(f"tenants/{tenant_id}/packages") if pkg.get("name")]
    package_profile_script = "".join(_package_profile_script(pkg) for pkg in tenant_packages)
    package_profile_ids = [str(pkg.get("id")) for pkg in tenant_packages if pkg.get("id")]
    package_by_name = {str(pkg.get("name") or ""): pkg for pkg in tenant_packages}
    tenant_customers = [
        {
            **customer.as_dict(),
            "speed": (package_by_name.get(str(customer.package or "")) or {}).get("speed"),
        }
        for customer in Customer.objects.filter(tenant_id=tenant_id)
        if str((customer.extra or {}).get("mikrotik_router_id") or "primary") == router_id
        if (customer.username and str(customer.service_type or "hotspot").lower() in {"pppoe", "hotspot"})
        or (str(customer.service_type or "").lower() == "static" and customer.ip_address)
    ]
    customer_secret_script = "".join(_customer_secret_script(customer) for customer in tenant_customers)
    migration_customer_script = _migration_export_provisioning_script(tenant)
    # Full router inventory reporting makes dozens of HTTP requests while the
    # router is still applying its network configuration. On smaller RouterOS
    # devices this can interrupt provisioning and surface misleading host
    # resolution errors. The normal provisioning callback records the needed
    # state, so defer inventory collection until the router is linked.
    snapshot_script = ''

    wg_config = _wireguard_server_config(tenant, app_base_url)
    radius_config = _radius_server_config(tenant, wg_config, app_base_url)
    # Direct, certificate-verified API-SSL is the standard transport. A
    # WireGuard interface is created only for a tenant that explicitly opts
    # into it; defaults such as 10.9.0.1 must never create a dormant VPN on
    # every router.
    router_wireguard_enabled = str(
        tenant.get("mikrotik_enable_wireguard")
        or tenant.get("enable_wireguard")
        or os.getenv("ENABLE_ROUTER_WIREGUARD", "")
    ).lower() in {"1", "true", "yes", "on"}
    vpn_peer_enabled = bool(router_wireguard_enabled and wg_config["ready"])
    vpn_interface_enabled = vpn_peer_enabled
    radius_enabled_for_router = _remote_radius_auth_enabled(tenant) and bool(radius_config["ready"])
    if radius_config.get("disabled_reason"):
        logger.warning(
            "MikroTik provisioning tenant=%s: RADIUS disabled; %s",
            tenant_id,
            radius_config["disabled_reason"],
        )
    wg_server_public_key = wg_config["public_key"]
    wg_server_endpoint = wg_config["endpoint"]
    wg_server_port = wg_config["port"]
    wg_server_tunnel_ip = wg_config["tunnel_ip"]
    wg_router_tunnel_ip = str(tenant.get("wg_tunnel_ip") or os.getenv("WG_ROUTER_TUNNEL_IP") or os.getenv("WIREGUARD_ROUTER_TUNNEL_IP") or _default_wireguard_router_tunnel_ip(tenant)).strip()
    wg_router_api_ip = wg_router_tunnel_ip.split("/", 1)[0]
    wg_router_private_key = str(tenant.get("wg_private_key") or "").strip()
    callback_url = f"{callback_base_url}?vpn={'1' if vpn_peer_enabled else '0'}&vpn_peer={'1' if vpn_peer_enabled else '0'}&hotspot=1"
    callback_join = "&" if "?" in callback_url else "?"
    bridge_name = mikrotik_managed_bridge_name(tenant)
    wan_interface = str(os.getenv("MIKROTIK_WAN_INTERFACE") or tenant.get("mikrotik_wan_interface") or "ether1").strip()
    try:
        lan_config = _router_lan_config(tenant)
    except ValueError as exc:
        logger.error("MikroTik provisioning tenant=%s has invalid LAN settings: %s", tenant_id, exc)
        return HttpResponse(
            f':log error "Billing SaaS: invalid router LAN settings ({_rsc_escape(str(exc))}); update the LAN gateway, subnet, and DHCP pool in tenant settings"; :error "Invalid router LAN settings";\n',
            status=400,
            content_type="text/plain",
        )
    lan_cidr = lan_config["lan_cidr"]
    lan_gateway = lan_config["lan_gateway"]
    lan_network = lan_config["lan_network"]
    dhcp_pool = lan_config["dhcp_pool"]
    hotspot_dns_name = str(os.getenv("MIKROTIK_HOTSPOT_DNS_NAME") or tenant.get("mikrotik_hotspot_dns_name") or "hot.spot").strip()
    hotspot_profile_name = "Expressnet-profile"
    hotspot_server_name = "Expressnet-hotspot"
    hotspot_pool_name = "Expressnet-pool"
    ppp_profile_name = "INTERNET"
    pppoe_service_name = "Expressnet-pppoe"
    wireguard_name = "Expressnet-wireguard"
    radius_comment = "Expressnet radius"

    vpn_private_key_set = (
        f':do {{ /interface wireguard set [find name="{wireguard_name}"] private-key="{_rsc_escape(wg_router_private_key)}" }} on-error={{}}\n'
        if wg_router_private_key
        else ""
    )
    vpn_peer_script = (
        f""":do {{ /interface wireguard peers remove [find name="peer1"] }} on-error={{}}
        :do {{ /interface wireguard peers add name=peer1 interface={wireguard_name} public-key="{_rsc_escape(wg_server_public_key)}" endpoint-address="{_rsc_escape(wg_server_endpoint)}" endpoint-port={_rsc_escape(wg_server_port)} allowed-address=0.0.0.0/0 persistent-keepalive=15s }} on-error={{ :log warning "Expressnet: WireGuard peer setup failed"; :error "WireGuard peer setup failed" }}"""
        if vpn_peer_enabled
        else ""
    )
    vpn_script = f"""
        :log info "Billing SaaS: configuring WireGuard VPN";
        :do {{ /interface wireguard add name={wireguard_name} listen-port=19923 mtu=1360 }} on-error={{ /interface wireguard set [find name={wireguard_name}] listen-port=19923 mtu=1360 }}
        {vpn_private_key_set}
        :do {{ /ip address remove [find interface={wireguard_name}] }} on-error={{}}
        :do {{ /ip address add address={_rsc_escape(wg_router_tunnel_ip)} interface={wireguard_name} }} on-error={{ :log warning "Expressnet: WireGuard address setup failed"; :error "WireGuard address setup failed" }}
        {vpn_peer_script}
        :do {{ /ip firewall filter remove [find comment="Expressnet WireGuard hub"] }} on-error={{}}
        :do {{ /ip firewall filter add chain=input action=accept src-address={_rsc_escape(wg_server_tunnel_ip)} comment="Expressnet WireGuard hub" }} on-error={{}}
        :do {{ /ip firewall filter add chain=output action=accept dst-address={_rsc_escape(wg_server_tunnel_ip)} comment="Expressnet WireGuard hub" }} on-error={{}}
        """
    if vpn_interface_enabled and not vpn_peer_enabled:
        missing = ", ".join(wg_config["missing"] or ["server VPN settings"])
        logger.warning("MikroTik provisioning tenant=%s WireGuard unavailable because %s is missing; radius_ready=%s", tenant_id, missing, radius_enabled_for_router)
        vpn_script = f"""
        :log warning "Billing SaaS: WireGuard peer config missing ({_rsc_escape(missing)}); creating router tunnel interface and using agent/direct RADIUS until the platform peer is ready";
        :do {{ /interface wireguard add name={wireguard_name} listen-port=19923 mtu=1360 }} on-error={{ /interface wireguard set [find name={wireguard_name}] listen-port=19923 mtu=1360 }}
        {vpn_private_key_set}
        :do {{ /ip address remove [find interface={wireguard_name}] }} on-error={{}}
        :do {{ /ip address add address={_rsc_escape(wg_router_tunnel_ip)} interface={wireguard_name} }} on-error={{ :log warning "Expressnet: WireGuard address setup failed"; :error "WireGuard address setup failed" }}
        :do {{ /ip firewall filter remove [find comment="Expressnet WireGuard hub"] }} on-error={{}}
        :do {{ /ip firewall filter add chain=input action=accept src-address={_rsc_escape(wg_server_tunnel_ip)} comment="Expressnet WireGuard hub" }} on-error={{}}
        :do {{ /ip firewall filter add chain=output action=accept dst-address={_rsc_escape(wg_server_tunnel_ip)} comment="Expressnet WireGuard hub" }} on-error={{}}
        :do {{ /ip firewall filter remove [find comment="billing-saas allow api over vpn"] }} on-error={{}}
        :do {{ /ip firewall filter remove [find comment="billing-saas allow api over vpn only"] }} on-error={{}}
        :do {{ /ip firewall filter remove [find comment="billing-saas allow radius"] }} on-error={{}}
        """
    elif not vpn_interface_enabled:
        missing = ", ".join(wg_config["missing"] or ["server VPN settings"])
        logger.info("MikroTik provisioning tenant=%s using direct API-SSL; WireGuard is disabled", tenant_id)
        vpn_script = (
            ':log info "Billing SaaS: using direct API-SSL; WireGuard is disabled";\n'
            f':do {{ /interface wireguard peers remove [find interface="{wireguard_name}"] }} on-error={{}}\n'
            f':do {{ /ip address remove [find interface="{wireguard_name}"] }} on-error={{}}\n'
            f':do {{ /interface wireguard remove [find name="{wireguard_name}"] }} on-error={{}}\n'
            ':do { /ip firewall filter remove [find comment="Expressnet WireGuard hub"] } on-error={}\n'
            ':do { /ip firewall filter remove [find comment="billing-saas allow api over vpn"] } on-error={}\n'
            ':do { /ip firewall filter remove [find comment="billing-saas allow api over vpn only"] } on-error={}\n'
            ':do { /ip firewall filter remove [find comment="billing-saas allow radius"] } on-error={}\n'
        )

    # --- Extracted from field export: /system scheduler Expressnet-wg-watchdog ---
    # Bounces the WireGuard interface if the VPN server stops responding to ping,
    # so a dropped tunnel self-heals instead of silently orphaning RADIUS/API access.
    watchdog_script = (
        f"""
        :do {{ /system scheduler remove [find name="Expressnet-wg-watchdog"] }} on-error={{}}
        /system scheduler add name="Expressnet-wg-watchdog" interval=1m comment="Expressnet WireGuard watchdog. Do not delete." on-event=":if ([/ping {_rsc_escape(wg_server_tunnel_ip)} count=10 interval=1s]=0) do={{/interface wireguard disable [find name=\\"{wireguard_name}\\"];:delay 2s;/interface wireguard enable [find name=\\"{wireguard_name}\\"];:log info \\"Expressnet-wg-watchdog: bounced unreachable tunnel\\"}}"
        """
        if vpn_peer_enabled
        else (
            ':do { /system scheduler remove [find name="Expressnet-wg-watchdog"] } on-error={}\n'
            ':log info "Billing SaaS: WireGuard watchdog skipped until peer is active";'
        )
    )

    radius_shared_secret = ""
    if radius_enabled_for_router:
        from billing_api.models import RadiusNasClient
        tenant_obj = Tenant.objects.get(pk=tenant_id)
        existing_extra = tenant_obj.extra or {}
        radius_shared_secret = "radsec" if radius_config.get("transport") == "radsec" else existing_extra.get("radius_shared_secret_pending") or RadiusNasClient.generate_secret()
        tenant_obj.extra = {**existing_extra, "radius_shared_secret_pending": radius_shared_secret}
        tenant_obj.save(update_fields=["extra"])
        if radius_config.get("transport") == "radsec":
            # Register before sending the RouterOS configuration. Waiting for
            # the final HTTP callback leaves a race where the first Hotspot
            # login reaches the RADIUS service before its NAS exists.
            try:
                nas_client = _ensure_radsec_nas_client(tenant_obj, payload, radius_shared_secret)
                logger.info(
                    "MikroTik provisioning tenant=%s: registered RadSec NAS client=%s identity=%s",
                    tenant_id,
                    nas_client.nas_ip,
                    nas_client.identifier,
                )
            except Exception:
                logger.exception("MikroTik provisioning tenant=%s: could not register RadSec NAS client", tenant_id)
                radius_enabled_for_router = False

    radsec_common_name = _radsec_client_common_name(payload)
    radsec_ca_common_name = ""
    radsec_ca_url = ""
    radsec_bundle_url = ""
    if radius_enabled_for_router and radius_config.get("transport") == "radsec":
        try:
            radsec_ca_common_name = _radsec_ca_certificate().subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
            radsec_ca_url = f"{app_base_url}/api/router/provision/{token}/radsec-ca.pem"
            radsec_bundle_url = f"{app_base_url}/api/router/provision/{token}/radsec-client.p12"
        except (IndexError, ValueError) as exc:
            logger.error("MikroTik provisioning tenant=%s: RadSec certificate issue failed: %s", tenant_id, exc)
            radius_enabled_for_router = False

    dns_bootstrap_script = _router_dns_bootstrap(
        urlparse(app_base_url).hostname or "", wan_interface
    )
    radsec_certificate_script = ""
    if radius_enabled_for_router and radius_config.get("transport") == "radsec":
        radsec_certificate_script = f"""
        :local billingRadSecCert "";
        {dns_bootstrap_script}
        :do {{ /system ntp client set enabled=yes servers=pool.ntp.org }} on-error={{}};
        :local billingClockTries 0;
        :while ($billingClockTries < 15 && [/system ntp client get status] != "synchronized") do={{ :set billingClockTries ($billingClockTries + 1); :delay 2s }};
        :log info "Expressnet: installing platform RadSec certificate";
        :do {{ /file remove [find name="expressnet-radsec-ca.pem"] }} on-error={{}};
        :do {{ /file remove [find name="expressnet-radsec-client.p12"] }} on-error={{}};
        :do {{ /tool fetch check-certificate=yes url="{_rsc_escape(radsec_ca_url)}" dst-path="expressnet-radsec-ca.pem" }} on-error={{ :log warning "Expressnet: RadSec CA download failed" }};
        :do {{ /certificate import file-name="expressnet-radsec-ca.pem" passphrase="" }} on-error={{ :log warning "Expressnet: RadSec CA import failed" }};
        :foreach billingCa in=[/certificate find where common-name="{_rsc_escape(radsec_ca_common_name)}"] do={{ :do {{ /certificate set $billingCa trusted=yes }} on-error={{}} }};
        :do {{ /tool fetch check-certificate=yes url="{_rsc_escape(radsec_bundle_url)}" dst-path="expressnet-radsec-client.p12" }} on-error={{ :log warning "Expressnet: RadSec client bundle download failed" }};
        :do {{ /certificate import file-name="expressnet-radsec-client.p12" passphrase="" }} on-error={{ :log warning "Expressnet: RadSec client bundle import failed" }};
        :foreach billingClientCert in=[/certificate find] do={{
            :local billingClientCn "";
            :do {{ :set billingClientCn [/certificate get $billingClientCert common-name] }} on-error={{}};
            :if (($billingClientCn = "{_rsc_escape(radsec_common_name)}") && [/certificate get $billingClientCert private-key]) do={{
                :set billingRadSecCert [/certificate get $billingClientCert name];
                :do {{ /certificate set $billingClientCert trusted=yes }} on-error={{}};
            }}
        }};
        :if ([:len $billingRadSecCert] = 0) do={{ :log warning "Expressnet: RadSec client certificate is unavailable" }};
        """

    radius_client_fields = (
        ' protocol=radsec certificate=$billingRadSecCert radsec-timeout=3s'
        if radius_config.get("transport") == "radsec"
        else ""
    )
    radius_add_script = (
        # Keep a last known-good client in place while refreshing its
        # certificate. The old remove-then-add flow left /radius empty after
        # any transient certificate download/import failure. RouterOS only
        # accepts an IPv4/IPv6 literal in /radius address, even though the
        # RadSec endpoint is configured as a DNS name.
        f''':local billingRadiusAddress "";
        :do {{ :set billingRadiusAddress [:resolve "{_rsc_escape(radius_config["server_ip"])}"] }} on-error={{ :log error "Expressnet: RadSec endpoint DNS resolution failed" }};
        :if (([:len $billingRadiusAddress] > 0) && ([:len $billingRadSecCert] > 0)) do={{
            :do {{ /radius add service=ppp,hotspot address=$billingRadiusAddress secret="{_rsc_escape(radius_shared_secret)}" authentication-port={_rsc_escape(radius_config["auth_port"])} accounting-port={_rsc_escape(radius_config["acct_port"])} timeout=3s{radius_client_fields} comment="{radius_comment}" }} on-error={{}};
            :do {{ /radius set [find comment="{radius_comment}"] service=ppp,hotspot address=$billingRadiusAddress secret="{_rsc_escape(radius_shared_secret)}" authentication-port={_rsc_escape(radius_config["auth_port"])} accounting-port={_rsc_escape(radius_config["acct_port"])} timeout=3s{radius_client_fields} comment="{radius_comment}" }} on-error={{}};
            :if ([:len [/radius find comment="{radius_comment}"]] = 0) do={{ :log error "Expressnet: RadSec client could not be created or updated" }};
        }} else={{ :log error "Expressnet: RadSec client certificate or endpoint address is missing; /radius was left unchanged" }}'''
        if radius_config.get("transport") == "radsec"
        else f''':local billingRadiusAddress "";
        :do {{ :set billingRadiusAddress [:resolve "{_rsc_escape(radius_config["server_ip"])}"] }} on-error={{ :log error "Expressnet: RADIUS endpoint DNS resolution failed" }};
        :if ([:len $billingRadiusAddress] > 0) do={{
            :do {{ /radius add service=ppp,hotspot address=$billingRadiusAddress secret="{_rsc_escape(radius_shared_secret)}" authentication-port={_rsc_escape(radius_config["auth_port"])} accounting-port={_rsc_escape(radius_config["acct_port"])} timeout=3s comment="{radius_comment}" }} on-error={{}};
            :do {{ /radius set [find comment="{radius_comment}"] service=ppp,hotspot address=$billingRadiusAddress secret="{_rsc_escape(radius_shared_secret)}" authentication-port={_rsc_escape(radius_config["auth_port"])} accounting-port={_rsc_escape(radius_config["acct_port"])} timeout=3s comment="{radius_comment}" }} on-error={{}};
            :if ([:len [/radius find comment="{radius_comment}"]] = 0) do={{ :log error "Expressnet: RADIUS client could not be created or updated" }};
        }} else={{ :log error "Expressnet: RADIUS endpoint address is missing" }}'''
    )
    radius_script = f"""
        :log info "Expressnet: configuring RADIUS client for Hotspot and PPPoE";
        {radsec_certificate_script}
        {radius_add_script}
        {radsec_dns_refresh_script(tenant) if radius_config.get("transport") == "radsec" else ""}
        :if ([:len [/radius find comment="{radius_comment}"]] = 0) do={{
            :set billingRadiusFlag "no";
            /ppp aaa set use-radius=no accounting=no;
            :do {{ /ip hotspot profile set [find name="Expressnet-profile"] use-radius=no radius-accounting=no }} on-error={{}}
            :log warning "Expressnet: RadSec service unavailable; local customer access remains enabled"
        }} else={{
            :set billingRadiusFlag "yes";
            /ppp aaa set use-radius=yes accounting=yes interim-update=5m;
            :log info "Expressnet: RadSec client configured";
            :put ("Expressnet RadSec client created: " . [:len [/radius find comment="{radius_comment}"]]);
            :delay 3s;
            :do {{ :local billingRadSecConn [:len [/ip firewall connection find where protocol=tcp dst-address~":{_rsc_escape(radius_config["auth_port"])}\\$"]]; :if ($billingRadSecConn > 0) do={{ :log info "Expressnet: RadSec TLS session to cloud established" }} else={{ :log warning "Expressnet: RadSec session not yet open; it connects on first customer login" }} }} on-error={{}}
        }};
        """
    if not radius_enabled_for_router:
        radius_script = (
            f':log error "Billing SaaS: RadSec client was not configured: {_rsc_escape(radius_config.get("disabled_reason") or "missing RadSec settings")}";\n'
            ':log info "Billing SaaS: using local Hotspot users synced by cloud agent";\n'
            ':do { /radius remove [find comment="Expressnet radius"] } on-error={}\n'
            '/ppp aaa set use-radius=no accounting=no;\n'
            ':do { /ip hotspot profile set [find name="Expressnet-profile"] use-radius=no } on-error={}\n'
            ':do { /ip firewall filter remove [find comment="billing-saas allow radius"] } on-error={}\n'
        )
    hotspot_radius_flags = "yes" if radius_enabled_for_router else "no"
    # A tenant that supplies a public router host can use the direct RouterOS
    # API path immediately after provisioning.  A static platform egress CIDR
    # is optional hardening: Railway Hobby, for example, does not provide one.
    # In that case API-SSL still authenticates the *server* with the platform
    # CA; plaintext API stays disabled and the router certificate is scoped to
    # this tenant/router.
    direct_api_sources = _router_api_allowed_sources()
    direct_api_enabled = bool(tenant.get("mikrotik_host"))
    api_ssl_sources = [f"{wg_server_tunnel_ip}/32"] if vpn_peer_enabled else direct_api_sources
    api_ssl_source_list = ",".join(api_ssl_sources) if api_ssl_sources else "0.0.0.0/0"
    # This is intentionally not an administrator account. The application
    # needs only the binary API plus read/write configuration privileges for
    # customer, Hotspot, PPPoE and bridge changes.
    router_api_account_script = f"""
        :do {{ /user group add name="expressnet-api" policy=api,read,write comment="Expressnet direct API" }} on-error={{ :do {{ /user group set [find name="expressnet-api"] policy=api,read,write comment="Expressnet direct API" }} on-error={{ :log error "Expressnet: could not prepare the direct API permission group" }} }};
        :if ([:len [/user find name="{_rsc_escape(platform_api_user)}"]] = 0) do={{
            :do {{ /user add name="{_rsc_escape(platform_api_user)}" password="{_rsc_escape(platform_api_password)}" group="expressnet-api" comment="Expressnet direct API" }} on-error={{ :log error "Expressnet: could not create the direct API account" }}
        }} else={{
            :do {{ /user set [find name="{_rsc_escape(platform_api_user)}"] password="{_rsc_escape(platform_api_password)}" group="expressnet-api" comment="Expressnet direct API" disabled=no }} on-error={{ :log error "Expressnet: could not update the direct API account" }}
        }};
        """
    api_ssl_certificate_script = f"""
        :local billingCsrOk true;
        :local billingCertName "expressnet-api-{csr_suffix}";
        :local billingTemplate "expressnet-csr-{csr_suffix}";
        :local billingReply "expressnet-csr-{csr_suffix}.pem";
        :if (([:len [/file find name="certificate-request.pem"]] > 0) || ([:len [/file find name="certificate-request_key.pem"]] > 0)) do={{
            :set billingCsrOk false; :log error "Expressnet: existing CSR files require operator review";
        }};
        :if ($billingCsrOk) do={{ :do {{ /certificate add name=$billingTemplate common-name="{_rsc_escape(api_ssl_common_name)}" key-size=2048 key-usage=digital-signature,key-encipherment,tls-server; /certificate create-certificate-request template=$billingTemplate key-passphrase="{_rsc_escape(csr_passphrase)}" }} on-error={{ :set billingCsrOk false; :log error "Expressnet: router CSR generation failed" }} }};
        :if ($billingCsrOk) do={{ :do {{ /tool fetch check-certificate=yes http-method=post http-header-field="Authorization:Bearer {_rsc_escape(csr_token)}" http-data=[/file get [find name="certificate-request.pem"] contents] url="{_rsc_escape(api_ssl_csr_url)}" dst-path=$billingReply }} on-error={{ :set billingCsrOk false; :log error "Expressnet: router CSR signing failed" }} }};
        :if ($billingCsrOk) do={{ :do {{ /certificate import file-name=$billingReply name=$billingCertName trusted=no; /certificate import file-name="certificate-request_key.pem" passphrase="{_rsc_escape(csr_passphrase)}" }} on-error={{ :set billingCsrOk false; :log error "Expressnet: certificate or router key import failed" }} }};
        :local billingApiCert [/certificate find where name=$billingCertName];
        :if (($billingCsrOk) && ([:len $billingApiCert] = 1)) do={{
            :if ([/certificate get $billingApiCert private-key]) do={{
                :do {{ /ip service set api-ssl disabled=no port=8729 certificate=$billingCertName tls-version=only-1.2 address={_rsc_escape(api_ssl_source_list)}; /ip service set api disabled=yes }} on-error={{ :set billingCsrOk false; :log error "Expressnet: API-SSL service setup failed" }};
                :if ($billingCsrOk) do={{ :do {{ /file remove [find name="certificate-request.pem"]; /file remove [find name="certificate-request_key.pem"]; /file remove [find name=$billingReply] }} on-error={{}} }};
            }} else={{ :set billingCsrOk false }};
        }} else={{ :set billingCsrOk false }};
        :if (!$billingCsrOk) do={{ :log warning "Expressnet: signed certificate and router-local key were not verified; existing API-SSL was preserved" }};
        """
    if vpn_peer_enabled:
        api_ssl_firewall_rules = (
            f':do {{ /ip firewall filter add chain=input action=accept in-interface={wireguard_name} protocol=tcp dst-port=8729 place-before=[find comment="defconf: drop all not coming from LAN"] comment="Expressnet allow api-ssl" }} on-error={{ /ip firewall filter add chain=input action=accept in-interface={wireguard_name} protocol=tcp dst-port=8729 comment="Expressnet allow api-ssl" }}\n'
        )
    elif direct_api_sources:
        api_ssl_firewall_rules = "".join(
            f':do {{ /ip firewall filter add chain=input action=accept src-address={_rsc_escape(source)} protocol=tcp dst-port=8729 place-before=[find comment="defconf: drop all not coming from LAN"] comment="Expressnet allow api-ssl" }} on-error={{ /ip firewall filter add chain=input action=accept src-address={_rsc_escape(source)} protocol=tcp dst-port=8729 comment="Expressnet allow api-ssl" }}\n'
            for source in direct_api_sources
        )
    else:
        # MikroTik Cloud DDNS is collected during provisioning when a tenant
        # has not saved a router host. Railway Hobby has dynamic egress, so
        # API-SSL is reachable on its encrypted port after the certificate is
        # installed; a static source allowlist narrows this later.
        api_ssl_firewall_rules = (
            ':do { /ip firewall filter add chain=input action=accept protocol=tcp dst-port=8729 place-before=[find comment="defconf: drop all not coming from LAN"] comment="Expressnet allow api-ssl" } on-error={ /ip firewall filter add chain=input action=accept protocol=tcp dst-port=8729 comment="Expressnet allow api-ssl" }\n'
        )
    api_vpn_firewall_script = (
        f':do {{ /ip firewall filter remove [find comment="Expressnet allow api-ssl"] }} on-error={{}}\n'
        + api_ssl_firewall_rules
    )

    # --- Extracted from field export: /ip service set api address=10.9.0.1/32 ---
    # Plus /tool mac-server and /tool mac-server mac-winbox restricted to LAN list only.
    # Locks the router's management plane so Winbox/MAC-Telnet discovery and the RouterOS
    # API can't be reached from the open hotspot bridge — only from LAN or the VPN tunnel.
    mgmt_lockdown_script = f"""
        :log info "Billing SaaS: locking down management plane";
        :do {{ /interface list member remove [find interface="{_rsc_escape(bridge_name)}"] }} on-error={{}}
        :do {{ /interface list add name=EXPRESSNET-CUSTOMER comment="Expressnet customer-only interfaces" }} on-error={{}}
        :do {{ /interface list member add list=EXPRESSNET-CUSTOMER interface="{_rsc_escape(bridge_name)}" comment="billing-saas customer bridge" }} on-error={{ /interface list member set [find interface="{_rsc_escape(bridge_name)}"] list=EXPRESSNET-CUSTOMER comment="billing-saas customer bridge" }}
        :do {{ /ip service set telnet disabled=yes }} on-error={{}}
        :do {{ /ip service set ftp disabled=yes }} on-error={{}}
        :do {{ /tool mac-server set allowed-interface-list=LAN }} on-error={{ :log warning "Billing SaaS: mac-server lockdown failed" }}
        :do {{ /tool mac-server mac-winbox set allowed-interface-list=LAN }} on-error={{ :log warning "Billing SaaS: mac-winbox lockdown failed" }}
        """

    # Cloud DDNS gives the platform a stable, certificate-verifiable public
    # hostname without asking a tenant to discover or type its WAN address.
    # The callback stores that hostname before the certificate bundle below is
    # requested, so the leaf certificate has the correct DNS SAN.
    api_ssl_host_was_configured = "yes" if (vpn_peer_enabled or direct_api_enabled) else "no"
    # Do not send the generated WireGuard placeholder for a router that is
    # not using a WireGuard peer. Previously that placeholder won over the
    # public Cloud address in ``router_provision_complete``. The resulting
    # API-SSL leaf then contained a 10.9.x.x SAN which Railway cannot reach
    # and which fails TLS hostname verification for the router's public host.
    callback_wg_tunnel_ip = _rsc_escape(wg_router_api_ip) if vpn_peer_enabled else ""
    callback_mode = "wireguard" if vpn_peer_enabled else "direct"
    provisioning_callback_script = f""":local billingWgPub "";
        :local billingCloudDns "";
        :local billingRouterHost "";
        :local billingCloudWarning "";
        :local billingBehindNat "no";
        :do {{ /ip cloud set ddns-enabled=yes update-time=yes }} on-error={{ :log warning "Expressnet: MikroTik Cloud DDNS could not be enabled" }};
        :do {{ /ip cloud force-update }} on-error={{}};
        :delay 5s;
        :do {{ :set billingCloudDns [/ip cloud get dns-name] }} on-error={{ :log warning "Expressnet: MikroTik Cloud DDNS hostname is unavailable" }};
        :do {{ :set billingCloudWarning [/ip cloud get warning] }} on-error={{}};
        :if ([:len $billingCloudWarning] > 0) do={{ :set billingBehindNat "yes"; :log warning ("Expressnet: upstream NAT detected; using secure outbound connector: " . $billingCloudWarning) }};
        :if ([:len $billingCloudDns] > 0) do={{ :set billingRouterHost $billingCloudDns }} else={{ :do {{ :set billingRouterHost [/ip cloud get public-address] }} on-error={{ :log warning "Expressnet: router public address is unavailable" }} }};
        :do {{ :set billingWgPub [/interface wireguard get [find name={wireguard_name}] public-key] }} on-error={{}}
        :do {{ /tool fetch check-certificate=yes keep-result=no url=("{callback_url}{callback_join}radius=" . $billingRadiusFlag . "&wg_public_key=" . $billingWgPub . "&wg_tunnel_ip={callback_wg_tunnel_ip}&router_host=" . $billingRouterHost . "&behind_nat=" . $billingBehindNat . "&bridge={_rsc_escape(bridge_name)}&mode={callback_mode}") }} on-error={{ :log warning "Billing SaaS provisioning callback failed" }}"""
    api_ssl_after_callback_script = f"""
        :if ($billingBehindNat = "yes") do={{
            :do {{ /ip service set api disabled=yes }} on-error={{}};
            :do {{ /ip service set api-ssl disabled=yes }} on-error={{}};
            :do {{ /ip firewall filter remove [find comment="Expressnet allow api-ssl"] }} on-error={{}};
            :log info "Expressnet: inbound API-SSL disabled; secure outbound connector is NAT-safe";
        }} else={{ :if (([:len $billingRouterHost] > 0) || ("{api_ssl_host_was_configured}" = "yes")) do={{
            {router_api_account_script}
            {api_ssl_certificate_script}
        }} else={{
            :do {{ /ip service set api disabled=yes }} on-error={{}};
            :do {{ /ip service set api-ssl disabled=yes }} on-error={{}};
            :log warning "Expressnet: API-SSL remains disabled because no public router hostname is available";
        }} }};
        """
    vpn_health_script = f"""
        :log info "Billing SaaS Step 5: verifying VPN connectivity";
        :local billingVpnPing 0;
        :do {{ :set billingVpnPing [/ping {_rsc_escape(wg_server_tunnel_ip)} count=3 interval=1s] }} on-error={{ :log warning "Billing SaaS: VPN ping failed" }}
        :if ($billingVpnPing = 0) do={{ :log warning "Billing SaaS: VPN server did not respond to ping; RADIUS may be unreachable until the tunnel is up" }} else={{ :log info ("Billing SaaS: VPN ping replies=" . $billingVpnPing) }}
        :local billingPeerId [/interface wireguard peers find name=peer1];
        :if ([:len $billingPeerId] > 0) do={{ :log info ("Billing SaaS: WireGuard peer configured, last-handshake=" . [/interface wireguard peers get $billingPeerId last-handshake]) }} else={{ :log warning "Billing SaaS: WireGuard peer not found after setup" }}
    """
    if not vpn_peer_enabled:
        vpn_health_script = ':log info "Billing SaaS Step 5: VPN health check skipped; local agent mode is active";'
    verification_script = """
        :log info ("Expressnet verify: /radius count=" . [:len [/radius find comment="Expressnet radius"]]);
        :if ([:len [/radius find comment="Expressnet radius"]] = 0) do={ :log warning "Expressnet: remote login is unavailable; local customer accounts will continue to work" }
        :log info ("Expressnet verify: hotspot profile use-radius=" . [/ip hotspot profile get [find name=Expressnet-profile] use-radius]);
        :if ([/ip hotspot profile get [find name=Expressnet-profile] use-radius] != "yes") do={ :log warning "Expressnet verify warning: /ip hotspot profile use-radius is not yes; continuing with local synced Hotspot users until RADIUS is confirmed" }
        :log info ("Billing SaaS verify: /ip hotspot host count=" . [:len [/ip hotspot host find]]);
        :log info ("Billing SaaS verify: /ip hotspot active count=" . [:len [/ip hotspot active find]]);
        :log info ("Billing SaaS verify: PPP profiles=" . [:len [/ppp profile find]] . " Hotspot user profiles=" . [:len [/ip hotspot user profile find]]);
        :foreach p in=[/ppp profile find comment="billing-saas-package"] do={
            :local pn [/ppp profile get $p name];
            :if ([:len [/ip hotspot user profile find name=$pn comment="billing-saas-package"]] > 0) do={ :log warning ("Billing SaaS verify: package name exists in both PPP and Hotspot profile stores: " . $pn) }
        }
    """
    if not vpn_peer_enabled:
        verification_script = """
        :log info "Billing SaaS verify: local agent mode active";
        :log info ("Expressnet verify: hotspot profile use-radius=" . [/ip hotspot profile get [find name=Expressnet-profile] use-radius]);
        :log info ("Billing SaaS verify: /ip hotspot host count=" . [:len [/ip hotspot host find]]);
        :log info ("Billing SaaS verify: /ip hotspot active count=" . [:len [/ip hotspot active find]]);
        """
    radius_verify_script = (
        ':if ($billingRadiusFlag = "yes") do={ :if ([:len [/ip hotspot profile find name=Expressnet-profile use-radius=yes]] = 0) do={ :log warning "Expressnet: online login is unavailable; local synced customer accounts remain enabled" } else={ :log info "Expressnet: online login is configured" } } else={ :log info "Expressnet: local customer login is active" }'
        if radius_enabled_for_router
        else ':log info "Billing SaaS: local Hotspot profile does not use RADIUS because local agent mode is active";'
    )
    # An already-provisioned router only needs this compact import when RadSec
    # is enabled later. Re-running the complete bootstrap can alter LAN,
    # firewall and captive-portal state unnecessarily.
    if request.GET.get("radsec_only") == "1":
        if not radius_enabled_for_router or radius_config.get("transport") != "radsec":
            return HttpResponse(
                ':error "Billing SaaS: RadSec is not ready on the platform";\n',
                status=409,
                content_type="text/plain",
            )
        return HttpResponse(
            f''':log info "Billing SaaS: applying RadSec-only bootstrap";
            :local billingRadiusFlag "no";
            {radius_script}
            :do {{ /ip hotspot profile set [find name="{hotspot_profile_name}"] use-radius=$billingRadiusFlag radius-accounting=$billingRadiusFlag }} on-error={{ :log warning "Expressnet: hotspot RADIUS profile update failed" }};
            {radius_verify_script}
            {provisioning_callback_script}
            :log info "Billing SaaS: RadSec-only bootstrap complete";\n''',
            content_type="text/plain",
        )
    hotspot_server_script = f"""
        :log info "Billing SaaS: binding Hotspot server to billing bridge";
        :if ([:len [/ip address find interface=$billingBridge]] > 0) do={{
            :local billingHotspotServer [/ip hotspot find interface=$billingBridge];
            :if ([:len $billingHotspotServer] = 0) do={{ :set billingHotspotServer [/ip hotspot find name="{hotspot_server_name}"] }}
            :if ([:len $billingHotspotServer] > 0) do={{
                /ip hotspot set $billingHotspotServer name="{hotspot_server_name}" interface=$billingBridge address-pool={hotspot_pool_name} profile={hotspot_profile_name} disabled=no
            }} else={{
                /ip hotspot add name="{hotspot_server_name}" interface=$billingBridge address-pool={hotspot_pool_name} profile={hotspot_profile_name} disabled=no
            }}
            :foreach hs in=[/ip hotspot find name="{hotspot_server_name}"] do={{ :if ([/ip hotspot get $hs interface] != $billingBridge) do={{ /ip hotspot disable $hs }} }}
            :if ([:len [/ip hotspot find interface=$billingBridge disabled=no]] = 0) do={{ :log error "Billing SaaS: Hotspot server is not active on billing bridge"; :error "Hotspot server missing on billing bridge" }}
        }} else={{ :log info "Billing SaaS: retaining the existing LAN gateway until a customer port is assigned" }}
        """

    try:
        ref(f"tenants/{tenant_id}").update({
            "mikrotik_provisioning_status": "script_downloaded",
            "mikrotik_script_downloaded_at": iso_now(),
            "mikrotik_vpn_enabled": vpn_interface_enabled,
            "mikrotik_vpn_peer_enabled": vpn_peer_enabled,
            "mikrotik_vpn_status": "configured" if vpn_peer_enabled else ("interface_configured" if vpn_interface_enabled else "agent_mode"),
            "mikrotik_vpn_peer_status": "configured" if vpn_peer_enabled else ("pending_server_peer" if vpn_interface_enabled else "agent_mode"),
            "radius_enabled": radius_enabled_for_router,
            "radius_nas_configured": radius_enabled_for_router,
            "mikrotik_vpn_tunnel_ip": wg_router_tunnel_ip if vpn_interface_enabled else "",
            # Do not point direct binary API calls at a tunnel address until
            # the peer is actually configured. An interface without a peer is
            # unreachable from Railway and silently forces slow agent polling.
            "mikrotik_host": wg_router_api_ip if vpn_peer_enabled else tenant.get("mikrotik_host", ""),
            "mikrotik_port": int(tenant.get("mikrotik_port") or 8729),
            "mikrotik_user": platform_api_user,
            "mikrotik_pass": platform_api_password,
            "mikrotik_platform_api_user": platform_api_user,
            "mikrotik_platform_api_password": platform_api_password,
            "mikrotik_use_ssl": True,
            "mikrotik_ssl_verify": True,
            "mikrotik_bridge_name": bridge_name,
            "mikrotik_wan_interface": wan_interface,
        })
        for package_id_value in package_profile_ids:
            ref(f"tenants/{tenant_id}/packages/{package_id_value}").update({
                "ppp_profile_status": "queued",
                "ppp_profile_queued_at": iso_now(),
                "ppp_profile_error": None,
            })
    except OperationalError:
        close_old_connections()
        try:
            ref(f"tenants/{tenant_id}").update({
                "mikrotik_provisioning_status": "script_downloaded",
                "mikrotik_script_downloaded_at": iso_now(),
                "mikrotik_vpn_enabled": vpn_interface_enabled,
                "mikrotik_vpn_peer_enabled": vpn_peer_enabled,
                "mikrotik_vpn_status": "configured" if vpn_peer_enabled else ("interface_configured" if vpn_interface_enabled else "agent_mode"),
                "mikrotik_vpn_peer_status": "configured" if vpn_peer_enabled else ("pending_server_peer" if vpn_interface_enabled else "agent_mode"),
                "radius_enabled": radius_enabled_for_router,
                "radius_nas_configured": radius_enabled_for_router,
                "mikrotik_vpn_tunnel_ip": wg_router_tunnel_ip if vpn_interface_enabled else "",
                "mikrotik_host": wg_router_api_ip if vpn_peer_enabled else tenant.get("mikrotik_host", ""),
                "mikrotik_port": int(tenant.get("mikrotik_port") or 8729),
                "mikrotik_user": platform_api_user,
                "mikrotik_pass": platform_api_password,
                "mikrotik_platform_api_user": platform_api_user,
                "mikrotik_platform_api_password": platform_api_password,
                "mikrotik_use_ssl": True,
                "mikrotik_ssl_verify": True,
                "mikrotik_bridge_name": bridge_name,
                "mikrotik_wan_interface": wan_interface,
            })
            for package_id_value in package_profile_ids:
                ref(f"tenants/{tenant_id}/packages/{package_id_value}").update({
                    "ppp_profile_status": "queued",
                    "ppp_profile_queued_at": iso_now(),
                    "ppp_profile_error": None,
                })
        except OperationalError:
            pass

    interface_report_loop = f"""
        :log info "Billing SaaS: reporting interfaces";
        :foreach i in=[/interface find] do={{
            :local n [/interface get $i name];
            :local t [/interface get $i type];
            :local mac "";
            :do {{ :set mac [/interface get $i mac-address] }} on-error={{}}
            :local run [/interface get $i running];
            :local dis [/interface get $i disabled];
            :do {{ /tool fetch keep-result=no url=("{snapshot_interface_url}?name=" . $n . "&type=" . $t . "&mac_address=" . $mac . "&running=" . $run . "&disabled=" . $dis) }} on-error={{ :log warning "Billing SaaS: interface report failed" }}
        }}
        """

    profile_and_server_report_loop = f"""
        :log info "Billing SaaS: reporting profiles and servers";
        :foreach p in=[/ppp profile find] do={{
            :local pn [/ppp profile get $p name];
            :local pr "";
            :do {{ :set pr [/ppp profile get $p rate-limit] }} on-error={{}}
            :do {{ /tool fetch keep-result=no url=("{snapshot_pppoe_profile_url}?name=" . $pn . "&rate_limit=" . $pr) }} on-error={{}}
        }}
        :foreach p in=[/ip hotspot user profile find] do={{
            :local pn [/ip hotspot user profile get $p name];
            :local pr "";
            :do {{ :set pr [/ip hotspot user profile get $p rate-limit] }} on-error={{}}
            :do {{ /tool fetch keep-result=no url=("{snapshot_hotspot_profile_url}?name=" . $pn . "&rate_limit=" . $pr) }} on-error={{}}
        }}
        :foreach s in=[/interface pppoe-server server find] do={{
            :local sn [/interface pppoe-server server get $s service-name];
            :local si [/interface pppoe-server server get $s interface];
            :local sp [/interface pppoe-server server get $s default-profile];
            :local sd [/interface pppoe-server server get $s disabled];
            :do {{ /tool fetch keep-result=no url=("{snapshot_pppoe_server_url}?name=" . $sn . "&interface=" . $si . "&default_profile=" . $sp . "&disabled=" . $sd) }} on-error={{}}
        }}
        :foreach h in=[/ip hotspot find] do={{
            :local hn [/ip hotspot get $h name];
            :local hi [/ip hotspot get $h interface];
            :local hp [/ip hotspot get $h profile];
            :local hd [/ip hotspot get $h disabled];
            :do {{ /tool fetch keep-result=no url=("{snapshot_hotspot_server_url}?name=" . $hn . "&interface=" . $hi . "&profile=" . $hp . "&disabled=" . $hd) }} on-error={{}}
        }}
        """

    pppoe_script = f"""
        :log info "Billing SaaS Step 8: provisioning PPPoE service without mixing Hotspot profiles";
        :do {{ /ppp profile add name="{ppp_profile_name}" local-address={_rsc_escape(lan_gateway)} remote-address={hotspot_pool_name} dns-server={_rsc_escape(lan_gateway)} only-one=yes comment="Added by Expressnet" }} on-error={{ /ppp profile set [find name="{ppp_profile_name}"] local-address={_rsc_escape(lan_gateway)} remote-address={hotspot_pool_name} dns-server={_rsc_escape(lan_gateway)} only-one=yes comment="Added by Expressnet" }}
        :local billingPppoeServer [/interface pppoe-server server find service-name="{pppoe_service_name}"];
        :if ([:len $billingPppoeServer] = 0) do={{ :set billingPppoeServer [/interface pppoe-server server find interface=$billingBridge] }}
        :if ([:len $billingPppoeServer] > 0) do={{
            /interface pppoe-server server set $billingPppoeServer service-name="{pppoe_service_name}" authentication=pap,chap,mschap1,mschap2 interface=$billingBridge default-profile="{ppp_profile_name}" one-session-per-host=yes disabled=no
        }} else={{
            /interface pppoe-server server add service-name="{pppoe_service_name}" authentication=pap,chap,mschap1,mschap2 interface=$billingBridge default-profile="{ppp_profile_name}" one-session-per-host=yes disabled=no
        }}
        :if ([:len [/interface pppoe-server server find service-name="{pppoe_service_name}" disabled=no]] = 0) do={{ :log error "Billing SaaS: PPPoE server was not created or is disabled"; :error "PPPoE server missing" }}
    """

    # --- Extracted from field export: /ip firewall address-list + /ip hotspot walled-garden ip
    # (Expressnet-portal-ips list of FQDNs, matched by dst-address-list rather than a single
    # one-time :resolve'd IP). RouterOS re-resolves FQDN address-list entries on its own, so the
    # walled garden survives DNS/IP changes on the portal host without re-provisioning.
    walled_garden_fqdn_script = "".join(
        f':do {{ /ip firewall address-list add address="{_rsc_escape(h)}" list=Expressnet-portal-ips comment="Expressnet-hotspot-ip-wg" }} on-error={{}}\n'
        for h in portal_wg_hosts
    ) + """
        :do { /ip hotspot walled-garden ip remove [find comment="billing-saas captive portal access"] } on-error={}
        :do { /ip firewall filter remove [find comment="billing-saas allow captive portal 80"] } on-error={}
        :do { /ip firewall filter remove [find comment="billing-saas allow captive portal 443"] } on-error={}
        :do { /ip hotspot walled-garden ip add action=accept dst-address-list=Expressnet-portal-ips dst-port=80 protocol=tcp comment=Expressnet-hotspot-ip-wg } on-error={}
        :do { /ip hotspot walled-garden ip add action=accept dst-address-list=Expressnet-portal-ips dst-port=443 protocol=tcp comment=Expressnet-hotspot-ip-wg } on-error={}
        :do { /ip firewall filter add chain=forward action=accept in-interface=$billingBridge dst-address-list=Expressnet-portal-ips protocol=tcp dst-port=80 place-before=[find comment="defconf: drop all not coming from LAN"] comment="billing-saas allow captive portal 80" } on-error={ /ip firewall filter add chain=forward action=accept in-interface=$billingBridge dst-address-list=Expressnet-portal-ips protocol=tcp dst-port=80 comment="billing-saas allow captive portal 80" }
        :do { /ip firewall filter add chain=forward action=accept in-interface=$billingBridge dst-address-list=Expressnet-portal-ips protocol=tcp dst-port=443 place-before=[find comment="defconf: drop all not coming from LAN"] comment="billing-saas allow captive portal 443" } on-error={ /ip firewall filter add chain=forward action=accept in-interface=$billingBridge dst-address-list=Expressnet-portal-ips protocol=tcp dst-port=443 comment="billing-saas allow captive portal 443" }
        """

    # Keep RouterOS's Hotspot proxy reachable from the customer bridge.  A raw
    # prerouting drop on ports 64872-64875 runs before Hotspot interception and
    # prevents Android/iOS from receiving the captive-portal redirect. Remove
    # the rule left by older provisioning scripts; retain only the DNS flood
    # protection below.
    hotspot_abuse_protection_script = """
        :do { /ip firewall raw remove [find comment~"Expressnet-hotspot"] } on-error={}
        :do { /ip firewall filter remove [find comment~"Expressnet-hotspot-dns-flood-cap"] } on-error={}
        :do { /ip firewall filter add action=accept chain=input dst-limit=100,200,src-address/1m dst-port=53 in-interface=$billingBridge protocol=udp place-before=[find comment="defconf: drop all not coming from LAN"] comment=Expressnet-hotspot-dns-flood-cap } on-error={}
        :do { /ip firewall filter add action=drop chain=input dst-port=53 in-interface=$billingBridge protocol=udp place-before=[find comment="defconf: drop all not coming from LAN"] comment=Expressnet-hotspot-dns-flood-cap } on-error={}
        :do { /ip firewall filter add action=accept chain=input dst-limit=100,200,src-address/1m dst-port=53 in-interface=$billingBridge protocol=tcp place-before=[find comment="defconf: drop all not coming from LAN"] comment=Expressnet-hotspot-dns-flood-cap } on-error={}
        :do { /ip firewall filter add action=drop chain=input dst-port=53 in-interface=$billingBridge protocol=tcp place-before=[find comment="defconf: drop all not coming from LAN"] comment=Expressnet-hotspot-dns-flood-cap } on-error={}
        """
    router_hardening_script = "\n        ".join(_router_hardening_script())

    script = f""":log info "Billing SaaS Step 1: provisioning token validated by Expressnet server";
        {dns_bootstrap_script}
        :local billingVer [/system resource get version];
        :local billingVerNum $billingVer;
        :local billingSpaceIdx [:find $billingVer " "];
        :if ([:len $billingSpaceIdx] > 0) do={{ :set billingVerNum [:pick $billingVer 0 $billingSpaceIdx] }}
        :local billingDot1 [:find $billingVerNum "."];
        :local billingMajor 0;
        :if ([:len $billingDot1] > 0) do={{ :set billingMajor [:tonum [:pick $billingVerNum 0 $billingDot1]] }} else={{ :set billingMajor [:tonum $billingVerNum] }}
        :if ($billingMajor < 7) do={{
            :log warning ("Billing SaaS: RouterOS " . $billingVer . " detected; WireGuard VPN will be skipped if unsupported.");
        }}
        :log info "Billing SaaS Step 2: creating bridge, DHCP, IP pool, firewall, and NAT";
        :local billingBridge "{_rsc_escape(bridge_name)}";
        :local billingRadiusFlag "{hotspot_radius_flags}";
        :do {{ /interface bridge add name=$billingBridge comment="Created by Expressnet" }} on-error={{ /interface bridge set [find name=$billingBridge] comment="Created by Expressnet" }}
        :do {{ /interface list member remove [find interface=$billingBridge] }} on-error={{}}
        :do {{ /interface list add name=EXPRESSNET-CUSTOMER comment="Expressnet customer-only interfaces" }} on-error={{}}
        :do {{ /interface list member add list=EXPRESSNET-CUSTOMER interface=$billingBridge comment="billing-saas customer bridge" }} on-error={{ /interface list member set [find interface=$billingBridge] list=EXPRESSNET-CUSTOMER comment="billing-saas customer bridge" }}
        :log info "Billing SaaS: customer ports are left unchanged during provisioning";
        # Ether2 remains the downstream LAN/management port unless an admin
        # explicitly selects it as the WAN interface.  RSTP plus Ethernet
        # loop-protection prevents an accidental second uplink or cable loop
        # from taking down the customer LAN and captive portal.
        :do {{ /interface ethernet set [find name="ether2"] loop-protect=on loop-protect-disable-time=5m }} on-error={{ :log warning "Billing SaaS: Ether2 loop protection is unsupported on this RouterOS/device" }};
        :foreach billingEther2Port in=[/interface bridge port find interface="ether2"] do={{
            :local billingEther2Bridge [/interface bridge port get $billingEther2Port bridge];
            :do {{ /interface bridge set [find name=$billingEther2Bridge] protocol-mode=rstp }} on-error={{ :log warning "Billing SaaS: could not enable RSTP on the Ether2 LAN bridge" }}
        }};
        # Repair routers provisioned by older scripts: with no assigned
        # customer port, return the LAN gateway to Ether2's existing bridge.
        :if ([:len [/interface bridge port find bridge=$billingBridge]] = 0) do={{
            :local billingManagementBridge "";
            :foreach billingPort in=[/interface bridge port find interface="ether2"] do={{ :set billingManagementBridge [/interface bridge port get $billingPort bridge] }};
            :if (($billingManagementBridge = "") || ($billingManagementBridge = $billingBridge)) do={{
                :foreach billingCandidate in=[/interface bridge find] do={{
                    :local billingCandidateName [/interface bridge get $billingCandidate name];
                    :if (($billingCandidateName != $billingBridge) && ($billingManagementBridge = "")) do={{ :set billingManagementBridge $billingCandidateName }}
                }}
            }};
            :if ([:len $billingManagementBridge] > 0) do={{
                :do {{ /interface bridge set [find name=$billingManagementBridge] protocol-mode=rstp }} on-error={{ :log warning "Billing SaaS: could not enable RSTP on the Ether2 LAN bridge" }};
                :do {{ /ip address set [find address={_rsc_escape(lan_cidr)}] interface=$billingManagementBridge comment="Added by Expressnet" }} on-error={{ :log warning "Billing SaaS: could not restore the existing LAN gateway" }}
            }}
        }};
        # Do not move a factory LAN gateway while no customer port has been
        # assigned. Moving it off the default bridge strands Ether2 and every
        # other untouched LAN port. The selected customer-port command moves
        # the gateway only when that port is intentionally made captive.
        :do {{ /ip address add address={_rsc_escape(lan_cidr)} interface=$billingBridge comment="Added by Expressnet" }} on-error={{ :log info "Billing SaaS: existing LAN gateway retained on its current bridge" }}
        :do {{ /ip pool add name={hotspot_pool_name} ranges={_rsc_escape(dhcp_pool)} comment="IP Pool created by Expressnet" }} on-error={{ /ip pool set [find name={hotspot_pool_name}] ranges={_rsc_escape(dhcp_pool)} comment="IP Pool created by Expressnet" }}
        :if ([:len [/ip address find interface=$billingBridge]] > 0) do={{ :do {{ /ip dhcp-server add name=Expressnet-dhcp interface=$billingBridge address-pool={hotspot_pool_name} disabled=no lease-time=4h }} on-error={{ /ip dhcp-server set [find name=Expressnet-dhcp] interface=$billingBridge address-pool={hotspot_pool_name} disabled=no lease-time=4h }} }} else={{ :log info "Billing SaaS: customer DHCP will start when a customer port is assigned" }}
        :do {{ /ip dhcp-server network add address={_rsc_escape(lan_network)} gateway={_rsc_escape(lan_gateway)} dns-server={_rsc_escape(lan_gateway)} }} on-error={{ /ip dhcp-server network set [find address={_rsc_escape(lan_network)}] gateway={_rsc_escape(lan_gateway)} dns-server={_rsc_escape(lan_gateway)} }}
        :do {{ /interface bridge filter remove [find comment~"billing-saas pppoe-only wlan"] }} on-error={{}}
        :do {{ /interface bridge filter remove [find comment~"billing-saas pppoe-only wifi"] }} on-error={{}}
        :do {{ /interface bridge filter remove [find comment~"billing-saas pppoe-only wireless"] }} on-error={{}}
        :log info "Billing SaaS: configuring only Expressnet-managed firewall and NAT rules";
        # Direct management is API-SSL only. Never enable the clear-text
        # RouterOS API, even briefly during the bootstrap.
        :do {{ /ip service set api disabled=yes }} on-error={{}}
        {router_hardening_script}
        :do {{ /ip firewall filter remove [find comment="billing-saas allow established"] }} on-error={{}}
        :do {{ /ip firewall filter add chain=input action=accept connection-state=established,related comment="billing-saas allow established" }} on-error={{}}
        {api_vpn_firewall_script}
        :do {{ /ip firewall nat remove [find comment="billing-saas masquerade"] }} on-error={{}}
        :do {{ /ip firewall nat add chain=srcnat action=masquerade comment="billing-saas masquerade" }} on-error={{}}
        :do {{ /ip firewall filter remove [find comment="billing-saas allow hotspot dns"] }} on-error={{}}
        :do {{ /ip firewall filter remove [find comment="billing-saas allow hotspot dhcp"] }} on-error={{}}
        :do {{ /ip firewall filter remove [find comment="billing-saas allow hotspot web-proxy"] }} on-error={{}}
        :do {{ /ip firewall filter remove [find comment="billing-saas allow hotspot internet"] }} on-error={{}}
        :do {{ /ip firewall filter add chain=input action=accept in-interface=$billingBridge protocol=udp dst-port=67,68 place-before=[find comment="defconf: drop all not coming from LAN"] comment="billing-saas allow hotspot dhcp" }} on-error={{ /ip firewall filter add chain=input action=accept in-interface=$billingBridge protocol=udp dst-port=67,68 comment="billing-saas allow hotspot dhcp" }}
        :do {{ /ip firewall filter add chain=input action=accept in-interface=$billingBridge protocol=tcp dst-port=80,443,64872-64875 place-before=[find comment="defconf: drop all not coming from LAN"] comment="billing-saas allow hotspot web-proxy" }} on-error={{ /ip firewall filter add chain=input action=accept in-interface=$billingBridge protocol=tcp dst-port=80,443,64872-64875 comment="billing-saas allow hotspot web-proxy" }}
        :do {{ /ip firewall filter add chain=forward action=accept in-interface=$billingBridge hotspot=auth comment="billing-saas allow hotspot internet" }} on-error={{ :log warning "Billing SaaS: authenticated Hotspot forward rule failed" }}
        {hotspot_abuse_protection_script}
        :do {{ /ip dns static remove [find comment="billing-saas hotspot dns"] }} on-error={{}}
        :do {{ /system ntp client set enabled=yes servers=pool.ntp.org }} on-error={{}}
        :do {{ /system clock set time-zone-name="Africa/Nairobi" }} on-error={{}}
        :log info "Billing SaaS: preparing WAN internet";
        :do {{ /ip dhcp-client add interface="{_rsc_escape(wan_interface)}" add-default-route=yes use-peer-dns=yes disabled=no comment="billing-saas wan" }} on-error={{ /ip dhcp-client set [find interface="{_rsc_escape(wan_interface)}"] add-default-route=yes use-peer-dns=yes disabled=no comment="billing-saas wan" }}
        :do {{ /ip dns set allow-remote-requests=yes }} on-error={{}}
        :delay 3s;
        :log info "Billing SaaS: preserving existing PPP secrets and Hotspot users";
        :log info "Billing SaaS Step 3: preparing Hotspot profile and captive portal files without assigning customer ports";
        :do {{ /ip hotspot profile add name={hotspot_profile_name} hotspot-address={_rsc_escape(lan_gateway)} dns-name="{_rsc_escape(hotspot_dns_name)}" login-by=cookie,http-pap,trial,mac-cookie use-radius={hotspot_radius_flags} radius-interim-update=5m html-directory=Expressnet-hotspot }} on-error={{ /ip hotspot profile set [find name={hotspot_profile_name}] hotspot-address={_rsc_escape(lan_gateway)} dns-name="{_rsc_escape(hotspot_dns_name)}" login-by=cookie,http-pap,trial,mac-cookie use-radius={hotspot_radius_flags} radius-interim-update=5m html-directory=Expressnet-hotspot }}
        :do {{ /ip hotspot user profile set [find default=yes] idle-timeout=2h shared-users=2 }} on-error={{}}
        :do {{ /ip hotspot walled-garden remove [find comment="billing-saas captive portal access"] }} on-error={{}}
        :do {{ /ip hotspot walled-garden ip remove [find comment="billing-saas captive portal access"] }} on-error={{}}
        :do {{ /ip firewall address-list remove [find list=Expressnet-portal-ips] }} on-error={{}}
        {captive_hosts_script}
        {walled_garden_fqdn_script}
        {hotspot_file_script}
        {hotspot_server_script}
        :log info "Billing SaaS Step 4: configuring WireGuard and router tunnel keys";
        {vpn_script}
        {watchdog_script}
        {vpn_health_script}
        :log info "Billing SaaS Step 6: configuring RADIUS client";
        {radius_script}
        :log info "Billing SaaS Step 7: enabling and verifying Hotspot RADIUS authentication";
        :foreach hp in=[/ip hotspot profile find name={hotspot_profile_name}] do={{ :do {{ /ip hotspot profile set $hp use-radius=$billingRadiusFlag radius-accounting=$billingRadiusFlag }} on-error={{ :log warning "Expressnet: hotspot radius flag update failed" }} }}
        {radius_verify_script}
        :foreach hs in=[/ip hotspot find interface=$billingBridge] do={{ :do {{ /ip hotspot set $hs profile={hotspot_profile_name} disabled=no }} on-error={{ :log warning "Expressnet: hotspot server radius profile update failed" }} }}
        :log info "Billing SaaS: Hotspot server is active on the billing bridge.";
        {pppoe_script}
        :log info "Billing SaaS Step 7b: locking down management plane";
        {mgmt_lockdown_script}
        :log info "Billing SaaS Step 8: syncing package profiles by service type";
        {package_profile_script or ':log info "Billing SaaS: no package profiles to sync";'}
        :log info "Billing SaaS Step 8b: syncing existing customer access";
        {customer_secret_script or ':log info "Billing SaaS: no existing customer access to sync";'}
        :log info "Billing SaaS Step 8c: syncing saved migration export";
        {migration_customer_script or ':log info "Billing SaaS: no saved migration export to sync";'}
        :local billingHsFileCount [:len [/file find name~"hotspot"]];
        :do {{ /tool fetch keep-result=no url=("{snapshot_url}/hotspot-files-check?count=" . $billingHsFileCount) }} on-error={{ :log warning "Billing SaaS: hotspot file count report failed" }}
        :log info "Billing SaaS Step 9: running health checks and returning provisioning report";
        {snapshot_script}
        {verification_script}
        {wireless_provision_script}
        {provisioning_callback_script}
        {api_ssl_after_callback_script}
        {_router_connector_scheduler_script(agent_poll_url)}
        :if ($billingBehindNat = "yes") do={{ :log info "Expressnet: secure outbound connector enabled for NATed router" }} else={{ :log info "Expressnet: direct API-SSL enabled with secure outbound connector standby" }};
        :log info "Billing SaaS provisioning complete. No customer ports were moved; assign Hotspot or PPPoE ports from the dashboard.";
        :put "Configuration completed successfully. No customer ports were moved; assign Hotspot or PPPoE ports from the dashboard.";
        """
    return HttpResponse(script, content_type="text/plain")


@csrf_exempt
@api_view(["GET"])
def router_agent_poll(request, token):
    try:
        payload = jwt.decode(token, _get_jwt_secret("JWT_SECRET"), algorithms=["HS256"])
    except Exception:
        return HttpResponse("# Invalid or expired agent token\n", status=401, content_type="text/plain")
    if payload.get("purpose") != "mikrotik_agent":
        return HttpResponse("# Invalid agent token\n", status=401, content_type="text/plain")

    tenant_id = str(payload.get("tenant_id") or "")
    agent_router_id = str(payload.get("router_id") or "primary").strip() or "primary"
    connector_renewal_script = ""
    try:
        # The router replaces its scheduler while the current signed URL is
        # still valid.  This preserves per-router, expiring credentials
        # without asking a tenant to run provisioning again every month.
        seconds_remaining = int(payload.get("exp") or 0) - int(utcnow().timestamp())
        if seconds_remaining <= 7 * 24 * 60 * 60:
            renewed_token = _router_connector_token(tenant_id, agent_router_id)
            renewed_url = f"{public_base_url(request).rstrip('/')}/api/router/agent/{renewed_token}/poll"
            connector_renewal_script = _router_connector_scheduler_script(renewed_url)
    except Exception:
        logger.warning("Could not prepare router connector credential renewal tenant=%s", tenant_id, exc_info=True)
    try:
        tenant = ref(f"tenants/{tenant_id}").get()
    except OperationalError:
        close_old_connections()
        try:
            tenant = ref(f"tenants/{tenant_id}").get()
        except OperationalError:
            return HttpResponse(':log warning "Billing SaaS agent: app database is temporarily unreachable";\n', content_type="text/plain")
    if not tenant:
        return HttpResponse("# Unknown tenant\n", status=404, content_type="text/plain")

    # Remember the connector identity actually polling. This lets future
    # dashboard commands target a router that was provisioned with a generated
    # ID even when an older tenant record still calls its only router primary.
    legacy_primary_claim = _single_router_agent_can_claim_legacy_commands(tenant, agent_router_id)
    if str(tenant.get("mikrotik_agent_router_id") or "") != agent_router_id:
        ref(f"tenants/{tenant_id}").update({"mikrotik_agent_router_id": agent_router_id})
        tenant["mikrotik_agent_router_id"] = agent_router_id

    # This small Redis write is the payment-path heartbeat. It intentionally
    # avoids serialising the tenant JSON document on every scheduler poll.
    try:
        cache.set(_agent_liveness_cache_key(tenant_id), True, timeout=_agent_fresh_seconds())
    except Exception:
        logger.warning("Could not update router agent liveness tenant=%s", tenant_id, exc_info=True)

    client_ip = (
        request.META.get("HTTP_NGROK_AGENT_IPS")
        or request.META.get("HTTP_X_FORWARDED_FOR")
        or request.META.get("REMOTE_ADDR")
        or ""
    ).split(",")[0].strip()
    # The scheduler polls every ten seconds.  Persisting a large tenant JSON
    # document for every heartbeat creates needless write amplification; only
    # persist it when the visible health value is due or the source IP changes.
    last_seen = parse_datetime(str(tenant.get("mikrotik_last_seen_at") or ""))
    if last_seen and timezone.is_naive(last_seen):
        last_seen = timezone.make_aware(last_seen, timezone.get_current_timezone())
    heartbeat_due = not last_seen or (timezone.now() - last_seen).total_seconds() >= max(
        10, settings.ROUTER_AGENT_HEARTBEAT_SECONDS
    )
    if heartbeat_due or client_ip != str(tenant.get("mikrotik_last_seen_ip") or ""):
        ref(f"tenants/{tenant_id}").update({
            "mikrotik_last_seen_at": iso_now(),
            "mikrotik_last_seen_ip": client_ip,
        })

    all_commands = tenant.get("pending_router_commands") or []
    now = timezone.now()
    commands = []
    for command in all_commands:
        if not _command_targets_router(command, agent_router_id, allow_legacy_primary=legacy_primary_claim):
            continue
        if command.get("status") == "pending":
            commands.append(command)
            continue
        # These agent commands are idempotent.  Retry a command that was
        # delivered but was never acknowledged: a RouterOS inventory fetch
        # (or a brief WAN interruption) must not leave a configured port
        # permanently labelled as "Pending confirmation" in the dashboard.
        if command.get("status") != "delivered" or command.get("type") not in {"sync_secrets", "sync_packages", "sync_voucher", "sync_hotspot_login", "configure_ports", "repair_captive_portal", "repair_hotspot_baseline", "pull_configuration", "pull_interfaces", "radsec_bootstrap", "local_auth_fallback"}:
            continue
        # A malformed legacy script can never reach its acknowledgement line.
        # Retrying it indefinitely blocks every fresh payment activation and
        # port assignment because RouterOS imports one fetched file at a time.
        # Keep a few retries for transient WAN failures, then quarantine it;
        # the dashboard can safely create a new, compact idempotent command.
        if int(command.get("delivery_attempts") or 0) >= 3:
            # Do not let a failed paid local-auth import block every later
            # port assignment. The delivery path rebuilds this command into
            # the compact account/MAC script before retrying it.
            if command.get("type") == "sync_secrets" and command.get("paid_access"):
                commands.append(command)
            continue
        try:
            delivered_at = datetime.fromisoformat(str(command.get("delivered_at") or "").replace("Z", "+00:00"))
            if timezone.is_naive(delivered_at):
                delivered_at = timezone.make_aware(delivered_at, timezone.get_current_timezone())
            if (now - delivered_at).total_seconds() >= 20:
                commands.append(command)
        except (TypeError, ValueError):
            commands.append(command)
    # Paid Hotspot access must not wait behind a package or customer sync. It
    # is safe and idempotent, and delivers the newly paid MAC binding first.
    commands.sort(key=lambda command: (
        0 if command.get("priority") == "paid_access" else
        1 if command.get("type") == "configure_ports" else
        2 if command.get("priority") == "captive_portal" else
        3
    ))
    # RouterOS parses the fetched response as a single .rsc file. One legacy
    # malformed command later in a large batch can reject the whole file,
    # including an earlier paid-access or compact port command. Deliver one
    # prioritized, idempotent command per poll so it can be acknowledged
    # independently; with the one-second agent interval this remains fast.
    commands = commands[:1]
    base_url = public_base_url(request).rstrip("/")
    if not commands:
        # A provisioning callback can report only the managed bridge.  The
        # dashboard must not wait for a browser refresh to request the actual
        # ether/Wi-Fi inventory, and this command is strictly read-only on the
        # router.  Cache the request briefly so an inventory fetch that fails
        # after its acknowledgement cannot be requeued on every two-second
        # agent poll.
        inventory_cache_key = f"router-interface-inventory:{tenant_id}"
        if not _snapshot_has_physical_interfaces(tenant.get("mikrotik_router_snapshot") or {}):
            try:
                if cache.add(inventory_cache_key, True, timeout=60):
                    _queue_router_inventory_pull(tenant_id, tenant)
                    return HttpResponse(
                        ':log info "Billing SaaS agent: physical interface inventory queued for next poll";\n',
                        content_type="text/plain",
                    )
            except Exception:
                logger.exception("Could not queue automatic interface inventory tenant=%s", tenant_id)
        try:
            if _queue_local_auth_fallback_for_tenant({"id": tenant_id, **tenant}):
                return HttpResponse(
                    ':log info "Billing SaaS agent: local RouterOS authentication queued for next poll";\n',
                    content_type="text/plain",
                )
        except Exception:
            logger.exception("Could not queue local authentication fallback tenant=%s", tenant_id)
        # A RADIUS-enabled router can establish its managed RadSec identity
        # without a dashboard request. Re-run only when the acknowledged
        # revision differs so an already-provisioned router receives endpoint
        # changes (for example a rotated Railway TCP proxy port) exactly once.
        if _remote_radius_auth_enabled(tenant) and (
            not tenant.get("radius_radsec_bootstrap_at")
            or tenant.get("radius_radsec_bootstrap_revision") != RADSEC_BOOTSTRAP_REVISION
        ):
            try:
                queued, _, status_code = _queue_radsec_bootstrap_for_tenant(
                    {"id": tenant_id, **tenant}, base_url
                )
                if queued and status_code < 400:
                    return HttpResponse(
                        ':log info "Billing SaaS agent: RadSec bootstrap queued for next poll";\n',
                        content_type="text/plain",
                    )
            except Exception:
                logger.exception("Could not queue automatic RadSec bootstrap tenant=%s", tenant_id)
        # Do not change a previously working port assignment from an idle
        # polling loop. Operators can explicitly enable this legacy recovery
        # only while diagnosing a port command that is genuinely stuck.
        if str(os.getenv("ROUTER_AGENT_AUTO_PORT_RECOVERY", "")).strip().lower() in {"1", "true", "yes", "on"}:
            try:
                if _recover_stale_agent_port_assignment(tenant_id):
                    return HttpResponse(':log info "Billing SaaS agent: compact port recovery queued for next poll";\n', content_type="text/plain")
            except Exception:
                logger.exception("Could not queue compact port recovery tenant=%s", tenant_id)
        try:
            if _queue_agent_hotspot_baseline_repair(tenant_id, tenant, base_url):
                return HttpResponse(
                    ':log info "Billing SaaS agent: compact Hotspot baseline repair queued for next poll";\n',
                    content_type="text/plain",
                )
        except Exception:
            logger.exception("Could not queue compact Hotspot baseline repair tenant=%s", tenant_id)
        # A full captive-portal repair downloads files and rewrites firewall
        # and walled-garden rules.  It is too large to run as an unattended
        # five-second agent command on small routers: a failed import can
        # temporarily remove the very rules that permit customers to reach
        # the portal.  Keep this opt-in until an operator explicitly asks for
        # a portal repair; normal agent polling must stay read-only when there
        # is no pending command.
        forced_portal_repair_tenants = {
            value.strip()
            for value in str(os.getenv("ROUTER_AGENT_FORCE_PORTAL_REPAIR_TENANTS", "")).split(",")
            if value.strip()
        }
        if (
            str(os.getenv("ROUTER_AGENT_AUTO_PORTAL_REPAIR", "")).strip().lower() in {"1", "true", "yes", "on"}
            or str(tenant_id) in forced_portal_repair_tenants
        ):
            try:
                if _queue_agent_captive_portal_repair(tenant_id, tenant, base_url):
                    return HttpResponse(':log info "Billing SaaS agent: captive portal repair queued for next poll";\n', content_type="text/plain")
            except Exception:
                logger.exception("Could not queue captive portal repair tenant=%s", tenant_id)
        # Keep an idle poll tiny.  Re-importing the full DNS/firewall repair
        # every two seconds can overlap the next paid-access command on small
        # routers, making a completed payment look delayed.  Captive setup is
        # delivered as its own acknowledged repair after a port assignment or
        # when an operator explicitly requests one above.
        watchdog_ensure_script = "" if connector_renewal_script else _router_connector_watchdog_ensure_script(
            f"{base_url.rstrip('/')}/api/router/agent/{token}/poll"
        )
        return HttpResponse(
            f'{connector_renewal_script}'
            f'{watchdog_ensure_script}'
            f':do {{ /system scheduler set [find name="billing-saas-agent"] interval={_agent_poll_interval()} }} on-error={{}}; '
            ':log info "Expressnet connector: no pending commands";\n',
            content_type="text/plain",
        )

    logger.info(
        "MikroTik agent poll tenant=%s delivering=%s command=%s type=%s",
        tenant_id,
        len(commands),
        commands[0].get("id") if commands else "",
        commands[0].get("type") if commands else "",
    )
    lines = ([connector_renewal_script] if connector_renewal_script else []) + [
        f':do {{ /system scheduler set [find name="billing-saas-agent"] interval={_agent_poll_interval()} }} on-error={{}};',
        ':log info "Expressnet connector: applying queued commands";',
    ]
    delivered_at = iso_now()
    delivered_ids = {command.get("id") for command in commands if command.get("id")}
    for command in commands:
        command_id = command.get("id") or secrets.token_hex(8)
        script = _rebuild_agent_sync_script(tenant_id, command).strip()
        if command.get("type") == "configure_ports":
            # The acknowledgement must follow a parser-safe bridge move.
            # The larger Hotspot/PPPoE baseline is queued separately after
            # this command is acknowledged; otherwise one unsupported router
            # setting aborts the .rsc import and leaves every port pending.
            script = _build_agent_port_move_script(
                command.get("interfaces") or ([command.get("interface")] if command.get("interface") else []),
                command.get("bridge"),
            )
        if not script:
            lines.append(f':log warning "Billing SaaS agent: command {command_id} had no script";')
            continue
        post_script = ""
        if command.get("type") == "sync_packages":
            snapshot_base = f"{base_url}/api/router/provision/{token}/snapshot"
            post_script = (
                f':foreach p in=[/ppp profile find] do={{ :do {{ /tool fetch keep-result=no url=("{snapshot_base}/pppoe-profile?name=" . [/ppp profile get $p name] . "&rate_limit=" . [/ppp profile get $p rate-limit]) }} on-error={{}} }}; '
                f':foreach p in=[/ip hotspot user profile find] do={{ :do {{ /tool fetch keep-result=no url=("{snapshot_base}/hotspot-profile?name=" . [/ip hotspot user profile get $p name] . "&rate_limit=" . [/ip hotspot user profile get $p rate-limit]) }} on-error={{}} }}; '
                f':local billingHsFileCount [:len [/file find name~"hotspot"]]; '
                f':do {{ /tool fetch keep-result=no url=("{snapshot_base}/hotspot-files-check?count=" . $billingHsFileCount) }} on-error={{}}; '
            )
        elif command.get("type") == "configure_ports":
            # Do not append snapshot collection or hotspot-file downloads to
            # a port assignment. They create deeply nested error handlers in
            # the one-line .rsc import and RouterOS 7.12 rejects the whole
            # command before the bridge operation can run. The command ACK is
            # the authoritative confirmation; normal polling/provisioning
            # continues to refresh inventory and captive files separately.
            post_script = ':log info "Billing SaaS agent: port assignment acknowledged";'
        elif command.get("type") == "pull_configuration":
            snapshot_base = f"{base_url}/api/router/provision/{token}/snapshot"
            post_script = _router_snapshot_fetch_script(snapshot_base) + (
                f':local billingHsFileCount [:len [/file find name~"hotspot"]]; '
                f':do {{ /tool fetch keep-result=no url=("{snapshot_base}/hotspot-files-check?count=" . $billingHsFileCount) }} on-error={{}}; '
            )
        elif command.get("type") == "pull_interfaces":
            snapshot_base = f"{base_url}/api/router/provision/{token}/snapshot"
            post_script = _router_interface_snapshot_fetch_script(snapshot_base)
        lines.append(f':log info "Billing SaaS agent: running command {command_id} ({command.get("type") or "router"})";')
        # Acknowledge the applied command before optional inventory reporting.
        # Snapshot calls make many HTTP requests and can fail independently;
        # they must never keep a successfully configured bridge port in the
        # dashboard's "Pending confirmation" state.
        # RouterOS imports one command line at a time. Wrapping arbitrary
        # customer scripts in another ``:do { ... } on-error`` block creates
        # nested braces which RouterOS 7 may reject before the command runs.
        # The small RadSec bootstrap is generated entirely by us and contains
        # no nested blocks, so wrap only that command: its error message is
        # then recorded on the router rather than being reduced to the agent's
        # generic "command import failed" warning.
        if command.get("type") == "radsec_bootstrap":
            lines.append(
                f':do {{ {script} }} on-error={{ :log error ("Billing SaaS RadSec command {command_id} failed: " . $message) }};'
            )
        else:
            lines.append(script)
        lines.append(
            f':do {{ /tool fetch check-certificate=yes keep-result=no url="{base_url}/api/router/agent/{token}/ack/{command_id}" }} '
            f'on-error={{ :log warning "Billing SaaS agent: command {command_id} acknowledgement failed" }};'
        )
        if post_script:
            lines.append(post_script)
    # Re-read under a row lock before writing delivery state. The agent can be
    # polling at the same moment the dashboard queues a port; writing the
    # stale all_commands list here was deleting that newly queued assignment.
    with transaction.atomic():
        locked_tenant = Tenant.objects.select_for_update().get(pk=tenant_id)
        locked_data = locked_tenant.as_dict(include_id=True)
        current_commands = list(locked_data.get("pending_router_commands") or [])
        assignments = dict(locked_data.get("router_port_assignments") or {})
        for command in current_commands:
            if command.get("id") not in delivered_ids or command.get("status") not in {"pending", "delivered"}:
                continue
            command["status"] = "delivered"
            # Persist the recovered target before asking the router to ACK.
            # Otherwise the follow-up acknowledgement would still reject an
            # untargeted legacy command from a non-primary connector.
            if not command.get("router_id") and legacy_primary_claim:
                command["router_id"] = agent_router_id
            command["delivered_at"] = delivered_at
            command["delivery_attempts"] = int(command.get("delivery_attempts") or 0) + 1
            command["ack_mode"] = "poll_delivery"
            interface_names = command.get("interfaces") or ([command.get("interface")] if command.get("interface") else [])
            for interface_name in interface_names:
                assignment = assignments.get(interface_name) or {}
                # A newer assignment for the same physical port wins. Do not
                # overwrite it with delivery data from an older command.
                if assignment.get("command_id") not in {None, "", command.get("id")}:
                    continue
                port_assignment = (command.get("port_assignments") or {}).get(interface_name) or {}
                assignment.update({
                    "service_type": port_assignment.get("service_type") or command.get("service_type") or assignment.get("service_type"),
                    "profile": port_assignment.get("profile") or command.get("profile") or assignment.get("profile"),
                    "portal_url": command.get("portal_url") or assignment.get("portal_url"),
                    "bridge": command.get("bridge") or assignment.get("bridge"),
                    "status": "delivered",
                    "updated_at": delivered_at,
                    "command_id": command.get("id"),
                })
                assignments[interface_name] = assignment
        locked_tenant.apply_data({
            "pending_router_commands": current_commands,
            "router_port_assignments": assignments,
            "mikrotik_last_command_delivered_at": delivered_at,
        })
        locked_tenant.save()
    if delivered_ids:
        publish_realtime_event(
            tenant_id,
            "router.command.delivered",
            {
                "command_ids": sorted(delivered_ids),
                "status": "delivered",
            },
        )
    return HttpResponse("\n".join(lines) + "\n", content_type="text/plain")

@csrf_exempt
@api_view(["GET"])
def router_agent_ack(request, token, command_id):
    try:
        payload = jwt.decode(token, _get_jwt_secret("JWT_SECRET"), algorithms=["HS256"])
    except Exception:
        return ok({"message": "Invalid or expired agent token"}, 401)
    if payload.get("purpose") != "mikrotik_agent":
        return ok({"message": "Invalid agent token"}, 401)

    tenant_id = str(payload.get("tenant_id") or "")
    agent_router_id = str(payload.get("router_id") or "primary").strip() or "primary"
    tenant = ref(f"tenants/{tenant_id}").get()
    if not tenant:
        return ok({"message": "Tenant not found"}, 404)
    legacy_primary_claim = _single_router_agent_can_claim_legacy_commands(tenant, agent_router_id)

    updated = False
    applied_command = None
    with transaction.atomic():
        locked_tenant = Tenant.objects.select_for_update().get(pk=tenant_id)
        locked_data = locked_tenant.as_dict(include_id=True)
        commands = list(locked_data.get("pending_router_commands") or [])
        for command in commands:
            if (
                command.get("id") == command_id
                and command.get("status") in {"pending", "delivered"}
                and _command_targets_router(command, agent_router_id, allow_legacy_primary=legacy_primary_claim)
            ):
                command["status"] = "applied"
                command["applied_at"] = iso_now()
                updated = True
                applied_command = command
                break
        if updated:
            assignments = dict(locked_data.get("router_port_assignments") or {})
            interface_names = (applied_command or {}).get("interfaces") or ([(applied_command or {}).get("interface")] if (applied_command or {}).get("interface") else [])
            for interface_name in interface_names:
                assignment = assignments.get(interface_name)
                if assignment and assignment.get("command_id") == command_id and assignment.get("status") in {"queued", "delivered"}:
                    assignment["status"] = "applied"
                    assignment["updated_at"] = iso_now()
                    assignments[interface_name] = assignment
            tenant_updates = {
                "pending_router_commands": commands,
                "router_port_assignments": assignments,
                "mikrotik_last_seen_at": iso_now(),
            }
            if (applied_command or {}).get("type") == "radsec_bootstrap":
                tenant_updates["radius_radsec_bootstrap_at"] = iso_now()
                tenant_updates["radius_radsec_bootstrap_revision"] = (
                    (applied_command or {}).get("radsec_bootstrap_revision")
                    or RADSEC_BOOTSTRAP_REVISION
                )
            if (applied_command or {}).get("type") == "repair_hotspot_baseline":
                tenant_updates["mikrotik_hotspot_baseline_revision"] = (
                    (applied_command or {}).get("hotspot_baseline_revision")
                    or HOTSPOT_AGENT_BASELINE_REVISION
                )
            locked_tenant.apply_data(tenant_updates)
            locked_tenant.save()

    if updated:
        logger.info("MikroTik agent acknowledged command tenant=%s command=%s type=%s", tenant_id, command_id, (applied_command or {}).get("type"))
        publish_realtime_event(
            tenant_id,
            "router.command.applied",
            {
                "command_id": command_id,
                "command_type": (applied_command or {}).get("type") or "router",
                "status": "applied",
            },
        )
        if (applied_command or {}).get("type") == "sync_packages":
            for package_id_value in ((applied_command or {}).get("package_ids") or []):
                ref(f"tenants/{tenant_id}/packages/{package_id_value}").update({
                    "ppp_profile_status": "synced",
                    "ppp_profile_synced_at": iso_now(),
                    "ppp_profile_error": None,
                })
        if (applied_command or {}).get("type") == "sync_secrets":
            customer_ids = [str(value) for value in ((applied_command or {}).get("customer_ids") or [])]
            payment_ids = [str(value) for value in ((applied_command or {}).get("payment_ids") or [])]
            for customer_id_value in customer_ids:
                ref(f"tenants/{tenant_id}/customers/{customer_id_value}").update({
                    "provisioning_status": "provisioned",
                    "provisioning_message": "Customer access synced on MikroTik",
                    "provisioned_at": iso_now(),
                })
            for payment_id_value in payment_ids:
                ref(f"tenants/{tenant_id}/payments/{payment_id_value}").update({
                    "access_status": "active",
                    "access_error": None,
                    "access_active_at": iso_now(),
                    "router_command_acked_at": iso_now(),
                })
                publish_realtime_event(
                    tenant_id,
                    "payment.updated",
                    {
                        "payment_id": payment_id_value,
                        "status": "success",
                        "access_status": "active",
                    },
                    payment_id=payment_id_value,
                )
            if payment_ids:
                Payment.objects.filter(tenant_id=tenant_id, pk__in=payment_ids).update(access_status="active")
        if (applied_command or {}).get("type") == "sync_voucher":
            voucher_id = str((applied_command or {}).get("voucher_id") or "")
            if voucher_id:
                voucher_update = {"router_status": "provisioned", "router_error": "", "router_synced_at": iso_now()}
                ref(f"tenants/{tenant_id}/vouchers/{voucher_id}").update(voucher_update)
                Voucher.objects.filter(tenant_id=tenant_id, pk=voucher_id).update(router_status="provisioned", router_error="")
        if (applied_command or {}).get("type") == "configure_ports":
            # A compact bridge move is acknowledged first so an interrupted
            # RouterOS import never leaves a port indefinitely pending. Once
            # that move succeeds, repair the Hotspot/walled-garden baseline
            # against the *new* bridge membership. Running this before the
            # acknowledgement left newly assigned ports with DHCP but no
            # reliable pre-login route to the captive portal.
            try:
                updated_tenant = ref(f"tenants/{tenant_id}").get() or {}
                if _queue_agent_captive_portal_repair(
                    tenant_id,
                    updated_tenant,
                    public_base_url(request),
                ):
                    logger.info(
                        "Queued captive portal repair after port assignment tenant=%s command=%s",
                        tenant_id,
                        command_id,
                    )
            except Exception:
                logger.exception(
                    "Could not queue captive portal repair after port assignment tenant=%s command=%s",
                    tenant_id,
                    command_id,
                )
        if (applied_command or {}).get("type") == "suspend_router":
            ref(f"tenants/{tenant_id}").update({"mikrotik_router_suspended": True})
            _update_linked_router(tenant_id, {**tenant, "mikrotik_router_suspended": True, "mikrotik_last_seen_at": iso_now()}, status="suspended")
        elif (applied_command or {}).get("type") == "radsec_bootstrap":
            _update_linked_router(tenant_id, {**tenant, "mikrotik_last_seen_at": iso_now()}, status="online")
        elif applied_command:
            _update_linked_router(tenant_id, {**tenant, "mikrotik_last_seen_at": iso_now()}, status="online")

    return ok({"success": True, "acknowledged": updated})

@csrf_exempt
@api_view(["GET"])
def router_provision_complete(request, token):
    try:
        payload = jwt.decode(token, _get_jwt_secret("JWT_SECRET"), algorithms=["HS256"])
    except Exception:
        return ok({"message": "Invalid or expired provisioning token"}, 401)
    if payload.get("purpose") not in {"mikrotik_provision", "mikrotik_agent"}:
        return ok({"message": "Invalid provisioning token"}, 401)
    tenant_id = str(payload.get("tenant_id") or "")
    router_id = str(payload.get("router_id") or "primary").strip() or "primary"
    fresh_router = bool(payload.get("fresh_router"))
    migration_mode = payload.get("migration_mode") or str(request.GET.get("mode") or "").lower() == "migration"
    provisioned_router_name = str(payload.get("router_name") or "").strip()[:120]
    client_ip = (
        request.META.get("HTTP_NGROK_AGENT_IPS")
        or request.META.get("HTTP_X_FORWARDED_FOR")
        or request.META.get("REMOTE_ADDR")
        or ""
    ).split(",")[0].strip()
    if migration_mode:
        tenant_data = ref(f"tenants/{tenant_id}").get() or {}
        try:
            migration_import = _import_mikrotik_migration_customers(
                tenant_id,
                tenant_data.get("mikrotik_migration_export") or (tenant_data.get("mikrotik_router_snapshot") or {}).get("migration_export") or {},
            )
            import_status = "imported"
        except Exception:
            logger.exception("MikroTik migration customer import failed tenant=%s", tenant_id)
            migration_import = {"created": 0, "updated": 0, "skipped": 0, "conflicts": 0, "error": "Customer credential import failed"}
            import_status = "import_failed"
        updates = {
            "mikrotik_migration_status": import_status,
            "mikrotik_migration_completed_at": iso_now(),
            "mikrotik_migration_import_summary": migration_import,
            "mikrotik_last_seen_at": iso_now(),
            "mikrotik_last_seen_ip": client_ip,
            "mikrotik_detected_identity": str(request.GET.get("identity") or "").strip(),
            "mikrotik_detected_version": str(request.GET.get("version") or "").strip(),
            "mikrotik_detected_board": str(request.GET.get("board") or "").strip(),
        }
        if provisioned_router_name:
            updates["mikrotik_name"] = provisioned_router_name
            updates["router_name"] = provisioned_router_name
        ref(f"tenants/{tenant_id}").update(updates)
        tenant_data = ref(f"tenants/{tenant_id}").get() or {}
        _update_linked_router(tenant_id, {**tenant_data, **updates}, allow_new=fresh_router, router_id=router_id, status="migration_exported")
        return ok({"success": True, "message": "MikroTik migration export callback received"})
    updates = {
        "mikrotik_provisioning_status": "completed",
        "mikrotik_provisioned_at": iso_now(),
        "mikrotik_last_seen_at": iso_now(),
        "mikrotik_last_seen_ip": client_ip,
        "mikrotik_detected_identity": str(request.GET.get("identity") or "").strip(),
        "mikrotik_detected_version": str(request.GET.get("version") or "").strip(),
        "mikrotik_detected_board": str(request.GET.get("board") or "").strip(),
        "mikrotik_vpn_status": "configured" if str(request.GET.get("vpn") or "").lower() in {"1", "true", "yes"} else "agent_mode",
        "mikrotik_vpn_peer_status": "configured" if str(request.GET.get("vpn_peer") or "").lower() in {"1", "true", "yes"} else "agent_mode",
        "mikrotik_hotspot_status": "configured" if str(request.GET.get("hotspot") or "").lower() in {"1", "true", "yes"} else "callback_received",
        "radius_enabled": str(request.GET.get("radius") or "").lower() in {"1", "true", "yes"},
        "radius_nas_configured": str(request.GET.get("radius") or "").lower() in {"1", "true", "yes"},
    }
    if provisioned_router_name:
        updates["mikrotik_name"] = provisioned_router_name
        updates["router_name"] = provisioned_router_name
    wg_public_key = str(request.GET.get("wg_public_key") or "").strip().replace(" ", "+")
    wg_tunnel_ip = str(request.GET.get("wg_tunnel_ip") or "").strip()
    router_host = _router_api_public_host(request.GET.get("router_host"))
    bridge = str(request.GET.get("bridge") or "").strip()
    behind_nat = str(request.GET.get("behind_nat") or "").strip().lower() in {"1", "true", "yes"}
    # Bind a bootstrap attempt to a public host before CSR signing. A new
    # per-attempt nonce prevents routers belonging to the same tenant from
    # racing through shared tenant-level host settings. Cache failure leaves
    # enrollment unavailable rather than issuing a certificate for stale data.
    if payload.get("bootstrap_only") and payload.get("enrollment_id") and not behind_nat:
        peer = _router_enrollment_peer(request)
        verified_host = _router_enrollment_public_host(router_host, peer)
        if verified_host:
            try:
                cache.add(_router_enrollment_cache_key(payload), {
                    "tenant_id": tenant_id,
                    "router_id": router_id,
                    "host": verified_host,
                    "peer": peer,
                }, timeout=7200)
            except Exception:
                logger.exception("Could not bind router certificate enrollment")
    if wg_public_key:
        updates["wg_public_key"] = wg_public_key
        updates["mikrotik_wg_public_key"] = wg_public_key
    # A tunnel address is authoritative only when this signed bootstrap run
    # actually configured a usable WireGuard peer. Direct API deployments
    # deliberately report an empty tunnel address so the public Cloud DDNS/IP
    # becomes both the stored endpoint and the API-SSL certificate SAN.
    vpn_peer_active = str(request.GET.get("vpn_peer") or "").lower() in {"1", "true", "yes"}
    if wg_tunnel_ip and vpn_peer_active:
        updates["mikrotik_host"] = wg_tunnel_ip
        updates["mikrotik_vpn_tunnel_ip"] = wg_tunnel_ip
        updates["mikrotik_transport"] = "wireguard_api_ssl"
    elif behind_nat:
        # The router still reports its Cloud DDNS address for diagnostics, but
        # a private WAN cannot accept an inbound connection from Railway.
        # Its signed, certificate-checked HTTPS connector is the realtime
        # management transport instead.
        updates["mikrotik_transport"] = "outbound_https_connector"
        updates["mikrotik_direct_api_error"] = "Router is behind upstream NAT; using the secure outbound connector."
    elif router_host:
        # Cloud DDNS is collected by the provisioning script. It is the
        # endpoint used for direct, certificate-verified API-SSL when there
        # is no WireGuard route.
        updates["mikrotik_host"] = router_host
        updates["mikrotik_public_host"] = router_host
        updates["mikrotik_port"] = 8729
        updates["mikrotik_use_ssl"] = True
        updates["mikrotik_ssl_verify"] = True
        updates["mikrotik_transport"] = "direct_api_ssl"
    if bridge:
        updates["mikrotik_bridge_name"] = bridge
    ref(f"tenants/{tenant_id}").update(updates)
    for package in list_children(f"tenants/{tenant_id}/packages"):
        if package.get("id"):
            ref(f"tenants/{tenant_id}/packages/{package['id']}").update({
                "ppp_profile_status": "synced",
                "ppp_profile_synced_at": iso_now(),
                "ppp_profile_error": None,
            })
    for customer in list_children(f"tenants/{tenant_id}/customers"):
        service_type = str(customer.get("service_type") or "hotspot").lower()
        customer_router_id = str(customer.get("mikrotik_router_id") or "primary").strip() or "primary"
        if customer.get("id") and customer_router_id == router_id and service_type in {"pppoe", "hotspot", "static"}:
            ref(f"tenants/{tenant_id}/customers/{customer['id']}").update({
                "provisioning_status": "provisioned",
                "provisioning_message": "Customer access synced during MikroTik provisioning",
                "provisioned_at": iso_now(),
            })
    tenant_data = ref(f"tenants/{tenant_id}").get() or {}
    _update_linked_router(tenant_id, {**tenant_data, **updates}, allow_new=fresh_router, router_id=router_id, status="online")

    # The initial provisioning script avoids a full inventory pull while it is
    # changing routes and interfaces. After the completion callback succeeds,
    # ask the installed agent to report the settled router configuration on its
    # next poll. This keeps setup reliable and still records the final state.
    existing_commands = tenant_data.get("pending_router_commands") or []
    inventory_pending = any(
        command.get("type") in {"pull_configuration", "pull_interfaces"}
        and command.get("status") in {"pending", "delivered"}
        and _command_targets_router(command, router_id)
        for command in existing_commands
    )
    if not inventory_pending:
        _queue_router_command_for_tenant(tenant_id, {
            "type": "pull_interfaces",
            "router_id": router_id,
            "priority": "inventory",
            "dedupe_key": "router-interface-inventory",
            "script": ':log info "Billing SaaS agent: pulling router interfaces after provisioning";',
        }, tenant_data)

    # Register the NAS only after the router has applied the same shared secret
    # that was embedded in its provisioning script. For WireGuard this is the
    # tunnel address; for an explicitly configured public RADIUS server it is
    # the public router address observed by this callback.
    try:
        tenant_obj = Tenant.objects.filter(pk=tenant_id).first()
        current_tenant = ref(f"tenants/{tenant_id}").get() or {}
        current_wg = _wireguard_server_config(current_tenant, public_base_url(request))
        current_radius = _radius_server_config(current_tenant, current_wg, public_base_url(request))
        nas_ip = wg_tunnel_ip if current_radius.get("mode") == "wireguard" else client_ip
        try:
            nas_ip = str(ipaddress.ip_address(str(nas_ip or "").strip()))
        except ValueError:
            nas_ip = ""
        if tenant_obj and current_radius.get("ready") and updates.get("radius_enabled"):
            pending_secret = (tenant_obj.extra or {}).get("radius_shared_secret_pending")
            if pending_secret:
                from billing_api.models import RadiusNasClient
                if current_radius.get("transport") == "radsec":
                    # The native listener forwards the certificate CN as NAS-Identifier,
                    # so do not rely on an unstable callback/WAN IP for RadSec.
                    nas_client = _ensure_radsec_nas_client(tenant_obj, payload, pending_secret)
                    nas_ip = nas_client.nas_ip
                elif nas_ip:
                    RadiusNasClient.objects.update_or_create(
                        tenant=tenant_obj,
                        nas_ip=nas_ip,
                        defaults={
                            "shared_secret": pending_secret,
                            "identifier": str(request.GET.get("identity") or "").strip(),
                        },
                    )
                else:
                    raise ValueError("router callback did not include a usable NAS IP address")
                updates["radius_nas_configured"] = True
                ref(f"tenants/{tenant_id}").update({
                    "radius_nas_configured": True,
                    "radius_nas_ip": nas_ip,
                })
    except Exception:
        logger.exception("MikroTik provisioning tenant=%s: failed to finalize RADIUS NAS client", tenant_id)
        ref(f"tenants/{tenant_id}").update({"radius_nas_configured": False})

    return ok({"success": True, "message": "MikroTik provisioning callback received"})


@csrf_exempt
@api_view(["GET", "POST"])
def router_provision_snapshot(request, token, section):
    try:
        payload = jwt.decode(token, _get_jwt_secret("JWT_SECRET"), algorithms=["HS256"])
    except Exception:
        return ok({"message": "Invalid or expired provisioning token"}, 401)
    if payload.get("purpose") not in {"mikrotik_provision", "mikrotik_agent"}:
        return ok({"message": "Invalid provisioning token"}, 401)

    tenant_id = str(payload.get("tenant_id") or "")
    try:
        tenant = Tenant.objects.filter(pk=tenant_id).first()
    except OperationalError:
        close_old_connections()
        tenant = Tenant.objects.filter(pk=tenant_id).first()
    if not tenant:
        return ok({"message": "Tenant not found"}, 404)

    snapshot = dict((tenant.extra or {}).get("mikrotik_router_snapshot") or _empty_router_snapshot())
    snapshot.setdefault("device", {})
    snapshot.setdefault("interfaces", [])
    snapshot.setdefault("bridge_ports", [])
    snapshot.setdefault("addresses", [])
    snapshot.setdefault("dhcp_servers", [])
    snapshot.setdefault("pools", [])
    snapshot.setdefault("pppoe_servers", [])
    snapshot.setdefault("hotspot_servers", [])
    snapshot.setdefault("profiles", {})
    snapshot["profiles"].setdefault("pppoe", [])
    snapshot["profiles"].setdefault("hotspot", [])
    snapshot.setdefault("migration_export", {})
    migration_export = snapshot["migration_export"]
    migration_export.setdefault("pppoe_profiles", [])
    migration_export.setdefault("hotspot_profiles", [])
    migration_export.setdefault("ppp_secrets", [])
    migration_export.setdefault("hotspot_users", [])
    migration_export.setdefault("simple_queues", [])
    migration_export.setdefault("ppp_active_sessions", [])
    migration_export.setdefault("hotspot_active_sessions", [])
    migration_export.setdefault("hotspot_hosts", [])

    if section == "marker":
        snapshot["marker"] = {"received_at": iso_now()}
    elif section == "device":
        snapshot["device"] = _snapshot_item(request, ["board_name", "version", "uptime", "cpu_load", "free_memory", "total_memory", "architecture"])
    elif section == "interface":
        item = _snapshot_item(request, ["name", "type", "mac_address"])
        item["running"] = _snapshot_bool(request, "running")
        item["disabled"] = _snapshot_bool(request, "disabled")
        snapshot["interfaces"] = _append_unique(snapshot["interfaces"], item)
    elif section == "bridge-port":
        item = _snapshot_item(request, ["name", "interface", "bridge"])
        item["disabled"] = _snapshot_bool(request, "disabled")
        snapshot["bridge_ports"] = _append_unique(snapshot["bridge_ports"], item)
    elif section == "address":
        item = _snapshot_item(request, ["name", "address", "interface"])
        item["disabled"] = _snapshot_bool(request, "disabled")
        snapshot["addresses"] = _append_unique(snapshot["addresses"], item)
    elif section == "pool":
        item = _snapshot_item(request, ["name", "ranges"])
        snapshot["pools"] = _append_unique(snapshot["pools"], item)
    elif section == "dhcp-server":
        item = _snapshot_item(request, ["name", "interface", "address_pool"])
        item["disabled"] = _snapshot_bool(request, "disabled")
        snapshot["dhcp_servers"] = _append_unique(snapshot["dhcp_servers"], item)
    elif section == "pppoe-profile":
        item = _snapshot_item(request, ["name", "rate_limit"])
        snapshot["profiles"]["pppoe"] = _append_unique(snapshot["profiles"]["pppoe"], item)
    elif section == "hotspot-profile":
        item = _snapshot_item(request, ["name", "rate_limit"])
        snapshot["profiles"]["hotspot"] = _append_unique(snapshot["profiles"]["hotspot"], item)
    elif section == "migration-pppoe-profile":
        item = _snapshot_item(request, ["name", "rate_limit", "local_address", "remote_address"])
        migration_export["pppoe_profiles"] = _append_unique(migration_export["pppoe_profiles"], item)
        migration_export["exported_at"] = iso_now()
        snapshot["profiles"]["pppoe"] = _append_unique(snapshot["profiles"]["pppoe"], item)
    elif section == "migration-hotspot-profile":
        item = _snapshot_item(request, ["name", "rate_limit", "shared_users", "session_timeout"])
        migration_export["hotspot_profiles"] = _append_unique(migration_export["hotspot_profiles"], item)
        migration_export["exported_at"] = iso_now()
        snapshot["profiles"]["hotspot"] = _append_unique(snapshot["profiles"]["hotspot"], item)
    elif section == "ppp-secret":
        item = _snapshot_item(request, ["name", "password", "profile", "service", "comment"])
        item["disabled"] = _snapshot_bool(request, "disabled")
        migration_export["ppp_secrets"] = _append_unique(migration_export["ppp_secrets"], item)
        migration_export["exported_at"] = iso_now()
    elif section == "hotspot-user":
        item = _snapshot_item(request, ["name", "password", "profile", "limit_uptime", "uptime", "bytes_in", "bytes_out"])
        item["disabled"] = _snapshot_bool(request, "disabled")
        migration_export["hotspot_users"] = _append_unique(migration_export["hotspot_users"], item)
        migration_export["exported_at"] = iso_now()
    elif section == "simple-queue":
        item = _snapshot_item(request, ["name", "target", "max_limit", "comment"])
        item["disabled"] = _snapshot_bool(request, "disabled")
        migration_export["simple_queues"] = _append_unique(migration_export["simple_queues"], item)
        migration_export["exported_at"] = iso_now()
    elif section == "ppp-active":
        item = _snapshot_item(request, ["name", "address", "caller_id", "uptime", "service"])
        migration_export["ppp_active_sessions"] = _append_unique(migration_export["ppp_active_sessions"], item, key="name")
        migration_export["exported_at"] = iso_now()
    elif section == "hotspot-active":
        item = _snapshot_item(request, ["user", "address", "mac_address", "uptime", "bytes_in", "bytes_out"])
        item["name"] = item.get("user") or item.get("mac_address") or item.get("address")
        migration_export["hotspot_active_sessions"] = _append_unique(migration_export["hotspot_active_sessions"], item)
        migration_export["exported_at"] = iso_now()
    elif section == "hotspot-host":
        item = _snapshot_item(request, ["address", "mac_address", "to_address"])
        item["authorized"] = _router_bool(request.GET.get("authorized"))
        item["name"] = item.get("mac_address") or item.get("address")
        migration_export["hotspot_hosts"] = _append_unique(migration_export["hotspot_hosts"], item)
        migration_export["exported_at"] = iso_now()
    elif section == "pppoe-server":
        item = _snapshot_item(request, ["name", "interface", "default_profile"])
        item["disabled"] = _router_bool(request.GET.get("disabled"))
        snapshot["pppoe_servers"] = _append_unique(snapshot["pppoe_servers"], item)
    elif section == "hotspot-server":
        item = _snapshot_item(request, ["name", "interface", "profile", "address_pool"])
        item["disabled"] = _router_bool(request.GET.get("disabled"))
        snapshot["hotspot_servers"] = _append_unique(snapshot["hotspot_servers"], item)
    elif section == "hotspot-files-check":
        file_count = request.GET.get("count", "0")
        snapshot["hotspot_file_count"] = int(file_count) if file_count.isdigit() else 0
        ref(f"tenants/{tenant_id}").update({"mikrotik_router_snapshot": snapshot, "mikrotik_snapshot_updated_at": iso_now()})
        return HttpResponse("OK", content_type="text/plain")
    else:
        return ok({"message": "Unknown snapshot section"}, 404)

    snapshot_updates = {
        "mikrotik_router_snapshot": snapshot,
        "mikrotik_snapshot_updated_at": iso_now(),
    }
    # RouterOS can complete the bridge change but lose the separate command
    # acknowledgement request.  The bridge-port inventory is authoritative,
    # so reconcile a matching queued/delivered assignment here instead of
    # leaving the tenant permanently on "Pending confirmation".
    if section == "bridge-port" and not item.get("disabled"):
        assignments = dict((tenant.extra or {}).get("router_port_assignments") or {})
        interface_name = str(item.get("interface") or "")
        assignment = assignments.get(interface_name)
        if assignment and str(assignment.get("bridge") or "") == str(item.get("bridge") or ""):
            assignment.update({"status": "applied", "updated_at": iso_now()})
            assignments[interface_name] = assignment
            snapshot_updates["router_port_assignments"] = assignments
            publish_realtime_event(
                tenant_id,
                "router.command.applied",
                {
                    "command_id": assignment.get("command_id") or "",
                    "command_type": "configure_ports",
                    "interface": interface_name,
                    "status": "applied",
                },
            )
    migration_sections = {
        "migration-pppoe-profile",
        "migration-hotspot-profile",
        "ppp-secret",
        "hotspot-user",
        "simple-queue",
        "ppp-active",
        "hotspot-active",
        "hotspot-host",
    }
    if section in migration_sections:
        snapshot_updates.update({
            "mikrotik_migration_export": migration_export,
            "mikrotik_migration_updated_at": iso_now(),
            "mikrotik_migration_status": "exporting",
        })
    ref(f"tenants/{tenant_id}").update(snapshot_updates)
    return ok({"success": True})


@csrf_exempt
@api_view(["POST"])
@tenant_required
def package_sync(request, package_id=None):
    if not has_mikrotik_credentials(request.tenant) and not _router_is_agent_linked(request.tenant):
        return ok({"message": "Run the MikroTik provisioning command before syncing package profiles"}, 400)
    tenant_id = request.tenant["id"]
    packages_to_sync = list_children(f"tenants/{tenant_id}/packages") if package_id is None else [{"id": package_id, **(ref(f"tenants/{tenant_id}/packages/{package_id}").get() or {})}]
    if package_id and not packages_to_sync[0].get("name"):
        return ok({"message": "Package not found"}, 404)
    should_queue = _router_is_agent_linked(request.tenant)
    if should_queue:
        script = "".join(_package_profile_script(pkg) for pkg in packages_to_sync)
        if any(package_service_type(pkg) == "hotspot" for pkg in packages_to_sync):
            script = _hotspot_captive_file_script({"id": tenant_id, **request.tenant}, public_base_url(request).rstrip("/")) + script
        if not script:
            return ok({"message": "No valid package profiles to sync"}, 400)
        package_ids = [pkg.get("id") for pkg in packages_to_sync if pkg.get("id")]
        sync_key = "package-sync:" + ",".join(sorted(str(value) for value in package_ids))
        response = _queue_router_command(request, {
            "type": "sync_packages",
            "script": script,
            "package_ids": package_ids,
            "dedupe_key": sync_key,
        })
        status_updates = {
            "ppp_profile_status": "queued",
            "ppp_profile_synced_at": "",
            "ppp_profile_error": None,
            "ppp_profile_queued_at": iso_now(),
        }
        for pkg in packages_to_sync:
            if pkg.get("id"):
                ref(f"tenants/{tenant_id}/packages/{pkg['id']}").update(status_updates)
        updated_packages = [
            {"id": pkg["id"], **(ref(f"tenants/{tenant_id}/packages/{pkg['id']}").get() or {})}
            for pkg in packages_to_sync
            if pkg.get("id")
        ]
        payload = getattr(response, "data", {}) or {}
        payload.update({
            "message": "Package profile sync queued and will be applied on next router poll (usually within 30s).",
            "queued": True,
            "count": len(packages_to_sync),
            "packages": updated_packages,
        })
        return ok(payload)
    results = []
    for pkg in packages_to_sync:
        try:
            if package_service_type(pkg) == "hotspot":
                ensure_hotspot_captive_portal({"id": tenant_id, **request.tenant}, public_base_url(request).rstrip("/"))
            sync_package_profile(request.tenant, pkg)
            ref(f"tenants/{tenant_id}/packages/{pkg['id']}").update({"ppp_profile_status": "synced", "ppp_profile_synced_at": iso_now(), "ppp_profile_error": None})
            results.append({"id": pkg["id"], "name": pkg["name"], "success": True})
        except Exception as exc:
            if request.tenant.get("mikrotik_last_seen_at"):
                script = _package_sync_script_for_request(request, pkg)
                if script:
                    _queue_router_command(request, {"type": "sync_packages", "script": script, "package_ids": [pkg["id"]]})
                    ref(f"tenants/{tenant_id}/packages/{pkg['id']}").update({"ppp_profile_status": "queued", "ppp_profile_error": None, "ppp_profile_queued_at": iso_now()})
                    results.append({"id": pkg["id"], "name": pkg.get("name"), "success": True, "queued": True})
                    continue
            ref(f"tenants/{tenant_id}/packages/{pkg['id']}").update({"ppp_profile_status": "failed", "ppp_profile_error": str(exc), "ppp_profile_failed_at": iso_now()})
            results.append({"id": pkg["id"], "name": pkg.get("name"), "success": False, "message": str(exc)})
    if package_id:
        result = results[0] if results else {}
        updated_package = {"id": package_id, **(ref(f"tenants/{tenant_id}/packages/{package_id}").get() or {})}
        return ok({"success": bool(result.get("success")), "queued": bool(result.get("queued")), "message": "Package profile sync queued" if result.get("queued") else "MikroTik package profile synced" if result.get("success") else result.get("message", "Package profile sync failed"), "package": updated_package}, 200 if result.get("success") else 400)
    synced = len([r for r in results if r["success"]])
    failed = len(results) - synced
    updated_packages = [
        {"id": pkg["id"], **(ref(f"tenants/{tenant_id}/packages/{pkg['id']}").get() or {})}
        for pkg in packages_to_sync
        if pkg.get("id")
    ]
    return ok({"success": failed == 0, "message": "All package profiles synced" if failed == 0 else f"{synced} package profiles synced, {failed} failed", "synced": synced, "failed": failed, "results": results, "packages": updated_packages})




@csrf_exempt
@api_view(["GET", "PATCH"])
@tenant_required
def settings_mikrotik(request):
    if method(request, "GET"):
        # Preserve generated per-router IDs so the UI can target the same
        # connector during reprovisioning instead of silently falling back to
        # the legacy ``primary`` scope.
        linked_routers = _normalize_linked_routers(request.tenant, allow_multiple=True)
        if linked_routers != (request.tenant.get("linked_routers") or {}):
            ref(f"tenants/{request.tenant['id']}").update({"linked_routers": linked_routers})
        return ok({
            "mikrotik_name": request.tenant.get("mikrotik_name", "") or request.tenant.get("router_name", ""),
            "router_name": request.tenant.get("mikrotik_name", "") or request.tenant.get("router_name", ""),
            "mikrotik_host": request.tenant.get("mikrotik_host", ""),
            "mikrotik_user": request.tenant.get("mikrotik_user", ""),
            "mikrotik_port": int(request.tenant.get("mikrotik_port") or 8729),
            "has_mikrotik_password": bool(request.tenant.get("mikrotik_pass")),
            "mikrotik_provisioning_status": request.tenant.get("mikrotik_provisioning_status", ""),
            "mikrotik_provisioned_at": request.tenant.get("mikrotik_provisioned_at", ""),
            "mikrotik_last_seen_at": request.tenant.get("mikrotik_last_seen_at", ""),
            "mikrotik_last_seen_ip": request.tenant.get("mikrotik_last_seen_ip", ""),
            "mikrotik_detected_identity": request.tenant.get("mikrotik_detected_identity", ""),
            "mikrotik_detected_version": request.tenant.get("mikrotik_detected_version", ""),
            "mikrotik_detected_board": request.tenant.get("mikrotik_detected_board", ""),
            "linked_routers": linked_routers,
            "router_port_assignments": request.tenant.get("router_port_assignments") or {},
            "mikrotik_migration_status": request.tenant.get("mikrotik_migration_status", ""),
            "mikrotik_migration_import_summary": request.tenant.get("mikrotik_migration_import_summary") or {},
        })
    data = body(request)
    updates = {}
    for field in ["mikrotik_host", "mikrotik_user", "mikrotik_pass", "mikrotik_name"]:
        if field in data and (field != "mikrotik_pass" or str(data[field]).strip()):
            updates[field] = str(data[field]).strip() if field != "mikrotik_pass" else str(data[field])
    if "mikrotik_port" in data:
        updates["mikrotik_port"] = int(data.get("mikrotik_port") or 8729)
    if any(field in updates for field in {"mikrotik_host", "mikrotik_user", "mikrotik_pass", "mikrotik_port"}):
        updates["mikrotik_use_ssl"] = True
        updates["mikrotik_ssl_verify"] = True
    if "mikrotik_port" in updates and not 1 <= updates["mikrotik_port"] <= 65535:
        return ok({"message": "MikroTik port must be between 1 and 65535"}, 400)
    updates["mikrotik_updated_at"] = iso_now()
    ref(f"tenants/{request.tenant['id']}").update(updates)
    merged = {**request.tenant, **updates}
    return ok({"success": True, "message": "MikroTik API-SSL configuration saved", "config": {"mikrotik_name": merged.get("mikrotik_name", "") or merged.get("router_name", ""), "mikrotik_host": merged.get("mikrotik_host", ""), "mikrotik_user": merged.get("mikrotik_user", ""), "mikrotik_port": int(merged.get("mikrotik_port") or 8729), "has_mikrotik_password": bool(merged.get("mikrotik_pass")), "tls_required": True}})


@csrf_exempt
@api_view(["POST"])
@tenant_required
def settings_mikrotik_test(request):
    candidate = {**request.tenant, **body(request)}
    if not candidate.get("mikrotik_pass"):
        return ok({"message": "MikroTik password is required to test the connection"}, 400)
    try:
        profiles = router_items(candidate, "ppp", "profile")
        return ok({"success": True, "mode": "routeros_api", "message": "MikroTik live API connection successful.", "profile_count": len(profiles)})
    except (TimeoutError, OSError) as exc:
        live_error = str(exc)
    except Exception as exc:
        live_error = str(exc)

    snapshot = request.tenant.get("mikrotik_router_snapshot") or {}
    status = request.tenant.get("mikrotik_provisioning_status")
    if status in {"script_downloaded", "completed"} or snapshot:
        return ok({
            "success": True,
            "mode": "provisioning_callback",
            "message": "Router provisioning is connected. The router successfully reached this app.",
            "profile_count": len((snapshot.get("profiles") or {}).get("pppoe") or []),
            "warning": f"Using provisioning snapshot/agent mode. Live RouterOS API is not reachable from the server yet: {live_error}",
        })
    return ok({"message": f"Unable to reach MikroTik API-SSL. Confirm the verified TLS endpoint/port forwarding to {candidate.get('mikrotik_port') or 8729}: {live_error}"}, 400)


def _tr069_customer(request, customer_id):
    customer = ref(f"tenants/{request.tenant['id']}/customers/{customer_id}").get()
    if not customer:
        return None, ok({"message": "PPPoE customer not found"}, 404)
    if str(customer.get("service_type") or "").lower() != "pppoe":
        return None, ok({"message": "TR-069 configuration is available for PPPoE customers only."}, 400)
    serial_number = str(customer.get("router_serial_number") or "").strip()
    if not serial_number:
        return None, ok({"message": "Add this customer's router serial number in the PPPoE customer details first."}, 400)
    return {"id": str(customer_id), **customer, "router_serial_number": serial_number}, None


@csrf_exempt
@api_view(["GET"])
@tenant_required
def tr069_customer_device(request, customer_id):
    customer, error_response = _tr069_customer(request, customer_id)
    if error_response:
        return error_response
    try:
        device = find_device_by_serial(customer["router_serial_number"])
        if not device:
            return ok({"message": "No TR-069 device with this serial number has contacted the ACS yet. Check the serial number and the router's ACS settings."}, 404)
        return ok({
            "customer": {"id": customer["id"], "name": customer.get("name") or "", "username": customer.get("username") or "", "router_serial_number": customer["router_serial_number"]},
            "device": public_device(device),
        })
    except Tr069Error as exc:
        return ok({"message": exc.message}, exc.status_code)


@csrf_exempt
@api_view(["POST"])
@tenant_required
def tr069_customer_configure(request, customer_id):
    customer, error_response = _tr069_customer(request, customer_id)
    if error_response:
        return error_response
    data = body(request)
    entries = data.get("parameters")
    if not isinstance(entries, list) or not entries or len(entries) > 30:
        return ok({"message": "Add between 1 and 30 parameter changes."}, 400)
    try:
        device = find_device_by_serial(customer["router_serial_number"])
        if not device:
            return ok({"message": "This customer's router is not currently registered with the TR-069 ACS."}, 404)
        writable_names = writable_parameter_names(device)
        values = []
        seen = set()
        for entry in entries:
            if not isinstance(entry, dict):
                return ok({"message": "Each parameter change must include a name and value."}, 400)
            name = validate_parameter_name(entry.get("name"))
            if name not in writable_names:
                return ok({"message": f"The router has not reported {name} as a writable parameter."}, 400)
            if name in seen:
                return ok({"message": f"Parameter {name} appears more than once."}, 400)
            seen.add(name)
            value_type = str(entry.get("type") or "xsd:string").strip()
            if value_type not in {"xsd:string", "xsd:boolean", "xsd:int", "xsd:unsignedInt", "xsd:long", "xsd:unsignedLong", "xsd:dateTime"}:
                return ok({"message": "Unsupported TR-069 parameter value type."}, 400)
            values.append([name, entry.get("value"), value_type])
        task = queue_tr069_task(device.get("_id"), {"name": "setParameterValues", "parameterValues": values})
        return ok({"success": True, "message": "Configuration task sent to the customer's router. It may remain queued until the router checks in.", "task_id": (task or {}).get("_id"), "task": task}, 202)
    except Tr069Error as exc:
        return ok({"message": exc.message}, exc.status_code)


@csrf_exempt
@api_view(["POST"])
@tenant_required
def tr069_customer_action(request, customer_id, action):
    customer, error_response = _tr069_customer(request, customer_id)
    if error_response:
        return error_response
    if action not in {"refresh", "reboot"}:
        return ok({"message": "Unsupported TR-069 device action."}, 404)
    try:
        device = find_device_by_serial(customer["router_serial_number"])
        if not device:
            return ok({"message": "This customer's router is not currently registered with the TR-069 ACS."}, 404)
        task = {"name": "refreshObject", "objectName": ""} if action == "refresh" else {"name": "reboot"}
        result = queue_tr069_task(device.get("_id"), task)
        message = "Device refresh requested." if action == "refresh" else "Router reboot requested."
        return ok({"success": True, "message": f"{message} The task may remain queued until the router checks in.", "task_id": (result or {}).get("_id"), "task": result}, 202)
    except Tr069Error as exc:
        return ok({"message": exc.message}, exc.status_code)


