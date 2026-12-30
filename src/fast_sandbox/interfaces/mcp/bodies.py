"""Limits on large request bodies, which take many times their size once parsed.

A body is read and parsed before anything else can limit the caller, and is kept until the
response is sent. So few large ones are handled at a time, none made of countless values, and only
for the tools that carry file content. A large body is received into a temporary file and takes a
place shared with others only when it is complete, so that a slow sender holds up only itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import tempfile
from collections import defaultdict
from collections.abc import AsyncIterator

from starlette.types import Message, Receive

from fast_sandbox.core.errors import InvalidArgument, QuotaExceeded, TooLarge
from fast_sandbox.services.concurrency import acquire_within

LARGE_BYTES = 1024 * 1024
LARGE_PER_TENANT = 2
LARGE_TOTAL = 4
WAIT_SECONDS = 10.0
# For the rest of a large body to arrive, which bounds how long its temporary file is kept.
READ_SECONDS = 60.0
# Objects, arrays and members: far more than any tool call has.
MAX_VALUES = 100_000
CONTENT_TOOLS = frozenset({"write_file", "edit_file"})  # the only ones that may send more
# A string, or what comes before one more value. A string without its closing quote takes the rest
# of the body: otherwise the search would start again at every later quote and read to the end each
# time, which takes hours for one request.
_TOKEN = re.compile(rb'"(?:[^"\\]++|\\.)*+(?:"|\\?\Z)|[,{\[]', re.DOTALL)
_QUOTE = ord('"')


def count_values(body: bytes) -> int:
    """About how many JSON values ``body`` holds: the separators outside its strings.

    One token at a time, so that no copy of the body is made, and no further than the limit.
    """
    values = strings = 0
    for match in _TOKEN.finditer(body):
        if body[match.start()] == _QUOTE:  # not match[0], which would copy a long string
            strings += 1
        else:
            values += 1
        # A value has a key at most, so more strings than this cannot be JSON.
        if values > MAX_VALUES or strings > 2 * MAX_VALUES + 2:
            return MAX_VALUES + 1
    return values


def carries_content(body: bytes) -> bool:
    """Whether ``body`` calls a tool that has a reason to be large."""
    try:
        message = json.loads(body.decode("utf-8"))
        return message["method"] == "tools/call" and message["params"]["name"] in CONTENT_TOOLS
    except (ValueError, RecursionError, KeyError, TypeError):
        return False


class Bodies:
    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self._total = asyncio.Semaphore(LARGE_TOTAL)
        self._tenants: defaultdict[str, asyncio.Semaphore] = defaultdict(
            lambda: asyncio.Semaphore(LARGE_PER_TENANT)
        )

    @contextlib.asynccontextmanager
    async def admit(self, tenant: str, receive: Receive) -> AsyncIterator[Receive]:
        """Read the body and give a ``receive`` that replays it. Held until the block ends."""
        held: list[asyncio.Semaphore] = []
        try:
            data = await self._receive(tenant, receive, held)
            large = len(data) > LARGE_BYTES
            # Every value takes at least one byte.
            if len(data) > MAX_VALUES and await asyncio.to_thread(count_values, data) > MAX_VALUES:
                raise InvalidArgument(f"a request may hold at most {MAX_VALUES} JSON values")
            if large and not await asyncio.to_thread(carries_content, data):
                raise TooLarge(
                    f"only {' and '.join(sorted(CONTENT_TOOLS))} requests may exceed "
                    f"{LARGE_BYTES} bytes"
                )
            replay: list[Message] = [{"type": "http.request", "body": data, "more_body": False}]
            del data

            async def again() -> Message:
                return replay.pop() if replay else await receive()

            yield again
        finally:
            for semaphore in reversed(held):
                semaphore.release()

    async def _receive(self, tenant: str, receive: Receive, held: list[asyncio.Semaphore]) -> bytes:
        size = 0
        more = True
        deadline: float | None = None
        with tempfile.SpooledTemporaryFile(max_size=LARGE_BYTES) as spool:
            while more:
                try:
                    async with asyncio.timeout_at(deadline):
                        message = await receive()
                except TimeoutError:
                    raise InvalidArgument("the request body took too long to arrive") from None
                if message["type"] != "http.request":
                    break  # the client went away
                chunk = message.get("body", b"")
                more = message.get("more_body", False)
                size += len(chunk)
                if size > self.max_bytes:
                    raise TooLarge(f"send at most {self.max_bytes} bytes")
                if size > LARGE_BYTES and not held:
                    await self._acquire(self._tenants[tenant], held)  # before reading the rest
                    deadline = asyncio.get_running_loop().time() + READ_SECONDS
                spool.write(chunk)
            if size > LARGE_BYTES:
                await self._acquire(self._total, held)  # complete: now it takes memory
            spool.seek(0)
            return spool.read()

    async def _acquire(self, semaphore: asyncio.Semaphore, held: list[asyncio.Semaphore]) -> None:
        try:
            await acquire_within(WAIT_SECONDS, (semaphore,), held)
        except TimeoutError:
            raise QuotaExceeded("too many large requests are being handled; try again") from None
