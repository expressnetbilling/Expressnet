import os
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.utils import timezone

from network.api.v1.views import _router_dns_bootstrap


class ProvisioningCredentialTests(SimpleTestCase):
    @patch("network.api.v1.views._get_jwt_secret", return_value="test-secret-with-at-least-32-bytes")
    def test_legacy_private_key_bundle_endpoint_is_retired(self, _secret):
        import jwt
        from network.api.v1.views import router_provision_api_ssl_certificate

        token = jwt.encode({"purpose": "mikrotik_provision", "tenant_id": "1", "exp": timezone.now() + timedelta(minutes=5)}, "test-secret-with-at-least-32-bytes", algorithm="HS256")
        response = router_provision_api_ssl_certificate(RequestFactory().get("/"), token)
        self.assertEqual(response.status_code, 410)

    @patch("network.api.v1.views._get_jwt_secret", return_value="test-secret-with-at-least-32-bytes")
    def test_router_csr_endpoint_issues_certificate_for_bound_key_and_host(self, _secret):
        import jwt
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
        from network.api.v1.views import router_provision_api_ssl_csr

        router_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test-ca")])
        now = timezone.now()
        ca = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
              .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
              .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=2))
              .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
              .sign(ca_key, hashes.SHA256()))
        csr = (x509.CertificateSigningRequestBuilder().subject_name(subject).sign(router_key, hashes.SHA256())
               .public_bytes(serialization.Encoding.PEM))
        payload = {"purpose": "router_api_csr", "bootstrap_only": True, "enrollment_id": "one", "tenant_id": "1", "router_id": "east", "exp": now + timedelta(minutes=5)}
        token = jwt.encode(payload, "test-secret-with-at-least-32-bytes", algorithm="HS256")
        request = RequestFactory().post("/api/router/enroll/api-ssl-csr", csr, content_type="application/pkcs10", HTTP_AUTHORIZATION="Bearer " + token, REMOTE_ADDR="8.8.8.8")
        binding = {"tenant_id": "1", "router_id": "east", "host": "one.sn.mynetname.net", "peer": "8.8.8.8"}
        with patch("network.api.v1.views.cache.get", return_value=binding), patch("network.api.v1.views._router_api_ca_material", return_value=(ca, ca_key)):
            response = router_provision_api_ssl_csr(request)
        self.assertEqual(response.status_code, 200)
        cert = x509.load_pem_x509_certificate(response.content)
        self.assertEqual(cert.public_key().public_numbers(), router_key.public_key().public_numbers())
        self.assertEqual(cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName), ["one.sn.mynetname.net"])

    def test_enrollment_cloud_hostname_must_resolve_to_router_peer(self):
        from network.api.v1.views import _router_enrollment_public_host

        with patch("network.api.v1.views.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 0))]):
            self.assertEqual(_router_enrollment_public_host("one.sn.mynetname.net", "8.8.8.8"), "one.sn.mynetname.net")
            self.assertEqual(_router_enrollment_public_host("one.sn.mynetname.net", "1.1.1.1"), "")
            self.assertEqual(_router_enrollment_public_host("unrelated.example", "8.8.8.8"), "")
            self.assertEqual(_router_enrollment_public_host("192.168.88.1", "192.168.88.1"), "")

    @patch("network.api.v1.views._get_jwt_secret", return_value="test-secret-with-at-least-32-bytes")
    def test_csr_endpoint_requires_matching_enrollment_and_peer(self, _secret):
        import jwt
        from network.api.v1.views import router_provision_api_ssl_csr

        payload = {"purpose": "router_api_csr", "bootstrap_only": True, "enrollment_id": "abc", "tenant_id": "1", "router_id": "east", "exp": timezone.now() + timedelta(minutes=5)}
        token = jwt.encode(payload, "test-secret-with-at-least-32-bytes", algorithm="HS256")
        request = RequestFactory().post("/api/router/enroll/api-ssl-csr", b"csr", content_type="application/pkcs10", HTTP_AUTHORIZATION="Bearer " + token, REMOTE_ADDR="8.8.8.8")
        binding = {"tenant_id": "1", "router_id": "east", "host": "router.sn.mynetname.net", "peer": "8.8.8.8"}
        with patch("network.api.v1.views.cache.get", return_value=binding), patch("network.api.v1.views._sign_router_api_csr", return_value=b"signed") as signer:
            response = router_provision_api_ssl_csr(request)
        self.assertEqual(response.status_code, 200)
        signer.assert_called_once_with(jwt.decode(token, "test-secret-with-at-least-32-bytes", algorithms=["HS256"]), b"csr", "router.sn.mynetname.net")
        request = RequestFactory().post("/", b"csr", content_type="application/pkcs10", HTTP_AUTHORIZATION="Bearer " + token, REMOTE_ADDR="1.1.1.1")
        with patch("network.api.v1.views.cache.get", return_value=binding), patch("network.api.v1.views._sign_router_api_csr") as signer:
            response = router_provision_api_ssl_csr(request)
        self.assertEqual(response.status_code, 403)
        signer.assert_not_called()

    def test_csr_signing_rejects_private_hosts_and_weak_keys(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
        from network.api.v1.views import _sign_router_api_csr

        def request_for(bits):
            key = rsa.generate_private_key(public_exponent=65537, key_size=bits)
            return (x509.CertificateSigningRequestBuilder()
                    .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "router")]))
                    .sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM))

        payload = {"tenant_id": "1", "router_id": "east"}
        with self.assertRaises(ValueError):
            _sign_router_api_csr(payload, request_for(1024), "router.sn.mynetname.net")
        with self.assertRaises(ValueError):
            _sign_router_api_csr(payload, request_for(2048), "192.168.88.1")
        with self.assertRaises(ValueError):
            _sign_router_api_csr(payload, b"not a CSR", "router.sn.mynetname.net")

    def test_csr_signing_uses_server_selected_identity_and_preserves_router_key(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
        from network.api.v1.views import _sign_router_api_csr

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test-ca")])
        now = timezone.now()
        ca = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
              .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
              .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=2))
              .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
              .sign(ca_key, hashes.SHA256()))
        csr = (x509.CertificateSigningRequestBuilder()
               .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "untrusted.example")]))
               .add_extension(x509.SubjectAlternativeName([x509.DNSName("untrusted.example")]), critical=False)
               .sign(key, hashes.SHA256()))
        with patch("network.api.v1.views._router_api_ca_material", return_value=(ca, ca_key)):
            pem = _sign_router_api_csr({"tenant_id": "1", "router_id": "east"}, csr.public_bytes(serialization.Encoding.PEM), "router.sn.mynetname.net")
        cert = x509.load_pem_x509_certificate(pem)
        self.assertEqual(cert.public_key().public_numbers(), key.public_key().public_numbers())
        self.assertEqual(cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value, "expressnet-router-1-east")
        self.assertEqual(cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName), ["router.sn.mynetname.net"])
        self.assertFalse(cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca)

    def test_command_expires_ten_minutes_after_creation(self):
        from network.api.v1.views import _provision_command_expiry

        now = timezone.now()
        with patch("network.api.v1.views.utcnow", return_value=now):
            self.assertEqual(_provision_command_expiry(), now + timedelta(minutes=10))

    @patch("network.api.v1.views._get_jwt_secret", return_value="test-secret-with-at-least-32-bytes")
    def test_bootstrap_credential_cannot_download_a_new_provisioning_script(self, _secret):
        import jwt
        from network.api.v1.views import _provision_bootstrap_token, router_provision_script

        payload = {"purpose": "mikrotik_provision", "tenant_id": "1", "router_id": "r1"}
        token = _provision_bootstrap_token(payload)
        decoded = jwt.decode(token, "test-secret-with-at-least-32-bytes", algorithms=["HS256"])
        self.assertTrue(decoded["bootstrap_only"])
        self.assertEqual(decoded["router_id"], "r1")
        response = router_provision_script(RequestFactory().get("/"), token)
        self.assertEqual(response.status_code, 403)


class RouterDnsBootstrapTests(SimpleTestCase):
    def test_enables_resolver_and_uses_wan_dhcp_dns(self):
        snippet = _router_dns_bootstrap("expressnetbilling.com", "ether1")
        self.assertIn("allow-remote-requests=yes", snippet)
        self.assertIn(':resolve "expressnetbilling.com"', snippet)
        self.assertIn("use-peer-dns=yes", snippet)
        self.assertNotIn("/ip dns set servers=", snippet)


class RouterLanSafetyTests(SimpleTestCase):
    def test_provisioning_keeps_ether2_as_a_loop_protected_lan_port(self):
        source = Path(__file__).resolve().parents[1] / "api" / "v1" / "views.py"
        script_source = source.read_text(encoding="utf-8")

        self.assertIn('name="ether2"] loop-protect=on', script_source)
        self.assertIn("protocol-mode=rstp", script_source)

    def test_provisioning_enrolls_api_ssl_without_tenant_certificate_work(self):
        from django.urls import resolve
        from network.api.v1.views import router_provision_api_ssl_certificate

        source = Path(__file__).resolve().parents[1] / "api" / "v1" / "views.py"
        script_source = source.read_text(encoding="utf-8")

        self.assertIn("def _router_api_ssl_bundle", script_source)
        self.assertIn("router_provision_api_ssl_certificate", script_source)
        self.assertIn('/certificate create-certificate-request template=$billingTemplate', script_source)
        self.assertIn('file-name="certificate-request_key.pem"', script_source)
        self.assertIn('existing API-SSL was preserved', script_source)
        self.assertIn("/ip service set api disabled=yes", script_source)
        self.assertIn("/ip service set api-ssl disabled=no port=8729", script_source)
        self.assertIn("tls-version=only-1.2", script_source)
        self.assertIn('if api_ssl_sources else "0.0.0.0/0"', script_source)
        self.assertIn("/ip cloud set ddns-enabled=yes", script_source)
        self.assertIn("/ip cloud force-update", script_source)
        self.assertIn("billingRouterHost [/ip cloud get public-address]", script_source)
        self.assertIn("router_host=", script_source)
        self.assertIn('callback_wg_tunnel_ip = _rsc_escape(wg_router_api_ip) if vpn_peer_enabled else ""', script_source)
        self.assertIn('callback_mode = "wireguard" if vpn_peer_enabled else "direct"', script_source)
        self.assertIn('if wg_tunnel_ip and vpn_peer_active:', script_source)
        self.assertIn('vpn_peer_enabled = bool(router_wireguard_enabled and wg_config["ready"])', script_source)
        self.assertIn('/interface wireguard remove [find name="{wireguard_name}"]', script_source)
        self.assertIn('name="expressnet-api" policy=api,read,write', script_source)
        self.assertIn("billingBehindNat", script_source)
        self.assertIn("behind_nat=", script_source)
        self.assertIn("inbound API-SSL disabled; secure outbound connector is NAT-safe", script_source)
        self.assertIn('comment="Expressnet secure outbound connector"', script_source)
        self.assertIn("secure outbound connector enabled for NATed router", script_source)
        self.assertIn("ROUTER_API_ALLOWED_SOURCES", script_source)
        self.assertIs(resolve("/api/router/provision/token/api-ssl.p12").func, router_provision_api_ssl_certificate)


class RadsecNasIdentityTests(SimpleTestCase):
    def test_uses_a_stable_non_routable_address_per_client_certificate(self):
        from network.api.v1.views import _radsec_nas_placeholder

        payload = {"radsec_client_id": "router-client-1"}
        address = _radsec_nas_placeholder(payload)
        self.assertEqual(address, _radsec_nas_placeholder(payload))
        self.assertTrue(address.startswith("198.18.") or address.startswith("198.19."))


class AgentPollIntervalTests(SimpleTestCase):
    def test_interval_is_configurable_and_clamped(self):
        from django.test import override_settings
        from network.api.v1.views import _agent_poll_interval

        with override_settings(ROUTER_AGENT_POLL_SECONDS=1):
            self.assertEqual(_agent_poll_interval(), "2s")
        with override_settings(ROUTER_AGENT_POLL_SECONDS=2):
            self.assertEqual(_agent_poll_interval(), "2s")
        with override_settings(ROUTER_AGENT_POLL_SECONDS=5):
            self.assertEqual(_agent_poll_interval(), "5s")
        with override_settings(ROUTER_AGENT_POLL_SECONDS=0):
            self.assertEqual(_agent_poll_interval(), "2s")
        with override_settings(ROUTER_AGENT_POLL_SECONDS=999):
            self.assertEqual(_agent_poll_interval(), "60s")

    def test_agent_liveness_window_exceeds_the_poll_interval(self):
        from django.core.cache import cache
        from network.api.v1.views import _agent_is_fresh, _agent_liveness_cache_key

        cache.set(_agent_liveness_cache_key("tenant-live"), True, timeout=5)
        with override_settings(ROUTER_AGENT_POLL_SECONDS=1, ROUTER_AGENT_FRESH_SECONDS=2):
            self.assertTrue(_agent_is_fresh({"id": "tenant-live"}))

    def test_connector_installs_an_independent_local_watchdog(self):
        from network.api.v1.views import (
            _router_connector_scheduler_script,
            _router_connector_watchdog_ensure_script,
        )

        script = _router_connector_scheduler_script(
            "https://portal.example/api/router/agent/signed-token/poll"
        )

        self.assertIn('name="billing-saas-agent"', script)
        self.assertIn('name="billing-saas-agent-watchdog"', script)
        self.assertIn("interval=1m", script)
        self.assertIn("/system scheduler enable \\$billingAgent", script)
        self.assertIn("check-certificate=yes", script)

        ensure_script = _router_connector_watchdog_ensure_script(
            "https://portal.example/api/router/agent/signed-token/poll"
        )
        self.assertIn('name="billing-saas-agent-watchdog"', ensure_script)
        self.assertIn("/system scheduler enable $billingWatchdog", ensure_script)
        self.assertIn("check-certificate=yes", ensure_script)


class RouterApiAllowlistTests(SimpleTestCase):
    @patch.dict(os.environ, {"ROUTER_API_ALLOWED_SOURCES": "203.0.113.10/32, invalid, 198.51.100.0/24"}, clear=False)
    def test_only_valid_platform_egress_networks_are_added_to_router_api_ssl(self):
        from network.api.v1.views import _router_api_allowed_sources

        self.assertEqual(_router_api_allowed_sources(), ["203.0.113.10/32", "198.51.100.0/24"])


class AgentThrottleTests(SimpleTestCase):
    def test_signed_router_agent_poll_is_not_limited_as_a_browser_request(self):
        from billing_api.middleware import SimpleRateLimitMiddleware

        factory = RequestFactory()
        middleware = SimpleRateLimitMiddleware(lambda request: HttpResponse("ok"))
        with override_settings(RATE_LIMIT_ENABLED=True):
            responses = [middleware(factory.get("/api/router/agent/signed-token/poll")) for _ in range(125)]

        self.assertTrue(all(response.status_code == 200 for response in responses))


class AgentCommandDeliveryTests(SimpleTestCase):
    def test_status_payload_keeps_alternate_physical_interface_types(self):
        from network.api.v1.views import _limited_router_status_payload

        status = _limited_router_status_payload(
            {"interfaces": [{"name": "customer-uplink", "type": "ethernet"}, {"name": "radio-uplink", "type": "wireless"}]},
            tenant={"mikrotik_wan_interface": "wan0"},
        )

        self.assertEqual(
            [item["name"] for item in status["interfaces"]],
            ["customer-uplink", "radio-uplink"],
        )

    def test_bridge_only_snapshot_requests_physical_interface_inventory(self):
        from network.api.v1.views import _snapshot_has_physical_interfaces

        self.assertFalse(_snapshot_has_physical_interfaces({"interfaces": [{"name": "Expressnet-bridge", "type": "bridge"}]}))
        self.assertTrue(_snapshot_has_physical_interfaces({"interfaces": [{"name": "ether2", "type": "ether"}]}))
        self.assertTrue(_snapshot_has_physical_interfaces({"interfaces": [{"name": "uplink", "type": "ethernet"}]}))
        self.assertTrue(_snapshot_has_physical_interfaces({"interfaces": [{"name": "wlan1", "type": "wireless"}]}))

    def test_inventory_pull_targets_the_live_agent_router(self):
        source = Path(__file__).resolve().parents[1] / "api" / "v1" / "views.py"
        inventory_source = source.read_text(encoding="utf-8").split(
            "def _queue_router_inventory_pull", 1
        )[1].split("def router_status", 1)[0]

        self.assertIn('get("mikrotik_agent_router_id")', inventory_source)
        self.assertIn('"router_id": router_id or _default_router_command_id(tenant)', inventory_source)

    def test_router_agents_only_receive_their_own_commands(self):
        from network.api.v1.views import _command_targets_router, _single_router_agent_can_claim_legacy_commands

        self.assertTrue(_command_targets_router({"router_id": "site-east"}, "site-east"))
        self.assertFalse(_command_targets_router({"router_id": "site-east"}, "site-west"))
        self.assertTrue(_command_targets_router({}, "primary"))
        self.assertFalse(_command_targets_router({}, "site-east"))
        self.assertTrue(_single_router_agent_can_claim_legacy_commands({"linked_routers": {"primary": {}}}, "router-abc"))
        self.assertTrue(_command_targets_router({}, "router-abc", allow_legacy_primary=True))
        self.assertFalse(_single_router_agent_can_claim_legacy_commands({"linked_routers": {"site-east": {}, "site-west": {}}}, "router-abc"))

    def test_agent_poll_limits_a_routeros_import_to_one_command(self):
        source = Path(__file__).resolve().parents[1] / "api" / "v1" / "views.py"
        script_source = source.read_text(encoding="utf-8")

        self.assertIn("commands = commands[:1]", script_source)
        self.assertIn('if int(command.get("delivery_attempts") or 0) >= 3:', script_source)
        self.assertIn('"radsec_bootstrap"', script_source)
        self.assertIn('command.get("type") == "radsec_bootstrap"', script_source)
        self.assertIn("Billing SaaS RadSec command {command_id} failed", script_source)
        self.assertIn("def _queue_radsec_bootstrap_for_tenant", script_source)
        self.assertIn("radius_radsec_bootstrap_at", script_source)
        self.assertIn("RADSEC_BOOTSTRAP_REVISION", script_source)
        self.assertIn("radius_radsec_bootstrap_revision", script_source)
        self.assertIn("def _active_captive_payment_for_device", script_source)
        self.assertIn("A MikroTik reconnect opens ``login.html``", script_source)
        self.assertIn('{"id": tenant_id, **tenant}', script_source)
        self.assertIn("_recover_stale_agent_port_assignment", script_source)
        self.assertIn("ROUTER_AGENT_AUTO_PORT_RECOVERY", script_source)
        self.assertIn("router-interface-inventory:{tenant_id}", script_source)
        self.assertIn("physical interface inventory queued for next poll", script_source)

    def test_package_sync_commands_are_deduplicated_per_tenant_queue(self):
        source = Path(__file__).resolve().parents[1] / "api" / "v1" / "views.py"
        script_source = source.read_text(encoding="utf-8")

        self.assertIn('"dedupe_key": f"package-sync:{package_id}"', script_source)
        self.assertIn('sync_key = "package-sync:"', script_source)

    def test_port_delivery_keeps_the_acknowledgement_script_parser_safe(self):
        source = Path(__file__).resolve().parents[1] / "api" / "v1" / "views.py"
        poll_source = source.read_text(encoding="utf-8").split("def router_agent_poll(request, token):", 1)[1].split("def router_agent_ack", 1)[0]

        self.assertIn("script = _build_agent_port_move_script(", poll_source)
        self.assertNotIn("script = _build_agent_port_service_script(", poll_source)
        self.assertIn("The acknowledgement must follow a parser-safe bridge move.", poll_source)

    def test_missing_agent_inventory_is_queued_from_router_status(self):
        source = Path(__file__).resolve().parents[1] / "api" / "v1" / "views.py"
        script_source = source.read_text(encoding="utf-8")

        self.assertIn("def _queue_router_inventory_pull", script_source)
        self.assertIn('"agent_inventory_pending"', script_source)
        self.assertIn('"router-interface-inventory"', script_source)
        status_section = script_source.split("def router_status(request):", 1)[1].split("def router_ports(request):", 1)[0]
        direct_branch = "if has_mikrotik_credentials(tenant) and not connector_mode:"
        self.assertLess(
            status_section.index(direct_branch),
            status_section.index("if _router_is_agent_linked(request.tenant):"),
        )
        self.assertIn('"mikrotik_direct_api_verified_at"', status_section)
        self.assertIn('"mikrotik_direct_api_error"', status_section)
        self.assertIn('"outbound_https_connector"', status_section)
        self.assertIn("_uses_outbound_router_connector", status_section)
        self.assertIn("Unable to pull physical ports through RouterOS API-SSL", status_section)
        self.assertIn('"Physical ports loaded through the live RouterOS API-SSL connection."', status_section)

    def test_port_picker_uses_a_compact_interface_inventory_command(self):
        from network.api.v1.views import _router_interface_snapshot_fetch_script

        script = _router_interface_snapshot_fetch_script("https://portal.example/api/router/provision/token/snapshot")

        self.assertIn("/interface find", script)
        self.assertIn("/interface?name=", script)
        self.assertIn("check-certificate=yes", script)
        self.assertNotIn("/ip dhcp-server find", script)


class SubscriberPasswordTests(SimpleTestCase):
    def test_pppoe_generated_password_can_be_short_and_readable(self):
        from management.api.v1.views import _generate_customer_password

        password = _generate_customer_password(6)
        self.assertEqual(len(password), 6)
        self.assertRegex(password, r"^[ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789]+$")


class AgentRadsecScriptTests(SimpleTestCase):
    def test_radsec_client_uses_resolved_address_and_only_enables_remote_aaa_when_ready(self):
        from network.services.provisioning import _build_port_command_script

        script = _build_port_command_script(
            "ether3",
            "hotspot",
            "default",
            "https://portal.example/api/captive/tenant-1",
            bridge_name="Expressnet-bridge",
            tenant={
                "business_name": "Example ISP",
                "radius_radsec_host": "radius.example.org",
            },
            radius_enabled=True,
        )

        self.assertIn(':resolve "radius.example.org"', script)
        self.assertIn("address=$billingRadiusAddress", script)
        self.assertIn('comment="Expressnet radius"', script)
        self.assertIn("expressnet-radsec-", script)
        self.assertIn("use-radius=$billingRadiusReady", script)
        self.assertIn("Expressnet-radsec-dns-refresh-every-5m", script)
        self.assertIn("interval=5m", script)
        self.assertIn("kept the current address", script)
        self.assertNotIn("billing-saas-radsec", script)


class LocalRouterAuthenticationTests(SimpleTestCase):
    @patch.dict(os.environ, {"RADIUS_REMOTE_AUTH_ENABLED": "false"})
    def test_agent_customer_sync_forces_local_ppp_and_hotspot_authentication(self):
        from network.api.v1.views import _customer_secret_script

        script = _customer_secret_script({
            "service_type": "hotspot",
            "username": "local-user",
            "password": "secret",
            "package": "Starter",
        })

        self.assertIn('/ppp aaa set use-radius=no accounting=no', script)
        self.assertIn('use-radius=no radius-accounting=no', script)
        self.assertNotIn('[:len [/radius find comment="Expressnet radius"]] = 0)', script)

    @patch.dict(os.environ, {"RADIUS_REMOTE_AUTH_ENABLED": "false"})
    def test_remote_radius_requires_explicit_environment_opt_in(self):
        from network.services.provisioning import remote_radius_auth_enabled

        self.assertFalse(remote_radius_auth_enabled({"radius_enabled": True}))


class PaidHotspotActivationScriptTests(SimpleTestCase):
    def test_paid_device_clears_captive_cookie_and_session_after_bypass(self):
        from network.api.v1.views import _customer_secret_script

        script = _customer_secret_script({
            "service_type": "hotspot",
            "username": "paid-device",
            "password": "secret",
            "status": "active",
            "auto_authorize_mac": True,
            "router_client_mac": "3C:F0:11:9F:5A:6A",
        })

        self.assertIn("type=bypassed", script)
        self.assertIn("/ip hotspot cookie remove", script)
        self.assertIn("/ip hotspot active remove", script)

    def test_paid_device_script_skips_unrelated_network_rewrites(self):
        from network.api.v1.views import _customer_secret_script

        script = _customer_secret_script({
            "service_type": "hotspot",
            "username": "paid-device",
            "password": "secret",
            "status": "active",
            "auto_authorize_mac": True,
            "router_client_mac": "3C:F0:11:9F:5A:6A",
        }, include_network_baseline=False)

        self.assertIn("type=bypassed", script)
        self.assertNotIn("billing-saas pppoe masquerade", script)
        self.assertNotIn("billing-saas allow static internet", script)


class StaticExpiryScriptTests(SimpleTestCase):
    def test_static_expiry_moves_to_restricted_renewal_state(self):
        from network.api.v1.views import _access_expiry_scheduler_script, _customer_secret_script

        customer = {
            "service_type": "static",
            "username": "static-user",
            "password": "secret",
            "ip_address": "172.30.0.8",
            "expiry_date": (timezone.now() + timedelta(days=1)).isoformat(),
        }
        script = "\n".join(_access_expiry_scheduler_script(
            customer,
            "static-user",
            "static",
            "no",
        ))

        self.assertIn('type=regular disabled=no', script)
        self.assertIn("Expressnet-expired", script)
        self.assertIn("Expressnet-static-172.30.0.8", script)
        expired = _customer_secret_script({**customer, "status": "expired"})
        self.assertIn("Expressnet-expired", expired)
        self.assertIn('type=regular disabled=no', expired)
        self.assertIn("billing-saas expired internet block", expired)


class ExpiredPppoeScriptTests(SimpleTestCase):
    def test_expired_pppoe_keeps_secret_and_uses_restricted_profile(self):
        from network.api.v1.views import _customer_secret_script

        script = _customer_secret_script({
            "service_type": "pppoe",
            "username": "expired-user",
            "password": "secret",
            "status": "expired",
            "expiry_date": (timezone.now() + timedelta(days=1)).isoformat(),
        })
        self.assertIn('profile="Expressnet-expired"', script)
        self.assertIn('disabled=no', script)
        self.assertIn("/ppp active remove", script)
        self.assertIn("billing-saas expired internet block", script)

    def test_radius_keeps_expired_pppoe_renewable(self):
        from network.radius.server import _validate_customer

        accepted, _, policy = _validate_customer(SimpleNamespace(
            status="expired", service_type="pppoe", expiry_date="", username="expired-user",
        ))
        self.assertTrue(accepted)
        self.assertEqual(policy["profile"], "Expressnet-expired")


class PaidActivationSourceTests(SimpleTestCase):
    def test_queued_captive_retry_uses_agent_poll_interval_not_twelve_seconds(self):
        source = Path(__file__).resolve().parents[1] / "api" / "v1" / "views.py"
        text = source.read_text(encoding="utf-8")

        self.assertNotIn('delay_ms=12000 if result.get("router_status") == "queued"', text)
        self.assertIn("ROUTER_AGENT_POLL_SECONDS", text)


class CaptiveRepairScriptTests(SimpleTestCase):
    def _script(self, repair):
        from network.api.v1.views import _build_agent_port_assignment_script

        return _build_agent_port_assignment_script(
            ["wlan1", "ether3"], "Expressnet-bridge", service_type="hotspot",
            tenant={"business_name": "Shop"}, portal_url="https://x/portal", repair=repair,
        )

    def test_repair_does_not_disconnect_clients(self):
        script = self._script(True)
        self.assertNotIn("registration-table remove", script)
        self.assertIn(':if ([:len [/interface bridge port find interface="ether3"', script)
        self.assertNotIn('\n:do { /interface bridge port remove [find interface="ether3"] }', script)
        self.assertIn('place-before=[find comment="defconf: drop all not coming from LAN"] comment="billing-saas allow hotspot web-proxy"', script)

    def test_empty_assignment_repair_still_restores_the_captive_portal_path(self):
        from network.api.v1.views import _build_agent_port_assignment_script

        script = _build_agent_port_assignment_script(
            [],
            "Expressnet-bridge",
            service_type="hotspot",
            tenant={"captive_portal_bootstrap_ips": ["153.52.255.13"]},
            portal_url="https://expressnetbilling.com/api/captive/1",
            repair=True,
        )

        self.assertIn('name=Expressnet-hotspot interface="Expressnet-bridge"', script)
        self.assertIn('dst-address="153.52.255.13" protocol=tcp dst-port=443', script)
        self.assertNotIn("/interface bridge port remove", script)

    def test_initial_assignment_still_reconnects_clients(self):
        script = self._script(False)
        self.assertIn("registration-table remove", script)
        self.assertIn('\n:do { /interface bridge port remove [find interface="ether3"] }', script)
        self.assertIn("default-forwarding=no", script)
        self.assertIn("horizon=1", script)
        self.assertIn('/ip service set [find name=telnet] disabled=yes', script)
        self.assertIn('/ip neighbor discovery-settings set discover-interface-list=LAN', script)

    def test_repair_writes_a_local_login_page_without_waiting_for_a_fetch(self):
        from network.api.v1.views import _agent_hotspot_redirect_setup

        script = "\n".join(_agent_hotspot_redirect_setup(
            "https://portal.example/api/captive/tenant-1", "Expressnet-bridge"
        ))

        self.assertIn('name="Expressnet-hotspot/login.html"', script)
        self.assertIn("Opening internet packages", script)
        self.assertNotIn("/tool fetch", script)

    def test_repair_allows_the_current_public_portal_ip_when_router_dns_is_unhealthy(self):
        from network.api.v1.views import _agent_hotspot_redirect_setup

        script = "\n".join(_agent_hotspot_redirect_setup(
            "https://expressnetbilling.com/api/captive/1",
            "Expressnet-bridge",
            tenant={"captive_portal_bootstrap_ips": ["153.52.255.13"]},
        ))

        self.assertIn('address="153.52.255.13"', script)
        self.assertIn("billing-saas captive portal bootstrap IP", script)
        self.assertIn('dst-address="153.52.255.13" protocol=tcp dst-port=443', script)
        self.assertIn('src-address="192.168.88.0/24"', script)
        self.assertIn('place-before=0 comment="billing-saas allow captive portal bootstrap 443"', script)


class AgentPortMoveScriptTests(SimpleTestCase):
    def test_port_move_is_compact_and_does_not_embed_hotspot_setup(self):
        from network.api.v1.views import _build_agent_port_move_script

        script = _build_agent_port_move_script(["wlan1", "ether3"], "Expressnet-bridge", "hotspot")

        self.assertIn('/interface bridge port add bridge="Expressnet-bridge" interface="wlan1"', script)
        self.assertIn('/interface bridge port add bridge="Expressnet-bridge" interface="ether3"', script)
        self.assertNotIn("/ip dhcp-server", script)
        self.assertNotIn("/ip hotspot walled-garden", script)
        self.assertNotIn("/interface wireless set", script)

    def test_service_baseline_includes_hotspot_and_pppoe_not_just_the_bridge_move(self):
        from network.api.v1.views import _build_agent_port_service_script

        script = _build_agent_port_service_script(
            ["ether3"],
            "Expressnet-bridge",
            "both",
            "default",
            {"id": "1", "captive_portal_public_url": "https://portal.example"},
            "https://portal.example/api/captive/1",
        )

        self.assertIn('/ip hotspot add name=Expressnet-hotspot interface="Expressnet-bridge"', script)
        self.assertIn('/interface pppoe-server server', script)
        self.assertIn('interface="ether3" horizon=1', script)
        self.assertLess(len(script), 6000)


class CaptiveRepairQueueTests(SimpleTestCase):
    def test_repair_queue_uses_a_router_scoped_dedupe_key(self):
        source = Path(__file__).resolve().parents[1] / "api" / "v1" / "views.py"
        repair_source = source.read_text(encoding="utf-8").split(
            "def _queue_agent_captive_portal_repair", 1
        )[1].split("def _queue_agent_hotspot_baseline_repair", 1)[0]

        self.assertIn('"dedupe_key": "captive-portal-repair"', repair_source)

    def test_null_hotspot_snapshot_does_not_crash(self):
        # A router snapshot with "hotspot_servers": null used to raise
        # TypeError on every agent poll, so the captive repair never queued.
        from network.api.v1.views import _queue_agent_captive_portal_repair

        for snapshot in ({"hotspot_servers": None}, {}, None):
            tenant = {"extra": {"mikrotik_router_snapshot": snapshot}, "router_port_assignments": {}}
            self.assertFalse(_queue_agent_captive_portal_repair("1", tenant, "https://example.com"))


class CaptivePortalConnectivityScriptTests(SimpleTestCase):
    @patch("network.api.v1.views._portal_bootstrap_ips", return_value=["203.0.113.9"])
    def test_redirect_repair_restores_local_page_without_moving_customer_ports(self, _ips):
        from network.api.v1.views import _agent_hotspot_redirect_repair_script

        script = "\n".join(_agent_hotspot_redirect_repair_script(
            "https://citynet.expressnetbilling.com/captive",
            "Expressnet-bridge",
            tenant={"id": "1"},
        ))

        self.assertIn('html-directory=Expressnet-hotspot', script)
        self.assertIn('/ip hotspot set [find name="Expressnet-hotspot"] interface="Expressnet-bridge"', script)
        self.assertIn('name="citynet.expressnetbilling.com" address="203.0.113.9"', script)
        self.assertIn('Expressnet-hotspot/login.html', script)
        self.assertNotIn(':local billingHotspotLogin', script)
        self.assertNotIn('/interface bridge port ', script)

    @override_settings(TENANT_BASE_DOMAIN="expressnetbilling.com")
    @patch("network.api.v1.views._current_portal_ipv4s")
    def test_tenant_subdomain_edge_is_allowed_without_overwriting_its_dns(self, lookup):
        from network.api.v1.views import _agent_captive_portal_connectivity_script

        lookup.side_effect = lambda tenant, host: ["8.8.8.8"] if host == "expressnetbilling.com" else ["1.1.1.1"]
        script = _agent_captive_portal_connectivity_script(
            {"id": "1", "subdomain": "citynet", "captive_portal_public_url": "https://expressnetbilling.com"},
            "https://expressnetbilling.com",
        )
        self.assertIn('dst-address="1.1.1.1" protocol=tcp dst-port=443', script)
        self.assertNotIn('name="citynet.expressnetbilling.com" address=', script)

    @patch("network.api.v1.views.socket.getaddrinfo")
    def test_agent_keeps_a_literal_prelogin_path_to_the_current_portal(self, getaddrinfo):
        from network.api.v1.views import _agent_captive_portal_connectivity_script

        getaddrinfo.return_value = [
            (2, 1, 6, "", ("8.8.8.8", 443)),
        ]
        script = _agent_captive_portal_connectivity_script(
            {"id": "portal-test", "captive_portal_public_url": "https://portal-test.example"},
            "https://unused.example",
        )

        self.assertIn('name="portal-test.example" address="8.8.8.8"', script)
        self.assertIn('comment="billing-saas captive portal dynamic dns"', script)
        self.assertIn('dst-address="8.8.8.8" protocol=tcp dst-port=443', script)
        self.assertIn('src-address="192.168.88.0/24"', script)
        self.assertNotIn("/ip hotspot disable", script)
