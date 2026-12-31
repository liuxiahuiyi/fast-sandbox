"""The file system adapter when things change under it, and special files."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
import socket
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from fast_sandbox.adapters.filesystem import jail
from fast_sandbox.app import create_application
from fast_sandbox.core import errors
from tests.conftest import Server, free_port, make_config, serve
from tests.support.files import ALICE, build, own


def test_moving_onto_something_is_refused(tmp_path: Path) -> None:
    (tmp_path / "from").write_text("new")
    (tmp_path / "to").write_text("old")
    tree = jail.LocalTree(str(tmp_path))
    with pytest.raises(errors.AlreadyExists):
        tree.move(("from",), ("to",))
    assert (tmp_path / "to").read_text() == "old"
    tree.move(("from",), ("elsewhere",))
    assert (tmp_path / "elsewhere").read_text() == "new"


def call(arguments: dict[str, Any], tool: str = "ls") -> bytes:
    params = {"name": tool, "arguments": arguments}
    return json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    ).encode()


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


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (errno.ENOENT, errors.NotFound),
        (errno.ENOTDIR, errors.NotFound),
        (errno.ELOOP, errors.NotFound),
        (errno.EMFILE, OSError),
    ],
)
def test_a_folder_replaced_while_it_is_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, expected: type[Exception]
) -> None:
    """The open fails, and a folder is there again when it is looked at."""
    (tmp_path / "d").mkdir()
    open_ = os.open

    def raced(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if path == "d":
            raise OSError(code, "replaced just now")
        return open_(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", raced)
    with pytest.raises(expected):
        jail.LocalTree(str(tmp_path)).listdir(("d",))
