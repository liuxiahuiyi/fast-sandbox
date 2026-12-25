"""Append-only JSON Lines audit log with size-based rotation."""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

_SECRETS = re.compile(
    r"""(?ix)
    (authorization\s*:\s*(?:bearer\s+|basic\s+|token\s+)?
     | --?(?:password|passwd|token|secret|api-?key)(?:\s+|=)
     | \b\w*(?:password|passwd|token|secret|api_?key)\w*\s*=\s*)
    ("[^"]*"|'[^']*'|[^\s"']+)
    """
)
_TOKENS = re.compile(r"\bfsb_[A-Za-z0-9_-]{16,}")


def redact(text: str) -> str:
    return _TOKENS.sub("fsb_***", _SECRETS.sub(r"\1***", text))


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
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
        self._handler.handle(logging.makeLogRecord({"msg": line, "levelno": logging.INFO}))

    def close(self) -> None:
        self._handler.close()
