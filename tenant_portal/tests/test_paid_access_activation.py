"""End-to-end (DB-backed) check: a successful Daraja STK callback must queue the
customer's RouterOS access for the agent in the same request, with no Celery."""
import json
import time
from unittest.mock import patch

from django.test import TestCase, RequestFactory

from billing_api.models import Customer, Tenant
from management.api.v1 import views as v
from management.payments.providers import make_daraja_callback_token


class PaidAccessActivationTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(email="isp@example.com", password="x", business_name="ISP")
        self.tenant.apply_data({
            "status": "active",
            "mikrotik_provisioning_status": "completed",  # agent-linked router
            "radius_enabled": False,
        })
        self.tenant.save()

    def _new_payment(self, **fields):
        base = {"status": "pending", "amount": 20, "service_type": "hotspot", "package_name": "Daily", "phone": "254700000001"}
        return str(v.ref(f"tenants/{self.tenant.pk}/payments").push({**base, **fields}).key)

    def _callback(self, payment_id, amount, code=0):
        token = make_daraja_callback_token(self.tenant.pk, payment_id)
        payload = {"Body": {"stkCallback": {
            "ResultCode": code, "ResultDesc": "ok",
            "CallbackMetadata": {"Item": [
                {"Name": "Amount", "Value": amount},
                {"Name": "MpesaReceiptNumber", "Value": "TEST123ABC"},
                {"Name": "TransactionDate", "Value": 20261119120000},
                {"Name": "PhoneNumber", "Value": 254700000001},
            ]}}}}
        request = RequestFactory().post(
            f"/api/daraja/callback/{self.tenant.pk}/{payment_id}/{token}",
            data=json.dumps(payload), content_type="application/json",
        )
        return v.daraja_callback(request, str(self.tenant.pk), payment_id, token)

    def test_payment_router_resolution_never_broadcasts_to_every_router(self):
        tenant = {
            "linked_routers": {
                "site-east": {"lan_ip": "10.10.0.1"},
                "site-west": {"lan_ip": "10.20.0.1"},
            }
        }
        self.assertEqual(v._payment_router_id(tenant, {"mikrotik_router_id": "site-west"}), "site-west")
        self.assertEqual(v._payment_router_id(tenant, {"router_ip": "10.10.0.1"}), "site-east")
        self.assertEqual(v._payment_router_id(tenant, {}), "")

    def test_successful_stk_callback_queues_router_access_immediately(self):
        pid = self._new_payment(router_client_mac="AA:BB:CC:DD:EE:01", router_client_ip="192.168.88.10")
        v.ref(f"tenants/{self.tenant.pk}/packages").push({"name": "Daily", "price": 20, "duration": 1, "duration_unit": "days", "speed": "5M/5M"})
        with patch.object(v, "_dispatch_tenant_settlement"), patch.object(v, "mark_customer_invoice_paid"), \
                patch.object(v, "_queue_paid_access_activation") as celery_fallback:
            started = time.monotonic()
            response = self._callback(pid, 20)
            elapsed = time.monotonic() - started
        self.assertEqual(response.status_code, 200)
        payment = v.ref(f"tenants/{self.tenant.pk}/payments/{pid}").get()
        self.assertEqual(payment["status"], "success")
        self.assertEqual(payment["access_status"], "queued")  # queued for the router agent
        commands = Tenant.objects.get(pk=self.tenant.pk).as_dict().get("pending_router_commands") or []
        sync = [c for c in commands if c.get("type") == "sync_secrets" and c.get("status") == "pending"]
        self.assertEqual(len(sync), 1)
        self.assertEqual(payment["router_command_id"], sync[0]["id"])
        # A queued agent command is the successful delivery path.  Do not
        # create a second Celery activation for the same confirmed payment.
        celery_fallback.assert_not_called()
        self.assertIn("254700000001", sync[0]["script"])
        # The router's very next agent poll (every 10s) must receive the script that
        # creates the paid hotspot user and binds the client MAC.
        import jwt
        from network.api.v1 import views as nv
        from network.api.v1.views import _get_jwt_secret
        agent_token = jwt.encode({"purpose": "mikrotik_agent", "tenant_id": str(self.tenant.pk)}, _get_jwt_secret("JWT_SECRET"), algorithm="HS256")
        poll = nv.router_agent_poll(RequestFactory().get(f"/api/router/agent/{agent_token}/poll", HTTP_HOST="testserver"), agent_token)
        body = poll.content.decode()
        self.assertIn("254700000001", body)
        self.assertIn("/ip hotspot user", body)
        print(f"\ncallback handled in {elapsed:.3f}s; next agent poll delivers the hotspot user script ({len(body)} bytes)")

    def test_paid_access_is_delivered_only_to_the_customer_router(self):
        self.tenant.apply_data({
            "linked_routers": {
                "site-east": {"id": "site-east", "lan_ip": "10.10.0.1"},
                "site-west": {"id": "site-west", "lan_ip": "10.20.0.1"},
            }
        })
        self.tenant.save()
        pid = self._new_payment(
            mikrotik_router_id="site-east",
            router_client_mac="AA:BB:CC:DD:EE:02",
        )
        v.ref(f"tenants/{self.tenant.pk}/packages").push(
            {"name": "Daily", "price": 20, "duration": 1, "duration_unit": "days", "speed": "5M/5M"}
        )
        with patch.object(v, "_dispatch_tenant_settlement"), patch.object(v, "mark_customer_invoice_paid"), \
                patch.object(v, "_queue_paid_access_activation"):
            response = self._callback(pid, 20)

        self.assertEqual(response.status_code, 200)
        commands = Tenant.objects.get(pk=self.tenant.pk).as_dict().get("pending_router_commands") or []
        command = next(command for command in commands if command.get("type") == "sync_secrets")
        self.assertEqual(command.get("router_id"), "site-east")

        import jwt
        from network.api.v1 import views as nv
        from network.api.v1.views import _get_jwt_secret

        def poll_as(router_id):
            token = jwt.encode(
                {"purpose": "mikrotik_agent", "tenant_id": str(self.tenant.pk), "router_id": router_id},
                _get_jwt_secret("JWT_SECRET"),
                algorithm="HS256",
            )
            response = nv.router_agent_poll(
                RequestFactory().get(f"/api/router/agent/{token}/poll", HTTP_HOST="testserver"), token
            )
            return response.content.decode()

        self.assertIn("254700000001", poll_as("site-east"))
        self.assertNotIn("254700000001", poll_as("site-west"))

    def test_failed_stk_does_not_grant_access(self):
        pid = self._new_payment()
        self._callback(pid, 20, code=1032)
        payment = v.ref(f"tenants/{self.tenant.pk}/payments/{pid}").get()
        self.assertEqual(payment["status"], "failed")
        commands = Tenant.objects.get(pk=self.tenant.pk).as_dict().get("pending_router_commands") or []
        self.assertEqual(commands, [])

    @patch.object(v, "paynecta_webhook_signature_valid", return_value=True)
    def test_failed_paynecta_prompt_is_marked_failed_for_an_immediate_retry(self, _signature_valid):
        payment_id = self._new_payment(provider="paynecta", paynecta_stk_reference="PN-FAILED-1")
        request = RequestFactory().post(
            "/api/paynecta/webhook",
            data=json.dumps({
                "event": "payment.failed",
                "data": {
                    "merchant_reference": payment_id,
                    "reference": "PN-FAILED-1",
                    "status": "timed_out",
                    "detail": "The M-Pesa prompt timed out.",
                },
            }),
            content_type="application/json",
        )
        with patch.object(v, "publish_realtime_event"):
            response = v.paynecta_webhook(request)

        self.assertEqual(response.status_code, 200)
        payment = v.ref(f"tenants/{self.tenant.pk}/payments/{payment_id}").get()
        self.assertEqual(payment["status"], "failed")
        self.assertEqual(payment["paynecta_stk_status"], "timed_out")

    def test_successful_stk_uses_local_router_authentication_when_radius_flag_is_stale(self):
        self.tenant.apply_data({"radius_enabled": True})
        self.tenant.save()
        # The public payment callback reads the tenant's active integration
        # settings from the tenant data store, not merely the Django mirror.
        v.ref(f"tenants/{self.tenant.pk}").update({"radius_enabled": True})
        pid = self._new_payment()
        v.ref(f"tenants/{self.tenant.pk}/packages").push({"name": "Daily", "price": 20, "duration": 1, "duration_unit": "days", "speed": "5M/5M"})

        with patch.object(v, "_dispatch_tenant_settlement"), patch.object(v, "mark_customer_invoice_paid"), \
                patch.object(v, "_queue_paid_access_activation") as celery_fallback:
            response = self._callback(pid, 20)

        self.assertEqual(response.status_code, 200)
        payment = v.ref(f"tenants/{self.tenant.pk}/payments/{pid}").get()
        self.assertEqual(payment["access_status"], "queued")
        self.assertTrue(payment.get("router_command_id"))
        commands = Tenant.objects.get(pk=self.tenant.pk).as_dict().get("pending_router_commands") or []
        self.assertTrue(any(command.get("type") == "sync_secrets" for command in commands))
        celery_fallback.assert_not_called()

    def test_wrong_amount_does_not_grant_access(self):
        pid = self._new_payment()
        self._callback(pid, 1)
        self.assertEqual(v.ref(f"tenants/{self.tenant.pk}/payments/{pid}").get()["status"], "failed")

    def test_paynecta_confirmation_activates_before_using_celery_recovery(self):
        pid = self._new_payment()
        transaction = {
            "merchant_reference": pid,
            "reference": "PN-TEST-1",
            "receipt": "TESTPN123",
            "amount": 2000,
            "currency": "KES",
            "status": "succeeded",
        }
        with patch.object(v, "_activate_paid_access_immediately", return_value=True) as activate, \
                patch.object(v, "_queue_paid_access_activation") as queue, \
                patch.object(v, "mark_customer_invoice_paid"):
            self.assertTrue(v.complete_paynecta_payment(str(self.tenant.pk), pid, transaction))

        activate.assert_called_once_with(str(self.tenant.pk), pid, "Paynecta confirmation")
        queue.assert_not_called()
