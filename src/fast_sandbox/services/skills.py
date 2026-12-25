"""Validate skills and list the shared skills and shared HOME entries."""

from __future__ import annotations

import logging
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
    except yaml.YAMLError:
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
    source: int  # index of the shared tree that provides it
    kind: str  # "dir" | "file"


class Catalog:
    """The shared content that shadows same-named tenant content. Rescanned on every call."""

    def __init__(self, skills: FileTree | None, homes: tuple[FileTree, ...]) -> None:
        self.skills_tree = skills
        self.home_trees = homes

    def shared_skills(self) -> set[str]:
        if self.skills_tree is None:
            return set()
        found = set()
        for entry in self.skills_tree.listdir(()):
            if entry.kind != "dir" or entry.name.startswith(TEMP_PREFIX):
                continue
            if problem := check_skill(self.skills_tree, (entry.name,)):
                log.warning("shared skill %r is skipped: %s", entry.name, problem)
            else:
                found.add(entry.name)
        return found

    def shared_home(self) -> dict[str, SharedEntry]:
        found: dict[str, SharedEntry] = {}
        for index, tree in enumerate(self.home_trees):
            for entry in tree.listdir(()):
                if entry.kind in ("dir", "file") and not entry.name.startswith(TEMP_PREFIX):
                    found.setdefault(entry.name, SharedEntry(entry.name, index, entry.kind))
        return found
