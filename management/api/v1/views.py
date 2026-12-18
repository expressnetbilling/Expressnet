"""Compatibility alias; use :mod:`tenant_portal.api.v1.views` instead."""

import sys

from tenant_portal.api.v1 import views as _views

sys.modules[__name__] = _views
