"""Receiving uploads.

An upload is written to temporary disk before it is used, and a sender can be as slow as it likes.
So only a few are received at a time, and one that stops sending is given up.
"""

from __future__ import annotations

import asyncio
import contextlib
import tempfile
from collections import defaultdict
from collections.abc import AsyncIterator
from typing import IO

from starlette.requests import Request

from fast_sandbox.core.errors import InvalidArgument, QuotaExceeded, TooLarge
from fast_sandbox.core.identity import Principal
from fast_sandbox.services.concurrency import acquire_within

UPLOADS_PER_TENANT = 4  # being received or stored at the same time; more wait their turn
UPLOADS_TOTAL = 32
WAIT_SECONDS = 60.0
IDLE_SECONDS = 60.0  # without a byte: the sender is gone, or holds a place for nothing
_MEMORY_BYTES = 8 * 1024 * 1024  # larger uploads go to disk


class Uploads:
    def __init__(self) -> None:
        self._total = asyncio.Semaphore(UPLOADS_TOTAL)
        self._tenants: defaultdict[str, asyncio.Semaphore] = defaultdict(
            lambda: asyncio.Semaphore(UPLOADS_PER_TENANT)
        )

    @contextlib.asynccontextmanager
    async def receive(
        self, who: Principal, request: Request, limit: int
    ) -> AsyncIterator[IO[bytes]]:
        """The body of ``request`` as a file, ready to be read. Held until the block ends."""
        held: list[asyncio.Semaphore] = []
        try:
            try:
                # The tenant's own places first: waiting for them must not take a shared one.
                places = (self._tenants[who.tenant], self._total)
                await acquire_within(WAIT_SECONDS, places, held)
            except TimeoutError:
                raise QuotaExceeded("too many uploads at once; try again later") from None
            with tempfile.SpooledTemporaryFile(max_size=_MEMORY_BYTES) as spool:
                await _read_into(spool, request, limit)
                spool.seek(0)
                yield spool
        finally:
            for semaphore in held:
                semaphore.release()


async def _read_into(spool: IO[bytes], request: Request, limit: int) -> None:
    size = 0
    chunks = request.stream().__aiter__()
    while True:
        try:
            async with asyncio.timeout(IDLE_SECONDS):
                chunk = await anext(chunks, None)
        except TimeoutError:
            raise InvalidArgument("the upload stopped arriving") from None
        if chunk is None:
            return
        size += len(chunk)
        if size > limit:
            raise TooLarge(f"send at most {limit} bytes")
        await asyncio.to_thread(spool.write, chunk)
