import os
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from management.payments.providers import (
    daraja_b2b_settlement_status,
    initiate_daraja_b2c,
    initiate_daraja_b2b_settlement,
    tenant_payout_details,
)


class DarajaB2BSettlementTests(SimpleTestCase):
    @patch.dict(os.environ, {"DARAJA_B2B_SWEEP_WAIT_SECONDS": "180"}, clear=False)
    def test_b2b_auto_sweep_hold_is_configurable(self):
        from management.api.v1.views import _b2b_sweep_wait_seconds

        self.assertEqual(_b2b_sweep_wait_seconds(), 180)

    @patch.dict(os.environ, {"DARAJA_B2B_SWEEP_WAIT_SECONDS": "not-a-number"}, clear=False)
    def test_b2b_auto_sweep_hold_falls_back_safely(self):
        from management.api.v1.views import _b2b_sweep_wait_seconds

        self.assertEqual(_b2b_sweep_wait_seconds(), 120)

    def test_legacy_mpesa_destination_uses_b2c_phone_settlement(self):
        payout = tenant_payout_details({
            "settlement_destination_type": "mpesa",
            "payout_phone": "254700000001",
        })

        self.assertEqual(payout["settlement_destination_type"], "phone")
        self.assertEqual(payout["payout_phone"], "254700000001")

    @patch("management.services.billing.get_daraja_access_token", return_value="token")
    @patch("management.services.billing.requests.post")
    @patch.dict(
        os.environ,
        {
            "DARAJA_B2C_SHORTCODE": "600999",
            "DARAJA_B2C_INITIATOR_NAME": "working-initiator",
            "DARAJA_B2C_SECURITY_CREDENTIAL": "credential",
            "DARAJA_CALLBACK_BASE_URL": "https://callback.example.test",
            "MPESA_CONSUMER_KEY": "consumer-key",
            "MPESA_CONSUMER_SECRET": "consumer-secret",
        },
        clear=False,
    )
    def test_mpesa_destination_uses_b2c_business_payment(self, post, _token):
        response = Mock()
        response.json.return_value = {"ResponseCode": "0", "ConversationID": "conversation"}
        post.return_value = response

        initiate_daraja_b2c(
            {"id": "tenant-1"}, "payment-1", 2, "0700000001", originator_id="utility-test-1",
        )

        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["CommandID"], "BusinessPayment")
        self.assertEqual(payload["PartyA"], "600999")
        self.assertEqual(payload["PartyB"], "254700000001")

    @patch.dict(
        os.environ,
        {
            "DARAJA_B2B_UTILITY_SHORTCODE": "1395292",
            "DARAJA_B2B_WORKING_SHORTCODE": "600999",
            "DARAJA_B2B_INITIATOR_NAME": "utility-initiator",
            "DARAJA_B2B_SECURITY_CREDENTIAL": "credential",
            "DARAJA_B2B_SENDER_IDENTIFIER_TYPE": "4",
            "DARAJA_B2B_TILL_IDENTIFIER_TYPE": "2",
            "DARAJA_CALLBACK_BASE_URL": "https://callback.example.test",
            "MPESA_CONSUMER_KEY": "consumer-key",
            "MPESA_CONSUMER_SECRET": "consumer-secret",
        },
        clear=False,
    )
    @patch("management.services.billing.get_daraja_access_token", return_value="token")
    @patch("management.services.billing.requests.post")
    def test_buy_goods_settlement_uses_mmf_working_account_as_party_a(self, post, _token):
        response = Mock()
        response.json.return_value = {"ResponseCode": "0", "ConversationID": "conversation"}
        post.return_value = response

        initiate_daraja_b2b_settlement(
            {"id": "tenant-1"},
            "payment-1",
            2,
            "till",
            "1756849",
            originator_id="utility-test-1",
        )

        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["PartyA"], "600999")
        self.assertEqual(payload["PartyB"], "1756849")
        self.assertEqual(payload["CommandID"], "BusinessBuyGoods")
        self.assertNotIn("AccountReference", payload)

    @patch.dict(
        os.environ,
        {
            "DARAJA_B2B_WORKING_SHORTCODE": "600999",
            "DARAJA_B2B_INITIATOR_NAME": "working-initiator",
            "DARAJA_B2B_SECURITY_CREDENTIAL": "credential",
            "MPESA_CONSUMER_KEY": "consumer-key",
            "MPESA_CONSUMER_SECRET": "consumer-secret",
        },
        clear=False,
    )
    def test_bank_settlement_is_ready_after_auto_sweep_to_working_account(self):
        status = daraja_b2b_settlement_status({
            "settlement_destination_type": "bank",
            "bank_daraja_shortcode": "222111",
            "bank_account_number": "106108",
        })

        self.assertEqual(status, "withdrawal_ready")

    @patch("management.services.billing.get_daraja_access_token", return_value="token")
    @patch("management.services.billing.requests.post")
    @patch.dict(
        os.environ,
        {
            "DARAJA_B2B_WORKING_SHORTCODE": "600999",
            "DARAJA_B2B_INITIATOR_NAME": "working-initiator",
            "DARAJA_B2B_SECURITY_CREDENTIAL": "credential",
            "DARAJA_CALLBACK_BASE_URL": "https://callback.example.test",
            "MPESA_CONSUMER_KEY": "consumer-key",
            "MPESA_CONSUMER_SECRET": "consumer-secret",
        },
        clear=False,
    )
    def test_bank_settlement_is_sent_as_business_paybill_from_working_account(self, post, _token):
        response = Mock()
        response.json.return_value = {"ResponseCode": "0", "ConversationID": "conversation"}
        post.return_value = response

        initiate_daraja_b2b_settlement(
            {"id": "tenant-1"}, "payment-1", 2, "bank", "222111", "106108",
        )

        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["PartyA"], "600999")
        self.assertEqual(payload["PartyB"], "222111")
        self.assertEqual(payload["CommandID"], "BusinessPayBill")
        self.assertEqual(payload["AccountReference"], "106108")
