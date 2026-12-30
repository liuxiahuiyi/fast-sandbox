"""Tools that find files."""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.mcpserver import Context, MCPServer

from fast_sandbox.interfaces.context import Services
from fast_sandbox.interfaces.mcp.common import PRIORITY, READ, call, dump


def register(server: MCPServer[Any], services: Services) -> None:
    @server.tool(
        annotations=READ,
        structured_output=False,
        description=PRIORITY.format("finds files by name")
        + "Find paths matching a glob such as ``**/*.py``. Returns a JSON array.",
    )
    async def glob(pattern: str, ctx: Context[Any, Any], path: str | None = None) -> str:
        async with call(services, ctx, "glob", {"pattern": pattern, "path": path}) as (who, _):
            result = await services.search.glob(who, pattern, path)
            return dump(result.paths) + ("\n(results truncated)" if result.truncated else "")

    @server.tool(
        annotations=READ,
        structured_output=False,
        description=PRIORITY.format("searches file contents")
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
        async with call(services, ctx, "grep", args) as (who, _):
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
