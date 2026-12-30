"""A directory tree that is accessed without ever following symbolic links."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import BinaryIO, Literal, Protocol

from fast_sandbox.core.paths import Parts as Parts  # part of this port

Kind = Literal["file", "dir", "symlink", "other"]


@dataclass(frozen=True)
class Entry:
    name: str
    kind: Kind
    size: int
    mtime: float


@dataclass(frozen=True)
class Written:
    size: int
    sha256: str


class FileTree(Protocol):
    root: str  # host directory, needed to build sandbox mounts

    def stat(self, parts: Parts) -> Entry: ...
    def listdir(self, parts: Parts) -> list[Entry]: ...
    def open_read(self, parts: Parts) -> BinaryIO: ...
    def write(
        self,
        parts: Parts,
        chunks: Iterable[bytes],
        *,
        overwrite: bool,
        executable: bool = False,
        private: bool = False,
        max_bytes: int,
    ) -> Written:
        """Atomically create or replace a file, creating missing parent directories."""
        ...

    def mkdir(self, parts: Parts, *, parents: bool, private: bool = False) -> None: ...
    def rename(self, parts: Parts, name: str) -> None:
        """Rename within the same directory. The new name must be free."""
        ...

    def move(self, parts: Parts, to: Parts) -> None:
        """Move within the tree. The destination must be free."""
        ...

    def remove(self, parts: Parts, *, recursive: bool) -> None: ...
    def ensure_dir(self, parts: Parts, mode: int = 0o700) -> None:
        """Create a directory chain, moving aside any symlink or file that is in the way."""
        ...

    def ensure_file(self, parts: Parts) -> None: ...
    def disk_usage(self, parts: Parts = ()) -> int: ...
    def usage(self, parts: Parts = ()) -> tuple[int, int]:
        """Bytes in files, and the number of entries."""
        ...

    def signature(self, parts: Parts) -> int:
        """Changes whenever anything below the directory is added, removed or modified."""
        ...

    def is_executable(self, parts: Parts) -> bool: ...


OpenTree = Callable[[str], FileTree]
