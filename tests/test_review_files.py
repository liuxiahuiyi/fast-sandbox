"""Files: what broke the file tools, exhausted memory or left things behind."""

from __future__ import annotations

import asyncio
import io
import os
import zipfile
from pathlib import Path

import pytest

from fast_sandbox.app import create_application
from fast_sandbox.core import errors
from fast_sandbox.services.archive import read_zip
from fast_sandbox.services.tree import TreeService
from tests.conftest import make_config, project_dir
from tests.support.execution import Harness
from tests.support.files import ALICE, build, own

# -- archives -------------------------------------------------------------------


def zipped(method: int, content: bytes = b"data" * 100) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", method) as archive:
        archive.writestr("d/a", content)
    return buffer.getvalue()


@pytest.mark.parametrize("method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_archives_inflated_in_bounded_memory_are_read(method: int) -> None:
    result = read_zip(io.BytesIO(zipped(method)), 1000)
    assert result.size == 400
    result.close()


@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
@pytest.mark.parametrize("corrupt", [False, True])
def test_other_compressions_are_refused_before_inflating(
    monkeypatch: pytest.MonkeyPatch, method: int, corrupt: bool
) -> None:
    data = bytearray(zipped(method))
    if corrupt:
        data[40:48] = b"\xff" * 8
    monkeypatch.setattr(zipfile.ZipFile, "open", lambda *a, **k: pytest.fail("inflated"))
    with pytest.raises(errors.InvalidArgument, match="deflate"):
        read_zip(io.BytesIO(bytes(data)), 1000)


# -- permissions a command took away --------------------------------------------


@pytest.mark.parametrize("mode", [0o000, 0o500, 0o100])
@pytest.mark.parametrize("which", ["tmp", "root", "home"])
def test_a_chmod_on_what_the_service_relies_on_is_undone(
    tmp_path: Path, which: str, mode: int
) -> None:
    files = build(tmp_path)

    async def scenario() -> None:
        await files.write(ALICE, "/a.txt", [b"hi"])
        target = {
            "tmp": own(tmp_path) / "tmp",
            "root": own(tmp_path),
            "home": tmp_path / "home" / "tenants" / "alice",
        }[which]
        target.chmod(mode)  # what "chmod" inside execute does
        assert (await files.read(ALICE, "/a.txt")).text == "hi"
        await files.write(ALICE, "/tmp/b", [b"x"])
        await files.write(ALICE, "/home/svc/c", [b"x"])
        assert target.stat().st_mode & 0o700 == 0o700

    asyncio.run(scenario())


# -- quotas ----------------------------------------------------------------------


def folder() -> io.BytesIO:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("f/x", "1")
    buffer.seek(0)
    return buffer


@pytest.mark.parametrize(("room", "fits"), [(5, True), (4, False)])
def test_an_uploaded_folder_counts_the_parents_made_for_it(
    tmp_path: Path, room: int, fits: bool
) -> None:
    files = build(tmp_path)
    tree = TreeService(files.workspace, max_bytes=10**6, shared_max_bytes=10**6)

    async def scenario() -> None:
        await files.write(ALICE, "/seed", [b"x"])
        usage = files.workspace.usage
        _, before = files.workspace.view("demo", "alice").own.usage()
        usage.max_files = before + room  # three parents, the folder and its file
        usage.invalidate("alice")
        if fits:
            await tree.upload(ALICE, "personal", "/a/b/c", folder())
        else:
            with pytest.raises(errors.QuotaExceeded):
                await tree.upload(ALICE, "personal", "/a/b/c", folder())
        assert (own(tmp_path) / "a").exists() == fits

    asyncio.run(scenario())


# -- content shared content covers ------------------------------------------------


def test_an_unreadable_shadowed_folder_is_listed_and_removed(tmp_path: Path) -> None:
    h = Harness(tmp_path)

    async def scenario() -> None:
        locked = h.home / ".mytool" / "locked"
        h.files.workspace.view("demo", "alice")
        locked.mkdir(parents=True)
        (locked / "secret").write_text("x")
        locked.chmod(0)
        (h.home / ".npmrc").write_text("mine")
        found = {item.path: item.size for item in await h.service.shadowed(ALICE)}
        assert found["/home/svc/.mytool"] == 0 and found["/home/svc/.npmrc"] == 4
        await h.service.delete_shadowed(ALICE, "/home/svc/.mytool")
        assert not (h.home / ".mytool").exists()
        await h.files.write(ALICE, "/home/svc/after", [b"x"])
        await h.engine.dispose()

    asyncio.run(scenario())


def test_an_unreadable_placeholder_is_not_taken_for_empty(tmp_path: Path) -> None:
    h = Harness(tmp_path)

    async def scenario() -> None:
        await h.service.execute(ALICE, "true")
        (h.home / ".mytool").chmod(0)
        try:
            assert "/home/svc/.mytool" in [i.path for i in await h.service.shadowed(ALICE)]
        finally:
            (h.home / ".mytool").chmod(0o700)
        await h.engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("name", [".npmrc", ".mytool"])
def test_shared_content_changing_kind_leaves_no_copy_behind(tmp_path: Path, name: str) -> None:
    h = Harness(tmp_path)
    shared = tmp_path / "home" / "shared_home" / name

    def replace() -> None:
        if shared.is_dir():
            for child in shared.iterdir():
                child.unlink()
            shared.rmdir()
            shared.write_text("file now")
        else:
            shared.unlink()
            shared.mkdir()

    async def scenario() -> None:
        await h.service.execute(ALICE, "true")
        was_dir = shared.is_dir()
        replace()
        await h.service.execute(ALICE, "true")
        assert (h.home / name).is_dir() != was_dir
        assert sorted(p.name for p in h.home.iterdir()) == [".mytool", ".npmrc"]
        await h.engine.dispose()

    asyncio.run(scenario())


def test_the_tenants_own_content_of_another_kind_is_still_kept(tmp_path: Path) -> None:
    h = Harness(tmp_path)

    async def scenario() -> None:
        await h.service.execute(ALICE, "true")
        (h.home / ".npmrc").write_text("mine")  # no longer an empty mount point
        shared = tmp_path / "home" / "shared_home" / ".npmrc"
        shared.unlink()
        shared.mkdir()
        await h.service.execute(ALICE, "true")
        (kept,) = h.home.glob(".npmrc.moved-*")
        assert kept.read_text() == "mine"
        await h.engine.dispose()

    asyncio.run(scenario())


# -- leftovers of a killed server -------------------------------------------------


def test_leftovers_are_only_removed_when_no_one_else_uses_the_data(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    leftover = project_dir(tmp_path) / "shared" / ".fs-tmp-upload"

    async def scenario() -> None:
        first = create_application(config)
        assert first.claim is not None
        leftover.write_text("being written by the first")
        second = create_application(config)  # as "check-env" next to a running server
        assert second.claim is None and leftover.exists()
        await second.close()
        await first.close()
        await first.close()  # closing twice is harmless
        third = create_application(config)
        assert third.claim is not None and not leftover.exists()
        await third.close()

    asyncio.run(scenario())


def test_the_lock_file_is_private(tmp_path: Path) -> None:
    async def scenario() -> None:
        application = create_application(make_config(tmp_path))
        mode = os.stat(tmp_path / "home" / ".lock").st_mode
        assert mode & 0o077 == 0
        await application.close()

    asyncio.run(scenario())
