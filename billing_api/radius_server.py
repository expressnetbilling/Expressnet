"""Compatibility import for the RADIUS service.

The canonical RADIUS and RadSec server now lives in ``network.radius.server``.
This module remains so installations using the historic import path continue
to work during the transition.
"""

from network.radius.server import *  # noqa: F401,F403
