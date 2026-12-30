"""A command is cancelled when its client goes away, and its slot is not freed too early."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio
import pytest

from fast_sandbox.adapters.sandbox.runtime import BwrapSandbox
from fast_sandbox.core.identity import ALL_SCOPES
from fast_sandbox.ports.sandbox import ExecResult, Mounts
from tests.conftest import Server, free_port, make_config, serve


class Hanging:
    """Stands in for the sandbox: a command that only ends when it is cancelled."""

    def __init__(self) -> None:
        self.started, self.cancelled = threading.Event(), threading.Event()

    async def run(self, mounts: Mounts, command: str, cwd: str, timeout: int) -> ExecResult:
        self.started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        raise AssertionError("not cancelled")


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    yield from serve(make_config(tmp_path, free_port()), tmp_path)


@pytest.mark.parametrize("protocol", ["2025-06-18", "2026-07-28"])
def test_disconnect_cancels_the_command(server: Server, protocol: str) -> None:
    sandbox = Hanging()
    server.application.services.execution._sandbox = sandbox
    secret, _ = asyncio.run(
        server.application.services.tokens.create("alice", "t", frozenset(ALL_SCOPES))
    )
    params: dict[str, Any] = {"name": "execute", "arguments": {"command": "sleep 30"}}
    headers = {
        "Host": "127.0.0.1",
        "Authorization": f"Bearer {secret}",
        "X-Project": "demo",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": protocol,
    }
    if protocol >= "2026":
        headers |= {"Mcp-Method": "tools/call", "Mcp-Name": "execute"}
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": protocol,
            "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": {},
        }
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
    headers["Content-Length"] = str(len(body))
    head = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    port = int(server.url.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port)) as client:
        client.sendall(f"POST /mcp HTTP/1.1\r\n{head}\r\n{body}".encode())
        assert sandbox.started.wait(10), client.recv(2000)
        time.sleep(1)
        assert not sandbox.cancelled.is_set()  # still connected: left running
    assert sandbox.cancelled.wait(5)


def test_run_waits_for_the_process_under_repeated_cancellation(tmp_path: Path) -> None:
    finished = threading.Event()

    class Slow(BwrapSandbox):
        def _execute(self, mounts: Any, command: str, cwd: str, timeout: int, cancel: Any) -> Any:
            assert cancel.wait(10)
            time.sleep(0.3)  # killing the process takes a moment
            finished.set()

    async def main() -> None:
        sandbox = Slow(None, None, [], tmp_path, {})  # type: ignore[arg-type]
        with anyio.move_on_after(0.1):  # cancels again and again until the scope is left
            await sandbox.run(Mounts(str(tmp_path), "/tmp", None), "x", "/", 5)
        assert finished.is_set()

    asyncio.run(main())
