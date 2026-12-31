"""Personal content that shared content of the same name covers."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from tests.conftest import (
    SKILL,
    Server,
    free_port,
    home_dir,
    make_config,
    project_dir,
    serve,
    tenant_dir,
    write,
)
from tests.support.projects import User, mcp
from tests.support.server import token

SHADOWED = "projects/demo/shadowed"


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    yield from serve(make_config(tmp_path, free_port()), tmp_path)


def personal_then_published(server: Server) -> User:
    """alice has a skill and a HOME folder; then shared content takes both names."""
    alice = User(server, "alice")
    alice.names("demo")
    own = tenant_dir(server.base) / "skills" / "review"
    write(own / "SKILL.md", SKILL.format(name="review"))
    write(own / "references" / "notes.md", "mine")
    write(home_dir(server.base) / ".tool" / "token", "mine")
    write(home_dir(server.base) / ".rc", "mine")
    write(
        project_dir(server.base) / "shared_skills" / "review" / "SKILL.md",
        SKILL.format(name="review"),
    )
    write(server.base / "home" / "shared_home" / ".tool" / "token", "shared")
    write(server.base / "home" / "shared_home" / ".rc", "shared")
    return alice


def listed(user: User) -> dict[str, str]:
    response = user.get(SHADOWED)
    assert response.status_code == 200, response.text
    return {e["path"]: e["type"] for e in response.json()["entries"]}


def test_shadowed_content_is_listed_for_the_session_only(server: Server) -> None:
    alice = personal_then_published(server)
    home = alice.home
    assert listed(alice) == {"/skills/review": "dir", f"{home}/.tool": "dir", f"{home}/.rc": "file"}
    entries = {e["path"]: e for e in alice.get(SHADOWED).json()["entries"]}
    skill = entries["/skills/review"]
    assert skill["size"] == len(SKILL.format(name="review")) + 4 and skill["modified_at"] > 0
    # Everywhere else only the shared content exists.
    assert alice.get("projects/demo/read", path=f"{home}/.rc").json()["text"] == "shared"
    assert alice.get("projects/demo/list", path="/skills/review/references").status_code == 404
    auth = {"Authorization": f"Bearer {token(server)}", "X-Project": "demo"}
    assert httpx.get(f"{server.url}/api/v1/{SHADOWED}", headers=auth).status_code == 401
    (found,) = mcp(server, auth, [("glob", {"pattern": "**/notes.md"})])
    assert found.content[0].text == "[]"
    assert listed(User(server, "bob")) == {}  # only your own


def test_deleting_removes_your_copy_and_nothing_else(server: Server) -> None:
    alice = personal_then_published(server)
    home = alice.home
    for path in ("/skills/review", f"{home}/.tool", f"{home}/.rc"):
        response = alice.send("DELETE", SHADOWED, params={"path": path})
        assert response.status_code == 200, response.text
        assert alice.send("DELETE", SHADOWED, params={"path": path}).status_code == 404
    assert listed(alice) == {}
    assert not (tenant_dir(server.base) / "skills" / "review").exists()
    assert not (home_dir(server.base) / ".tool").exists()
    assert (project_dir(server.base) / "shared_skills" / "review" / "SKILL.md").exists()
    assert (server.base / "home" / "shared_home" / ".tool" / "token").read_text() == "shared"
    audit = (server.base / "log" / "audit.jsonl").read_text()
    assert '"delete_shadowed"' in audit


@pytest.mark.parametrize(
    "path",
    ["", "/", "/skills", "/skills/pdf-tools", "/skills/review/SKILL.md", "/a", "/shared/docs"],
)
def test_only_shadowed_entries_can_be_deleted(server: Server, path: str) -> None:
    alice = personal_then_published(server)
    write(tenant_dir(server.base) / "a", "keep")
    response = alice.send("DELETE", SHADOWED, params={"path": path})
    assert response.status_code == 404, response.text
    assert (tenant_dir(server.base) / "a").exists() and len(listed(alice)) == 3


def test_deleting_waits_for_running_commands(server: Server) -> None:
    alice = personal_then_published(server)
    execution = server.application.services.execution
    execution._running["alice", "other"] = 1  # in any project: HOME is mounted there too
    response = alice.send("DELETE", SHADOWED, params={"path": "/skills/review"})
    assert response.status_code == 409
    execution._running["alice", "other"] = 0
    assert alice.send("DELETE", SHADOWED, params={"path": "/skills/review"}).status_code == 200


def test_a_shadowed_link_is_removed_without_being_followed(server: Server) -> None:
    alice = personal_then_published(server)
    outside = write(server.base / "outside" / "f", "keep")
    shutil.rmtree(home_dir(server.base) / ".tool")
    (home_dir(server.base) / ".tool").symlink_to(outside.parent)
    home = alice.home
    assert listed(alice)[f"{home}/.tool"] == "symlink"
    assert alice.send("DELETE", SHADOWED, params={"path": f"{home}/.tool"}).status_code == 200
    assert outside.read_text() == "keep"


def test_mount_points_made_by_the_service_are_not_listed(server: Server) -> None:
    alice = User(server, "alice")
    alice.names("demo")
    execution = server.application.services.execution

    async def prepare() -> None:  # what a command does before the sandbox starts
        await execution._prepare_mounts("demo", "alice")

    asyncio.run(prepare())
    assert (tenant_dir(server.base) / "skills" / "pdf-tools").is_dir()
    assert (home_dir(server.base) / ".npmrc").is_file()
    assert listed(alice) == {}
    # Once something is in it, it is the tenant's content.
    (home_dir(server.base) / ".npmrc").write_text("mine")
    assert listed(alice) == {f"{alice.home}/.npmrc": "file"}


def test_an_empty_folder_the_tenant_made_is_listed(server: Server) -> None:
    alice = User(server, "alice")
    alice.names("demo")
    (tenant_dir(server.base) / "skills" / "pdf-tools").mkdir()
    assert listed(alice) == {"/skills/pdf-tools": "dir"}
