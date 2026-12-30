"""Persistence ports. Implementations must not leak database specifics."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class AccessToken:
    id: str
    username: str
    name: str
    scopes: frozenset[str]
    created_at: int
    expires_at: int
    revoked_at: int | None = None
    last_used_at: int | None = None


@dataclass(frozen=True)
class UiSession:
    username: str
    csrf_token: str
    expires_at: int


@dataclass(frozen=True)
class Placeholder:
    path: str  # virtual path inside the tenant root
    kind: str  # "dir" | "file"


@dataclass(frozen=True)
class Project:
    name: str
    auto_join: bool  # may any signed-in user become a member by using it
    created_by: str
    created_at: int


ROLE_ADMIN = "admin"
ROLE_MEMBER = "member"
ROLES = (ROLE_ADMIN, ROLE_MEMBER)


class ProjectRepository(Protocol):
    async def create(self, project: Project) -> bool:
        """Store a project and make its creator administrator. False if the name is taken."""
        ...

    async def get(self, name: str) -> Project | None: ...
    async def list_all(self) -> list[Project]: ...
    async def memberships(self, username: str) -> dict[str, str]:
        """Project name to role."""
        ...

    async def count_created_by(self, username: str) -> int: ...
    async def set_auto_join(self, name: str, auto_join: bool) -> None: ...
    async def delete(self, name: str) -> None: ...
    async def role(self, project: str, username: str) -> str | None: ...
    async def members(self, project: str) -> dict[str, str]:
        """User name to role."""
        ...

    async def set_role(self, project: str, username: str, role: str) -> None: ...
    async def remove_member(self, project: str, username: str) -> None: ...


class TokenRepository(Protocol):
    async def add(self, token: AccessToken, secret_hash: str) -> None: ...
    async def find_by_hash(self, secret_hash: str) -> AccessToken | None: ...
    async def list_for(self, username: str) -> list[AccessToken]: ...
    async def count_active(self, username: str, now: int) -> int: ...
    async def purge(self, username: str, before: int, now: int, keep: int) -> None:
        """Delete the user's unusable tokens that ended before ``before``, and all but the
        ``keep`` most recently ended of the rest."""
        ...

    async def revoke(self, username: str, token_id: str, at: int) -> bool: ...
    async def touch(self, token_id: str, at: int) -> None: ...


class SessionRepository(Protocol):
    async def add(self, id_hash: str, session: UiSession) -> None: ...
    async def get(self, id_hash: str) -> UiSession | None: ...
    async def delete(self, id_hash: str) -> None: ...
    async def purge_expired(self, now: int) -> None: ...


class PlaceholderRepository(Protocol):
    """Mount points the service created. ``project`` is "" for those in a tenant's HOME."""

    async def add(self, tenant: str, project: str, placeholder: Placeholder) -> None: ...
    async def list_for(self, tenant: str, project: str) -> list[Placeholder]: ...
    async def remove(self, tenant: str, project: str, path: str) -> None: ...
    async def remove_project(self, project: str) -> None: ...
