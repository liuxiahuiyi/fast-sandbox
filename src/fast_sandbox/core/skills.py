"""Agent Skills format rules (https://agentskills.io/specification)."""

from __future__ import annotations

import re

from fast_sandbox.core.errors import SkillInvalid

SKILL_FILE = "SKILL.md"
SKILL_SUBDIRS = frozenset({"scripts", "references", "assets"})
MAX_SKILL_MD_BYTES = 1024 * 1024
_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_KEYS = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}


def is_skill_name(name: str) -> bool:
    return len(name) <= 64 and _NAME.fullmatch(name) is not None


def split_frontmatter(content: bytes) -> tuple[str, str]:
    """Return (frontmatter yaml, markdown body)."""
    if len(content) > MAX_SKILL_MD_BYTES:
        raise SkillInvalid("SKILL.md is larger than 1 MiB")
    try:
        text = content.decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError:
        raise SkillInvalid("SKILL.md must be UTF-8 text") from None
    if not text.startswith("---\n"):
        raise SkillInvalid("SKILL.md must start with YAML frontmatter")
    head, sep, body = text[4:].partition("\n---\n")
    if not sep:
        raise SkillInvalid("SKILL.md frontmatter is not closed")
    return head, body


def check_fields(name: str, fields: object, body: str) -> None:
    if not isinstance(fields, dict):
        raise SkillInvalid("SKILL.md frontmatter must be a mapping")
    unknown = sorted(str(k) for k in fields if k not in _KEYS)
    if unknown:
        raise SkillInvalid(f"unknown frontmatter fields: {', '.join(unknown)}")
    if fields.get("name") != name:
        raise SkillInvalid("name must equal the skill directory name")
    if not is_skill_name(name):
        raise SkillInvalid("name must use lowercase letters, digits and single hyphens")
    description = fields.get("description")
    if not isinstance(description, str) or not 1 <= len(description.strip()) <= 1024:
        raise SkillInvalid("description must be 1 to 1024 characters")
    if not body.strip():
        raise SkillInvalid("SKILL.md needs a markdown body")
