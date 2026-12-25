"""Run a child process with a deadline and bounded output."""

from __future__ import annotations

import contextlib
import os
import selectors
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

_DRAIN_SECONDS = 2.0


@dataclass(frozen=True)
class Completed:
    returncode: int
    stdout: bytes
    stderr: bytes
    truncated: bool
    timed_out: bool


def run(
    argv: list[str],
    *,
    timeout: float,
    limit: int = 1024 * 1024,
    env: dict[str, str] | None = None,
    cancel: threading.Event | None = None,
    on_kill: Callable[[], None] | None = None,
) -> Completed:
    """Never blocks past the deadline, even if a grandchild keeps the pipes open."""
    process = subprocess.Popen(  # noqa: S603 - argv is a list, no shell interpolation
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    output = {"stdout": bytearray(), "stderr": bytearray()}
    truncated = timed_out = False

    def kill() -> None:
        if on_kill:
            on_kill()
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)

    deadline = time.monotonic() + timeout
    drain_until: float | None = None
    with selectors.DefaultSelector() as selector:
        for name, pipe in (("stdout", process.stdout), ("stderr", process.stderr)):
            if pipe:
                selector.register(pipe, selectors.EVENT_READ, name)
        while selector.get_map():
            now = time.monotonic()
            if drain_until is None:
                if process.poll() is not None:
                    drain_until = now + _DRAIN_SECONDS
                elif now >= deadline or (cancel and cancel.is_set()):
                    timed_out = now >= deadline
                    kill()
                    drain_until = now + _DRAIN_SECONDS
            elif now >= drain_until:
                break
            for key, _ in selector.select(0.05):
                data = os.read(key.fd, 65536)
                if not data:
                    selector.unregister(key.fileobj)
                    continue
                buffer = output[key.data]
                room = limit - len(buffer)
                truncated = truncated or len(data) > room
                buffer += data[: max(room, 0)]
    for pipe in (process.stdout, process.stderr):
        if pipe:
            pipe.close()
    try:
        remaining = max(deadline - time.monotonic(), 0.1) if drain_until is None else 5
        process.wait(timeout=remaining)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill()
        process.wait(timeout=5)
    return Completed(
        process.returncode,
        bytes(output["stdout"]),
        bytes(output["stderr"]),
        truncated,
        timed_out,
    )
