"""An authenticating proxy that forwards a signed JWT in a request header."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path

import jwt

from fast_sandbox.adapters.auth.jwt_common import ALGORITHMS, LEEWAY
from fast_sandbox.core.errors import Unauthenticated

log = logging.getLogger(__name__)


class ProxyJwtProvider:
    def __init__(self, header: str, public_key_file: Path, user_claim: str) -> None:
        self._header = header.lower()
        self._key = public_key_file.read_text(encoding="utf-8")
        self._claim = user_claim

    async def from_headers(self, headers: Mapping[str, str]) -> str | None:
        value = headers.get(self._header)
        if not value:
            return None
        try:
            claims = jwt.decode(
                value.removeprefix("Bearer "),
                self._key,
                algorithms=ALGORITHMS,
                leeway=LEEWAY,
                options={"require": ["exp"], "verify_aud": False},
            )
            return str(claims[self._claim])
        except (jwt.PyJWTError, KeyError) as error:
            log.warning("proxy token rejected: %s", error)
            raise Unauthenticated("invalid proxy token") from None
