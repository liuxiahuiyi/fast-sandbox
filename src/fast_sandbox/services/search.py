"""Finding files by name and by content."""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import TypeVar

from fast_sandbox.core.errors import InvalidArgument, NotFound, PathEscape, ReadOnly, TooLarge
from fast_sandbox.core.globbing import Glob
from fast_sandbox.core.identity import SCOPE_READ, Principal
from fast_sandbox.core.paths import join, printable, split
from fast_sandbox.ports.files import Entry, Parts
from fast_sandbox.services.view import TenantView
from fast_sandbox.services.workspace import Workspace

T = TypeVar("T")
MAX_GLOB_RESULTS = 5000
MAX_GREP_MATCHES = 1000
GREP_SECONDS = 10.0
GLOB_SECONDS = 10.0
# Searches walk whole trees in the shared thread pool; these keep them from filling it.
MAX_SEARCHES = 4
MAX_SEARCHES_PER_TENANT = 2
MAX_LINE_CHARS = 2000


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


class SearchService:
    def __init__(self, workspace: Workspace, *, read_max_bytes: int) -> None:
        self._workspace = workspace
        self.read_max_bytes = read_max_bytes
        self._searches = asyncio.Semaphore(MAX_SEARCHES)
        self._tenant_searches: defaultdict[str, asyncio.Semaphore] = defaultdict(
            lambda: asyncio.Semaphore(MAX_SEARCHES_PER_TENANT)
        )

    async def _search(self, who: Principal, work: Callable[[TenantView], T]) -> T:
        who.require(SCOPE_READ)
        # The tenant's own limits first: a global slot must not wait for one tenant's reads.
        async with (
            self._tenant_searches[who.tenant],
            self._workspace.reading(who.tenant),
            self._searches,
        ):
            return await self._workspace.reading_held(who, work)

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
            if single and view.stat(base).size > self.read_max_bytes:
                raise TooLarge(f"file is larger than {self.read_max_bytes} bytes; use execute")
            files: Iterable[tuple[Parts, Entry]] = (
                [(base, view.stat(base))] if single else view.walk(base, skipped)
            )
            for parts, entry in files:
                if time.monotonic() > deadline:
                    return GrepResult(matches, True)
                if entry.kind != "file" or not selected(parts):
                    continue
                if entry.size > self.read_max_bytes:  # not searched, and said so
                    skipped.append(parts)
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


def _lines(text: str) -> Iterator[str]:
    """``text.split("\\n")`` one line at a time, without holding all of them."""
    start = 0
    while (end := text.find("\n", start)) >= 0:
        yield text[start:end]
        start = end + 1
    yield text[start:]


def _require_dir(view: TenantView, parts: Parts) -> None:
    if view.stat(parts).kind != "dir":
        raise InvalidArgument("path must be a directory")
