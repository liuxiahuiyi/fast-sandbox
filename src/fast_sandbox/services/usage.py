"""Quotas: how much a tenant stores, and whether more fits."""

from __future__ import annotations

import time
from collections import defaultdict

from fast_sandbox.core.access import Source
from fast_sandbox.core.errors import Conflict, PathEscape, QuotaExceeded
from fast_sandbox.core.identity import Principal
from fast_sandbox.ports.files import FileTree
from fast_sandbox.services.view import TenantView


class Usage:
    def __init__(self, *, storage_max_bytes: int, home_max_bytes: int, max_files: int) -> None:
        self._storage_max = storage_max_bytes
        self._home_max = home_max_bytes
        self.max_files = max_files
        # Per tenant, by project ("" is the tenant's HOME): when scanned, bytes, entries.
        self._usage: dict[str, dict[str, tuple[float, int, int]]] = {}
        self._generation: defaultdict[str, int] = defaultdict(int)
        # The last successful scan, for when a tree is changing too fast to be scanned.
        self._scanned: dict[tuple[str, str], tuple[int, int]] = {}

    def require_room(
        self, who: Principal, view: TenantView, source: Source, size: int, added: int = 1
    ) -> None:
        """Whether the caller's project files, or HOME, may grow by ``size`` bytes and
        ``added`` files and folders."""
        bucket, tree, limit = self.quota(who.project, view, source)
        used, entries = self.used(who.tenant, bucket, tree)
        if size > 0 and used + size > limit:
            raise QuotaExceeded("storage quota would be exceeded")
        if added > 0 and entries + added > self.max_files:
            raise QuotaExceeded(f"there may be at most {self.max_files} files and folders")

    def invalidate(self, tenant: str) -> None:
        self._generation[tenant] += 1
        self._usage.pop(tenant, None)

    def forget_project(self, project: str) -> None:
        for buckets in list(self._usage.values()):  # worker threads add tenants
            buckets.pop(project, None)
        for key in [key for key in list(self._scanned) if key[1] == project]:
            self._scanned.pop(key, None)

    def adjust(self, tenant: str, bucket: str, size: int, entries: int) -> None:
        """Apply a change made here to the cached counts, instead of scanning again."""
        # A command of this tenant may have finished meanwhile and dropped the cached value.
        # Through one reference: the entry can be dropped by another thread at any moment.
        buckets = self._usage.get(tenant, {})
        if cached := buckets.get(bucket):
            buckets[bucket] = (cached[0], cached[1] + size, cached[2] + entries)

    def quota(self, project: str, view: TenantView, source: Source) -> tuple[str, FileTree, int]:
        """The usage bucket, the tree it measures and its limit."""
        if source is Source.HOME:
            return "", view.home_tree, self._home_max
        return project, view.own, self._storage_max

    def used(self, tenant: str, bucket: str, tree: FileTree) -> tuple[int, int]:
        """Bytes and entries, from a scan at most 30 seconds old."""
        cached = self._usage.get(tenant, {}).get(bucket)
        if cached and time.monotonic() - cached[0] < 30:
            return cached[1], cached[2]
        generation = self._generation[tenant]
        try:
            size, entries = tree.usage()
        except PathEscape:  # a command keeps moving folders; the last count will do
            if known := self._scanned.get((tenant, bucket)):
                return known
            raise Conflict("files are being moved; try again") from None
        self._scanned[tenant, bucket] = (size, entries)
        if self._generation[tenant] == generation:  # otherwise it may already be stale
            self._usage.setdefault(tenant, {})[bucket] = (time.monotonic(), size, entries)
        return size, entries
