"""Query and lifecycle helpers for RADIUS accounting data."""

from datetime import timedelta

from django.db.models import Sum
from django.utils import timezone

from billing_api.models import Customer, RadiusSession


def active_radius_sessions(tenant, *, stale_after_seconds=None):
    """Return live sessions, optionally excluding routers with stale interim data."""
    sessions = RadiusSession.objects.filter(tenant=tenant, stopped_at__isnull=True)
    if stale_after_seconds:
        cutoff = timezone.now() - timedelta(seconds=max(1, int(stale_after_seconds)))
        sessions = sessions.filter(last_interim_at__gte=cutoff)
    return sessions.select_related("customer").order_by("-last_interim_at", "-started_at")


def radius_usage_for_user(tenant, username, start=None, end=None):
    """Return accounting counters for one subscriber over a time window."""
    sessions = RadiusSession.objects.filter(tenant=tenant, customer__username=username)
    if start:
        sessions = sessions.filter(started_at__gte=start)
    if end:
        sessions = sessions.filter(started_at__lte=end)
    totals = sessions.aggregate(input_octets=Sum("input_octets"), output_octets=Sum("output_octets"))
    input_octets = int(totals["input_octets"] or 0)
    output_octets = int(totals["output_octets"] or 0)
    return {"input_octets": input_octets, "output_octets": output_octets, "total_octets": input_octets + output_octets}


def close_stale_radius_sessions(*, stale_after_seconds=900):
    """Close sessions whose router never sent Accounting-Stop after a reboot."""
    cutoff = timezone.now() - timedelta(seconds=max(300, int(stale_after_seconds)))
    return RadiusSession.objects.filter(stopped_at__isnull=True, last_interim_at__lt=cutoff).update(
        stopped_at=timezone.now(),
        terminate_cause="stale-interim-timeout",
    )


def suspend_radius_user_on_next_reauth(tenant, username):
    """Persist a suspend decision consumed by the next Access-Request.

    Package/rate changes are read from the authoritative Customer and package
    records for every Access-Request, so they likewise apply at next re-auth.
    """
    return Customer.objects.filter(tenant=tenant, username=username).update(status="inactive")
