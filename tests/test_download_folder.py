"""Downloading a folder as a zip archive."""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import socket
import stat
import threading
import time
import zipfile
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from fast_sandbox.core import errors
from fast_sandbox.core.identity import SCOPE_READ, SCOPE_WRITE
from fast_sandbox.services import packing
from fast_sandbox.services.view import TenantView
from tests.conftest import Server, free_port, make_config, project_dir, serve
from tests.support.files import ALICE, build
from tests.support.projects import Held, User

BOB = replace(ALICE, tenant="bob", username="bob")
MB = 1024 * 1024


def own(base: Path, tenant: str = "alice") -> Path:
    return project_dir(base) / "tenants" / tenant


def service(base: Path, max_bytes: int = 10 * MB) -> Any:
    files = build(base)
    return files, packing.PackService(files.workspace, max_bytes=max_bytes)


def names(packed: packing.Packed) -> list[str]:
    with zipfile.ZipFile(packed.handle) as archive:
        found = sorted(archive.namelist())
    packed.close()
    return found


def read(packed: packing.Packed) -> dict[str, bytes]:
    with zipfile.ZipFile(packed.handle) as archive:
        assert archive.testzip() is None
        found = {n: archive.read(n) for n in archive.namelist() if not n.endswith("/")}
    packed.close()
    return found


def test_the_folder_is_the_top_of_the_archive(tmp_path: Path) -> None:
    files, packer = service(tmp_path)

    async def scenario() -> None:
        await files.write(ALICE, "/box/a.txt", [b"a" * 100_000])
        await files.write(ALICE, "/box/sub/中文 名.bin", [bytes(range(256))])
        await files.mkdir(ALICE, "/box/empty")
        script = own(tmp_path) / "box" / "run.sh"
        script.write_bytes(b"#!/bin/sh\n")
        script.chmod(0o700)
        packed = await packer.folder(ALICE, "/box")
        assert packed.name == "box" and packed.size > 0
        with zipfile.ZipFile(packed.handle) as archive:
            assert sorted(archive.namelist()) == [
                "box/", "box/a.txt", "box/empty/", "box/run.sh", "box/sub/", "box/sub/中文 名.bin",
            ]  # fmt: skip
            modes = {i.filename: i.external_attr >> 16 for i in archive.infolist()}
            assert modes["box/run.sh"] == stat.S_IFREG | 0o755
            assert modes["box/a.txt"] == stat.S_IFREG | 0o644
            assert archive.read("box/sub/中文 名.bin") == bytes(range(256))
            assert archive.getinfo("box/a.txt").compress_size < 1000  # compressed
        packed.close()

    asyncio.run(scenario())


def test_what_the_caller_sees_is_packed(tmp_path: Path) -> None:
    """The root holds the project's shared content, not the reserved system directories."""
    files, packer = service(tmp_path)

    async def scenario() -> None:
        await files.write(ALICE, "/mine", [b"x"])
        await files.write(BOB, "/his", [b"x"])
        found = names(await packer.folder(ALICE, "/"))
        assert "demo/mine" in found and "demo/shared/docs/guide.txt" in found
        assert "demo/skills/pdf-tools/SKILL.md" in found
        assert not any("his" in n for n in found)
        assert not any(n.split("/")[1] in ("usr", "etc", "proc") for n in found)
        assert names(await packer.folder(ALICE, "/shared/docs")) == ["docs/", "docs/guide.txt"]

    asyncio.run(scenario())


def test_links_special_files_and_temporary_files_are_left_out(tmp_path: Path) -> None:
    files, packer = service(tmp_path)

    async def scenario() -> None:
        await files.write(ALICE, "/box/kept", [b"x"])
        box = own(tmp_path) / "box"
        (box / "out").symlink_to("/etc/passwd")
        (box / "dir-link").symlink_to(tmp_path)
        (box / ".fs-tmp-upload").write_text("unfinished")
        os.mkfifo(box / "pipe")
        here = os.getcwd()
        with socket.socket(socket.AF_UNIX) as server:
            os.chdir(box)
            try:
                server.bind("sock")
            finally:
                os.chdir(here)
            assert names(await packer.folder(ALICE, "/box")) == ["box/", "box/kept"]

    asyncio.run(scenario())


@pytest.mark.parametrize(("size", "fits"), [(99, True), (100, True), (101, False)])
def test_the_size_of_the_files_is_limited(tmp_path: Path, size: int, fits: bool) -> None:
    files, packer = service(tmp_path, max_bytes=100)

    async def scenario() -> None:
        await files.write(ALICE, "/box/half", [b"x" * 50])
        await files.write(ALICE, "/box/rest", [b"x" * (size - 50)])
        if fits:
            assert len(read(await packer.folder(ALICE, "/box"))) == 2
        else:
            with pytest.raises(errors.TooLarge):
                await packer.folder(ALICE, "/box")
        assert not packer._unsent["alice"]

    asyncio.run(scenario())


@pytest.mark.parametrize(("count", "fits"), [(3, True), (4, False)])
def test_the_number_of_entries_is_limited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int, fits: bool
) -> None:
    monkeypatch.setattr(packing, "MAX_PACK_ENTRIES", 3)
    files, packer = service(tmp_path)

    async def scenario() -> None:
        for index in range(count):
            await files.write(ALICE, f"/box/f{index}", [b""])
        if fits:
            (await packer.folder(ALICE, "/box")).close()
        else:
            with pytest.raises(errors.TooLarge, match="at most 3"):
                await packer.folder(ALICE, "/box")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("path", "error"),
    [
        ("/missing", errors.NotFound),
        ("/file", errors.InvalidArgument),
        ("/usr", errors.NotFound),
        ("/..", errors.PathEscape),
    ],
)
def test_what_cannot_be_packed(tmp_path: Path, path: str, error: type[Exception]) -> None:
    files, packer = service(tmp_path)

    async def scenario() -> None:
        await files.write(ALICE, "/file", [b"x"])
        with pytest.raises(error):
            await packer.folder(ALICE, path)
        with pytest.raises(errors.PermissionDenied):
            await packer.folder(replace(ALICE, scopes=frozenset({SCOPE_WRITE})), "/")
        assert not packer._unsent["alice"]

    asyncio.run(scenario())


@pytest.mark.skipif(os.getuid() == 0, reason="root ignores file permissions")
@pytest.mark.parametrize("locked", ["sub", "sub/f"])
def test_an_incomplete_download_is_refused(tmp_path: Path, locked: str) -> None:
    files, packer = service(tmp_path)

    async def scenario() -> None:
        await files.write(ALICE, "/box/sub/f", [b"x"])
        target = own(tmp_path) / "box" / locked
        target.chmod(0)
        try:
            with pytest.raises(errors.ReadOnly):
                await packer.folder(ALICE, "/box")
        finally:
            target.chmod(0o700)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "error", [errors.NotFound, errors.PathEscape, errors.NotDirectory, errors.InvalidArgument]
)
@pytest.mark.parametrize("fails", [1, 99])
def test_a_file_that_cannot_be_opened_is_not_silently_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[Exception], fails: int
) -> None:
    files, packer = service(tmp_path)
    opened = TenantView.open_read
    attempts: list[int] = []

    def vanishing(view: TenantView, parts: Any) -> Any:
        if parts[-1] == "going":
            attempts.append(1)
            if len(attempts) <= fails:
                raise error
        return opened(view, parts)

    async def scenario() -> None:
        await files.write(ALICE, "/box/going", [b"x"])
        await files.write(ALICE, "/box/staying", [b"x"])
        monkeypatch.setattr(TenantView, "open_read", vanishing)
        if fails == 1:  # there on the second pass
            assert set(read(await packer.folder(ALICE, "/box"))) == {"box/going", "box/staying"}
        else:
            with pytest.raises(errors.Conflict, match="changing"):
                await packer.folder(ALICE, "/box")
            assert not packer._unsent["alice"]

    asyncio.run(scenario())


def test_dates_and_names_a_zip_cannot_hold(tmp_path: Path) -> None:
    files, packer = service(tmp_path)

    async def scenario() -> None:
        await files.write(ALICE, "/box/old", [b"x"])
        await files.write(ALICE, "/box/future", [b"x"])
        os.utime(own(tmp_path) / "box" / "old", (0, 0))
        os.utime(own(tmp_path) / "box" / "future", (10**10, 10**10))
        assert set(read(await packer.folder(ALICE, "/box"))) == {"box/old", "box/future"}

    asyncio.run(scenario())


def test_large_archives_go_to_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(packing, "MEMORY_BYTES", 1000)
    files, packer = service(tmp_path)
    content = os.urandom(50_000)

    async def scenario() -> None:
        await files.write(ALICE, "/box/random", [content])
        packed = await packer.folder(ALICE, "/box")
        assert packed.handle._rolled
        assert read(packed) == {"box/random": content}

    asyncio.run(scenario())


def test_one_tenant_keeps_few_unsent_archives(tmp_path: Path) -> None:
    files, packer = service(tmp_path)

    async def scenario() -> None:
        await files.write(ALICE, "/box/f", [b"x"])
        await files.write(BOB, "/box/f", [b"x"])
        first = await packer.folder(ALICE, "/box")
        second = await packer.folder(ALICE, "/box")
        with pytest.raises(errors.QuotaExceeded, match="earlier"):
            await packer.folder(ALICE, "/box")
        (await packer.folder(BOB, "/box")).close()  # others are not held back
        first.handle.close()  # as sending does
        first.close()
        first.close()  # counted once
        third = await packer.folder(ALICE, "/box")
        with pytest.raises(errors.QuotaExceeded):
            await packer.folder(ALICE, "/box")
        second.close()
        third.close()
        assert not packer._unsent["alice"]

    asyncio.run(scenario())


def test_few_folders_are_packed_at_once(tmp_path: Path) -> None:
    files, packer = service(tmp_path)

    async def scenario() -> None:
        await files.write(ALICE, "/box/f", [b"x"])
        for _ in range(packing.MAX_PACKING):
            await packer._packing.acquire()
        waiting = asyncio.create_task(packer.folder(ALICE, "/box"))
        await asyncio.sleep(0.1)
        assert not waiting.done()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert not packer._unsent["alice"] and not files.workspace.reading("alice").locked()
        packer._packing.release()
        (await packer.folder(ALICE, "/box")).close()

    asyncio.run(scenario())


# -- the folder changing while it is packed --------------------------------------------


def box(tmp_path: Path) -> tuple[Any, Any, Path]:
    files, packer = service(tmp_path)
    asyncio.run(files.write(ALICE, "/box/a", [b"a"]))
    asyncio.run(files.write(ALICE, "/box/sub/b", [b"b"]))
    return files, packer, own(tmp_path) / "box"


def meddle(monkeypatch: pytest.MonkeyPatch, packer: Any, change: Any, times: int) -> list[int]:
    """Run ``change`` before the first file of each of the first ``times`` passes."""
    add, fill = packer._add, packer._fill
    passes: list[int] = []
    pending = [False]

    def filling(*args: Any) -> None:
        passes.append(1)
        pending[0] = len(passes) <= times
        fill(*args)

    def adding(*args: Any) -> int:
        if pending[0]:
            pending[0] = False
            change()
        return int(add(*args))

    monkeypatch.setattr(packer, "_fill", filling)
    monkeypatch.setattr(packer, "_add", adding)
    return passes


def hide_and_return(monkeypatch: pytest.MonkeyPatch, packer: Any, folder: Path) -> list[int]:
    """The folder is gone while the first pass reads it, and back before it is checked."""
    away = folder.with_name("away")
    passes = meddle(monkeypatch, packer, lambda: folder.rename(away), 1)
    listed = packer._listed

    def back(*args: Any) -> Any:
        if away.exists():
            away.rename(folder)
        return listed(*args)

    monkeypatch.setattr(packer, "_listed", back)
    return passes


def test_files_that_vanish_for_a_moment_are_not_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, packer, folder = box(tmp_path)
    passes = hide_and_return(monkeypatch, packer, folder)
    packed = asyncio.run(packer.folder(ALICE, "/box"))
    assert read(packed) == {"box/a": b"a", "box/sub/b": b"b"} and len(passes) == 2


@pytest.mark.parametrize("kind", ["file", "folder"])
def test_what_is_added_meanwhile_does_not_fail_the_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A folder that a command is writing into can still be downloaded."""
    _, packer, folder = box(tmp_path)
    count = iter(range(100))

    def add_something() -> None:
        new = folder / f"zz{next(count)}"
        new.mkdir() if kind == "folder" else new.write_text("x")

    passes = meddle(monkeypatch, packer, add_something, 99)
    packed = asyncio.run(packer.folder(ALICE, "/box"))
    assert {"box/a", "box/sub/b"} <= set(read(packed)) and len(passes) == 1


def test_an_archive_is_not_trusted_without_a_listing_to_compare_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The folder was being replaced just when the first listing was made."""
    _, packer, _ = box(tmp_path)
    listed = packer._listed
    calls: list[int] = []

    def first_fails(*args: Any) -> Any:
        calls.append(1)
        return None if len(calls) == 1 else listed(*args)

    monkeypatch.setattr(packer, "_listed", first_fails)
    packed = asyncio.run(packer.folder(ALICE, "/box"))
    assert set(read(packed)) == {"box/a", "box/sub/b"} and len(calls) == 4


def test_a_subfolder_hidden_from_the_packing_is_noticed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing fails to open: the folder is simply not there when the walk lists it."""
    _, packer, folder = box(tmp_path)
    away = tmp_path / "away"
    fill = packer._fill
    passes: list[int] = []

    def hidden(*args: Any) -> None:
        passes.append(1)
        if len(passes) == 1:
            (folder / "sub").rename(away)
            fill(*args)
            away.rename(folder / "sub")
        else:
            fill(*args)

    monkeypatch.setattr(packer, "_fill", hidden)
    packed = asyncio.run(packer.folder(ALICE, "/box"))
    assert read(packed) == {"box/a": b"a", "box/sub/b": b"b"} and len(passes) == 2


def test_looking_for_what_was_left_out_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(packing, "MAX_PACK_ENTRIES", 3)
    files, packer = service(tmp_path)
    for index in range(20):
        asyncio.run(files.write(ALICE, f"/box/f{index:02}", [b""]))
    view = files.workspace.view("demo", "alice")
    assert len(packer._listed(view, ("box",))) == 4


@pytest.mark.parametrize("change", ["removed", "link"])
def test_what_is_gone_for_good_does_not_fail_the_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    _, packer, folder = box(tmp_path)

    def remove() -> None:
        (folder / "a").unlink()
        if change == "link":
            (folder / "a").symlink_to("/etc/passwd")

    passes = meddle(monkeypatch, packer, remove, 1)
    packed = asyncio.run(packer.folder(ALICE, "/box"))
    assert read(packed) == {"box/sub/b": b"b"} and len(passes) == 1


@pytest.mark.parametrize("what", ["gone", "a file", "a link"])
def test_a_folder_not_there_when_checked_is_packed_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    _, packer, folder = box(tmp_path)
    away = folder.with_name("away")
    listed = packer._listed
    results: list[Any] = []

    def checked(*args: Any) -> Any:
        second = len(results) == 1  # the listing made after the first pass
        if second:
            folder.rename(away)
            if what == "a file":
                folder.write_text("x")
            elif what == "a link":
                folder.symlink_to(away)
        result = listed(*args)
        if second:
            if what != "gone":
                folder.unlink()
            away.rename(folder)
        results.append(result)
        return result

    monkeypatch.setattr(packer, "_listed", checked)
    packed = asyncio.run(packer.folder(ALICE, "/box"))
    assert read(packed) == {"box/a": b"a", "box/sub/b": b"b"}
    assert results[1] is None and len(results) == 4


def test_no_download_is_incomplete_while_the_folder_is_replaced(tmp_path: Path) -> None:
    _, packer = service(tmp_path)
    shared = project_dir(tmp_path) / "shared"
    count = 100

    def make(folder: Path) -> None:
        folder.mkdir()
        for index in range(count):
            (folder / f"f{index}").write_text("x")

    make(shared / "lib")
    stop = threading.Event()

    def replacing() -> None:
        number = 0
        while not stop.is_set():
            number += 1
            staged, old = shared / f".fs-tmp-{number}", shared / f".fs-tmp-old{number}"
            make(staged)
            (shared / "lib").rename(old)
            staged.rename(shared / "lib")
            shutil.rmtree(old)
            time.sleep(0.02)

    async def scenario() -> None:
        for _ in range(60):
            try:
                packed = await packer.folder(ALICE, "/shared/lib")
            except errors.SandboxError:  # refused is fine, incomplete is not
                continue
            assert len(read(packed)) == count

    thread = threading.Thread(target=replacing)
    thread.start()
    try:
        asyncio.run(scenario())
    finally:
        stop.set()
        thread.join()


# -- over HTTP --------------------------------------------------------------------------


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    limits: dict[str, object] = {"upload_mb": 20}
    yield from serve(make_config(tmp_path, free_port(), limits=limits), tmp_path)


def test_download_returns_a_zip_for_a_folder(server: Server) -> None:
    alice = User(server, "alice")
    alice.put("demo", "/a.txt")
    alice.send("POST", "projects/demo/dirs", json={"path": "/报告 2026"})
    alice.put("demo", "/报告 2026/b.txt")
    answer = alice.get("projects/demo/download", path="/报告 2026")
    assert answer.status_code == 200, answer.text
    assert answer.headers["content-type"] == "application/zip"
    assert answer.headers["content-disposition"] == (
        "attachment; filename*=UTF-8''%E6%8A%A5%E5%91%8A%202026.zip"
    )
    assert int(answer.headers["content-length"]) == len(answer.content)
    with zipfile.ZipFile(io.BytesIO(answer.content)) as archive:
        assert archive.read("报告 2026/b.txt") == b"x"
    root = alice.get("projects/demo/download", path="/")
    assert "demo.zip" in root.headers["content-disposition"]
    single = alice.get("projects/demo/download", path="/a.txt")
    assert single.content == b"x" and "a.txt" in single.headers["content-disposition"]
    records = (server.base / "log" / "audit.jsonl").read_text()
    assert records.count('"download"') == 3


def test_download_errors_and_tokens(server: Server) -> None:
    alice = User(server, "alice")
    assert alice.get("projects/demo/download", path="/missing").status_code == 404
    assert alice.get("projects/nowhere/download", path="/").status_code == 404
    tokens = server.application.services.tokens
    for scope, status in ((SCOPE_READ, 200), (SCOPE_WRITE, 403)):
        secret, _ = asyncio.run(tokens.create("alice", "t", frozenset({scope})))
        answer = httpx.get(
            f"{server.url}/api/v1/projects/demo/download",
            params={"path": "/shared"},
            headers={"Authorization": f"Bearer {secret}"},
        )
        assert answer.status_code == status, answer.text


def test_an_archive_is_released_also_when_the_client_goes_away(server: Server) -> None:
    alice = User(server, "alice")
    packer = server.application.services.packing
    alice.names("demo")
    (own(server.base) / "big").mkdir()
    (own(server.base) / "big" / "random").write_bytes(os.urandom(12 * MB))
    for _ in range(3):  # more than may be unsent at once
        held = Held(alice, "GET", "projects/demo/download?path=/big", b"x", "text/plain")
        held.socket.recv(100)
        held.socket.close()
        deadline = time.monotonic() + 10
        while packer._unsent["alice"]:
            assert time.monotonic() < deadline, "the archive was not released"
            time.sleep(0.05)
