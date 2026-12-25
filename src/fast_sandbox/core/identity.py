"""Principals, scopes and tenant names."""

from __future__ import annotations

import re
from dataclasses import dataclass

from fast_sandbox.core.errors import PermissionDenied, Unauthenticated

SCOPE_READ = "sandbox:files.read"
SCOPE_WRITE = "sandbox:files.write"
SCOPE_EXECUTE = "sandbox:execute"
ALL_SCOPES = frozenset({SCOPE_READ, SCOPE_WRITE, SCOPE_EXECUTE})

_TENANT = re.compile(r"[a-z][a-z0-9_-]{0,62}")


@dataclass(frozen=True)
class Principal:
    username: str
    tenant: str
    scopes: frozenset[str]
    channel: str  # "pat" | "platform" | "ui"
    actor: str | None = None
    admin: bool = False

    def require(self, scope: str) -> None:
        if scope not in self.scopes:
            raise PermissionDenied(f"missing scope {scope}")


def is_tenant_name(name: str) -> bool:
    return _TENANT.fullmatch(name) is not None


def tenant_for(username: str, configured: str) -> str:
    """Map an authenticated username to a tenant. ``configured`` is a fixed name or "dynamic"."""
    name = username if configured == "dynamic" else configured
    if not is_tenant_name(name):
        raise Unauthenticated("this user name cannot be used as a tenant name")
    return name
