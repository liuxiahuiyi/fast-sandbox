"""Access to a project at the moment something is done in it.

A request is authorized when it arrives, but it may then wait: for its body, for a lock or for
a free command slot. Meanwhile the user may lose the role, or the project may be deleted and
its name taken by someone else. So every operation checks again when it starts, and keeps the
project from being deleted while it runs.
"""

from __future__ import annotations

import contextlib
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace

from fast_sandbox.core.errors import Conflict, NotFound
from fast_sandbox.core.identity import Principal
from fast_sandbox.ports.storage import ROLE_ADMIN, ProjectRepository


class ProjectGate:
    def __init__(self, projects: ProjectRepository) -> None:
        self._projects = projects
        self._users: Counter[str] = Counter()  # operations running, by project
        self._closing: set[str] = set()  # projects being deleted

    async def check(self, who: Principal) -> Principal:
        """The caller with the rights they have now. ``NotFound`` if they have none."""
        project = await self._projects.get(who.project)
        if project is None or project.created_at != who.project_id:
            raise NotFound("no such project")
        role = await self._projects.role(project.name, who.username)
        if role is None and not (who.admin or project.auto_join):
            raise NotFound("no such project")
        # A platform can sign any user name, so its tokens never manage anything.
        manages = who.channel != "platform" and (who.admin or role == ROLE_ADMIN)
        return replace(who, project_admin=manages)

    @contextlib.asynccontextmanager
    async def use(self, who: Principal) -> AsyncIterator[Principal]:
        """Hold the project open while the caller works in it."""
        name = who.project
        if name in self._closing:
            raise NotFound("no such project")
        self._users[name] += 1  # before checking, so that it cannot be deleted in between
        try:
            yield await self.check(who)
        finally:
            self._users[name] -= 1
            if not self._users[name]:
                del self._users[name]

    @contextlib.contextmanager
    def closing(self, name: str) -> Iterator[None]:
        """Held while a project is deleted: nothing runs in it, and nothing new starts."""
        if self._users[name]:
            raise Conflict("the project is in use; try again when commands and uploads finish")
        self._closing.add(name)
        try:
            yield
        finally:
            self._closing.discard(name)
