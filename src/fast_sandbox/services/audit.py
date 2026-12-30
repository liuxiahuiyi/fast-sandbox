"""Record every operation with its outcome."""

from __future__ import annotations

import contextlib
import time
from collections.abc import AsyncIterator
from typing import Any

from fast_sandbox.core.errors import SandboxError
from fast_sandbox.core.identity import Principal
from fast_sandbox.ports.audit import AuditSink


@contextlib.asynccontextmanager
async def audited(
    sink: AuditSink, who: Principal, tool: str, args: dict[str, Any]
) -> AsyncIterator[dict[str, Any]]:
    """Yield a record the caller may add results to; it is written when the block ends."""
    record: dict[str, Any] = {
        "sub": who.username,
        "tenant": who.tenant,
        "project": who.project or None,
        "channel": who.channel,
        "actor": who.actor,
        "tool": tool,
        "args": args,
    }
    started = time.monotonic()
    try:
        yield record
        record["outcome"] = "ok"
    except SandboxError as error:
        record.update(outcome="error", error=error.code)
        raise
    except BaseException as error:
        record.update(outcome="error", error=type(error).__name__)
        raise
    finally:
        record["duration_ms"] = int((time.monotonic() - started) * 1000)
        sink.write(record)
