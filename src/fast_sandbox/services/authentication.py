"""Turn a credential into a Principal: access tokens, platform tokens and UI sessions."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import time
import uuid
from collections import defaultdict

from fast_sandbox.core.errors import InvalidArgument, NotFound, Unauthenticated
from fast_sandbox.core.identity import ALL_SCOPES, Principal, tenant_for
from fast_sandbox.ports.identity import BearerVerifier
from fast_sandbox.ports.storage import AccessToken, SessionRepository, TokenRepository, UiSession

TOKEN_PREFIX = "fsb_"  # noqa: S105 - public prefix, not a secret
DEFAULT_DAYS = 90
MAX_DAYS = 365
MAX_TOKENS_PER_USER = 20
# Stored as the expiry of a token that never expires (9999-12-31 23:59:59 UTC).
NEVER = 253402300799


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


class TokenService:
    def __init__(self, tokens: TokenRepository, *, allow_never: bool = False) -> None:
        self._tokens = tokens
        self.allow_never = allow_never
        self._creating: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def create(
        self, username: str, name: str, scopes: frozenset[str], days: int | None = DEFAULT_DAYS
    ) -> tuple[str, AccessToken]:
        """Return the secret (shown once) and its record. ``days=None`` never expires."""
        name = name.strip()
        if not 1 <= len(name) <= 128:
            raise InvalidArgument("name must be 1 to 128 characters")
        if not scopes or not scopes <= ALL_SCOPES:
            raise InvalidArgument(f"scopes must be chosen from: {', '.join(sorted(ALL_SCOPES))}")
        if days is None and not self.allow_never:
            raise InvalidArgument("tokens that never expire are disabled (auth.pat_allow_never)")
        if days is not None and not 1 <= days <= MAX_DAYS:
            raise InvalidArgument(f"expiry must be 1 to {MAX_DAYS} days")
        # Counting and adding must not interleave, or parallel requests pass the limit together.
        async with self._creating[username]:
            now = int(time.time())
            existing = await self._tokens.list_for(username)
            if (
                sum(t.revoked_at is None and t.expires_at > now for t in existing)
                >= MAX_TOKENS_PER_USER
            ):
                raise InvalidArgument("too many active tokens; revoke one first")
            secret = TOKEN_PREFIX + secrets.token_urlsafe(32)
            expires = NEVER if days is None else now + days * 86400
            record = AccessToken(uuid.uuid4().hex, username, name, scopes, now, expires)
            await self._tokens.add(record, _hash(secret))
            return secret, record

    async def list(self, username: str) -> list[AccessToken]:
        return await self._tokens.list_for(username)

    async def revoke(self, username: str, token_id: str) -> None:
        if not await self._tokens.revoke(username, token_id, int(time.time())):
            raise NotFound("no such token")

    async def verify(self, secret: str) -> AccessToken:
        record = await self._tokens.find_by_hash(_hash(secret))
        now = int(time.time())
        if record is None or record.revoked_at is not None or record.expires_at <= now:
            raise Unauthenticated("invalid, expired or revoked token")
        if now - (record.last_used_at or 0) > 60:
            await self._tokens.touch(record.id, now)
        return record


class BearerAuthenticator:
    def __init__(
        self,
        tokens: TokenService,
        platform: BearerVerifier | None,
        tenant: str,
        admins: frozenset[str] = frozenset(),
    ) -> None:
        self._admins = admins
        self._tokens = tokens
        self._platform = platform
        self._tenant = tenant

    async def authenticate(self, credential: str) -> Principal:
        if credential.startswith(TOKEN_PREFIX):
            token = await self._tokens.verify(credential)
            return self._principal(token.username, token.scopes, "pat", None)
        if self._platform is None:
            raise Unauthenticated("unknown credential")
        verified = await self._platform.verify(credential)
        return self._principal(verified.username, verified.scopes, "platform", verified.actor)

    def _principal(
        self, username: str, scopes: frozenset[str], channel: str, actor: str | None
    ) -> Principal:
        tenant = tenant_for(username, self._tenant)
        # A platform can sign any user name, so its tokens never carry the admin role.
        admin = channel == "pat" and username in self._admins
        return Principal(username, tenant, scopes & ALL_SCOPES, channel, actor, admin)


class SessionService:
    def __init__(
        self,
        sessions: SessionRepository,
        tenant: str,
        ttl_seconds: int = 3600,
        admins: frozenset[str] = frozenset(),
    ) -> None:
        self._admins = admins
        self._sessions = sessions
        self._tenant = tenant
        self.ttl_seconds = ttl_seconds

    async def create(self, username: str) -> str:
        tenant_for(username, self._tenant)  # refuse names that cannot be a tenant
        now = int(time.time())
        await self._sessions.purge_expired(now)
        session_id = secrets.token_urlsafe(32)
        session = UiSession(username, secrets.token_urlsafe(32), now + self.ttl_seconds)
        await self._sessions.add(_hash(session_id), session)
        return session_id

    async def resolve(self, session_id: str) -> tuple[Principal, str]:
        """Return the principal and the CSRF token of a live session."""
        session = await self._sessions.get(_hash(session_id)) if session_id else None
        if session is None or session.expires_at <= time.time():
            raise Unauthenticated("not logged in")
        tenant = tenant_for(session.username, self._tenant)
        who = Principal(
            session.username, tenant, ALL_SCOPES, "ui", admin=session.username in self._admins
        )
        return who, session.csrf_token

    async def destroy(self, session_id: str) -> None:
        await self._sessions.delete(_hash(session_id))
