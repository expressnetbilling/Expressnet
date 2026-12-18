"""Legacy module alias for payment provider services.

New code must import from :mod:`management.payments.providers`.  Assigning the
module object, rather than copying its names, preserves monkey-patching and
private helper compatibility for deployed tasks and external integrations.
"""

import sys

from management.payments import providers as _providers

sys.modules[__name__] = _providers
