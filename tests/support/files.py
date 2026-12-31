"""A file service on a temporary directory."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from dataclasses import replace
from pathlib import Path
from typing import Any

from fast_sandbox.adapters.filesystem.jail import LocalTree
from fast_sandbox.core.identity import ALL_SCOPES, Principal
from fast_sandbox.ports.storage import Project
from fast_sandbox.services.files import FileService
from fast_sandbox.services.gate import ProjectGate
from fast_sandbox.services.search import SearchService
from fast_sandbox.services.tenancy import Layout
from fast_sandbox.services.usage import Usage
from fast_sandbox.services.workspace import Workspace
from tests.conftest import make_config, project_dir

ALICE = Principal("alice", "alice", ALL_SCOPES, "ui", project="demo")


def run[T](work: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(work)


def build(base: Path, storage: int = 10_000_000, home: int = 10_000_000) -> FileService:
    config = make_config(base)
    layout = Layout(
        LocalTree(str(config.tenancy.workspace_root)),
        LocalTree(str(config.tenancy.tenant_home_root)),
        LocalTree,
        ("home", "svc"),
    )

    class Projects:
        """Just enough of the repository for the gate: every project is open."""

        async def get(self, name: str) -> Project:
            return Project(name, True, "owner", 0)

        async def role(self, name: str, username: str) -> str | None:
            return "member"

    usage = Usage(storage_max_bytes=storage, home_max_bytes=home, max_files=200_000)
    workspace = Workspace(layout, ProjectGate(Projects()), usage)  # type: ignore[arg-type]
    return FileService(
        workspace,
        read_max_bytes=100_000,
        write_max_bytes=100_000,
    )


_SEARCHES: dict[FileService, SearchService] = {}


def search_of(files: FileService) -> SearchService:
    """The search service on the same files: one per file service, as in the application."""
    if files not in _SEARCHES:
        _SEARCHES[files] = SearchService(files.workspace, read_max_bytes=files.read_max_bytes)
    return _SEARCHES[files]


BOB = replace(ALICE, tenant="bob", username="bob")


def own(base: Path, tenant: str = "alice") -> Path:
    return project_dir(base) / "tenants" / tenant
