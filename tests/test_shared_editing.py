"""Editing files and creating folders in shared content."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from fast_sandbox.core import errors
from fast_sandbox.core.identity import ALL_SCOPES, SCOPE_READ, SCOPE_WRITE, Principal
from tests.conftest import SKILL, Server, free_port, make_config, project_dir, serve, write
from tests.support.projects import User, mcp

MB = 1024 * 1024


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    auth: dict[str, object] = {"admins": ["root"]}
    limits: dict[str, object] = {"read_mb": 1, "shared_mb": 2}
    yield from serve(make_config(tmp_path, free_port(), auth=auth, limits=limits), tmp_path)


@pytest.fixture
def boss(server: Server) -> User:
    """The administrator of the project "alpha", not of the system."""
    user = User(server, "boss")
    user.owns("alpha")
    return user


def shared(server: Server, *parts: str) -> Path:
    return project_dir(server.base, "alpha").joinpath(*parts)


def shared_home(server: Server, *parts: str) -> Path:
    return (server.base / "home" / "shared_home").joinpath(*parts)


def version(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def save(
    user: User, path: str, data: bytes, old: bytes, *, scope: str | None = "shared"
) -> httpx.Response:
    params = {"path": path, "version": version(old)}
    if scope is not None:
        params["scope"] = scope
    return user.send("PUT", "projects/alpha/content", params=params, content=data)


def folder(
    user: User, path: str, *, parents: bool = False, scope: Any = "shared"
) -> httpx.Response:
    body = {"path": path, "parents": parents, "scope": scope}
    return user.send("POST", "projects/alpha/dirs", json=body)


def code(answer: httpx.Response) -> tuple[int, str]:
    return answer.status_code, answer.json()["error"]


# -- editing --------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["boss", "root"])
def test_administrators_edit_shared_files(server: Server, boss: User, name: str) -> None:
    user = boss if name == "boss" else User(server, name)
    write(shared(server, "shared") / "docs" / "a.txt", "old\n")
    opened = user.get("projects/alpha/content", path="/shared/docs/a.txt").json()
    assert opened == {"text": "old\n", "version": version(b"old\n")}
    saved = save(user, "/shared/docs/a.txt", b"new\n", b"old\n")
    assert saved.status_code == 200, saved.text
    assert saved.json() == {"size": 4, "version": version(b"new\n")}
    assert shared(server, "shared", "docs", "a.txt").read_bytes() == b"new\n"
    log = (server.base / "log" / "audit.jsonl").read_text().splitlines()
    (record,) = [r for r in map(json.loads, log) if r["tool"] == "save"]
    assert record["args"] == {"path": "/shared/docs/a.txt", "scope": "shared"}
    member = User(server, "member")
    assert member.get("projects/alpha/read", path="/shared/docs/a.txt").json()["text"] == "new"


@pytest.mark.parametrize("change", ["edited", "deleted", "too large", "a folder"])
def test_a_shared_file_changed_since_it_was_opened_is_not_overwritten(
    server: Server, boss: User, change: str
) -> None:
    target = shared(server, "shared") / "a.txt"
    write(target, "old")
    if change == "edited":
        target.write_text("theirs")
    elif change == "too large":
        target.write_bytes(b"x" * (MB + 1))
    else:
        target.unlink()
        if change == "a folder":
            target.mkdir()
    answer = save(boss, "/shared/a.txt", b"mine", b"old")
    expected = (400, "IS_DIRECTORY") if change == "a folder" else (409, "CONFLICT")
    assert code(answer) == expected, answer.text
    if change == "deleted":
        assert not target.exists()


def test_two_administrators_saving_the_same_version(server: Server, boss: User) -> None:
    write(shared(server, "shared") / "a.txt", "old")
    services = server.application.services
    who = Principal("boss", "boss", ALL_SCOPES, "ui")

    async def scenario() -> list[Any]:
        inside = await services.projects.enter(who, "alpha")
        saves = [
            services.tree.save_file(inside, "/shared/a.txt", data, version(b"old"), max_bytes=MB)
            for data in (b"first", b"second")
        ]
        return await asyncio.gather(*saves, return_exceptions=True)

    done = asyncio.run(scenario())
    assert sum(isinstance(r, errors.Conflict) for r in done) == 1, done
    assert shared(server, "shared", "a.txt").read_bytes() in (b"first", b"second")


def test_only_those_who_may_upload_may_edit(server: Server, boss: User) -> None:
    write(shared(server, "shared") / "a.txt", "old")
    write(shared_home(server) / ".rc", "old")
    root, member = User(server, "root"), User(server, "member")
    home = root.home
    assert code(save(member, "/shared/a.txt", b"x", b"old")) == (403, "FORBIDDEN")
    assert code(save(boss, f"{home}/.rc", b"x", b"old")) == (403, "FORBIDDEN")
    assert save(root, f"{home}/.rc", b"new", b"old").status_code == 200
    assert shared_home(server, ".rc").read_bytes() == b"new"
    assert shared_home(server, ".rc").stat().st_mode & 0o077 == 0
    assert shared(server, "shared", "a.txt").read_bytes() == b"old"


@pytest.mark.parametrize("scope", ["personal", None])
def test_without_the_shared_scope_shared_files_stay_read_only(
    server: Server, boss: User, scope: str | None
) -> None:
    write(shared(server, "shared") / "a.txt", "old")
    assert code(save(boss, "/shared/a.txt", b"x", b"old", scope=scope)) == (403, "READ_ONLY")
    assert shared(server, "shared", "a.txt").read_bytes() == b"old"


@pytest.mark.parametrize(
    ("path", "data", "status"),
    [
        ("/shared/a.txt", b"\xff", 400),
        ("/shared/a.txt", b"a\0b", 400),
        ("/shared/a.txt", b"x" * (MB + 1), 413),
        ("/shared/a.txt", b"x" * MB, 200),
        ("/shared", b"x", 403),
        ("/", b"x", 400),
        ("/own.txt", b"x", 400),
        ("/shared/..", b"x", 400),
        ("/shared/.fs-tmp-x", b"x", 400),
    ],
)
def test_what_a_shared_save_accepts(
    server: Server, boss: User, path: str, data: bytes, status: int
) -> None:
    write(shared(server, "shared") / "a.txt", "old")
    answer = save(boss, path, data, b"old")
    assert answer.status_code == status, answer.text


@pytest.mark.parametrize("scope", ["", "Shared", "project"])
def test_an_unknown_scope_is_refused(server: Server, boss: User, scope: str) -> None:
    assert save(boss, "/shared/a.txt", b"x", b"x", scope=scope).status_code == 400
    assert folder(boss, "/shared/d", scope=scope).status_code == 400


def test_a_shared_skill_stays_valid_when_edited(server: Server, boss: User) -> None:
    text = SKILL.format(name="demo").encode()
    skill = shared(server, "shared_skills") / "demo"
    write(skill / "SKILL.md", text.decode())
    write(skill / "scripts" / "run.sh", "#!/bin/sh\n", 0o755)
    broken = save(boss, "/skills/demo/SKILL.md", b"no frontmatter", text)
    assert code(broken) == (400, "SKILL_INVALID")
    assert (skill / "SKILL.md").read_bytes() == text
    changed = text + b"More.\n"
    assert save(boss, "/skills/demo/SKILL.md", changed, text).status_code == 200
    script = save(boss, "/skills/demo/scripts/run.sh", b"#!/bin/sh\necho\n", b"#!/bin/sh\n")
    assert script.status_code == 200, script.text
    assert os.access(skill / "scripts" / "run.sh", os.X_OK)


def test_shared_edits_count_towards_the_shared_quota(server: Server, boss: User) -> None:
    write(shared(server, "shared") / "a.txt", "old")
    write(shared(server, "shared") / "big", "x" * (2 * MB - 10))
    over = save(boss, "/shared/a.txt", b"x" * 100, b"old")
    assert over.status_code == 507 and "shared storage quota" in over.text
    assert save(boss, "/shared/a.txt", b"x" * 10, b"old").status_code == 200


# -- new folders ------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["boss", "root"])
def test_administrators_create_shared_folders(server: Server, boss: User, name: str) -> None:
    user = boss if name == "boss" else User(server, name)
    made = folder(user, "/shared/team")
    assert made.status_code == 201, made.text
    assert shared(server, "shared", "team").is_dir()
    assert code(folder(user, "/shared/team")) == (409, "ALREADY_EXISTS")
    assert code(folder(user, "/shared/a/b")) == (404, "NOT_FOUND")  # parents are not implied
    assert folder(user, "/shared/a/b", parents=True).status_code == 201
    assert shared(server, "shared", "a", "b").is_dir()
    assert not (shared(server, "tenants") / user.name / "shared" / "team").exists()
    assert "team" in User(server, "member").names("alpha", "/shared")


def test_only_those_who_may_upload_create_folders(server: Server, boss: User) -> None:
    root, member = User(server, "root"), User(server, "member")
    home = root.home
    assert code(folder(member, "/shared/no")) == (403, "FORBIDDEN")
    assert code(folder(boss, f"{home}/.tool")) == (403, "FORBIDDEN")
    assert folder(root, f"{home}/.tool").status_code == 201  # a new shared HOME entry
    assert folder(root, f"{home}/.tool/a/b", parents=True).status_code == 201
    for made in (".tool", ".tool/a", ".tool/a/b"):
        assert shared_home(server, made).stat().st_mode & 0o077 == 0, made
    missing = folder(root, f"{home}/.absent/x")
    assert code(missing) == (404, "NOT_FOUND")
    assert not shared_home(server, ".absent").exists()


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/shared", 403),
        ("/skills", 403),
        ("/", 403),
        ("/usr", 403),
        ("/tmp", 403),
        ("/own", 400),
        ("/shared/..", 400),
        ("/shared/.fs-tmp-x", 400),
        ("/shared" + "/d" * 128, 400),
    ],
)
def test_where_a_shared_folder_cannot_go(
    server: Server, boss: User, path: str, status: int
) -> None:
    answer = folder(User(server, "root"), path, parents=True)
    assert answer.status_code == status, answer.text


def test_shared_skill_folders_follow_the_skill_rules(server: Server, boss: User) -> None:
    assert code(folder(boss, "/skills/demo")) == (400, "SKILL_LAYOUT")
    assert code(folder(boss, "/skills/demo/references")) == (400, "SKILL_INVALID")
    write(shared(server, "shared_skills") / "demo" / "SKILL.md", SKILL.format(name="demo"))
    assert code(folder(boss, "/skills/demo/other")) == (400, "SKILL_LAYOUT")
    assert folder(boss, "/skills/demo/references").status_code == 201
    assert folder(boss, "/skills/demo/scripts/lib", parents=True).status_code == 201
    assert shared(server, "shared_skills", "demo", "scripts", "lib").is_dir()


def test_what_is_in_the_way_of_a_shared_folder(server: Server, boss: User, tmp_path: Path) -> None:
    write(shared(server, "shared") / "file", "x")
    (shared(server, "shared") / "link").symlink_to(tmp_path)
    assert folder(boss, "/shared/file").status_code == 409
    assert folder(boss, "/shared/file/x", parents=True).status_code == 400
    assert folder(boss, "/shared/link/x", parents=True).status_code == 400
    assert not (tmp_path / "x").exists()


def test_personal_folders_are_as_before(server: Server, boss: User) -> None:
    assert folder(boss, "/mine", scope="personal").status_code == 201
    assert boss.send("POST", "projects/alpha/dirs", json={"path": "/too"}).status_code == 201
    assert code(folder(boss, "/shared/x", scope="personal")) == (403, "READ_ONLY")
    assert (shared(server, "tenants") / "boss" / "mine").is_dir()


# -- who, and through what --------------------------------------------------------------


def test_rights_are_those_of_the_moment(server: Server, boss: User) -> None:
    write(shared(server, "shared") / "a.txt", "old")
    services = server.application.services
    who = Principal("boss", "boss", ALL_SCOPES, "ui")

    async def scenario() -> None:
        inside = await services.projects.enter(who, "alpha")
        await services.projects._projects.set_role("alpha", "boss", "member")
        with pytest.raises(errors.PermissionDenied):
            await services.tree.save_file(
                inside, "/shared/a.txt", b"late", version(b"old"), max_bytes=MB
            )
        with pytest.raises(errors.PermissionDenied):
            await services.tree.make_directory(inside, "/shared/late")

    asyncio.run(scenario())
    assert shared(server, "shared", "a.txt").read_bytes() == b"old"
    assert not shared(server, "shared", "late").exists()


def test_tokens_need_the_write_scope(server: Server, boss: User) -> None:
    write(shared(server, "shared") / "a.txt", "old")
    tokens = server.application.services.tokens
    for index, (scope, status) in enumerate(((SCOPE_READ, 403), (SCOPE_WRITE, 201))):
        secret, _ = asyncio.run(tokens.create("boss", "t", frozenset({scope})))
        answer = httpx.post(
            f"{server.url}/api/v1/projects/alpha/dirs",
            json={"path": f"/shared/d{index}", "scope": "shared"},
            headers={"Authorization": f"Bearer {secret}"},
        )
        assert answer.status_code == status, answer.text


def test_mcp_tools_still_cannot_change_shared_content(server: Server, boss: User) -> None:
    """An agent with a project administrator's token works with its user's files only."""
    write(shared(server, "shared") / "a.txt", "old")
    secret, _ = asyncio.run(server.application.services.tokens.create("boss", "agent", ALL_SCOPES))
    results = mcp(
        server,
        {"Authorization": f"Bearer {secret}", "X-Project": "alpha"},
        [
            ("write_file", {"file_path": "/shared/a.txt", "content": "x"}),
            ("edit_file", {"file_path": "/shared/a.txt", "old_string": "old", "new_string": "x"}),
            ("delete", {"file_path": "/shared/a.txt"}),
        ],
    )
    assert [r.is_error for r in results] == [True, True, True]
    assert all("READ_ONLY" in r.content[0].text for r in results)
    assert shared(server, "shared", "a.txt").read_bytes() == b"old"


def test_an_empty_path_and_a_big_content_are_refused_by_the_service(server: Server) -> None:
    services = server.application.services
    who = Principal("root", "root", ALL_SCOPES, "ui", admin=True)

    async def scenario() -> None:
        inside = await services.projects.enter(who, "demo")
        with pytest.raises(errors.IsDirectory):
            await services.tree.save_file(inside, "/", b"", version(b""), max_bytes=1)
        with pytest.raises(errors.TooLarge):
            await services.tree.upload_file(
                inside, "/shared", "big", io.BytesIO(b"ab"), overwrite=True, max_bytes=1
            )

    asyncio.run(scenario())
