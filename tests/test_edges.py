"""Boundary cases of the file operations, glob, skills format and authentication."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from fast_sandbox.adapters.auth import oidc
from fast_sandbox.adapters.auth.platform_jwt import PlatformJwtVerifier
from fast_sandbox.adapters.auth.proxy_jwt import ProxyJwtProvider
from fast_sandbox.core import errors
from fast_sandbox.core.globbing import Glob
from fast_sandbox.services import search as search_module
from fast_sandbox.services.files import FileService
from fast_sandbox.services.skills import validate_skill_md
from tests.conftest import PROXY_KEY, Server, make_config
from tests.support.files import ALICE, build, run, search_of
from tests.support.server import mcp_calls, session, token


@pytest.fixture
def files(tmp_path: Path) -> FileService:
    service = build(tmp_path)
    run(service.write(ALICE, "/f.txt", [b"a\nb\n"]))
    run(service.write(ALICE, "/d/inner.txt", [b"x"]))
    return service


# -- file operations -----------------------------------------------------------


@pytest.mark.parametrize(
    ("operation", "args", "error"),
    [
        ("read", ("/missing",), errors.NotFound),
        ("read", ("/d",), errors.IsDirectory),
        ("read", ("/",), errors.IsDirectory),
        ("read", ("/f.txt/x",), errors.NotDirectory),
        ("read", ("/f.txt", -1), errors.InvalidArgument),
        ("read", ("/f.txt", 0, 0), errors.InvalidArgument),
        ("read", ("/f.txt", 2), errors.InvalidArgument),
        ("read", ("/a\0b",), errors.InvalidName),
        ("read", ("/" + "n" * 256,), errors.InvalidName),
        ("ls", ("/missing",), errors.NotFound),
        ("ls", ("/f.txt",), errors.NotDirectory),
        ("write", ("/d", [b"x"]), errors.IsDirectory),
        ("write", ("/f.txt/x", [b"x"]), errors.NotDirectory),
        ("write", ("/big", [b"x" * 100_001]), errors.TooLarge),
        ("edit", ("/f.txt", "", "y"), errors.InvalidArgument),
        ("edit", ("/f.txt", "a", "a"), errors.InvalidArgument),
        ("edit", ("/f.txt", "zz", "y"), errors.EditNotFound),
        ("edit", ("/missing", "a", "b"), errors.NotFound),
        ("delete", ("/missing",), errors.NotFound),
        ("mkdir", ("/d",), errors.AlreadyExists),
        ("mkdir", ("/no/parent",), errors.NotFound),
        ("glob", ("*", "/f.txt"), errors.InvalidArgument),
        ("grep", ("",), errors.InvalidArgument),
        ("grep", ("a", "/missing"), errors.NotFound),
    ],
)
def test_errors(
    files: FileService, operation: str, args: tuple[Any, ...], error: type[Exception]
) -> None:
    with pytest.raises(error):
        run(
            getattr(search_of(files) if operation in ("glob", "grep") else files, operation)(
                ALICE, *args
            )
        )


def test_sizes_at_the_limit_and_leftovers(files: FileService, tmp_path: Path) -> None:
    assert run(files.write(ALICE, "/exact", [b"x" * 100_000])).size == 100_000
    assert run(files.read(ALICE, "/exact")).size == 100_000
    with pytest.raises(errors.TooLarge):
        run(files.write(ALICE, "/f.txt", [b"y" * 60_000, b"y" * 60_000]))
    assert run(files.read(ALICE, "/f.txt")).text == "a\nb"  # the old content survives
    assert not list((tmp_path / "workspace" / "demo" / "tenants" / "alice").glob(".fs-tmp-*"))


def test_empty_binary_and_unicode_files(files: FileService) -> None:
    run(files.write(ALICE, "/empty", [b""]))
    assert run(files.read(ALICE, "/empty")).total_lines == 0
    run(files.write(ALICE, "/blob", [b"a\0b"]))
    assert run(files.read(ALICE, "/blob")).binary
    run(files.write(ALICE, "/latin", [b"caf\xe9"]))
    assert run(files.read(ALICE, "/latin")).binary
    with pytest.raises(errors.InvalidArgument):
        run(files.edit(ALICE, "/blob", "a", "c"))
    run(files.write(ALICE, "/目录/文件 名.txt", ["内容".encode()]))
    assert run(search_of(files).glob(ALICE, "**/*.txt", "/目录")).paths == ["/目录/文件 名.txt"]


def test_grep_options_and_truncation(files: FileService, monkeypatch: pytest.MonkeyPatch) -> None:
    run(files.write(ALICE, "/d/code.py", [b"Hello.*\nhello\n"]))
    assert len(run(search_of(files).grep(ALICE, "hello", "/d")).matches) == 1
    assert len(run(search_of(files).grep(ALICE, "hello", "/d", ignore_case=True)).matches) == 2
    assert len(run(search_of(files).grep(ALICE, ".*", "/d")).matches) == 1  # literal, not a regex
    assert run(search_of(files).grep(ALICE, "x", glob="*.py")).matches == []
    assert run(search_of(files).grep(ALICE, "hello", "/d/code.py")).matches[0].line == 2
    monkeypatch.setattr(search_module, "MAX_GREP_MATCHES", 1)
    assert run(search_of(files).grep(ALICE, "ello", "/d")).truncated
    monkeypatch.setattr(search_module, "GREP_SECONDS", -1.0)
    assert run(search_of(files).grep(ALICE, "ello")).truncated


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("*", "a", True),
        ("*", "a/b", False),
        ("**", "a/b/c", True),
        ("**/*.py", "a.py", True),
        ("**/*.py", "a/b/c.py", True),
        ("a/**", "a", False),
        ("a/**/z", "a/z", True),
        ("?.txt", "a.txt", True),
        ("?.txt", "ab.txt", False),
        ("[!a]*", "a.txt", False),
        ("*.{py,md}", "x.md", True),
        ("{a,b}/{c,d}", "b/d", True),
        ("[", "[", True),
        ("*", ".hidden", True),
    ],
)
def test_glob(pattern: str, path: str, expected: bool) -> None:
    assert Glob(pattern).matches(tuple(path.split("/"))) is expected


def test_hostile_glob_is_bounded() -> None:
    with pytest.raises(errors.InvalidArgument):
        Glob("x" * 513)
    with pytest.raises(errors.InvalidArgument):
        Glob("{a,b}" * 10)
    started = time.monotonic()
    assert not Glob("**/" * 50 + "nothing").matches(("a",) * 200)
    assert time.monotonic() - started < 2


# -- skill format --------------------------------------------------------------


def skill(front: str, body: str = "text") -> bytes:
    return f"---\n{front}\n---\n{body}\n".encode()


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"name: s",
        b"---\nname: s\n",
        b"\xff\xfe",
        skill("- a list"),
        skill("name: [unclosed"),
        skill("name: other\ndescription: d"),
        skill("name: s"),
        skill("name: s\ndescription: ''"),
        skill("name: s\ndescription: " + "d" * 1025),
        skill("name: s\ndescription: d\nextra: 1"),
        skill("name: s\ndescription: d", body="   "),
        skill("name: s\ndescription: d", body="x" * 1_048_576),
    ],
)
def test_invalid_skill_md(content: bytes) -> None:
    with pytest.raises(errors.SkillInvalid):
        validate_skill_md("s", content)


def test_valid_skill_md_variants() -> None:
    validate_skill_md("s", skill("name: s\ndescription: " + "d" * 1024))
    validate_skill_md("s", b"---\r\nname: s\r\ndescription: d\r\n---\r\nbody\r\n")
    validate_skill_md("s", skill("name: s\ndescription: d\nlicense: MIT\nmetadata: {a: b}"))


# -- tokens and login ----------------------------------------------------------


def test_platform_verifier_rejects_malformed_claims(tmp_path: Path) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwks = tmp_path / "jwks.json"
    jwks.write_text(json.dumps({"keys": [{**jwk, "kid": "k", "alg": "RS256"}]}))
    verifier = PlatformJwtVerifier("p", str(jwks), "aud")

    def sign(kid: str = "k", **claims: Any) -> str:
        base = {"iss": "p", "aud": "aud", "sub": "u", "exp": int(time.time()) + 60}
        return jwt.encode({**base, **claims}, key, algorithm="RS256", headers={"kid": kid})

    listed = run(verifier.verify(sign(scope=["a", "b"], act={"sub": "bot"})))
    assert listed.scopes == {"a", "b"} and listed.actor == "bot"
    assert run(verifier.verify(sign())).scopes == frozenset()
    for bad in (sign(scope=5), sign(kid="other"), "a.b.c", ""):
        with pytest.raises(errors.Unauthenticated):
            run(verifier.verify(bad))
    jwks.write_text("not json")
    with pytest.raises(errors.Unauthenticated):
        run(verifier.verify(sign()))


@pytest.mark.parametrize(
    "claims",
    [{"exp": 1}, {"preferred_username": "u"}, {"other": "u", "exp": 4_000_000_000}],
)
def test_proxy_token_rejected(tmp_path: Path, claims: dict[str, Any]) -> None:
    config = make_config(tmp_path)
    assert config.ui.proxy_public_key
    provider = ProxyJwtProvider("X-Auth", config.ui.proxy_public_key, "preferred_username")
    with pytest.raises(errors.Unauthenticated):
        run(provider.from_headers({"x-auth": jwt.encode(claims, PROXY_KEY, "RS256")}))


class IdP:
    """A fake identity provider behind an httpx transport."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        self.jwks = tmp_path / "idp.json"
        self.jwks.write_text(json.dumps({"keys": [{**jwk, "kid": "i", "alg": "RS256"}]}))
        self.claims: dict[str, Any] = {}
        self.issuer = "https://idp.test"
        self.token_status = 200
        self.methods: list[str] | None = None
        self.authorization = "https://idp.test/auth"
        self.token_request: httpx.Request | None = None
        self.userinfo: dict[str, Any] | None = None  # set to act like a provider without id_token
        real = httpx.AsyncClient
        monkeypatch.setattr(
            "httpx.AsyncClient",
            lambda **kw: real(transport=httpx.MockTransport(self.handle)),
        )  # fmt: skip

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(200, json={
                "issuer": self.issuer,
                "authorization_endpoint": self.authorization,
                "token_endpoint": "https://idp.test/token",
                "jwks_uri": str(self.jwks),
                "token_endpoint_auth_methods_supported": self.methods,
                "userinfo_endpoint": "https://idp.test/userinfo",
            })  # fmt: skip
        if request.url.path == "/userinfo":
            assert request.headers["authorization"] == "Bearer at"
            return httpx.Response(200, json=self.userinfo)
        self.token_request = request
        if self.userinfo is not None:
            return httpx.Response(self.token_status, json={"access_token": "at"})
        token = jwt.encode(self.claims, self.key, "RS256", headers={"kid": "i"})
        return httpx.Response(self.token_status, json={"id_token": token})


def test_oidc_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    idp = IdP(tmp_path, monkeypatch)
    provider = oidc.OidcProvider("https://idp.test", "client", "secret", "preferred_username")
    login = run(provider.begin("http://app/home/callback"))
    query = parse_qs(urlsplit(login.url).query)
    assert query["code_challenge_method"] == ["S256"] and query["state"] == [login.state["state"]]

    def complete(state: str | None = None, **changes: Any) -> str:
        idp.claims = {
            "iss": "https://idp.test", "aud": "client", "exp": int(time.time()) + 60,
            "nonce": login.state["nonce"], "preferred_username": "erin", **changes,
        }  # fmt: skip
        callback = {"code": "c", "state": state or login.state["state"]}
        return run(provider.complete(callback, login.state, "http://app/home/callback"))

    assert complete() == "erin"
    for bad in (
        {"state": "forged"},
        {"nonce": "other"},
        {"aud": "someone-else"},
        {"iss": "https://evil.test"},
        {"exp": int(time.time()) - 600},
        {"preferred_username": None, "nonce": "x"},
    ):
        with pytest.raises(errors.Unauthenticated):
            complete(**bad)
    with pytest.raises(errors.Unauthenticated):
        run(provider.complete({"state": "x"}, {}, "http://app/home/callback"))
    idp.token_status = 400
    with pytest.raises(errors.Unauthenticated):
        complete()


def test_oidc_issuer_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    IdP(tmp_path, monkeypatch).issuer = "https://other.test"
    provider = oidc.OidcProvider("https://idp.test", "client", None, "sub")
    with pytest.raises(errors.Unauthenticated):
        run(provider.begin("http://app/cb"))


# -- over the wire -------------------------------------------------------------


def test_mcp_edges(server: Server) -> None:
    calls: list[tuple[str, dict[str, Any]]] = [
        ("write_file", {"file_path": "/e", "content": ""}),
        ("read_file", {"file_path": "/e"}),
        ("write_file", {"file_path": "/b", "content": "a\0b"}),
        ("read_file", {"file_path": "/b"}),
        ("grep", {"pattern": "nothing"}),
        ("grep", {"pattern": "a\0b", "output_mode": "count"}),
        ("read_file", {"file_path": "/e", "limit": 0}),
        ("read_file", {}),
        ("no_such_tool", {}),
    ]
    _, *results = mcp_calls(server.url, token(server), calls[:8])
    texts = [r.content[0].text for r in results]
    assert texts[1] == "The file exists but is empty." and texts[3].startswith("Binary file")
    assert texts[4] == "No matches found" and results[6].is_error and results[7].is_error


@pytest.mark.parametrize(
    ("method", "path", "kwargs", "status"),
    [
        ("GET", "/api/v1/projects/demo/read?path=/f&offset=x", {}, 400),
        ("GET", "/api/v1/projects/demo/read?path=/missing", {}, 404),
        ("GET", "/api/v1/projects/demo/download?path=/../etc/passwd", {}, 400),
        ("GET", "/api/v1/projects/demo/raw?path=/missing.png", {}, 404),
        ("GET", "/api/v1/projects/demo/stat?path=/usr", {}, 404),
        ("GET", "/api/v1/projects/demo/list?path=%00", {}, 400),
        ("POST", "/api/v1/projects/demo/dirs", {"content": b"not json"}, 400),
        ("POST", "/api/v1/projects/demo/dirs", {"json": [1]}, 400),
        ("POST", "/api/v1/projects/demo/dirs", {"json": {}}, 409),
        ("POST", "/api/v1/projects/demo/upload?path=/", {"json": {}}, 400),
        ("POST", "/api/v1/projects/demo/upload?path=/", {"files": {"file": ("..", b"x")}}, 400),
        ("DELETE", "/api/v1/projects/demo/tree?path=/", {}, 403),
        ("POST", "/api/v1/tokens", {"json": {"name": "n", "scopes": "all"}}, 400),
        ("POST", "/api/v1/tokens", {"json": {"name": "", "scopes": ["sandbox:files.read"]}}, 400),
        ("POST", "/api/v1/tokens", {"json": {"name": "n", "scopes": []}}, 400),
        ("POST", "/api/v1/tokens", {"json": {"name": "n", "scopes": ["root"]}}, 400),
        ("POST", "/api/v1/tokens/unknown/revoke", {}, 404),
        ("PUT", "/api/v1/projects/demo/upload?path=/", {}, 405),
        ("GET", "/nowhere", {}, 404),
    ],
)
def test_web_api_edges(
    server: Server, method: str, path: str, kwargs: dict[str, Any], status: int
) -> None:
    client, headers = session(server)
    response = client.request(method, path, headers=headers, **kwargs)
    assert response.status_code == status, response.text


def test_logout_and_expired_session(server: Server) -> None:
    client, headers = session(server)
    assert client.post("/api/v1/logout", headers=headers).status_code == 200
    client.cookies.set("fs_session", headers["X-CSRF-Token"])
    assert client.get("/api/v1/projects/demo/list").status_code == 401

    async def expired() -> None:
        from fast_sandbox.adapters.storage.sql import SqlSessions, create_database
        from fast_sandbox.services.authentication import SessionService

        engine = create_database(server.base / "db" / "fs.db")
        sessions = SessionService(SqlSessions(engine), ttl_seconds=-1)
        with pytest.raises(errors.Unauthenticated):
            await sessions.resolve(await sessions.create("alice"))
        await engine.dispose()

    asyncio.run(expired())


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("write_file", {"file_path": "/s", "content": "\ud800"}),
        ("write_file", {"file_path": "/\ud800", "content": "x"}),
        ("read_file", {"file_path": "/\udcff"}),
    ],
)
def test_lone_surrogates_are_refused(server: Server, tool: str, arguments: dict[str, str]) -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments}}  # fmt: skip
    response = httpx.post(
        f"{server.url}/mcp",
        content=json.dumps(body),  # ASCII with \\ud800 escapes
        headers={
            "Authorization": f"Bearer {token(server)}",
            "X-Project": "demo",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    assert response.status_code < 500
    payload = response.json()
    assert "error" in payload or payload["result"]["isError"]


def test_names_that_are_not_utf8_can_be_listed(
    files: FileService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux allows any bytes in a name; a command can create such a file."""
    from fast_sandbox.adapters.filesystem.jail import LocalTree
    from fast_sandbox.ports.files import Entry

    real = LocalTree.listdir

    def listdir(tree: LocalTree, parts: tuple[str, ...]) -> list[Entry]:
        extra = [Entry("bad\udcff", "file", 1, 0.0)] if parts == ("d",) else []
        return [*real(tree, parts), *extra]

    monkeypatch.setattr(LocalTree, "listdir", listdir)
    names = [item.path for item in run(files.ls(ALICE, "/d"))]
    found = run(search_of(files).glob(ALICE, "bad*", "/d")).paths
    assert "/d/bad\ufffd" in names and found == ["/d/bad\ufffd"]
    json.dumps(names, ensure_ascii=False).encode()


@pytest.mark.parametrize(
    ("methods", "basic"),
    [
        (None, True),
        (["client_secret_basic", "client_secret_post"], True),
        (["client_secret_post"], False),
    ],
)
def test_oidc_client_authentication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, methods: list[str] | None, basic: bool
) -> None:
    idp = IdP(tmp_path, monkeypatch)
    idp.methods = methods
    provider = oidc.OidcProvider("https://idp.test", "client", "s:e c", "preferred_username")
    login = run(provider.begin("http://app/home/callback"))
    idp.claims = {
        "iss": "https://idp.test", "aud": "client", "exp": int(time.time()) + 60,
        "nonce": login.state["nonce"], "preferred_username": "erin",
    }  # fmt: skip
    callback = {"code": "c", "state": login.state["state"]}
    run(provider.complete(callback, login.state, "http://app/home/callback"))
    assert idp.token_request
    header = idp.token_request.headers.get("authorization", "")
    body = parse_qs(idp.token_request.content.decode())
    if basic:
        assert base64.b64decode(header.removeprefix("Basic ")) == b"client:s%3Ae+c"
        assert "client_secret" not in body
    else:
        assert not header and body["client_secret"] == ["s:e c"]


@pytest.mark.parametrize(
    ("claims", "status", "reason"),
    [
        ({}, 200, 'id_token has no "preferred_username"'),
        ({"preferred_username": "e", "aud": "other"}, 200, "InvalidAudienceError"),
        ({"preferred_username": "e"}, 400, "no id_token, HTTP 400"),
    ],
)
def test_oidc_failures_say_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    claims: dict[str, Any], status: int, reason: str,
) -> None:  # fmt: skip
    idp = IdP(tmp_path, monkeypatch)
    idp.token_status = status
    provider = oidc.OidcProvider("https://idp.test", "client", None, "preferred_username")
    login = run(provider.begin("http://app/home/callback"))
    idp.claims = {
        "iss": "https://idp.test", "aud": "client", "exp": int(time.time()) + 60,
        "nonce": login.state["nonce"], **claims,
    }  # fmt: skip
    with pytest.raises(errors.Unauthenticated, match=reason) as caught:
        callback = {"code": "c", "state": login.state["state"]}
        run(provider.complete(callback, login.state, "http://app/home/callback"))
    assert "eyJ" not in str(caught.value)


@pytest.mark.parametrize(
    ("source", "userinfo", "reason"),
    [
        ("userinfo", {"sub": "1", "preferred_username": "erin"}, None),
        ("userinfo", {"sub": "1", "name": "Erin"}, 'userinfo has no "preferred_username"'),
        ("userinfo", {"status": "error", "msg": "bad token"}, "userinfo rejected"),
        ("id_token", {"sub": "1"}, 'oidc_user_source = "userinfo"'),
    ],
)
def test_oidc_without_id_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    source: str, userinfo: dict[str, Any], reason: str | None,
) -> None:  # fmt: skip
    idp = IdP(tmp_path, monkeypatch)
    idp.userinfo = userinfo
    provider = oidc.OidcProvider("https://idp.test", "c", "s", "preferred_username", source)
    login = run(provider.begin("http://app/home/callback"))
    callback = {"code": "c", "state": login.state["state"]}

    def complete() -> str:
        return run(provider.complete(callback, login.state, "http://app/home/callback"))

    if reason is None:
        assert complete() == "erin"
    else:
        with pytest.raises(errors.Unauthenticated, match=reason):
            complete()


@pytest.mark.parametrize("endpoint", ["https://idp.test/auth", "https://idp.test/auth?tenant=acme"])
def test_an_authorization_endpoint_keeps_its_own_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    idp = IdP(tmp_path, monkeypatch)
    idp.authorization = endpoint
    provider = oidc.OidcProvider("https://idp.test", "client", None, "sub")
    url = urlsplit(run(provider.begin("http://app/cb")).url)
    query = parse_qs(url.query)
    assert url.path == "/auth" and query["response_type"] == ["code"]
    assert query.get("tenant") == (["acme"] if "tenant" in endpoint else None)
