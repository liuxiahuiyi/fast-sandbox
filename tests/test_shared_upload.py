"""Uploading one file into shared content."""

from __future__ import annotations

import asyncio
import io
import os
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from fast_sandbox.core import errors
from fast_sandbox.core.identity import ALL_SCOPES, SCOPE_READ, SCOPE_WRITE, Principal
from fast_sandbox.interfaces.bearer import bearer_credential
from tests.conftest import SKILL, Server, free_port, home_dir, make_config, serve
from tests.support.projects import User, administrator_of_alpha, shared_of

shared = shared_of


@pytest.fixture
def boss(server: Server) -> User:
    return administrator_of_alpha(server)


MB = 1024 * 1024


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    auth: dict[str, object] = {"admins": ["root"]}
    limits: dict[str, object] = {"upload_mb": 2, "shared_mb": 3}
    yield from serve(make_config(tmp_path, free_port(), auth=auth, limits=limits), tmp_path)


def send(
    user: User,
    path: str,
    name: str,
    content: bytes = b"new",
    *,
    scope: str | None = "shared",
    overwrite: bool = False,
    project: str = "alpha",
) -> httpx.Response:
    params = {"path": path, "overwrite": "true" if overwrite else "false"}
    if scope is not None:
        params["scope"] = scope
    return user.send(
        "POST", f"projects/{project}/upload", params=params, files={"file": (name, content)}
    )


@pytest.mark.parametrize("name", ["boss", "root"])
def test_administrators_add_and_replace_shared_files(server: Server, boss: User, name: str) -> None:
    user = boss if name == "boss" else User(server, name)
    made = send(user, "/shared", "a.txt", b"one")
    assert made.status_code == 201, made.text
    assert made.json() == {"path": "/shared/a.txt", "size": 3}
    again = send(user, "/shared", "a.txt", b"two")
    assert again.status_code == 409 and shared(server, "shared", "a.txt").read_bytes() == b"one"
    assert send(user, "/shared", "a.txt", b"two", overwrite=True).status_code == 201
    assert send(user, "/shared/new/deeper", "b.txt", b"").status_code == 201  # parents are made
    assert shared(server, "shared", "a.txt").read_bytes() == b"two"
    assert shared(server, "shared", "new", "deeper", "b.txt").read_bytes() == b""
    member = User(server, "member")
    assert member.get("projects/alpha/read", path="/shared/a.txt").json()["text"] == "two"


@pytest.mark.parametrize("path", ["/shared", "/skills/demo/references", "home"])
def test_members_cannot_upload_shared_files(server: Server, boss: User, path: str) -> None:
    member = User(server, "member")
    refused = send(member, member.home if path == "home" else path, "a.txt")
    assert refused.status_code == 403, refused.text
    assert not shared(server, "shared", "a.txt").exists()


def test_a_single_file_has_to_follow_the_skill_rules(server: Server, boss: User) -> None:
    def refused(path: str, name: str, code: str, content: bytes = b"x") -> None:
        answer = send(boss, path, name, content)
        assert (answer.status_code, answer.json()["error"]) == (400, code), answer.text

    refused("/skills", "loose.md", "SKILL_LAYOUT")
    refused("/skills/demo", "notes.md", "SKILL_LAYOUT")
    refused("/skills/demo/other", "a.md", "SKILL_LAYOUT")
    refused("/skills/demo/references", "a.md", "SKILL_INVALID")  # no SKILL.md yet
    refused("/skills/Bad", "SKILL.md", "SKILL_INVALID", SKILL.format(name="Bad").encode())
    refused("/skills/demo", "SKILL.md", "SKILL_INVALID", SKILL.format(name="other").encode())
    assert send(boss, "/skills/demo", "SKILL.md", b"x" * (MB + 1)).status_code == 413
    assert list(shared(server, "shared_skills").iterdir()) == []

    text = SKILL.format(name="demo").encode()
    assert send(boss, "/skills/demo", "SKILL.md", text).status_code == 201
    assert send(boss, "/skills/demo/references", "r.md").status_code == 201
    assert send(boss, "/skills/demo/scripts", "run.sh", b"#!/bin/sh\n").status_code == 201
    skill = shared(server, "shared_skills", "demo")
    assert os.access(skill / "scripts" / "run.sh", os.X_OK)
    assert not os.access(skill / "references" / "r.md", os.X_OK)
    # Read at once by everyone in the project.
    assert "demo" in User(server, "member").names("alpha", "/skills")


def test_only_system_administrators_add_to_the_shared_home(server: Server, boss: User) -> None:
    root = User(server, "root")
    home = root.home
    assert send(boss, home, ".rc").status_code == 403
    assert send(root, home, ".rc").status_code == 201
    base = server.base / "home" / "shared_home"
    assert (base / ".rc").read_bytes() == b"new"
    assert (base / ".rc").stat().st_mode & 0o077 == 0  # like the rest of the shared HOME
    assert not (home_dir(server.base, "root") / ".rc").exists()
    missing = send(root, f"{home}/.tool", "token")
    assert missing.status_code == 404 and "no shared HOME entry" in missing.text
    (base / ".tool").mkdir()
    assert send(root, f"{home}/.tool/cache", "token").status_code == 201
    assert (base / ".tool" / "cache").stat().st_mode & 0o077 == 0


@pytest.mark.parametrize(
    ("path", "name", "status"),
    [
        ("/", "shared", 403),
        ("/", "skills", 403),
        ("/", "usr", 403),
        ("/", "a.txt", 400),  # personal ground, not shared
        ("/tmp", "a.txt", 400),
        ("/shared", ".fs-tmp-x", 400),
        ("/shared/..", "a.txt", 400),
        ("/shared" + "/d" * 128, "a.txt", 400),
    ],
)
def test_where_a_shared_file_cannot_go(
    server: Server, boss: User, path: str, name: str, status: int
) -> None:
    root = User(server, "root")
    answer = send(root, path, name)
    assert answer.status_code == status, answer.text


def test_what_is_in_the_way_is_not_replaced(server: Server, boss: User, tmp_path: Path) -> None:
    (shared(server, "shared") / "folder").mkdir()
    (shared(server, "shared") / "link").symlink_to(tmp_path / "outside")
    assert send(boss, "/shared", "folder", overwrite=True).status_code == 400
    assert send(boss, "/shared", "link", overwrite=True).status_code == 400
    assert not (tmp_path / "outside").exists()


def test_the_limits_apply(server: Server, boss: User) -> None:
    assert send(boss, "/shared", "a", b"x" * (2 * MB)).status_code == 201  # the upload limit
    assert send(boss, "/shared", "b", b"x" * (2 * MB + 1)).status_code == 413
    over = send(boss, "/shared", "b", b"x" * (MB + 1))  # 3 MB of shared content at most
    assert over.status_code == 507 and "shared storage quota" in over.text
    assert send(boss, "/shared", "b", b"x" * MB).status_code == 201  # exactly full
    # Replacing frees what was there.
    assert send(boss, "/shared", "a", b"y" * (2 * MB), overwrite=True).status_code == 201


@pytest.mark.parametrize("scope", ["", "project", "SHARED"])
def test_an_unknown_scope_is_refused(server: Server, boss: User, scope: str) -> None:
    assert send(boss, "/shared", "a.txt", scope=scope).status_code == 400


@pytest.mark.parametrize("scope", ["personal", None])
def test_personal_uploads_are_as_before(server: Server, boss: User, scope: str | None) -> None:
    assert send(boss, "/", "a.txt", scope=scope).status_code == 201
    assert send(boss, "/shared", "a.txt", scope=scope).status_code == 403
    assert send(boss, "/skills", "a.txt", scope=scope).status_code == 400
    own = shared(server, "tenants", "boss", "a.txt")
    assert own.read_bytes() == b"new" and not shared(server, "shared", "a.txt").exists()


def test_platform_and_token_callers(server: Server, boss: User) -> None:
    tokens = server.application.services.tokens
    for scopes, status in (({SCOPE_WRITE}, 201), ({SCOPE_READ}, 403)):
        secret, _ = asyncio.run(tokens.create("boss", "t", frozenset(scopes)))
        answer = httpx.post(
            f"{server.url}/api/v1/projects/alpha/upload",
            params={"path": "/shared", "scope": "shared", "overwrite": "true"},
            files={"file": ("t.txt", b"x")},
            headers={"Authorization": f"Bearer {secret}"},
        )
        assert answer.status_code == status, answer.text


def test_the_rights_are_those_of_the_moment(server: Server, boss: User) -> None:
    """Demoted while the body was on its way."""
    services = server.application.services
    who = Principal("boss", "boss", ALL_SCOPES, "ui")

    async def scenario() -> None:
        inside = await services.projects.enter(who, "alpha")
        await services.projects._projects.set_role("alpha", "boss", "member")
        with pytest.raises(errors.PermissionDenied):
            await services.tree.upload_file(
                inside, "/shared", "late", io.BytesIO(b"x"), overwrite=False, max_bytes=10
            )

    asyncio.run(scenario())
    assert not shared(server, "shared", "late").exists()


@pytest.mark.parametrize("header", [b"Bearer", b"Bearer \xa0"])
def test_an_empty_bearer_header_does_not_skip_the_csrf_check(
    server: Server, boss: User, header: bytes
) -> None:
    """It is not a credential, so the request is one of the browser session."""
    url = f"{server.url}/api/v1/projects/alpha/dirs"
    refused = boss.http.post(url, json={"path": "/x"}, headers={b"Authorization": header})
    assert refused.status_code == 403, refused.text
    assert not (shared(server, "tenants") / "boss" / "x").exists()


@pytest.mark.parametrize(
    ("header", "credential"),
    [
        ("Bearer abc", "abc"),
        ("bearer  abc ", "abc"),
        ("Bearer ", None),
        ("Bearer", None),
        ("Bearer \xa0", None),
        ("Basic abc", None),
        ("", None),
    ],
)
def test_one_rule_reads_the_authorization_header(header: str, credential: str | None) -> None:
    assert bearer_credential(header) == credential


@pytest.mark.parametrize("token", [b"\xe9", b"caf\xc3\xa9", b"x" * 10_000, b""])
def test_any_wrong_csrf_token_is_refused_not_a_server_error(
    server: Server, boss: User, token: bytes
) -> None:
    refused = boss.http.post(
        f"{server.url}/api/v1/projects/alpha/dirs",
        json={"path": "/x"},
        headers={b"X-CSRF-Token": token, b"Origin": server.url.encode()},
    )
    assert refused.status_code == 403, refused.text
