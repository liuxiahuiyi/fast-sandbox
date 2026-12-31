"""A folder as a zip archive, for downloading it."""

from __future__ import annotations

import asyncio
import itertools
import logging
import os
import stat
import tempfile
import time
import zipfile
from collections import Counter, defaultdict
from collections.abc import Callable
from typing import IO

from fast_sandbox.core.errors import (
    Conflict,
    InvalidArgument,
    NotDirectory,
    NotFound,
    PathEscape,
    QuotaExceeded,
    ReadOnly,
    TooLarge,
)
from fast_sandbox.core.identity import SCOPE_READ, Principal
from fast_sandbox.core.paths import Parts, join, printable, split
from fast_sandbox.services.view import TenantView
from fast_sandbox.services.workspace import Workspace

log = logging.getLogger(__name__)
_PACKED_KINDS = ("dir", "file")
PACK_ATTEMPTS = 2  # packing again when the folder changed meanwhile
MAX_PACK_ENTRIES = 10_000
MAX_PACKING = 2  # folders being packed at the same time, across all tenants
# Archives of one tenant that have not been sent yet: each takes temporary disk space.
MAX_UNSENT_PER_TENANT = 2
MEMORY_BYTES = 8 * 1024 * 1024  # larger archives go to disk
_CHUNK = 64 * 1024
# The range of dates a zip archive can hold.
_FIRST_DATE, _LAST_DATE = 315_619_200, 4_354_732_800  # 1980-01-02, 2107-12-31


class Packed:
    """An archive ready to be sent. ``close`` it when it has been, or when it will not be."""

    def __init__(self, name: str, handle: IO[bytes], release: Counter[str], tenant: str) -> None:
        self.name = name  # of the folder
        self.handle = handle
        self.size = handle.seek(0, os.SEEK_END)
        handle.seek(0)
        self._unsent = release
        self._tenant = tenant
        self._closed = False

    def close(self) -> None:
        if not self._closed:  # the handle alone does not tell: sending closes it too
            self._closed = True
            self.handle.close()
            self._unsent[self._tenant] -= 1


class PackService:
    def __init__(self, workspace: Workspace, *, max_bytes: int) -> None:
        self._workspace = workspace
        self.max_bytes = max_bytes  # of the files in one archive, before compression
        self._packing = asyncio.Semaphore(MAX_PACKING)
        self._tenant_packing: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._unsent: Counter[str] = Counter()

    async def folder(self, who: Principal, path: str) -> Packed:
        """Pack what the caller sees at ``path``. Symbolic links and special files are left out."""
        who.require(SCOPE_READ)
        parts = split(path)
        if self._unsent[who.tenant] >= MAX_UNSENT_PER_TENANT:
            raise QuotaExceeded("wait until your earlier folder downloads have finished")
        self._unsent[who.tenant] += 1
        try:
            name = printable(parts[-1] if parts else who.project)

            def pack(view: TenantView) -> IO[bytes]:
                return self._complete(view, lambda: self._workspace.view(*where), parts, name)

            where = (who.project, who.tenant)
            # The tenant's own limits first: a shared place must not wait for one tenant.
            async with (
                self._tenant_packing[who.tenant],
                self._workspace.reading(who.tenant),
                self._packing,
            ):
                handle = await self._workspace.reading_held(who, pack)
        except BaseException:
            self._unsent[who.tenant] -= 1
            raise
        return Packed(name, handle, self._unsent, who.tenant)

    def _complete(
        self, view: TenantView, fresh: Callable[[], TenantView], base: Parts, name: str
    ) -> IO[bytes]:
        """Pack, and make sure that nothing that was there all along was left out.

        The folder can be replaced while it is read, by an upload or a command: files then
        disappear for a moment, and a plain walk would silently give an incomplete archive.
        What is added or removed meanwhile does not matter.
        """
        for attempt in range(PACK_ATTEMPTS):
            before = self._listed(view, base)
            packed: set[Parts] = set()
            spool = self._pack(view, base, name, packed)
            view = fresh()
            after = self._listed(view, base)
            if before is not None and after is not None and not (before & after) - packed:
                return spool
            spool.close()
            log.info("a folder changed while being packed, attempt %d", attempt + 1)
        raise Conflict("the folder is changing; try again")

    @staticmethod
    def _listed(view: TenantView, base: Parts) -> set[Parts] | None:
        """The folders and files below ``base``, or None if it is not a folder right now."""
        try:
            if view.stat(base).kind != "dir":
                return None
            found = itertools.islice(view.walk(base), MAX_PACK_ENTRIES + 1)
            return {parts for parts, entry in found if entry.kind in _PACKED_KINDS}
        except (NotFound, NotDirectory, PathEscape):
            return None

    def _pack(self, view: TenantView, base: Parts, name: str, packed: set[Parts]) -> IO[bytes]:
        if view.stat(base).kind != "dir":
            raise InvalidArgument("path must be a directory")
        spool = tempfile.SpooledTemporaryFile(max_size=MEMORY_BYTES)  # noqa: SIM115 - returned
        try:
            with zipfile.ZipFile(spool, "w") as archive:
                self._fill(archive, view, base, name, packed)
        except BaseException:
            spool.close()
            raise
        return spool

    def _fill(
        self,
        archive: zipfile.ZipFile,
        view: TenantView,
        base: Parts,
        name: str,
        packed: set[Parts],
    ) -> None:
        archive.writestr(_info(f"{name}/", time.time(), stat.S_IFDIR | 0o755), b"")
        skipped: list[Parts] = []
        entries = total = 0
        for parts, entry in view.walk(base, skipped):
            entries += 1
            if entries > MAX_PACK_ENTRIES:
                raise TooLarge(f"a download holds at most {MAX_PACK_ENTRIES} files and folders")
            target = f"{name}/{printable(join(parts[len(base) :])[1:])}"
            if entry.kind == "dir":
                archive.writestr(_info(f"{target}/", entry.mtime, stat.S_IFDIR | 0o755), b"")
                packed.add(parts)
            elif entry.kind in _PACKED_KINDS:
                try:
                    total = self._add(archive, view, parts, target, total)
                except (NotFound, NotDirectory, PathEscape, InvalidArgument):
                    continue  # changed or removed while being packed
                packed.add(parts)
        if skipped:
            raise ReadOnly("some folders cannot be read, so the download would be incomplete")

    def _add(
        self, archive: zipfile.ZipFile, view: TenantView, parts: Parts, target: str, total: int
    ) -> int:
        with view.open_read(parts) as source:
            found = os.fstat(source.fileno())
            mode = stat.S_IFREG | (0o755 if found.st_mode & stat.S_IXUSR else 0o644)
            info = _info(target, found.st_mtime, mode)
            large = self.max_bytes >= zipfile.ZIP64_LIMIT
            with archive.open(info, "w", force_zip64=large) as out:
                # Counted as read: a file can grow while it is being packed.
                while chunk := source.read(_CHUNK):
                    total += len(chunk)
                    if total > self.max_bytes:
                        raise TooLarge(f"the folder is larger than {self.max_bytes} bytes")
                    out.write(chunk)
        return total


def _info(name: str, mtime: float, mode: int) -> zipfile.ZipInfo:
    when = time.localtime(min(max(mtime, _FIRST_DATE), _LAST_DATE))
    info = zipfile.ZipInfo(name, when[:6])
    info.external_attr = mode << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    return info
