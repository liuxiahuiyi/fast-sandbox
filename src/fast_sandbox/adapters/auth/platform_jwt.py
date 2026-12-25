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
MAX_LIFETIME = 300


class PlatformJwtVerifier:
    def __init__(self, issuer: str, jwks: str, audience: str) -> None:
        self._issuer = issuer
        self._audience = audience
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
        except (jwt.PyJWTError, OSError, json.JSONDecodeError) as error:
            log.info("platform token rejected: %s", error)
            raise Unauthenticated("invalid token") from None
        if claims["exp"] - time.time() > MAX_LIFETIME + LEEWAY:
            raise Unauthenticated("token lifetime is too long")
        scope = claims.get("scope", "")
        if isinstance(scope, str):
            scope = scope.split()
        if not isinstance(scope, list):
            raise Unauthenticated("scope must be a string or a list")
        scopes = [str(s) for s in scope]
        actor = claims.get("act")
        if isinstance(actor, dict):
            actor = actor.get("sub")
        return VerifiedToken(str(claims["sub"]), frozenset(scopes), str(actor) if actor else None)
