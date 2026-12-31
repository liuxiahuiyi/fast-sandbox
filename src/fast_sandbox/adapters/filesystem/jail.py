"""Symlink-safe access to one directory tree.

Every path component is opened relative to its parent with ``O_NOFOLLOW``. Callers pass
components that contain neither ``..`` nor ``/`` (see ``core.paths.split``), so no lookup
can leave the root, even while a sandbox is changing the tree concurrently.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import stat
import uuid
from collections.abc import Callable, Iterable, Iterator
from typing import BinaryIO

from fast_sandbox.core.errors import (
    AlreadyExists,
    Conflict,
    InvalidArgument,
    InvalidName,
    IsDirectory,
    NotDirectory,
    NotFound,
    PathEscape,
    QuotaExceeded,
    ReadOnly,
    TooLarge,
)
from fast_sandbox.core.paths import TEMP_PREFIX
from fast_sandbox.ports.files import Entry, Kind, Parts, Written

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_DENIED = "the file system does not permit this"
_NOT_REGULAR = "not a regular file"


def _kind(mode: int) -> Kind:
    if stat.S_ISDIR(mode):
        return "dir"
    if stat.S_ISREG(mode):
        return "file"
    return "symlink" if stat.S_ISLNK(mode) else "other"


def _lstat(fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except PermissionError:  # the directory can be listed but not searched
        raise ReadOnly(_DENIED) from None


def _allow_owner(parent: int, name: str) -> None:
    """Give the owner access to a directory that is about to be removed.

    A symbolic link put in its place must not be followed: that would change a file outside
    the tree. Directories of other users are left alone.
    """
    path_only = getattr(os, "O_PATH", None)  # Linux only
    with contextlib.suppress(OSError):
        if path_only is None:  # macOS
            mode = os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
            os.chmod(name, stat.S_IMODE(mode) | stat.S_IRWXU, dir_fd=parent, follow_symlinks=False)
            return
        # Linux has no lchmod: change the directory behind a descriptor that refuses links.
        handle = os.open(name, path_only | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            mode = os.fstat(handle).st_mode
            os.chmod(f"/proc/self/fd/{handle}", stat.S_IMODE(mode) | stat.S_IRWXU)
        finally:
            os.close(handle)


@contextlib.contextmanager
def _translate() -> Iterator[None]:
    try:
        yield
    except FileNotFoundError:
        raise NotFound from None
    except IsADirectoryError:
        raise IsDirectory from None
    except NotADirectoryError:
        raise NotDirectory from None
    except FileExistsError:
        raise AlreadyExists from None
    except PermissionError:
        raise ReadOnly(_DENIED) from None
    except OSError as error:
        if error.errno in (28, 122):  # ENOSPC, EDQUOT
            raise QuotaExceeded("no space left") from None
        if error.errno == 36:  # ENAMETOOLONG
            raise InvalidName("file name is too long") from None
        raise


def _rename(name: str, new: str, source: int, target: int) -> None:
    with _translate():
        try:
            os.rename(name, new, src_dir_fd=source, dst_dir_fd=target)
        except OSError as error:
            if error.errno == errno.ENOTEMPTY:  # taken since it was checked
                raise AlreadyExists from None
            raise


def _identity(fd: int) -> tuple[int, int]:
    info = os.fstat(fd)
    return info.st_dev, info.st_ino


SCAN_ATTEMPTS = 3  # running commands rename folders all the time


def _visit(
    top: int,
    on_file: Callable[[int, str, os.stat_result], None],
    on_leave: Callable[[int, str], None],
    *,
    on_enter: Callable[[int, str], None] = lambda fd, name: None,
    on_denied: Callable[[], None] = lambda: None,
) -> None:
    """Depth-first traversal that holds one descriptor however deep the tree is.

    A sandbox command can build trees far deeper than the descriptor limit of a process.
    """

    def scan(fd: int) -> list[str]:
        folders = []
        for name in os.listdir(fd):
            try:
                info = _lstat(fd, name)
            except ReadOnly:
                on_denied()
                break
            if info:
                if stat.S_ISDIR(info.st_mode):
                    folders.append(name)
                else:
                    on_file(fd, name, info)
        return folders

    fd = os.dup(top)
    try:
        pending = [scan(fd)]
        above: list[tuple[str, tuple[int, int]]] = []
        while True:
            if pending[-1]:
                name = pending[-1].pop()
                identity = _identity(fd)
                on_enter(fd, name)
                try:
                    child = os.open(name, _DIR, dir_fd=fd)
                except PermissionError:
                    on_denied()
                    continue
                except OSError:  # removed or replaced meanwhile
                    continue
                os.close(fd)
                fd = child
                above.append((name, identity))
                pending.append(scan(fd))
                continue
            pending.pop()
            if not above:
                return
            name, identity = above.pop()
            parent = os.open("..", _DIR, dir_fd=fd)
            os.close(fd)
            fd = parent
            if _identity(fd) != identity:  # moved while we were inside it
                raise PathEscape("the directory was moved while it was being read")
            on_leave(fd, name)
    finally:
        os.close(fd)


class LocalTree:
    def __init__(self, root: str) -> None:
        self.root = root

    def _open_child(self, fd: int, name: str) -> int:
        try:
            return os.open(name, _DIR, dir_fd=fd)
        except PermissionError:
            raise ReadOnly(_DENIED) from None
        except FileNotFoundError:  # it may be back by now: replaced while being opened
            raise NotFound from None
        except OSError as error:
            info = _lstat(fd, name)
            if info is None:
                raise NotFound from None
            if stat.S_ISLNK(info.st_mode):
                raise PathEscape from None
            if not stat.S_ISDIR(info.st_mode):
                raise NotDirectory from None
            if error.errno in (errno.ENOTDIR, errno.ELOOP):  # it was something else just now
                raise NotFound from None
            raise

    @contextlib.contextmanager
    def _dir(self, parts: Parts, *, create: bool = False) -> Iterator[int]:
        with _translate():
            fd = os.open(self.root, _DIR)
        try:
            for name in parts:
                if create and _lstat(fd, name) is None:
                    with _translate(), contextlib.suppress(FileExistsError):
                        os.mkdir(name, 0o755, dir_fd=fd)
                child = self._open_child(fd, name)
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)

    def stat(self, parts: Parts) -> Entry:
        if not parts:
            with self._dir(()) as fd:
                info = os.fstat(fd)
            return Entry("", "dir", 0, info.st_mtime)
        with self._dir(parts[:-1]) as fd:
            found = _lstat(fd, parts[-1])
        if found is None:
            raise NotFound
        return Entry(parts[-1], _kind(found.st_mode), found.st_size, found.st_mtime)

    def listdir(self, parts: Parts) -> list[Entry]:
        entries = []
        with self._dir(parts) as fd:
            for name in sorted(os.listdir(fd)):
                if info := _lstat(fd, name):
                    entries.append(Entry(name, _kind(info.st_mode), info.st_size, info.st_mtime))
        return entries

    def open_read(self, parts: Parts) -> BinaryIO:
        if not parts:
            raise IsDirectory
        with self._dir(parts[:-1]) as fd:
            info = _lstat(fd, parts[-1])
            if info is None:
                raise NotFound
            if stat.S_ISLNK(info.st_mode):
                raise PathEscape
            with _translate():
                try:
                    handle = os.open(parts[-1], _FILE, dir_fd=fd)
                except OSError as error:  # a socket cannot even be opened
                    if error.errno in (errno.ENXIO, errno.EOPNOTSUPP):
                        raise InvalidArgument(_NOT_REGULAR) from None
                    raise
        # Checked on the open descriptor: a FIFO or device must never be read.
        mode = os.fstat(handle).st_mode
        if not stat.S_ISREG(mode):
            os.close(handle)
            if stat.S_ISDIR(mode):
                raise IsDirectory
            raise InvalidArgument(_NOT_REGULAR)
        return os.fdopen(handle, "rb")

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
        if not parts:
            raise IsDirectory
        name = parts[-1]
        temp = f"{TEMP_PREFIX}{uuid.uuid4().hex}"
        digest = hashlib.sha256()
        size = 0
        with self._dir(parts[:-1], create=True) as fd:
            current = _lstat(fd, name)
            if current is not None:
                if stat.S_ISLNK(current.st_mode):
                    raise PathEscape
                if stat.S_ISDIR(current.st_mode):
                    raise IsDirectory
                if not overwrite:
                    raise AlreadyExists
            with _translate():
                handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
            try:
                with _translate(), os.fdopen(handle, "wb") as out:
                    for chunk in chunks:
                        size += len(chunk)
                        if size > max_bytes:
                            raise TooLarge
                        digest.update(chunk)
                        out.write(chunk)
                    previous = stat.S_IMODE(current.st_mode) if current else 0o644
                    mode = 0o755 if executable else previous
                    os.fchmod(out.fileno(), mode & 0o700 if private else mode)
                with _translate():
                    if overwrite:
                        os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
                    else:  # link() fails if the target appeared meanwhile
                        os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temp, dir_fd=fd)
        return Written(size, digest.hexdigest())

    def mkdir(self, parts: Parts, *, parents: bool, private: bool = False) -> None:
        if not parts:
            raise AlreadyExists
        with self._dir(parts[:-1], create=parents) as fd, _translate():
            os.mkdir(parts[-1], 0o700 if private else 0o755, dir_fd=fd)

    def rename(self, parts: Parts, name: str) -> None:
        with self._dir(parts[:-1]) as fd:
            if _lstat(fd, name) is not None:
                raise AlreadyExists
            _rename(parts[-1], name, fd, fd)

    def move(self, parts: Parts, to: Parts) -> None:
        with self._dir(parts[:-1]) as source, self._dir(to[:-1]) as target:
            if _lstat(target, to[-1]) is not None:
                raise AlreadyExists
            _rename(parts[-1], to[-1], source, target)

    def remove(self, parts: Parts, *, recursive: bool) -> None:
        if not parts:
            raise InvalidArgument("cannot remove the root")
        with self._dir(parts[:-1]) as fd:
            info = _lstat(fd, parts[-1])
            if info is None:
                raise NotFound
            with _translate():
                if not stat.S_ISDIR(info.st_mode):  # unlinking a symlink removes the link only
                    os.unlink(parts[-1], dir_fd=fd)
                elif recursive:
                    try:
                        self._remove_folder(fd, parts[-1])
                    except OSError as error:
                        if error.errno == errno.ENOTEMPTY:
                            raise Conflict(
                                "files are still being written into the folder; try again"
                            ) from None
                        raise
                else:
                    try:
                        os.rmdir(parts[-1], dir_fd=fd)
                    except OSError as error:
                        if error.errno == errno.ENOTEMPTY:
                            raise InvalidArgument("directory is not empty") from None
                        raise

    def ensure_dir(self, parts: Parts, mode: int = 0o700) -> None:
        with _translate():
            fd = os.open(self.root, _DIR)
        try:
            for index, name in enumerate(parts):
                info = _lstat(fd, name)
                if info is not None and not stat.S_ISDIR(info.st_mode):
                    self._move_aside(fd, name)
                    info = None
                if info is None:
                    with _translate(), contextlib.suppress(FileExistsError):
                        os.mkdir(name, 0o700, dir_fd=fd)
                elif info.st_mode & stat.S_IRWXU != stat.S_IRWXU:
                    # A command can chmod what the service relies on; it must stay usable.
                    _allow_owner(fd, name)
                child = self._open_child(fd, name)
                if info is None and index == len(parts) - 1:
                    os.fchmod(child, mode)
                os.close(fd)
                fd = child
        finally:
            os.close(fd)

    def ensure_file(self, parts: Parts) -> None:
        self.ensure_dir(parts[:-1])
        with self._dir(parts[:-1]) as fd:
            info = _lstat(fd, parts[-1])
            if info is not None and not stat.S_ISREG(info.st_mode):
                self._move_aside(fd, parts[-1])
                info = None
            if info is None:
                # A running command may put a link here at any moment. O_EXCL never follows it.
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                try:
                    with _translate():
                        os.close(os.open(parts[-1], flags, 0o600, dir_fd=fd))
                except AlreadyExists:
                    found = _lstat(fd, parts[-1])
                    if found is None or not stat.S_ISREG(found.st_mode):
                        raise PathEscape("the file was replaced while it was created") from None

    @staticmethod
    def _remove_folder(parent: int, name: str) -> None:
        _allow_owner(parent, name)
        top = os.open(name, _DIR, dir_fd=parent)

        # What something else removes meanwhile is as good as removed here.
        def unlink(fd: int, child: str, info: os.stat_result) -> None:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(child, dir_fd=fd)

        def rmdir(fd: int, child: str) -> None:
            with contextlib.suppress(FileNotFoundError):
                os.rmdir(child, dir_fd=fd)

        try:
            _visit(top, unlink, rmdir, on_enter=_allow_owner)
        finally:
            os.close(top)
        rmdir(parent, name)

    @staticmethod
    def _move_aside(fd: int, name: str) -> None:
        target = f"{name[:200]}.moved-{uuid.uuid4().hex[:8]}"
        os.rename(name, target, src_dir_fd=fd, dst_dir_fd=fd)

    def is_executable(self, parts: Parts) -> bool:
        with self._dir(parts[:-1]) as fd:
            info = _lstat(fd, parts[-1])
        return info is not None and bool(info.st_mode & stat.S_IXUSR)

    def disk_usage(self, parts: Parts = ()) -> int:
        return self.usage(parts)[0]

    def usage(self, parts: Parts = ()) -> tuple[int, int]:
        """Bytes in files, and the number of files, folders and links."""
        total = [0, 0]

        def count(fd: int, name: str, info: os.stat_result) -> None:
            total[0] += info.st_size
            total[1] += 1

        def folder(fd: int, name: str) -> None:
            total[1] += 1

        def unreadable() -> None:  # counting it as empty would let the quota be exceeded
            raise QuotaExceeded(
                "a directory cannot be read, so storage use is unknown; "
                "restore its permissions or delete it"
            )

        def scan() -> None:
            total[:] = [0, 0]
            with self._dir(parts) as fd, _translate():
                _visit(fd, count, folder, on_denied=unreadable)

        for _ in range(SCAN_ATTEMPTS - 1):
            with contextlib.suppress(PathEscape):  # a folder was moved while it was being read
                scan()
                return total[0], total[1]
        scan()
        return total[0], total[1]

    def signature(self, parts: Parts) -> int:
        seen: list[tuple[object, ...]] = []

        def file(fd: int, name: str, info: os.stat_result) -> None:
            stamp = (info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            seen.append((*_identity(fd), name, info.st_ino, *stamp))

        with self._dir(parts) as fd, _translate():
            _visit(fd, file, lambda parent, name: seen.append((*_identity(parent), name)))
        return hash(frozenset(seen))
