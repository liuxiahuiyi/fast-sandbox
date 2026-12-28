"""Upload a whole folder and remove content, in the caller's tree or in shared content."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import IO

from fast_sandbox.core import skills as skill_rules
from fast_sandbox.core.access import SKILLS, Source, Upload
from fast_sandbox.core.errors import (
    InvalidName,
    NotDirectory,
    NotFound,
    PathEscape,
    ReadOnly,
    SandboxError,
    SkillInvalid,
    SkillLayout,
)
from fast_sandbox.core.identity import SCOPE_WRITE, Principal
from fast_sandbox.core.paths import MAX_DEPTH, TEMP_PREFIX, join, split
from fast_sandbox.ports.files import FileTree, Parts
from fast_sandbox.services.archive import Archive, read_zip
from fast_sandbox.services.files import FileService
from fast_sandbox.services.skills import validate_skill_md
from fast_sandbox.services.view import TenantView

MAX_UNPACKING = 2  # uploads unpacked at the same time, across all tenants


@dataclass(frozen=True)
class Uploaded:
    path: str
    files: int
    size: int
    sha256: str


class TreeService:
    def __init__(self, files: FileService, *, max_bytes: int) -> None:
        self._files = files
        self.max_bytes = max_bytes
        self._shared_lock = asyncio.Lock()
        self._unpacking = asyncio.Semaphore(MAX_UNPACKING)

    async def upload(self, who: Principal, scope: str, path: str, source: IO[bytes]) -> Uploaded:
        who.require(SCOPE_WRITE)
        parent = split(path)

        def work() -> Uploaded:
            with contextlib.closing(read_zip(source, self.max_bytes)) as archive:
                return store(archive)

        def store(archive: Archive) -> Uploaded:
            view = self._files.view(who.tenant)
            rule = view.rules.check_upload(
                scope, parent, archive.name, is_file=archive.is_file, admin=who.admin
            )
            tree = view.location(rule.target).tree
            relative = [*archive.files, *archive.folders]
            if len(parent) + 1 + max(map(len, relative), default=0) > MAX_DEPTH:
                raise InvalidName(f"path is deeper than {MAX_DEPTH} levels")
            self._check_skill(view, rule, archive)
            if scope == "personal":
                replaced = 0
                with contextlib.suppress(NotFound):
                    if tree.stat(rule.target.parts).kind == "dir":
                        replaced = tree.disk_usage(rule.target.parts)
                self._files.require_room(who.tenant, view.own, archive.size - replaced)
            self._store(tree, rule, archive)
            self._files.invalidate_usage(who.tenant)
            if scope == "shared":
                view.catalog.invalidate()
            final = join((*parent, archive.name))
            return Uploaded(final, len(archive.files), archive.size, archive.digest())

        lock = self._files.lock(who.tenant) if scope == "personal" else self._shared_lock
        async with lock, self._unpacking:
            return await asyncio.to_thread(_writable, work)

    async def remove(self, who: Principal, path: str) -> str:
        """Return "personal" or "shared": what was removed."""
        who.require(SCOPE_WRITE)
        parts = split(path)

        def work() -> str:
            view = self._files.view(who.tenant)
            target = view.rules.check_remove(parts, admin=who.admin)
            view.location(target).tree.remove(target.parts, recursive=True)
            self._files.invalidate_usage(who.tenant)
            if target.read_only:
                view.catalog.invalidate()
            return "shared" if target.read_only else "personal"

        async with self._files.lock(who.tenant), self._shared_lock:
            return await asyncio.to_thread(_writable, work)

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

    @staticmethod
    def _store(tree: FileTree, rule: Upload, archive: Archive) -> None:
        """Build the folder next to its destination, then swap it in by renaming."""
        final = rule.target.parts
        parent = final[:-1]
        private = rule.target.source is Source.SHARED_HOME
        for depth in range(1, len(parent) + 1):
            with contextlib.suppress(SandboxError):
                tree.mkdir(parent[:depth], parents=False, private=private)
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
        old = (*parent, f"{TEMP_PREFIX}{uuid.uuid4().hex}")
        try:
            tree.mkdir(staged, parents=False, private=private)
            for folder in sorted(archive.folders, key=len):
                tree.mkdir((*staged, *folder), parents=False, private=private)
            for relative in archive.files:
                write((*staged, *relative), relative)
            if existing:
                tree.rename(final, old[-1])
            try:
                tree.rename(staged, final[-1])
            except BaseException:
                if existing:
                    tree.rename(old, final[-1])
                raise
        finally:
            for leftover in (staged, old):
                with contextlib.suppress(NotFound):
                    tree.remove(leftover, recursive=True)


def _writable[T](work: Callable[[], T]) -> T:
    try:
        return work()
    except PermissionError:
        raise ReadOnly("the directory is not writable by the service user") from None
