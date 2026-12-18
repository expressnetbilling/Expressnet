"""Compatibility alias; use :mod:`tenant_portal.api.v1.urls` instead."""

import sys

from tenant_portal.api.v1 import urls as _urls

sys.modules[__name__] = _urls
