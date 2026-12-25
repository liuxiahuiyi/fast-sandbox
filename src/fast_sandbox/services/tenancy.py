"""Tenant directories: layout and creation."""

from __future__ import annotations

from fast_sandbox.core.access import SHARED, SKILLS, TMP
from fast_sandbox.core.paths import RESERVED_NAMES
from fast_sandbox.ports.files import FileTree, OpenTree, Parts


class Tenants:
    def __init__(self, workspace: FileTree, open_tree: OpenTree, home: Parts) -> None:
        """``home`` is the service user's HOME as path components."""
        if not home or home[0] in {*RESERVED_NAMES, SKILLS, SHARED, TMP}:
            raise ValueError(f"HOME /{'/'.join(home)} collides with a sandbox directory")
        self.home = home
        self._workspace = workspace
        self._open = open_tree

    def open(self, tenant: str) -> FileTree:
        """Return the tenant root, creating or repairing the directories it needs."""
        self._workspace.ensure_dir((tenant,), 0o700)
        tree = self._open(self.root_of(tenant))
        for name in (*sorted(RESERVED_NAMES), SHARED, SKILLS):
            tree.ensure_dir((name,), 0o700)
        tree.ensure_dir((TMP,), 0o1777)
        tree.ensure_dir(self.home, 0o700)
        return tree

    def root_of(self, tenant: str) -> str:
        return f"{self._workspace.root}/{tenant}"
