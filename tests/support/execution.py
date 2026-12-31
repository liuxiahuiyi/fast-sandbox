"""The execution service with a sandbox that only records."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fast_sandbox.adapters.storage.sql import SqlPlaceholders, create_database, create_tables
from fast_sandbox.core import errors
from fast_sandbox.ports.sandbox import ExecResult, Mounts
from fast_sandbox.services.execution import ExecutionService
from tests.support.files import build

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
