"""Validate skills and list the shared skills and shared HOME entries."""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import yaml

from fast_sandbox.core import skills as rules
from fast_sandbox.core.errors import NotFound, SandboxError, SkillInvalid
from fast_sandbox.core.paths import MAX_DEPTH, TEMP_PREFIX, printable
from fast_sandbox.ports.files import Entry, FileTree, Parts

log = logging.getLogger(__name__)


def require_skill_md(stat: Callable[[Parts], object], skill: Parts, advice: str) -> None:
    """Refuse to add to a skill, the folder ``skill``, that has no SKILL.md yet."""
    try:
        stat((*skill, rules.SKILL_FILE))
    except NotFound:
        raise SkillInvalid(advice) from None


def validate_skill_md(name: str, content: bytes) -> None:
    head, body = rules.split_frontmatter(content)
    try:
        fields = yaml.safe_load(head)
    # PyYAML also raises ValueError (impossible dates), RecursionError (deep nesting) and others.
    except Exception:
        raise SkillInvalid("SKILL.md frontmatter is not valid YAML") from None
    rules.check_fields(name, fields, body)


def check_skill(tree: FileTree, parts: Parts) -> str | None:
    """Return why the directory at ``parts`` is not a usable skill, or None."""
    problem = _problem(tree, parts)
    # It can name a file whose name is not valid UTF-8, which cannot be sent or printed as is.
    return printable(problem) if problem else None


def _problem(tree: FileTree, parts: Parts) -> str | None:
    name = parts[-1]
    try:
        if not rules.is_skill_name(name):
            return "invalid skill name"
        entries = {e.name: e for e in _content(tree, parts)}
        if rules.SKILL_FILE not in entries or entries[rules.SKILL_FILE].kind != "file":
            return "SKILL.md is missing"
        for entry in entries.values():
            allowed = entry.kind == "dir" and entry.name in rules.SKILL_SUBDIRS
            if entry.name != rules.SKILL_FILE and not allowed:
                return f"unexpected entry: {entry.name}"
        with tree.open_read((*parts, rules.SKILL_FILE)) as handle:
            validate_skill_md(name, handle.read(rules.MAX_SKILL_MD_BYTES + 1))
        return _check_contents(tree, parts)
    except SandboxError as error:
        return error.message


def _content(tree: FileTree, parts: Parts) -> list[Entry]:
    """What is in a folder of a skill. Files the server is still writing are not: a skill must
    not disappear for everyone while something is uploaded or saved into it.
    """
    return [e for e in tree.listdir(parts) if not e.name.startswith(TEMP_PREFIX)]


def _check_contents(tree: FileTree, skill: Parts) -> str | None:
    """Iterative and limited in depth: a command can nest folders without end."""
    pending = [(skill, False)]  # folder, and whether it is inside scripts/
    while pending:
        parts, in_scripts = pending.pop()
        for entry in _content(tree, parts):
            path = (*parts, entry.name)
            if entry.kind == "dir":
                if len(path) >= MAX_DEPTH:
                    return f"folders are nested deeper than {MAX_DEPTH} levels"
                # Only the skill's own scripts/: a folder of that name further down is data,
                # and files written there are not made executable.
                pending.append((path, in_scripts or (parts == skill and entry.name == "scripts")))
            elif entry.kind != "file":
                return f"symbolic link or special file: {entry.name}"
            elif in_scripts and not tree.is_executable(path):
                return f"script is not executable: {entry.name}"
    return None


@dataclass(frozen=True)
class SharedEntry:
    name: str
    kind: str  # "dir" | "file"


# How long a shared skill is trusted before its files are looked at again.
RECHECK_SECONDS = 5.0


@dataclass(frozen=True)
class _Checked:
    stamp: tuple[float, int]  # of the skill directory itself
    signature: int  # of everything inside it
    usable: bool
    looked: float  # when reading the files started
    at: float  # when it finished


class Catalog:
    """The shared content that shadows same-named tenant content.

    Names are listed on every call, so added and removed skills are seen at once. Validating a
    skill reads its files, so the result is kept until something in the skill changes. While one
    caller reads the files, others get the previous result instead of holding a thread.
    """

    def __init__(self, skills: FileTree, home: FileTree) -> None:
        self.skills_tree = skills
        self.home_tree = home
        self._checked: dict[str, _Checked] = {}
        self._generation = 0
        self._lock = threading.Lock()
        self._known: frozenset[str] | None = None  # the last complete result

    def invalidate(self) -> None:
        """Forget all results; called after shared content is changed through the server."""
        self._generation += 1
        self._checked = {}

    def shared_skills(self, *, fresh: bool = False) -> set[str]:
        """``fresh`` looks at the files now instead of trusting a recent check."""
        asked = time.monotonic()
        known = self._known
        if not self._lock.acquire(blocking=fresh or known is None):
            names = (e.name for e in self.skills_tree.listdir(()))
            return {name for name in names if name in (known or ())}
        try:
            generation = self._generation
            checked: dict[str, _Checked] = {}
            for entry in self.skills_tree.listdir(()):
                if entry.kind != "dir" or entry.name.startswith(TEMP_PREFIX):
                    continue
                with contextlib.suppress(SandboxError):  # removed while being looked at
                    stamp = (entry.mtime, entry.size)
                    checked[entry.name] = self._check(
                        self.skills_tree, entry.name, stamp, asked if fresh else None
                    )
            usable = {name for name, result in checked.items() if result.usable}
            if generation == self._generation:  # otherwise it may already be stale
                self._checked = checked
                self._known = frozenset(usable)
            return usable
        finally:
            self._lock.release()

    def _check(
        self, tree: FileTree, name: str, stamp: tuple[float, int], since: float | None
    ) -> _Checked:
        """``since``: the files must have been read after this moment."""
        known = self._checked.get(name)
        now = time.monotonic()
        if known and known.stamp == stamp:
            recent = now - known.at < RECHECK_SECONDS
            if recent if since is None else known.looked >= since:
                return known
        signature = tree.signature((name,))
        if known and known.signature == signature:
            return _Checked(stamp, signature, known.usable, now, time.monotonic())
        if problem := check_skill(tree, (name,)):
            log.warning("shared skill %r is skipped: %s", name, problem)
        return _Checked(stamp, signature, not problem, now, time.monotonic())

    def shared_home(self) -> dict[str, SharedEntry]:
        return {
            entry.name: SharedEntry(entry.name, entry.kind)
            for entry in self.home_tree.listdir(())
            if entry.kind in ("dir", "file") and not entry.name.startswith(TEMP_PREFIX)
        }
