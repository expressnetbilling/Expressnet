import json

from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from rest_framework.response import Response

from billing_api.auth import tenant_required
from billing_api.models import Tenant
from billing_api.services import hash_password, tenant_token
from billing_api.tenant_hosts import request_targets_another_tenant, tenant_subdomain_for_request
from core.api.v1.views import auth_login


@override_settings(TENANT_BASE_DOMAIN="expressnetbilling.com", PUBLIC_BASE_DOMAIN="expressnetbilling.com")
class TenantHostOwnershipTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.citynet = {"id": "1", "subdomain": "citynet", "business_name": "Citynet"}

    def test_tenant_workspace_label_is_read_from_the_host(self):
        request = self.factory.post("/api/auth/login", HTTP_HOST="citynet.expressnetbilling.com")

        self.assertEqual(tenant_subdomain_for_request(request), "citynet")

    def test_other_tenant_workspace_is_rejected(self):
        request = self.factory.post("/api/auth/login", HTTP_HOST="othernet.expressnetbilling.com")

        self.assertTrue(request_targets_another_tenant(request, self.citynet))

    def test_root_and_reserved_hosts_do_not_claim_a_tenant(self):
        for host in ("expressnetbilling.com", "app.expressnetbilling.com", "admin.expressnetbilling.com"):
            request = self.factory.post("/api/auth/login", HTTP_HOST=host)
            self.assertFalse(request_targets_another_tenant(request, self.citynet))


@override_settings(
    TENANT_BASE_DOMAIN="expressnetbilling.com",
    PUBLIC_BASE_DOMAIN="expressnetbilling.com",
    ALLOWED_HOSTS=["testserver", "citynet.expressnetbilling.com", "othernet.expressnetbilling.com"],
)
class TenantHostLoginEnforcementTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.tenant = Tenant.objects.create(
            business_name="Citynet",
            email="owner@citynet.example",
            password=hash_password("correct-password"),
            status="active",
            extra={"subdomain": "citynet"},
        )

    def test_valid_password_is_rejected_on_another_tenant_host(self):
        request = self.factory.post(
            "/api/auth/login",
            data=json.dumps({"email": self.tenant.email, "password": "correct-password"}),
            content_type="application/json",
            HTTP_HOST="othernet.expressnetbilling.com",
        )

        response = auth_login(request)

        self.assertEqual(response.status_code, 403)
        self.assertIn("different tenant workspace", response.data["message"])

    def test_valid_session_token_is_rejected_on_another_tenant_host(self):
        @tenant_required
        def protected(_request):
            return Response({"success": True})

        request = self.factory.get(
            "/api/dashboard/stats",
            HTTP_HOST="othernet.expressnetbilling.com",
            HTTP_AUTHORIZATION=f"Bearer {tenant_token(self.tenant.pk)}",
        )

        response = protected(request)

        self.assertEqual(response.status_code, 403)
        self.assertIn("different tenant workspace", response.data["message"])
