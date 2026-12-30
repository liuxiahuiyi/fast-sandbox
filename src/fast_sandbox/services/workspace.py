"""What every service that touches tenant files goes through: the view of a tenant in a
project, the project gate, the tenant's lock and read slots, and quotas.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable
from typing import TypeVar

from fast_sandbox.core.identity import SCOPE_READ, SCOPE_WRITE, Principal
from fast_sandbox.core.paths import join
from fast_sandbox.services.concurrency import run_to_completion
from fast_sandbox.services.gate import ProjectGate
from fast_sandbox.services.replace import Leftovers
from fast_sandbox.services.tenancy import Layout
from fast_sandbox.services.usage import Usage
from fast_sandbox.services.view import TenantView

T = TypeVar("T")
# Reads of one tenant running at once, so that one tenant cannot occupy the whole thread pool.
MAX_READS_PER_TENANT = 4


class Workspace:
    def __init__(self, layout: Layout, gate: ProjectGate, usage: Usage) -> None:
        self._layout = layout
        self.gate = gate
        self.usage = usage
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._reads: defaultdict[str, asyncio.Semaphore] = defaultdict(
            lambda: asyncio.Semaphore(MAX_READS_PER_TENANT)
        )
        self.leftovers = Leftovers()

    @property
    def home(self) -> str:
        """The HOME path inside sandboxes."""
        return join(self._layout.home)

    def lock(self, tenant: str) -> asyncio.Lock:
        """Serializes every change to one tenant's files, in all projects."""
        return self._locks[tenant]

    def reading(self, tenant: str) -> asyncio.Semaphore:
        """Held while a thread reads for one tenant."""
        return self._reads[tenant]

    def view(self, project: str, tenant: str) -> TenantView:
        return TenantView(self._layout.open(project, tenant), self._layout.home)

    def sweep(self, tenant: str) -> None:
        if self.leftovers.sweep(tenant):
            self.usage.invalidate(tenant)

    async def read(self, who: Principal, work: Callable[[TenantView], T]) -> T:
        who.require(SCOPE_READ)
        async with self.reading(who.tenant):
            return await self.reading_held(who, work)

    async def reading_held(self, who: Principal, work: Callable[[TenantView], T]) -> T:
        async with self.gate.use(who):  # checked after waiting
            return await run_to_completion(lambda: work(self.view(who.project, who.tenant)))

    async def write(self, who: Principal, work: Callable[[TenantView], T]) -> T:
        who.require(SCOPE_WRITE)

        def change() -> T:
            self.sweep(who.tenant)
            return work(self.view(who.project, who.tenant))

        async with self._locks[who.tenant], self.gate.use(who):  # checked after waiting
            return await run_to_completion(change)
