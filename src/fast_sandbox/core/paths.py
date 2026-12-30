"""Virtual path rules. Virtual paths are rooted at the tenant root."""

from __future__ import annotations

import unicodedata

from fast_sandbox.core.errors import InvalidName, PathEscape

# Top-level names used by sandbox mounts. Invisible to file tools and the UI.
RESERVED_NAMES = frozenset({"usr", "bin", "sbin", "lib", "lib64", "etc", "dev", "proc"})
# Internal temporary files, hidden from listings.
TEMP_PREFIX = ".fs-tmp-"
# A folder set aside while its replacement is moved in: ".fs-tmp-old-<12 hex>-<name>".
ASIDE_PREFIX = TEMP_PREFIX + "old-"
MAX_NAME_BYTES = 255
Parts = tuple[str, ...]  # a virtual path, split
# Bounds the work of every traversal. Deeper content made by a command can only be removed.
MAX_DEPTH = 128


def split(path: str) -> tuple[str, ...]:
    """Normalize a virtual path into components. ``..`` is rejected, never resolved."""
    if "\0" in path:
        raise InvalidName
    parts: list[str] = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise PathEscape
        try:
            encoded = part.encode("utf-8")
        except UnicodeEncodeError:
            raise InvalidName("file name is not valid Unicode") from None
        if len(encoded) > MAX_NAME_BYTES:
            raise InvalidName("file name is too long")
        parts.append(part)
        if len(parts) > MAX_DEPTH:
            raise InvalidName(f"path is deeper than {MAX_DEPTH} levels")
    return tuple(parts)


def printable(text: str) -> str:
    """Replace what cannot be sent as UTF-8, such as bytes of a non-UTF-8 file name."""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def join(parts: tuple[str, ...]) -> str:
    return "/" + "/".join(parts)


def normalize_name(name: str) -> str:
    """Validate an uploaded file name."""
    name = unicodedata.normalize("NFC", name)
    if name in ("", ".", "..") or "/" in name or "\0" in name:
        raise InvalidName
    if len(name.encode("utf-8")) > MAX_NAME_BYTES:
        raise InvalidName("file name is too long")
    return name
