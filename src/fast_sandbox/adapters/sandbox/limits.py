"""Resource limits: cgroup v2, cgroup v1 or rlimits, applied by a small shell wrapper."""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

log = logging.getLogger(__name__)
PIDS_MAX = 128
CGROUP_ROOT = Path("/sys/fs/cgroup")
_JOIN = 'while [ "$1" != -- ]; do echo $$ > "$1"; shift; done; shift; exec "$@"'
_RLIMITS = (
    'ulimit -v "$1"; ulimit -t "$2"; ulimit -u "$3" 2>/dev/null || ulimit -p "$3" 2>/dev/null; '
    'shift 3; exec "$@"'
)


@dataclass
class Confinement:
    prefix: list[str]  # wrapper argv placed before the command
    groups: tuple[Path, ...] = ()

    def kill(self) -> None:
        for group in self.groups:
            with contextlib.suppress(OSError):
                (group / "cgroup.kill").write_text("1")
            with contextlib.suppress(OSError):
                for pid in (group / "cgroup.procs").read_text().split():
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(int(pid), signal.SIGKILL)


class Limiter(Protocol):
    name: str

    def confine(self, timeout: int) -> contextlib.AbstractContextManager[Confinement]: ...


@contextlib.contextmanager
def _groups(parents: list[tuple[Path, dict[str, str]]]) -> Iterator[Confinement]:
    leaf = f"exec-{uuid.uuid4().hex[:12]}"
    created: list[Path] = []
    confinement = Confinement([])
    try:
        for parent, settings in parents:
            group = parent / leaf
            group.mkdir()
            created.append(group)
            for filename, value in settings.items():
                try:
                    (group / filename).write_text(value)
                except OSError:
                    if filename != "memory.swap.max":  # absent without swap accounting
                        raise
        confinement.groups = tuple(created)
        procs = [str(group / "cgroup.procs") for group in created]
        confinement.prefix = ["/bin/sh", "-ec", _JOIN, "sh", *procs, "--"]
        yield confinement
    finally:
        confinement.kill()
        for group in created:
            for _ in range(100):  # killed processes leave the group asynchronously
                try:
                    group.rmdir()
                    break
                except OSError:
                    time.sleep(0.01)


class CgroupV2:
    name = "cgroup v2"

    def __init__(self, parent: Path, memory: int, cpu_percent: int) -> None:
        self._parent = parent
        self._settings = {
            "memory.max": str(memory),
            "memory.swap.max": "0",
            "pids.max": str(PIDS_MAX),
            "cpu.max": f"{cpu_percent * 1000} 100000",
        }

    def confine(self, timeout: int) -> contextlib.AbstractContextManager[Confinement]:
        return _groups([(self._parent, self._settings)])

    @classmethod
    def detect(cls, memory: int, cpu_percent: int, root: Path = CGROUP_ROOT) -> CgroupV2 | None:
        """Move this process into a leaf and enable the controllers for sibling groups."""
        if not (root / "cgroup.controllers").exists():
            return None
        try:
            relative = Path("/proc/self/cgroup").read_text().strip().split("::", 1)[1]
            parent = root / relative.lstrip("/")
            if parent.name == "supervisor":
                parent = parent.parent
            (parent / "supervisor").mkdir(exist_ok=True)
            (parent / "supervisor" / "cgroup.procs").write_text(str(os.getpid()))
            (parent / "cgroup.subtree_control").write_text("+memory +pids +cpu")
            limiter = cls(parent, memory, cpu_percent)
            with limiter.confine(1):
                pass
        except (OSError, IndexError) as error:
            log.info("cgroup v2 is not usable: %s", error)
            return None
        return limiter


class CgroupV1:
    name = "cgroup v1"

    def __init__(self, parents: list[tuple[Path, dict[str, str]]]) -> None:
        self._parents = parents

    def confine(self, timeout: int) -> contextlib.AbstractContextManager[Confinement]:
        return _groups(self._parents)

    @classmethod
    def detect(cls, memory: int, cpu_percent: int, root: Path = CGROUP_ROOT) -> CgroupV1 | None:
        wanted = {
            "memory": {"memory.limit_in_bytes": str(memory)},
            "pids": {"pids.max": str(PIDS_MAX)},
            "cpu": {"cpu.cfs_period_us": "100000", "cpu.cfs_quota_us": str(cpu_percent * 1000)},
        }
        try:
            own: dict[str, str] = {}
            for line in Path("/proc/self/cgroup").read_text().splitlines():
                _, names, path = line.split(":", 2)
                own.update(dict.fromkeys(names.split(","), path))
            parents = []
            for controller, settings in wanted.items():
                base = root / controller
                directory = base / own[controller].lstrip("/")
                parents.append((directory if directory.is_dir() else base, settings))
            limiter = cls(parents)
            with limiter.confine(1):
                pass
        except (OSError, KeyError, ValueError) as error:
            log.info("cgroup v1 is not usable: %s", error)
            return None
        return limiter


class Rlimits:
    """Per-process limits only. A group of processes can still exhaust the host."""

    name = "rlimit"

    def __init__(self, memory: int) -> None:
        self._memory_kb = memory // 1024

    @contextlib.contextmanager
    def confine(self, timeout: int) -> Iterator[Confinement]:
        args = [str(self._memory_kb), str(timeout), "512"]
        yield Confinement(["/bin/sh", "-c", _RLIMITS, "sh", *args])
