# ExpressNet codebase architecture

This is a modular Django monolith. A module owns one business concern and may
not silently configure another concern's infrastructure.

## Where each concern lives

| Concern | Canonical code | Responsibility |
| --- | --- | --- |
| RADIUS and RadSec | `network/radius/server.py` | Access-Request, Accounting-Request, RadSec TLS listener, policy replies |
| RADIUS data and CoA | `network/radius/provisioning.py`, `network/radius/coa.py` | NAS/customer records and disconnect requests |
| Router/network configuration | `network/services/provisioning.py` | Native RouterOS binary API, bridges, Hotspot, PPPoE, profiles, sessions and captive files |
| Router HTTP endpoints and agent protocol | `network/api/v1/views.py` | Captive portal, router provisioning, snapshots and agent command queue |
| Payment providers and settlement | `tenant_portal/payments/providers.py` | Daraja, Paynecta, Paystack, collection and settlement provider calls |
| Payment lifecycle endpoints | `tenant_portal/api/v1/views.py` | STK initiation, callbacks, webhooks, invoices and paid-access orchestration |
| Customer communications | `tenant_portal/communications/services.py` | SMS and WhatsApp sender interface |
| Platform identity/subscriptions | `core/api/v1/views.py`, `core/services/` | tenant registration, admin, site settings and platform subscriptions |
| Persistent models/tasks | `billing_api/models.py`, `billing_api/tasks.py` | database records and asynchronous recovery work |

## Runtime path for a Hotspot purchase

1. `network/api/v1/views.py` renders the captive portal and starts payment.
2. `tenant_portal/api/v1/views.py` verifies the provider callback/webhook.
3. `tenant_portal/api/v1/views.py:activate_paid_access` creates the access record.
4. Either `network/services/provisioning.py` applies it through the native
   RouterOS API, or `network/radius/server.py` authorizes it through RadSec.
5. `management/communications/services.py` sends the optional receipt.

## Boundary rules

- Network baseline changes (bridge, DHCP, NAT, Hotspot server, RADIUS client)
  must only be made by router provisioning code, never by payment callbacks.
- Payment callbacks only record payment state and request access activation;
  they must not contain RouterOS script text.
- RADIUS authenticates and accounts for a session. It does not provide DHCP,
  NAT, captive redirection, or payment collection.
- New provider integrations belong under `tenant_portal/payments/`.
- New outbound channels belong under `tenant_portal/communications/`.
- Historical paths in `billing_api/radius_*.py` and
  `management/services/billing.py` are compatibility aliases only. Do not add
  new code there.

## Safe refactor policy

Routes and task names are public operational contracts. Move implementation
behind compatibility aliases first, migrate imports, run tests, and only then
remove aliases in a separate major release. Do not delete Django migrations,
deployment configuration, router scripts, or untracked operator tools merely
because they are not imported by the web process.
