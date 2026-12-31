"""bubblewrap argument list (docs/DESIGN.md section 8.8). Pure: builds, never runs."""

from __future__ import annotations

import os
from dataclasses import dataclass

from fast_sandbox.ports.sandbox import Mounts

SYSTEM_DIRS = ("bin", "sbin", "lib", "lib64")
ETC_ENTRIES = (
    "ld.so.cache",
    "ld.so.conf",
    "ld.so.conf.d",
    "resolv.conf",
    "hosts",
    "nsswitch.conf",
    "passwd",
    "group",
    "localtime",
    # Certificates and settings only: the private keys of the host are beside them.
    "ssl/certs",
    "ssl/cert.pem",
    "ssl/openssl.cnf",
    "pki/tls/certs",
    "pki/tls/cert.pem",
    "pki/tls/openssl.cnf",
    "pki/ca-trust",
    "ca-certificates",
    "alternatives",
)
SECCOMP_FD = 9
# bwrap reads the filter from a descriptor: this opens the file on it.
_WITH_FILTER = f'f="$1"; shift; exec {SECCOMP_FD}<"$f"; exec "$@"'


@dataclass(frozen=True)
class Profile:
    """How to use what the host allows (docs/DESIGN.md section 8.10)."""

    userns: bool = True
    fresh_proc: bool = True
    share_net: bool = False  # keep the network namespace bwrap is started in
    resolv_conf: str | None = None  # replaces /etc/resolv.conf


def system_binds() -> list[tuple[str, str]]:
    """(source, destination) of the read-only system directories present on this host."""
    binds = [("/usr", "/usr")]
    for name in SYSTEM_DIRS:
        if os.path.isdir(f"/{name}"):
            binds.append((os.path.realpath(f"/{name}"), f"/{name}"))
    return binds


def build_argv(
    mounts: Mounts,
    profile: Profile,
    command: str,
    cwd: str,
    *,
    seccomp: bool = True,
    system: list[tuple[str, str]] | None = None,
) -> list[str]:
    argv = ["bwrap", "--die-with-parent", "--new-session", "--clearenv"]
    if profile.userns:
        argv += ["--unshare-all", "--unshare-user", "--uid", _inner_id(os.getuid())]
        argv += ["--gid", _inner_id(os.getgid())]
        if profile.share_net:
            argv.append("--share-net")
    else:
        argv += ["--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try"]
        if not profile.share_net:
            argv.append("--unshare-net")
    argv += ["--hostname", "sandbox"]
    argv += ["--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin"]
    argv += ["--setenv", "HOME", mounts.home, "--setenv", "LANG", "C.UTF-8"]

    argv += ["--bind", mounts.tenant_root, "/"]
    for source, target in system if system is not None else system_binds():
        argv += ["--ro-bind", source, target]
    argv += ["--tmpfs", "/etc"]
    for name in ETC_ENTRIES:
        argv += ["--ro-bind-try", f"/etc/{name}", f"/etc/{name}"]
    if profile.resolv_conf:
        argv += ["--ro-bind", profile.resolv_conf, "/etc/resolv.conf"]
    argv += ["--dev", "/dev"]
    argv += ["--proc", "/proc"] if profile.fresh_proc else ["--ro-bind", "/proc", "/proc"]

    argv += ["--ro-bind", f"{mounts.tenant_root}/skills", "/skills"]
    for source, name in mounts.skills:
        argv += ["--ro-bind", source, f"/skills/{name}"]
    if mounts.shared_root:
        argv += ["--ro-bind", mounts.shared_root, "/shared"]
    else:
        argv += ["--tmpfs", "/shared", "--remount-ro", "/shared"]
    if mounts.home_root:
        argv += ["--bind", mounts.home_root, mounts.home]
    for source, name in mounts.home_entries:
        argv += ["--ro-bind", source, f"{mounts.home}/{name}"]

    argv += ["--chdir", cwd, "--cap-drop", "ALL"]
    if seccomp:
        argv += ["--seccomp", str(SECCOMP_FD)]
    return [*argv, "--", "/bin/sh", "-c", command]


def launch_argv(
    mounts: Mounts,
    profile: Profile,
    command: str,
    cwd: str,
    *,
    seccomp_file: str,
    prefix: list[str],
) -> list[str]:
    """The whole command line: ``prefix`` (limits, network), the filter, then bwrap."""
    loader = ["/bin/sh", "-ec", _WITH_FILTER, "sh", seccomp_file]
    return [*prefix, *loader, *build_argv(mounts, profile, command, cwd)]


def _inner_id(outer: int) -> str:
    """The sandbox never runs as uid or gid 0."""
    return str(outer or 1000)
