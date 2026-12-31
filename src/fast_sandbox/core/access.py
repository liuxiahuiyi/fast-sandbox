"""Which content a virtual path refers to and what may be done with it.

Every path rule lives here. The rules are pure: they never touch the file system. Symbolic
link protection is separate and enforced by the file system adapter when a path is opened.
"""

from __future__ import annotations

from collections.abc import Set
from dataclasses import dataclass
from enum import Enum

from fast_sandbox.core import skills
from fast_sandbox.core.errors import (
    InvalidArgument,
    InvalidName,
    IsDirectory,
    NotFound,
    PermissionDenied,
    Protected,
    ReadOnly,
    SkillInvalid,
    SkillLayout,
)
from fast_sandbox.core.paths import RESERVED_NAMES, TEMP_PREFIX, Parts

SKILLS = "skills"
SHARED = "shared"
TMP = "tmp"


class Source(Enum):
    OWN = "own"  # the tenant's tree in the project
    HOME = "home"  # the tenant's HOME, the same in every project
    SHARED = "shared"  # the project's shared directory
    SHARED_SKILL = "shared_skill"
    SHARED_HOME = "shared_home"


@dataclass(frozen=True)
class Target:
    source: Source
    parts: Parts  # relative to the source's root

    @property
    def read_only(self) -> bool:
        return self.source not in (Source.OWN, Source.HOME)


@dataclass(frozen=True)
class FileWrite:
    """What has to hold for a file to be written."""

    requires_skill: str | None = None  # this skill must already exist
    skill_md_of: str | None = None  # the content must be a valid SKILL.md of this skill
    executable: bool = False


@dataclass(frozen=True)
class Upload:
    """Where an uploaded folder (or shared HOME file) goes and what it has to satisfy."""

    target: Target  # the folder or file to create or replace
    skill: str | None = None  # the upload is this whole skill and must be valid
    requires_skill: str | None = None  # this skill must already exist
    path: Parts = ()  # virtual path of the uploaded folder or file

    def is_script(self, relative: Parts) -> bool:
        """Whether an uploaded file ends up below a skill's scripts/ directory."""
        full = (*self.path, *relative)
        return len(full) > 3 and full[0] == SKILLS and full[2] == "scripts"


@dataclass(frozen=True)
class PathRules:
    """The rules for one tenant, given which shared content currently exists."""

    home: Parts
    shared_skills: Set[str]
    shared_home: Set[str]

    def resolve(self, parts: Parts) -> Target:
        """Where a path is read from. Raises ``NotFound`` for reserved names."""
        if parts and parts[0] in RESERVED_NAMES:
            raise NotFound
        if parts and parts[0] == SHARED:
            return Target(Source.SHARED, parts[1:])
        if len(parts) >= 2 and parts[0] == SKILLS and parts[1] in self.shared_skills:
            return Target(Source.SHARED_SKILL, parts[1:])
        depth = len(self.home)
        if parts[:depth] == self.home:
            if len(parts) > depth and parts[depth] in self.shared_home:
                return Target(Source.SHARED_HOME, parts[depth:])
            return Target(Source.HOME, parts[depth:])
        return Target(Source.OWN, parts)

    def writable(self, parts: Parts) -> Target:
        """Where a path is written to. Only the tenant's own content qualifies."""
        if parts and parts[0] in RESERVED_NAMES:
            raise InvalidName
        if parts and parts[0] == SHARED:
            raise ReadOnly
        target = self.resolve(parts)
        if target.read_only:
            raise ReadOnly
        if parts and parts[-1].startswith(TEMP_PREFIX):
            raise InvalidName
        return target

    def is_required_directory(self, parts: Parts) -> bool:
        """The root, /skills, /tmp, and HOME with its parents."""
        return not parts or parts in ((SKILLS,), (TMP,)) or parts == self.home[: len(parts)]

    def check_delete(self, parts: Parts) -> Target:
        if self.is_required_directory(parts):
            raise Protected
        target = self.writable(parts)
        if len(parts) == 3 and parts[0] == SKILLS and parts[2] == skills.SKILL_FILE:
            raise SkillInvalid("SKILL.md cannot be removed; delete the skill directory")
        return target

    def check_file(self, parts: Parts) -> tuple[Target, FileWrite]:
        if self.is_required_directory(parts):
            raise IsDirectory
        return self.writable(parts), self._file_rules(parts)

    def check_shared_file(
        self, parent: Parts, name: str, *, admin: bool, project_admin: bool
    ) -> tuple[Target, FileWrite]:
        """Uploading one file into shared content. It has to satisfy the same skill rules as a
        file of the caller's own, and needs the rights that uploading a folder there needs.
        """
        final = (*parent, name)
        self._require_shared_rights(parent, admin=admin, project_admin=project_admin)
        self._require_uploadable(final)
        return self._shared_target(parent, final), self._file_rules(final)

    def _file_rules(self, parts: Parts) -> FileWrite:
        if parts[0] != SKILLS:
            return FileWrite()
        if len(parts) == 2:
            raise SkillLayout("/skills may only contain skill directories")
        name = parts[1]
        if not skills.is_skill_name(name):
            raise SkillInvalid("skill names use lowercase letters, digits and single hyphens")
        if parts[2] == skills.SKILL_FILE:
            if len(parts) != 3:
                raise SkillLayout("SKILL.md must be a file")
            return FileWrite(skill_md_of=name)
        if parts[2] not in skills.SKILL_SUBDIRS or len(parts) == 3:
            raise SkillLayout("a skill contains SKILL.md, scripts/, references/ and assets/")
        return FileWrite(requires_skill=name, executable=parts[2] == "scripts")

    def check_directory(self, parts: Parts) -> tuple[Target, str | None]:
        """Return the target and the skill that must already exist, if any."""
        return self.writable(parts), self._directory_rules(parts)

    def check_shared_directory(
        self, parts: Parts, *, admin: bool, project_admin: bool
    ) -> tuple[Target, str | None]:
        """Creating a folder in shared content, with the same rights as uploading there and the
        same skill rules as for a folder of the caller's own.
        """
        parent = parts[:-1]
        self._require_shared_rights(parent, admin=admin, project_admin=project_admin)
        self._require_uploadable(parts)
        return self._shared_target(parent, parts), self._directory_rules(parts)

    def _directory_rules(self, parts: Parts) -> str | None:
        if not parts or parts[0] != SKILLS or len(parts) == 1:
            return None
        if len(parts) == 2:
            raise SkillLayout("create a skill by writing /skills/<name>/SKILL.md")
        if parts[2] not in skills.SKILL_SUBDIRS:
            raise SkillLayout("a skill contains SKILL.md, scripts/, references/ and assets/")
        return parts[1]

    def check_upload(
        self,
        scope: str,
        parent: Parts,
        name: str,
        *,
        is_file: bool,
        admin: bool,
        project_admin: bool,
    ) -> Upload:
        """Uploading ``name`` into ``parent``, in the caller's tree or in shared content.

        The shared directory and skills of a project need a project administrator, the shared
        HOME, which every project sees, a system administrator (``admin``).
        """
        if scope not in ("personal", "shared"):
            raise InvalidArgument('scope must be "personal" or "shared"')
        final = (*parent, name)
        if scope == "shared":
            self._require_shared_rights(parent, admin=admin, project_admin=project_admin)
        self._require_uploadable(final)
        if is_file and not (scope == "shared" and parent == self.home):
            raise InvalidArgument("the archive must contain one folder")
        personal = scope == "personal"
        target = self.writable(final) if personal else self._shared_target(parent, final)
        if final[0] != SKILLS:
            return Upload(target, path=final)
        if not skills.is_skill_name(final[1]):
            raise SkillInvalid("skill names use lowercase letters, digits and single hyphens")
        if len(final) == 2:
            return Upload(target, skill=final[1], path=final)
        if final[2] not in skills.SKILL_SUBDIRS:
            raise SkillLayout("a skill contains SKILL.md, scripts/, references/ and assets/")
        return Upload(target, requires_skill=final[1], path=final)

    def _require_shared_rights(self, parent: Parts, *, admin: bool, project_admin: bool) -> None:
        in_home = parent[: len(self.home)] == self.home
        if not (admin or (project_admin and not in_home)):
            raise PermissionDenied("only administrators may change this shared content")

    def _require_uploadable(self, final: Parts) -> None:
        if self.is_required_directory(final) or final == (SHARED,) or final[0] in RESERVED_NAMES:
            raise Protected
        if any(part.startswith(TEMP_PREFIX) for part in final):
            raise InvalidName

    def _shared_target(self, parent: Parts, final: Parts) -> Target:
        """Where ``final``, uploaded into ``parent``, is stored in shared content."""
        if final[0] == SHARED:
            return Target(Source.SHARED, final[1:])
        if final[0] == SKILLS:
            return Target(Source.SHARED_SKILL, final[1:])
        depth = len(self.home)
        if parent[:depth] != self.home:
            raise InvalidArgument("shared uploads go to /shared, /skills or HOME")
        if parent != self.home and final[depth] not in self.shared_home:
            raise NotFound(f"no shared HOME entry: {final[depth]}")
        return Target(Source.SHARED_HOME, final[depth:])

    def check_remove(self, parts: Parts, *, admin: bool, project_admin: bool) -> Target:
        """Removing what the caller sees at ``parts``; shared content needs an administrator."""
        if parts and parts[0] in RESERVED_NAMES:
            raise NotFound
        if self.is_required_directory(parts) or parts == (SHARED,):
            raise Protected
        target = self.resolve(parts)
        if not target.read_only:
            return self.check_delete(parts)
        if not (admin or (project_admin and target.source is not Source.SHARED_HOME)):
            raise ReadOnly
        if target.source is Source.SHARED_SKILL and target.parts[1:] == (skills.SKILL_FILE,):
            raise SkillInvalid("SKILL.md cannot be removed; delete the skill directory")
        return target
