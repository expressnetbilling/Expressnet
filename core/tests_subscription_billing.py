from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from billing_api.models import Customer, Payment, Tenant
from core.api.v1.views import ensure_subscription, system_subscription_amount, tenant_subscription_payload


class SubscriptionBillingTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            business_name="Subscription Test ISP",
            owner_name="Test Owner",
            email="subscription-test@example.com",
            password="not-used-by-this-test",
        )

    def test_base_charge_is_due_when_there_are_no_sales_or_managed_customers(self):
        amount, sales, sales_charge, managed_count, managed_charge = system_subscription_amount(self.tenant)

        self.assertEqual(amount, Decimal("500.00"))
        self.assertEqual(sales, Decimal("0"))
        self.assertEqual(sales_charge, Decimal("500"))
        self.assertEqual(managed_count, 0)
        self.assertEqual(managed_charge, Decimal("0"))

    def test_sales_bands_and_pppoe_static_customers_are_added_to_the_amount_due(self):
        Payment.objects.create(
            tenant=self.tenant,
            amount=Decimal("20001"),
            status="success",
            paid_at=timezone.now().isoformat(),
        )
        Customer.objects.create(tenant=self.tenant, name="PPPoE", username="pppoe-1", service_type="pppoe")
        Customer.objects.create(tenant=self.tenant, name="Static", ip_address="10.10.10.2", service_type="static")
        Customer.objects.create(tenant=self.tenant, name="Hotspot", username="hotspot-1", service_type="hotspot")

        amount, sales, sales_charge, managed_count, managed_charge = system_subscription_amount(self.tenant)

        self.assertEqual(sales, Decimal("20001"))
        self.assertEqual(sales_charge, Decimal("1000"))
        self.assertEqual(managed_count, 2)
        self.assertEqual(managed_charge, Decimal("50"))
        self.assertEqual(amount, Decimal("1050.00"))

        payload = tenant_subscription_payload(ensure_subscription(self.tenant))
        self.assertNotIn("plan", payload)
        self.assertEqual(payload["amount"], 1050.0)
