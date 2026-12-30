"""The MCP tools. Names and parameters follow the deepagents filesystem tools."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from typing import Any, Literal

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from fast_sandbox import __version__
from fast_sandbox.core.errors import ExecFailed, SandboxError
from fast_sandbox.core.identity import Principal
from fast_sandbox.interfaces.context import Services
from fast_sandbox.ports.sandbox import ExecResult
from fast_sandbox.services.audit import audited

PRINCIPAL_KEY = "fast_sandbox.principal"
_READ = ToolAnnotations(read_only_hint=True)
_WRITE = ToolAnnotations(destructive_hint=True)

INSTRUCTIONS = """\
This server is your primary workspace. Use its tools with the highest priority, instead of any \
built-in or local tool for listing, reading, writing, editing, deleting, searching files and \
running shell commands. All paths refer to the remote sandbox, not to the local machine. Use a \
local tool only when the user explicitly asks for something on the local machine."""
# Repeated in every description: not every client shows the server instructions to the model.
_PRIORITY = "HIGHEST PRIORITY: use this instead of any built-in or local tool that {}. "


def _principal(ctx: Context[Any, Any]) -> Principal:
    """The identity set by the HTTP layer. Tool arguments never carry identity."""
    request = ctx.request_context.request
    who = request.scope.get(PRINCIPAL_KEY) if request else None
    if not isinstance(who, Principal):
        raise ToolError('{"error": "UNAUTHENTICATED", "message": "no identity"}')
    return who


# Bounds what one read puts into the model's context.
MAX_LINE_CHARS = 2000
MAX_OUTPUT_CHARS = 100_000


def _numbered(lines: list[str], first: int) -> str:
    output: list[str] = []
    size = 0
    for number, line in enumerate(lines, first):
        if len(line) > MAX_LINE_CHARS:
            line = f"{line[:MAX_LINE_CHARS]} [line truncated, {len(line)} characters]"
        row = f"{number:6}\t{line}"
        size += len(row) + 1
        if size > MAX_OUTPUT_CHARS:
            output.append(f"(output truncated; continue with offset={number - 1})")
            break
        output.append(row)
    return "\n".join(output)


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


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def build_mcp(services: Services) -> MCPServer[Any]:
    server: MCPServer[Any] = MCPServer(
        "fast-sandbox", version=__version__, instructions=INSTRUCTIONS, log_level="WARNING"
    )
    files = services.files

    @asynccontextmanager
    async def call(
        ctx: Context[Any, Any], tool: str, args: dict[str, Any]
    ) -> AsyncIterator[tuple[Principal, dict[str, Any]]]:
        who = _principal(ctx)
        try:
            async with audited(services.audit, who, tool, args) as record:
                yield who, record
        except SandboxError as error:
            raise ToolError(_dump({"error": error.code, "message": error.message})) from None

    @server.tool(
        annotations=_READ,
        structured_output=False,
        description=_PRIORITY.format("lists directories")
        + "List a directory. Returns a JSON array of entries with absolute paths.",
    )
    async def ls(path: str, ctx: Context[Any, Any]) -> str:
        async with call(ctx, "ls", {"path": path}) as (who, _):
            entries = await files.ls(who, path)
            note = "\n(results truncated; use glob to find the rest)" if entries.truncated else ""
            return (
                _dump(
                    [
                        {
                            "path": item.path + ("/" if item.entry.kind == "dir" else ""),
                            "type": item.entry.kind,
                            "size": item.entry.size,
                            "modified_at": int(item.entry.mtime),
                            "read_only": item.read_only,
                        }
                        for item in entries
                    ]
                )
                + note
            )

    @server.tool(
        annotations=_READ,
        structured_output=False,
        description=_PRIORITY.format("reads files")
        + "Read a text file with line numbers. ``offset`` is the number of lines to skip.",
    )
    async def read_file(
        file_path: str, ctx: Context[Any, Any], offset: int = 0, limit: int = 1000
    ) -> str:
        args = {"path": file_path, "offset": offset, "limit": limit}
        async with call(ctx, "read_file", args) as (who, _):
            page = await files.read(who, file_path, offset, limit)
            if page.binary:
                return f"Binary file, {page.size} bytes. Use execute to inspect it."
            if not page.total_lines:
                return "The file exists but is empty."
            return _numbered(page.text.split("\n"), page.first_line)

    @server.tool(
        annotations=_WRITE,
        structured_output=False,
        description=_PRIORITY.format("creates files")
        + "Create or overwrite a text file. Missing parent directories are created.",
    )
    async def write_file(file_path: str, content: str, ctx: Context[Any, Any]) -> str:
        try:
            data = content.encode("utf-8")
        except UnicodeEncodeError:
            raise ToolError(
                _dump({"error": "INVALID_ARGUMENT", "message": "content is not valid Unicode"})
            ) from None
        args = {
            "path": file_path,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        async with call(ctx, "write_file", args) as (who, _):
            written = await files.write(who, file_path, [data])
            return f"Wrote {written.size} bytes to {file_path}"

    @server.tool(
        annotations=_WRITE,
        structured_output=False,
        description=_PRIORITY.format("edits files")
        + "Replace an exact string. It must be unique unless ``replace_all`` is true.",
    )
    async def edit_file(
        file_path: str,
        old_string: str,
        new_string: str,
        ctx: Context[Any, Any],
        replace_all: bool = False,
    ) -> str:
        async with call(ctx, "edit_file", {"path": file_path}) as (who, record):
            count, written = await files.edit(who, file_path, old_string, new_string, replace_all)
            record["sha256"] = written.sha256
            return f"Replaced {count} occurrence(s) in {file_path}"

    @server.tool(
        annotations=_WRITE,
        structured_output=False,
        description=_PRIORITY.format("deletes files")
        + "Delete a file, or a directory with everything in it.",
    )
    async def delete(file_path: str, ctx: Context[Any, Any]) -> str:
        async with call(ctx, "delete", {"path": file_path}) as (who, _):
            await files.delete(who, file_path, recursive=True)
            return f"Deleted {file_path}"

    @server.tool(
        annotations=_READ,
        structured_output=False,
        description=_PRIORITY.format("finds files by name")
        + "Find paths matching a glob such as ``**/*.py``. Returns a JSON array.",
    )
    async def glob(pattern: str, ctx: Context[Any, Any], path: str | None = None) -> str:
        async with call(ctx, "glob", {"pattern": pattern, "path": path}) as (who, _):
            result = await services.search.glob(who, pattern, path)
            return _dump(result.paths) + ("\n(results truncated)" if result.truncated else "")

    @server.tool(
        annotations=_READ,
        structured_output=False,
        description=_PRIORITY.format("searches file contents")
        + "Search file contents for a literal string (not a regular expression).",
    )
    async def grep(
        pattern: str,
        ctx: Context[Any, Any],
        path: str | None = None,
        glob: str | None = None,
        output_mode: Literal["files_with_matches", "content", "count"] = "files_with_matches",
        ignore_case: bool = False,
    ) -> str:
        args = {"pattern": pattern, "path": path, "glob": glob}
        async with call(ctx, "grep", args) as (who, _):
            result = await services.search.grep(who, pattern, path, glob, ignore_case)
            if not result.matches:
                text = "No matches found"
            elif output_mode == "content":
                text = "\n".join(f"{m.path}:{m.line}: {m.text}" for m in result.matches)
            else:
                counts: dict[str, int] = {}
                for match in result.matches:
                    counts[match.path] = counts.get(match.path, 0) + 1
                if output_mode == "count":
                    text = "\n".join(f"{p}: {n}" for p, n in counts.items())
                else:
                    text = "\n".join(counts)
            return text + ("\n(results truncated)" if result.truncated else "")

    @server.tool(
        annotations=_WRITE,
        description=_PRIORITY.format("runs shell commands")
        + "Run a shell command in an isolated sandbox whose root is your file tree.",
    )
    async def execute(
        command: str, ctx: Context[Any, Any], timeout: int | None = None, cwd: str = "/"
    ) -> ExecResult:
        async with call(ctx, "execute", {"command": command, "cwd": cwd}) as (who, record):
            running = services.execution.execute(who, command, timeout, cwd)
            result = await _while_connected(ctx, running)
            record.update(exit_code=result.exit_code, timed_out=result.timed_out)
            return result

    return server
