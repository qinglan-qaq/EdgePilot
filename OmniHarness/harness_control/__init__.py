"""Harness control plane (spec §10.2).

``HarnessControlService`` owns run lifecycle, one runtime per run/workspace,
and trace lifecycle.  ``create_app`` exposes the HTTP contract; production
wiring lives in :mod:`harness_control.production` (Phase 5 Task 3).
"""

from .app import create_app
from .models import CreateRunRequest, RunView
from .service import HarnessControlService

__all__ = [
    "CreateRunRequest",
    "HarnessControlService",
    "RunView",
    "create_app",
]
