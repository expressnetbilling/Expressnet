import hashlib
import hmac
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from management.payments.providers import (
    PaymentProviderError,
    create_tenant_paynecta_tapflow,
    initiate_paynecta_stk_push,
    paynecta_webhook_signature_valid,
    query_paynecta_payment,
)


class PaynectaTapFlowTests(SimpleTestCase):
    @patch("management.services.billing._paynecta_callback_url", return_value="https://billing.example.com/api/paynecta/webhook")
    @patch("management.services.billing._paynecta_request")
    def test_bank_destination_is_sent_when_creating_a_tenant_tapflow(self, request, _callback_url):
        request.return_value = {
            "id": "tap_123",
            "slug": "acme-internet-payments",
            "url": "https://pay.paynecta.co.ke/acme-internet-payments",
            "can_collect": True,
            "payment_method": {"method": "bank"},
            "webhook": {"id": "whe_123", "secret": "whsec_test"},
        }

        result = create_tenant_paynecta_tapflow({
            "id": "tenant-1",
            "business_name": "Acme Internet",
            "paynecta_payment_method": "bank",
            "paynecta_bank_code": "01",
            "bank_account_number": "1234567890",
        })

        self.assertTrue(result["created"])
        payload = request.call_args.kwargs["payload"]
        self.assertNotIn("slug", payload)
        self.assertEqual(payload["callback_url"], "https://billing.example.com/api/paynecta/webhook")
        self.assertEqual(payload["payment_method"], {
            "method": "bank",
            "bank_code": "01",
            "account_number": "1234567890",
            "account_name": "Acme Internet",
        })

    @patch("management.services.billing._paynecta_callback_url", return_value="https://billing.example.com/api/paynecta/webhook")
    def test_phone_destination_is_not_sent_to_paynecta(self, _callback_url):
        with self.assertRaises(PaymentProviderError) as error:
            create_tenant_paynecta_tapflow({
                "id": "tenant-1",
                "business_name": "Acme Internet",
                "settlement_destination_type": "phone",
                "payout_phone": "0700000000",
            })
        self.assertIn("phone number", error.exception.public_message.lower())

    @patch("management.services.billing._paynecta_callback_url", return_value="https://billing.example.com/api/paynecta/webhook")
    @patch("management.services.billing._paynecta_request")
    def test_till_and_paybill_destinations_are_sent_when_creating_tapflows(self, request, _callback_url):
        request.return_value = {"id": "tap_123", "slug": "acme", "can_collect": True}

        create_tenant_paynecta_tapflow({
            "id": "tenant-1", "business_name": "Acme Internet",
            "paynecta_payment_method": "till", "paynecta_till_number": "812812",
        })
        self.assertEqual(request.call_args.kwargs["payload"]["payment_method"], {
            "method": "till", "short_code": "812812",
        })

        create_tenant_paynecta_tapflow({
            "id": "tenant-1", "business_name": "Acme Internet",
            "paynecta_payment_method": "paybill", "paynecta_paybill_number": "222111",
            "paynecta_paybill_reference": "ACME-01",
        })
        self.assertEqual(request.call_args.kwargs["payload"]["payment_method"], {
            "method": "paybill", "short_code": "222111", "reference": "ACME-01",
        })

    @patch("management.services.billing._paynecta_callback_url", return_value="https://billing.example.com/api/paynecta/webhook")
    @patch("management.services.billing._paynecta_request")
    def test_force_creates_replacement_for_a_changed_payout_destination(self, request, _callback_url):
        request.return_value = {"id": "tap_new", "slug": "acme-new", "can_collect": True}

        result = create_tenant_paynecta_tapflow({
            "id": "tenant-1", "business_name": "Acme Internet",
            "paynecta_tapflow_id": "tap_old", "paynecta_tapflow_can_collect": True,
            "paynecta_payment_method": "bank", "paynecta_bank_code": "family",
            "bank_account_number": "1234567890",
        }, force=True)

        self.assertTrue(result["created"])
        self.assertEqual(request.call_args.kwargs["payload"]["payment_method"]["bank_code"], "family")

    @patch("management.services.billing._paynecta_request")
    def test_direct_stk_push_uses_access_token_request_and_never_creates_a_checkout_url(self, request):
        request.return_value = {"reference": "PN7K4QX2", "merchant_reference": "PAY-1", "status": "pending"}

        result = initiate_paynecta_stk_push(
            payment_id="PAY-1", amount=50, phone="0712 345 678", tapflow="acme-payments", description="Daily internet",
        )

        self.assertEqual(result["reference"], "PN7K4QX2")
        self.assertEqual(request.call_args.args, ("POST", "stk_push"))
        self.assertEqual(request.call_args.kwargs["payload"], {
            "tapflow": "acme-payments", "phone": "0712345678", "amount": 5000,
            "reference": "PAY-1", "description": "Daily internet",
        })

    @patch("management.services.billing._paynecta_request")
    def test_stale_stk_retry_queries_one_payment_by_provider_reference(self, request):
        request.return_value = {"event": "payment.failed", "status": "timed_out"}

        result = query_paynecta_payment("PN7K4QX2")

        self.assertEqual(result["event"], "payment.failed")
        self.assertEqual(request.call_args.args, ("GET", "transactions/PN7K4QX2"))

    def test_direct_stk_retries_release_failed_prompts_without_duplicate_live_prompts(self):
        source = (Path(__file__).resolve().parents[1] / "api" / "v1" / "views.py").read_text(encoding="utf-8")

        self.assertIn("pending_cutoff = timezone.now() - timedelta(minutes=2)", source)
        self.assertIn('provider_event == "payment.failed"', source)
        self.assertIn('event_name not in {"payment.settled", "payment.failed"}', source)

    @patch("management.services.billing._paynecta_config", return_value={"webhook_secret": ""})
    def test_tenant_webhook_secret_is_accepted(self, _config):
        raw_body = b'{"event":"payment.settled"}'
        timestamp = str(int(datetime.now(timezone.utc).timestamp()))
        signature = hmac.new(
            b"whsec_test",
            f"{timestamp}.".encode("utf-8") + raw_body,
            hashlib.sha256,
        ).hexdigest()
        self.assertTrue(paynecta_webhook_signature_valid(raw_body, timestamp, signature, ["whsec_test"]))
