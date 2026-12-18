from core.services import shared as _shared
from tenant_portal.payments import providers as _payment_providers
from tenant_portal.communications import services as _communications
from network.services import provisioning as _provisioning


for _module in (_shared, _payment_providers, _communications, _provisioning):
    globals().update(
        {
            name: value
            for name, value in vars(_module).items()
            if not name.startswith("__")
        }
    )

