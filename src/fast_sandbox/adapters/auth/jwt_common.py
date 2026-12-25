from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import jwt

ALGORITHMS = ["RS256", "ES256"]
LEEWAY = 60


class KeySet:
    """Public keys from a JWKS URL (cached) or a local JWKS file."""

    def __init__(self, source: str) -> None:
        self._client: jwt.PyJWKClient | None = None
        self._file: Path | None = None
        if source.startswith(("http://", "https://")):
            self._client = jwt.PyJWKClient(source, cache_keys=True, lifespan=300, timeout=10)
        else:
            self._file = Path(source)

    async def key_for(self, token: str) -> Any:
        """Raise ``jwt.PyJWTError`` or ``OSError`` when no key matches."""
        if self._client:
            client = self._client
            return (await asyncio.to_thread(client.get_signing_key_from_jwt, token)).key
        assert self._file is not None  # noqa: S101
        keys = jwt.PyJWKSet.from_dict(json.loads(self._file.read_text(encoding="utf-8")))
        kid = jwt.get_unverified_header(token).get("kid")
        for key in keys.keys:
            if key.key_id == kid or (kid is None and len(keys.keys) == 1):
                return key.key
        raise jwt.InvalidKeyError("unknown key id")
