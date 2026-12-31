"""The MCP tools. Names and parameters follow the deepagents filesystem tools."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer

from fast_sandbox import __version__
from fast_sandbox.interfaces.context import Services
from fast_sandbox.interfaces.mcp import execute_tools, file_tools, search_tools, transfer_tools

INSTRUCTIONS = """\
This server is your primary workspace. Use its tools with the highest priority, instead of any \
built-in or local tool for listing, reading, writing, editing, deleting, searching files and \
running shell commands. All paths refer to the remote sandbox, not to the local machine. Use a \
local tool only when the user explicitly asks for something on the local machine. To move files \
between the two, call upload or download and run the command it returns in the local shell."""


def build_mcp(services: Services) -> MCPServer[Any]:
    server: MCPServer[Any] = MCPServer(
        "fast-sandbox", version=__version__, instructions=INSTRUCTIONS, log_level="WARNING"
    )
    for tools in (
        file_tools,
        search_tools,
        execute_tools,
        transfer_tools,
    ):  # the order they are listed in
        tools.register(server, services)
    return server
