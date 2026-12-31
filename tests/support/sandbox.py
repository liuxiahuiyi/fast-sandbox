"""What sandbox tests share."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fast_sandbox.adapters.sandbox import limits, network, runtime
from fast_sandbox.adapters.sandbox.process import Completed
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


class Host:
    """What the fake host allows."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **allowed: bool) -> None:
        self.allowed = {"bwrap": True, "userns": True, "privileged": False, "proc": True,
                        "pasta": True, "tun": True, "cgroup": True, "selftest": True,
                        **allowed}  # fmt: skip
        monkeypatch.setattr("platform.machine", lambda: "x86_64")
        monkeypatch.setattr("shutil.which", self.which)
        monkeypatch.setattr(runtime, "_try", self.attempt)
        monkeypatch.setattr(runtime, "run", self.run)
        monkeypatch.setattr("os.path.exists", lambda p: self.allowed["tun"])
        monkeypatch.setattr(network, "host_addresses", lambda: ["10.0.0.5"])
        monkeypatch.setattr(limits.CgroupV2, "detect", self.cgroup)
        monkeypatch.setattr(limits.CgroupV1, "detect", lambda *a: None)

    def which(self, name: str) -> str | None:
        key = {"bwrap": "bwrap", "pasta": "pasta", "ip": "pasta"}[name]
        return f"/usr/bin/{name}" if self.allowed[key] else None

    def attempt(self, argv: list[str]) -> str:
        if "--proc" in argv and argv[0] == "bwrap":
            return "" if self.allowed["proc"] else "Operation not permitted"
        if "--unshare-user" in argv:
            return "" if self.allowed["userns"] else "no user namespaces"
        if "--unshare-net" in argv:
            return "" if self.allowed["privileged"] else "not permitted"
        return ""

    def run(self, argv: list[str], **kwargs: Any) -> Completed:
        ok = self.allowed["selftest"]
        return Completed(0 if ok else 1, b"" if ok else b"python3", b"", False, False)

    def cgroup(self, *args: Any) -> Any:
        return limits.Rlimits(1024) if self.allowed["cgroup"] else None


def state(base: Path) -> Path:
    """What ``create_sandbox`` prepares for a sandbox."""
    directory = base / "state"
    directory.mkdir()
    (directory / "seccomp.bpf").write_bytes(b"filter")
    return directory
