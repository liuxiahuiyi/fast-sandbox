"""Tools that list, read, write, edit and delete."""

from __future__ import annotations

import hashlib
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from fast_sandbox.interfaces.context import Services
from fast_sandbox.interfaces.mcp.common import PRIORITY, READ, WRITE, call, dump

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


def register(server: MCPServer[Any], services: Services) -> None:
    files = services.files

    @server.tool(
        annotations=READ,
        structured_output=False,
        description=PRIORITY.format("lists directories")
        + "List a directory. Returns a JSON array of entries with absolute paths.",
    )
    async def ls(path: str, ctx: Context[Any, Any]) -> str:
        async with call(services, ctx, "ls", {"path": path}) as (who, _):
            entries = await files.ls(who, path)
            note = "\n(results truncated; use glob to find the rest)" if entries.truncated else ""
            return (
                dump(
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
        annotations=READ,
        structured_output=False,
        description=PRIORITY.format("reads files")
        + "Read a text file with line numbers. ``offset`` is the number of lines to skip.",
    )
    async def read_file(
        file_path: str, ctx: Context[Any, Any], offset: int = 0, limit: int = 1000
    ) -> str:
        args = {"path": file_path, "offset": offset, "limit": limit}
        async with call(services, ctx, "read_file", args) as (who, _):
            page = await files.read(who, file_path, offset, limit)
            if page.binary:
                return f"Binary file, {page.size} bytes. Use execute to inspect it."
            if not page.total_lines:
                return "The file exists but is empty."
            return _numbered(page.text.split("\n"), page.first_line)

    @server.tool(
        annotations=WRITE,
        structured_output=False,
        description=PRIORITY.format("creates files")
        + "Create or overwrite a text file. Missing parent directories are created.",
    )
    async def write_file(file_path: str, content: str, ctx: Context[Any, Any]) -> str:
        try:
            data = content.encode("utf-8")
        except UnicodeEncodeError:
            raise ToolError(
                dump({"error": "INVALID_ARGUMENT", "message": "content is not valid Unicode"})
            ) from None
        args = {
            "path": file_path,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        async with call(services, ctx, "write_file", args) as (who, _):
            written = await files.write(who, file_path, [data])
            return f"Wrote {written.size} bytes to {file_path}"

    @server.tool(
        annotations=WRITE,
        structured_output=False,
        description=PRIORITY.format("edits files")
        + "Replace an exact string. It must be unique unless ``replace_all`` is true.",
    )
    async def edit_file(
        file_path: str,
        old_string: str,
        new_string: str,
        ctx: Context[Any, Any],
        replace_all: bool = False,
    ) -> str:
        async with call(services, ctx, "edit_file", {"path": file_path}) as (who, record):
            count, written = await files.edit(who, file_path, old_string, new_string, replace_all)
            record["sha256"] = written.sha256
            return f"Replaced {count} occurrence(s) in {file_path}"

    @server.tool(
        annotations=WRITE,
        structured_output=False,
        description=PRIORITY.format("deletes files")
        + "Delete a file, or a directory with everything in it.",
    )
    async def delete(file_path: str, ctx: Context[Any, Any]) -> str:
        async with call(services, ctx, "delete", {"path": file_path}) as (who, _):
            await files.delete(who, file_path, recursive=True)
            return f"Deleted {file_path}"
