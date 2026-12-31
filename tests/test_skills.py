"""Checking skills and listing shared content."""

from __future__ import annotations

import asyncio
import os
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from fast_sandbox.adapters.filesystem import jail
from fast_sandbox.core import errors
from fast_sandbox.core.paths import MAX_DEPTH
from fast_sandbox.ports.files import Entry
from fast_sandbox.services import skills as skills_module
from fast_sandbox.services.view import TenantView
from tests.conftest import (
    SKILL,
    Server,
    free_port,
    make_config,
    project_dir,
    serve,
)
from tests.support.files import ALICE, build, own, search_of
from tests.support.server import sign_in
from tests.support.tree import pack, skill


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


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    auth: dict[str, object] = {"admins": ["root"]}
    yield from serve(make_config(tmp_path, free_port(), auth=auth), tmp_path)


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


@pytest.mark.parametrize("where", ["", "scripts"])
def test_a_file_name_that_is_not_utf8_does_not_break_the_listing(
    server: Server, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Only a command can create such a name, and only on Linux."""
    client, headers = sign_in(server, "alice")
    base = "/api/v1/projects/demo"
    made = client.post(f"{base}/dirs", json={"path": "/tmp/x"}, headers=headers)
    assert made.status_code == 201, made.text
    folder = project_dir(server.base) / "tenants" / "alice" / "skills" / "aa"
    (folder / "scripts").mkdir(parents=True)
    (folder / "SKILL.md").write_text(SKILL.format(name="aa"))
    listdir = jail.LocalTree.listdir

    def with_bad_name(tree: jail.LocalTree, parts: Any) -> Any:
        found = listdir(tree, parts)
        inside = ("skills", "aa", where) if where else ("skills", "aa")
        if parts == inside:
            found = [*found, Entry("bad\udcff", "other" if where else "file", 0, 0)]
        return found

    monkeypatch.setattr(jail.LocalTree, "listdir", with_bad_name)
    answer = client.get(f"{base}/list", params={"path": "/skills"})
    assert answer.status_code == 200, answer.text
    problems = {e["name"]: e["problem"] for e in answer.json()["entries"]}
    assert "bad\ufffd" in problems["aa"]
