"""The file system one tenant sees: its own tree plus the read-only shared content."""

from __future__ import annotations

import contextlib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import BinaryIO

from fast_sandbox.core.access import SHARED, SKILLS, PathRules, Source, Target
from fast_sandbox.core.errors import NotDirectory, NotFound, PathEscape, ReadOnly
from fast_sandbox.core.paths import MAX_DEPTH, RESERVED_NAMES, TEMP_PREFIX
from fast_sandbox.ports.files import Entry, FileTree, Parts
from fast_sandbox.services.tenancy import Directories


@dataclass(frozen=True)
class Location:
    tree: FileTree
    parts: Parts


class TenantView:
    def __init__(self, directories: Directories, home: Parts) -> None:
        self.own = directories.own
        self.home_tree = directories.home
        self.shared = directories.shared
        self.catalog = directories.catalog
        self.home = home
        self._shared_skills = self.catalog.shared_skills()
        self._shared_home = self.catalog.shared_home()
        self.rules = PathRules(
            home=home,
            shared_skills=self._shared_skills,
            shared_home=set(self._shared_home),
        )

    @property
    def shared_skill_names(self) -> set[str]:
        return self._shared_skills

    @property
    def shared_home_names(self) -> set[str]:
        return set(self._shared_home)

    def location(self, target: Target) -> Location:
        """The tree that holds a target the rules have approved."""
        tree = {
            Source.OWN: self.own,
            Source.HOME: self.home_tree,
            Source.SHARED: self.shared,
            Source.SHARED_SKILL: self.catalog.skills_tree,
            Source.SHARED_HOME: self.catalog.home_tree,
        }[target.source]
        return Location(tree, target.parts)

    def locate(self, parts: Parts) -> Location:
        return self.location(self.rules.resolve(parts))

    def is_read_only(self, parts: Parts) -> bool:
        return self.rules.resolve(parts).read_only

    def stat(self, parts: Parts) -> Entry:
        location = self.locate(parts)
        entry = location.tree.stat(location.parts)
        name = parts[-1] if parts else ""
        return Entry(name, entry.kind, entry.size, entry.mtime)

    def open_read(self, parts: Parts) -> BinaryIO:
        location = self.locate(parts)
        return location.tree.open_read(location.parts)

    def listdir(self, parts: Parts) -> list[Entry]:
        location = self.locate(parts)
        entries = {
            e.name: e
            for e in location.tree.listdir(location.parts)
            if not e.name.startswith(TEMP_PREFIX)
        }
        if not parts:
            for name in RESERVED_NAMES:
                entries.pop(name, None)
            entries[SHARED] = Entry(SHARED, "dir", 0, self.shared.stat(()).mtime)
        elif parts == (SKILLS,):
            self._add_shared(entries, parts, self._shared_skills)
        elif parts == self.home:
            self._add_shared(entries, parts, self._shared_home)
        return [entries[name] for name in sorted(entries)]

    def _add_shared(self, entries: dict[str, Entry], parts: Parts, names: Iterable[str]) -> None:
        for name in names:
            # Being replaced by an administrator right now: only this one is missing.
            with contextlib.suppress(NotFound):
                entries[name] = self.stat((*parts, name))

    def walk(
        self, parts: Parts, skipped: list[Parts] | None = None
    ) -> Iterator[tuple[Parts, Entry]]:
        """Depth-first traversal that never follows symbolic links.

        Directories below ``parts`` that cannot be read are added to ``skipped``.
        """
        stack = [parts]
        while stack:
            current = stack.pop()
            try:
                entries = self.listdir(current)
            except NotFound:
                continue
            except (ReadOnly, PathEscape, NotDirectory, PermissionError):
                if current == parts:
                    raise
                if skipped is not None:
                    skipped.append(current)
                continue
            for entry in entries:
                path = (*current, entry.name)
                yield path, entry
            if len(current) + 1 < MAX_DEPTH:
                stack.extend((*current, e.name) for e in reversed(entries) if e.kind == "dir")
