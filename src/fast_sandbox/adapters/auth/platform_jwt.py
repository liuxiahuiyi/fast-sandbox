"""Short-lived JWTs signed by the agent platform."""

from __future__ import annotations

import json
import logging
import time

import jwt

from fast_sandbox.adapters.auth.jwt_common import ALGORITHMS, LEEWAY, KeySet
from fast_sandbox.core.errors import Unauthenticated
from fast_sandbox.ports.identity import VerifiedToken

log = logging.getLogger(__name__)


class PlatformJwtVerifier:
    """Checks the standard claims, then reads the user from ``user_claim``.

    Which claim names the user, how long a token may live and what a token without
    a scope claim may do differ between platforms, so they are options.
    """

    def __init__(
        self,
        issuer: str,
        jwks: str,
        audience: str,
        *,
        user_claims: tuple[str, ...] = ("sub",),
        max_lifetime: int = 300,
        default_scopes: frozenset[str] = frozenset(),
        actor_claim: str = "act",
    ) -> None:
        self._issuer = issuer
        self._audience = audience
        self._user_claims = user_claims
        self._max_lifetime = max_lifetime
        self._default_scopes = default_scopes
        self._actor_claim = actor_claim
        self._keys = KeySet(jwks)

    async def verify(self, token: str) -> VerifiedToken:
        try:
            claims = jwt.decode(
                token,
                await self._keys.key_for(token),
                algorithms=ALGORITHMS,
                audience=self._audience,
                issuer=self._issuer,
                leeway=LEEWAY,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        # TypeError: the token names an algorithm that does not fit the key.
        except (jwt.PyJWTError, OSError, TypeError, json.JSONDecodeError) as error:
            log.info("platform token rejected: %s", error)
            raise Unauthenticated("invalid token") from None
        if claims["exp"] - time.time() > self._max_lifetime + LEEWAY:
            raise Unauthenticated("token lifetime is too long")
        # A claim that is present but unusable is an error: never fall back to another identity.
        name = next((c for c in self._user_claims if c in claims), None)
        username = claims.get(name) if name else None
        if not isinstance(username, str) or not username:
            wanted = name or ", ".join(self._user_claims)
            raise Unauthenticated(f"token has no usable {wanted} claim")
        if "scope" in claims:
            scope = claims["scope"]
            if isinstance(scope, str):
                scope = scope.split()
            if not isinstance(scope, list):
                raise Unauthenticated("scope must be a string or a list")
            scopes = frozenset(str(s) for s in scope)
        else:
            scopes = self._default_scopes
        actor = claims.get(self._actor_claim)
        if isinstance(actor, dict):
            actor = actor.get("sub")
        return VerifiedToken(username, frozenset(scopes), str(actor) if actor else None)
