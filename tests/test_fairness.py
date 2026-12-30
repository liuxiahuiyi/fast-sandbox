"""One tenant cannot take the server's memory or threads, or the host's secrets."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import threading
import time
import tracemalloc
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest

from fast_sandbox.adapters.filesystem import jail
from fast_sandbox.adapters.sandbox import limits, runtime
from fast_sandbox.adapters.sandbox.bwrap import Profile, build_argv
from fast_sandbox.adapters.sandbox.process import Completed
from fast_sandbox.app import create_application
from fast_sandbox.core import errors
from fast_sandbox.core.paths import MAX_DEPTH
from fast_sandbox.services import search as search_module
from fast_sandbox.services import skills as skills_module
from fast_sandbox.services import workspace as workspace_module
from fast_sandbox.services.concurrency import run_to_completion
from fast_sandbox.services.view import TenantView
from tests.conftest import PROXY_KEY, Server, free_port, make_config, project_dir, serve
from tests.test_files import ALICE, build
from tests.test_sandbox import MOUNTS, pairs
from tests.test_tree import pack, skill

BOB = replace(ALICE, tenant="bob", username="bob")


async def until(condition: Any, seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "did not happen"
        await asyncio.sleep(0.01)


def own(base: Path, tenant: str = "alice") -> Path:
    return project_dir(base) / "tenants" / tenant


# -- edit -----------------------------------------------------------------------


EDITS = [("bb", 8), ("bbb", 12), ("é", 8), ("éé", 16), ("", 0)]


@pytest.mark.parametrize(("new", "size"), EDITS)
def test_the_size_of_an_edit_is_known_before_it_is_made(
    tmp_path: Path, new: str, size: int
) -> None:
    files = build(tmp_path)
    files.write_max_bytes = 10

    async def scenario() -> None:
        await files.write(ALICE, "/f", [b"aaaa"])
        if size > 10:
            with pytest.raises(errors.TooLarge, match="result"):
                await files.edit(ALICE, "/f", "a", new, True)
            assert (own(tmp_path) / "f").read_bytes() == b"aaaa"
        else:
            await files.edit(ALICE, "/f", "a", new, True)
            assert (own(tmp_path) / "f").stat().st_size == size
        await files.write(ALICE, "/g", [b"xxxxxxxxa"])
        await files.edit(ALICE, "/g", "a", "bb")  # exactly the limit
        assert (own(tmp_path) / "g").stat().st_size == 10

    asyncio.run(scenario())


def test_a_huge_replacement_is_refused_without_building_it(tmp_path: Path) -> None:
    files = build(tmp_path)

    async def scenario() -> None:
        await files.write(ALICE, "/f", [b"a" * 1000])
        new = "b" * 500_000
        tracemalloc.start()
        try:
            with pytest.raises(errors.TooLarge):
                await files.edit(ALICE, "/f", "a", new, True)
            assert tracemalloc.get_traced_memory()[1] < 50 * 1024 * 1024
        finally:
            tracemalloc.stop()
        with pytest.raises(errors.InvalidArgument, match="Unicode"):
            await files.edit(ALICE, "/f", "a", "\udcff", True)

    asyncio.run(scenario())


# -- threads ---------------------------------------------------------------------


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


# -- skills ------------------------------------------------------------------------


@pytest.mark.parametrize("too_deep", [False, True])
def test_skill_folders_are_limited_in_depth(tmp_path: Path, too_deep: bool) -> None:
    files = build(tmp_path)

    async def scenario() -> None:
        await files.write(ALICE, "/skills/aa/SKILL.md", [skill("aa")["aa/SKILL.md"].encode()])
        # skills/aa/references is three levels; the deepest allowed folder has MAX_DEPTH - 1.
        levels = MAX_DEPTH - 4 + too_deep
        folder = own(tmp_path) / "skills" / "aa" / "references" / Path(*["d"] * levels)
        folder.mkdir(parents=True)
        problems = await files.skill_problems(ALICE)
        assert ("deeper" in problems.get("aa", "")) is too_deep

    asyncio.run(scenario())


def test_a_very_deep_skill_is_checked_without_recursion(tmp_path: Path) -> None:
    files = build(tmp_path)

    async def scenario() -> None:
        await files.write(ALICE, "/skills/aa/SKILL.md", [skill("aa")["aa/SKILL.md"].encode()])
        fd = os.open(own(tmp_path) / "skills" / "aa", os.O_RDONLY)
        for name in ["references", *["d"] * 1500]:
            os.mkdir(name, dir_fd=fd)
            child = os.open(name, os.O_RDONLY, dir_fd=fd)
            os.close(fd)
            fd = child
        os.close(fd)
        started = time.monotonic()
        assert "deeper" in (await files.skill_problems(ALICE))["aa"]
        assert time.monotonic() - started < 5
        await files.delete(ALICE, "/skills/aa")  # pytest cannot remove so deep a tree

    asyncio.run(scenario())


def test_others_get_the_previous_result_while_one_reads_the_shared_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = build(tmp_path).workspace.view("demo", "alice").catalog
    assert catalog.shared_skills() == {"pdf-tools"}
    started, release = threading.Event(), threading.Event()
    check = skills_module.check_skill

    def slow(*args: Any) -> str | None:
        started.set()
        release.wait(10)
        return check(*args)

    monkeypatch.setattr(skills_module, "check_skill", slow)
    catalog.invalidate()
    reader = threading.Thread(target=catalog.shared_skills)
    reader.start()
    assert started.wait(5)
    began = time.monotonic()
    assert catalog.shared_skills() == {"pdf-tools"}  # without waiting
    shutil.rmtree(catalog.skills_tree.root + "/pdf-tools")
    assert catalog.shared_skills() == set()  # what is gone is not reported
    assert time.monotonic() - began < 1

    fresh: list[set[str]] = []
    waiting = threading.Thread(target=lambda: fresh.append(catalog.shared_skills(fresh=True)))
    waiting.start()
    waiting.join(0.3)
    assert waiting.is_alive()  # a command needs the current result
    release.set()
    reader.join()
    waiting.join()
    assert fresh == [set()]


def test_uploading_a_shared_skill_reads_it_before_answering(server: Server) -> None:
    client, headers = sign_in(server, "root")
    answer = client.post(
        "/api/v1/projects/demo/tree",
        params={"path": "/skills", "scope": "shared"},
        content=pack(skill("fresh")),
        headers={**headers, "Content-Type": "application/zip"},
    )
    assert answer.status_code == 201, answer.text
    catalog = server.application.services.files.workspace.view("demo", "alice").catalog
    assert catalog._known is not None and "fresh" in catalog._known
    removed = client.delete(
        "/api/v1/projects/demo/tree", params={"path": "/skills/fresh"}, headers=headers
    )
    assert removed.status_code == 200, removed.text
    assert "fresh" not in catalog._known


# -- counting ----------------------------------------------------------------------


@pytest.mark.parametrize("moves", [2, 3])
def test_a_scan_is_repeated_when_folders_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moves: int
) -> None:
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "f").write_bytes(b"12345")
    visit, left = jail._visit, [moves]

    def moving(*args: Any, **kwargs: Any) -> None:
        visit(*args, **kwargs)  # counted, then the move is noticed
        if left[0]:
            left[0] -= 1
            raise errors.PathEscape("moved")

    monkeypatch.setattr(jail, "_visit", moving)
    tree = jail.LocalTree(str(tmp_path))
    if moves < jail.SCAN_ATTEMPTS:
        assert tree.usage() == (5, 2)
    else:
        with pytest.raises(errors.PathEscape):
            tree.usage()


def test_writes_go_on_while_folders_keep_moving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = build(tmp_path)

    def moving(self: jail.LocalTree, parts: Any = ()) -> tuple[int, int]:
        raise errors.PathEscape("moved")

    async def scenario() -> None:
        await files.write(ALICE, "/known", [b"x"])  # leaves a count to fall back on
        with monkeypatch.context() as patched:
            patched.setattr(jail.LocalTree, "usage", moving)
            files.workspace.usage.invalidate("alice")
            await files.write(ALICE, "/during", [b"x"])
            files.workspace.usage.forget_project("demo")
            files.workspace.usage.invalidate("alice")
            with pytest.raises(errors.Conflict, match="try again"):
                await files.write(ALICE, "/unknown", [b"x"])

    asyncio.run(scenario())


def test_changes_made_here_are_counted_without_scanning_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = build(tmp_path)
    scans: list[str] = []
    usage = jail.LocalTree.usage

    def counted(self: jail.LocalTree, parts: Any = ()) -> tuple[int, int]:
        scans.append(self.root)
        return usage(self, parts)

    def cached() -> tuple[int, int]:
        entry = files.workspace.usage._usage["alice"]["demo"]
        return entry[1], entry[2]

    def real() -> tuple[int, int]:
        return usage(files.workspace.view("demo", "alice").own)  # type: ignore[arg-type]

    async def scenario() -> None:
        await files.write(ALICE, "/first", [b"abc"])
        monkeypatch.setattr(jail.LocalTree, "usage", counted)
        await files.mkdir(ALICE, "/a/b/c", parents=True)
        assert cached() == real()
        await files.write(ALICE, "/x/y/z", [b"12"])
        assert cached() == real()
        await files.write(ALICE, "/x/y/z", [b"1234"])
        await files.delete(ALICE, "/first")
        assert cached() == real()
        assert len(scans) == 0
        await files.delete(ALICE, "/a")  # how much a folder held is not known
        await files.write(ALICE, "/again", [b""])
        assert len(scans) == 1 and cached() == real()

    asyncio.run(scenario())


@pytest.mark.parametrize("text", ["", "\n", "a", "a\n", "a\n\nb", "\r\n x\r\n", "a b"])
def test_lines_are_split_like_split(text: str) -> None:
    assert list(search_module._lines(text)) == text.split("\n")


def test_shared_skills_skip_files_and_unfinished_uploads(tmp_path: Path) -> None:
    catalog = build(tmp_path).workspace.view("demo", "alice").catalog
    root = project_dir(tmp_path) / "shared_skills"
    (root / "notes.txt").write_text("not a skill")
    shutil.copytree(root / "pdf-tools", root / ".fs-tmp-upload")
    catalog.invalidate()
    assert catalog.shared_skills(fresh=True) == {"pdf-tools"}


def test_a_result_overtaken_by_a_change_is_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = build(tmp_path).workspace.view("demo", "alice").catalog
    check = skills_module.check_skill

    def changed_meanwhile(*args: Any) -> str | None:
        catalog.invalidate()
        return check(*args)

    catalog.invalidate()
    catalog._known = frozenset({"earlier"})
    monkeypatch.setattr(skills_module, "check_skill", changed_meanwhile)
    assert catalog.shared_skills(fresh=True) == {"pdf-tools"}
    assert catalog._known == {"earlier"} and not catalog._checked


# -- the limits at their edge ----------------------------------------------------


def test_nothing_is_written_once_the_quota_is_used_up(tmp_path: Path) -> None:
    files = build(tmp_path, storage=4)

    async def scenario() -> None:
        await files.write(ALICE, "/full", [b"1234"])
        for content in (b"x", b""):
            with pytest.raises(errors.QuotaExceeded, match="used up"):
                await files.write(ALICE, "/more", [content])
        await files.write(ALICE, "/full", [b"abcd"])  # replacing frees its own size
        assert (own(tmp_path) / "full").read_bytes() == b"abcd"

    asyncio.run(scenario())


@pytest.mark.parametrize("target", ["/link/a/b", "/plain/a/b"])
def test_counting_new_folders_stops_at_what_is_in_the_way(tmp_path: Path, target: str) -> None:
    files = build(tmp_path)

    async def scenario() -> None:
        await files.write(ALICE, "/plain", [b"x"])
        (own(tmp_path) / "link").symlink_to(tmp_path)
        for call in (files.write(ALICE, target, [b""]), files.mkdir(ALICE, target, parents=True)):
            with pytest.raises((errors.PathEscape, errors.NotDirectory)):
                await call
        assert not (tmp_path / "a").exists()

    asyncio.run(scenario())


def test_moving_onto_something_is_refused(tmp_path: Path) -> None:
    (tmp_path / "from").write_text("new")
    (tmp_path / "to").write_text("old")
    tree = jail.LocalTree(str(tmp_path))
    with pytest.raises(errors.AlreadyExists):
        tree.move(("from",), ("to",))
    assert (tmp_path / "to").read_text() == "old"
    tree.move(("from",), ("elsewhere",))
    assert (tmp_path / "elsewhere").read_text() == "new"


# -- uploads ---------------------------------------------------------------------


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


# -- the host --------------------------------------------------------------------


def test_private_keys_of_the_host_are_not_mounted() -> None:
    argv = build_argv(MOUNTS, Profile(), "true", "/", system=[])
    mounted = {source for source, _ in pairs(argv, "--ro-bind-try")}
    assert {"/etc/ssl/certs", "/etc/ssl/openssl.cnf", "/etc/pki/tls/certs"} <= mounted
    assert {"/etc/pki/ca-trust", "/etc/ca-certificates"} <= mounted
    assert not mounted & {"/etc/ssl", "/etc/pki", "/etc/pki/tls", "/etc/ssl/private"}
    assert not any(path.endswith("/private") for path in mounted)


def sandbox_with_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolver: bool
) -> runtime.BwrapSandbox:
    monkeypatch.setattr(runtime, "build_filter", lambda machine: b"filter")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    state = runtime._state_directory()
    profile = Profile()
    if resolver:
        profile = replace(profile, resolv_conf=str(runtime._write_resolver(state)))
    return runtime.BwrapSandbox(profile, limits.Rlimits(1024), [], state, {})


@pytest.mark.parametrize("resolver", [False, True])
@pytest.mark.parametrize("lost", ["seccomp.bpf", "resolv.conf", "everything", "owner"])
def test_cleaned_up_state_files_are_made_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolver: bool, lost: str
) -> None:
    sandbox = sandbox_with_state(tmp_path, monkeypatch, resolver)
    first = sandbox._filter.parent
    sandbox._ensure_state()
    assert sandbox._filter.parent == first  # nothing missing, nothing changed
    if lost == "everything":
        shutil.rmtree(first)
    elif lost == "owner":
        uid = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: uid + 1)
    else:
        (first / lost).unlink(missing_ok=True)
    sandbox._ensure_state()
    changed = lost != "resolv.conf" or resolver
    assert (sandbox._filter.parent != first) is changed
    assert sandbox._filter.read_bytes() == b"filter"
    if resolver:
        assert Path(str(sandbox.profile.resolv_conf)).parent == sandbox._filter.parent
        assert "nameserver" in Path(str(sandbox.profile.resolv_conf)).read_text()
    assert len(list(tmp_path.glob("fast-sandbox-*"))) == 1  # the old one is removed
    sandbox.close()
    assert not list(tmp_path.glob("fast-sandbox-*"))


def test_state_is_removed_with_the_sandbox_and_checked_before_a_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = sandbox_with_state(tmp_path, monkeypatch, False)
    shutil.rmtree(sandbox._filter.parent)
    seen: list[bool] = []

    def run(argv: list[str], **kwargs: Any) -> Completed:
        filters = [Path(arg) for arg in argv if arg.endswith("seccomp.bpf")]
        seen.append(len(filters) == 1 and filters[0].is_file())
        return Completed(0, b"", b"", False, False)

    monkeypatch.setattr(runtime, "run", run)
    asyncio.run(sandbox.run(MOUNTS, "true", "/", 5))
    assert seen == [True]
    del sandbox, run
    import gc

    gc.collect()
    assert not list(tmp_path.glob("fast-sandbox-*"))


# -- shared helpers for server tests ------------------------------------------------


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    auth: dict[str, object] = {"admins": ["root"]}
    yield from serve(make_config(tmp_path, free_port(), auth=auth), tmp_path)


def gateway(username: str) -> dict[str, str]:
    claims = {"preferred_username": username, "exp": int(time.time()) + 300}
    return {"X-Auth": jwt.encode(claims, PROXY_KEY, algorithm="RS256")}


def sign_in(server: Server, username: str) -> tuple[httpx.Client, dict[str, str]]:
    client = httpx.Client(base_url=server.url)
    me = client.get("/api/v1/me", headers=gateway(username))
    assert me.status_code == 200, me.text
    return client, {"Origin": server.url, "X-CSRF-Token": me.json()["csrf_token"]}


# -- sessions behind a gateway ------------------------------------------------------


def test_the_gateway_identity_takes_over_from_an_older_session(server: Server) -> None:
    client, _ = sign_in(server, "alice")
    old = client.cookies["fs_session"]

    def who(headers: dict[str, str]) -> str:
        return str(client.get("/api/v1/me", headers=headers).json()["username"])

    assert who(gateway("alice")) == "alice" and client.cookies["fs_session"] == old
    assert who({}) == "alice"  # no header: the session stands
    assert who({"X-Auth": "nonsense"}) == "alice"
    assert client.cookies["fs_session"] == old
    assert who(gateway("bob")) == "bob"
    assert client.cookies["fs_session"] != old and who({}) == "bob"
    stale = httpx.get(f"{server.url}/api/v1/me", cookies={"fs_session": old})
    assert stale.status_code == 401


def test_without_a_session_a_bad_gateway_header_signs_nobody_in(server: Server) -> None:
    for headers in ({}, {"X-Auth": "nonsense"}):
        answer = httpx.get(f"{server.url}/api/v1/me", headers=headers)
        assert answer.status_code == 401 and "set-cookie" not in answer.headers
