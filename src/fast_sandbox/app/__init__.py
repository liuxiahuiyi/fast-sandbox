"""Composition root: builds services from the configuration and wires adapters to ports.

``server`` wires the server, ``identity`` chooses how callers are authenticated, ``storage``
opens the data directories and ``commands`` serves the local command line.
"""

from fast_sandbox.adapters.sandbox.runtime import CapabilityError
from fast_sandbox.app.commands import (
    create_project,
    create_token,
    skill_report,
    skill_roots,
    token_service,
)
from fast_sandbox.app.server import Application, create_application
from fast_sandbox.app.storage import service_home

__all__ = [
    "Application",
    "CapabilityError",
    "create_application",
    "create_project",
    "create_token",
    "service_home",
    "skill_report",
    "skill_roots",
    "token_service",
]
