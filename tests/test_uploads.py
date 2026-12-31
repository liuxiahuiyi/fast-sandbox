"""Receiving uploads: only a few at a time, and none that stops arriving."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from fast_sandbox.core import errors
from fast_sandbox.interfaces import receiving
from tests.support.files import ALICE, BOB


class Body:
    """A request whose body arrives in ``chunks``, then ends or stalls."""

    def __init__(self, *chunks: bytes, stall: bool = False) -> None:
        self.chunks, self.stall = chunks, stall
        self.read = 0

    async def stream(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            self.read += 1
            yield chunk
        if self.stall:
            await asyncio.sleep(3600)


async def take(uploads: receiving.Uploads, who: Any, body: Body, limit: int = 100) -> bytes:
    async with uploads.receive(who, body, limit) as spool:  # type: ignore[arg-type]
        return spool.read()


def free(uploads: receiving.Uploads, tenant: str = "alice") -> tuple[int, int]:
    return uploads._tenants[tenant]._value, uploads._total._value


ALL_FREE = (receiving.UPLOADS_PER_TENANT, receiving.UPLOADS_TOTAL)


@pytest.mark.parametrize(("size", "fits"), [(9, True), (10, True), (11, False)])
def test_the_size_is_limited(size: int, fits: bool) -> None:
    async def scenario() -> None:
        uploads = receiving.Uploads()
        body = Body(b"x" * 5, b"x" * (size - 5))
        if fits:
            assert await take(uploads, ALICE, body, 10) == b"x" * size
        else:
            with pytest.raises(errors.TooLarge):
                await take(uploads, ALICE, body, 10)
        assert free(uploads) == ALL_FREE

    asyncio.run(scenario())


def test_an_upload_that_stops_arriving_is_given_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(receiving, "IDLE_SECONDS", 0.2)

    async def scenario() -> None:
        uploads = receiving.Uploads()
        with pytest.raises(errors.InvalidArgument, match="stopped arriving"):
            await asyncio.wait_for(take(uploads, ALICE, Body(b"x", stall=True)), 5)
        assert free(uploads) == ALL_FREE

        async def alive() -> AsyncIterator[bytes]:  # slow, but each chunk is in time
            for _ in range(4):
                await asyncio.sleep(0.1)
                yield b"x"

        body = Body()
        body.stream = alive  # type: ignore[method-assign]
        assert await take(uploads, ALICE, body) == b"xxxx"

    asyncio.run(scenario())


def test_more_uploads_wait_their_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(receiving, "UPLOADS_PER_TENANT", 2)
    monkeypatch.setattr(receiving, "UPLOADS_TOTAL", 3)
    monkeypatch.setattr(receiving, "WAIT_SECONDS", 0.2)

    async def scenario() -> None:
        uploads = receiving.Uploads()
        stalled = [asyncio.create_task(take(uploads, ALICE, Body(stall=True))) for _ in range(2)]
        await asyncio.sleep(0.05)
        waiting = Body(b"later")
        with pytest.raises(errors.QuotaExceeded, match="too many uploads"):
            await take(uploads, ALICE, waiting)
        assert waiting.read == 0  # nothing is read before there is a place
        # A tenant waiting for its own places takes none of the shared ones.
        assert await take(uploads, BOB, Body(b"bob")) == b"bob"
        third = asyncio.create_task(take(uploads, BOB, Body(stall=True)))
        await asyncio.sleep(0.05)
        with pytest.raises(errors.QuotaExceeded):  # all places are taken
            await take(uploads, BOB, Body(b"x"))
        queued = asyncio.create_task(take(uploads, ALICE, Body(b"queued")))
        await asyncio.sleep(0.05)
        stalled[0].cancel()
        assert await asyncio.wait_for(queued, 5) == b"queued"
        for task in (stalled[1], third):
            task.cancel()
        await asyncio.gather(*stalled, third, return_exceptions=True)
        assert free(uploads) == (2, 3) and free(uploads, "bob") == (2, 3)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("pause", "chunk", "fast_enough"),
    [(0.05, 100, True), (0.1, 1, False), (0.3, 100, False)],
)
def test_an_upload_has_to_keep_up_on_average(
    monkeypatch: pytest.MonkeyPatch, pause: float, chunk: int, fast_enough: bool
) -> None:
    """After a grace period, a trickle holds a place no longer than its bytes earn."""
    monkeypatch.setattr(receiving, "GRACE_SECONDS", 0.2)
    monkeypatch.setattr(receiving, "MIN_BYTES_PER_SECOND", 200)

    async def scenario() -> None:
        uploads = receiving.Uploads()
        body = Body()

        async def chunks() -> AsyncIterator[bytes]:
            for _ in range(8):
                await asyncio.sleep(pause)
                yield b"x" * chunk

        body.stream = chunks  # type: ignore[method-assign]
        if fast_enough:
            assert len(await take(uploads, ALICE, body, 10_000)) == 8 * chunk
        else:
            with pytest.raises(errors.InvalidArgument, match="too slow"):
                await asyncio.wait_for(take(uploads, ALICE, body, 10_000), 5)
        assert free(uploads) == ALL_FREE

    asyncio.run(scenario())
