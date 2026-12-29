"""The file system one tenant sees: its own tree plus the read-only shared content."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import BinaryIO

from fast_sandbox.core.access import SHARED, SKILLS, PathRules, Source, Target
from fast_sandbox.core.errors import NotDirectory, NotFound, PathEscape, ReadOnly
from fast_sandbox.core.paths import MAX_DEPTH, RESERVED_NAMES, TEMP_PREFIX
from fast_sandbox.ports.files import Entry, FileTree, Parts
from fast_sandbox.services.skills import Catalog


@dataclass(frozen=True)
class Location:
    tree: FileTree
    parts: Parts


class TenantView:
    def __init__(
        self,
        own: FileTree,
        shared: FileTree | None,
        catalog: Catalog,
        home: Parts,
    ) -> None:
        self.own = own
        self.shared = shared
        self.home = home
        self.catalog = catalog
        self._shared_skills = catalog.shared_skills()
        self._shared_home = catalog.shared_home()
        self.rules = PathRules(
            home=home,
            shared_skills=self._shared_skills,
            shared_home={name: entry.source for name, entry in self._shared_home.items()},
            has_shared=shared is not None,
        )

    @property
    def shared_skill_names(self) -> set[str]:
        return self._shared_skills

    def location(self, target: Target) -> Location:
        """The tree that holds a target the rules have approved."""
        tree = {
            Source.OWN: self.own,
            Source.SHARED: self.shared,
            Source.SHARED_SKILL: self.catalog.skills_tree,
        }.get(target.source)
        if target.source is Source.SHARED_HOME and target.home_index < len(self.catalog.home_trees):
            tree = self.catalog.home_trees[target.home_index]
        if tree is None:
            raise NotFound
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
            entries.pop(SHARED, None)
            if self.shared is not None:
                mtime = self.shared.stat(()).mtime
                entries[SHARED] = Entry(SHARED, "dir", 0, mtime)
        elif parts == (SKILLS,):
            for name in self._shared_skills:
                entries[name] = self.stat((SKILLS, name))
        elif parts == self.home:
            for name in self._shared_home:
                entries[name] = self.stat((*self.home, name))
        return [entries[name] for name in sorted(entries)]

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
