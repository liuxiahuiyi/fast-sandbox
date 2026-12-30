"""File operations shared by the MCP tools and the web UI."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from typing import BinaryIO, TypeVar

from fast_sandbox.core import skills as skill_rules
from fast_sandbox.core.access import SKILLS, Source
from fast_sandbox.core.errors import (
    Conflict,
    EditAmbiguous,
    EditNotFound,
    InvalidArgument,
    NotFound,
    PathEscape,
    QuotaExceeded,
    ReadOnly,
    SandboxError,
    SkillInvalid,
    TooLarge,
)
from fast_sandbox.core.globbing import Glob
from fast_sandbox.core.identity import SCOPE_READ, SCOPE_WRITE, Principal
from fast_sandbox.core.paths import join, printable, split
from fast_sandbox.ports.files import Entry, FileTree, Parts, Written
from fast_sandbox.services.gate import ProjectGate
from fast_sandbox.services.replace import Leftovers, discard
from fast_sandbox.services.skills import check_skill, validate_skill_md
from fast_sandbox.services.tenancy import Layout
from fast_sandbox.services.threads import run_to_completion
from fast_sandbox.services.view import TenantView

T = TypeVar("T")
MAX_GLOB_RESULTS = 5000
MAX_LIST_ENTRIES = 5000
MAX_GREP_MATCHES = 1000
GREP_SECONDS = 10.0
GLOB_SECONDS = 10.0
# Searches walk whole trees in the shared thread pool; these keep them from filling it.
MAX_SEARCHES = 4
MAX_SEARCHES_PER_TENANT = 2
# Reads of one tenant running at once, so that one tenant cannot occupy the whole thread pool.
MAX_READS_PER_TENANT = 4
MAX_LINE_CHARS = 2000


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


@dataclass(frozen=True)
class Match:
    path: str
    line: int
    text: str


@dataclass(frozen=True)
class GlobResult:
    paths: list[str]
    truncated: bool


@dataclass(frozen=True)
class GrepResult:
    matches: list[Match]
    truncated: bool


class FileService:
    def __init__(
        self,
        layout: Layout,
        gate: ProjectGate,
        *,
        read_max_bytes: int,
        write_max_bytes: int,
        storage_max_bytes: int,
        home_max_bytes: int,
        max_files: int = 200_000,
    ) -> None:
        self._layout = layout
        self.gate = gate
        self.read_max_bytes = read_max_bytes
        self.write_max_bytes = write_max_bytes
        self._storage_max = storage_max_bytes
        self._home_max = home_max_bytes
        self._max_files = max_files
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        # Per tenant, by project ("" is the tenant's HOME): when scanned, bytes, entries.
        self._usage: dict[str, dict[str, tuple[float, int, int]]] = {}
        self._generation: defaultdict[str, int] = defaultdict(int)
        # The last successful scan, for when a tree is changing too fast to be scanned.
        self._scanned: dict[tuple[str, str], tuple[int, int]] = {}
        self._reads: defaultdict[str, asyncio.Semaphore] = defaultdict(
            lambda: asyncio.Semaphore(MAX_READS_PER_TENANT)
        )
        self.leftovers = Leftovers()
        self._searches = asyncio.Semaphore(MAX_SEARCHES)
        self._tenant_searches: defaultdict[str, asyncio.Semaphore] = defaultdict(
            lambda: asyncio.Semaphore(MAX_SEARCHES_PER_TENANT)
        )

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

    def require_room(
        self, who: Principal, view: TenantView, source: Source, size: int, added: int = 1
    ) -> None:
        """Whether the caller's project files, or HOME, may grow by ``size`` bytes and
        ``added`` files and folders."""
        bucket, tree, limit = self._quota(who.project, view, source)
        used, entries = self._used(who.tenant, bucket, tree)
        if size > 0 and used + size > limit:
            raise QuotaExceeded("storage quota would be exceeded")
        if added > 0 and entries + added > self._max_files:
            raise QuotaExceeded(f"there may be at most {self._max_files} files and folders")

    def invalidate_usage(self, tenant: str) -> None:
        self._generation[tenant] += 1
        self._usage.pop(tenant, None)

    def forget_project(self, project: str) -> None:
        for buckets in list(self._usage.values()):  # worker threads add tenants
            buckets.pop(project, None)
        for key in [key for key in list(self._scanned) if key[1] == project]:
            self._scanned.pop(key, None)

    def view(self, project: str, tenant: str) -> TenantView:
        return TenantView(self._layout.open(project, tenant), self._layout.home)

    def sweep(self, tenant: str) -> None:
        if self.leftovers.sweep(tenant):
            self.invalidate_usage(tenant)

    async def _read(self, who: Principal, work: Callable[[TenantView], T]) -> T:
        who.require(SCOPE_READ)
        async with self.reading(who.tenant):
            return await self._reading(who, work)

    async def _reading(self, who: Principal, work: Callable[[TenantView], T]) -> T:
        async with self.gate.use(who):  # checked after waiting
            return await run_to_completion(lambda: work(self.view(who.project, who.tenant)))

    async def _search(self, who: Principal, work: Callable[[TenantView], T]) -> T:
        who.require(SCOPE_READ)
        # The tenant's own limits first: a global slot must not wait for one tenant's reads.
        async with self._tenant_searches[who.tenant], self.reading(who.tenant), self._searches:
            return await self._reading(who, work)

    async def _write(self, who: Principal, work: Callable[[TenantView], T]) -> T:
        who.require(SCOPE_WRITE)

        def change() -> T:
            self.sweep(who.tenant)
            return work(self.view(who.project, who.tenant))

        async with self._locks[who.tenant], self.gate.use(who):  # checked after waiting
            return await run_to_completion(change)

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

        return await self._read(who, work)

    async def stat(self, who: Principal, path: str) -> Listing:
        parts = split(path)
        return await self._read(
            who, lambda v: Listing(join(parts), v.stat(parts), v.is_read_only(parts))
        )

    async def open(self, who: Principal, path: str) -> tuple[BinaryIO, Entry]:
        parts = split(path)
        return await self._read(who, lambda v: (v.open_read(parts), v.stat(parts)))

    async def read(self, who: Principal, path: str, offset: int = 0, limit: int = 1000) -> Page:
        if offset < 0 or limit < 1:
            raise InvalidArgument("offset must be at least 0 and limit at least 1")
        parts = split(path)

        def work(view: TenantView) -> Page:
            with view.open_read(parts) as handle:
                data = handle.read(self.read_max_bytes + 1)
            if len(data) > self.read_max_bytes:
                raise TooLarge(f"file is larger than {self.read_max_bytes} bytes")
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

        return await self._read(who, work)

    async def glob(self, who: Principal, pattern: str, path: str | None = None) -> GlobResult:
        base = () if pattern.startswith("/") else split(path or "/")
        matcher = Glob(pattern.lstrip("/"))

        def work(view: TenantView) -> GlobResult:
            _require_dir(view, base)
            deadline = time.monotonic() + GLOB_SECONDS
            found: list[str] = []
            truncated = False
            skipped: list[Parts] = []
            for parts, _ in view.walk(base, skipped):
                if time.monotonic() > deadline or len(found) >= MAX_GLOB_RESULTS:
                    truncated = True
                    break
                if matcher.matches(parts[len(base) :]):
                    found.append(printable(join(parts)))
            return GlobResult(sorted(found), truncated or bool(skipped))

        return await self._search(who, work)

    async def grep(
        self,
        who: Principal,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        """Search for a literal string."""
        if not pattern:
            raise InvalidArgument("pattern must not be empty")
        base = split(path or "/")
        needle = pattern.casefold() if ignore_case else pattern
        matcher = Glob(glob.lstrip("/")) if glob else None

        def selected(parts: Parts) -> bool:
            if matcher is None:
                return True
            relative = parts[len(base) :] or parts[-1:]
            return matcher.matches(relative if glob and "/" in glob else relative[-1:])

        def work(view: TenantView) -> GrepResult:
            deadline = time.monotonic() + GREP_SECONDS
            matches: list[Match] = []
            skipped: list[Parts] = []
            single = view.stat(base).kind == "file"
            files: Iterable[tuple[Parts, Entry]] = (
                [(base, view.stat(base))] if single else view.walk(base, skipped)
            )
            for parts, entry in files:
                if time.monotonic() > deadline:
                    return GrepResult(matches, True)
                if entry.kind != "file" or entry.size > self.read_max_bytes or not selected(parts):
                    continue
                try:
                    with view.open_read(parts) as handle:
                        data = handle.read(self.read_max_bytes)
                except (NotFound, PathEscape, PermissionError, ReadOnly):
                    skipped.append(parts)
                    continue
                if b"\0" in data:
                    continue
                for number, line in enumerate(_lines(data.decode("utf-8", "replace")), 1):
                    if needle in (line.casefold() if ignore_case else line):
                        matches.append(Match(printable(join(parts)), number, line[:MAX_LINE_CHARS]))
                        if len(matches) >= MAX_GREP_MATCHES:
                            return GrepResult(matches, True)
            return GrepResult(matches, bool(skipped))

        return await self._search(who, work)

    async def load(self, who: Principal, path: str) -> tuple[str, str]:
        """The exact text of a file and the version to pass to ``save``."""
        parts = split(path)

        def work(view: TenantView) -> tuple[str, str]:
            data = self._content(view, parts)
            text = None if b"\0" in data else _decode(data)
            if text is None:
                raise InvalidArgument("not a UTF-8 text file")
            return text, hashlib.sha256(data).hexdigest()

        return await self._read(who, work)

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
        if b"\0" in data or _decode(data) is None:
            raise InvalidArgument("content must be UTF-8 text")

        def work(view: TenantView) -> Written:
            view.rules.check_file(parts)
            try:
                current = self._content(view, parts)
            except (NotFound, TooLarge):
                raise Conflict from None
            if hashlib.sha256(current).hexdigest() != version:
                raise Conflict
            return self._store(who, view, parts, [data], True, self.write_max_bytes)

        return await self._write(who, work)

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
        return await self._write(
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

        return await self._write(who, work)

    async def mkdir(self, who: Principal, path: str, parents: bool = False) -> None:
        parts = split(path)

        def work(view: TenantView) -> None:
            target, skill = view.rules.check_directory(parts)
            if skill:
                _require_skill(view, skill)
            location = view.location(target)
            self.require_room(who, view, target.source, 0)
            missing = _missing(location.tree, location.parts)
            try:
                location.tree.mkdir(location.parts, parents=parents)
            except BaseException:  # some of the parents may have been made
                self.invalidate_usage(who.tenant)
                raise
            bucket = self._quota(who.project, view, target.source)[0]
            self._adjust(who.tenant, bucket, 0, missing)

        await self._write(who, work)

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
                    discard(location.tree, location.parts, self.leftovers, who.tenant)
                else:
                    location.tree.remove(location.parts, recursive=recursive)
            except BaseException:  # part of the tree may have been removed
                self.invalidate_usage(who.tenant)
                raise
            if gone and gone.kind == "file":
                bucket = self._quota(who.project, view, target.source)[0]
                self._adjust(who.tenant, bucket, -gone.size, -1)
            else:  # how much a folder held is not known
                self.invalidate_usage(who.tenant)

        await self._write(who, work)

    async def skill_problems(self, who: Principal) -> dict[str, str]:
        """Tenant skills that do not follow the format, with the reason."""

        def work(view: TenantView) -> dict[str, str]:
            problems = {}
            for entry in view.own.listdir((SKILLS,)):
                if entry.name in view.shared_skill_names or entry.kind != "dir":
                    continue
                if problem := check_skill(view.own, (SKILLS, entry.name)):
                    problems[entry.name] = problem
            return problems

        return await self._read(who, work)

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
            content = _collect(chunks, skill_rules.MAX_SKILL_MD_BYTES)
            validate_skill_md(rule.skill_md_of, content)
            chunks = [content]
        location = view.location(target)
        current = None
        with contextlib.suppress(NotFound):
            current = location.tree.stat(location.parts)
        # The file being overwritten stops counting.
        replaced = current.size if current and current.kind == "file" else 0
        bucket, tree, quota = self._quota(who.project, view, target.source)
        used, entries = self._used(who.tenant, bucket, tree)
        added = 0
        if current is None:  # the file, and the folders it needs
            added = 1 + _missing(location.tree, location.parts[:-1])
        if added and entries + added > self._max_files:
            raise QuotaExceeded(f"there may be at most {self._max_files} files and folders")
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
                self.invalidate_usage(who.tenant)
        self._adjust(who.tenant, bucket, written.size - replaced, added)
        return written

    def _adjust(self, tenant: str, bucket: str, size: int, entries: int) -> None:
        """Apply a change made here to the cached counts, instead of scanning again."""
        # A command of this tenant may have finished meanwhile and dropped the cached value.
        # Through one reference: the entry can be dropped by another thread at any moment.
        buckets = self._usage.get(tenant, {})
        if cached := buckets.get(bucket):
            buckets[bucket] = (cached[0], cached[1] + size, cached[2] + entries)

    def _quota(self, project: str, view: TenantView, source: Source) -> tuple[str, FileTree, int]:
        """The usage bucket, the tree it measures and its limit."""
        if source is Source.HOME:
            return "", view.home_tree, self._home_max
        return project, view.own, self._storage_max

    def _used(self, tenant: str, bucket: str, tree: FileTree) -> tuple[int, int]:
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


def _lines(text: str) -> Iterator[str]:
    """``text.split("\\n")`` one line at a time, without holding all of them."""
    start = 0
    while (end := text.find("\n", start)) >= 0:
        yield text[start:end]
        start = end + 1
    yield text[start:]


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


def _require_skill(view: TenantView, name: str) -> None:
    try:
        view.stat((SKILLS, name, skill_rules.SKILL_FILE))
    except NotFound:
        raise SkillInvalid("write SKILL.md before adding other files") from None


def _require_dir(view: TenantView, parts: Parts) -> None:
    if view.stat(parts).kind != "dir":
        raise InvalidArgument("path must be a directory")


def _collect(chunks: Iterable[bytes], limit: int) -> bytes:
    data = bytearray()
    for chunk in chunks:
        data += chunk
        if len(data) > limit:
            raise TooLarge("SKILL.md is larger than 1 MiB")
    return bytes(data)


def _decode(data: bytes) -> str | None:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None
