"""Probe what the host allows, then run commands with the best available implementation."""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

import anyio

from fast_sandbox.adapters.sandbox import network
from fast_sandbox.adapters.sandbox.bwrap import Profile, build_argv, launch_argv
from fast_sandbox.adapters.sandbox.limits import (
    CgroupV1,
    CgroupV2,
    Limiter,
    Rlimits,
)
from fast_sandbox.adapters.sandbox.process import Completed, run
from fast_sandbox.adapters.sandbox.seccomp import build_filter
from fast_sandbox.core.errors import ExecFailed
from fast_sandbox.ports.sandbox import ExecResult, Mounts

log = logging.getLogger(__name__)
_HELP = {
    "proc": "a fresh /proc cannot be mounted "
    "(in containers: --security-opt systempaths=unconfined)",
    "network": "the filtered network needs pasta, ip and /dev/net/tun "
    '(in containers: --device /dev/net/tun), or set network = "deny"',
    "limits": "no writable cgroup is available (systemd: Delegate=yes)",
}


class CapabilityError(Exception):
    """The host lacks something and the configuration does not accept running without it."""


@dataclass(frozen=True)
class Settings:
    network: str = "allow"
    memory: int = 512 * 1024 * 1024
    cpu_percent: int = 100
    allow_degraded: frozenset[str] = frozenset()
    required_commands: tuple[str, ...] = ()
    max_concurrency: int = 8


class Unavailable:
    """Stands in for the sandbox when the host cannot create one. File tools keep working."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        self.report = {"execute": f"unavailable: {reason}"}

    async def run(self, mounts: Mounts, command: str, cwd: str, timeout: int) -> ExecResult:
        raise ExecFailed(f"execute is unavailable on this server: {self.reason}")


class BwrapSandbox:
    def __init__(
        self,
        profile: Profile,
        limiter: Limiter,
        net_prefix: list[str],
        state: Path,
        report: dict[str, str],
        workers: int = 8,
    ) -> None:
        # A command occupies its thread for as long as it runs. With the event loop's shared
        # pool, a few long commands would stall every file operation.
        self._pool = ThreadPoolExecutor(workers, thread_name_prefix="sandbox")
        self.profile = profile
        self.limiter = limiter
        self.net_prefix = net_prefix
        self.report = report
        self._state_lock = threading.Lock()
        self._use_state(state)

    def _use_state(self, state: Path) -> None:
        self._filter = state / "seccomp.bpf"
        # Removed with the sandbox, or when the process ends.
        self._remove_state = weakref.finalize(self, shutil.rmtree, state, ignore_errors=True)

    def _ensure_state(self) -> None:
        """Temporary directories get cleaned up while a server is idle."""
        with self._state_lock:
            needed = [self._filter]
            if self.profile.resolv_conf:
                needed.append(Path(self.profile.resolv_conf))
            if all(path.is_file() and path.stat().st_uid == os.getuid() for path in needed):
                return
            # A new name: someone else may have taken the old one.
            self._remove_state()
            state = _state_directory()
            self._use_state(state)
            if self.profile.resolv_conf:
                self.profile = replace(self.profile, resolv_conf=str(_write_resolver(state)))

    def close(self) -> None:
        self._remove_state()

    def command_line(self, mounts: Mounts, command: str, cwd: str, prefix: list[str]) -> list[str]:
        return launch_argv(
            mounts,
            self.profile,
            command,
            cwd,
            seccomp_file=str(self._filter),
            prefix=[*prefix, *self.net_prefix],
        )

    def _execute(
        self, mounts: Mounts, command: str, cwd: str, timeout: int, cancel: threading.Event
    ) -> Completed:
        self._ensure_state()
        with self.limiter.confine(timeout) as confinement:
            return run(
                self.command_line(mounts, command, cwd, confinement.prefix),
                timeout=timeout,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                cancel=cancel,
                on_kill=confinement.kill,
            )

    async def run(self, mounts: Mounts, command: str, cwd: str, timeout: int) -> ExecResult:
        cancel = threading.Event()
        started = time.monotonic()
        work = asyncio.get_running_loop().run_in_executor(
            self._pool, self._execute, mounts, command, cwd, timeout, cancel
        )
        try:
            done = await asyncio.shield(work)
        except asyncio.CancelledError:
            cancel.set()
            # Shielded: a cancelled scope would cancel this wait again, and the slot of this
            # command would be given away while its process is still running.
            with anyio.CancelScope(shield=True):
                await asyncio.wait({work})
            raise
        except (OSError, subprocess.SubprocessError) as error:
            raise ExecFailed(f"cannot start the sandbox: {error}") from error
        return ExecResult(
            exit_code=124 if done.timed_out else done.returncode,
            stdout=done.stdout.decode("utf-8", "replace"),
            stderr=done.stderr.decode("utf-8", "replace"),
            truncated=done.truncated,
            timed_out=done.timed_out,
            duration_ms=int((time.monotonic() - started) * 1000),
        )


def _try(argv: list[str]) -> str:
    """Return "" if the command succeeds, otherwise why it failed."""
    try:
        done = run(argv, timeout=20, limit=4096)
    except OSError as error:
        return str(error)
    if done.returncode == 0 and not done.timed_out:
        return ""
    return done.stderr.decode("utf-8", "replace").strip()[-300:] or f"exit {done.returncode}"


def _namespaces() -> tuple[bool | None, str]:
    """(use a user namespace, error). ``None`` means no sandbox can be created."""
    base = ["--ro-bind", "/", "/", "true"]
    error = _try(["bwrap", "--unshare-all", "--unshare-user", *base])
    if not error:
        return True, ""
    privileged = ["bwrap", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-net"]
    return (False, "") if not _try([*privileged, *base]) else (None, error)


def _state_directory() -> Path:
    """A private directory for the files every command needs."""
    seccomp = build_filter(platform.machine())  # first: an unknown architecture has none
    state = Path(tempfile.mkdtemp(prefix="fast-sandbox-"))
    state.chmod(0o755)
    (state / "seccomp.bpf").write_bytes(seccomp)
    return state


def _write_resolver(state: Path) -> Path:
    resolv = state / "resolv.conf"
    resolv.write_text(f"nameserver {network.DNS_FORWARD}\n")
    return resolv


def _probe_layout(state: Path) -> Mounts:
    root = state / "probe"
    names = ("skills", "shared", "etc", "dev", "proc", "usr", "bin", "sbin", "lib", "lib64", "tmp")
    for name in names:
        (root / name).mkdir(parents=True, exist_ok=True)
    return Mounts(tenant_root=str(root), home="/tmp", shared_root=None)  # noqa: S108


def create_sandbox(settings: Settings) -> BwrapSandbox | Unavailable:
    """Probe by really running bwrap. Raises ``CapabilityError`` for unaccepted degradation."""
    if not shutil.which("bwrap"):
        return Unavailable("bubblewrap (bwrap) is not installed")
    userns, error = _namespaces()
    if userns is None:
        return Unavailable(f"cannot create namespaces: {error}")
    report = {"namespaces": "user namespace" if userns else "privileged"}
    base = ["bwrap", "--ro-bind", "/", "/"]
    base += ["--unshare-all", "--unshare-user"] if userns else ["--unshare-pid"]
    fresh_proc = not _try([*base, "--proc", "/proc", "true"])
    if not userns and not fresh_proc:
        # Not a degradation that can be accepted: without a user namespace the command is the
        # same user as processes outside it, and the host /proc leads to their file systems.
        return Unavailable(
            "without a user namespace, a fresh /proc is required: with the host's /proc a "
            "command could reach the files of every user"
        )
    try:
        state = _state_directory()
    except ValueError as error:
        return Unavailable(str(error))
    missing: dict[str, str] = {}
    report["proc"] = "new /proc" if fresh_proc else "host /proc, read-only"
    if not fresh_proc:
        missing["proc"] = _HELP["proc"]
    profile = Profile(userns=userns, fresh_proc=fresh_proc)

    limiter: Limiter | None = CgroupV2.detect(settings.memory, settings.cpu_percent)
    limiter = limiter or CgroupV1.detect(settings.memory, settings.cpu_percent)
    if limiter is None:
        limiter = Rlimits(settings.memory)
        missing["limits"] = _HELP["limits"]
    report["limits"] = limiter.name

    net_prefix: list[str] = []
    report["network"] = "none"
    if settings.network == "allow":
        filtered = _filtered_network(state, profile)
        if isinstance(filtered, str):
            profile = replace(profile, share_net=True)
            report["network"] = "shared with the host"
            missing["network"] = f"{_HELP['network']}: {filtered}"
        else:
            profile, net_prefix = filtered
            report["network"] = "pasta, host loopback and metadata blocked"

    refused = {k: v for k, v in missing.items() if k not in settings.allow_degraded}
    if refused:
        lines = "\n".join(f"  {name}: {why}" for name, why in refused.items())
        raise CapabilityError(
            f"missing capabilities:\n{lines}\nTo run with weaker isolation set "
            f"[sandbox] allow_degraded = {sorted(missing)}"
        )
    sandbox = BwrapSandbox(
        profile, limiter, net_prefix, state, report, workers=settings.max_concurrency
    )
    _check_commands(sandbox, state, settings.required_commands)
    return sandbox


def _filtered_network(state: Path, profile: Profile) -> tuple[Profile, list[str]] | str:
    """The profile and wrapper for a filtered network, or why it cannot be used."""
    if not shutil.which("pasta") or not shutil.which("ip"):
        return "pasta or ip is not installed"
    if not os.path.exists("/dev/net/tun"):
        return "/dev/net/tun is missing"
    resolv = _write_resolver(state)
    try:
        prefix = network.pasta_prefix([*network.METADATA, *network.host_addresses()])
    except (OSError, subprocess.SubprocessError) as error:
        return str(error)
    filtered = replace(profile, share_net=True, resolv_conf=str(resolv))
    inner = build_argv(_probe_layout(state), filtered, "true", "/", seccomp=False)
    error_text = _try([*prefix, *inner])
    return error_text if error_text else (filtered, prefix)


def _check_commands(sandbox: BwrapSandbox, state: Path, commands: tuple[str, ...]) -> None:
    """Run the complete launch chain once and make sure the required commands exist."""
    script = "true"
    if commands:
        quoted = " ".join(shlex.quote(c) for c in commands)
        script = (
            f'for c in {quoted}; do command -v "$c" >/dev/null || {{ echo "$c"; exit 1; }}; done'
        )
    with sandbox.limiter.confine(20) as confinement:
        argv = sandbox.command_line(_probe_layout(state), script, "/", confinement.prefix)
        done = run(argv, timeout=20, limit=4096)
    if done.returncode != 0 or done.timed_out:
        output = (done.stdout + done.stderr).decode("utf-8", "replace").strip()[-500:]
        raise CapabilityError(f"the sandbox self-test failed: {output}")
