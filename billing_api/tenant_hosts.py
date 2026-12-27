"""Tenant hostname ownership checks shared by login and authenticated APIs."""

import re

from django.conf import settings


_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def tenant_subdomain_label(tenant):
    """Return the stable hostname label for a tenant dictionary or model."""
    tenant = tenant or {}
    get = tenant.get if hasattr(tenant, "get") else lambda key, default=None: getattr(tenant, key, default)
    extra = get("extra", {}) or {}
    configured = str(get("subdomain", "") or (extra.get("subdomain") if isinstance(extra, dict) else "") or "").strip().lower()
    if _LABEL_RE.fullmatch(configured):
        return configured

    tenant_id = re.sub(r"[^a-z0-9]+", "-", str(get("id", "") or "").lower()).strip("-")[:40]
    source = str(get("business_name", "") or get("business", "") or get("email", "") or "tenant").lower()
    stem = re.sub(r"[^a-z0-9]+", "-", source).strip("-") or "tenant"
    suffix = f"-{tenant_id}" if tenant_id else ""
    return f"{stem[:max(1, 63 - len(suffix))].rstrip('-') or 'tenant'}{suffix}"[:63].strip("-")


def _host_without_port(request):
    return request.get_host().split(":", 1)[0].strip(".").lower()


def tenant_subdomain_for_request(request):
    """Return a tenant label only for a direct tenant workspace hostname."""
    host = _host_without_port(request)
    domains = {
        str(getattr(settings, "TENANT_BASE_DOMAIN", "") or "").strip().lower(),
        str(getattr(settings, "PUBLIC_BASE_DOMAIN", "") or "").strip().lower(),
    }
    reserved = {
        str(getattr(settings, "APP_SUBDOMAIN", "app") or "app").strip().lower(),
        str(getattr(settings, "ADMIN_SUBDOMAIN", "admin") or "admin").strip().lower(),
        "www",
    }
    for domain in domains:
        domain = domain.removeprefix("https://").removeprefix("http://").split("/", 1)[0].split(":", 1)[0].strip(".")
        suffix = f".{domain}" if domain else ""
        if suffix and host.endswith(suffix):
            label = host[: -len(suffix)]
            if "." not in label and _LABEL_RE.fullmatch(label) and label not in reserved:
                return label
    return ""


def request_targets_another_tenant(request, tenant):
    """Whether a tenant workspace host belongs to someone other than tenant."""
    requested_label = tenant_subdomain_for_request(request)
    return bool(requested_label and requested_label != tenant_subdomain_label(tenant))
