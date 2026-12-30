"""auth.disabled: everything works without credentials, but not from other web sites."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from tests.conftest import Server, free_port, make_config, serve

CALL = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {"name": "write_file", "arguments": {"file_path": "/n", "content": "1"}},
}
ACCEPT = {"Accept": "application/json, text/event-stream", "X-Project": "demo"}


@pytest.fixture
def open_server(tmp_path: Path) -> Iterator[Server]:
    auth: dict[str, object] = {"disabled": True}
    ui: dict[str, object] = {"enabled": True}  # no login settings needed
    yield from serve(make_config(tmp_path, free_port(), auth=auth, ui=ui), tmp_path)


def test_no_credentials_needed(open_server: Server) -> None:
    url = open_server.url
    response = httpx.post(f"{url}/mcp", json=CALL, headers=ACCEPT)
    assert response.status_code == 200 and not response.json()["result"]["isError"]
    assert (open_server.base / "workspace" / "demo" / "tenants" / "dev" / "n").read_text() == "1"
    assert httpx.get(f"{url}/api/v1/me").json()["username"] == "dev"
    made = httpx.post(
        f"{url}/api/v1/projects/demo/dirs", json={"path": "/d"}, headers={"Origin": url}
    )
    assert made.status_code == 201
    assert '"channel": "anonymous"' in (open_server.base / "log" / "audit.jsonl").read_text()


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "attacker.example"},  # DNS rebinding
        {"Origin": "https://attacker.example"},  # cross-site request
        {"Origin": "http://127.0.0.1:1"},  # another local application
        {"Origin": "null"},
    ],
)
@pytest.mark.parametrize("path", ["/mcp", "/api/v1/projects/demo/dirs"])
def test_other_sites_are_refused(open_server: Server, headers: dict[str, str], path: str) -> None:
    body = CALL if path == "/mcp" else {"path": "/x"}
    response = httpx.post(f"{open_server.url}{path}", json=body, headers={**ACCEPT, **headers})
    assert response.status_code == 403
    assert not (open_server.base / "workspace" / "demo" / "tenants" / "dev" / "x").exists()


def test_remote_listen_needs_a_second_switch(tmp_path: Path) -> None:
    server: dict[str, object] = {"listen": "0.0.0.0:8443", "public_url": "http://sandbox.test:8443"}
    with pytest.raises(ValidationError, match="disabled_allow_remote"):
        make_config(tmp_path, server=server, auth={"disabled": True})
    make_config(tmp_path, server=server, auth={"disabled": True, "disabled_allow_remote": True})
    with pytest.raises(ValidationError, match="disabled_user"):
        make_config(tmp_path, auth={"disabled": True, "disabled_user": "../x"})
