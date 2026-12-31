"""Hostile or unlucky input must not stall, crash or fill the server."""

from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import threading
import time
import zipfile
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from fast_sandbox.adapters.audit import jsonl
from fast_sandbox.adapters.auth.jwt_common import KeySet
from fast_sandbox.adapters.filesystem.jail import LocalTree
from fast_sandbox.app import Application, create_application, token_service
from fast_sandbox.core.errors import (
    InvalidArgument,
    PathEscape,
    QuotaExceeded,
    ReadOnly,
    TooLarge,
)
from fast_sandbox.core.identity import ALL_SCOPES, SCOPE_READ, Principal
from fast_sandbox.core.paths import TEMP_PREFIX
from fast_sandbox.services import archive
from tests.conftest import Server, free_port, make_config, serve, write
from tests.support.files import search_of

ALICE = Principal("alice", "alice", ALL_SCOPES, "ui", project="demo")
needs_permissions = pytest.mark.skipif(os.getuid() == 0, reason="root ignores file permissions")


@pytest.fixture
def app(tmp_path: Path) -> Iterator[Application]:
    application = create_application(make_config(tmp_path))
    yield application
    asyncio.run(application.close())


def tenant(tmp_path: Path) -> Path:
    return tmp_path / "workspace" / "demo" / "tenants" / "alice"


# -- audit ----------------------------------------------------------------------


@pytest.mark.parametrize("word", ["token", "secret=", "--token ", "authorization:", "a" * 50 + "="])
def test_redaction_time_grows_linearly(word: str) -> None:
    started = time.monotonic()
    jsonl.redact(word * (200_000 // len(word)))
    assert time.monotonic() - started < 1  # the quadratic pattern took 11 s for half of this


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("API_KEY=abc x=1", "API_KEY=*** x=1"),
        ("export MY_TOKEN_2 = 'a b'", "export MY_TOKEN_2 = ***"),
        ('password="cut off', "password=***"),
        ("--password hunter2", "--password ***"),
        ("Authorization: Bearer abc.def", "Authorization: Bearer ***"),
        ("tokenizer count=3", "tokenizer count=3"),
    ],
)
def test_redaction_keeps_its_meaning(text: str, expected: str) -> None:
    assert jsonl.redact(text) == expected


def test_audit_records_stay_small(tmp_path: Path) -> None:
    log = jsonl.JsonlAudit(tmp_path / "a.jsonl", 10**8, 1)
    secret = "x" * (jsonl.MAX_VALUE_CHARS - 10) + " password=" + "p" * 2_000_000
    log.write({"args": {"command": secret, "list": ["a"] * 10_000, "exact": "y" * 4096}})
    log.close()
    line = (tmp_path / "a.jsonl").read_text()
    args = json.loads(line)["args"]
    assert len(line) < 12_000 and "pppp" not in line  # the secret lies across the cut
    assert f"[{len(secret)} characters, sha256 " in args["command"]
    assert len(args["list"]) == jsonl.MAX_ITEMS + 1 and args["exact"] == "y" * 4096


# -- request bodies -------------------------------------------------------------


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    config = make_config(
        tmp_path, free_port(), auth={"disabled": True}, limits={"read_mb": 1, "upload_mb": 1}
    )
    yield from serve(config, tmp_path)


def chunked(server: Server, target: str, content_type: str, chunks: int, head: bytes = b"") -> int:
    """Send a chunked body that claims to be one byte long. Return the status."""
    port = int(server.url.rsplit(":", 1)[1])
    block = b"x" * 65536
    with socket.create_connection(("127.0.0.1", port), timeout=20) as client:
        client.sendall(
            f"{target} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: {content_type}\r\n"
            "Content-Length: 1\r\nTransfer-Encoding: chunked\r\n\r\n".encode()
        )
        try:
            for piece in [head, *[block] * chunks]:
                if piece:
                    client.sendall(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
            client.sendall(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            pass  # refused before everything was sent
        return int(client.recv(200).split()[1])


def test_lying_content_length_does_not_pass_the_limits(server: Server) -> None:
    text = "text/plain"
    assert (
        chunked(server, "PUT /api/v1/projects/demo/content?path=/a&version=v", text, 40) == 413
    )  # 2.5 MiB
    head = b'--b\r\nContent-Disposition: form-data; name="file"; filename="f"\r\n\r\n'
    multipart = "multipart/form-data; boundary=b"
    assert chunked(server, "POST /api/v1/projects/demo/upload?path=/", multipart, 40, head) == 413
    assert not (server.base / "workspace" / "demo" / "tenants" / "dev" / "f").exists()


def test_json_bodies_are_limited(server: Server) -> None:
    for path in ("/api/v1/projects/demo/dirs", "/api/v1/tokens"):
        big = httpx.post(f"{server.url}{path}", content=b'{"a":"' + b"x" * 70_000 + b'"}')
        assert big.status_code == 413
    assert chunked(server, "POST /api/v1/projects/demo/dirs", "application/json", 2) == 413
    deep = httpx.post(f"{server.url}/api/v1/projects/demo/dirs", content=b"[" * 60_000)
    assert deep.status_code == 400
    assert (
        httpx.post(f"{server.url}/api/v1/projects/demo/dirs", json={"path": "/ok"}).status_code
        == 201
    )


def test_read_only_tokens_are_refused_before_the_body_is_read(tmp_path: Path) -> None:
    for running in serve(make_config(tmp_path, free_port()), tmp_path):
        tokens = running.application.services.tokens
        secret, _ = asyncio.run(tokens.create("alice", "r", frozenset({SCOPE_READ})))
        port = int(running.url.rsplit(":", 1)[1])
        for target in (
            "PUT /api/v1/projects/demo/content?path=/a&version=v",
            "POST /api/v1/projects/demo/upload?path=/",
            "POST /api/v1/projects/demo/tree?path=/",
        ):
            with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
                client.sendall(
                    f"{target} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {secret}\r\n"
                    "Content-Type: application/zip\r\nContent-Length: 1000\r\n\r\n".encode()
                )
                assert client.recv(100).split()[1] == b"403"  # no byte of the body was sent


# -- startup, skills, quota cache -----------------------------------------------


@needs_permissions
def test_unremovable_leftovers_do_not_stop_the_server(tmp_path: Path) -> None:
    removable = tenant(tmp_path) / "tmp" / f"{TEMP_PREFIX}ok"
    locked = tenant(tmp_path) / "tmp" / "ro" / f"{TEMP_PREFIX}x"
    hidden = tenant(tmp_path) / "tmp" / "noexec" / f"{TEMP_PREFIX}y"
    for path in (removable, locked, hidden):
        write(path, "1")
        os.utime(path, (0, 0))
    locked.parent.chmod(0o555)
    hidden.parent.chmod(0o600)
    try:
        asyncio.run(create_application(make_config(tmp_path)).close())
        assert locked.exists() and not removable.exists()
    finally:
        locked.parent.chmod(0o755)
        hidden.parent.chmod(0o755)


@pytest.mark.parametrize("value", ["2024-13-01", "[" * 5000, "!!python/none x"])
def test_a_broken_shared_skill_only_disables_itself(
    app: Application, tmp_path: Path, value: str
) -> None:
    skill = f"---\nname: bad\ndescription: {value}\n---\nx\n"
    write(tmp_path / "workspace" / "demo" / "shared_skills" / "bad" / "SKILL.md", skill)
    write(tenant(tmp_path) / "skills" / "mine" / "SKILL.md", skill.replace("bad", "mine"))

    async def check() -> None:
        files = app.services.files
        names = [item.path for item in await files.ls(ALICE, "/skills")]
        assert "/skills/pdf-tools" in names and "/skills/bad" not in names
        assert "mine" in await files.skill_problems(ALICE)

    asyncio.run(check())


@needs_permissions
def test_an_unreadable_shared_skill_only_disables_itself(app: Application, tmp_path: Path) -> None:
    skill = tmp_path / "workspace" / "demo" / "shared_skills" / "locked"
    write(skill / "SKILL.md", "---\nname: locked\ndescription: d\n---\nx\n")
    (skill / "SKILL.md").chmod(0)
    try:
        listed = asyncio.run(app.services.files.ls(ALICE, "/skills"))
        assert [item.path for item in listed] == ["/skills/pdf-tools"]
    finally:
        (skill / "SKILL.md").chmod(0o644)


def test_write_succeeds_when_a_command_ends_during_it(
    app: Application, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = app.services.files
    used = files.workspace.usage.used

    def then_a_command_ends(*args: Any) -> tuple[int, int]:
        value = used(*args)
        files.workspace.usage.invalidate("alice")
        return value

    monkeypatch.setattr(files.workspace.usage, "used", then_a_command_ends)
    asyncio.run(files.write(ALICE, "/f", [b"x"]))
    assert (tenant(tmp_path) / "f").read_bytes() == b"x"


def test_a_scan_overtaken_by_a_command_is_not_cached(app: Application) -> None:
    files = app.services.files

    class Tree:
        def usage(self) -> tuple[int, int]:
            files.workspace.usage.invalidate("alice")  # the command ends while the tree is scanned
            return 5, 1

    assert files.workspace.usage.used("alice", "demo", Tree()) == (5, 1)  # type: ignore[arg-type]
    assert "alice" not in files.workspace.usage._usage


# -- unusual permissions --------------------------------------------------------


@needs_permissions
@pytest.mark.parametrize("mode", [0o000, 0o300, 0o600])
def test_unreadable_directories(app: Application, tmp_path: Path, mode: int) -> None:
    files = app.services.files
    write(tenant(tmp_path) / "open" / "a.txt", "needle")
    write(tenant(tmp_path) / "locked" / "b.txt", "needle")
    (tenant(tmp_path) / "locked").chmod(mode)

    async def check() -> None:
        found = await search_of(files).grep(ALICE, "needle", "/")
        assert [m.path for m in found.matches if "open" in m.path] == ["/open/a.txt"]
        assert found.truncated  # and it says the result is incomplete
        globbed = await search_of(files).glob(ALICE, "**/*.txt")
        assert "/open/a.txt" in globbed.paths and globbed.truncated
        with pytest.raises(QuotaExceeded, match="cannot be read"):  # not counted as empty
            await files.write(ALICE, "/new", [b"x"])
        with pytest.raises(ReadOnly):
            await search_of(files).glob(ALICE, "*", "/locked")
        await files.delete(ALICE, "/locked")
        await files.write(ALICE, "/new", [b"x"])

    try:
        asyncio.run(check())
        assert not (tenant(tmp_path) / "locked").exists()
    finally:
        if (tenant(tmp_path) / "locked").exists():
            (tenant(tmp_path) / "locked").chmod(0o755)


@needs_permissions
def test_delete_and_replace_read_only_folders(app: Application, tmp_path: Path) -> None:
    for name in ("gone", "swap"):
        write(tenant(tmp_path) / name / "sub" / "deep" / "f", "1")
        (tenant(tmp_path) / name / "sub" / "deep").chmod(0o555)
        # An unreadable folder can be deleted, but not replaced: its size is unknown.
        (tenant(tmp_path) / name / "sub").chmod(0o000 if name == "gone" else 0o555)
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as zipped:
        zipped.writestr("swap/new", "2")

    async def check() -> None:
        await app.services.files.delete(ALICE, "/gone")
        packed.seek(0)
        await app.services.tree.upload(ALICE, "personal", "/", packed)

    asyncio.run(check())
    assert sorted(os.listdir(tenant(tmp_path))).count("gone") == 0
    assert os.listdir(tenant(tmp_path) / "swap") == ["new"]
    assert not [n for n in os.listdir(tenant(tmp_path)) if n.startswith(TEMP_PREFIX)]


@needs_permissions
def test_removing_a_tree_never_changes_permissions_through_a_link(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o500)
    root = tmp_path / "root"
    (root / "d").mkdir(parents=True)
    (root / "d" / "link").symlink_to(outside)
    (root / "top").symlink_to(outside)
    tree = LocalTree(str(root))
    tree.remove(("d",), recursive=True)
    tree.remove(("top",), recursive=True)
    assert outside.stat().st_mode & 0o777 == 0o500
    outside.chmod(0o700)


@pytest.mark.parametrize("planted", ["link", "file"])
def test_placeholder_creation_never_follows_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, planted: str
) -> None:
    from fast_sandbox.adapters.filesystem import jail

    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    looked = jail._lstat

    def then_something_appears(fd: int, name: str) -> os.stat_result | None:
        found = looked(fd, name)
        if found is None and name == "p" and not os.path.lexists(root / "p"):
            if planted == "link":
                (root / "p").symlink_to(outside)
            else:
                (root / "p").write_text("")
        return found

    monkeypatch.setattr(jail, "_lstat", then_something_appears)
    if planted == "link":
        with pytest.raises(PathEscape):
            LocalTree(str(root)).ensure_file(("p",))
    else:
        LocalTree(str(root)).ensure_file(("p",))  # a regular file is what was wanted
    assert not outside.exists()


# -- token limit and archives ---------------------------------------------------


def test_parallel_requests_cannot_pass_the_token_limit(tmp_path: Path) -> None:
    async def check() -> None:
        tokens, engine = token_service(make_config(tmp_path))
        try:
            results = await asyncio.gather(
                *(tokens.create("alice", "t", frozenset({SCOPE_READ})) for _ in range(60)),
                return_exceptions=True,
            )
            assert sum(isinstance(r, InvalidArgument) for r in results) == 40
            assert len(await tokens.list("alice")) == 20
            await tokens.create("bob", "t", frozenset({SCOPE_READ}))  # limits are per user
        finally:
            await engine.dispose()

    asyncio.run(check())


def zipped_folder(ignored: int, content: bytes = b"1", comment: bytes = b"") -> io.BytesIO:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as zipped:
        for number in range(ignored):  # ignored entries do not count towards the entry limit
            zipped.writestr(f"top/.git/{number:0100}", "")
        zipped.writestr("top/a", content)
        zipped.comment = comment
    packed.seek(0)
    return packed


@pytest.mark.parametrize("entries", [20_000, 70_000])  # the second needs zip64 records
def test_huge_zip_directory_is_refused_before_it_is_parsed(
    monkeypatch: pytest.MonkeyPatch, entries: int
) -> None:
    packed = zipped_folder(entries)
    monkeypatch.setattr(zipfile, "ZipInfo", lambda *a, **k: pytest.fail("parsed"))
    with pytest.raises(TooLarge, match="too many entries"):
        archive.read_zip(packed, 1000)


def test_archives_within_the_directory_limit_are_read() -> None:
    # A directory just below the limit, the longest comment, and content far above the limit.
    content = os.urandom(3 * archive.MAX_DIRECTORY_BYTES)
    size = archive.MAX_DIRECTORY_BYTES // 160
    result = archive.read_zip(zipped_folder(size, content, b"c" * 65535), len(content))
    assert result.name == "top" and result.size == len(content)
    result.close()


# -- signing keys ---------------------------------------------------------------


class Jwks:
    """A key endpoint that counts requests and can be made to fail."""

    def __init__(self) -> None:
        self.keys: list[dict[str, Any]] = []
        self.requests = 0
        self.status = 200
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.requests += 1
                time.sleep(0.05)
                self.send_response(outer.status)
                self.end_headers()
                self.wfile.write(json.dumps({"keys": outer.keys}).encode())

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/jwks"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def add(self, kid: str) -> str:
        """Publish a new key and return a token signed with it."""
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        self.keys.append({**jwk, "kid": kid, "use": "sig", "alg": "RS256"})
        return jwt.encode({}, key, algorithm="RS256", headers={"kid": kid})


@pytest.fixture
def jwks() -> Iterator[Jwks]:
    endpoint = Jwks()
    yield endpoint
    endpoint.server.shutdown()
    endpoint.server.server_close()


def later(keys: KeySet, seconds: float) -> None:
    keys._fetched -= seconds
    keys._attempted -= seconds


def test_removed_keys_stop_working_and_new_keys_are_found(jwks: Jwks) -> None:
    async def check() -> None:
        keys, first = KeySet(jwks.url), jwks.add("k1")
        await keys.key_for(first)
        await keys.key_for(first)
        assert jwks.requests == 1
        jwks.keys.clear()
        second = jwks.add("k2")
        with pytest.raises(jwt.PyJWTError):  # within the cooldown: no refetch
            await keys.key_for(second)
        later(keys, KeySet.COOLDOWN)
        await keys.key_for(second)
        with pytest.raises(jwt.PyJWTError):  # k1 is no longer published
            await keys.key_for(first)
        assert jwks.requests == 2

    asyncio.run(check())


def test_unknown_keys_and_failures_cause_one_fetch(jwks: Jwks) -> None:
    async def check() -> None:
        keys, good = KeySet(jwks.url), jwks.add("k1")
        jwks.status = 503
        bogus = [jwt.encode({}, "s" * 32, headers={"kid": str(n)}) for n in range(40)]
        results = await asyncio.gather(*map(keys.key_for, bogus), return_exceptions=True)
        assert jwks.requests == 1 and all(isinstance(r, jwt.PyJWTError) for r in results)
        jwks.status = 200
        with pytest.raises(jwt.PyJWTError):  # the failure is remembered for a while
            await keys.key_for(good)
        later(keys, KeySet.COOLDOWN)
        await asyncio.gather(*(keys.key_for(good) for _ in range(20)))
        assert jwks.requests == 2
        later(keys, KeySet.LIFESPAN)  # expired keys are not used when the endpoint is down
        jwks.status = 503
        with pytest.raises(jwt.PyJWTError):
            await keys.key_for(good)

    asyncio.run(check())
