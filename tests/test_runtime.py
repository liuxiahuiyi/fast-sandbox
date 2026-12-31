"""Capability probing and resource limits, with the host's answers simulated."""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

from fast_sandbox.adapters.sandbox import limits, network, runtime
from fast_sandbox.adapters.sandbox.bwrap import Profile, system_binds
from fast_sandbox.adapters.sandbox.process import Completed, run
from fast_sandbox.core.errors import ExecFailed
from fast_sandbox.ports.sandbox import Mounts
from tests.support.sandbox import Host, state

MOUNTS = Mounts(tenant_root="/ws/a", home="/home/svc", shared_root=None)
ALL = frozenset({"proc", "network", "limits"})


def test_full_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    Host(monkeypatch)
    sandbox = runtime.create_sandbox(runtime.Settings())
    assert isinstance(sandbox, runtime.BwrapSandbox)
    assert sandbox.profile.fresh_proc and sandbox.profile.userns
    assert sandbox.net_prefix[0] == "pasta" and "10.0.0.5" in sandbox.net_prefix
    assert "blocked" in sandbox.report["network"]
    line = sandbox.command_line(MOUNTS, "id", "/", ["PREFIX"])
    assert line[0] == "PREFIX" and line.index("pasta") < line.index("bwrap")


def test_network_deny_needs_no_pasta(monkeypatch: pytest.MonkeyPatch) -> None:
    Host(monkeypatch, pasta=False, tun=False)
    sandbox = runtime.create_sandbox(runtime.Settings(network="deny"))
    assert isinstance(sandbox, runtime.BwrapSandbox)
    assert not sandbox.profile.share_net and sandbox.net_prefix == []


@pytest.mark.parametrize(
    ("missing", "name"),
    [
        ({"proc": False}, "proc"),
        ({"pasta": False}, "network"),
        ({"tun": False}, "network"),
        ({"cgroup": False}, "limits"),
    ],
)
def test_degradation_needs_consent(
    monkeypatch: pytest.MonkeyPatch, missing: dict[str, bool], name: str
) -> None:
    Host(monkeypatch, **missing)
    with pytest.raises(runtime.CapabilityError, match=name):
        runtime.create_sandbox(runtime.Settings())
    others = ALL - {name}
    with pytest.raises(runtime.CapabilityError):
        runtime.create_sandbox(runtime.Settings(allow_degraded=others))
    sandbox = runtime.create_sandbox(runtime.Settings(allow_degraded=frozenset({name})))
    assert isinstance(sandbox, runtime.BwrapSandbox)


def test_accepted_degradation_is_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    Host(monkeypatch, proc=False, pasta=False, cgroup=False)
    sandbox = runtime.create_sandbox(runtime.Settings(allow_degraded=ALL))
    assert isinstance(sandbox, runtime.BwrapSandbox)
    assert not sandbox.profile.fresh_proc and sandbox.profile.share_net
    assert sandbox.limiter.name == "rlimit" and sandbox.net_prefix == []


@pytest.mark.parametrize(
    ("allowed", "reason"),
    [({"bwrap": False}, "not installed"), ({"userns": False}, "cannot create namespaces")],
)
def test_unavailable_sandbox_keeps_the_server_usable(
    monkeypatch: pytest.MonkeyPatch, allowed: dict[str, bool], reason: str
) -> None:
    Host(monkeypatch, **allowed)
    sandbox = runtime.create_sandbox(runtime.Settings())
    assert isinstance(sandbox, runtime.Unavailable) and reason in sandbox.reason
    with pytest.raises(ExecFailed):
        asyncio.run(sandbox.run(MOUNTS, "true", "/", 1))


def test_privileged_fallback_and_self_test(monkeypatch: pytest.MonkeyPatch) -> None:
    Host(monkeypatch, userns=False, privileged=True)
    sandbox = runtime.create_sandbox(runtime.Settings())
    assert isinstance(sandbox, runtime.BwrapSandbox) and not sandbox.profile.userns
    Host(monkeypatch, selftest=False)
    with pytest.raises(runtime.CapabilityError, match="self-test"):
        runtime.create_sandbox(runtime.Settings(required_commands=("python3",)))


@pytest.mark.parametrize(
    ("completed", "exit_code", "timed_out"),
    [
        (Completed(3, b"out", b"err", True, False), 3, False),
        (Completed(-9, b"", b"", False, True), 124, True),
    ],
)
def test_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, completed: Completed,
    exit_code: int, timed_out: bool,
) -> None:  # fmt: skip
    monkeypatch.setattr(runtime, "run", lambda argv, **kwargs: completed)
    sandbox = runtime.BwrapSandbox(Profile(), limits.Rlimits(1024), [], state(tmp_path), {})
    result = asyncio.run(sandbox.run(MOUNTS, "x", "/", 5))
    assert (result.exit_code, result.timed_out) == (exit_code, timed_out)
    assert result.truncated == completed.truncated


def test_start_failure_and_cancel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(argv: list[str], **kwargs: Any) -> Completed:
        raise OSError("no such file")

    monkeypatch.setattr(runtime, "run", broken)
    sandbox = runtime.BwrapSandbox(Profile(), limits.Rlimits(1024), [], state(tmp_path), {})
    with pytest.raises(ExecFailed):
        asyncio.run(sandbox.run(MOUNTS, "x", "/", 5))

    def slow(argv: list[str], **kwargs: Any) -> Completed:
        return Completed(0 if kwargs["cancel"].wait(10) else 1, b"", b"", False, False)

    monkeypatch.setattr(runtime, "run", slow)

    async def cancel() -> None:
        task = asyncio.create_task(sandbox.run(MOUNTS, "x", "/", 30))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)

    asyncio.run(cancel())


def test_rlimits_are_applied() -> None:
    with limits.Rlimits(2 * 1024**3).confine(7) as confinement:
        done = run([*confinement.prefix, "/bin/sh", "-c", "ulimit -t"], timeout=10)
    assert done.stdout.strip() == b"7"


def test_cgroup_groups_are_configured_and_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    killed: list[int] = []
    monkeypatch.setattr("os.kill", lambda pid, sig: killed.append(pid))
    real_rmdir = Path.rmdir

    def rmdir(path: Path) -> None:  # cgroupfs removes its own files with the group
        for child in path.iterdir():
            child.unlink()
        real_rmdir(path)

    monkeypatch.setattr(Path, "rmdir", rmdir)
    limiter = limits.CgroupV2(tmp_path, memory=1000, cpu_percent=50)
    with limiter.confine(5) as confinement:
        group = confinement.groups[0]
        assert (group / "memory.max").read_text() == "1000"
        assert (group / "cpu.max").read_text() == "50000 100000"
        assert (group / "pids.max").read_text() == "128"
        assert str(group / "cgroup.procs") in confinement.prefix
        (group / "cgroup.procs").write_text("4242\n")
    assert killed == [4242] and not group.exists()


def test_cgroup_detection_without_cgroups(tmp_path: Path) -> None:
    assert limits.CgroupV2.detect(1, 1, root=tmp_path) is None
    assert limits.CgroupV1.detect(1, 1, root=tmp_path / "missing") is None


@pytest.mark.parametrize("uid", [0, 1000])
def test_pasta_arguments(monkeypatch: pytest.MonkeyPatch, uid: int) -> None:
    monkeypatch.setattr("os.getuid", lambda: uid)
    argv = network.pasta_prefix(["169.254.0.0/16"])
    assert "--no-map-gw" in argv and "169.254.0.0/16" in argv
    assert ("--runas" in argv) == (uid == 0)


def test_host_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    output = "2: eth0    inet 10.1.2.3/24 brd x scope global eth0\n3: d  inet 172.17.0.1/16 x\n"
    monkeypatch.setattr(
        "subprocess.run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, output, ""),
    )  # fmt: skip
    assert network.host_addresses() == ["10.1.2.3", "172.17.0.1"]


def test_system_binds_start_with_usr() -> None:
    with contextlib.suppress(OSError):
        assert system_binds()[0] == ("/usr", "/usr")


@pytest.mark.parametrize("accepted", [frozenset(), frozenset({"proc"}), ALL])
def test_execute_is_refused_when_the_host_proc_would_lead_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, accepted: frozenset[str]
) -> None:
    """No user namespace and no fresh /proc: not something a setting can accept."""
    Host(monkeypatch, userns=False, privileged=True, proc=False)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    sandbox = runtime.create_sandbox(runtime.Settings(allow_degraded=accepted))
    assert isinstance(sandbox, runtime.Unavailable)
    assert "fresh /proc is required" in sandbox.reason
    assert list(tmp_path.iterdir()) == []  # nothing is prepared for a sandbox that never runs
    with pytest.raises(ExecFailed, match="unavailable"):
        asyncio.run(sandbox.run(MOUNTS, "true", "/", 1))


@pytest.mark.parametrize(("userns", "proc"), [(True, True), (True, False), (False, True)])
def test_other_combinations_still_run(
    monkeypatch: pytest.MonkeyPatch, userns: bool, proc: bool
) -> None:
    Host(monkeypatch, userns=userns, privileged=True, proc=proc)
    sandbox = runtime.create_sandbox(runtime.Settings(allow_degraded=ALL))
    assert isinstance(sandbox, runtime.BwrapSandbox)
    assert (sandbox.profile.userns, sandbox.profile.fresh_proc) == (userns, proc)
