"""Run one command in an isolated environment."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Mounts:
    """Host sources of one sandbox. Destinations are fixed by the adapter."""

    tenant_root: str
    home: str  # path inside the sandbox
    shared_root: str | None
    skills: tuple[tuple[str, str], ...] = ()  # (host source, skill name)
    home_entries: tuple[tuple[str, str], ...] = ()  # (host source, entry name)
    home_root: str | None = None  # mounted at ``home``; None keeps the directory of the root


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    truncated: bool
    timed_out: bool
    duration_ms: int


class Sandbox(Protocol):
    async def run(self, mounts: Mounts, command: str, cwd: str, timeout: int) -> ExecResult: ...
