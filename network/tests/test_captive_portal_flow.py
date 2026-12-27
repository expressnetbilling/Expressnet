from copy import deepcopy
from unittest.mock import patch

from django.test import SimpleTestCase, RequestFactory, override_settings
from rest_framework.response import Response

from network.api.v1 import views as portal_views
from network.services.provisioning import (
    captive_portal_url,
    hotspot_login_redirect_html,
    routeros_hotspot_fetch_script,
    tenant_subdomain_label,
    tenant_workspace_url,
    walled_garden_hosts,
)


class _MemoryRef:
    """Small Firebase-ref stand-in for captive portal request tests."""

    def __init__(self, storage, path):
        self.storage = storage
        self.path = path

    def get(self):
        return deepcopy(self.storage.get(self.path))

    def update(self, values):
        self.storage.setdefault(self.path, {}).update(values)


class CaptivePortalFlowTests(SimpleTestCase):
    tenant_id = "tenant-1"
    payment_id = "payment-1"

    def setUp(self):
        self.factory = RequestFactory()
        self.storage = {
            f"tenants/{self.tenant_id}": {"business_name": "Example ISP", "status": "active"},
            f"tenants/{self.tenant_id}/payments/{self.payment_id}": {
                "status": "success",
                "access_status": "active",
                "access_username": "254700000000",
                "access_password": "paid-password",
                "package_name": "Daily Wi-Fi",
                "access_expires_at": "2030-01-01T00:00:00+00:00",
                "link_login": "http://192.168.88.1/login",
                "dst": "https://example.org/continue",
            },
        }

    def ref(self, path):
        return _MemoryRef(self.storage, path)

    @override_settings(TENANT_BASE_DOMAIN="expressnetbilling.com")
    def test_apex_portal_also_whitelists_the_exact_tenant_domain(self):
        hosts = walled_garden_hosts({"id": "1", "subdomain": "citynet"}, "expressnetbilling.com")
        self.assertIn("citynet.expressnetbilling.com", hosts)
        self.assertIn("expressnetbilling.com", hosts)

    def test_router_hotspot_login_page_redirects_to_portal_with_context(self):
        page = hotspot_login_redirect_html("https://portal.example/api/captive/tenant-1")

        self.assertIn("https://portal.example/api/captive/tenant-1", page)
        self.assertIn("ip=$(ip)", page)
        self.assertIn("mac=$(mac)", page)
        self.assertIn("link_login=$(link-login)", page)
        self.assertIn("dst=$(link-orig)", page)

    def test_router_portal_bootstrap_writes_a_local_payment_redirect_before_https_refresh(self):
        script = portal_views._hotspot_captive_file_script(
            {"id": self.tenant_id}, "https://portal.example"
        )

        self.assertIn('name="Expressnet-hotspot/login.html"', script)
        self.assertIn("Opening your internet packages", script)
        self.assertIn("/api/captive/tenant-1", script)
        self.assertIn("check-certificate=yes", script)

    def test_hosted_hotspot_template_refresh_verifies_tls(self):
        script = routeros_hotspot_fetch_script("https://portal.example/api/captive/tenant-1")

        self.assertIn("check-certificate=yes", script)

    @override_settings(DEBUG=False, TENANT_BASE_DOMAIN="expressnetbilling.com", PUBLIC_APP_URL="https://expressnetbilling.com")
    def test_provisioning_uses_working_public_portal_until_subdomains_are_enabled(self):
        portal_url = captive_portal_url({"id": self.tenant_id, "subdomain": "citynet78"})

        self.assertEqual(
            portal_url,
            f"https://expressnetbilling.com/api/captive/{self.tenant_id}",
        )

    def test_legacy_tenant_gets_a_stable_subdomain_for_provisioning(self):
        tenant = {"id": "tenant-1", "business_name": "Example ISP"}

        self.assertEqual(tenant_subdomain_label(tenant), "example-isp-tenant-1")

    @override_settings(
        DEBUG=False,
        TENANT_BASE_DOMAIN="expressnetbilling.com",
        PUBLIC_APP_URL="https://expressnetbilling.com",
        CAPTIVE_PORTAL_TENANT_SUBDOMAINS_ENABLED=True,
    )
    def test_provisioning_uses_tenant_subdomain_only_when_enabled(self):
        portal_url = captive_portal_url({"id": self.tenant_id, "subdomain": "citynet78"})

        self.assertEqual(
            portal_url,
            f"https://citynet78.expressnetbilling.com/api/captive/{self.tenant_id}",
        )

        self.assertEqual(
            tenant_workspace_url({"id": self.tenant_id, "subdomain": "citynet78"}),
            "https://citynet78.expressnetbilling.com",
        )

    def test_paid_portal_page_requires_a_user_gesture_for_insecure_router_login(self):
        request = self.factory.get(
            f"/api/captive/{self.tenant_id}",
            {"payment_id": self.payment_id, "ip": "192.168.88.20", "mac": "AA:BB:CC:DD:EE:FF"},
        )
        with patch.object(portal_views, "ref", side_effect=self.ref), patch.object(
            portal_views, "_captive_packages", return_value=[]
        ), patch.object(portal_views, "list_children", return_value=[]):
            response = portal_views.captive_portal_page(request, self.tenant_id)

        body = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertIn("Payment successful. Internet access is ready.", body)
        self.assertIn("action='http://192.168.88.1/login'", body)
        self.assertIn("name='username' value='254700000000'", body)
        self.assertIn("name='password' value='paid-password'", body)
        self.assertIn("Your payment has been confirmed. Internet access will start after router sign-in.", body)
        self.assertIn("Tap Connect to securely complete sign-in with the router.", body)
        self.assertIn("Connect to the internet", body)
        self.assertNotIn("if(f) f.submit();", body)
        self.assertNotIn('<div class="spinner"', body)

    def test_paid_portal_page_uses_local_mac_authorization_without_router_http_login(self):
        self.storage[f"tenants/{self.tenant_id}/payments/{self.payment_id}"].update({
            "auto_authorize_mac": True,
            "router_client_mac": "AA:BB:CC:DD:EE:FF",
        })
        request = self.factory.get(
            f"/api/captive/{self.tenant_id}",
            {"payment_id": self.payment_id, "ip": "192.168.88.20", "mac": "AA:BB:CC:DD:EE:FF"},
        )
        with patch.object(portal_views, "ref", side_effect=self.ref), patch.object(
            portal_views, "_captive_packages", return_value=[]
        ), patch.object(portal_views, "list_children", return_value=[]):
            response = portal_views.captive_portal_page(request, self.tenant_id)

        body = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("action='http://192.168.88.1/login'", body)
        self.assertNotIn("Connect to the internet", body)
        self.assertIn("window.location.replace", body)

    def test_payment_confirmation_refresh_runs_activation_without_worker(self):
        payment_path = f"tenants/{self.tenant_id}/payments/{self.payment_id}"
        self.storage[payment_path] = {
            "status": "success",
            "access_status": "activation_pending",
            "access_username": "254700000000",
            "daraja_checkout_request_id": "checkout-1",
        }
        request = self.factory.get(f"/api/captive/{self.tenant_id}")
        with patch.object(portal_views, "ref", side_effect=self.ref), patch(
            "management.api.v1.views._activate_paid_access_from_portal"
        ) as activate:
            portal_views._refresh_captive_daraja_payment(
                self.tenant_id,
                {"id": self.tenant_id},
                self.payment_id,
                self.storage[payment_path],
            )

        activate.assert_called_once_with(self.tenant_id, self.payment_id)

    def test_captive_payment_page_polls_after_stk_prompt(self):
        request = self.factory.post(f"/api/captive/{self.tenant_id}/pay")
        provider_response = Response(
            {"provider": "mpesa", "paymentId": self.payment_id, "success": True}, status=201
        )
        with patch.object(portal_views, "body", return_value={
            "package_id": "package-1",
            "phone": "0700000000",
            "ip": "192.168.88.20",
            "mac": "AA:BB:CC:DD:EE:FF",
            "router_ip": "192.168.88.1",
            "link_login": "http://192.168.88.1/login",
        }), patch.object(portal_views, "_public_pay_impl", return_value=provider_response):
            response = portal_views.captive_portal_pay(request, self.tenant_id)

        body = response.content.decode()
        self.assertEqual(response.status_code, 201)
        self.assertIn("Prompt sent. Check your phone", body)
        self.assertIn(f"payment_id={self.payment_id}", body)
        self.assertIn("link_login=http%3A%2F%2F192.168.88.1%2Flogin", body)
        self.assertIn("window.location.replace", body)

    def test_captive_payment_page_keeps_paynecta_stk_customer_on_portal(self):
        request = self.factory.post(f"/api/captive/{self.tenant_id}/pay")
        provider_response = Response(
            {
                "provider": "mpesa",
                "collectionProvider": "paynecta",
                "paymentId": self.payment_id,
            },
            status=201,
        )
        with patch.object(portal_views, "body", return_value={
            "package_id": "package-1",
            "phone": "0700000000",
        }), patch.object(portal_views, "_public_pay_impl", return_value=provider_response):
            response = portal_views.captive_portal_pay(request, self.tenant_id)

        body = response.content.decode()
        self.assertEqual(response.status_code, 201)
        self.assertIn("Prompt sent. Check your phone", body)
        self.assertNotIn("Paynecta", body)
        self.assertNotIn("pay.paynecta.co.ke", body)
        self.assertIn("window.location.replace", body)

    def test_paynecta_selection_never_falls_back_to_daraja_when_tapflow_is_not_ready(self):
        tenant = {
            "business_name": "Example ISP",
            "status": "active",
            "settlement_destination_type": "bank",
            "paynecta_tapflow_can_collect": False,
        }
        package = {"id": "package-1", "name": "Daily Wi-Fi", "price": 50, "service_type": "hotspot"}

        def fake_ref(path):
            if path == "site_settings":
                return _MemoryRef({path: {"collection_provider": "paynecta"}}, path)
            if path == f"tenants/{self.tenant_id}":
                return _MemoryRef({path: tenant}, path)
            if path == f"tenants/{self.tenant_id}/packages/package-1":
                return _MemoryRef({path: package}, path)
            raise AssertionError(path)

        request = self.factory.post(f"/api/captive/{self.tenant_id}/pay")
        with patch.object(portal_views, "ref", side_effect=fake_ref), patch.object(portal_views, "list_children", return_value=[]), patch.object(portal_views, "initiate_daraja_payment") as daraja:
            response = portal_views._public_pay_impl(request, self.tenant_id, data={
                "package_id": "package-1",
                "phone": "0700000000",
                "service_type": "hotspot",
            })

        self.assertEqual(response.status_code, 409)
        self.assertIn("Payment checkout is being prepared", response.data["message"])
        self.assertNotIn("TapFlow", response.data["message"])
        daraja.assert_not_called()

    def test_captive_payment_page_does_not_render_legacy_manual_payment_details(self):
        request = self.factory.post(f"/api/captive/{self.tenant_id}/pay")
        provider_response = Response(
            {
                "provider": "manual_mpesa",
                "paymentId": self.payment_id,
                "amount": 50,
                "destinationLabel": "M-Pesa Buy Goods till",
                "destination": "123456",
                "reference": "WIFI-PAYMENT1",
            },
            status=201,
        )
        with patch.object(portal_views, "body", return_value={
            "package_id": "package-1",
            "phone": "0700000000",
            "ip": "192.168.88.20",
            "mac": "AA:BB:CC:DD:EE:FF",
        }), patch.object(portal_views, "_public_pay_impl", return_value=provider_response):
            response = portal_views.captive_portal_pay(request, self.tenant_id)

        body = response.content.decode()
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("M-Pesa Buy Goods till", body)
        self.assertNotIn("123456", body)
        self.assertNotIn("WIFI-PAYMENT1", body)

    def test_expired_pppoe_subscriber_can_open_verified_package_renewal_page(self):
        self.storage[f"tenants/{self.tenant_id}"].update({"business_name": "Example ISP"})
        customer = {
            "id": "customer-1",
            "username": "pppoe-user",
            "phone": "0700000000",
            "service_type": "pppoe",
            "package": "Old package",
            "status": "expired",
        }
        packages = [
            {"id": "package-1", "name": "Basic", "price": 1000, "speed": "5M/5M", "service_type": "pppoe", "duration_days": 30},
            {"id": "package-2", "name": "Faster", "price": 2000, "speed": "10M/10M", "service_type": "pppoe", "duration_days": 30},
        ]
        request = self.factory.get(
            f"/api/subscriber/{self.tenant_id}", {"username": "pppoe-user", "phone": "0700000000"}
        )

        def children(path):
            if path == f"tenants/{self.tenant_id}/customers":
                return [customer]
            if path == f"tenants/{self.tenant_id}/packages":
                return packages
            return []

        with patch.object(portal_views, "ref", side_effect=self.ref), patch.object(
            portal_views, "list_children", side_effect=children
        ):
            response = portal_views.subscriber_portal_page(request, self.tenant_id)

        body = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertIn("PPPOE renewal", body)
        self.assertIn("Old package", body)
        self.assertIn("Basic", body)
        self.assertIn("Faster", body)
        self.assertIn(f"/api/subscriber/{self.tenant_id}/pay", body)

    def test_legacy_direct_method_initiates_an_stk_push(self):
        class PaymentRef:
            key = "payment-1"

            def __init__(self):
                self.data = None
                self.updates = {}

            def update(self, values):
                self.updates.update(values)

        class PaymentsCollection:
            def __init__(self, payment):
                self.payment = payment

            def push(self, values):
                self.payment.data = values
                return self.payment

        payment = PaymentRef()
        tenant = {
            "business_name": "Example ISP",
            "status": "active",
            "payment_methods": ["till"],
            "business_number": "123456",
        }
        package = {"id": "package-1", "name": "Daily Wi-Fi", "price": 50, "service_type": "hotspot"}

        def fake_ref(path):
            if path == "site_settings":
                return _MemoryRef({path: {}}, path)
            if path == f"tenants/{self.tenant_id}":
                return _MemoryRef({path: tenant}, path)
            if path == f"tenants/{self.tenant_id}/packages/package-1":
                return _MemoryRef({path: package}, path)
            if path == f"tenants/{self.tenant_id}/payments":
                return PaymentsCollection(payment)
            raise AssertionError(path)

        request = self.factory.post(f"/api/public/{self.tenant_id}/pay")
        with patch.object(portal_views, "ref", side_effect=fake_ref), patch.object(
            portal_views, "tenant_payment_collection_config", return_value={"id": self.tenant_id}
        ), patch.object(
            portal_views, "initiate_daraja_payment", return_value={"checkout_request_id": "checkout-1"}
        ) as daraja, patch.object(portal_views, "list_children", return_value=[]):
            response = portal_views._public_pay_impl(request, self.tenant_id, data={
                "package_id": "package-1",
                "phone": "0700000000",
                "payment_method": "till",
                "service_type": "hotspot",
            })

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["provider"], "mpesa")
        self.assertEqual(payment.data["status"], "pending")
        self.assertEqual(payment.data["collection_account"], "platform_daraja")
        self.assertEqual(payment.data["payment_method"], "daraja_paybill")
        self.assertEqual(payment.updates["daraja_checkout_request_id"], "checkout-1")
        daraja.assert_called_once()

    def test_agent_pppoe_customer_uses_the_package_profile_without_a_second_queue(self):
        script = portal_views._customer_secret_script({
            "username": "pppoe-user",
            "password": "secret",
            "package": "10 Mbps",
            "service_type": "pppoe",
            "ip_address": "172.30.10.20",
            "speed": "10M/10M",
            "status": "active",
        })

        self.assertIn('remote-address="172.30.10.20"', script)
        self.assertIn('rate-limit="10M/10M"', script)
        self.assertIn('/queue simple remove [find name="Expressnet-pppoe-pppoe-user"]', script)
        self.assertNotIn('/queue simple add name="Expressnet-pppoe-pppoe-user"', script)
        self.assertIn('/ppp aaa set use-radius=no accounting=no', script)
        self.assertIn('/ppp aaa set use-radius=no accounting=no', script)
        self.assertIn('in-interface-list=all-ppp', script)
        self.assertIn('src-address=172.30.0.0/16', script)
        self.assertIn('src-address=172.30.0.0/16 action=masquerade', script)

    def test_agent_pppoe_customer_without_an_assigned_ip_keeps_a_stable_tunnel_address(self):
        customer = {
            "username": "dynamic-pppoe-user",
            "password": "secret",
            "package": "10 Mbps",
            "service_type": "pppoe",
            "speed": "10M/10M",
            "status": "active",
        }
        queue_address = portal_views.pppoe_simple_queue_address(customer)
        script = portal_views._customer_secret_script(customer)

        self.assertTrue(queue_address.startswith("172.31."))
        self.assertEqual(queue_address, portal_views.pppoe_simple_queue_address(customer))
        self.assertIn(f'remote-address="{queue_address}"', script)
        self.assertIn('rate-limit="10M/10M"', script)
        self.assertNotIn('/queue simple add name="Expressnet-pppoe-dynamic-pppoe-user"', script)

    def test_agent_static_customer_gets_a_package_simple_queue(self):
        script = portal_views._customer_secret_script({
            "username": "static-user",
            "service_type": "static",
            "ip_address": "172.30.10.10",
            "speed": "5M/5M",
            "status": "active",
        })

        self.assertIn('name="Expressnet-static-172.30.10.10"', script)
        self.assertIn('target="172.30.10.10/32"', script)
        self.assertIn('max-limit="5M/5M"', script)

    def test_agent_port_script_restores_customer_service_forwarding(self):
        script = portal_views._build_agent_port_assignment_script(
            ["ether2"],
            "Expressnet-bridge",
            service_type="pppoe",
        )

        self.assertIn('in-interface-list=all-ppp', script)
        self.assertIn('src-address=172.30.0.0/16', script)
        self.assertIn('src-address=172.30.0.0/16 action=masquerade', script)

    def test_portal_background_is_a_single_cover_layer_on_mobile(self):
        page = portal_views._html_page("Portal", "<main>test</main>").content.decode()

        self.assertIn("min-height:100dvh", page)
        self.assertIn("background-size:cover", page)
        self.assertIn("background-repeat:no-repeat", page)
