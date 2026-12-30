"""Append-only JSON Lines audit log with size-based rotation."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

# Arguments are cut before they are searched or written: a request body can be many megabytes,
# and the log must not be rotated away by a few large calls.
MAX_VALUE_CHARS = 4096
MAX_ITEMS = 100
_MARGIN = 256  # searched beyond the cut, so a secret lying across it is still recognised

# A value is quoted (the closing quote may have been cut off) or runs to the next space.
_VALUE = r"""("[^"]*"?|'[^']*'?|[^\s"']+)"""
_FLAGS = re.compile(
    r"(?i)(authorization\s*:\s*(?:bearer\s+|basic\s+|token\s+)?"
    r"|--?(?:password|passwd|token|secret|api-?key)(?:\s+|=))" + _VALUE
)
# Matches any assignment, once per word; the name is checked afterwards. Searching for the
# keyword inside the pattern would backtrack over the word for every occurrence.
_ASSIGNMENT = re.compile(r"\b(\w+)(\s*=\s*)" + _VALUE)
_SECRET_NAME = re.compile(r"(?i)password|passwd|token|secret|api_?key")
_TOKENS = re.compile(r"\bfsb_[A-Za-z0-9_-]{16,}")


def _assignment(found: re.Match[str]) -> str:
    name, equals, value = found.groups()
    return f"{name}{equals}***" if _SECRET_NAME.search(name) else f"{name}{equals}{value}"


def redact(text: str) -> str:
    text = _FLAGS.sub(r"\1***", text)
    return _TOKENS.sub("fsb_***", _ASSIGNMENT.sub(_assignment, text))


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        if len(value) <= MAX_VALUE_CHARS:
            return redact(value)
        digest = hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()
        shown = redact(value[: MAX_VALUE_CHARS + _MARGIN])[:MAX_VALUE_CHARS]
        return f"{shown}... [{len(value)} characters, sha256 {digest}]"
    if isinstance(value, dict):
        return {_clean(k): _clean(v) for k, v in list(value.items())[:MAX_ITEMS]}
    if isinstance(value, list):
        more = [f"... [{len(value)} items]"] if len(value) > MAX_ITEMS else []
        return [_clean(v) for v in value[:MAX_ITEMS]] + more
    return value


class _Handler(RotatingFileHandler):
    def _open(self) -> Any:
        stream = super()._open()
        os.chmod(self.baseFilename, 0o640)
        return stream


class JsonlAudit:
    def __init__(self, path: Path, max_bytes: int, keep: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._handler = _Handler(path, maxBytes=max_bytes, backupCount=keep, encoding="utf-8")
        self._handler.setFormatter(logging.Formatter("%(message)s"))

    def write(self, record: dict[str, Any]) -> None:
        line = json.dumps(
            {"ts": datetime.now(UTC).isoformat(timespec="milliseconds"), **_clean(record)},
            ensure_ascii=False,
            default=str,
        )
        # A lone surrogate cannot be written as UTF-8 and would lose the whole record; escaped,
        # it is still valid JSON.
        line = line.encode("utf-8", "backslashreplace").decode("utf-8")
        self._handler.handle(logging.makeLogRecord({"msg": line, "levelno": logging.INFO}))

    def close(self) -> None:
        self._handler.close()
