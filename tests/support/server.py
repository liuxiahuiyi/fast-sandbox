"""Clients of a running test server."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import httpx2
import jwt
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from fast_sandbox.core.identity import ALL_SCOPES
from tests.conftest import (
    PROXY_KEY,
    Server,
)


def token(server: Server, user: str = "alice", scopes: frozenset[str] = ALL_SCOPES) -> str:
    # The server's database is used from a separate engine in this thread.
    from fast_sandbox.app import token_service
    from fast_sandbox.config import Config

    async def create() -> str:
        service, engine = token_service(
            Config.model_validate(
                {
                    "tenancy": {
                        "workspace_root": server.base / "workspace",
                        "tenant_home_root": server.base / "home",
                    },
                    "database": {"url": f"sqlite:///{server.base}/db/fs.db"},
                    "audit": {"path": server.base / "log" / "audit.jsonl"},
                }
            )
        )
        try:
            secret, _ = await service.create(user, "test", scopes)
        finally:
            await engine.dispose()
        return secret

    return asyncio.run(create())


def mcp_session(
    url: str, headers: dict[str, str], calls: list[tuple[str, dict[str, Any]]]
) -> list[Any]:
    """One MCP connection: the tools, then the result of each call."""

    async def go() -> list[Any]:
        async with httpx2.AsyncClient(headers=headers) as http:
            transport = streamable_http_client(f"{url}/mcp", http_client=http)
            async with Client(transport) as client:
                results: list[Any] = [(await client.list_tools()).tools]
                for name, arguments in calls:
                    results.append(await client.call_tool(name, arguments))
                return results

    return asyncio.run(go())


def mcp_calls(url: str, credential: str, calls: list[tuple[str, dict[str, Any]]]) -> list[Any]:
    """In the project "demo", with a Bearer credential."""
    headers = {"Authorization": f"Bearer {credential}", "X-Project": "demo"}
    return mcp_session(url, headers, calls)


def session(server: Server, username: str = "alice") -> tuple[httpx.Client, dict[str, str]]:
    service = server.application.services.sessions

    async def create() -> str:
        from fast_sandbox.adapters.storage.sql import SqlSessions, create_database
        from fast_sandbox.services.authentication import SessionService

        engine = create_database(server.base / "db" / "fs.db")
        try:
            return await SessionService(SqlSessions(engine)).create(username)
        finally:
            await engine.dispose()

    assert service.ttl_seconds
    client = httpx.Client(base_url=server.url, cookies={"fs_session": asyncio.run(create())})
    csrf = client.get("/api/v1/me").json()["csrf_token"]
    return client, {"Origin": server.url, "X-CSRF-Token": csrf}


def gateway(username: str) -> dict[str, str]:
    claims = {"preferred_username": username, "exp": int(time.time()) + 300}
    return {"X-Auth": jwt.encode(claims, PROXY_KEY, algorithm="RS256")}


def sign_in(server: Server, username: str) -> tuple[httpx.Client, dict[str, str]]:
    client = httpx.Client(base_url=server.url)
    me = client.get("/api/v1/me", headers=gateway(username))
    assert me.status_code == 200, me.text
    return client, {"Origin": server.url, "X-CSRF-Token": me.json()["csrf_token"]}
