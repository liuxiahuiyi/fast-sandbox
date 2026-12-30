"""Nothing is lost when a folder is replaced, and large requests and old records are limited."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import io
import json
import logging
import os
import socket
import sqlite3
import time
import tracemalloc
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from fast_sandbox.adapters.filesystem import jail
from fast_sandbox.adapters.storage.sql import SqlTokens, create_database, create_tables
from fast_sandbox.app import create_application
from fast_sandbox.core import errors
from fast_sandbox.core.identity import ALL_SCOPES, SCOPE_READ
from fast_sandbox.core.paths import ASIDE_PREFIX, TEMP_PREFIX
from fast_sandbox.interfaces.mcp import bodies
from fast_sandbox.services import authentication
from fast_sandbox.services import replace as swapping
from fast_sandbox.services import tree as tree_module
from fast_sandbox.services.authentication import TokenService
from fast_sandbox.services.maintenance import remove_stale_uploads
from fast_sandbox.services.view import TenantView
from tests.conftest import Server, data_roots, free_port, make_config, project_dir, serve
from tests.test_files import ALICE, build, search_of
from tests.test_projects import User
from tests.test_races import Held
from tests.test_tree import pack

BOB = replace(ALICE, tenant="bob", username="bob")


def own(base: Path, tenant: str = "alice") -> Path:
    return project_dir(base) / "tenants" / tenant


def temporary(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if p.name.startswith(TEMP_PREFIX))


# -- replacing a folder -----------------------------------------------------------


@contextlib.contextmanager
def replacing(base: Path) -> Iterator[tuple[Any, Any, Path]]:
    """An application with alice's folder "proj", and a function that uploads over it."""
    application = create_application(make_config(base))
    with asyncio.Runner() as runner:
        services = application.services
        who = runner.run(services.projects.enter(replace(ALICE, project=""), "demo"))
        runner.run(services.files.write(who, "/proj/original.txt", [b"precious"]))

        def upload() -> Any:
            data = io.BytesIO(pack({"proj/new.txt": "new"}))
            return runner.run(services.tree.upload(who, "personal", "/", data))

        yield application, upload, own(base)
        runner.run(application.close())


def interfere(monkeypatch: pytest.MonkeyPatch, before_swap: Any) -> None:
    """Run ``before_swap`` when the new folder is about to take its place."""
    rename = jail.LocalTree.rename

    def racing(tree: jail.LocalTree, parts: Any, name: str) -> None:
        if name == "proj" and not parts[-1].startswith(ASIDE_PREFIX):
            before_swap()
        rename(tree, parts, name)

    monkeypatch.setattr(jail.LocalTree, "rename", racing)


@pytest.mark.parametrize("newcomer", ["empty folder", "folder with files", "file"])
def test_the_previous_folder_survives_a_newcomer_under_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, newcomer: str
) -> None:
    with replacing(tmp_path) as (_, upload, root):

        def command() -> None:
            if newcomer == "file":
                (root / "proj").write_text("theirs")
            else:
                (root / "proj").mkdir()
                if newcomer == "folder with files":
                    (root / "proj" / "theirs").write_text("theirs")

        interfere(monkeypatch, command)
        with pytest.raises(errors.Conflict, match=r"the previous one is proj\.original-"):
            upload()
        (kept,) = root.glob("proj.original-*")
        assert (kept / "original.txt").read_text() == "precious"
        assert (root / "proj").exists() and temporary(root) == []


def test_another_failure_puts_the_folder_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with replacing(tmp_path) as (_, upload, root):

        def fail() -> None:
            raise OSError("disk")

        interfere(monkeypatch, fail)
        with pytest.raises(OSError, match="disk"):
            upload()
        assert (root / "proj" / "original.txt").read_text() == "precious"
        assert temporary(root) == [] and not list(root.glob("proj.original-*"))


def test_a_replaced_folder_that_cannot_be_removed_is_removed_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with replacing(tmp_path) as (application, upload, root):
        remove = jail.LocalTree.remove
        busy = [True]

        def refuse(tree: jail.LocalTree, parts: Any, *, recursive: bool) -> None:
            if busy[0] and parts[-1].startswith(TEMP_PREFIX):
                raise OSError("Directory not empty")  # a command is writing into it
            remove(tree, parts, recursive=recursive)

        monkeypatch.setattr(jail.LocalTree, "remove", refuse)
        assert upload().path == "/proj"  # the upload itself succeeded
        (left,) = temporary(root)
        assert not left.startswith(ASIDE_PREFIX) and "cannot remove" in caplog.text
        files = application.services.files
        upload()  # still busy: kept for another try
        assert len(temporary(root)) == 2
        busy[0] = False
        asyncio.run(files.write(inside(application), "/other", [b"x"]))
        assert temporary(root) == [] and not files.workspace.leftovers.sweep("alice")


def inside(application: Any) -> Any:
    """Alice, in the project "demo"."""
    return asyncio.run(application.services.projects.enter(replace(ALICE, project=""), "demo"))


def test_an_upload_tries_the_leftovers_too_and_counts_what_is_freed(tmp_path: Path) -> None:
    files = build(tmp_path)
    tree = files.workspace.view("demo", "alice").own
    (own(tmp_path) / f"{TEMP_PREFIX}x").mkdir()
    files.workspace.leftovers._pending["alice"] = [(tree, (f"{TEMP_PREFIX}x",)), (tree, ("gone",))]
    files.workspace.usage._usage["alice"] = {"demo": (time.monotonic(), 999, 999)}
    files.workspace.sweep("bob")
    assert "alice" in files.workspace.usage._usage
    files.workspace.sweep("alice")
    assert "alice" not in files.workspace.usage._usage and temporary(own(tmp_path)) == []


def test_a_replaced_folder_that_cannot_be_renamed_is_still_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with replacing(tmp_path) as (_, upload, root):
        rename = jail.LocalTree.rename

        def refuse(tree: jail.LocalTree, parts: Any, name: str) -> None:
            if parts[-1].startswith(ASIDE_PREFIX):
                raise OSError("busy")
            rename(tree, parts, name)

        monkeypatch.setattr(jail.LocalTree, "rename", refuse)
        upload()
        assert temporary(root) == [] and (root / "proj" / "new.txt").exists()


def test_temporary_names_fit_and_can_be_read_back() -> None:
    for name in ("a", "a-b.original", "é" * 127, "x" * 255):
        aside = swapping.aside_name(name)
        assert len(aside.encode()) <= 255 and name.startswith(swapping.original_name(aside))
        kept = swapping.kept_name(name)
        assert len(kept.encode()) <= 255 and ".original-" in kept
    assert swapping.original_name(swapping.aside_name("a-b")) == "a-b"
    for other in ("proj", f"{TEMP_PREFIX}abc", f"{ASIDE_PREFIX}short-x", ASIDE_PREFIX, "abc-def"):
        assert swapping.original_name(other) == ""


@pytest.mark.parametrize("taken", [False, True])
def test_a_folder_set_aside_by_a_killed_server_is_given_back(tmp_path: Path, taken: bool) -> None:
    config = make_config(tmp_path)
    root = own(tmp_path)
    aside = root / swapping.aside_name("proj")
    (aside / f"{TEMP_PREFIX}inner").mkdir(parents=True)
    (aside / "original.txt").write_text("precious")
    os.utime(aside, (0, 0))  # as old as the folder it was
    if taken:
        (root / "proj").mkdir()
    remove_stale_uploads(data_roots(config))
    assert not aside.exists()
    (found,) = root.glob("proj.original-*") if taken else [root / "proj"]
    assert (found / "original.txt").read_text() == "precious"


def test_a_folder_that_cannot_be_given_back_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    config = make_config(tmp_path)
    aside = own(tmp_path) / swapping.aside_name("proj")
    aside.mkdir(parents=True)
    os.utime(aside, (0, 0))

    def refuse(*args: Any) -> None:
        raise OSError("read-only")

    monkeypatch.setattr(os, "rename", refuse)
    remove_stale_uploads(data_roots(config))
    assert aside.exists() and "cannot restore" in caplog.text


# -- counting after a failed write ---------------------------------------------------


def test_folders_left_by_a_failed_write_are_counted(tmp_path: Path) -> None:
    files = build(tmp_path, storage=10)

    async def scenario() -> None:
        await files.write(ALICE, "/seed", [b"x"])
        _, before = files.workspace.view("demo", "alice").own.usage()
        files.workspace.usage.max_files = before + 6
        with pytest.raises(errors.QuotaExceeded, match="storage"):
            await files.write(ALICE, "/a/b/c/d/e/f", [b"x" * 50])
        files.workspace.usage.max_files = before + 5  # the five folders the failed write left
        with pytest.raises(errors.QuotaExceeded, match="files and folders"):
            await files.write(ALICE, "/new", [b""])

    asyncio.run(scenario())


# -- slots that everyone shares -----------------------------------------------------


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


# -- large requests -------------------------------------------------------------------


def call(arguments: dict[str, Any], tool: str = "ls") -> bytes:
    params = {"name": tool, "arguments": arguments}
    return json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    ).encode()


@pytest.mark.parametrize(
    ("body", "values"),
    [
        (b"", 0),
        (b'{"a":1}', 1),
        (b"[1,2,3]", 3),
        (b'["a,b{[",2]', 2),
        (b'"\\",{[" , {}', 2),
        (b'"\\\\",[', 2),
        (b'[1,"unterminated,{', 2),
    ],
)
def test_values_are_counted_outside_strings(body: bytes, values: int) -> None:
    assert bodies.count_values(body) == values


def test_a_long_string_full_of_separators_is_counted_quickly() -> None:
    body = b'{"content":"' + b'a,{\\"[' * 2_000_000 + b'"}'
    started = time.monotonic()
    assert bodies.count_values(body) == 1
    assert time.monotonic() - started < 3


def messages(*chunks: bytes) -> Any:
    queue = [
        {"type": "http.request", "body": c, "more_body": i < len(chunks) - 1}
        for i, c in enumerate(chunks)
    ]

    async def receive() -> Any:
        return queue.pop(0) if queue else {"type": "http.disconnect"}

    receive.queue = queue  # type: ignore[attr-defined]
    return receive


def test_the_body_is_replayed_and_later_messages_passed_on() -> None:
    async def scenario() -> None:
        async with bodies.Bodies(100).admit("a", messages(b"ab", b"cd")) as again:
            assert (await again())["body"] == b"abcd"
            assert (await again())["type"] == "http.disconnect"

        async def gone() -> Any:
            return {"type": "http.disconnect"}

        async with bodies.Bodies(100).admit("a", gone) as again:
            assert (await again())["body"] == b""

    asyncio.run(scenario())


def test_body_size_and_value_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bodies, "MAX_VALUES", 10)

    async def scenario() -> None:
        limited = bodies.Bodies(40)
        async with limited.admit("a", messages(b"[" + b"1," * 9 + b"1]")):
            pass
        for chunks, error in (
            ((b"x" * 41,), errors.TooLarge),
            ((b"x" * 30, b"x" * 30), errors.TooLarge),
            ((b"[" + b"1," * 10 + b"1]",), errors.InvalidArgument),
        ):
            with pytest.raises(error):
                async with limited.admit("a", messages(*chunks)):
                    pass

    asyncio.run(scenario())


def test_few_large_bodies_are_held_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bodies, "LARGE_BYTES", 4)
    monkeypatch.setattr(bodies, "LARGE_PER_TENANT", 1)
    monkeypatch.setattr(bodies, "LARGE_TOTAL", 2)
    monkeypatch.setattr(bodies, "WAIT_SECONDS", 0.2)

    async def scenario() -> None:
        limited = bodies.Bodies(100)

        async def large(tenant: str) -> None:
            async with limited.admit(tenant, messages(b"12345", b"rest")):
                pass

        monkeypatch.setattr(bodies, "carries_content", lambda body: True)
        async with limited.admit("a", messages(b"12345")):
            receive = messages(b"12345", b"unread")
            with pytest.raises(errors.QuotaExceeded):
                async with limited.admit("a", receive):
                    pass
            assert len(receive.queue) == 1  # the rest was not read
            async with limited.admit("a", messages(b"1234")):
                pass  # small ones are not held back
            async with limited.admit("b", messages(b"12345")):
                with pytest.raises(errors.QuotaExceeded):  # the total
                    await large("c")
            await large("c")
        await large("a")
        assert limited._total._value == 2 and limited._tenants["a"]._value == 1

    asyncio.run(scenario())


UNTERMINATED = [b'"', b'"abc', b'"abc\\', b'"\\"', b'{"a":"\\"\\"', b'"\\\\\\']


@pytest.mark.parametrize("body", UNTERMINATED)
def test_an_unterminated_string_hides_the_rest(body: bytes) -> None:
    assert bodies.count_values(b"[" + body + b",{[") <= 2


@pytest.mark.parametrize(
    "body",
    [
        b'"' + b'\\"' * 1_000_000,
        b'"' + b'\\"' * 1_000_000 + b"\\",
        b'"' * 2_000_001,
        b'{"a":' + b'"\\' * 1_000_000,
        b'"' + b"\\" * 2_000_001,
    ],
    ids=["escaped quotes", "then a backslash", "quotes", "pairs", "backslashes"],
)
def test_counting_takes_linear_time(body: bytes) -> None:
    started = time.monotonic()
    bodies.count_values(body)
    assert time.monotonic() - started < 3  # hours, if the search restarted at every quote


def slow(*chunks: bytes, then: float) -> Any:
    """Gives ``chunks``, announcing more, and the rest ``then`` seconds later."""
    queue = list(chunks)

    async def receive() -> Any:
        if queue:
            return {"type": "http.request", "body": queue.pop(0), "more_body": True}
        await asyncio.sleep(then)
        return {"type": "http.request", "body": b"", "more_body": False}

    return receive


def test_a_stalled_large_body_gives_up_its_place(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bodies, "LARGE_BYTES", 4)
    monkeypatch.setattr(bodies, "READ_SECONDS", 0.2)

    monkeypatch.setattr(bodies, "carries_content", lambda body: True)

    async def scenario() -> None:
        limited = bodies.Bodies(100)
        started = time.monotonic()
        with pytest.raises(errors.InvalidArgument, match="too long"):
            async with limited.admit("a", slow(b"12345", then=60)):
                pass
        assert time.monotonic() - started < 5
        assert limited._total._value == bodies.LARGE_TOTAL
        assert limited._tenants["a"]._value == bodies.LARGE_PER_TENANT
        # In time, or too small to hold a place: nothing is cut off.
        for receive in (slow(b"12345", then=0.05), slow(b"12", then=0.4)):
            async with limited.admit("a", receive):
                await asyncio.sleep(0.3)  # the deadline is for reading only

    asyncio.run(scenario())


def test_a_slow_sender_takes_no_shared_place(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bodies, "LARGE_BYTES", 4)
    monkeypatch.setattr(bodies, "LARGE_TOTAL", 1)
    monkeypatch.setattr(bodies, "WAIT_SECONDS", 0.2)
    monkeypatch.setattr(bodies, "carries_content", lambda body: True)

    async def scenario() -> None:
        limited = bodies.Bodies(100)

        async def send(tenant: str, receive: Any) -> bytes:
            async with limited.admit(tenant, receive) as again:
                return bytes((await again())["body"])

        stalled = [
            asyncio.create_task(send(t, slow(b"12345", then=60))) for t in ("a", "a", "b", "b")
        ]
        await asyncio.sleep(0.1)
        assert limited._total._value == 1
        assert await send("c", messages(b"12345", b"678")) == b"12345678"
        with pytest.raises(errors.QuotaExceeded):  # their own places are taken
            await send("a", messages(b"12345"))
        for task in stalled:
            task.cancel()
        await asyncio.gather(*stalled, return_exceptions=True)
        assert limited._tenants["a"]._value == bodies.LARGE_PER_TENANT

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("body", "allowed"),
    [
        (call({}, "write_file"), True),
        (call({}, "edit_file"), True),
        (call({}, "execute"), False),
        (call({}, "ls"), False),
        (b'{"method":"ping"}', False),
        (b'{"method":"tools/call"}', False),
        (b'{"method":"tools/call","params":[]}', False),
        (b'[{"method":"tools/call","params":{"name":"write_file"}}]', False),
        (b"not json", False),
        (b"\xff\xfe", False),
        (call({}, "write_file").decode().encode("utf-16"), False),
        (b"[" * 100_000, False),
    ],
)
def test_which_requests_may_be_large(body: bytes, allowed: bool) -> None:
    assert bodies.carries_content(body) is allowed


def test_counting_stops_at_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bodies, "MAX_VALUES", 10)
    for values in (9, 10):
        assert bodies.count_values(b"[" + b"1," * (values - 1) + b"1]") == values
    assert bodies.count_values(b"[" + b"1," * 1000 + b"1]") == 11
    # Strings without separators cannot be JSON once there are too many of them.
    assert bodies.count_values(b'x""' * 22) == 0
    assert bodies.count_values(b'x""' * 23) == 11


@pytest.mark.parametrize("unit", [b'x""', b'ab""', b'""', b'"":', b",", b'{"a":"b",'])
def test_counting_needs_little_memory(unit: bytes) -> None:
    body = unit * (8 * 1024 * 1024 // len(unit))
    tracemalloc.start()
    try:
        started = time.monotonic()
        bodies.count_values(body)
        assert time.monotonic() - started < 3
        assert tracemalloc.get_traced_memory()[1] < 1024 * 1024  # nothing like a copy
    finally:
        tracemalloc.stop()


def test_a_long_string_is_not_copied_while_counting() -> None:
    body = b'{"content":"' + b"a" * (8 * 1024 * 1024) + b'"}'
    tracemalloc.start()
    try:
        assert bodies.count_values(body) == 1
        assert tracemalloc.get_traced_memory()[1] < 1024 * 1024
    finally:
        tracemalloc.stop()


# -- shared content being replaced while listed ----------------------------------------


@pytest.mark.parametrize("folder", ["/skills", "home"])
def test_listing_goes_on_while_a_shared_entry_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str
) -> None:
    files = build(tmp_path)
    path = files.home if folder == "home" else folder
    gone = ".mytool" if folder == "home" else "pdf-tools"
    stat = TenantView.stat

    def swapped_away(view: TenantView, parts: Any) -> Any:
        if parts[-1:] == (gone,):
            raise errors.NotFound
        return stat(view, parts)

    async def scenario() -> None:
        before = [i.entry.name for i in await files.ls(ALICE, path)]
        assert gone in before
        monkeypatch.setattr(TenantView, "stat", swapped_away)
        after = [i.entry.name for i in await files.ls(ALICE, path)]
        assert after == [name for name in before if name != gone]
        await search_of(files).glob(ALICE, "**", "/")

    asyncio.run(scenario())


# -- a client that goes away ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "url", "kind"),
    [
        ("POST", "projects/demo/dirs", "application/json"),
        ("PUT", "projects/demo/content?path=/f&version=x", "text/plain"),
        ("POST", "projects/demo/upload?path=/", "multipart/form-data; boundary=b"),
        ("POST", "projects/demo/tree?path=/&scope=personal", "application/zip"),
    ],
)
def test_an_aborted_request_is_not_logged_as_an_error(
    server: Server,
    caplog: pytest.LogCaptureFixture,
    method: str,
    url: str,
    kind: str,
) -> None:
    user = User(server, "alice")
    log = logging.getLogger("uvicorn.error")
    log.addHandler(caplog.handler)
    try:
        held = Held(user, method, url, b"--b\r\n" + b"x" * 100, kind)
        held.socket.close()  # after the headers and the first byte
        time.sleep(0.5)
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []
    finally:
        log.removeHandler(caplog.handler)
    assert user.get("projects/demo/list", path="/").status_code == 200


# -- deleting a folder that is being written into --------------------------------------


@pytest.mark.parametrize("through", ["files", "web"])
def test_a_busy_folder_is_gone_at_once_and_removed_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, through: str
) -> None:
    application = create_application(make_config(tmp_path))
    services = application.services
    remove = jail.LocalTree.remove
    busy = [True]

    def writing(tree: jail.LocalTree, parts: Any, *, recursive: bool) -> None:
        if busy[0] and recursive:
            raise errors.Conflict("files are still being written")
        remove(tree, parts, recursive=recursive)

    async def scenario() -> None:
        who = await services.projects.enter(replace(ALICE, project=""), "demo")
        await services.files.write(who, "/sub/d/f", [b"x"])
        monkeypatch.setattr(jail.LocalTree, "remove", writing)
        if through == "files":
            await services.files.delete(who, "/sub/d")
        else:
            assert await services.tree.remove(who, "/sub/d") == "personal"
        folder = own(tmp_path) / "sub"
        (left,) = temporary(folder)
        assert not (folder / "d").exists() and (folder / left / "f").exists()
        assert [i.entry.name for i in await services.files.ls(who, "/sub")] == []
        busy[0] = False
        await services.files.write(who, "/other", [b"x"])
        assert temporary(folder) == []
        await application.close()

    asyncio.run(scenario())


def test_a_busy_folder_removed_by_someone_else_is_no_error(tmp_path: Path) -> None:
    class Gone:
        def remove(self, parts: Any, *, recursive: bool) -> None:
            raise errors.Conflict("busy")

        def rename(self, parts: Any, name: str) -> None:
            raise errors.NotFound

    leftovers = swapping.Leftovers()
    swapping.discard(Gone(), ("d",), leftovers, "alice")  # type: ignore[arg-type]
    assert not leftovers.sweep("alice")


# -- removing while something writes, and special files ---------------------------------


def test_removing_a_folder_that_is_being_written_into(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "d" / "sub").mkdir(parents=True)
    (tmp_path / "d" / "sub" / "f").write_text("x")
    tree = jail.LocalTree(str(tmp_path))
    rmdir = os.rmdir

    def written_meanwhile(name: str, *, dir_fd: int) -> None:
        if name == "d":
            os.close(os.open("d/new", os.O_WRONLY | os.O_CREAT, dir_fd=dir_fd))
        rmdir(name, dir_fd=dir_fd)

    with monkeypatch.context() as patched:
        patched.setattr(os, "rmdir", written_meanwhile)
        with pytest.raises(errors.Conflict, match="try again"):
            tree.remove(("d",), recursive=True)
    tree.remove(("d",), recursive=True)  # once the writing has stopped
    assert not (tmp_path / "d").exists()


@pytest.mark.parametrize("what", ["unlink", "rmdir"])
def test_what_disappears_during_a_removal_is_no_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    (tmp_path / "d" / "sub").mkdir(parents=True)
    (tmp_path / "d" / "sub" / "f").write_text("x")
    real = getattr(os, what)

    def already_gone(name: str, *, dir_fd: int) -> None:
        real(name, dir_fd=dir_fd)  # by something else, a moment earlier
        real(name, dir_fd=dir_fd)

    monkeypatch.setattr(os, what, already_gone)
    jail.LocalTree(str(tmp_path)).remove(("d",), recursive=True)
    assert not (tmp_path / "d").exists()


def test_other_removal_errors_are_not_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "f").write_text("x")

    def broken(name: str, *, dir_fd: int) -> None:
        raise OSError(errno.EIO, "disk")

    monkeypatch.setattr(os, "unlink", broken)
    with pytest.raises(OSError, match="disk"):
        jail.LocalTree(str(tmp_path)).remove(("d",), recursive=True)


def test_a_folder_with_content_is_not_removed_without_recursion(tmp_path: Path) -> None:
    (tmp_path / "d" / "sub").mkdir(parents=True)
    tree = jail.LocalTree(str(tmp_path))
    with pytest.raises(errors.InvalidArgument, match="not empty"):
        tree.remove(("d",), recursive=False)
    tree.remove(("d", "sub"), recursive=False)
    tree.remove(("d",), recursive=False)
    assert not (tmp_path / "d").exists()


def test_another_error_removing_an_empty_folder_is_not_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "d").mkdir()

    def broken(name: str, *, dir_fd: int) -> None:
        raise OSError(errno.EIO, "disk")

    monkeypatch.setattr(os, "rmdir", broken)
    with pytest.raises(OSError, match="disk"):
        jail.LocalTree(str(tmp_path)).remove(("d",), recursive=False)


@pytest.mark.parametrize("call", ["rename", "move"])
@pytest.mark.parametrize(
    ("code", "expected"), [(errno.ENOTEMPTY, errors.AlreadyExists), (errno.EIO, OSError)]
)
def test_a_name_taken_just_before_a_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: str, code: int, expected: type
) -> None:
    (tmp_path / "a").mkdir()

    def taken(*args: Any, **kwargs: Any) -> None:
        raise OSError(code, "raced")

    monkeypatch.setattr(os, "rename", taken)
    tree = jail.LocalTree(str(tmp_path))
    with pytest.raises(expected):
        tree.rename(("a",), "b") if call == "rename" else tree.move(("a",), ("b",))


def test_a_partly_failed_web_delete_is_counted_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application = create_application(make_config(tmp_path))
    services = application.services

    async def scenario() -> None:
        who = await services.projects.enter(replace(ALICE, project=""), "demo")
        await services.files.write(who, "/d/f", [b"x"])
        assert "alice" in services.files.workspace.usage._usage

        def busy(*args: Any, **kwargs: Any) -> None:
            raise errors.ReadOnly("no")

        monkeypatch.setattr(jail.LocalTree, "remove", busy)
        with pytest.raises(errors.ReadOnly):
            await services.tree.remove(who, "/d")
        assert "alice" not in services.files.workspace.usage._usage
        await application.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["socket", "fifo"])
def test_special_files_cannot_be_read(tmp_path: Path, kind: str) -> None:
    files = build(tmp_path)

    async def scenario() -> None:
        await files.ls(ALICE, "/")
        with special(own(tmp_path), kind):
            for call in (files.read(ALICE, "/s"), files.edit(ALICE, "/s", "a", "b")):
                with pytest.raises(errors.InvalidArgument, match="not a regular file"):
                    await call
            await files.delete(ALICE, "/s")

    asyncio.run(scenario())


@contextlib.contextmanager
def special(folder: Path, kind: str) -> Iterator[None]:
    before = os.getcwd()
    with socket.socket(socket.AF_UNIX) as server:
        os.chdir(folder)  # a socket path must be short
        try:
            server.bind("s") if kind == "socket" else os.mkfifo("s")
        finally:
            os.chdir(before)
        yield


@pytest.mark.parametrize(
    ("code", "expected"),
    [(errno.ENXIO, errors.InvalidArgument), (errno.EOPNOTSUPP, errors.InvalidArgument),
     (errno.EIO, OSError)],
)  # fmt: skip
def test_a_file_that_becomes_a_socket_while_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, expected: type
) -> None:
    (tmp_path / "f").write_text("x")
    open_ = os.open

    def raced(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if path == "f":
            raise OSError(code, "raced")
        return open_(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", raced)
    with pytest.raises(expected):
        jail.LocalTree(str(tmp_path)).open_read(("f",))


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    yield from serve(make_config(tmp_path, free_port()), tmp_path)


def token(server: Server) -> dict[str, str]:
    async def create() -> str:
        engine = create_database(server.base / "db" / "fs.db")
        try:
            secret, _ = await TokenService(SqlTokens(engine)).create("alice", "t", ALL_SCOPES)
            return secret
        finally:
            await engine.dispose()

    return {
        "Authorization": f"Bearer {asyncio.run(create())}",
        "X-Project": "demo",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }


def test_mcp_refuses_bodies_of_countless_values(server: Server) -> None:
    headers = token(server)
    with httpx.Client(base_url=server.url, headers=headers, timeout=60) as client:
        big = "," * (2 * 1024 * 1024)
        written = client.post(
            "/mcp", content=call({"file_path": "/big", "content": big}, "write_file")
        )
        assert written.status_code == 200 and '"isError":false' in written.text.replace(" ", "")
        for tool, arguments in (("ls", {"path": "/", "x": big}), ("execute", {"command": big})):
            refused = client.post("/mcp", content=call(arguments, tool))
            assert refused.status_code == 413 and "write_file" in refused.json()["message"]
        many = client.post("/mcp", content=call({"path": "/", "x": [{}] * 100_001}))
        assert many.status_code == 400 and "JSON values" in many.json()["message"]
        huge = client.post("/mcp", content=b" " * (22 * 1024 * 1024))
        assert huge.status_code == 413
        assert client.post("/mcp", content=call({"path": "/"})).status_code == 200
    unknown = httpx.post(f"{server.url}/mcp", content=call({"x": [{}] * 100_001}))
    assert unknown.status_code == 401  # nothing is read for a caller without a credential


# -- old tokens -------------------------------------------------------------------------


def rows(path: Path) -> dict[str, int]:
    with contextlib.closing(sqlite3.connect(path)) as db:
        query = "select username, count(*) from access_tokens group by username"
        return dict(db.execute(query).fetchall())


def insert(path: Path, user: str, name: str, *, expires: int, revoked: int | None) -> None:
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "insert into access_tokens (id, username, name, hash, scopes, created_at,"
            " expires_at, revoked_at) values (?, ?, ?, ?, ?, 0, ?, ?)",
            (f"{user}-{name}", user, name, f"{user}-{name}", SCOPE_READ, expires, revoked),
        )


def test_old_tokens_are_deleted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(authentication, "MAX_INACTIVE_TOKENS", 3)
    path = tmp_path / "db" / "fs.db"
    create_tables(path)
    now, day = int(time.time()), 86400
    later, long_ago = now + day, now - 31 * day
    insert(path, "alice", "revoked-long-ago", expires=later, revoked=long_ago)
    insert(path, "alice", "expired-long-ago", expires=long_ago, revoked=None)
    insert(path, "alice", "revoked-recently", expires=later, revoked=now - 29 * day)
    insert(path, "alice", "expired-recently", expires=now - 29 * day, revoked=None)
    insert(path, "alice", "active", expires=later, revoked=None)
    insert(path, "bob", "revoked-long-ago", expires=later, revoked=long_ago)

    async def scenario() -> None:
        engine = create_database(path)
        repository = SqlTokens(engine)
        service = TokenService(repository)
        assert await repository.count_active("alice", now) == 1
        await service.create("alice", "new", frozenset({SCOPE_READ}))
        names = {t.name for t in await service.list("alice")}
        assert names == {"revoked-recently", "expired-recently", "active", "new"}
        for index in range(5):  # more than are kept: the oldest go first
            insert(path, "alice", f"r{index}", expires=later, revoked=now - 100 + index)
        await service.create("alice", "newer", frozenset({SCOPE_READ}))
        names = {t.name for t in await service.list("alice")}
        assert names == {"active", "new", "newer", "r2", "r3", "r4"}
        await engine.dispose()

    asyncio.run(scenario())
    assert rows(path)["bob"] == 1  # only the caller's own


@pytest.mark.parametrize(("active", "allowed"), [(19, True), (20, False)])
def test_only_active_tokens_count_towards_the_limit(
    tmp_path: Path, active: int, allowed: bool
) -> None:
    path = tmp_path / "db" / "fs.db"
    create_tables(path)
    later = int(time.time()) + 86400
    for index in range(active):
        insert(path, "alice", f"a{index}", expires=later, revoked=None)
    for index in range(30):
        insert(path, "alice", f"gone{index}", expires=later, revoked=int(time.time()))

    async def scenario() -> None:
        engine = create_database(path)
        create = TokenService(SqlTokens(engine)).create("alice", "new", frozenset({SCOPE_READ}))
        if allowed:
            await create
        else:
            with pytest.raises(errors.InvalidArgument, match="too many active"):
                await create
        await engine.dispose()

    asyncio.run(scenario())
