from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

import jwt

log = logging.getLogger(__name__)
ALGORITHMS = ["RS256", "ES256"]
LEEWAY = 60


class KeySet:
    """Public keys from a JWKS URL (cached) or a local JWKS file.

    A URL is fetched again after ``LIFESPAN`` seconds, so a key that was removed there stops
    being accepted, or for an unknown key id, so a new key is picked up. Anyone can send a token
    with a made-up key id, so there is one fetch at a time and at most one per ``COOLDOWN``,
    whether it succeeds or not.
    """

    LIFESPAN = 300.0
    COOLDOWN = 10.0

    def __init__(self, source: str) -> None:
        self._client: jwt.PyJWKClient | None = None
        self._file: Path | None = None
        if source.startswith(("http://", "https://")):
            self._client = jwt.PyJWKClient(source, cache_jwk_set=False, timeout=10)
        else:
            self._file = Path(source)
        self._cached: dict[str | None, Any] = {}
        self._fetched = self._attempted = float("-inf")
        self._lock = asyncio.Lock()

    async def key_for(self, token: str) -> Any:
        """Raise ``jwt.PyJWTError`` or ``OSError`` when no key matches."""
        kid = jwt.get_unverified_header(token).get("kid")
        if self._client:
            return await self._remote(self._client, kid)
        assert self._file is not None  # noqa: S101
        keys = jwt.PyJWKSet.from_dict(json.loads(self._file.read_text(encoding="utf-8")))
        for key in keys.keys:
            if key.key_id == kid or (kid is None and len(keys.keys) == 1):
                return key.key
        raise jwt.InvalidKeyError("unknown key id")

    async def _remote(self, client: jwt.PyJWKClient, kid: Any) -> Any:
        if kid not in self._cached or self._expired():
            async with self._lock:  # whoever waited here finds the work already done
                wanted = kid not in self._cached or self._expired()
                if wanted and time.monotonic() - self._attempted >= self.COOLDOWN:
                    await self._fetch(client)
        if kid not in self._cached or self._expired():
            raise jwt.PyJWKClientError("no usable signing key")
        return self._cached[kid]

    def _expired(self) -> bool:
        return time.monotonic() - self._fetched >= self.LIFESPAN

    async def _fetch(self, client: jwt.PyJWKClient) -> None:
        self._attempted = time.monotonic()
        try:
            keys = await asyncio.to_thread(client.get_jwk_set)
        except Exception as error:  # unreachable, not JSON, no usable key
            log.warning("cannot fetch %s: %s", client.uri, error)
            return
        usable = [k for k in keys.keys if k.public_key_use in ("sig", None)]
        self._cached = {k.key_id: k.key for k in usable if k.key_id}
        if len(usable) == 1:  # as with a file: a token need not name the only key
            self._cached[None] = usable[0].key
        self._fetched = time.monotonic()
