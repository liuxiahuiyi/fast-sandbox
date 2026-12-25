"""Sandbox pieces that can be checked without Linux, and real execution where possible."""

from __future__ import annotations

import asyncio
import platform
import struct
import sys
from pathlib import Path

import pytest

from fast_sandbox.adapters.sandbox.bwrap import Profile, build_argv
from fast_sandbox.adapters.sandbox.process import run
from fast_sandbox.adapters.sandbox.runtime import Settings, create_sandbox
from fast_sandbox.adapters.sandbox.seccomp import build_filter
from fast_sandbox.ports.sandbox import Mounts

MOUNTS = Mounts(
    tenant_root="/ws/alice",
    home="/home/svc",
    shared_root="/srv/shared",
    skills=(("/srv/skills/pdf", "pdf"),),
    home_entries=(("/srv/home/.npmrc", ".npmrc"),),
)


def pairs(argv: list[str], flag: str) -> list[tuple[str, str]]:
    return [(argv[i + 1], argv[i + 2]) for i, value in enumerate(argv) if value == flag]


def test_mount_order_and_modes() -> None:
    argv = build_argv(MOUNTS, Profile(), "echo '$HOME'; true", "/", system=[("/usr", "/usr")])
    assert pairs(argv, "--bind") == [("/ws/alice", "/")]
    targets = [target for _, target in pairs(argv, "--ro-bind")]
    assert targets == ["/usr", "/skills", "/skills/pdf", "/shared", "/home/svc/.npmrc"]
    assert argv.index("--bind") < argv.index("--ro-bind")
    assert argv[-3:] == ["/bin/sh", "-c", "echo '$HOME'; true"]
    assert "--unshare-all" in argv and "--share-net" not in argv
    assert argv[argv.index("--uid") + 1] != "0"


def test_degraded_profiles() -> None:
    profile = Profile(userns=False, fresh_proc=False, share_net=True, resolv_conf="/state/r")
    argv = build_argv(MOUNTS, profile, "true", "/", system=[])
    assert "--unshare-net" not in argv and "--proc" not in argv
    assert ("/proc", "/proc") in pairs(argv, "--ro-bind")
    assert ("/state/r", "/etc/resolv.conf") in pairs(argv, "--ro-bind")


@pytest.mark.parametrize("machine", ["x86_64", "aarch64"])
def test_seccomp_filter_is_well_formed(machine: str) -> None:
    program = list(struct.iter_unpack("=HBBI", build_filter(machine)))
    for index, (code, jt, jf, _) in enumerate(program):
        if code & 0x07 == 0x05:  # jump instructions stay inside the program
            assert index + 1 + max(jt, jf) < len(program)
    assert program[-1][0] == 0x06


def evaluate(machine: str, number: int, arg0: int = 0) -> int:
    """Run the filter the way the kernel would."""
    arch = {"x86_64": 0xC000003E, "aarch64": 0xC00000B7}[machine]
    data = {0: number, 4: arch, 16: arg0}
    program = list(struct.iter_unpack("=HBBI", build_filter(machine)))
    accumulator = index = 0
    while True:
        code, jt, jf, value = program[index]
        index += 1
        if code == 0x20:
            accumulator = data[value]
        elif code == 0x06:
            return int(value)
        else:
            taken = {
                0x15: accumulator == value,
                0x35: accumulator >= value,
                0x45: bool(accumulator & value),
            }[code]
            index += jt if taken else jf


def test_seccomp_decisions() -> None:
    allow, eperm = 0x7FFF0000, 0x00050001
    assert evaluate("x86_64", 1) == allow  # write
    assert evaluate("x86_64", 165) == eperm  # mount
    assert evaluate("x86_64", 101) == eperm  # ptrace
    assert evaluate("x86_64", 56) == allow  # plain clone
    assert evaluate("x86_64", 56, 0x10000000) == eperm  # clone with CLONE_NEWUSER
    assert evaluate("x86_64", 272, 0x10000000) == eperm  # unshare
    assert evaluate("x86_64", 435) == 0x00050026  # clone3 -> ENOSYS
    assert evaluate("x86_64", 0x40000000) == eperm  # x32
    assert evaluate("aarch64", 40) == eperm


def test_runner_times_out_and_truncates() -> None:
    hang = (
        "import subprocess,time;"
        "subprocess.Popen(['sleep','30'],start_new_session=True);time.sleep(30)"
    )
    done = run([sys.executable, "-c", hang], timeout=1)
    assert done.timed_out
    done = run([sys.executable, "-c", "print('x' * 5000)"], timeout=10, limit=100)
    assert done.truncated and len(done.stdout) == 100


@pytest.mark.linux
def test_real_sandbox(tmp_path: Path) -> None:
    if platform.system() != "Linux":
        pytest.skip("needs Linux")
    degraded = frozenset({"proc", "network", "limits"})
    sandbox = create_sandbox(Settings(allow_degraded=degraded))
    if "execute" in sandbox.report:
        pytest.skip(sandbox.report["execute"])
    root = tmp_path / "tenant"
    for name in ("skills", "shared", "etc", "dev", "proc", "usr", "bin", "sbin", "lib", "lib64"):
        (root / name).mkdir(parents=True)
    (root / "tmp").mkdir()
    mounts = Mounts(tenant_root=str(root), home="/tmp", shared_root=None)
    result = asyncio.run(sandbox.run(mounts, "echo hi > /made; touch /shared/no", "/", 30))
    assert (root / "made").read_text() == "hi\n" and result.exit_code != 0
    assert asyncio.run(sandbox.run(mounts, "sleep 30", "/", 1)).timed_out
