"""Compatibility alias; use :mod:`tenant_portal.communications.services`."""

import sys

from tenant_portal.communications import services as _services

sys.modules[__name__] = _services
