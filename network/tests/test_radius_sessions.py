from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from billing_api.models import Customer, RadiusSession, Tenant
from network.radius.sessions import (
    active_radius_sessions,
    close_stale_radius_sessions,
    radius_usage_for_user,
    suspend_radius_user_on_next_reauth,
)


class RadiusSessionHelperTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(business_name="Radius Test")
        self.customer = Customer.objects.create(
            tenant=self.tenant,
            username="radius-user",
            password="secret",
            service_type="hotspot",
        )

    def test_helpers_return_live_usage_and_close_stale_sessions(self):
        now = timezone.now()
        live = RadiusSession.objects.create(
            tenant=self.tenant,
            customer=self.customer,
            acct_session_id="live-session",
            nas_ip="198.18.0.1",
            started_at=now,
            last_interim_at=now,
            input_octets=100,
            output_octets=200,
        )
        stale = RadiusSession.objects.create(
            tenant=self.tenant,
            customer=self.customer,
            acct_session_id="stale-session",
            nas_ip="198.18.0.1",
            started_at=now - timedelta(hours=1),
            last_interim_at=now - timedelta(minutes=20),
        )

        self.assertEqual(list(active_radius_sessions(self.tenant, stale_after_seconds=900)), [live])
        self.assertEqual(radius_usage_for_user(self.tenant, "radius-user")["total_octets"], 300)
        self.assertEqual(close_stale_radius_sessions(stale_after_seconds=900), 1)
        stale.refresh_from_db()
        self.assertEqual(stale.terminate_cause, "stale-interim-timeout")

        self.assertEqual(suspend_radius_user_on_next_reauth(self.tenant, "radius-user"), 1)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.status, "inactive")
