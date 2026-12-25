"""UI login ports. A provider either redirects to an IdP or reads a trusted header."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class LoginRedirect:
    url: str
    # Kept in a short-lived cookie and handed back to ``complete``.
    state: dict[str, str] = field(default_factory=dict)


class IdentityProvider(Protocol):
    """Providers that authenticate every request from headers set by a proxy."""

    async def from_headers(self, headers: Mapping[str, str]) -> str | None:
        """Return the username, or None if a redirect is needed or the header is absent."""
        ...


@runtime_checkable
class RedirectIdentityProvider(IdentityProvider, Protocol):
    async def begin(self, redirect_uri: str) -> LoginRedirect: ...

    async def complete(
        self, query: Mapping[str, str], state: Mapping[str, str], redirect_uri: str
    ) -> str:
        """Return the authenticated username or raise ``Unauthenticated``."""
        ...


@dataclass(frozen=True)
class VerifiedToken:
    username: str
    scopes: frozenset[str]
    actor: str | None = None


class BearerVerifier(Protocol):
    """Verify a token signed by the agent platform."""

    async def verify(self, token: str) -> VerifiedToken:
        """Raise ``Unauthenticated`` if the token is not acceptable."""
        ...
