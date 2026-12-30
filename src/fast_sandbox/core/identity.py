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
    admin: bool = False  # system administrator
    project: str = ""  # set once the caller has entered a project
    project_id: int = 0  # which project of that name: a deleted name can be used again
    project_admin: bool = False

    def require(self, scope: str) -> None:
        if scope not in self.scopes:
            raise PermissionDenied(f"missing scope {scope}")


def is_tenant_name(name: str) -> bool:
    return _TENANT.fullmatch(name) is not None


def tenant_for(username: str) -> str:
    """The tenant of an authenticated user, which is also the name of their directories."""
    if not is_tenant_name(username):
        raise Unauthenticated("this user name cannot be used as a tenant name")
    return username
