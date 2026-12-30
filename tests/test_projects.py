"""Projects over HTTP and MCP: creation, roles, isolation, shared content and quotas."""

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

from fast_sandbox.core import errors
from fast_sandbox.core.identity import ALL_SCOPES, SCOPE_READ, Principal
from tests.conftest import (
    Server,
    add_project,
    free_port,
    home_dir,
    make_config,
    project_dir,
    serve,
    tenant_dir,
)
from tests.test_server import session, token
from tests.test_tree import pack, skill

MB = 1024 * 1024
HOME = "/api/v1/me"


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    auth: dict[str, object] = {"admins": ["root"]}
    limits: dict[str, object] = {"projects_per_user": 2, "upload_mb": 4, "storage_mb": 1,
                                 "home_mb": 1, "shared_mb": 1}  # fmt: skip
    config = make_config(tmp_path, free_port(), auth=auth, limits=limits)
    yield from serve(config, tmp_path)


class User:
    """A signed-in browser session."""

    def __init__(self, server: Server, name: str) -> None:
        self.server, self.name = server, name
        self.http, self.headers = session(server, name)

    def get(self, url: str, **params: str) -> httpx.Response:
        return self.http.get(f"/api/v1/{url}", params=params)

    def send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        kwargs["headers"] = {**self.headers, **kwargs.get("headers", {})}
        return self.http.request(method, f"/api/v1/{url}", **kwargs)

    def create(self, name: str, auto_join: bool = True) -> httpx.Response:
        return self.send("POST", "projects", json={"name": name, "auto_join": auto_join})

    def upload(self, project: str, path: str, files: dict[str, str], scope: str) -> httpx.Response:
        return self.send(
            "POST",
            f"projects/{project}/tree",
            params={"path": path, "scope": scope},
            content=pack(files),
            headers={"Content-Type": "application/zip"},
        )

    def put(self, project: str, path: str, size: int = 1) -> httpx.Response:
        """Upload one file of ``size`` bytes."""
        directory, _, name = path.rpartition("/")
        return self.send(
            "POST",
            f"projects/{project}/upload",
            params={"path": directory or "/", "overwrite": "true"},
            files={"file": (name, b"x" * size)},
        )

    def delete(self, project: str, path: str) -> httpx.Response:
        return self.send("DELETE", f"projects/{project}/tree", params={"path": path})

    def names(self, project: str, path: str = "/") -> list[str]:
        response = self.get(f"projects/{project}/list", path=path)
        assert response.status_code == 200, response.text
        return [entry["name"] for entry in response.json()["entries"]]

    def projects(self) -> dict[str, str | None]:
        return {p["name"]: p["role"] for p in self.get("projects").json()["projects"]}

    @property
    def home(self) -> str:
        return str(self.get("me").json()["home"])


def members(user: User, project: str) -> dict[str, str]:
    body = user.get(f"projects/{project}/members").json()
    return {m["username"]: m["role"] for m in body["members"]}


# -- creating and listing -------------------------------------------------------


def test_creator_becomes_administrator(server: Server) -> None:
    alice = User(server, "alice")
    made = alice.create("alpha")
    assert made.status_code == 201
    assert made.json() == {"name": "alpha", "role": "admin", "auto_join": True}
    for part in ("tenants", "shared", "shared_skills"):
        assert (project_dir(server.base, "alpha") / part).is_dir()
    assert alice.projects() == {"alpha": "admin"}
    assert members(alice, "alpha") == {"alice": "admin"}
    assert alice.send("POST", "projects", json={"name": "beta"}).json()["auto_join"] is True


@pytest.mark.parametrize(
    "name", ["", "Alpha", "1a", "_trash", "..", ".", "a/b", "a b", "项目", "a" * 64]
)
def test_invalid_project_names(server: Server, name: str) -> None:
    response = User(server, "alice").create(name)
    assert response.status_code == 400, response.text
    assert sorted(p.name for p in (server.base / "workspace").iterdir()) == ["demo"]


@pytest.mark.parametrize(
    "body", [{}, {"name": 5}, {"name": "ok", "auto_join": "yes"}, {"name": "ok", "auto_join": 1}]
)
def test_invalid_project_body(server: Server, body: dict[str, Any]) -> None:
    assert User(server, "alice").send("POST", "projects", json=body).status_code == 400


def test_names_are_unique_and_the_number_is_limited(server: Server) -> None:
    alice, bob = User(server, "alice"), User(server, "bob")
    assert alice.create("a" * 63).status_code == 201  # the longest name
    assert bob.create("a" * 63).status_code == 409
    assert alice.create("demo").status_code == 409
    assert alice.create("second").status_code == 201
    third = alice.create("third")
    assert third.status_code == 507 and "at most 2" in third.json()["message"]
    assert bob.create("third").status_code == 201  # the limit is per user


def test_only_a_browser_session_manages_projects(server: Server) -> None:
    bearer = {"Authorization": f"Bearer {token(server)}"}
    url = f"{server.url}/api/v1/projects"
    assert httpx.post(url, json={"name": "x"}, headers=bearer).status_code == 401
    assert httpx.post(url, json={"name": "x"}).status_code == 401
    assert httpx.post(f"{url}/demo/join", headers=bearer).status_code == 401
    assert httpx.get(f"{url}/demo/members", headers=bearer).status_code == 401
    assert httpx.get(f"{url}/demo/shadowed", headers=bearer).status_code == 401
    for method, path in (
        ("PATCH", "/demo"),
        ("DELETE", "/demo"),
        ("PUT", "/demo/members/bob"),
        ("DELETE", "/demo/members/bob"),
        ("DELETE", "/demo/shadowed?path=/x"),
    ):
        assert httpx.request(method, url + path, headers=bearer, json={}).status_code == 401
    alice = User(server, "alice")
    assert alice.http.post("/api/v1/projects", json={"name": "x"}).status_code == 403  # no CSRF
    # Listing and reading a project work with a token.
    assert httpx.get(url, headers=bearer).json() == {"projects": []}
    assert httpx.get(f"{url}/demo", headers=bearer).json()["role"] == "member"
    assert [p["name"] for p in httpx.get(url, headers=bearer).json()["projects"]] == ["demo"]


# -- joining and visibility -----------------------------------------------------


def test_open_projects_are_joined_on_first_use(server: Server) -> None:
    alice, bob = User(server, "alice"), User(server, "bob")
    alice.create("open")
    assert bob.projects() == {}
    assert bob.names("open")
    assert bob.projects() == {"open": "member"}
    audit = (server.base / "log" / "audit.jsonl").read_text()
    joins = [json.loads(line) for line in audit.splitlines() if '"join_project"' in line]
    assert [(j["sub"], j["project"]) for j in joins] == [("bob", "open")]


def test_closed_and_missing_projects_look_the_same(server: Server) -> None:
    alice, bob = User(server, "alice"), User(server, "bob")
    alice.create("closed", auto_join=False)

    def requests(project: str) -> list[httpx.Response]:
        return [
            bob.get(f"projects/{project}"),
            bob.get(f"projects/{project}/list", path="/"),
            bob.send("POST", f"projects/{project}/join"),
            bob.put(project, "/f"),
            bob.send("DELETE", f"projects/{project}"),
        ]

    refusal = {"error": "NOT_FOUND", "message": "no such project"}
    for closed, missing in zip(requests("closed"), requests("missing"), strict=True):
        assert closed.status_code == missing.status_code == 404
        assert closed.json() == missing.json() == refusal
    assert all(response.status_code == 404 for response in requests("Not_A_Name"))
    assert not (project_dir(server.base, "closed") / "tenants" / "bob").exists()
    assert not (server.base / "workspace" / "missing").exists()
    # Added by name, before ever signing in, the user gets in.
    assert (
        alice.send("PUT", "projects/closed/members/bob", json={"role": "member"}).status_code == 200
    )
    assert bob.names("closed")
    assert bob.send("POST", "projects/closed/join").json()["role"] == "member"  # already a member


def test_join_button(server: Server) -> None:
    alice, bob = User(server, "alice"), User(server, "bob")
    alice.create("open")
    assert bob.send("POST", "projects/open/join").json() == {
        "name": "open",
        "role": "member",
        "auto_join": True,
    }
    assert alice.send("POST", "projects/open/join").json()["role"] == "admin"  # unchanged


# -- roles ----------------------------------------------------------------------


def test_members_cannot_manage(server: Server) -> None:
    alice, bob = User(server, "alice"), User(server, "bob")
    alice.create("alpha")
    bob.names("alpha")
    for response in (
        bob.get("projects/alpha/members"),
        bob.send("PATCH", "projects/alpha", json={"auto_join": False}),
        bob.send("DELETE", "projects/alpha"),
        bob.send("PUT", "projects/alpha/members/bob", json={"role": "admin"}),
        bob.send("DELETE", "projects/alpha/members/alice"),
    ):
        assert response.status_code == 403, response.text
    assert members(alice, "alpha") == {"alice": "admin", "bob": "member"}


def test_administrators_manage_members(server: Server) -> None:
    alice, bob = User(server, "alice"), User(server, "bob")
    alice.create("alpha")
    assert (
        alice.send("PUT", "projects/alpha/members/bob", json={"role": "admin"}).status_code == 200
    )
    assert members(bob, "alpha") == {"alice": "admin", "bob": "admin"}
    assert (
        bob.send("PUT", "projects/alpha/members/alice", json={"role": "member"}).status_code == 200
    )
    assert alice.get("projects/alpha/members").status_code == 403  # effective at once
    assert bob.send("DELETE", "projects/alpha/members/alice").status_code == 200
    assert bob.send("DELETE", "projects/alpha/members/alice").status_code == 404
    assert alice.names("alpha")  # an open project takes a removed user back
    assert members(bob, "alpha")["alice"] == "member"
    bob.send("DELETE", "projects/alpha/members/alice")
    assert (
        bob.send("PATCH", "projects/alpha", json={"auto_join": False}).json()["auto_join"] is False
    )
    assert alice.get("projects/alpha/list").status_code == 404  # now removal lasts
    assert (tenant_dir(server.base, "alice", "alpha")).is_dir()  # the files stay


@pytest.mark.parametrize(
    ("username", "body"),
    [
        ("bob", {}),
        ("bob", {"role": "owner"}),
        ("bob", {"role": "blocked"}),
        ("Bad", {"role": "member"}),
    ],
)
def test_invalid_member_changes(server: Server, username: str, body: dict[str, str]) -> None:
    alice = User(server, "alice")
    alice.create("alpha")
    assert alice.send("PUT", f"projects/alpha/members/{username}", json=body).status_code == 400
    assert members(alice, "alpha") == {"alice": "admin"}


@pytest.mark.parametrize("body", [{}, {"auto_join": "no"}, {"auto_join": 0}])
def test_invalid_project_update(server: Server, body: dict[str, Any]) -> None:
    alice = User(server, "alice")
    alice.create("alpha")
    assert alice.send("PATCH", "projects/alpha", json=body).status_code == 400


def test_the_last_administrator_stays(server: Server) -> None:
    alice, root = User(server, "alice"), User(server, "root")
    alice.create("alpha")
    demote = alice.send("PUT", "projects/alpha/members/alice", json={"role": "member"})
    assert demote.status_code == 409
    assert alice.send("DELETE", "projects/alpha/members/alice").status_code == 409
    assert root.send("DELETE", "projects/alpha/members/alice").status_code == 409
    assert (
        alice.send("PUT", "projects/alpha/members/alice", json={"role": "admin"}).status_code == 200
    )
    # A system administrator appoints another one first.
    assert root.send("PUT", "projects/alpha/members/bob", json={"role": "admin"}).status_code == 200
    assert root.send("DELETE", "projects/alpha/members/alice").status_code == 200


def test_system_administrator_reaches_every_project(server: Server) -> None:
    alice, root = User(server, "alice"), User(server, "root")
    alice.create("closed", auto_join=False)
    assert root.projects() == {"closed": None, "demo": None}
    assert root.names("closed")
    assert members(root, "closed") == {"alice": "admin"}  # using it does not make root a member
    assert root.get("projects/closed").json()["role"] is None
    assert root.send("DELETE", "projects/closed").status_code == 200


def test_personal_files_are_private_to_their_owner(server: Server) -> None:
    alice, bob = User(server, "alice"), User(server, "bob")
    alice.create("alpha")
    alice.put("alpha", "/mine.txt")
    bob.put("alpha", "/his.txt")
    assert "mine.txt" not in bob.names("alpha") and "his.txt" not in alice.names("alpha")


# -- isolation between projects -------------------------------------------------


def test_projects_are_separate_and_home_is_shared(server: Server) -> None:
    alice = User(server, "alice")
    alice.create("alpha")
    alice.create("beta")
    assert alice.put("alpha", "/only-alpha").status_code == 201
    assert alice.put("alpha", f"{alice.home}/.cache").status_code == 201
    assert alice.upload("alpha", "/shared", {"notes/a.md": "a"}, "shared").status_code == 201
    assert alice.upload("alpha", "/skills", skill("review"), "shared").status_code == 201

    assert "only-alpha" not in alice.names("beta")
    assert alice.names("beta", "/shared") == [] and alice.names("beta", "/skills") == []
    assert alice.names("alpha", "/shared") == ["notes"]
    assert alice.names("alpha", "/skills") == ["review"]
    for project in ("alpha", "beta"):
        assert ".cache" in alice.names(project, alice.home)
        assert ".npmrc" in alice.names(project, alice.home)  # shared HOME, everywhere
    assert (home_dir(server.base) / ".cache").is_file()


# -- shared content -------------------------------------------------------------


def test_who_may_change_shared_content(server: Server) -> None:
    alice, bob, root = User(server, "alice"), User(server, "bob"), User(server, "root")
    alice.create("alpha")
    bob.create("beta")
    alice.names("beta")  # a member there
    home = alice.home

    assert bob.upload("alpha", "/shared", {"x/y": ""}, "shared").status_code == 403
    assert bob.upload("alpha", "/skills", skill("s"), "shared").status_code == 403
    assert alice.upload("beta", "/shared", {"x/y": ""}, "shared").status_code == 403
    assert alice.upload("alpha", home, {".tool/t": ""}, "shared").status_code == 403
    assert alice.upload("alpha", "/shared", {"doc/a": "1"}, "shared").status_code == 201
    assert alice.upload("alpha", "/skills", skill("mine"), "shared").status_code == 201
    assert root.upload("alpha", home, {".tool/t": ""}, "shared").status_code == 201
    assert root.upload("beta", "/shared", {"r/r": ""}, "shared").status_code == 201

    bob.names("alpha")
    assert bob.delete("alpha", "/shared/doc").status_code == 403
    assert bob.delete("alpha", "/skills/mine").status_code == 403
    assert alice.delete("alpha", f"{home}/.tool").status_code == 403
    assert alice.delete("beta", "/shared/r").status_code == 403  # only a member of beta
    assert alice.delete("alpha", "/shared/doc").json()["removed"] == "shared"
    assert alice.delete("alpha", "/skills/mine").json()["removed"] == "shared"
    assert root.delete("alpha", f"{home}/.tool").json()["removed"] == "shared"


def test_nothing_personal_may_take_a_shared_name(server: Server) -> None:
    alice = User(server, "alice")
    home = alice.home
    for response in (
        alice.put("demo", f"{home}/.npmrc"),
        alice.put("demo", "/shared/new"),
        alice.upload("demo", "/skills", skill("pdf-tools"), "personal"),
        alice.upload("demo", home, {".mytool/x": ""}, "personal"),
    ):
        assert response.status_code == 403 and response.json()["error"] == "READ_ONLY"


# -- quotas ---------------------------------------------------------------------


def test_each_project_and_home_have_their_own_quota(server: Server) -> None:
    alice = User(server, "alice")
    alice.create("alpha")
    most = MB - 1000
    assert alice.put("alpha", "/big", most).status_code == 201
    assert alice.put("demo", "/big", most).status_code == 201
    assert alice.put("demo", f"{alice.home}/big", most).status_code == 201
    for path in ("/more", f"{alice.home}/more"):
        assert alice.put("alpha", path, 2000).status_code == 507, path
        assert alice.put("alpha", path, 100).status_code == 201, path
    bob = User(server, "bob")
    assert bob.put("alpha", "/big", most).status_code == 201  # per user
    # Removing frees the room again; a HOME file counts in every project.
    assert alice.delete("alpha", f"{alice.home}/big").status_code == 200
    assert alice.put("demo", f"{alice.home}/again", most - 1000).status_code == 201


def test_folder_uploads_count_against_home_and_project(server: Server) -> None:
    alice = User(server, "alice")
    big = "x" * (MB - 100)
    assert alice.upload("demo", "/", {"d/f": big}, "personal").status_code == 201
    assert alice.upload("demo", "/", {"e/f": big}, "personal").status_code == 507
    assert alice.upload("demo", alice.home, {"d/f": big}, "personal").status_code == 201
    assert alice.upload("demo", alice.home, {"e/f": big}, "personal").status_code == 507


def test_shared_content_of_a_project_is_limited(server: Server) -> None:
    alice, root = User(server, "alice"), User(server, "root")
    alice.create("alpha")
    alice.create("beta")
    half = "x" * (MB // 2 + 1000)
    assert alice.upload("alpha", "/shared", {"a/f": half}, "shared").status_code == 201
    over = alice.upload("alpha", "/shared", {"b/f": half}, "shared")
    assert over.status_code == 507 and "shared storage" in over.json()["message"]
    skills = {**skill("big", **{"assets/f": half})}
    assert alice.upload("alpha", "/skills", skills, "shared").status_code == 507  # together
    assert root.upload("alpha", "/shared", {"c/f": half}, "shared").status_code == 507
    assert alice.upload("alpha", "/shared", {"a/f": half}, "shared").status_code == 201  # replaced
    assert alice.upload("beta", "/shared", {"a/f": half}, "shared").status_code == 201
    huge = "x" * (2 * MB)
    assert root.upload("alpha", root.home, {"h/f": huge}, "shared").status_code == 201  # no limit


# -- deleting a project ---------------------------------------------------------


def test_deleting_a_project(server: Server) -> None:
    alice, bob = User(server, "alice"), User(server, "bob")
    alice.create("alpha")
    alice.put("alpha", "/keep.txt")
    alice.put("alpha", f"{alice.home}/.cache")
    bob.names("alpha")
    gate = server.application.services.files.workspace.gate
    gate._users["alpha"] += 1  # a command or an upload is running
    busy = alice.send("DELETE", "projects/alpha")
    assert busy.status_code == 409 and alice.names("alpha")
    del gate._users["alpha"]

    assert alice.send("DELETE", "projects/alpha").status_code == 200
    assert alice.get("projects/alpha/list").status_code == 404
    assert alice.send("DELETE", "projects/alpha").status_code == 404
    assert "alpha" not in alice.projects() and "alpha" not in bob.projects()
    assert not (server.base / "workspace" / "alpha").exists()
    assert list((server.base / "workspace" / "_trash").iterdir()) == []  # the files are gone
    assert (home_dir(server.base) / ".cache").exists()

    assert bob.create("alpha").status_code == 201  # the name is free again, and empty
    assert alice.names("alpha") and "keep.txt" not in alice.names("alpha")


def test_a_deleted_project_is_never_recreated_by_a_late_request(server: Server) -> None:
    alice = User(server, "alice")
    alice.create("alpha")
    files = server.application.services.files
    alice.send("DELETE", "projects/alpha")
    with pytest.raises(errors.NotFound):
        files.workspace.view("alpha", "alice")
    with pytest.raises(errors.NotFound):
        files.workspace.view("", "alice")
    assert not (server.base / "workspace" / "alpha").exists()


# -- MCP ------------------------------------------------------------------------


def mcp(
    server: Server, headers: dict[str, str], calls: list[tuple[str, dict[str, Any]]]
) -> list[Any]:
    async def go() -> list[Any]:
        async with httpx2.AsyncClient(headers=headers) as http:
            transport = streamable_http_client(f"{server.url}/mcp", http_client=http)
            async with Client(transport) as client:
                return [await client.call_tool(name, args) for name, args in calls]

    return asyncio.run(go())


def test_mcp_works_in_the_project_of_the_header(server: Server) -> None:
    alice = User(server, "alice")
    alice.create("alpha")
    auth = {"Authorization": f"Bearer {token(server)}"}
    write = ("write_file", {"file_path": "/from-mcp", "content": "1"})
    mcp(server, {**auth, "X-Project": "alpha"}, [write])
    assert (tenant_dir(server.base, "alice", "alpha") / "from-mcp").read_text() == "1"
    (listed,) = mcp(server, {**auth, "X-Project": "demo"}, [("ls", {"path": "/"})])
    assert "from-mcp" not in listed.content[0].text
    audit = (server.base / "log" / "audit.jsonl").read_text()
    assert '"project": "alpha"' in audit


@pytest.mark.parametrize(
    ("project", "status", "code"),
    [(None, 400, "INVALID_ARGUMENT"), ("", 400, "INVALID_ARGUMENT"),
     ("missing", 404, "NOT_FOUND"), ("closed", 404, "NOT_FOUND"), ("../demo", 404, "NOT_FOUND")],
)  # fmt: skip
def test_mcp_needs_a_project(server: Server, project: str | None, status: int, code: str) -> None:
    User(server, "owner").create("closed", auto_join=False)
    headers = {"Authorization": f"Bearer {token(server)}"}
    if project is not None:
        headers["X-Project"] = project
    response = httpx.post(f"{server.url}/mcp", json={}, headers=headers)
    assert response.status_code == status and response.json()["error"] == code


def test_mcp_authentication_comes_before_the_project(server: Server) -> None:
    response = httpx.post(f"{server.url}/mcp", json={}, headers={"X-Project": "missing"})
    assert response.status_code == 401


# -- platform tokens ------------------------------------------------------------


def test_platform_tokens_join_but_never_manage(tmp_path: Path) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwks = tmp_path / "jwks.json"
    jwks.write_text(json.dumps({"keys": [{**jwk, "kid": "k", "alg": "RS256"}]}))
    auth: dict[str, object] = {
        "platform_issuer": "p",
        "platform_jwks": str(jwks),
        "admins": ["root"],
    }
    config = make_config(tmp_path, free_port(), auth=auth)
    add_project(config, "owned", members={"alice": "admin"})
    for server in serve(config, tmp_path):

        def bearer(user: str, audience: str = f"{server.url}/mcp") -> dict[str, str]:
            claims = {"iss": "p", "aud": audience, "sub": user,
                      "exp": int(time.time()) + 60, "scope": " ".join(ALL_SCOPES)}  # fmt: skip
            value = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "k"})
            return {"Authorization": f"Bearer {value}"}

        url = f"{server.url}/api/v1/projects"
        assert httpx.get(f"{url}/demo", headers=bearer("carol")).json()["role"] == "member"
        for user in ("alice", "root"):  # a project and a system administrator
            response = httpx.post(
                f"{url}/owned/tree?scope=shared&path=/shared",
                content=pack({"a/x": ""}),
                headers={**bearer(user), "Content-Type": "application/zip"},
            )
            assert response.status_code == 403, user
            assert (
                httpx.delete(f"{url}/demo/tree?path=/shared/docs", headers=bearer(user)).status_code
                == 403
            )


# -- the service itself ---------------------------------------------------------


def test_joining_and_creating_races(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    service = server.application.services.projects
    alice = User(server, "alice")
    alice.create("alpha")
    bob = Principal("bob", "bob", frozenset({SCOPE_READ}), "pat")
    find = service._find
    seen = 0

    async def closes_while_waiting(name: str) -> Any:
        nonlocal seen
        seen += 1
        project = await find(name)
        if seen == 1:
            await service._projects.set_auto_join(name, False)
        return project

    async def scenario() -> None:
        monkeypatch.setattr(service, "_find", closes_while_waiting)
        with pytest.raises(errors.NotFound):
            await service.enter(bob, "alpha")
        monkeypatch.setattr(service, "_find", find)

        async def taken(name: str) -> None:
            return None  # another process has stored the name meanwhile

        monkeypatch.setattr(service._projects, "get", taken)
        with pytest.raises(errors.AlreadyExists):
            await service.create(bob, "alpha", True)

    asyncio.run(scenario())
