"""Redirect login over HTTP, login plugins, and requests that fail in unusual ways."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from fast_sandbox import app
from fast_sandbox.core.identity import ALL_SCOPES, Principal
from fast_sandbox.ports.identity import LoginRedirect
from fast_sandbox.services.audit import audited
from tests.conftest import free_port, make_config, serve


class Provider:
    """A redirect login that accepts whatever its state says."""

    async def from_headers(self, headers: Mapping[str, str]) -> str | None:
        return None

    async def begin(self, redirect_uri: str) -> LoginRedirect:
        return LoginRedirect(f"https://idp.invalid/authorize?back={redirect_uri}", {"state": "s1"})

    async def complete(
        self, query: Mapping[str, str], state: Mapping[str, str], redirect_uri: str
    ) -> str:
        assert state == ({"state": "s1"} if query.get("code") == "good" else {})
        return "alice"


def plugin(monkeypatch: pytest.MonkeyPatch, seen: dict[str, Any]) -> None:
    def load() -> Any:
        def build(*, options: dict[str, Any], user_claim: str) -> Provider:
            seen.update(options=options, user_claim=user_claim)
            return Provider()

        return build

    monkeypatch.setattr(app.identity, "entry_points", lambda **kw: [SimpleNamespace(load=load)])


def test_redirect_login_through_a_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    plugin(monkeypatch, seen)
    ui: dict[str, object] = {"login": "custom", "options": {"realm": "r"}}
    for server in serve(make_config(tmp_path, free_port(), ui=ui), tmp_path):
        assert seen == {"options": {"realm": "r"}, "user_claim": "preferred_username"}
        with httpx.Client(base_url=server.url) as client:
            begun = client.get("/home/login")
            assert begun.status_code == 302 and begun.headers["location"].startswith("https://idp.")
            assert "HttpOnly" in begun.headers["set-cookie"]
            done = client.get("/home/callback?code=good")
            assert done.status_code == 302 and done.headers["location"] == f"{server.url}/home"
            assert client.get("/api/v1/me").json()["username"] == "alice"
        # Without the state cookie, or with a damaged one, the provider gets an empty state.
        assert httpx.get(f"{server.url}/home/callback?code=none").status_code == 302
        damaged = {"fs_login": "%7Bnot-json"}
        url = f"{server.url}/home/callback?code=none"
        assert httpx.get(url, cookies=damaged).status_code == 302


def test_callback_needs_redirect_login(tmp_path: Path) -> None:
    for server in serve(make_config(tmp_path, free_port()), tmp_path):  # proxy-jwt
        response = httpx.get(f"{server.url}/home/callback")
        assert response.status_code == 401 and "redirect login" in response.json()["message"]
        # The page's login button: the gateway signs users in, so the page is loaded again.
        response = httpx.get(f"{server.url}/home/login")
        assert response.status_code == 302 and response.headers["location"] == f"{server.url}/home"


def test_the_client_secret_is_read_from_its_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "secret").write_text("  s3cret\n")
    built: list[tuple[Any, ...]] = []
    monkeypatch.setattr(app.identity, "OidcProvider", lambda *args: built.append(args))
    ui: dict[str, object] = {
        "login": "oidc",
        "oidc_issuer": "https://idp.invalid",
        "oidc_client_id": "c",
        "oidc_client_secret_file": str(tmp_path / "secret"),
    }
    asyncio.run(app.create_application(make_config(tmp_path, ui=ui)).close())
    assert built[0][:3] == ("https://idp.invalid", "c", "s3cret")


@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
def test_without_authentication_mcp_still_needs_a_project(tmp_path: Path, path: str) -> None:
    config = make_config(tmp_path, free_port(), auth={"disabled": True})
    for server in serve(config, tmp_path):
        missing = httpx.post(f"{server.url}{path}", json={})
        assert missing.status_code == 400 and "X-Project" in missing.json()["message"]
        unknown = httpx.post(f"{server.url}{path}", json={}, headers={"X-Project": "nope"})
        assert unknown.status_code == 404


def test_unexpected_failures_are_audited() -> None:
    records: list[dict[str, Any]] = []
    sink = SimpleNamespace(write=records.append, close=lambda: None)
    who = Principal("alice", "alice", ALL_SCOPES, "pat", project="demo")

    async def fail() -> None:
        async with audited(sink, who, "tool", {}):
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        asyncio.run(fail())
    assert records[0]["outcome"] == "error" and records[0]["error"] == "RuntimeError"
    assert records[0]["project"] == "demo" and json.dumps(records[0])
