"""Where the files of projects and tenants are, and how they are created.

<workspace_root>/<project>/tenants/<tenant>/   the sandbox root of a tenant in a project
<workspace_root>/<project>/shared/             the project's shared directory
<workspace_root>/<project>/shared_skills/      the project's shared skills
<workspace_root>/_trash/                       projects being erased
<tenant_home_root>/tenants/<tenant>/           the HOME of a tenant, in every project
<tenant_home_root>/shared_home/                HOME entries shared by everyone
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass

from fast_sandbox.core.access import SHARED, SKILLS, TMP
from fast_sandbox.core.errors import NotFound, SandboxError
from fast_sandbox.core.paths import RESERVED_NAMES
from fast_sandbox.ports.files import FileTree, OpenTree, Parts
from fast_sandbox.services.skills import Catalog

TENANTS = "tenants"
SHARED_SKILLS = "shared_skills"
SHARED_HOME = "shared_home"
TRASH = "_trash"  # not a valid project name
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Directories:
    """What one tenant sees in one project."""

    own: FileTree
    home: FileTree
    shared: FileTree
    catalog: Catalog


class Layout:
    def __init__(
        self, workspace: FileTree, homes: FileTree, open_tree: OpenTree, home: Parts
    ) -> None:
        """``home`` is the service user's HOME as path components."""
        if not home or home[0] in {*RESERVED_NAMES, SKILLS, SHARED, TMP}:
            raise ValueError(f"HOME /{'/'.join(home)} collides with a sandbox directory")
        self.home = home
        self._workspace = workspace
        self._homes = homes
        self._open = open_tree
        self._catalogs: dict[str, Catalog] = {}
        homes.ensure_dir((TENANTS,), 0o700)
        homes.ensure_dir((SHARED_HOME,), 0o700)
        self.shared_home = open_tree(f"{homes.root}/{SHARED_HOME}")

    def create_project(self, project: str) -> None:
        for name in (TENANTS, SHARED, SHARED_SKILLS):
            self._workspace.ensure_dir((project, name), 0o700)

    def detach_project(self, project: str, name: str) -> None:
        """Take a project out of use at once, as ``name`` in the trash, to be erased next."""
        self._catalogs.pop(project, None)
        self._workspace.ensure_dir((TRASH,), 0o700)
        with contextlib.suppress(NotFound):  # an earlier attempt may have moved it already
            self._workspace.move((project,), (TRASH, name))

    def erase(self, name: str) -> None:
        """Delete a detached project. What cannot be deleted is tried again at the next start."""
        try:
            self._workspace.remove((TRASH, name), recursive=True)
        except NotFound:
            pass
        except (OSError, SandboxError) as error:
            log.warning("cannot erase the deleted project %s: %s", name, error)

    def empty_trash(self) -> None:
        with contextlib.suppress(NotFound):
            for entry in self._workspace.listdir((TRASH,)):
                self.erase(entry.name)

    def has_files(self, project: str) -> bool:
        """Whether anything but empty folders is there."""
        folders: list[tuple[str, ...]] = [(project,)]
        while folders:
            parts = folders.pop()
            try:
                entries = self._workspace.listdir(parts)
            except NotFound:
                continue
            if any(entry.kind != "dir" for entry in entries):
                return True
            folders += [(*parts, entry.name) for entry in entries]
        return False

    def shared(self, project: str) -> FileTree:
        return self._open(f"{self._workspace.root}/{project}/{SHARED}")

    def catalog(self, project: str) -> Catalog:
        if project not in self._catalogs:
            skills = self._open(f"{self._workspace.root}/{project}/{SHARED_SKILLS}")
            self._catalogs[project] = Catalog(skills, self.shared_home)
        return self._catalogs[project]

    def open(self, project: str, tenant: str) -> Directories:
        """The directories of a tenant, created or repaired. The project must exist."""
        if not project:
            raise NotFound("no project was chosen")
        # Rooted below the project, so that a project deleted meanwhile is not created again.
        self._open(f"{self._workspace.root}/{project}/{TENANTS}").ensure_dir((tenant,), 0o700)
        own = self._open(f"{self._workspace.root}/{project}/{TENANTS}/{tenant}")
        for name in (*sorted(RESERVED_NAMES), SHARED, SKILLS):
            own.ensure_dir((name,), 0o700)
        own.ensure_dir((TMP,), 0o1777)
        own.ensure_dir(self.home, 0o700)  # where the HOME of the tenant is mounted
        self._homes.ensure_dir((TENANTS, tenant), 0o700)
        home = self._open(f"{self._homes.root}/{TENANTS}/{tenant}")
        return Directories(own, home, self.shared(project), self.catalog(project))
