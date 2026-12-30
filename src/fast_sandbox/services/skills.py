"""Validate skills and list the shared skills and shared HOME entries."""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from dataclasses import dataclass

import yaml

from fast_sandbox.core import skills as rules
from fast_sandbox.core.errors import SandboxError, SkillInvalid
from fast_sandbox.core.paths import TEMP_PREFIX
from fast_sandbox.ports.files import FileTree, Parts

log = logging.getLogger(__name__)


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
    name = parts[-1]
    try:
        if not rules.is_skill_name(name):
            return "invalid skill name"
        entries = {e.name: e for e in tree.listdir(parts)}
        if rules.SKILL_FILE not in entries or entries[rules.SKILL_FILE].kind != "file":
            return "SKILL.md is missing"
        for entry in entries.values():
            allowed = entry.kind == "dir" and entry.name in rules.SKILL_SUBDIRS
            if entry.name != rules.SKILL_FILE and not allowed:
                return f"unexpected entry: {entry.name}"
        with tree.open_read((*parts, rules.SKILL_FILE)) as handle:
            validate_skill_md(name, handle.read(rules.MAX_SKILL_MD_BYTES + 1))
        return _check_contents(tree, parts, in_scripts=False)
    except SandboxError as error:
        return error.message


def _check_contents(tree: FileTree, parts: Parts, *, in_scripts: bool) -> str | None:
    for entry in tree.listdir(parts):
        path = (*parts, entry.name)
        if entry.kind == "dir":
            scripts = in_scripts or entry.name == "scripts"
            if problem := _check_contents(tree, path, in_scripts=scripts):
                return problem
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
    skill reads its files, so the result is kept until something in the skill changes. Callers
    arriving together wait for one of them to read the files instead of all doing it.
    """

    def __init__(self, skills: FileTree, home: FileTree) -> None:
        self.skills_tree = skills
        self.home_tree = home
        self._checked: dict[str, _Checked] = {}
        self._generation = 0
        self._lock = threading.Lock()

    def invalidate(self) -> None:
        """Forget all results; called after shared content is changed through the server."""
        self._generation += 1
        self._checked = {}

    def shared_skills(self, *, fresh: bool = False) -> set[str]:
        """``fresh`` looks at the files now instead of trusting a recent check."""
        asked = time.monotonic()
        with self._lock:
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
            if generation == self._generation:  # otherwise it may already be stale
                self._checked = checked
        return {name for name, result in checked.items() if result.usable}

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
