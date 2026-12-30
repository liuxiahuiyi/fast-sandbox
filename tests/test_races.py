"""What can change between the arrival of a request and the moment it acts."""

from __future__ import annotations

import asyncio
import io
import json
import socket
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from fast_sandbox.adapters.audit.jsonl import JsonlAudit
from fast_sandbox.adapters.filesystem.jail import LocalTree
from fast_sandbox.app import create_application
from fast_sandbox.core import errors
from fast_sandbox.core.identity import ALL_SCOPES, Principal
from fast_sandbox.services import files as files_module
from fast_sandbox.services import skills as skills_module
from fast_sandbox.services.gate import ProjectGate
from tests.conftest import Server, add_project, free_port, make_config, project_dir, serve, write
from tests.test_execution import Harness
from tests.test_files import ALICE, build
from tests.test_projects import User, members
from tests.test_tree import pack, skill


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    config = make_config(tmp_path, free_port(), auth={"admins": ["root"]})
    yield from serve(config, tmp_path)


# -- permissions are those of the moment, not of the arrival --------------------


class Held:
    """A request whose headers have been sent and whose body is still being held back."""

    def __init__(self, user: User, method: str, url: str, body: bytes, kind: str) -> None:
        host, port = user.server.url.removeprefix("http://").split(":")
        headers = {
            **user.headers,
            "Cookie": "; ".join(f"{k}={v}" for k, v in user.http.cookies.items()),
            "Host": f"{host}:{port}",
            "Content-Type": kind,
            "Content-Length": str(len(body)),
            "Connection": "close",
        }
        head = f"{method} /api/v1/{url} HTTP/1.1\r\n"
        head += "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        self.socket = socket.create_connection((host, int(port)), timeout=20)
        self.socket.sendall((head + "\r\n").encode() + body[:1])
        self.rest = body[1:]
        time.sleep(0.3)  # the server has authorized it and waits for the body

    def finish(self) -> int:
        self.socket.sendall(self.rest)
        answer = b""
        while chunk := self.socket.recv(65536):
            answer += chunk
        self.socket.close()
        return int(answer.split()[1])


def member_body(role: str) -> bytes:
    return json.dumps({"role": role}).encode()


def test_a_removed_administrator_cannot_finish_a_held_request(server: Server) -> None:
    alice, boss = User(server, "alice"), User(server, "boss")
    boss.create("alpha")
    boss.send("PUT", "projects/alpha/members/alice", json={"role": "admin"})
    held = Held(
        alice, "PUT", "projects/alpha/members/mallory", member_body("admin"), "application/json"
    )
    assert boss.send("DELETE", "projects/alpha/members/alice").status_code == 200
    assert held.finish() == 403  # the project is open, so they are a member again, no more
    assert "mallory" not in members(boss, "alpha")


@pytest.mark.parametrize("auto_join", [True, False])
def test_a_demoted_administrator_cannot_upload_shared_content(
    server: Server, auto_join: bool
) -> None:
    alice, boss = User(server, "alice"), User(server, "boss")
    boss.create("alpha", auto_join)
    boss.send("PUT", "projects/alpha/members/alice", json={"role": "admin"})
    body = pack(skill("planted"))
    held = Held(
        alice, "POST", "projects/alpha/tree?path=/skills&scope=shared", body, "application/zip"
    )
    boss.send("PUT", "projects/alpha/members/alice", json={"role": "member"})
    assert held.finish() == 403
    assert not (project_dir(server.base, "alpha") / "shared_skills" / "planted").exists()


def test_a_held_request_does_not_reach_a_new_project_of_the_same_name(server: Server) -> None:
    alice, boss = User(server, "alice"), User(server, "boss")
    alice.create("alpha")
    held = Held(alice, "POST", "projects/alpha/dirs", b'{"path": "/planted"}', "application/json")
    assert alice.send("DELETE", "projects/alpha").status_code == 200
    assert boss.create("alpha").status_code == 201
    assert held.finish() == 404
    assert not (project_dir(server.base, "alpha") / "tenants" / "alice").exists()


def test_the_gate_checks_every_time(tmp_path: Path) -> None:
    async def scenario() -> None:
        h = Harness(tmp_path, max_per_tenant=1)
        gate = h.files.workspace.gate
        stale = replace(ALICE, project_id=1)  # an earlier project of this name
        for attempt in (gate.check(stale), h.service.execute(stale, "true")):
            with pytest.raises(errors.NotFound):
                await attempt
        with pytest.raises(errors.NotFound):
            await h.files.ls(stale, "/")
        with pytest.raises(errors.NotFound):
            await h.files.write(stale, "/f", [b"x"])
        assert not gate._users and not h.sandbox.calls
        await h.engine.dispose()

    asyncio.run(scenario())


def test_a_queued_command_is_checked_again_before_it_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        h = Harness(tmp_path, max_per_tenant=1)
        h.sandbox.release = asyncio.Event()
        first = asyncio.create_task(h.service.execute(ALICE, "first"))
        await asyncio.sleep(0.2)
        queued = asyncio.create_task(h.service.execute(ALICE, "second"))
        await asyncio.sleep(0.1)

        async def removed(who: Principal) -> Principal:
            raise errors.NotFound("no such project")

        monkeypatch.setattr(h.files.workspace.gate, "check", removed)
        h.sandbox.release.set()
        await first
        with pytest.raises(errors.NotFound):
            await queued
        assert len(h.sandbox.calls) == 1
        await h.engine.dispose()

    asyncio.run(scenario())


def test_rights_follow_the_current_role(tmp_path: Path) -> None:
    class Projects:
        role_now: str | None = "admin"
        open = True

        async def get(self, name: str) -> Any:
            from fast_sandbox.ports.storage import Project

            return Project(name, self.open, "owner", 7)

        async def role(self, name: str, username: str) -> str | None:
            return self.role_now

    async def scenario() -> None:
        projects = Projects()
        gate = ProjectGate(projects)  # type: ignore[arg-type]
        who = Principal("a", "a", ALL_SCOPES, "ui", project="demo", project_id=7)
        assert (await gate.check(who)).project_admin
        assert not (await gate.check(replace(who, channel="platform"))).project_admin
        projects.role_now = "member"
        assert not (await gate.check(replace(who, project_admin=True))).project_admin
        projects.role_now = None
        assert not (await gate.check(who)).project_admin  # open to everyone
        projects.open = False
        with pytest.raises(errors.NotFound):
            await gate.check(who)
        assert (await gate.check(replace(who, admin=True))).project_admin
        with pytest.raises(errors.NotFound), gate.closing("demo"):
            async with gate.use(who):
                pass

    asyncio.run(scenario())


def test_turning_auto_join_off_waits_for_joins_in_progress(server: Server) -> None:
    async def scenario() -> None:
        services = server.application.services
        alice = Principal("alice", "alice", ALL_SCOPES, "ui")
        await services.projects.create(alice, "alpha", True)
        inside = await services.projects.enter(alice, "alpha")
        async with services.projects._lock:  # a join holds it
            change = asyncio.create_task(services.projects.set_auto_join(inside, False))
            await asyncio.sleep(0.1)
            assert not change.done()
        await change
        with pytest.raises(errors.NotFound):
            await services.projects.enter(replace(alice, tenant="bob", username="bob"), "alpha")

    asyncio.run(scenario())


# -- deleting and recreating projects -------------------------------------------


def test_a_failed_deletion_leaves_the_project_as_it_was(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = User(server, "alice")
    alice.create("alpha")
    alice.put("alpha", "/keep.txt")
    layout = server.application.services.files.workspace._layout

    def refuse(project: str, name: str) -> None:
        raise errors.Conflict("disk says no")

    monkeypatch.setattr(layout, "detach_project", refuse)
    assert alice.send("DELETE", "projects/alpha").status_code == 409
    assert "keep.txt" in alice.names("alpha")
    monkeypatch.undo()
    assert alice.send("DELETE", "projects/alpha").status_code == 200


def test_files_without_a_record_are_neither_handed_over_nor_deleted(server: Server) -> None:
    secret = project_dir(server.base, "ghost") / "shared" / "secret.txt"
    write(secret, "old")
    alice = User(server, "alice")
    refused = alice.create("ghost")
    assert refused.status_code == 409 and "earlier project" in refused.text
    assert secret.read_text() == "old" and "ghost" not in alice.projects()


def test_empty_folders_of_an_interrupted_creation_are_reused(server: Server) -> None:
    (project_dir(server.base, "half") / "shared" / "deep").mkdir(parents=True)
    assert User(server, "alice").create("half").status_code == 201


def test_what_cannot_be_erased_is_erased_at_the_next_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    files = build(tmp_path)
    layout = files.workspace._layout
    write(tmp_path / "workspace" / "gone" / "shared" / "f", "x")
    layout.detach_project("gone", "gone-1")
    layout.detach_project("gone", "gone-2")  # repeating it is harmless
    trash = tmp_path / "workspace" / "_trash"

    def refuse(*args: object, **kwargs: object) -> None:
        raise OSError("busy")

    monkeypatch.setattr(LocalTree, "remove", refuse)
    layout.erase("gone-1")
    assert (trash / "gone-1").exists() and "cannot erase" in caplog.text
    monkeypatch.undo()
    layout.erase("never-there")
    layout.empty_trash()
    assert list(trash.iterdir()) == []


# -- locks ----------------------------------------------------------------------


def test_deletions_wait_only_for_the_same_shared_content(server: Server) -> None:
    add_project(make_config(server.base), "other")

    async def scenario() -> None:
        services = server.application.services
        tree, projects = services.tree, services.projects
        root = Principal("root", "root", ALL_SCOPES, "ui", admin=True)
        demo, other = [await projects.enter(root, name) for name in ("demo", "other")]
        await services.files.write(demo, "/mine", [b"x"])
        write(project_dir(server.base, "other") / "shared" / "theirs", "x")
        write(project_dir(server.base, "demo") / "shared" / "ours", "x")
        async with tree._shared_locks["demo"]:  # something slow in demo's shared content
            assert await asyncio.wait_for(tree.remove(demo, "/mine"), 5) == "personal"
            assert await asyncio.wait_for(tree.remove(other, "/shared/theirs"), 5) == "shared"
            blocked = asyncio.create_task(tree.remove(replace(demo, tenant="x"), "/shared/ours"))
            await asyncio.sleep(0.2)
            assert not blocked.done()
        assert await blocked == "shared"

    asyncio.run(scenario())


def test_shared_skills_are_read_once_for_concurrent_callers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = build(tmp_path).workspace.view("demo", "alice").catalog
    reads: list[str] = []
    check = skills_module.check_skill

    def slow(*args: Any) -> str | None:
        reads.append("read")
        time.sleep(0.2)
        return check(*args)

    monkeypatch.setattr(skills_module, "check_skill", slow)
    catalog.invalidate()

    def together(call: Callable[[], Any]) -> None:
        threads = [threading.Thread(target=call) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    together(catalog.shared_skills)
    assert reads == ["read"]
    signatures: list[int] = []
    signature = catalog.skills_tree.signature

    def counted(parts: tuple[str, ...]) -> int:
        signatures.append(1)
        time.sleep(0.1)
        return signature(parts)

    monkeypatch.setattr(catalog.skills_tree, "signature", counted)
    monkeypatch.setattr(skills_module, "RECHECK_SECONDS", 0.0)
    catalog.shared_skills()  # expired: looked at again
    assert signatures == [1]
    monkeypatch.setattr(skills_module, "RECHECK_SECONDS", 60.0)
    together(catalog.shared_skills)
    assert signatures == [1]  # recent enough

    # Reading that takes longer than the interval is still recent when it has just finished.
    monkeypatch.setattr(skills_module, "RECHECK_SECONDS", 0.05)
    time.sleep(0.1)
    catalog.shared_skills()
    catalog.shared_skills()
    assert signatures == [1, 1]


# -- smaller limits -------------------------------------------------------------


def test_the_number_of_files_and_folders_is_limited(tmp_path: Path) -> None:
    async def scenario() -> None:
        files = build(tmp_path)
        _, existing = files.workspace.view("demo", "alice").own.usage()  # the mount points
        files.workspace.usage.max_files = existing + 3
        await files.write(ALICE, "/a", [b""])
        await files.mkdir(ALICE, "/d")
        await files.write(ALICE, "/d/b", [b""])  # the third and last
        with pytest.raises(errors.QuotaExceeded):
            await files.write(ALICE, "/c", [b""])
        with pytest.raises(errors.QuotaExceeded):
            await files.mkdir(ALICE, "/e")
        await files.write(ALICE, "/a", [b"changed"])  # overwriting adds nothing
        files.workspace.usage.max_files = existing + 5
        await files.write(ALICE, "/p/q", [b""])  # the implicit folder counts as well
        with pytest.raises(errors.QuotaExceeded):
            await files.write(ALICE, "/c", [b""])

    asyncio.run(scenario())


@pytest.mark.parametrize(("room", "status"), [(3, 201), (2, 507)])
def test_a_folder_upload_counts_everything_in_it(server: Server, room: int, status: int) -> None:
    alice = User(server, "alice")
    alice.names("demo")  # creates the tree
    service = server.application.services.files
    _, existing = service.workspace.view("demo", "alice").own.usage()
    service.workspace.usage.max_files = existing + room
    files = {"box/a": "", "box/b": ""}  # the folder and two files
    answer = alice.upload("demo", "/", files, "personal")
    assert answer.status_code == status, answer.text
    if status == 201:  # replacing the same folder adds nothing
        assert alice.upload("demo", "/", files, "personal").status_code == 201


def test_long_listings_are_cut(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(files_module, "MAX_LIST_ENTRIES", 4)
    alice = User(server, "alice")
    alice.put("demo", "/a")
    full = alice.get("projects/demo/list", path="/").json()
    assert len(full["entries"]) == 4 and full["truncated"]
    monkeypatch.setattr(files_module, "MAX_LIST_ENTRIES", len(full["entries"]) + 100)
    assert not alice.get("projects/demo/list", path="/").json()["truncated"]


def test_the_file_limit_setting(tmp_path: Path) -> None:
    assert make_config(tmp_path).limits.max_files == 200_000
    assert make_config(tmp_path, limits={"max_files": 1}).limits.max_files == 1
    for invalid in (0, -1, "many"):
        with pytest.raises(ValueError, match="max_files"):
            make_config(tmp_path, limits={"max_files": invalid})
    application = create_application(make_config(tmp_path, limits={"max_files": 7}))
    assert application.services.files.workspace.usage.max_files == 7
    asyncio.run(application.close())


def test_a_record_with_a_lone_surrogate_is_still_written(tmp_path: Path) -> None:
    audit = JsonlAudit(tmp_path / "audit.jsonl", max_bytes=10_000, keep=1)
    audit.write({"path": "a\udcffb", "name": "项目"})
    audit.close()
    (record,) = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert record["path"].startswith("a") and record["name"] == "项目"


def test_usage_survives_being_dropped_by_another_thread(tmp_path: Path) -> None:
    files = build(tmp_path)

    class Chunks(io.BytesIO):
        def __iter__(self) -> Iterator[bytes]:
            yield b"x"
            files.workspace.usage.invalidate("alice")

    asyncio.run(files.write(ALICE, "/f", Chunks()))
    assert "alice" not in files.workspace.usage._usage
