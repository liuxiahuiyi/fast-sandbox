"""Permissions are those of the moment something is done, not of the arrival of the request."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from fast_sandbox.core import errors
from fast_sandbox.core.identity import ALL_SCOPES, Principal
from fast_sandbox.services.gate import ProjectGate
from tests.conftest import Server, free_port, make_config, project_dir, serve
from tests.support.execution import Harness
from tests.support.files import ALICE
from tests.support.projects import Held, User, members
from tests.support.tree import pack, skill


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    config = make_config(tmp_path, free_port(), auth={"admins": ["root"]})
    yield from serve(config, tmp_path)


def member_body(role: str) -> bytes:
    return json.dumps({"role": role}).encode()


def test_a_removed_administrator_cannot_finish_a_held_request(server: Server) -> None:
    alice, boss = User(server, "alice"), User(server, "boss")
    boss.owns("alpha")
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
    boss.owns("alpha", auto_join)
    boss.send("PUT", "projects/alpha/members/alice", json={"role": "admin"})
    body = pack(skill("planted"))
    held = Held(
        alice, "POST", "projects/alpha/tree?path=/skills&scope=shared", body, "application/zip"
    )
    boss.send("PUT", "projects/alpha/members/alice", json={"role": "member"})
    assert held.finish() == 403
    assert not (project_dir(server.base, "alpha") / "shared_skills" / "planted").exists()


def test_a_held_request_does_not_reach_a_new_project_of_the_same_name(server: Server) -> None:
    alice = User(server, "alice")
    alice.owns("alpha")
    held = Held(alice, "POST", "projects/alpha/dirs", b'{"path": "/planted"}', "application/json")
    assert alice.send("DELETE", "projects/alpha").status_code == 200
    assert User(server, "root").create("alpha").status_code == 201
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
        alice = Principal("alice", "alice", ALL_SCOPES, "ui", admin=True)
        await services.projects.create(alice, "alpha", True)
        inside = await services.projects.enter(alice, "alpha")
        async with services.projects._lock:  # a join holds it
            change = asyncio.create_task(services.projects.set_auto_join(inside, False))
            await asyncio.sleep(0.1)
            assert not change.done()
        await change
        with pytest.raises(errors.NotFound):
            await services.projects.enter(
                replace(alice, tenant="bob", username="bob", admin=False), "alpha"
            )

    asyncio.run(scenario())
