"""Read an uploaded zip archive holding one folder (or one file)."""

from __future__ import annotations

import hashlib
import stat
import tempfile
import unicodedata
import zipfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from typing import IO

from fast_sandbox.core.errors import InvalidArgument, PathEscape, TooLarge
from fast_sandbox.core.paths import split

MAX_ENTRIES = 2000
_IGNORED = {".git", "__MACOSX", ".DS_Store"}
Parts = tuple[str, ...]


CHUNK = 64 * 1024
MEMORY_BYTES = 8 * 1024 * 1024  # unpacked content beyond this goes to disk


@dataclass(frozen=True)
class Item:
    store: IO[bytes]
    offset: int
    size: int
    sha256: bytes
    executable: bool

    def chunks(self) -> Iterator[bytes]:
        done = 0
        while done < self.size:
            self.store.seek(self.offset + done)
            data = self.store.read(min(CHUNK, self.size - done))
            done += len(data)
            yield data

    def head(self, limit: int) -> bytes:
        self.store.seek(self.offset)
        return self.store.read(min(limit, self.size))


@dataclass(frozen=True)
class Archive:
    name: str  # the single top-level folder or file
    is_file: bool
    files: dict[Parts, Item]  # relative to the folder; the empty path for a single file
    folders: set[Parts]
    store: IO[bytes]

    @property
    def size(self) -> int:
        return sum(item.size for item in self.files.values())

    def digest(self) -> str:
        digest = hashlib.sha256(self.name.encode())
        for parts in sorted(self.files):
            digest.update(b"\0" + "/".join(parts).encode())
            digest.update(self.files[parts].sha256)
        return digest.hexdigest()

    def close(self) -> None:
        self.store.close()


def _open(source: IO[bytes]) -> zipfile.ZipFile:
    try:  # names without the UTF-8 flag are usually UTF-8 anyway (macOS, Linux zip)
        return zipfile.ZipFile(source, metadata_encoding="utf-8")
    except UnicodeDecodeError:
        source.seek(0)
        return zipfile.ZipFile(source)


def read_zip(source: IO[bytes], max_bytes: int) -> Archive:
    """Sizes recorded in the archive are not trusted: what is inflated is counted.

    The caller closes the result.
    """
    store = tempfile.SpooledTemporaryFile(max_size=MEMORY_BYTES)  # noqa: SIM115 - returned open
    try:
        return _read(source, max_bytes, store)
    except BaseException:
        store.close()
        raise


def _read(source: IO[bytes], max_bytes: int, store: IO[bytes]) -> Archive:
    files: dict[Parts, Item] = {}
    folders: set[Parts] = set()
    total = 0
    try:
        with _open(source) as archive:
            for info in archive.infolist():
                if info.filename.startswith("/"):
                    raise PathEscape("the archive contains an absolute path")
                parts = split(unicodedata.normalize("NFC", info.filename))
                if not parts or _IGNORED.intersection(parts):
                    continue
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise InvalidArgument("the archive contains a symbolic link")
                if len(files) + len(folders) >= MAX_ENTRIES:
                    raise TooLarge(f"the archive has more than {MAX_ENTRIES} entries")
                folders.update(parts[:i] for i in range(1, len(parts)))
                if info.is_dir():
                    folders.add(parts)
                    continue
                if parts in files:
                    raise InvalidArgument("the archive contains a name twice")
                offset, digest = total, hashlib.sha256()
                with archive.open(info) as handle:
                    while data := handle.read(CHUNK):
                        total += len(data)
                        if total > max_bytes:
                            raise TooLarge(f"the unpacked content is larger than {max_bytes} bytes")
                        digest.update(data)
                        store.write(data)
                files[parts] = Item(
                    store, offset, total - offset, digest.digest(), bool(mode & 0o111)
                )
    except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, EOFError):
        raise InvalidArgument("not a readable zip archive") from None
    if folders & files.keys():
        raise InvalidArgument("a name is used for both a file and a folder")
    tops = {parts[0] for parts in (*files, *folders)}
    if len(tops) != 1:
        raise InvalidArgument("the archive must contain exactly one folder at the top")
    name = tops.pop()
    return Archive(
        name=name,
        is_file=(name,) in files,
        files={parts[1:]: item for parts, item in files.items()},
        folders={parts[1:] for parts in folders if len(parts) > 1},
        store=store,
    )
