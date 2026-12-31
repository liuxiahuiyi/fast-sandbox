"""Upload folders and shared files, and remove content, in the caller's tree or in shared."""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import unicodedata
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import IO

from fast_sandbox.core import skills as skill_rules
from fast_sandbox.core.access import SKILLS, Source, Target, Upload
from fast_sandbox.core.errors import (
    InvalidArgument,
    InvalidName,
    IsDirectory,
    NotDirectory,
    NotFound,
    PathEscape,
    QuotaExceeded,
    ReadOnly,
    SandboxError,
    SkillInvalid,
    SkillLayout,
    TooLarge,
)
from fast_sandbox.core.identity import SCOPE_WRITE, Principal
from fast_sandbox.core.paths import MAX_DEPTH, TEMP_PREFIX, join, split
from fast_sandbox.ports.files import FileTree, Parts, Written
from fast_sandbox.services.archive import Archive, read_zip
from fast_sandbox.services.concurrency import run_to_completion
from fast_sandbox.services.files import collect_skill_md, require_text, require_unchanged
from fast_sandbox.services.replace import discard, swap
from fast_sandbox.services.skills import validate_skill_md
from fast_sandbox.services.view import TenantView
from fast_sandbox.services.workspace import Workspace

SLOT_PATIENCE = 0.5  # seconds a slot is held while waiting for a tenant's lock
MAX_UNPACKING = 2  # uploads unpacked at the same time, across all tenants


@dataclass(frozen=True)
class Uploaded:
    path: str
    files: int
    size: int
    sha256: str


class TreeService:
    def __init__(self, workspace: Workspace, *, max_bytes: int, shared_max_bytes: int) -> None:
        self._workspace = workspace
        self.max_bytes = max_bytes
        self._shared_max = shared_max_bytes
        # By project, and "" for the shared HOME.
        self._shared_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._uploading: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._unpacking = asyncio.Semaphore(MAX_UNPACKING)

    async def upload(
        self, who: Principal, scope: str, path: str, source: IO[bytes], *, name: str | None = None
    ) -> Uploaded:
        """``name``: what the top of the archive has to be called, when that is known."""
        who.require(SCOPE_WRITE)
        parent = split(path)

        def work(who: Principal) -> Uploaded:
            self._workspace.sweep(who.tenant)
            with contextlib.closing(read_zip(source, self.max_bytes)) as archive:
                return store(who, archive)

        def store(who: Principal, archive: Archive) -> Uploaded:
            if name is not None and archive.name != unicodedata.normalize("NFC", name):
                raise InvalidArgument(f"the archive does not hold {name}")
            view = self._workspace.view(who.project, who.tenant)
            rule = view.rules.check_upload(
                scope,
                parent,
                archive.name,
                is_file=archive.is_file,
                admin=who.admin,
                project_admin=who.project_admin,
            )
            tree = view.location(rule.target).tree
            relative = [*archive.files, *archive.folders]
            if len(parent) + 1 + max(map(len, relative), default=0) > MAX_DEPTH:
                raise InvalidName(f"path is deeper than {MAX_DEPTH} levels")
            self._check_skill(view, rule, archive)
            source = rule.target.source
            if source is not Source.SHARED_HOME:  # only system administrators write there
                replaced, replaced_entries = 0, 0
                with contextlib.suppress(NotFound):
                    current = tree.stat(rule.target.parts)
                    if current.kind == "dir":
                        replaced, inside = tree.usage(rule.target.parts)
                        replaced_entries = inside + 1
                    else:
                        replaced = current.size if current.kind == "file" else 0
                        replaced_entries = 1
                if scope == "personal":
                    entries = len(archive.files) + len(archive.folders) + (not archive.is_file)
                    self._workspace.usage.require_room(
                        who, view, source, archive.size - replaced, entries - replaced_entries
                    )
                else:
                    self._require_shared_room(view, archive.size - replaced)
            self._store(who.tenant, tree, rule, archive)
            self._workspace.usage.invalidate(who.tenant)
            if scope == "shared":
                view.catalog.invalidate()
                view.catalog.shared_skills(fresh=True)  # here, so readers do not wait
            final = join((*parent, archive.name))
            return Uploaded(final, len(archive.files), archive.size, archive.digest())

        if scope == "personal":
            lock = self._workspace.lock(who.tenant)
        else:
            lock = self._shared_lock(who.project, parent)
        async with self._slot(who.tenant, lock), self._workspace.gate.use(who) as current:
            return await run_to_completion(lambda: _writable(lambda: work(current)))

    async def upload_file(
        self,
        who: Principal,
        path: str,
        name: str,
        source: IO[bytes],
        *,
        overwrite: bool,
        max_bytes: int,
        version: str | None = None,
    ) -> Written:
        """Put one file into shared content, in the directory ``path``. The caller's own files
        are written with ``FileService.write``. With ``version``, the file is only replaced if
        it still has that content.
        """
        who.require(SCOPE_WRITE)
        parent = split(path)
        split(join((*parent, name)))  # the limits on a whole path

        def work(who: Principal) -> Written:
            view = self._workspace.view(who.project, who.tenant)
            target, rule = view.rules.check_shared_file(
                parent, name, admin=who.admin, project_admin=who.project_admin
            )
            tree = view.location(target).tree
            if version is not None:  # nothing else changes shared content: this holds its lock
                require_unchanged(tree, target.parts, version, max_bytes)
            if rule.requires_skill:
                _require_shared_skill(tree, rule.requires_skill)
            size = source.seek(0, os.SEEK_END)
            source.seek(0)
            if size > max_bytes:
                raise TooLarge(f"content is larger than {max_bytes} bytes")
            chunks = iter(lambda: source.read(65536), b"")
            if rule.skill_md_of:
                content = collect_skill_md(chunks)
                validate_skill_md(rule.skill_md_of, content)
                chunks = iter([content])
            private = target.source is Source.SHARED_HOME
            if not private:  # only system administrators write there
                replaced = 0
                with contextlib.suppress(NotFound):
                    current = tree.stat(target.parts)
                    replaced = current.size if current.kind == "file" else 0
                self._require_shared_room(view, size - replaced)
            self._make_parents(tree, target.parts, private)
            written = tree.write(
                target.parts,
                chunks,
                overwrite=overwrite,
                executable=rule.executable,
                private=private,
                max_bytes=max_bytes,
            )
            view.catalog.invalidate()
            view.catalog.shared_skills(fresh=True)  # here, so readers do not wait
            return written

        lock = self._shared_lock(who.project, parent)
        async with lock, self._workspace.gate.use(who) as current:
            return await run_to_completion(lambda: _writable(lambda: work(current)))

    async def save_file(
        self, who: Principal, path: str, data: bytes, version: str, *, max_bytes: int
    ) -> Written:
        """Replace an existing shared text file, unless it changed since it was opened."""
        require_text(data)
        parts = split(path)
        if not parts:
            raise IsDirectory
        return await self.upload_file(
            who,
            join(parts[:-1]),
            parts[-1],
            io.BytesIO(data),
            overwrite=True,
            max_bytes=max_bytes,
            version=version,
        )

    async def make_directory(self, who: Principal, path: str, parents: bool = False) -> None:
        """Create a folder in shared content."""
        who.require(SCOPE_WRITE)
        parts = split(path)

        def work(who: Principal) -> None:
            view = self._workspace.view(who.project, who.tenant)
            target, skill = view.rules.check_shared_directory(
                parts, admin=who.admin, project_admin=who.project_admin
            )
            tree = view.location(target).tree
            if skill:
                _require_shared_skill(tree, skill)
            private = target.source is Source.SHARED_HOME
            if parents:
                self._make_parents(tree, target.parts, private)
            tree.mkdir(target.parts, parents=False, private=private)
            view.catalog.invalidate()
            view.catalog.shared_skills(fresh=True)  # here, so readers do not wait

        lock = self._shared_lock(who.project, parts[:-1])
        async with lock, self._workspace.gate.use(who) as current:
            await run_to_completion(lambda: _writable(lambda: work(current)))

    def _shared_lock(self, project: str, parent: Parts) -> asyncio.Lock:
        """Serializes changes to a project's shared content, or to the shared HOME."""
        home = split(self._workspace.home)
        return self._shared_locks["" if parent[: len(home)] == home else project]

    @staticmethod
    def _make_parents(tree: FileTree, final: Parts, private: bool) -> None:
        for depth in range(1, len(final)):
            with contextlib.suppress(SandboxError):
                tree.mkdir(final[:depth], parents=False, private=private)

    @contextlib.asynccontextmanager
    async def _slot(self, tenant: str, lock: asyncio.Lock) -> AsyncIterator[None]:
        """Hold an unpacking slot and ``lock``, without keeping either while long waiting for
        the other: the slots are shared by everyone, and the lock stops the tenant's changes.
        """
        async with self._uploading[tenant]:  # one upload per tenant competes for the slots
            while True:
                await self._unpacking.acquire()
                locked = False
                try:
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout(SLOT_PATIENCE):
                            locked = await lock.acquire()
                finally:
                    if not locked:
                        self._unpacking.release()
                if locked:
                    break
                async with lock:  # something long holds it: wait without a slot
                    pass
            try:
                yield
            finally:
                lock.release()
                self._unpacking.release()

    async def remove(self, who: Principal, path: str) -> str:
        """Return "personal" or "shared": what was removed."""
        who.require(SCOPE_WRITE)
        parts = split(path)

        def locate(who: Principal) -> tuple[TenantView, Target]:
            view = self._workspace.view(who.project, who.tenant)
            target = view.rules.check_remove(
                parts, admin=who.admin, project_admin=who.project_admin
            )
            return view, target

        def work(who: Principal) -> str:
            view, target = locate(who)
            try:
                tree = view.location(target).tree
                if tree.stat(target.parts).kind == "dir":
                    discard(tree, target.parts, self._workspace.leftovers, who.tenant)
                else:
                    tree.remove(target.parts, recursive=True)
            finally:  # a failure may leave part of the folder removed
                self._workspace.usage.invalidate(who.tenant)
                if target.read_only:
                    view.catalog.invalidate()
                    view.catalog.shared_skills(fresh=True)  # here, so readers do not wait
            return "shared" if target.read_only else "personal"

        async with self._workspace.lock(who.tenant), self._workspace.gate.use(who) as current:
            _, target = await run_to_completion(lambda: locate(current))
            if not target.read_only:  # the caller's own: no one else needs to wait
                return await run_to_completion(lambda: _writable(lambda: work(current)))
            key = "" if target.source is Source.SHARED_HOME else who.project
            async with self._shared_locks[key]:
                return await run_to_completion(lambda: _writable(lambda: work(current)))

    def _require_shared_room(self, view: TenantView, size: int) -> None:
        """The shared directory and skills of a project are limited together."""
        if size > 0:
            used = view.shared.disk_usage() + view.catalog.skills_tree.disk_usage()
            if used + size > self._shared_max:
                raise QuotaExceeded("shared storage quota of the project would be exceeded")

    @staticmethod
    def _check_skill(view: TenantView, rule: Upload, archive: Archive) -> None:
        if rule.requires_skill:
            tree = view.location(rule.target).tree
            base = (SKILLS,) if rule.target.source is Source.OWN else ()
            try:
                tree.stat((*base, rule.requires_skill, skill_rules.SKILL_FILE))
            except NotFound:
                raise SkillInvalid("upload the skill with its SKILL.md first") from None
        if rule.skill is None:
            return
        skill_md = archive.files.get((skill_rules.SKILL_FILE,))
        if skill_md is None:
            raise SkillInvalid("SKILL.md is missing at the top of the folder")
        validate_skill_md(rule.skill, skill_md.head(skill_rules.MAX_SKILL_MD_BYTES + 1))
        for parts in (*archive.files, *archive.folders):
            if parts == (skill_rules.SKILL_FILE,):
                continue
            is_file = parts in archive.files
            if parts[0] not in skill_rules.SKILL_SUBDIRS or (is_file and len(parts) == 1):
                raise SkillLayout("a skill contains SKILL.md, scripts/, references/ and assets/")

    def _store(self, tenant: str, tree: FileTree, rule: Upload, archive: Archive) -> None:
        """Build the folder next to its destination, then swap it in by renaming."""
        final = rule.target.parts
        parent = final[:-1]
        private = rule.target.source is Source.SHARED_HOME
        self._make_parents(tree, final, private)
        try:
            existing = tree.stat(final).kind
        except NotFound:
            existing = None
        if existing == "symlink":
            raise PathEscape
        if existing and existing != ("file" if archive.is_file else "dir"):
            raise NotDirectory("the destination exists with a different type")

        def write(parts: Parts, relative: Parts) -> None:
            item = archive.files[relative]
            tree.write(
                parts,
                item.chunks(),
                overwrite=True,
                executable=item.executable or rule.is_script(relative),
                private=private,
                max_bytes=item.size,
            )

        if archive.is_file:
            write(final, ())
            return
        staged = (*parent, f"{TEMP_PREFIX}{uuid.uuid4().hex}")
        replaced: Parts | None = None
        try:
            tree.mkdir(staged, parents=False, private=private)
            for folder in sorted(archive.folders, key=len):
                tree.mkdir((*staged, *folder), parents=False, private=private)
            for relative in archive.files:
                write((*staged, *relative), relative)
            replaced = swap(tree, staged, final, existing=existing is not None)
        finally:
            for leftover in (staged, replaced):
                if leftover:
                    self._workspace.leftovers.remove(tenant, tree, leftover)


def _require_shared_skill(tree: FileTree, name: str) -> None:
    try:
        tree.stat((name, skill_rules.SKILL_FILE))
    except NotFound:
        raise SkillInvalid("upload the skill with its SKILL.md first") from None


def _writable[T](work: Callable[[], T]) -> T:
    try:
        return work()
    except PermissionError:
        raise ReadOnly("the directory is not writable by the service user") from None
