"""Single files and folders: list, read, write, edit and delete."""

from __future__ import annotations

import contextlib
import hashlib
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import BinaryIO

from fast_sandbox.core import skills as skill_rules
from fast_sandbox.core.access import SKILLS
from fast_sandbox.core.errors import (
    Conflict,
    EditAmbiguous,
    EditNotFound,
    InvalidArgument,
    NotFound,
    QuotaExceeded,
    SandboxError,
    SkillInvalid,
    TooLarge,
)
from fast_sandbox.core.identity import Principal
from fast_sandbox.core.paths import join, printable, split
from fast_sandbox.ports.files import Entry, FileTree, Parts, Written
from fast_sandbox.services.replace import discard
from fast_sandbox.services.skills import check_skill, validate_skill_md
from fast_sandbox.services.view import TenantView
from fast_sandbox.services.workspace import Workspace

MAX_LIST_ENTRIES = 5000


@dataclass(frozen=True)
class Listing:
    path: str
    entry: Entry
    read_only: bool


class Listed(list[Listing]):
    """A directory listing, cut after ``MAX_LIST_ENTRIES``."""

    truncated = False


@dataclass(frozen=True)
class Page:
    text: str
    first_line: int  # 1-based
    total_lines: int
    binary: bool
    size: int


class FileService:
    def __init__(self, workspace: Workspace, *, read_max_bytes: int, write_max_bytes: int) -> None:
        self.workspace = workspace
        self.read_max_bytes = read_max_bytes
        self.write_max_bytes = write_max_bytes

    @property
    def home(self) -> str:
        """The HOME path inside sandboxes."""
        return self.workspace.home

    # -- reading ---------------------------------------------------------------

    async def ls(self, who: Principal, path: str) -> Listed:
        parts = split(path)

        def work(view: TenantView) -> Listed:
            entries = view.listdir(parts)
            listed = Listed(
                Listing(
                    printable(join((*parts, e.name))),
                    replace(e, name=printable(e.name)),
                    view.is_read_only((*parts, e.name)),
                )
                for e in entries[:MAX_LIST_ENTRIES]
            )
            listed.truncated = len(entries) > MAX_LIST_ENTRIES
            return listed

        return await self.workspace.read(who, work)

    async def stat(self, who: Principal, path: str) -> Listing:
        parts = split(path)
        return await self.workspace.read(
            who, lambda v: Listing(join(parts), v.stat(parts), v.is_read_only(parts))
        )

    async def open(self, who: Principal, path: str) -> tuple[BinaryIO, Entry]:
        parts = split(path)
        return await self.workspace.read(who, lambda v: (v.open_read(parts), v.stat(parts)))

    async def read(self, who: Principal, path: str, offset: int = 0, limit: int = 1000) -> Page:
        if offset < 0 or limit < 1:
            raise InvalidArgument("offset must be at least 0 and limit at least 1")
        parts = split(path)

        def work(view: TenantView) -> Page:
            data = self._content(view, parts)
            text = None if b"\0" in data else _decode(data)
            if text is None:
                return Page("", 0, 0, True, len(data))
            lines = text.split("\n")
            if lines and lines[-1] == "":
                lines.pop()
            if lines and offset >= len(lines):
                raise InvalidArgument(f"offset is past the end of the file ({len(lines)} lines)")
            chosen = lines[offset : offset + limit]
            return Page("\n".join(chosen), offset + 1, len(lines), False, len(data))

        return await self.workspace.read(who, work)

    async def load(self, who: Principal, path: str) -> tuple[str, str]:
        """The exact text of a file and the version to pass to ``save``."""
        parts = split(path)

        def work(view: TenantView) -> tuple[str, str]:
            data = self._content(view, parts)
            text = None if b"\0" in data else _decode(data)
            if text is None:
                raise InvalidArgument("not a UTF-8 text file")
            return text, hashlib.sha256(data).hexdigest()

        return await self.workspace.read(who, work)

    def _content(self, view: TenantView, parts: Parts) -> bytes:
        with view.open_read(parts) as handle:
            data = handle.read(self.read_max_bytes + 1)
        if len(data) > self.read_max_bytes:
            raise TooLarge(f"file is larger than {self.read_max_bytes} bytes")
        return data

    # -- writing ---------------------------------------------------------------

    async def save(self, who: Principal, path: str, data: bytes, version: str) -> Written:
        """Replace an existing text file, unless it changed since ``load``."""
        parts = split(path)
        require_text(data)

        def work(view: TenantView) -> Written:
            target, _ = view.rules.check_file(parts)
            location = view.location(target)
            require_unchanged(location.tree, location.parts, version, self.read_max_bytes)
            return self._store(who, view, parts, [data], True, self.write_max_bytes)

        return await self.workspace.write(who, work)

    async def write(
        self,
        who: Principal,
        path: str,
        chunks: Iterable[bytes],
        *,
        overwrite: bool = True,
        max_bytes: int | None = None,
    ) -> Written:
        parts = split(path)
        limit = max_bytes or self.write_max_bytes
        return await self.workspace.write(
            who, lambda v: self._store(who, v, parts, chunks, overwrite, limit)
        )

    async def edit(
        self, who: Principal, path: str, old: str, new: str, replace_all: bool = False
    ) -> tuple[int, Written]:
        if not old:
            raise InvalidArgument("old_string must not be empty")
        if old == new:
            raise InvalidArgument("new_string must differ from old_string")
        parts = split(path)

        def work(view: TenantView) -> tuple[int, Written]:
            view.rules.writable(parts)
            with view.open_read(parts) as handle:
                data = handle.read(self.write_max_bytes + 1)
            if len(data) > self.write_max_bytes:
                raise TooLarge
            text = None if b"\0" in data else _decode(data)
            if text is None:
                raise InvalidArgument("cannot edit a binary file")
            count = text.count(old)
            if count == 0:
                raise EditNotFound
            if count > 1 and not replace_all:
                raise EditAmbiguous
            try:
                grown = count * (len(new.encode("utf-8")) - len(old.encode("utf-8")))
            except UnicodeEncodeError:
                raise InvalidArgument("new_string is not valid Unicode") from None
            # Checked first: many matches of a long replacement would not fit in memory.
            if len(data) + grown > self.write_max_bytes:
                raise TooLarge(f"the result is larger than {self.write_max_bytes} bytes")
            result = text.replace(old, new).encode("utf-8")
            written = self._store(who, view, parts, [result], True, self.write_max_bytes)
            return count, written

        return await self.workspace.write(who, work)

    async def mkdir(self, who: Principal, path: str, parents: bool = False) -> None:
        parts = split(path)

        def work(view: TenantView) -> None:
            target, skill = view.rules.check_directory(parts)
            if skill:
                _require_skill(view, skill)
            location = view.location(target)
            missing = _missing(location.tree, location.parts)  # all the folders it will make
            self.workspace.usage.require_room(who, view, target.source, 0, missing)
            try:
                location.tree.mkdir(location.parts, parents=parents)
            except BaseException:  # some of the parents may have been made
                self.workspace.usage.invalidate(who.tenant)
                raise
            bucket = self.workspace.usage.quota(who.project, view, target.source)[0]
            self.workspace.usage.adjust(who.tenant, bucket, 0, missing)

        await self.workspace.write(who, work)

    async def delete(self, who: Principal, path: str, recursive: bool = True) -> None:
        parts = split(path)

        def work(view: TenantView) -> None:
            target = view.rules.check_delete(parts)
            location = view.location(target)
            gone = None
            with contextlib.suppress(SandboxError):
                gone = location.tree.stat(location.parts)
            try:
                if recursive and gone and gone.kind == "dir":
                    discard(location.tree, location.parts, self.workspace.leftovers, who.tenant)
                else:
                    location.tree.remove(location.parts, recursive=recursive)
            except BaseException:  # part of the tree may have been removed
                self.workspace.usage.invalidate(who.tenant)
                raise
            if gone and gone.kind == "file":
                bucket = self.workspace.usage.quota(who.project, view, target.source)[0]
                self.workspace.usage.adjust(who.tenant, bucket, -gone.size, -1)
            else:  # how much a folder held is not known
                self.workspace.usage.invalidate(who.tenant)

        await self.workspace.write(who, work)

    async def skill_problems(self, who: Principal) -> dict[str, str]:
        """Tenant skills that do not follow the format, with the reason."""

        def work(view: TenantView) -> dict[str, str]:
            problems = {}
            for entry in view.own.listdir((SKILLS,)):
                if entry.name in view.shared_skill_names or entry.kind != "dir":
                    continue
                if problem := check_skill(view.own, (SKILLS, entry.name)):
                    problems[printable(entry.name)] = problem  # as it is listed
            return problems

        return await self.workspace.read(who, work)

    # -- helpers ---------------------------------------------------------------

    def _store(
        self,
        who: Principal,
        view: TenantView,
        parts: Parts,
        chunks: Iterable[bytes],
        overwrite: bool,
        limit: int,
    ) -> Written:
        target, rule = view.rules.check_file(parts)
        if rule.requires_skill:
            _require_skill(view, rule.requires_skill)
        if rule.skill_md_of:
            content = collect_skill_md(chunks)
            validate_skill_md(rule.skill_md_of, content)
            chunks = [content]
        location = view.location(target)
        current = None
        with contextlib.suppress(NotFound):
            current = location.tree.stat(location.parts)
        # The file being overwritten stops counting.
        replaced = current.size if current and current.kind == "file" else 0
        bucket, tree, quota = self.workspace.usage.quota(who.project, view, target.source)
        used, entries = self.workspace.usage.used(who.tenant, bucket, tree)
        added = 0
        if current is None:  # the file, and the folders it needs
            added = 1 + _missing(location.tree, location.parts[:-1])
        if added and entries + added > self.workspace.usage.max_files:
            raise QuotaExceeded(
                f"there may be at most {self.workspace.usage.max_files} files and folders"
            )
        room = quota - used + replaced
        if room <= 0:
            raise QuotaExceeded("storage quota is used up")
        done = False
        try:
            written = location.tree.write(
                location.parts,
                chunks,
                overwrite=overwrite,
                executable=rule.executable,
                max_bytes=min(limit, room),
            )
            done = True
        except TooLarge:
            if room < limit:
                raise QuotaExceeded("storage quota would be exceeded") from None
            raise TooLarge(f"content is larger than {limit} bytes") from None
        finally:
            if not done:  # parent folders may have been made before the failure
                self.workspace.usage.invalidate(who.tenant)
        self.workspace.usage.adjust(who.tenant, bucket, written.size - replaced, added)
        return written


def _require_skill(view: TenantView, name: str) -> None:
    try:
        view.stat((SKILLS, name, skill_rules.SKILL_FILE))
    except NotFound:
        raise SkillInvalid("write SKILL.md before adding other files") from None


def _missing(tree: FileTree, parts: Parts) -> int:
    """How many of the folders along ``parts``, and the entry itself, do not exist."""
    missing = 0
    for depth in range(len(parts), 0, -1):
        try:
            tree.stat(parts[:depth])
        except NotFound:
            missing += 1
        except SandboxError:  # the operation itself will report it
            break
        else:
            break
    return missing


def require_text(data: bytes) -> None:
    if b"\0" in data or _decode(data) is None:
        raise InvalidArgument("content must be UTF-8 text")


def require_unchanged(tree: FileTree, parts: Parts, version: str, max_bytes: int) -> None:
    """``Conflict`` unless the file still has the content that ``version`` is the hash of."""
    try:
        with tree.open_read(parts) as handle:
            current = handle.read(max_bytes + 1)
    except NotFound:
        raise Conflict from None
    if len(current) > max_bytes or hashlib.sha256(current).hexdigest() != version:
        raise Conflict


def collect_skill_md(chunks: Iterable[bytes]) -> bytes:
    data = bytearray()
    for chunk in chunks:
        data += chunk
        if len(data) > skill_rules.MAX_SKILL_MD_BYTES:
            raise TooLarge("SKILL.md is larger than 1 MiB")
    return bytes(data)


def _decode(data: bytes) -> str | None:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None
