"""Locks and shared places: what waits for what, and what one tenant can hold."""

from __future__ import annotations

import asyncio
import io
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from fast_sandbox.app import create_application
from fast_sandbox.core.identity import ALL_SCOPES, Principal
from fast_sandbox.services import tree as tree_module
from fast_sandbox.services import workspace as workspace_module
from fast_sandbox.services.concurrency import run_to_completion
from fast_sandbox.services.view import TenantView
from tests.conftest import (
    Server,
    add_project,
    free_port,
    make_config,
    project_dir,
    serve,
    write,
)
from tests.support.files import ALICE, BOB, build, search_of
from tests.support.tree import pack


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    config = make_config(tmp_path, free_port(), auth={"admins": ["root"]})
    yield from serve(config, tmp_path)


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


async def until(condition: Any, seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "did not happen"
        await asyncio.sleep(0.01)


class Blocked:
    """Makes listing alice's files wait until released."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.release = threading.Event()
        self.running = 0
        listdir = TenantView.listdir

        def slow(view: TenantView, parts: Any) -> Any:
            if view.own.root.endswith("/alice"):
                self.running += 1
                self.release.wait(10)
            return listdir(view, parts)

        monkeypatch.setattr(TenantView, "listdir", slow)


def test_one_tenant_reads_with_a_few_threads_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = build(tmp_path)

    async def scenario() -> None:
        blocked = Blocked(monkeypatch)
        calls = [asyncio.create_task(files.ls(ALICE, "/")) for _ in range(12)]
        await until(lambda: blocked.running == workspace_module.MAX_READS_PER_TENANT)
        await asyncio.sleep(0.2)
        assert blocked.running == workspace_module.MAX_READS_PER_TENANT == 4
        assert await asyncio.wait_for(files.ls(BOB, "/"), 2)
        blocked.release.set()
        await asyncio.gather(*calls)

    asyncio.run(scenario())


def test_a_cancelled_call_keeps_its_place_until_the_thread_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = build(tmp_path)

    async def scenario() -> None:
        blocked = Blocked(monkeypatch)
        calls = [asyncio.create_task(files.ls(ALICE, "/")) for _ in range(4)]
        await until(lambda: blocked.running == 4)
        for call in calls:
            call.cancel()
        await asyncio.sleep(0.2)
        assert files.workspace.reading("alice").locked() and not any(call.done() for call in calls)
        blocked.release.set()
        done = await asyncio.gather(*calls, return_exceptions=True)
        assert all(isinstance(result, asyncio.CancelledError) for result in done)
        assert not files.workspace.reading("alice").locked()

    asyncio.run(scenario())


def test_run_to_completion_returns_and_raises() -> None:
    async def scenario() -> None:
        assert await run_to_completion(lambda: 5) == 5
        with pytest.raises(ZeroDivisionError):
            await run_to_completion(lambda: 1 // 0)
        release = threading.Event()

        def fail() -> None:
            release.wait(5)
            raise ValueError("too late to matter")

        task = asyncio.create_task(run_to_completion(fail))
        await asyncio.sleep(0.1)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


def test_waiting_to_unpack_holds_neither_the_tenant_nor_a_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application = create_application(make_config(tmp_path))
    files, tree = application.services.files, application.services.tree

    async def scenario() -> None:
        import io

        alice = await application.services.projects.enter(replace(ALICE, project=""), "demo")
        bob = await application.services.projects.enter(replace(BOB, project=""), "demo")

        def upload(who: Any, name: str) -> asyncio.Task[Any]:
            data = io.BytesIO(pack({f"{name}/f": "x"}))
            return asyncio.create_task(tree.upload(who, "personal", "/", data))

        tree._unpacking = asyncio.Semaphore(0)  # others are unpacking
        waiting = upload(alice, "one")
        await asyncio.sleep(0.1)
        await asyncio.wait_for(files.write(alice, "/meanwhile", [b"x"]), 2)
        tree._unpacking.release()
        await waiting

        tree._unpacking = asyncio.Semaphore(2)
        release = threading.Event()
        store = tree._store

        def slow(*args: Any) -> None:
            if args[1].root.endswith("/alice"):
                release.wait(10)
            store(*args)

        monkeypatch.setattr(tree, "_store", slow)
        first, second = upload(alice, "two"), upload(alice, "three")
        await asyncio.sleep(0.2)
        await asyncio.wait_for(upload(bob, "his"), 3)  # alice holds one slot, not both
        release.set()
        await asyncio.gather(first, second)
        await application.close()

    asyncio.run(scenario())


def test_a_search_waits_for_its_own_tenant_without_a_global_slot(tmp_path: Path) -> None:
    files = build(tmp_path)

    async def scenario() -> None:
        busy = files.workspace.reading("alice")
        for _ in range(4):
            await busy.acquire()
        searches = [asyncio.create_task(search_of(files).glob(ALICE, "*", "/")) for _ in range(2)]
        await asyncio.sleep(0.2)
        assert search_of(files)._searches._value == 4 and not any(s.done() for s in searches)
        await asyncio.wait_for(search_of(files).glob(BOB, "*", "/"), 2)
        for _ in range(4):
            busy.release()
        await asyncio.gather(*searches)
        assert search_of(files)._searches._value == 4 and not busy.locked()

    asyncio.run(scenario())


def test_an_upload_waiting_for_its_tenant_holds_no_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tree_module, "SLOT_PATIENCE", 0.1)
    application = create_application(make_config(tmp_path))
    services = application.services

    async def scenario() -> None:
        alice = await services.projects.enter(replace(ALICE, project=""), "demo")
        bob = await services.projects.enter(replace(BOB, project=""), "demo")
        services.tree._unpacking = asyncio.Semaphore(1)

        def upload(who: Any) -> asyncio.Task[Any]:
            data = io.BytesIO(pack({"box/f": "x"}))
            return asyncio.create_task(services.tree.upload(who, "personal", "/", data))

        async with services.files.workspace.lock("alice"):  # something long, such as a large delete
            waiting = upload(alice)
            await asyncio.sleep(0.4)
            await asyncio.wait_for(upload(bob), 3)
            assert not waiting.done()
        await asyncio.wait_for(waiting, 3)
        assert services.tree._unpacking._value == 1
        assert not services.files.workspace.lock("alice").locked()

        # Cancelled while waiting for either, nothing stays held.
        for held in (services.files.workspace.lock("alice"), services.tree._unpacking):
            await held.acquire()
            cancelled = upload(alice)
            await asyncio.sleep(0.25)
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            held.release()
            assert services.tree._unpacking._value == 1
            assert not services.files.workspace.lock("alice").locked()
        await application.close()

    asyncio.run(scenario())
