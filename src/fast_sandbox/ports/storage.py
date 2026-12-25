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


class TokenRepository(Protocol):
    async def add(self, token: AccessToken, secret_hash: str) -> None: ...
    async def find_by_hash(self, secret_hash: str) -> AccessToken | None: ...
    async def list_for(self, username: str) -> list[AccessToken]: ...
    async def revoke(self, username: str, token_id: str, at: int) -> bool: ...
    async def touch(self, token_id: str, at: int) -> None: ...


class SessionRepository(Protocol):
    async def add(self, id_hash: str, session: UiSession) -> None: ...
    async def get(self, id_hash: str) -> UiSession | None: ...
    async def delete(self, id_hash: str) -> None: ...
    async def purge_expired(self, now: int) -> None: ...


class PlaceholderRepository(Protocol):
    async def add(self, tenant: str, placeholder: Placeholder) -> None: ...
    async def list_for(self, tenant: str) -> list[Placeholder]: ...
    async def remove(self, tenant: str, path: str) -> None: ...
