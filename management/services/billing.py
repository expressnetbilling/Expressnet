"""Legacy module alias for payment provider services.

New code must import from :mod:`tenant_portal.payments.providers`.  Assigning the
module object, rather than copying its names, preserves monkey-patching and
private helper compatibility for deployed tasks and external integrations.
"""

import sys

from tenant_portal.payments import providers as _providers

sys.modules[__name__] = _providers
