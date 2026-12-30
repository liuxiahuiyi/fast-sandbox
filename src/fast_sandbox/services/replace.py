"""Replacing a folder by renaming, without ever losing the one that was there."""

from __future__ import annotations

import contextlib
import logging
import uuid

from fast_sandbox.core.errors import AlreadyExists, Conflict, NotFound, SandboxError
from fast_sandbox.core.paths import ASIDE_PREFIX, TEMP_PREFIX
from fast_sandbox.ports.files import FileTree, Parts

log = logging.getLogger(__name__)
_NAME_BYTES = 255


def _cut(name: str, room: int) -> str:
    return name.encode("utf-8", "surrogateescape")[:room].decode("utf-8", "ignore")


def aside_name(name: str) -> str:
    prefix = f"{ASIDE_PREFIX}{uuid.uuid4().hex[:12]}-"
    return prefix + _cut(name, _NAME_BYTES - len(prefix))


def original_name(aside: str) -> str:
    """The name a folder had before it was set aside, or "" if ``aside`` is not such a name."""
    token, dash, name = aside.removeprefix(ASIDE_PREFIX).partition("-")
    return name if aside.startswith(ASIDE_PREFIX) and dash and len(token) == 12 else ""


def kept_name(name: str) -> str:
    """A visible name for a folder that cannot have its own back."""
    suffix = f".original-{uuid.uuid4().hex[:6]}"
    return _cut(name, _NAME_BYTES - len(suffix)) + suffix


def swap(tree: FileTree, staged: Parts, final: Parts, *, existing: bool) -> Parts | None:
    """Move ``staged`` to ``final``. Return where the replaced folder now is, to be removed.

    A running command can create ``final`` again between the two renames. The upload is then
    refused and the previous folder is kept under a visible name.
    """
    if not existing:
        tree.rename(staged, final[-1])
        return None
    parent = final[:-1]
    aside = (*parent, aside_name(final[-1]))
    tree.rename(final, aside[-1])
    try:
        tree.rename(staged, final[-1])
    except BaseException as error:
        try:
            tree.rename(aside, final[-1])
        except AlreadyExists:
            kept = kept_name(final[-1])
            tree.rename(aside, kept)
            raise Conflict(
                f"the folder was created again while being replaced; the previous one is {kept}"
            ) from error
        raise
    # Replaced: it gets an ordinary temporary name, which a restart may delete.
    trash = (*parent, f"{TEMP_PREFIX}{uuid.uuid4().hex}")
    try:
        tree.rename(aside, trash[-1])
    except (OSError, SandboxError) as error:
        log.warning("cannot rename a replaced folder: %s", error)
        return aside
    return trash


def discard(tree: FileTree, parts: Parts, leftovers: Leftovers, tenant: str) -> None:
    """Remove a folder and all in it, even while a command is writing into it."""
    try:
        tree.remove(parts, recursive=True)
    except Conflict:  # take it out of the way now and finish later
        aside = f"{TEMP_PREFIX}{uuid.uuid4().hex}"
        with contextlib.suppress(NotFound):
            tree.rename(parts, aside)
            leftovers.remove(tenant, tree, (*parts[:-1], aside))


class Leftovers:
    """Temporary folders that could not be removed, for example because a command was still
    writing into them. They use quota, so removal is tried again before the tenant's next change.
    """

    def __init__(self) -> None:
        self._pending: dict[str, list[tuple[FileTree, Parts]]] = {}

    def remove(self, tenant: str, tree: FileTree, parts: Parts) -> None:
        try:
            tree.remove(parts, recursive=True)
        except NotFound:
            pass
        except (OSError, SandboxError) as error:
            log.warning("cannot remove a temporary folder yet: %s", error)
            self._pending.setdefault(tenant, []).append((tree, parts))

    def sweep(self, tenant: str) -> bool:
        """Try again. Return whether there was anything to try."""
        pending = self._pending.pop(tenant, None)
        for tree, parts in pending or ():
            self.remove(tenant, tree, parts)
        return bool(pending)
