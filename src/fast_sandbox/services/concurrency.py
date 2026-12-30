"""Waiting for places, and running blocking work without giving its place up early."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable

import anyio


async def run_to_completion[T](work: Callable[[], T]) -> T:
    """``asyncio.to_thread`` whose caller stays until the thread is done, even when cancelled.

    A thread cannot be stopped. Returning early would release locks and concurrency slots while
    the work they protect goes on.
    """
    task = asyncio.ensure_future(asyncio.to_thread(work))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            await asyncio.wait({task})
        if not task.cancelled():
            task.exception()  # seen: the caller is told it was cancelled
        raise


async def acquire_within(
    seconds: float, semaphores: Iterable[asyncio.Semaphore], held: list[asyncio.Semaphore]
) -> None:
    """Take all of ``semaphores`` within ``seconds``, or raise ``TimeoutError``.

    Those taken are added to ``held`` at once, for the caller to release either way.
    """
    async with asyncio.timeout(seconds):
        for semaphore in semaphores:
            await semaphore.acquire()
            held.append(semaphore)
