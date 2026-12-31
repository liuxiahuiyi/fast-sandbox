"""Editing a text file: exact content, and no silent overwrite of someone else's change."""

from __future__ import annotations

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from fast_sandbox.core.identity import SCOPE_READ
from tests.conftest import SKILL, Server, free_port, make_config, serve
from tests.support.server import mcp_calls, session, token
from tests.support.tree import Api, pack


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    limits: dict[str, object] = {"read_mb": 1, "storage_mb": 2}
    auth: dict[str, object] = {"admins": ["root"]}
    yield from serve(make_config(tmp_path, free_port(), limits=limits, auth=auth), tmp_path)


class Editor(Api):
    def open(self, path: str) -> httpx.Response:
        return self.get("content", path=path)

    def save(self, path: str, content: bytes, version: str) -> httpx.Response:
        url = f"{self.url}/api/v1/projects/demo/content"
        params = {"path": path, "version": version}
        return httpx.put(url, params=params, content=content, headers=self.auth)


def file_of(server: Server, path: str, data: bytes = b"old\n") -> Path:
    target = server.base / "workspace" / "demo" / "tenants" / "alice" / path
    Editor(server).get("list", path="/")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


@pytest.mark.parametrize(
    "data",
    [b"", b"no newline", b"two\n\n", b"a\r\nb\r\n", b"mixed\r\n\n\r", "\ufeff中文\t\n".encode()],
)
def test_content_round_trips_byte_for_byte(server: Server, data: bytes) -> None:
    api, target = Editor(server), file_of(server, "f", data)
    opened = api.open("/f").json()
    assert opened["text"].encode() == data
    saved = api.save("/f", opened["text"].encode(), opened["version"])
    assert saved.status_code == 200 and saved.json()["version"] == opened["version"]
    assert target.read_bytes() == data


@pytest.mark.parametrize("name", ['quo"te.txt', "per%22cent", "cafe\u0301.txt", "s p#&?=.txt"])
def test_unusual_names_are_saved_in_place(server: Server, name: str) -> None:
    api, target = Editor(server), file_of(server, f"d/{name}")
    version = api.open(f"/d/{name}").json()["version"]
    assert api.save(f"/d/{name}", b"new", version).status_code == 200
    assert target.read_bytes() == b"new" and len(list(target.parent.iterdir())) == 1


def test_a_change_made_meanwhile_is_not_overwritten(server: Server) -> None:
    api, target = Editor(server), file_of(server, "f")
    version = api.open("/f").json()["version"]
    mcp_calls(server.url, token(server), [("write_file", {"file_path": "/f", "content": "agent"})])
    response = api.save("/f", b"human", version)
    assert response.status_code == 409 and response.json()["error"] == "CONFLICT"
    assert target.read_bytes() == b"agent"
    target.unlink()
    assert api.save("/f", b"human", version).status_code == 409 and not target.exists()


def test_only_one_of_concurrent_saves_wins(server: Server) -> None:
    api, target = Editor(server), file_of(server, "f")
    version = api.open("/f").json()["version"]
    with ThreadPoolExecutor(8) as pool:
        codes = list(pool.map(lambda i: api.save("/f", b"%d" % i, version).status_code, range(8)))
    assert sorted(codes) == [200] + [409] * 7
    assert target.read_bytes() == b"%d" % codes.index(200)


def test_limits_and_refusals(server: Server) -> None:
    api = Editor(server)
    one_mb = 1024 * 1024
    file_of(server, "exact", b"x" * one_mb)
    file_of(server, "large", b"x" * (one_mb + 1))
    file_of(server, "binary", b"a\0b")
    file_of(server, "latin", b"caf\xe9")
    assert api.get("me").json()["read_max_bytes"] == one_mb
    assert api.open("/large").status_code == 413
    assert api.delete("/large").status_code == 200  # make room within the quota
    version = api.open("/exact").json()["version"]
    assert api.save("/exact", b"y" * one_mb, version).status_code == 200
    assert api.open("/binary").status_code == 400
    assert api.open("/latin").status_code == 400
    assert api.open("/missing").status_code == 404
    assert api.open("/").status_code == 400
    assert api.open("/etc/passwd").status_code == 404
    version = api.open("/exact").json()["version"]
    assert api.save("/exact", b"z" * (one_mb + 1), version).status_code == 413
    assert api.save("/exact", b"a\0b", version).status_code == 400
    assert api.save("/exact", b"\xff", version).status_code == 400
    assert api.save("/exact", b"z", "").status_code == 400
    assert api.save("/new", b"z", version).status_code == 409  # saving never creates


def test_shared_content_cannot_be_edited(server: Server) -> None:
    for user in ("alice", "root"):
        api = Editor(server, user)
        for path in ("/shared/docs/guide.txt", "/skills/pdf-tools/SKILL.md"):
            version = api.open(path).json()["version"]
            response = api.save(path, b"x", version)
            assert response.json()["error"] == "READ_ONLY", (user, path)


def test_skill_rules_apply_when_saving(server: Server) -> None:
    api = Editor(server)
    api.upload("/skills", pack({"demo/SKILL.md": SKILL.format(name="demo"),
                                "demo/scripts/a.sh": "#!/bin/sh\n"}))  # fmt: skip
    opened = api.open("/skills/demo/SKILL.md").json()
    broken = api.save("/skills/demo/SKILL.md", b"no frontmatter", opened["version"])
    assert broken.json()["error"] == "SKILL_INVALID"
    assert api.open("/skills/demo/SKILL.md").json() == opened
    version = api.open("/skills/demo/scripts/a.sh").json()["version"]
    assert api.save("/skills/demo/scripts/a.sh", b"echo 1\n", version).status_code == 200
    script = server.base / "workspace/demo/tenants/alice/skills/demo/scripts/a.sh"
    assert os.access(script, os.X_OK)


def test_quota_and_permissions(server: Server) -> None:
    api = Editor(server)
    for name in ("a", "b"):
        file_of(server, name, b"x" * 1_000_000)
    file_of(server, "small", b"x")
    version = api.open("/small").json()["version"]
    assert api.save("/small", b"x" * 500_000, version).status_code == 507
    reader = Editor(server, scopes=frozenset({SCOPE_READ}))
    assert reader.open("/small").status_code == 200
    assert reader.save("/small", b"y", version).status_code == 403
    url = f"{server.url}/api/v1/projects/demo/content?path=/small&version={version}"
    assert httpx.put(url, content=b"y").status_code == 401
    client, headers = session(server)
    assert client.put(url, content=b"y").status_code == 403  # no CSRF token
    assert client.put(url, content=b"y", headers=headers).status_code == 200
    assert '"tool": "save"' in (server.base / "log" / "audit.jsonl").read_text()
