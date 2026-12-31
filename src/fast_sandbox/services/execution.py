"""The execute tool: concurrency limits, mount preparation and placeholder cleanup.

Also the personal content that shared content covers, because removing it must not happen
while a sandbox has it as a mount point.
"""

from __future__ import annotations

import asyncio
import contextlib
import shlex
from collections import Counter, defaultdict
from collections.abc import AsyncIterator
from dataclasses import dataclass

from fast_sandbox.core.access import SKILLS
from fast_sandbox.core.errors import (
    Conflict,
    InvalidArgument,
    NotFound,
    QuotaExceeded,
    ReadOnly,
    SandboxError,
)
from fast_sandbox.core.identity import SCOPE_EXECUTE, SCOPE_READ, SCOPE_WRITE, Principal
from fast_sandbox.core.paths import join, printable, split
from fast_sandbox.ports.files import Entry, FileTree, Parts
from fast_sandbox.ports.sandbox import ExecResult, Mounts, Sandbox
from fast_sandbox.ports.storage import Placeholder, PlaceholderRepository
from fast_sandbox.services.concurrency import acquire_within
from fast_sandbox.services.view import TenantView
from fast_sandbox.services.workspace import Workspace

MAX_TIMEOUT = 600
QUEUE_SECONDS = 10.0
MAX_COMMAND_BYTES = 100_000
# Placeholders in a tenant's HOME are not tied to a project.
HOME_PLACEHOLDERS = ""


@dataclass(frozen=True)
class Shadowed:
    path: str  # virtual path, which currently shows the shared content
    kind: str
    size: int
    mtime: float


class ExecutionService:
    def __init__(
        self,
        workspace: Workspace,
        sandbox: Sandbox,
        placeholders: PlaceholderRepository,
        *,
        default_timeout: int,
        max_concurrency: int,
        max_per_tenant: int,
    ) -> None:
        self._workspace = workspace
        self._sandbox = sandbox
        self._placeholders = placeholders
        self.default_timeout = default_timeout
        self._global = asyncio.Semaphore(max_concurrency)
        self._per_tenant: defaultdict[str, asyncio.Semaphore] = defaultdict(
            lambda: asyncio.Semaphore(max_per_tenant)
        )
        self._prepare: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        # Sandboxes that have their mounts, by (tenant, project).
        self._running: Counter[tuple[str, str]] = Counter()

    def _busy_tenant(self, tenant: str) -> bool:
        return any(count for (name, _), count in self._running.items() if name == tenant)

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
        key = (who.tenant, who.project)
        # Held while the command waits for a slot too, so the project stays as it is.
        async with self._workspace.gate.use(who), self._slot(who.tenant):
            await self._workspace.gate.check(who)  # the wait for a slot may have been long
            async with self._prepare[who.tenant]:
                mounts = await self._prepare_mounts(who.project, who.tenant)
                self._running[key] += 1
            try:
                script = f"cd -- {shlex.quote(directory)} || exit 1\n{command}"
                return await self._sandbox.run(mounts, script, "/", seconds)
            finally:
                self._running[key] -= 1
                self._workspace.usage.invalidate(who.tenant)

    @contextlib.asynccontextmanager
    async def _slot(self, tenant: str) -> AsyncIterator[None]:
        held: list[asyncio.Semaphore] = []
        try:
            try:
                places = (self._per_tenant[tenant], self._global)
                await acquire_within(QUEUE_SECONDS, places, held)
            except TimeoutError:
                raise QuotaExceeded("too many commands are running; try again later") from None
            yield
        finally:
            for semaphore in held:
                semaphore.release()

    async def _prepare_mounts(self, project: str, tenant: str) -> Mounts:
        view = await asyncio.to_thread(self._workspace.view, project, tenant)
        catalog = view.catalog
        skill_names = sorted(await asyncio.to_thread(catalog.shared_skills, fresh=True))
        entries = await asyncio.to_thread(catalog.shared_home)
        skills: dict[Parts, str] = {(SKILLS, name): "dir" for name in skill_names}
        homes: dict[Parts, str] = {(name,): entry.kind for name, entry in entries.items()}

        if not self._running[tenant, project]:
            await self._cleanup(tenant, project, view.own, skills)
        if not self._busy_tenant(tenant):
            await self._cleanup(tenant, HOME_PLACEHOLDERS, view.home_tree, homes)
        for parts, kind in skills.items():
            await self._placeholder(tenant, project, view.own, parts, kind)
        for parts, kind in homes.items():
            await self._placeholder(tenant, HOME_PLACEHOLDERS, view.home_tree, parts, kind)
        return Mounts(
            tenant_root=view.own.root,
            home=join(view.home),
            home_root=view.home_tree.root,
            shared_root=view.shared.root,
            skills=tuple((f"{catalog.skills_tree.root}/{name}", name) for name in skill_names),
            home_entries=tuple(
                (f"{catalog.home_tree.root}/{name}", name) for name in sorted(entries)
            ),
        )

    async def _placeholder(
        self, tenant: str, project: str, tree: FileTree, parts: Parts, kind: str
    ) -> None:
        def present() -> bool:
            try:
                return tree.stat(parts).kind == kind
            except SandboxError:
                return False

        if not await asyncio.to_thread(present):
            await self._drop_outdated(tenant, project, tree, parts, kind)
            # Recorded first, so an interrupted run cannot leave an unknown placeholder.
            await self._placeholders.add(tenant, project, Placeholder(join(parts), kind))
            create = tree.ensure_dir if kind == "dir" else tree.ensure_file
            await asyncio.to_thread(create, parts)

    async def _drop_outdated(
        self, tenant: str, project: str, tree: FileTree, parts: Parts, kind: str
    ) -> None:
        """Remove our own mount point of another kind: shared content went from file to folder or
        back. What it was mounted from is gone, so a running command loses nothing.
        """
        path = join(parts)
        for placeholder in await self._placeholders.list_for(tenant, project):
            if placeholder.path == path and placeholder.kind != kind:
                await asyncio.to_thread(_remove_if_empty, tree, parts)
                await self._placeholders.remove(tenant, project, path)

    async def _cleanup(
        self, tenant: str, project: str, tree: FileTree, wanted: dict[Parts, str]
    ) -> None:
        keep = {join(parts) for parts in wanted}
        for placeholder in await self._placeholders.list_for(tenant, project):
            if placeholder.path not in keep:
                await asyncio.to_thread(_remove_if_empty, tree, split(placeholder.path))
                await self._placeholders.remove(tenant, project, placeholder.path)

    # -- personal content covered by shared content ----------------------------

    async def shadowed(self, who: Principal) -> list[Shadowed]:
        who.require(SCOPE_READ)
        async with self._workspace.reading(who.tenant), self._workspace.gate.use(who):
            view = await asyncio.to_thread(self._workspace.view, who.project, who.tenant)
            return [item for item, _, _ in await self._find_shadowed(who, view)]

    async def delete_shadowed(self, who: Principal, path: str) -> None:
        """Remove the caller's own copy. The shared content is not touched."""
        who.require(SCOPE_WRITE)
        wanted = printable(join(split(path)))
        async with self._prepare[who.tenant]:  # no sandbox can get its mounts meanwhile
            if self._busy_tenant(who.tenant):
                raise Conflict("wait until your running commands have finished")
            async with self._workspace.lock(who.tenant), self._workspace.gate.use(who):
                view = await asyncio.to_thread(self._workspace.view, who.project, who.tenant)
                for item, tree, parts in await self._find_shadowed(who, view):
                    if item.path == wanted:
                        try:
                            await asyncio.to_thread(tree.remove, parts, recursive=True)
                        finally:
                            self._workspace.usage.invalidate(who.tenant)
                        return
        raise NotFound("no shadowed content at this path")

    async def _find_shadowed(
        self, who: Principal, view: TenantView
    ) -> list[tuple[Shadowed, FileTree, Parts]]:
        ours = {
            project: {p.path for p in await self._placeholders.list_for(who.tenant, project)}
            for project in (who.project, HOME_PLACEHOLDERS)
        }

        def find() -> list[tuple[Shadowed, FileTree, Parts]]:
            found = []
            places: list[tuple[FileTree, Parts, Parts, set[str], set[str]]] = [
                (view.own, (SKILLS,), (SKILLS,), view.shared_skill_names, ours[who.project]),
                (view.home_tree, (), view.home, view.shared_home_names, ours[HOME_PLACEHOLDERS]),
            ]
            for tree, base, shown, shared, placeholders in places:
                for entry in tree.listdir(base):
                    parts = (*base, entry.name)
                    if entry.name not in shared:
                        continue
                    # An empty mount point the service made is not the tenant's content.
                    if join(parts) in placeholders and _is_empty(tree, parts, entry):
                        continue
                    size = _size(tree, parts, entry)
                    path = printable(join((*shown, entry.name)))
                    found.append((Shadowed(path, entry.kind, size, entry.mtime), tree, parts))
            return found

        return await asyncio.to_thread(find)


def _size(tree: FileTree, parts: Parts, entry: Entry) -> int:
    if entry.kind != "dir":
        return entry.size
    try:
        return tree.disk_usage(parts)
    except (QuotaExceeded, ReadOnly):  # not readable: it must still be listed and removable
        return 0


def _remove_if_empty(tree: FileTree, parts: Parts) -> None:
    with contextlib.suppress(SandboxError):
        if _is_empty(tree, parts, tree.stat(parts)):
            tree.remove(parts, recursive=False)


def _is_empty(tree: FileTree, parts: Parts, entry: Entry) -> bool:
    if entry.kind == "dir":
        try:
            return not tree.listdir(parts)
        except ReadOnly:
            return False
    return entry.kind == "file" and entry.size == 0
