"""The single-file upload of the web page takes a place and keeps the pace, like the others."""

from __future__ import annotations

import socket
import time
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from fast_sandbox.interfaces import receiving
from tests.conftest import Server, free_port, make_config, serve
from tests.support.projects import User


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    monkeypatch.setattr(receiving, "IDLE_SECONDS", 1.0)
    monkeypatch.setattr(receiving, "WAIT_SECONDS", 0.3)
    monkeypatch.setattr(receiving, "UPLOADS_PER_TENANT", 1)
    auth: dict[str, object] = {"admins": ["root"]}
    yield from serve(make_config(tmp_path, free_port(), auth=auth), tmp_path)


def stalled(server: Server, user: User) -> socket.socket:
    """The start of a multipart upload, and then nothing."""
    address = urlsplit(server.url)
    assert address.hostname and address.port
    cookies = "; ".join(f"{name}={value}" for name, value in user.http.cookies.items())
    sent = {"host": address.netloc, "cookie": cookies, **user.headers}
    head = "".join(f"{name}: {value}\r\n" for name, value in sent.items())
    connection = socket.create_connection((address.hostname, address.port), timeout=10)
    connection.sendall(
        (
            f"POST /api/v1/projects/alpha/upload?path=/ HTTP/1.1\r\n{head}"
            "content-type: multipart/form-data; boundary=b\r\ncontent-length: 1000\r\n\r\n"
            '--b\r\ncontent-disposition: form-data; name="file"; filename="a"\r\n\r\nx'
        ).encode("latin-1")
    )
    return connection


def test_a_stalled_upload_holds_one_place_and_is_given_up(server: Server) -> None:
    boss = User(server, "boss")
    boss.owns("alpha")
    url = f"{server.url}/api/v1/projects/alpha/upload?path=/"
    with stalled(server, boss) as connection:
        time.sleep(0.2)
        busy = boss.http.post(url, files={"file": ("b", b"1")}, headers=boss.headers)
        assert busy.status_code == 507 and "too many uploads" in busy.text
        answer = ""
        while "stopped arriving" not in answer and (part := connection.recv(65536)):
            answer += part.decode()
        assert " 400 " in answer.split("\r\n")[0] and "stopped arriving" in answer
    after = boss.http.post(url, files={"file": ("b", b"1")}, headers=boss.headers)
    assert after.status_code == 201, after.text
