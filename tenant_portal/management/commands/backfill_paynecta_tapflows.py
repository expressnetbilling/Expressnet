from django.core.management.base import BaseCommand, CommandError

from billing_api.models import Tenant
from tenant_portal.payments.providers import (
    PaymentProviderError,
    create_tenant_paynecta_tapflow,
    iso_now,
    paynecta_is_configured,
)


class Command(BaseCommand):
    help = "Create collection-ready Paynecta TapFlows for tenants with configured Paynecta payout destinations."

    def add_arguments(self, parser):
        parser.add_argument(
            "--execute",
            action="store_true",
            help="Create live TapFlows. Without this flag, only report the planned work.",
        )

    def handle(self, *args, **options):
        execute = options["execute"]
        tenants = list(Tenant.objects.order_by("id"))
        missing = [
            tenant
            for tenant in tenants
            if not str((tenant.extra or {}).get("paynecta_tapflow_slug") or (tenant.extra or {}).get("paynecta_tapflow_id") or "").strip()
        ]
        self.stdout.write(f"{len(missing)} of {len(tenants)} tenants need a Paynecta TapFlow.")
        if not execute:
            for tenant in missing:
                self.stdout.write(f"Would create a TapFlow for tenant {tenant.pk}: {tenant.business_name or tenant.email}")
            self.stdout.write(self.style.WARNING("Dry run only. Re-run with --execute to create live TapFlows."))
            return
        if not paynecta_is_configured():
            raise CommandError("PAYNECTA_PUBLIC_KEY and PAYNECTA_SECRET_KEY must be configured before creating TapFlows.")

        created = 0
        failed = 0
        for tenant in missing:
            try:
                tapflow = create_tenant_paynecta_tapflow(tenant.as_dict())
                webhook = tapflow.get("webhook") if isinstance(tapflow.get("webhook"), dict) else {}
                updates = {
                    "paynecta_tapflow_id": str(tapflow.get("id") or ""),
                    "paynecta_tapflow_slug": str(tapflow.get("slug") or tapflow.get("address") or ""),
                    "paynecta_tapflow_url": str(tapflow.get("url") or ""),
                    "paynecta_tapflow_status": "ready" if tapflow.get("can_collect") else "awaiting_payout_setup",
                    "paynecta_tapflow_can_collect": bool(tapflow.get("can_collect")),
                    "paynecta_tapflow_payment_method": str((tapflow.get("payment_method") or {}).get("method") or tenant.as_dict().get("paynecta_payment_method") or ""),
                    "paynecta_webhook_id": str(webhook.get("id") or ""),
                    "paynecta_tapflow_created_at": iso_now(),
                    "paynecta_tapflow_error": "",
                }
                if webhook.get("secret"):
                    updates["paynecta_webhook_secret"] = str(webhook["secret"])
                tenant.apply_data(updates)
                tenant.save()
                created += 1
                self.stdout.write(self.style.SUCCESS(f"Created {updates['paynecta_tapflow_slug']} for tenant {tenant.pk}."))
            except PaymentProviderError as exc:
                failed += 1
                tenant.apply_data({
                    "paynecta_tapflow_status": "creation_failed",
                    "paynecta_tapflow_can_collect": False,
                    "paynecta_tapflow_error": exc.detail[:500],
                    "paynecta_tapflow_last_attempt_at": iso_now(),
                })
                tenant.save()
                self.stderr.write(self.style.ERROR(f"Tenant {tenant.pk}: {exc.public_message}"))
        self.stdout.write(f"Paynecta TapFlow backfill complete: {created} created, {failed} failed.")
        if failed:
            raise CommandError("One or more tenant TapFlows could not be created. See errors above.")
