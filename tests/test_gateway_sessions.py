"""Sessions behind a gateway that signs users in."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from tests.conftest import Server, free_port, make_config, serve
from tests.support.server import gateway, sign_in


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    auth: dict[str, object] = {"admins": ["root"]}
    yield from serve(make_config(tmp_path, free_port(), auth=auth), tmp_path)


def test_the_gateway_identity_takes_over_from_an_older_session(server: Server) -> None:
    client, _ = sign_in(server, "alice")
    old = client.cookies["fs_session"]

    def who(headers: dict[str, str]) -> str:
        return str(client.get("/api/v1/me", headers=headers).json()["username"])

    assert who(gateway("alice")) == "alice" and client.cookies["fs_session"] == old
    assert who({}) == "alice"  # no header: the session stands
    assert who({"X-Auth": "nonsense"}) == "alice"
    assert client.cookies["fs_session"] == old
    assert who(gateway("bob")) == "bob"
    assert client.cookies["fs_session"] != old and who({}) == "bob"
    stale = httpx.get(f"{server.url}/api/v1/me", cookies={"fs_session": old})
    assert stale.status_code == 401


def test_without_a_session_a_bad_gateway_header_signs_nobody_in(server: Server) -> None:
    for headers in ({}, {"X-Auth": "nonsense"}):
        answer = httpx.get(f"{server.url}/api/v1/me", headers=headers)
        assert answer.status_code == 401 and "set-cookie" not in answer.headers
