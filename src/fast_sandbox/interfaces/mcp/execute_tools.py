"""The tool that runs commands."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

import anyio
from mcp.server.mcpserver import Context, MCPServer

from fast_sandbox.core.errors import ExecFailed
from fast_sandbox.interfaces.context import Services
from fast_sandbox.interfaces.mcp.common import PRIORITY, WRITE, call
from fast_sandbox.ports.sandbox import ExecResult

# How often a running command checks that its client is still there.
DISCONNECT_POLL_SECONDS = 0.5


async def _while_connected[T](ctx: Context[Any, Any], work: Coroutine[Any, Any, T]) -> T:
    """Await ``work``, cancelling it if the HTTP client goes away.

    Otherwise an abandoned command keeps running, and keeps its concurrency slot, until its
    timeout. The transport does not do this for JSON responses.
    """
    request = ctx.request_context.request
    task = asyncio.create_task(work)
    try:
        while not (await asyncio.wait({task}, timeout=DISCONNECT_POLL_SECONDS))[0]:
            if request is not None and await request.is_disconnected():
                raise ExecFailed("the client disconnected")
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            with anyio.CancelScope(shield=True):  # until the process is gone
                await asyncio.wait({task})


def register(server: MCPServer[Any], services: Services) -> None:
    @server.tool(
        annotations=WRITE,
        description=PRIORITY.format("runs shell commands")
        + "Run a shell command in an isolated sandbox whose root is your file tree.",
    )
    async def execute(
        command: str, ctx: Context[Any, Any], timeout: int | None = None, cwd: str = "/"
    ) -> ExecResult:
        async with call(services, ctx, "execute", {"command": command, "cwd": cwd}) as (
            who,
            record,
        ):
            running = services.execution.execute(who, command, timeout, cwd)
            result = await _while_connected(ctx, running)
            record.update(exit_code=result.exit_code, timed_out=result.timed_out)
            return result
