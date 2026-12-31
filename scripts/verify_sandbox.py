#!/usr/bin/env python3
# ruff: noqa: S101, S104, S108, S603, S607
"""Check on a real Linux host that the mount layout in docs/DESIGN.md section 8.8 behaves.

Needs only the standard library and this repository. Run as the unprivileged service user:

    python3 scripts/verify_sandbox.py
    # include the cgroup delegation checks:
    systemd-run --user --scope -p Delegate=yes python3 scripts/verify_sandbox.py

Everything is created under a temporary directory and removed afterwards.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import os
import platform
import pwd
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fast_sandbox.adapters.sandbox.bwrap import Profile, launch_argv
from fast_sandbox.adapters.sandbox.network import (
    DNS_FORWARD,
    METADATA,
    host_addresses,
    pasta_prefix,
)
from fast_sandbox.adapters.sandbox.seccomp import build_filter
from fast_sandbox.ports.sandbox import Mounts

RESULTS: list[str] = []
# Filled in by probe_environment() according to what this host or container allows.
FRESH_PROC = True
USE_PASTA = True
RESERVED = ("usr", "bin", "sbin", "lib", "lib64", "etc", "dev", "proc", "shared")
PASTA = pasta_prefix([])[: pasta_prefix([]).index("--")]
ETC_FILES = (
    "ld.so.cache", "resolv.conf", "hosts", "nsswitch.conf",
    "passwd", "group", "ssl/certs", "ssl/cert.pem", "ssl/openssl.cnf",
    "pki/tls/certs", "pki/tls/cert.pem", "pki/tls/openssl.cnf", "pki/ca-trust", "alternatives",
)  # fmt: skip


def run(
    argv: list[str], timeout: float = 30, preexec_fn: Callable[[], None] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a command; on timeout kill its whole process group and never block on its pipes."""
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        preexec_fn=preexec_fn,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        # A grandchild in another session may still hold the pipes, so do not wait for EOF.
        for pipe in (proc.stdout, proc.stderr):
            if pipe:
                pipe.close()
        proc.wait(timeout=5)
        return subprocess.CompletedProcess(argv, 124, "", f"timed out after {timeout}s")
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def report(status: str, name: str, detail: str = "") -> None:
    RESULTS.append(status)
    print(f"[{status:4}] {name}" + (f": {detail}" if detail else ""))


def check(name: str, ok: bool, detail: str = "") -> None:
    report("PASS" if ok else "FAIL", name, "" if ok else detail)


def home_path() -> str:
    home = pwd.getpwuid(os.getuid()).pw_dir
    top = home.strip("/").split("/")[0]
    if not home.startswith("/") or top in ("", "tmp", "skills", *RESERVED):
        report("INFO", "service user HOME is unusable, testing with /home/fast-sandbox", home)
        return "/home/fast-sandbox"
    return home


class Layout:
    def __init__(self, base: Path, tenant: str, home: str) -> None:
        self.home = home
        project = base / "workspace" / "demo"
        self.tenant = project / "tenants" / tenant
        self.shared = project / "shared"
        self.skills = project / "shared_skills"
        self.tenant_home = base / "home" / "tenants" / tenant
        self.shared_home = base / "home" / "shared_home"
        rel = home.lstrip("/")
        self.resolv = base / "resolv.conf"
        self.resolv.write_text(f"nameserver {DNS_FORWARD}\n")
        self.seccomp = base / "seccomp.bpf"
        self.seccomp.write_bytes(build_filter(platform.machine()))
        for name in (*RESERVED, "tmp", "skills", rel):
            (self.tenant / name).mkdir(parents=True, exist_ok=True)
        self.tenant_home.mkdir(parents=True, exist_ok=True)

        (self.shared / "docs").mkdir(parents=True, exist_ok=True)
        script = self.skills / "pdf-tools" / "scripts" / "run.sh"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("#!/bin/sh\necho skill-ran\n")
        script.chmod(0o755)
        (self.shared_home / ".mytool").mkdir(parents=True, exist_ok=True)
        (self.shared_home / ".mytool" / "token").write_text("shared-token\n")
        (self.shared_home / ".npmrc").write_text("shared-npmrc\n")

        # Mount point placeholders are created by the host before every execute.
        (self.tenant / "skills" / "pdf-tools").mkdir(exist_ok=True)
        (self.tenant / "skills" / "pdf-tools" / "personal").write_text("covered by the mount")
        (self.tenant_home / ".mytool").mkdir(exist_ok=True)
        (self.tenant_home / ".npmrc").touch()

    def mounts(self) -> Mounts:
        return Mounts(
            tenant_root=str(self.tenant),
            home=self.home,
            shared_root=str(self.shared),
            home_root=str(self.tenant_home),
            skills=((str(self.skills / "pdf-tools"), "pdf-tools"),),
            home_entries=tuple(
                (str(self.shared_home / name), name) for name in (".mytool", ".npmrc")
            ),
        )

    def argv(self, command: str, network: bool = True, mounts: Mounts | None = None) -> list[str]:
        """The server's own command line: what is checked here is what it runs."""
        filtered = network and USE_PASTA
        profile = Profile(
            fresh_proc=FRESH_PROC,
            share_net=network,
            resolv_conf=str(self.resolv) if network else None,
        )
        blocked = [*METADATA, *host_addresses()] if filtered else []
        return launch_argv(
            mounts or self.mounts(),
            profile,
            command,
            "/",
            seccomp_file=str(self.seccomp),
            prefix=pasta_prefix(blocked) if filtered else [],
        )

    def run(self, command: str, network: bool = True) -> subprocess.CompletedProcess[str]:
        return run(self.argv(command, network))


def expect_ok(box: Layout, name: str, command: str, network: bool = True) -> None:
    result = box.run(command, network)
    check(name, result.returncode == 0, result.stderr.strip()[-300:])


def expect_fail(box: Layout, name: str, command: str, network: bool = True) -> None:
    started = box.run("true", network)
    if started.returncode != 0:
        report("FAIL", name, "sandbox did not start")
        return
    check(name, box.run(command, network).returncode != 0, "command unexpectedly succeeded")


def probe(argv: list[str]) -> str:
    """Run a command and return an empty string on success, otherwise the error."""
    result = run(argv)
    return "" if result.returncode == 0 else (result.stderr.strip()[-200:] or "failed")


def probe_environment() -> None:
    global FRESH_PROC, USE_PASTA
    markers = [p for p in ("/.dockerenv", "/run/.containerenv") if os.path.exists(p)]
    masked = sum(
        " /proc/" in line for line in Path("/proc/self/mountinfo").read_text().splitlines()
    )
    report("INFO", "container markers", f"{markers or 'none'}, mounts under /proc: {masked}")
    report("INFO", "user", f"uid={os.getuid()}")

    base = ["bwrap", "--unshare-all", "--ro-bind", "/", "/"]
    error = probe([*base, "true"])
    report("INFO", "user namespace sandbox", error or "available")
    error = probe([*base, "--proc", "/proc", "true"])
    report("INFO", "fresh /proc", error or "available")
    if error:
        FRESH_PROC = False
        report("INFO", "continuing with the existing /proc bound read-only (weaker isolation)")

    report("INFO", "/dev/net/tun", "present" if os.path.exists("/dev/net/tun") else "missing")
    missing = [name for name in ("pasta", "ip") if not shutil.which(name)]
    if missing:
        error = f"not installed: {missing}"
    elif not os.path.exists("/dev/net/tun"):
        error = "/dev/net/tun is missing"
    else:
        error = probe([*PASTA, "--", "true"])
    check("pasta can create a filtered network", not error, error)
    if error:
        USE_PASTA = False
        report("INFO", "continuing without pasta; network isolation is NOT tested")


def check_mounts(box: Layout) -> None:
    home = box.home
    expect_ok(box, "sandbox starts", "true")
    expect_ok(box, "shared skill script is executable", "/skills/pdf-tools/scripts/run.sh")
    expect_ok(box, "shared skill hides the personal copy", "test ! -e /skills/pdf-tools/personal")
    expect_ok(box, "shared home entry readable", f"grep -q shared-token {home}/.mytool/token")
    expect_ok(box, "own file in HOME writable", "echo x > $HOME/own && test -f $HOME/own")
    expect_ok(box, "/tmp writable", "echo x > /tmp/t")
    expect_fail(box, "/skills read-only", "touch /skills/new")
    expect_fail(box, "/shared read-only", "touch /shared/new")
    expect_fail(box, "shared home dir read-only", f"echo x > {home}/.mytool/token")
    expect_fail(box, "shared home file read-only", f"echo x > {home}/.npmrc")
    expect_fail(box, "/skills cannot be renamed", "mv /skills /skills2")
    expect_fail(box, "shared entry cannot be renamed", f"mv {home}/.mytool {home}/m2")
    expect_fail(box, "shared entry cannot be removed", f"rm -rf {home}/.mytool")
    expect_fail(box, "shared skill cannot be removed", "rm -rf /skills/pdf-tools")
    expect_fail(box, "mount is not permitted", "mount -t tmpfs none /tmp")


def check_network(box: Layout, host: str) -> None:
    probe = (
        "python3 -c 'import socket,ssl;"
        f'h="{host}";'
        "c=ssl.create_default_context();"
        "c.wrap_socket(socket.create_connection((h,443),10),server_hostname=h).close()'"
    )
    if subprocess.run(["/bin/sh", "-c", probe], capture_output=True, timeout=60).returncode:
        report("SKIP", "DNS and TLS in sandbox", f"the host itself cannot reach {host}")
        return
    expect_ok(box, "DNS and TLS work with network=allow", probe)
    expect_fail(box, "no network with network=deny", probe, network=False)


def check_isolation(box: Layout) -> None:
    """The sandbox must not reach services on the host or the metadata address."""

    def connect(address: str, port: int) -> str:
        return f"python3 -c 'import socket;socket.create_connection((\"{address}\",{port}),3)'"

    with socket.socket() as server:
        server.bind(("0.0.0.0", 0))
        server.listen(16)
        port = server.getsockname()[1]
        expect_fail(box, "host loopback unreachable", connect("127.0.0.1", port))
        for address in host_addresses():
            expect_fail(box, f"host address {address} unreachable", connect(address, port))
        routes = subprocess.run(
            ["ip", "-4", "route", "show", "default"], capture_output=True, text=True
        ).stdout.split()
        if "via" in routes:
            gateway = routes[routes.index("via") + 1]
            expect_fail(box, "gateway is not mapped to the host", connect(gateway, port))
    expect_fail(box, "metadata address unreachable", connect("169.254.169.254", 80))
    expect_ok(box, "metadata is blocked by a rule", "ip rule show | grep -q 169.254.0.0/16")
    expect_fail(box, "rules cannot be changed", "ip rule del to 169.254.0.0/16")


def check_host_side_delete(base: Path, home: str) -> None:
    """Why /skills must be protected on the host: removing it detaches the mount."""
    box = Layout(base, "detach", home)
    (box.tenant / "skills" / "pdf-tools" / "personal").unlink()
    (box.tenant / "skills" / "pdf-tools").rmdir()
    # No shared skill, so the host can rmdir skills/.
    argv = box.argv(
        "echo ready; read x; ln -sfn /etc /skills && test -L /skills && echo replaced",
        mounts=replace(box.mounts(), skills=()),
    )
    proc = subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    assert proc.stdin and proc.stdout
    if not select.select([proc.stdout], [], [], 30)[0]:
        proc.kill()
        report("FAIL", "host-side delete probe", "sandbox did not answer within 30s")
        return
    if proc.stdout.readline().strip() != "ready":
        proc.kill()
        report("FAIL", "host-side delete probe", "sandbox did not start")
        return
    try:
        (box.tenant / "skills").rmdir()
    except OSError as error:
        proc.communicate("\n", timeout=30)
        report("INFO", "host cannot remove a directory mounted in a running sandbox", str(error))
        return
    out, _ = proc.communicate("\n", timeout=30)
    replaced = "replaced" in out
    report(
        "INFO",
        "after host-side rmdir the sandbox "
        + ("CAN" if replaced else "cannot")
        + " replace /skills with a symlink",
    )


def check_symlink_behaviour(base: Path, home: str) -> None:
    box = Layout(base, "linkdest", home)
    (box.tenant_home / ".mytool").rmdir()
    (box.tenant_home / ".mytool").symlink_to("/etc")
    result = box.run("true")
    check(
        "bwrap refuses to mount on a symlink",
        result.returncode != 0 and "symlink" in result.stderr,
        f"rc={result.returncode} {result.stderr.strip()[-200:]}",
    )

    box = Layout(base, "rename", home)
    moved = box.run('mv "$HOME" "${HOME}.moved"')
    report(
        "INFO",
        "tenant can rename its own HOME inside execute: " + str(moved.returncode == 0),
        moved.stderr.strip()[-200:],
    )


def check_proc_leaks(box: Layout) -> None:
    """With the existing /proc bound in, other processes are listed; their secrets must not be."""
    pid = os.getpid()  # a process outside the sandbox, running as the same user
    secret = box.tenant.parent / "other-process-secret"
    secret.write_text("top-secret\n")
    with secret.open() as handle:
        fd = f"/proc/{pid}/fd/{handle.fileno()}"
        for what, command in (
            ("environment", f"cat /proc/{pid}/environ"),
            ("root directory", f"ls /proc/{pid}/root/"),
            ("memory map", f"cat /proc/{pid}/maps | grep -q ."),
            ("open file contents", f"cat {fd}"),
            ("open file paths", f"readlink {fd}"),
        ):
            expect_fail(box, f"/proc does not expose another process's {what}", command)
        for what, command in (
            ("list its file descriptor numbers", f"ls /proc/{pid}/fd/"),
            ("read its command line", f"cat /proc/{pid}/cmdline"),
        ):
            report("INFO", f"sandbox can {what}: {box.run(command).returncode == 0}")


def check_openat2(base: Path) -> None:
    class OpenHow(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("flags", "mode", "resolve")]

    if platform.machine() not in ("x86_64", "aarch64"):
        report("SKIP", "openat2", f"unknown syscall number for {platform.machine()}")
        return
    libc = ctypes.CDLL(None, use_errno=True)
    link = base / "link"
    link.symlink_to("/etc")
    root = os.open(base, os.O_PATH | os.O_DIRECTORY)
    how = OpenHow(os.O_PATH, 0, 0x08 | 0x04 | 0x02)  # BENEATH, NO_SYMLINKS, NO_MAGICLINKS
    fd = libc.syscall(437, root, b"link/hosts", ctypes.byref(how), ctypes.sizeof(how))
    error = ctypes.get_errno()
    os.close(root)
    check("openat2 rejects symlinks", fd < 0 and error == 40, f"fd={fd} errno={error}")
    if fd >= 0:
        os.close(fd)


def cgroup_v1_dir(controller: str) -> Path:
    for line in Path("/proc/self/cgroup").read_text().splitlines():
        _, names, path = line.split(":", 2)
        if controller in names.split(","):
            base = Path("/sys/fs/cgroup") / controller
            own = base / path.lstrip("/")
            return own if own.is_dir() else base  # containers mount their own group at the root
    raise OSError(f"no {controller} controller")


def check_cgroup_v1(box: Layout) -> None:
    name = "cgroup v1 limits"
    groups: list[Path] = []
    try:
        for controller, filename, value in (
            ("memory", "memory.limit_in_bytes", str(64 * 1024 * 1024)),
            ("pids", "pids.max", "32"),
        ):
            group = cgroup_v1_dir(controller) / f"fs-verify-{os.getpid()}"
            group.mkdir()
            groups.append(group)
            (group / filename).write_text(value)
    except OSError as error:
        report("SKIP", name, f"not writable, the design falls back to prlimit: {error}")
    else:

        def join() -> None:
            for group in groups:
                (group / "cgroup.procs").write_text(str(os.getpid()))

        check(
            "sandbox starts inside cgroup v1 groups",
            run(box.argv("true"), preexec_fn=join).returncode == 0,
        )
        hog = run(box.argv("python3 -c 'b=bytearray(256*1024*1024)'"), preexec_fn=join)
        check("v1 memory limit is enforced", hog.returncode != 0, "256 MiB allocation succeeded")
        forks = "i=0; while [ $i -lt 64 ]; do sleep 2 & i=$((i+1)); done; wait"
        result = run(box.argv(forks), preexec_fn=join)
        check("v1 pids limit is enforced", "fork" in result.stderr.lower(), "no fork was refused")
    finally:
        for group in groups:
            with contextlib.suppress(OSError):
                group.rmdir()


def check_cgroup(box: Layout) -> None:
    name = "cgroup delegation"
    hint = "run under: systemd-run --user --scope -p Delegate=yes"
    if not Path("/sys/fs/cgroup/cgroup.controllers").exists():
        check_cgroup_v1(box)
        return
    try:
        relative = Path("/proc/self/cgroup").read_text().strip().split("::", 1)[1]
        root = Path("/sys/fs/cgroup") / relative.lstrip("/")
        if (root / "cgroup.procs").read_text().split() != [str(os.getpid())]:
            report("SKIP", name, f"this process is not alone in its cgroup; {hint}")
            return
        # cgroup v2 forbids processes in a cgroup that enables controllers for children.
        (root / "supervisor").mkdir()
        (root / "supervisor" / "cgroup.procs").write_text(str(os.getpid()))
        (root / "cgroup.subtree_control").write_text("+memory +pids +cpu")
        group = root / "sandbox-test"
        group.mkdir()
        (group / "memory.max").write_text(str(64 * 1024 * 1024))
        (group / "memory.swap.max").write_text("0")
        (group / "pids.max").write_text("32")
        (group / "cpu.max").write_text("50000 100000")
    except (OSError, IndexError) as error:
        report("FAIL", name, f"{error}; {hint}")
        return

    def join() -> None:
        (group / "cgroup.procs").write_text(str(os.getpid()))

    def limited(command: str) -> subprocess.CompletedProcess[str]:
        return run(box.argv(command), preexec_fn=join)

    check("sandbox starts inside a child cgroup", limited("true").returncode == 0)
    hog = limited("python3 -c 'b=bytearray(256*1024*1024)'")
    check("memory.max is enforced", hog.returncode != 0, "256 MiB allocation succeeded")
    limited("i=0; while [ $i -lt 64 ]; do sleep 2 & i=$((i+1)); done; wait")
    events = (group / "pids.events").read_text().split()
    check("pids.max is enforced", int(events[1]) > 0, "no fork was refused")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="example.com", help="host for the DNS/TLS probe")
    args = parser.parse_args()
    if sys.platform != "linux" or not shutil.which("bwrap"):
        print("Linux with bwrap on PATH is required.", file=sys.stderr)
        return 2
    version = subprocess.run(["bwrap", "--version"], capture_output=True, text=True)
    report("INFO", "environment", f"{version.stdout.strip()}, kernel {platform.release()}")
    home = home_path()
    with tempfile.TemporaryDirectory(prefix="fs-verify-") as directory:
        base = Path(directory)
        box = Layout(base, "alice", home)
        probe_environment()
        check_mounts(box)
        if USE_PASTA:
            check_network(box, args.host)
            check_isolation(box)
        else:
            report("SKIP", "network checks", "pasta or ip is unavailable")
        check_host_side_delete(base, home)
        check_symlink_behaviour(base, home)
        check_proc_leaks(box)
        check_openat2(base)
        check_cgroup(box)
    failed = RESULTS.count("FAIL")
    print(f"\n{RESULTS.count('PASS')} passed, {failed} failed, {RESULTS.count('SKIP')} skipped")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
