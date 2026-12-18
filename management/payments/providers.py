"""Compatibility alias; use :mod:`tenant_portal.payments.providers` instead."""

import sys

from tenant_portal.payments import providers as _providers

sys.modules[__name__] = _providers
