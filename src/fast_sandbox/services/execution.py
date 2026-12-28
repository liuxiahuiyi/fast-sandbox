"""The execute tool: concurrency limits, mount preparation and placeholder cleanup."""

from __future__ import annotations

import asyncio
import contextlib
import shlex
from collections import defaultdict
from collections.abc import AsyncIterator

from fast_sandbox.core.access import SKILLS
from fast_sandbox.core.errors import InvalidArgument, QuotaExceeded, SandboxError
from fast_sandbox.core.identity import SCOPE_EXECUTE, Principal
from fast_sandbox.core.paths import join, split
from fast_sandbox.ports.files import FileTree, Parts
from fast_sandbox.ports.sandbox import ExecResult, Mounts, Sandbox
from fast_sandbox.ports.storage import Placeholder, PlaceholderRepository
from fast_sandbox.services.files import FileService
from fast_sandbox.services.skills import SharedEntry
from fast_sandbox.services.view import TenantView

MAX_TIMEOUT = 600
QUEUE_SECONDS = 10.0
MAX_COMMAND_BYTES = 100_000


class ExecutionService:
    def __init__(
        self,
        files: FileService,
        sandbox: Sandbox,
        placeholders: PlaceholderRepository,
        *,
        default_timeout: int,
        max_concurrency: int,
        max_per_tenant: int,
    ) -> None:
        self._files = files
        self._sandbox = sandbox
        self._placeholders = placeholders
        self.default_timeout = default_timeout
        self._global = asyncio.Semaphore(max_concurrency)
        self._per_tenant: defaultdict[str, asyncio.Semaphore] = defaultdict(
            lambda: asyncio.Semaphore(max_per_tenant)
        )
        self._prepare: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._running: defaultdict[str, int] = defaultdict(int)

    async def execute(
        self, who: Principal, command: str, timeout: int | None = None, cwd: str = "/"
    ) -> ExecResult:
        who.require(SCOPE_EXECUTE)
        if not command.strip() or "\0" in command:
            raise InvalidArgument("command must not be empty")
        if len(command.encode()) > MAX_COMMAND_BYTES:
            raise InvalidArgument("command is too long; write a script file and run it")
        seconds = self.default_timeout if timeout is None else timeout
        if not 1 <= seconds <= MAX_TIMEOUT:
            raise InvalidArgument(f"timeout must be between 1 and {MAX_TIMEOUT} seconds")
        directory = join(split(cwd))
        async with self._slot(who.tenant):
            async with self._prepare[who.tenant]:
                mounts = await self._prepare_mounts(who.tenant)
                self._running[who.tenant] += 1
            try:
                script = f"cd -- {shlex.quote(directory)} || exit 1\n{command}"
                return await self._sandbox.run(mounts, script, "/", seconds)
            finally:
                self._running[who.tenant] -= 1
                self._files.invalidate_usage(who.tenant)

    @contextlib.asynccontextmanager
    async def _slot(self, tenant: str) -> AsyncIterator[None]:
        held: list[asyncio.Semaphore] = []
        try:
            try:
                async with asyncio.timeout(QUEUE_SECONDS):
                    for semaphore in (self._per_tenant[tenant], self._global):
                        await semaphore.acquire()
                        held.append(semaphore)
            except TimeoutError:
                raise QuotaExceeded("too many commands are running; try again later") from None
            yield
        finally:
            for semaphore in held:
                semaphore.release()

    async def _prepare_mounts(self, tenant: str) -> Mounts:
        view = await asyncio.to_thread(self._files.view, tenant)
        catalog = view.catalog
        skill_names = sorted(await asyncio.to_thread(catalog.shared_skills, fresh=True))
        entries = await asyncio.to_thread(catalog.shared_home)
        wanted: dict[Parts, str] = {(SKILLS, name): "dir" for name in skill_names}
        wanted |= {(*view.home, name): entry.kind for name, entry in entries.items()}

        if not self._running[tenant]:
            await self._cleanup(tenant, view.own, {join(parts) for parts in wanted})
        for parts, kind in wanted.items():
            await self._placeholder(tenant, view.own, parts, kind)
        return self._mounts(view, skill_names, entries)

    def _mounts(
        self, view: TenantView, skill_names: list[str], entries: dict[str, SharedEntry]
    ) -> Mounts:
        catalog = view.catalog
        skills_tree = catalog.skills_tree
        return Mounts(
            tenant_root=view.own.root,
            home=join(view.home),
            shared_root=view.shared.root if view.shared else None,
            skills=tuple(
                (f"{skills_tree.root}/{name}", name) for name in skill_names if skills_tree
            ),
            home_entries=tuple(
                (f"{catalog.home_trees[e.source].root}/{name}", name)
                for name, e in sorted(entries.items())
            ),
        )

    async def _placeholder(self, tenant: str, tree: FileTree, parts: Parts, kind: str) -> None:
        def present() -> bool:
            try:
                return tree.stat(parts).kind == kind
            except SandboxError:
                return False

        if not await asyncio.to_thread(present):
            # Recorded first, so an interrupted run cannot leave an unknown placeholder.
            await self._placeholders.add(tenant, Placeholder(join(parts), kind))
            create = tree.ensure_dir if kind == "dir" else tree.ensure_file
            await asyncio.to_thread(create, parts)

    async def _cleanup(self, tenant: str, tree: FileTree, wanted: set[str]) -> None:
        def remove_if_empty(parts: Parts) -> None:
            with contextlib.suppress(SandboxError):
                entry = tree.stat(parts)
                empty = (entry.kind == "dir" and not tree.listdir(parts)) or (
                    entry.kind == "file" and entry.size == 0
                )
                if empty:
                    tree.remove(parts, recursive=False)

        for placeholder in await self._placeholders.list_for(tenant):
            if placeholder.path not in wanted:
                await asyncio.to_thread(remove_if_empty, split(placeholder.path))
                await self._placeholders.remove(tenant, placeholder.path)
