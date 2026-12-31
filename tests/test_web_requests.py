"""Requests of the web API that do not arrive whole."""

from __future__ import annotations

import logging
import time

import pytest

from tests.conftest import Server
from tests.support.projects import Held, User


@pytest.mark.parametrize(
    ("method", "url", "kind"),
    [
        ("POST", "projects/demo/dirs", "application/json"),
        ("PUT", "projects/demo/content?path=/f&version=x", "text/plain"),
        ("POST", "projects/demo/upload?path=/", "multipart/form-data; boundary=b"),
        ("POST", "projects/demo/tree?path=/&scope=personal", "application/zip"),
    ],
)
def test_an_aborted_request_is_not_logged_as_an_error(
    server: Server,
    caplog: pytest.LogCaptureFixture,
    method: str,
    url: str,
    kind: str,
) -> None:
    user = User(server, "alice")
    log = logging.getLogger("uvicorn.error")
    log.addHandler(caplog.handler)
    try:
        held = Held(user, method, url, b"--b\r\n" + b"x" * 100, kind)
        held.socket.close()  # after the headers and the first byte
        time.sleep(0.5)
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []
    finally:
        log.removeHandler(caplog.handler)
    assert user.get("projects/demo/list", path="/").status_code == 200
