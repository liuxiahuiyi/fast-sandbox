"""Receiving uploads.

An upload is written to temporary disk before it is used, and a sender can be as slow as it likes.
So only a few are received at a time, and one that stops sending, or sends too slowly, is given
up.
"""

from __future__ import annotations

import asyncio
import contextlib
import tempfile
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import IO

from starlette.requests import Request
from starlette.types import Message, Receive

from fast_sandbox.core.errors import InvalidArgument, QuotaExceeded, TooLarge
from fast_sandbox.core.identity import Principal
from fast_sandbox.services.concurrency import acquire_within

UPLOADS_PER_TENANT = 4  # being received or stored at the same time; more wait their turn
UPLOADS_TOTAL = 32
WAIT_SECONDS = 60.0
IDLE_SECONDS = 60.0  # without a byte: the sender is gone, or holds a place for nothing
GRACE_SECONDS = 60.0  # after which the whole upload has to have kept up on average
MIN_BYTES_PER_SECOND = 16 * 1024
_MEMORY_BYTES = 8 * 1024 * 1024  # larger uploads go to disk


class _Pace:
    """Waits for the parts of one upload, as long as it keeps coming fast enough."""

    def __init__(self) -> None:
        self._started = asyncio.get_running_loop().time()
        self._received = 0

    async def next[T](self, arriving: Awaitable[T], size: Callable[[T], int]) -> T:
        allowed = GRACE_SECONDS + self._received / MIN_BYTES_PER_SECOND
        left = self._started + allowed - asyncio.get_running_loop().time()
        try:
            async with asyncio.timeout(max(0.0, min(IDLE_SECONDS, left))):
                part = await arriving
        except TimeoutError:
            problem = "stopped arriving" if left >= IDLE_SECONDS else "is too slow"
            raise InvalidArgument(f"the upload {problem}") from None
        self._received += size(part)
        return part


def paced(receive: Receive) -> Receive:
    """``receive`` of a request body that is read by someone else, such as the form parser."""
    pace = _Pace()

    async def arriving() -> Message:
        return await pace.next(receive(), lambda message: len(message.get("body", b"")))

    return arriving


class Uploads:
    def __init__(self) -> None:
        self._total = asyncio.Semaphore(UPLOADS_TOTAL)
        self._tenants: defaultdict[str, asyncio.Semaphore] = defaultdict(
            lambda: asyncio.Semaphore(UPLOADS_PER_TENANT)
        )

    @contextlib.asynccontextmanager
    async def place(self, who: Principal) -> AsyncIterator[None]:
        """One of the limited number of uploads that are handled at a time."""
        held: list[asyncio.Semaphore] = []
        try:
            try:
                # The tenant's own places first: waiting for them must not take a shared one.
                places = (self._tenants[who.tenant], self._total)
                await acquire_within(WAIT_SECONDS, places, held)
            except TimeoutError:
                raise QuotaExceeded("too many uploads at once; try again later") from None
            yield
        finally:
            for semaphore in held:
                semaphore.release()

    @contextlib.asynccontextmanager
    async def receive(
        self, who: Principal, request: Request, limit: int
    ) -> AsyncIterator[IO[bytes]]:
        """The body of ``request`` as a file, ready to be read. Held until the block ends."""
        async with self.place(who):
            with tempfile.SpooledTemporaryFile(max_size=_MEMORY_BYTES) as spool:
                await _read_into(spool, request, limit)
                spool.seek(0)
                yield spool


async def _read_into(spool: IO[bytes], request: Request, limit: int) -> None:
    size = 0
    pace = _Pace()
    chunks = request.stream().__aiter__()
    while True:
        chunk = await pace.next(anext(chunks, None), lambda part: len(part or b""))
        if chunk is None:
            return
        size += len(chunk)
        if size > limit:
            raise TooLarge(f"send at most {limit} bytes")
        await asyncio.to_thread(spool.write, chunk)
