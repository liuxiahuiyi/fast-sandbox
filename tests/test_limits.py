"""Quotas and the other limits on sizes and numbers, and how use is counted."""

from __future__ import annotations

import asyncio
import io
import tracemalloc
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from fast_sandbox.adapters.filesystem import jail
from fast_sandbox.app import create_application
from fast_sandbox.core import errors
from fast_sandbox.services import files as files_module
from fast_sandbox.services import search as search_module
from tests.conftest import (
    Server,
    make_config,
)
from tests.support.files import ALICE, build, own, search_of
from tests.support.projects import User


@pytest.fixture
def server(root_server: Server) -> Server:
    return root_server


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


def test_usage_survives_being_dropped_by_another_thread(tmp_path: Path) -> None:
    files = build(tmp_path)

    class Chunks(io.BytesIO):
        def __iter__(self) -> Iterator[bytes]:
            yield b"x"
            files.workspace.usage.invalidate("alice")

    asyncio.run(files.write(ALICE, "/f", Chunks()))
    assert "alice" not in files.workspace.usage._usage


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


@pytest.mark.parametrize(("room", "levels", "fits"), [(3, 3, True), (3, 4, False), (1, 100, False)])
def test_all_folders_made_at_once_count(tmp_path: Path, room: int, levels: int, fits: bool) -> None:
    files = build(tmp_path)

    async def scenario() -> None:
        await files.write(ALICE, "/seed", [b"x"])
        _, before = files.workspace.view("demo", "alice").own.usage()
        files.workspace.usage.max_files = before + room
        files.workspace.usage.invalidate("alice")
        path = "/" + "/".join(f"d{i}" for i in range(levels))
        if fits:
            await files.mkdir(ALICE, path, parents=True)
        else:
            with pytest.raises(errors.QuotaExceeded):
                await files.mkdir(ALICE, path, parents=True)
        _, after = files.workspace.view("demo", "alice").own.usage()
        assert after == before + (levels if fits else 0)

    asyncio.run(scenario())


@pytest.mark.parametrize("path", ["/big.log", "/"])
def test_a_file_too_large_to_search_is_not_silently_skipped(tmp_path: Path, path: str) -> None:
    files = build(tmp_path)
    files.read_max_bytes = 100

    async def scenario() -> None:
        await files.write(ALICE, "/small", [b"NEEDLE"])
        await files.write(ALICE, "/big.log", [b"x" * 100 + b"NEEDLE"])
        search = search_of(files)
        if path == "/big.log":
            with pytest.raises(errors.TooLarge, match="use execute"):
                await search.grep(ALICE, "NEEDLE", path)
        else:
            result = await search.grep(ALICE, "NEEDLE", path)
            assert result.truncated and "/small" in [m.path for m in result.matches]
            narrowed = await search.grep(ALICE, "NEEDLE", path, glob="small")
            assert not narrowed.truncated  # nothing selected was left out

    asyncio.run(scenario())


def test_a_file_of_exactly_the_limit_is_searched(tmp_path: Path) -> None:
    files = build(tmp_path)
    files.read_max_bytes = 6

    async def scenario() -> None:
        await files.write(ALICE, "/f", [b"NEEDLE"])
        result = await search_of(files).grep(ALICE, "NEEDLE", "/f")
        assert len(result.matches) == 1 and not result.truncated

    asyncio.run(scenario())
