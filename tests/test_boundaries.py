"""Adversarial cases: symbolic links, extreme shapes, concurrency, roles and quota."""

from __future__ import annotations

import io
import json
import os
import resource
import time
import zipfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from tests.conftest import SKILL, Server, free_port, make_config, serve
from tests.support.tree import Api, pack


@pytest.fixture
def key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def server(tmp_path: Path, key: rsa.RSAPrivateKey) -> Iterator[Server]:
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwks = tmp_path / "jwks.json"
    jwks.write_text(json.dumps({"keys": [{**jwk, "kid": "k", "alg": "RS256"}]}))
    auth: dict[str, object] = {
        "admins": ["root"],
        "platform_issuer": "p",
        "platform_jwks": str(jwks),
    }
    limits: dict[str, object] = {"upload_mb": 1, "storage_mb": 2}
    yield from serve(make_config(tmp_path, free_port(), auth=auth, limits=limits), tmp_path)


def outside(server: Server) -> Path:
    target = server.base / "outside"
    target.mkdir()
    (target / "secret").write_text("host secret")
    return target


@pytest.mark.parametrize("path", ["/link", "/link/sub", "/real/link"])
def test_upload_and_delete_never_follow_links(server: Server, path: str) -> None:
    api, target = Api(server), outside(server)
    api.upload("/", pack({"real/x": ""}))
    root = server.base / "workspace" / "demo" / "tenants" / "alice"
    os.symlink(target, root / "link")
    os.symlink(target, root / "real" / "link")
    assert api.upload(path, pack({"evil/x": "1"})).json()["error"] == "PATH_ESCAPE"
    assert api.delete(f"{path}/secret").json()["error"] == "PATH_ESCAPE"
    assert sorted(p.name for p in target.iterdir()) == ["secret"]


def test_replacing_or_deleting_a_link_leaves_its_target(server: Server) -> None:
    api, target = Api(server), outside(server)
    api.get("list", path="/")
    root = server.base / "workspace" / "demo" / "tenants" / "alice"
    os.symlink(target, root / "victim")
    assert api.upload("/", pack({"victim/x": "1"})).json()["error"] == "PATH_ESCAPE"
    api.upload("/", pack({"box/x": ""}))
    os.symlink(target, root / "box" / "inner")
    assert api.upload("/", pack({"box/y": ""})).status_code == 201  # replaces the whole folder
    os.symlink(target, root / "box" / "inner")
    assert api.delete("/box").status_code == 200
    assert api.delete("/victim").status_code == 200
    assert (target / "secret").read_text() == "host secret"


def test_administrator_delete_does_not_follow_links_in_shared(server: Server) -> None:
    admin, target = Api(server, "root"), outside(server)
    os.symlink(target, server.base / "workspace" / "demo" / "shared" / "link")
    assert admin.delete("/shared/link/secret").json()["error"] == "PATH_ESCAPE"
    assert admin.delete("/shared/link").status_code == 200
    assert (target / "secret").exists()


def deep(levels: int, top: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(top + "/d" * levels + "/f", "x")
    return buffer.getvalue()


@pytest.mark.parametrize("levels", [126, 127, 1500])
def test_deep_folders_never_break_the_server(server: Server, levels: int) -> None:
    api = Api(server)
    response = api.upload("/", deep(levels, "deep"))
    assert response.status_code == (201 if levels <= 126 else 400), response.text
    for again in (api.get("list", path="/"), api.upload("/", pack({"other/x": "1"}))):
        assert again.status_code < 400, again.text
    if response.status_code == 201:
        assert api.delete("/deep").status_code == 200


def test_deep_tree_made_by_a_command_can_still_be_managed(server: Server) -> None:
    api = Api(server)
    api.get("list", path="/")
    fd = os.open(server.base / "workspace" / "demo" / "tenants" / "alice", os.O_RDONLY)
    for name in ["made", *["d"] * 1500]:  # one level at a time, as a shell loop would
        os.mkdir(name, dir_fd=fd)
        fd, previous = os.open(name, os.O_RDONLY, dir_fd=fd), fd
        os.close(previous)
    os.close(fd)
    assert api.upload("/", pack({"other/x": "1"})).status_code == 201
    assert api.delete("/made").status_code == 200


def test_deep_skill_folders_are_reported_not_crashing(server: Server) -> None:
    api = Api(server)
    api.upload("/skills", pack({"s/SKILL.md": SKILL.format(name="s")}))
    response = api.upload("/skills/s", deep(1500, "scripts"))
    assert response.status_code in (201, 400, 413), response.text
    assert api.get("list", path="/skills").status_code == 200


def test_replacing_a_folder_near_the_quota(server: Server) -> None:
    api = Api(server)
    content = pack({"big/f": "0" * 900_000})
    assert api.upload("/", content).status_code == 201
    assert api.upload("/copy", content).status_code == 201
    response = api.upload("/", content)  # replacing does not add to what is stored
    assert response.status_code == 201, response.text


def test_concurrent_uploads_of_one_folder_leave_one_complete_result(server: Server) -> None:
    api = Api(server)
    versions = [pack({f"same/{i}-{n}": str(i) for n in range(20)}) for i in range(6)]
    with ThreadPoolExecutor(6) as pool:
        codes = [r.status_code for r in pool.map(lambda c: api.upload("/", c), versions)]
    assert codes == [201] * 6
    root = server.base / "workspace" / "demo" / "tenants" / "alice"
    names = {p.name.split("-")[0] for p in (root / "same").iterdir()}
    assert len(names) == 1 and len(list((root / "same").iterdir())) == 20
    assert not list(root.glob(".fs-tmp-*"))


def test_concurrent_edits_are_not_lost(server: Server) -> None:
    from tests.support.server import mcp_calls, token

    credential = token(server)
    marks = "".join(f"<{i}>" for i in range(8))
    mcp_calls(server.url, credential, [("write_file", {"file_path": "/c", "content": marks})])

    def edit(i: int) -> None:
        call = {"file_path": "/c", "old_string": f"<{i}>", "new_string": f"[{i}]"}
        mcp_calls(server.url, credential, [("edit_file", call)])

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(edit, range(8)))
    text = (server.base / "workspace" / "demo" / "tenants" / "alice" / "c").read_text()
    assert text == "".join(f"[{i}]" for i in range(8))


def test_platform_token_is_never_administrator(server: Server, key: rsa.RSAPrivateKey) -> None:
    claims = {
        "iss": "p",
        "aud": f"{server.url}/mcp",
        "sub": "root",
        "scope": "sandbox:files.read sandbox:files.write",
        "exp": int(time.time()) + 60,
    }
    signed = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "k"})
    headers = {"Authorization": f"Bearer {signed}", "Content-Type": "application/zip"}
    url = f"{server.url}/api/v1"
    assert httpx.get(f"{url}/me", headers=headers).json()["system_admin"] is False
    shared = httpx.post(
        f"{url}/projects/demo/tree?scope=shared&path=/shared",
        content=pack({"a/x": ""}),
        headers=headers,
    )
    assert shared.status_code == 403
    assert (
        httpx.delete(f"{url}/projects/demo/tree?path=/shared/docs", headers=headers).status_code
        == 403
    )


def test_upload_without_a_length_is_refused(server: Server) -> None:
    api = Api(server)
    headers = {**api.auth, "Content-Type": "application/zip"}
    chunks = iter([pack({"a/x": ""})])  # sent chunked, without Content-Length
    response = httpx.post(
        f"{server.url}/api/v1/projects/demo/tree?path=/", content=chunks, headers=headers
    )
    assert response.status_code == 413


@pytest.mark.parametrize(
    ("name", "status"), [("n" * 255, 201), ("n" * 256, 400), ("中" * 85, 201), ("中" * 86, 400)]
)
def test_name_length_is_counted_in_bytes(server: Server, name: str, status: int) -> None:
    assert Api(server).upload("/", pack({f"{name}/x": ""})).status_code == status


def test_password_protected_and_truncated_archives(server: Server) -> None:
    api = Api(server)
    content = bytearray(pack({"a/x": "hello"}))
    for offset in (6, content.index(b"PK\x01\x02") + 8):
        content[offset] |= 1  # the "encrypted" flag
    assert api.upload("/", bytes(content)).status_code == 400
    whole = pack({"a/x": "hello" * 100})
    assert api.upload("/", whole[: len(whole) // 2]).status_code == 400


def test_traversal_holds_few_descriptors(tmp_path: Path) -> None:
    """Linux allows 1024 descriptors by default; a command can build far deeper trees."""
    from fast_sandbox.adapters.filesystem.jail import LocalTree

    fd = os.open(tmp_path, os.O_RDONLY)
    for name in ["made", *["d"] * 600]:
        os.mkdir(name, dir_fd=fd)
        fd, previous = os.open(name, os.O_RDONLY, dir_fd=fd), fd
        os.close(previous)
    with open(os.open("f", os.O_WRONLY | os.O_CREAT, dir_fd=fd), "w") as handle:
        handle.write("12345")
    os.close(fd)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, hard))
    try:
        tree = LocalTree(str(tmp_path))
        assert tree.disk_usage() == 5
        tree.remove(("made",), recursive=True)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert list(tmp_path.iterdir()) == []


def test_overwriting_near_the_quota(server: Server) -> None:
    api = Api(server)
    upload = f"{server.url}/api/v1/projects/demo/upload?path=/&overwrite=true"

    def put(name: str, size: int) -> int:
        files = {"file": (name, b"0" * size)}
        return httpx.post(upload, files=files, headers=api.auth).status_code

    assert [put("a", 1_000_000), put("b", 1_000_000)] == [201, 201]
    assert put("a", 1_000_000) == 201  # same size again
    assert put("a", 10) == 201
    assert put("c", 1_000_000) == 201
    assert put("a", 200_000) == 507
