"""Running blocking work without giving up its place while it is still running."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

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
