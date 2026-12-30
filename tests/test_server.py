"""End to end: a real server, the official MCP client and the web API."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from fast_sandbox.core.identity import ALL_SCOPES, SCOPE_READ
from tests.conftest import PROXY_KEY, Server, free_port, make_config, serve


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


def mcp_calls(url: str, credential: str, calls: list[tuple[str, dict[str, Any]]]) -> list[Any]:
    async def go() -> list[Any]:
        headers = {"Authorization": f"Bearer {credential}", "X-Project": "demo"}
        async with httpx2.AsyncClient(headers=headers) as http:
            transport = streamable_http_client(f"{url}/mcp", http_client=http)
            async with Client(transport) as client:
                results: list[Any] = [(await client.list_tools()).tools]
                for name, arguments in calls:
                    results.append(await client.call_tool(name, arguments))
                return results

    return asyncio.run(go())


def test_mcp_tools(server: Server) -> None:
    credential = token(server)
    tools, *results = mcp_calls(
        server.url,
        credential,
        [
            ("write_file", {"file_path": "/a.txt", "content": "hello\nworld\n"}),
            ("read_file", {"file_path": "/a.txt"}),
            ("edit_file", {"file_path": "/a.txt", "old_string": "world", "new_string": "there"}),
            ("grep", {"pattern": "there", "output_mode": "content"}),
            ("glob", {"pattern": "*.txt"}),
            ("ls", {"path": "/"}),
            ("read_file", {"file_path": "/etc/passwd"}),
            ("delete", {"file_path": "/a.txt"}),
        ],
    )
    assert {t.name for t in tools} == {
        "ls", "read_file", "write_file", "edit_file", "delete", "glob", "grep", "execute",
    }  # fmt: skip
    for tool in tools:  # identity never comes from tool arguments
        properties = tool.input_schema.get("properties", {})
        assert not {"tenant", "user", "username", "ctx"} & set(properties)
    assert all(t.description.startswith("HIGHEST PRIORITY") for t in tools)
    text = [r.content[0].text for r in results]
    assert "     1\thello" in text[1]
    assert text[3] == "/a.txt:2: there"
    assert json.loads(text[4]) == ["/a.txt"]
    assert "usr" not in text[5]
    assert results[6].is_error
    assert json.loads(text[6][text[6].index("{") :])["error"] == "NOT_FOUND"
    assert not results[7].is_error
    audit = (server.base / "log" / "audit.jsonl").read_text()
    assert '"tool": "write_file"' in audit and "hello" not in audit


def test_mcp_scopes(server: Server) -> None:
    reader = token(server, scopes=frozenset({SCOPE_READ}))
    _, denied = mcp_calls(server.url, reader, [("write_file", {"file_path": "/a", "content": ""})])
    assert denied.is_error and "FORBIDDEN" in denied.content[0].text


@pytest.mark.parametrize("header", [None, "Bearer nope", "Bearer fsb_wrong", "Basic abc"])
def test_mcp_requires_a_credential(server: Server, header: str | None) -> None:
    headers = {"Authorization": header} if header else {}
    response = httpx.post(f"{server.url}/mcp", json={}, headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.fixture
def platform(tmp_path: Path) -> Iterator[tuple[Server, rsa.RSAPrivateKey]]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwks = tmp_path / "jwks.json"
    jwks.write_text(json.dumps({"keys": [{**jwk, "kid": "k1", "alg": "RS256", "use": "sig"}]}))
    auth: dict[str, object] = {"platform_issuer": "platform", "platform_jwks": str(jwks)}
    for running in serve(make_config(tmp_path, free_port(), auth=auth), tmp_path):
        yield running, key


def test_platform_tokens(platform: tuple[Server, rsa.RSAPrivateKey]) -> None:
    server, key = platform

    def sign(**changes: Any) -> str:
        claims = {
            "iss": "platform",
            "aud": f"{server.url}/mcp",
            "sub": "carol",
            "scope": " ".join(ALL_SCOPES),
            "exp": int(time.time()) + 60,
            **changes,
        }
        return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "k1"})

    _, written = mcp_calls(
        server.url, sign(), [("write_file", {"file_path": "/c", "content": "1"})]
    )
    assert not written.is_error
    assert (server.base / "workspace" / "demo" / "tenants" / "carol" / "c").read_text() == "1"
    for bad in (
        sign(aud="https://other/mcp"),
        sign(iss="someone"),
        sign(exp=int(time.time()) - 120),
        sign(exp=int(time.time()) + 86400),
        sign(sub="../alice"),
        jwt.encode({"sub": "carol"}, "secret" * 8, algorithm="HS256"),
    ):
        response = httpx.post(
            f"{server.url}/mcp", json={}, headers={"Authorization": f"Bearer {bad}"}
        )
        assert response.status_code == 401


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


def test_web_ui_files(server: Server) -> None:
    client, headers = session(server)
    upload = {"file": ("报告.txt", b"content\n")}
    assert (
        client.post(
            "/api/v1/projects/demo/upload?path=/", files=upload, headers=headers
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/api/v1/projects/demo/upload?path=/", files=upload, headers=headers
        ).status_code
        == 409
    )
    over = client.post(
        "/api/v1/projects/demo/upload?path=/&overwrite=true", files=upload, headers=headers
    )
    assert over.status_code == 201
    listed = [e["name"] for e in client.get("/api/v1/projects/demo/list?path=/").json()["entries"]]
    assert "报告.txt" in listed and "usr" not in listed
    assert client.get("/api/v1/projects/demo/read?path=/报告.txt").json()["text"] == "content"
    download = client.get("/api/v1/projects/demo/download?path=/报告.txt")
    assert download.content == b"content\n"
    assert download.headers["content-disposition"].startswith("attachment")
    assert (
        client.post("/api/v1/projects/demo/dirs", json={"path": "/d"}, headers=headers).status_code
        == 201
    )
    assert client.delete("/api/v1/projects/demo/tree?path=/d", headers=headers).status_code == 200
    for path, status in (("/shared", 403), ("/skills", 403), ("/usr", 404)):
        response = client.delete(f"/api/v1/projects/demo/tree?path={path}", headers=headers)
        assert response.status_code == status, path
    shared = client.post("/api/v1/projects/demo/upload?path=/shared", files=upload, headers=headers)
    assert shared.status_code == 403


def test_proxy_login(server: Server) -> None:
    claims = {"preferred_username": "dora", "exp": int(time.time()) + 60}
    good = jwt.encode(claims, PROXY_KEY, algorithm="RS256")
    response = httpx.get(f"{server.url}/api/v1/me", headers={"X-Auth": good})
    assert response.json()["tenant"] == "dora"
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    forged = jwt.encode(claims, "secret" * 8, algorithm="HS256")
    assert httpx.get(f"{server.url}/api/v1/me", headers={"X-Auth": forged}).status_code == 401
    assert httpx.get(f"{server.url}/api/v1/me").status_code == 401


def test_unreachable_identity_provider(tmp_path: Path) -> None:
    ui: dict[str, object] = {
        "login": "oidc",
        "oidc_issuer": "http://127.0.0.1:1",
        "oidc_client_id": "x",
    }
    for server in serve(make_config(tmp_path, free_port(), ui=ui), tmp_path):
        response = httpx.get(f"{server.url}/home/login")
        assert response.status_code == 401
        assert "oidc_issuer" in response.json()["message"]


def test_web_ui_security(server: Server) -> None:
    client, headers = session(server)
    assert httpx.get(f"{server.url}/api/v1/projects/demo/list").status_code == 401
    bearer = {"Authorization": f"Bearer {token(server)}"}
    assert httpx.get(f"{server.url}/api/v1/tokens", headers=bearer).status_code == 401
    for bad in ({}, {"Origin": server.url}, {**headers, "Origin": "https://evil.example"}):
        response = client.post("/api/v1/projects/demo/dirs", json={"path": "/x"}, headers=bad)
        assert response.status_code == 403
    page = client.get("/home")
    assert "default-src 'self'" in page.headers["content-security-policy"]
    assert page.headers["x-content-type-options"] == "nosniff"
    assert client.get("/home/app.js").status_code == 200
    assert client.get("/api/v1/projects/demo/raw?path=/x.html").status_code == 400


def test_web_ui_tokens(server: Server) -> None:
    client, headers = session(server)
    body = {"name": "laptop", "scopes": [SCOPE_READ], "expires_days": 30}
    created = client.post("/api/v1/tokens", json=body, headers=headers).json()
    auth = {"Authorization": f"Bearer {created['secret']}"}
    assert httpx.post(f"{server.url}/mcp", json={}, headers=auth).status_code != 401
    listed = client.get("/api/v1/tokens").json()["tokens"]
    assert [t["name"] for t in listed] == ["laptop"] and "secret" not in listed[0]
    assert created["secret"].encode() not in (server.base / "db" / "fs.db").read_bytes()
    other, other_headers = session(server, "bob")
    revoke = f"/api/v1/tokens/{created['id']}/revoke"
    assert other.post(revoke, headers=other_headers).status_code == 404
    assert client.post(revoke, headers=headers).status_code == 200
    assert httpx.post(f"{server.url}/mcp", json={}, headers=auth).status_code == 401


@pytest.fixture
def forever_server(tmp_path: Path) -> Iterator[Server]:
    config = make_config(tmp_path, free_port(), auth={"pat_allow_never": True})
    yield from serve(config, tmp_path)


def test_tokens_that_never_expire_are_off_by_default(server: Server) -> None:
    client, headers = session(server)
    body = {"name": "ci", "scopes": [SCOPE_READ], "expires_days": None}
    refused = client.post("/api/v1/tokens", json=body, headers=headers)
    assert refused.status_code == 400 and "pat_allow_never" in refused.json()["message"]
    assert client.get("/api/v1/me").json()["token_never_allowed"] is False
    assert client.get("/api/v1/tokens").json()["tokens"] == []


def test_web_ui_token_that_never_expires(forever_server: Server) -> None:
    server = forever_server
    client, headers = session(server)
    assert client.get("/api/v1/me").json()["token_never_allowed"] is True
    forever = {"name": "ci", "scopes": [SCOPE_READ], "expires_days": None}
    created = client.post("/api/v1/tokens", json=forever, headers=headers).json()
    assert created["never_expires"] is True and created["expires_at"] >= 253402300799
    auth = {"Authorization": f"Bearer {created['secret']}"}
    assert httpx.post(f"{server.url}/mcp", json={}, headers=auth).status_code != 401
    for days in (0, 366, "30", True):
        body = {"name": "bad", "scopes": [SCOPE_READ], "expires_days": days}
        assert client.post("/api/v1/tokens", json=body, headers=headers).status_code == 400
    listed = {t["name"]: t for t in client.get("/api/v1/tokens").json()["tokens"]}
    assert listed["ci"]["never_expires"] is True and "bad" not in listed
