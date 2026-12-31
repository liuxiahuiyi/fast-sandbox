"""Replacing and deleting folders without losing or leaving anything."""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from fast_sandbox.adapters.filesystem import jail
from fast_sandbox.app import create_application
from fast_sandbox.core import errors
from fast_sandbox.core.paths import ASIDE_PREFIX, TEMP_PREFIX
from fast_sandbox.services import replace as swapping
from fast_sandbox.services.maintenance import remove_stale_uploads
from tests.conftest import data_roots, make_config
from tests.support.files import ALICE, build, own
from tests.support.tree import pack


def temporary(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if p.name.startswith(TEMP_PREFIX))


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
