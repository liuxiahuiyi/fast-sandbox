from __future__ import annotations

from typing import Any, Protocol


class AuditSink(Protocol):
    def write(self, record: dict[str, Any]) -> None: ...
