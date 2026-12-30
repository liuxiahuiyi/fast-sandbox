"""The execute service against a fake sandbox: mounts, placeholders, limits and concurrency."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest

from fast_sandbox.adapters.storage.sql import SqlPlaceholders, create_database, create_tables
from fast_sandbox.core import errors
from fast_sandbox.core.identity import SCOPE_READ, Principal
from fast_sandbox.ports.sandbox import ExecResult, Mounts
from fast_sandbox.ports.storage import Placeholder
from fast_sandbox.services import execution
from fast_sandbox.services.execution import ExecutionService
from tests.test_files import ALICE, build

OK = ExecResult(0, "", "", False, False, 1)


class FakeSandbox:
    def __init__(self) -> None:
        self.calls: list[tuple[Mounts, str, str, int]] = []
        self.release: asyncio.Event | None = None
        self.fail = False

    async def run(self, mounts: Mounts, command: str, cwd: str, timeout: int) -> ExecResult:
        self.calls.append((mounts, command, cwd, timeout))
        if self.release:
            await self.release.wait()
        if self.fail:
            raise errors.ExecFailed("boom")
        return OK


class Harness:
    def __init__(self, base: Path, **limits: int) -> None:
        self.base = base
        self.files = build(base)
        create_tables(base / "db.sqlite")
        self.engine = create_database(base / "db.sqlite")
        self.placeholders = SqlPlaceholders(self.engine)
        self.sandbox = FakeSandbox()
        options = {"default_timeout": 60, "max_concurrency": 4, "max_per_tenant": 2, **limits}
        self.service = ExecutionService(
            self.files.workspace, self.sandbox, self.placeholders, **options
        )
        self.root = base / "workspace" / "demo" / "tenants" / "alice"
        self.home = base / "home" / "tenants" / "alice"

    async def recorded(self) -> set[str]:
        """Placeholders of the project and of HOME."""
        project = await self.placeholders.list_for("alice", "demo")
        home = await self.placeholders.list_for("alice", "")
        return {p.path for p in project} | {f"~{p.path}" for p in home}


def test_mounts_and_placeholders(tmp_path: Path) -> None:
    async def scenario() -> None:
        h = Harness(tmp_path)
        await h.service.execute(ALICE, "true")
        mounts = h.sandbox.calls[0][0]
        assert mounts.tenant_root == str(h.root) and mounts.home == "/home/svc"
        assert [name for _, name in mounts.skills] == ["pdf-tools"]
        assert [name for _, name in mounts.home_entries] == [".mytool", ".npmrc"]
        assert (h.root / "skills" / "pdf-tools").is_dir()
        assert mounts.home_root == str(h.home) and str(mounts.shared_root).endswith("/demo/shared")
        assert (h.home / ".mytool").is_dir()
        assert (h.home / ".npmrc").is_file()
        assert await h.recorded() == {"/skills/pdf-tools", "~/.mytool", "~/.npmrc"}
        await h.engine.dispose()

    asyncio.run(scenario())


def test_removed_shared_content_is_cleaned_up_only_when_empty(tmp_path: Path) -> None:
    async def scenario() -> None:
        h = Harness(tmp_path)
        await h.service.execute(ALICE, "true")
        home = h.home
        shutil.rmtree(tmp_path / "workspace" / "demo" / "shared_skills" / "pdf-tools")
        shutil.rmtree(tmp_path / "home" / "shared_home" / ".mytool")
        (tmp_path / "home" / "shared_home" / ".npmrc").unlink()
        (home / ".npmrc").write_text("tenant data")  # no longer an empty placeholder
        await h.service.execute(ALICE, "true")
        assert not (h.root / "skills" / "pdf-tools").exists()
        assert not (home / ".mytool").exists()
        assert (home / ".npmrc").read_text() == "tenant data"
        assert await h.recorded() == set()
        await h.engine.dispose()

    asyncio.run(scenario())


def test_existing_tenant_directories_are_never_recorded(tmp_path: Path) -> None:
    async def scenario() -> None:
        h = Harness(tmp_path)
        h.files.workspace.view("demo", "alice")
        (h.home / ".mytool").mkdir()
        await h.service.execute(ALICE, "true")
        assert "~/.mytool" not in await h.recorded()
        shutil.rmtree(tmp_path / "home" / "shared_home" / ".mytool")
        await h.service.execute(ALICE, "true")
        assert (h.home / ".mytool").is_dir()
        await h.engine.dispose()

    asyncio.run(scenario())


def test_tenant_entry_of_the_wrong_type_is_moved_aside(tmp_path: Path) -> None:
    async def scenario() -> None:
        h = Harness(tmp_path)
        h.files.workspace.view("demo", "alice")
        home = h.home
        (home / ".mytool").write_text("a file where a directory is shared")
        (home / ".npmrc").symlink_to(tmp_path / "elsewhere")
        await h.service.execute(ALICE, "true")
        assert (home / ".mytool").is_dir() and not (home / ".npmrc").is_symlink()
        assert any(p.name.startswith(".mytool.moved-") for p in home.iterdir())
        assert not (tmp_path / "elsewhere").exists()
        await h.engine.dispose()

    asyncio.run(scenario())


def test_placeholders_survive_while_a_sandbox_is_running(tmp_path: Path) -> None:
    async def scenario() -> None:
        h = Harness(tmp_path)
        h.files.workspace.view("demo", "alice")
        await h.placeholders.add("alice", "demo", Placeholder("/skills/gone", "dir"))
        (h.root / "skills" / "gone").mkdir()
        h.sandbox.release = asyncio.Event()
        h.service._running["alice", "demo"] = 1  # another command of this tenant is running
        task = asyncio.create_task(h.service.execute(ALICE, "true"))
        await asyncio.sleep(0.2)
        assert (h.root / "skills" / "gone").is_dir()
        h.sandbox.release.set()
        await task
        await h.engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("command", "timeout", "cwd", "error"),
    [
        ("", None, "/", errors.InvalidArgument),
        ("   \n", None, "/", errors.InvalidArgument),
        ("a\0b", None, "/", errors.InvalidArgument),
        ("x" * 100_001, None, "/", errors.InvalidArgument),
        ("true", 0, "/", errors.InvalidArgument),
        ("true", 601, "/", errors.InvalidArgument),
        ("true", None, "/../x", errors.PathEscape),
    ],
)
def test_invalid_requests(
    tmp_path: Path, command: str, timeout: int | None, cwd: str, error: type[Exception]
) -> None:
    async def scenario() -> None:
        h = Harness(tmp_path)
        with pytest.raises(error):
            await h.service.execute(ALICE, command, timeout, cwd)
        assert h.sandbox.calls == []
        await h.engine.dispose()

    asyncio.run(scenario())


def test_timeout_bounds_and_cwd_quoting(tmp_path: Path) -> None:
    async def scenario() -> None:
        h = Harness(tmp_path)
        await h.service.execute(ALICE, "x" * 100_000, 1)
        await h.service.execute(ALICE, "true", 600, "/a b/'; rm -rf /;'")
        await h.service.execute(ALICE, "true")
        assert [c[3] for c in h.sandbox.calls] == [1, 600, 60]
        first_line = h.sandbox.calls[1][1].split("\n")[0]
        assert first_line == """cd -- '/a b/'"'"'; rm -rf /;'"'"'' || exit 1"""
        await h.engine.dispose()

    asyncio.run(scenario())


def test_execute_needs_its_scope(tmp_path: Path) -> None:
    async def scenario() -> None:
        h = Harness(tmp_path)
        reader = Principal("alice", "alice", frozenset({SCOPE_READ}), "pat", project="demo")
        with pytest.raises(errors.PermissionDenied):
            await h.service.execute(reader, "true")
        await h.engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("limits", [{"max_per_tenant": 1}, {"max_concurrency": 1}])
def test_concurrency_limit_and_slot_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limits: dict[str, int]
) -> None:
    monkeypatch.setattr(execution, "QUEUE_SECONDS", 0.1)

    async def scenario() -> None:
        h = Harness(tmp_path, **limits)
        h.sandbox.release = asyncio.Event()
        first = asyncio.create_task(h.service.execute(ALICE, "true"))
        while not h.sandbox.calls:
            await asyncio.sleep(0.01)
        with pytest.raises(errors.QuotaExceeded):
            await h.service.execute(ALICE, "true")
        h.sandbox.release.set()
        await first
        h.sandbox.fail = True
        for _ in range(3):  # a failing command gives its slot back
            with pytest.raises(errors.ExecFailed):
                await h.service.execute(ALICE, "true")
        assert h.service._running["alice", "demo"] == 0
        await h.engine.dispose()

    asyncio.run(scenario())
