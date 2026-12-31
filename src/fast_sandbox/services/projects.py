"""Projects, their members and who may use them."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, replace

from fast_sandbox.core.errors import (
    AlreadyExists,
    Conflict,
    InvalidArgument,
    NotFound,
    PermissionDenied,
    QuotaExceeded,
)
from fast_sandbox.core.identity import Principal, is_tenant_name
from fast_sandbox.ports.audit import AuditSink
from fast_sandbox.ports.storage import (
    ROLE_ADMIN,
    ROLE_MEMBER,
    ROLES,
    PlaceholderRepository,
    Project,
    ProjectRepository,
)
from fast_sandbox.services.audit import audited
from fast_sandbox.services.gate import ProjectGate
from fast_sandbox.services.tenancy import Layout


@dataclass(frozen=True)
class Membership:
    project: Project
    role: str | None  # None for a system administrator who is not a member


class ProjectService:
    def __init__(
        self,
        projects: ProjectRepository,
        placeholders: PlaceholderRepository,
        layout: Layout,
        gate: ProjectGate,
        audit: AuditSink,
        *,
        per_user: int,
        on_delete: Callable[[str], None] = lambda name: None,
    ) -> None:
        self._projects = projects
        self._placeholders = placeholders
        self._layout = layout
        self._gate = gate
        self._audit = audit
        self._per_user = per_user
        self._on_delete = on_delete
        self._lock = asyncio.Lock()  # every change of projects and members

    # -- use -------------------------------------------------------------------

    async def enter(self, who: Principal, name: str) -> Principal:
        """The caller acting in a project, joining it first if it is open to everyone.

        A project the caller may not use is reported like one that does not exist.
        """
        project = await self._find(name)
        if not who.admin and await self._projects.role(name, who.username) is None:
            await self._join(who, name)
        return await self._gate.check(replace(who, project=name, project_id=project.created_at))

    async def join(self, who: Principal, name: str) -> Membership:
        project = await self._find(name)
        role = await self._projects.role(name, who.username)
        if role is None:
            role = await self._join(who, name)
        return Membership(project, role)

    async def get(self, who: Principal) -> Membership:
        """The project the caller has entered."""
        project = await self._find(who.project)
        return Membership(project, await self._projects.role(project.name, who.username))

    async def list(self, who: Principal) -> list[Membership]:
        roles = await self._projects.memberships(who.username)
        return [
            Membership(project, roles.get(project.name))
            for project in await self._projects.list_all()
            if who.admin or project.name in roles
        ]

    # -- management ------------------------------------------------------------

    async def create(self, who: Principal, name: str, auto_join: bool) -> Membership:
        """Make a project administered by the caller, who must be a system administrator."""
        if not who.admin:
            raise PermissionDenied("only system administrators may create projects")
        if not is_tenant_name(name):
            raise InvalidArgument(
                "project names start with a lowercase letter and use a-z, 0-9, _ and -"
            )
        async with self._lock:
            if await self._projects.get(name):
                raise AlreadyExists("a project with this name exists")
            if await self._projects.count_created_by(who.username) >= self._per_user:
                raise QuotaExceeded(f"you may create at most {self._per_user} projects")
            # The time also tells this project from an earlier one of the same name.
            project = Project(name, auto_join, who.username, time.time_ns())
            # Files without a record, for example after the database was lost, are not handed
            # to whoever takes the name, and not deleted either.
            if await asyncio.to_thread(self._layout.has_files, name):
                raise Conflict(
                    "files of an earlier project with this name are still on the server; "
                    "ask the operator to remove them, or choose another name"
                )
            await asyncio.to_thread(self._layout.create_project, name)
            if not await self._projects.create(project):
                raise AlreadyExists("a project with this name exists")
        return Membership(project, ROLE_ADMIN)

    async def set_auto_join(self, who: Principal, auto_join: bool) -> None:
        async with self._lock:
            await self._manager(who)
            await self._projects.set_auto_join(who.project, auto_join)

    async def delete(self, who: Principal) -> None:
        """Delete a project and every file in it."""
        name = who.project
        async with self._lock:
            await self._manager(who)
            trashed = f"{name}-{time.time_ns()}"
            with self._gate.closing(name):
                # The files go first: if this fails, the project is still there, unchanged.
                await asyncio.to_thread(self._layout.detach_project, name, trashed)
                await self._projects.delete(name)
                await self._placeholders.remove_project(name)
            self._on_delete(name)
        await asyncio.to_thread(self._layout.erase, trashed)

    async def members(self, who: Principal) -> dict[str, str]:
        await self._manager(who)
        return await self._projects.members(who.project)

    async def set_member(self, who: Principal, username: str, role: str) -> None:
        async with self._lock:
            await self._manager(who)
            if role not in ROLES:
                raise InvalidArgument(f"role must be one of: {', '.join(ROLES)}")
            if not is_tenant_name(username):
                raise InvalidArgument("not a valid user name")
            if role != ROLE_ADMIN:
                await self._keep_an_admin(who.project, username)
            await self._projects.set_role(who.project, username, role)

    async def remove_member(self, who: Principal, username: str) -> None:
        async with self._lock:
            await self._manager(who)
            if await self._projects.role(who.project, username) is None:
                raise NotFound("no such member")
            await self._keep_an_admin(who.project, username)
            await self._projects.remove_member(who.project, username)

    # -- helpers ---------------------------------------------------------------

    async def _manager(self, who: Principal) -> None:
        """Whether the caller may manage the project now, not when the request arrived."""
        if not (await self._gate.check(who)).project_admin:
            raise PermissionDenied("only project administrators may do this")

    async def _find(self, name: str) -> Project:
        project = await self._projects.get(name) if is_tenant_name(name) else None
        if project is None:
            raise NotFound("no such project")
        return project

    async def _join(self, who: Principal, name: str) -> str:
        async with self._lock:
            project = await self._find(name)  # it may have changed while waiting
            role = await self._projects.role(name, who.username)
            if role is None:
                if not project.auto_join:
                    raise NotFound("no such project")
                async with audited(self._audit, replace(who, project=name), "join_project", {}):
                    await self._projects.set_role(name, who.username, ROLE_MEMBER)
                role = ROLE_MEMBER
        return role

    async def _keep_an_admin(self, project: str, leaving: str) -> None:
        members = await self._projects.members(project)
        admins = [user for user, role in members.items() if role == ROLE_ADMIN]
        if admins == [leaving]:
            raise Conflict("a project needs an administrator; appoint another one first")
