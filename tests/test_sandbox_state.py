"""What the sandbox mounts from the host and the files it keeps there."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from fast_sandbox.adapters.sandbox import limits, runtime
from fast_sandbox.adapters.sandbox.bwrap import Profile, build_argv
from fast_sandbox.adapters.sandbox.process import Completed
from tests.support.sandbox import MOUNTS, pairs


def test_private_keys_of_the_host_are_not_mounted() -> None:
    argv = build_argv(MOUNTS, Profile(), "true", "/", system=[])
    mounted = {source for source, _ in pairs(argv, "--ro-bind-try")}
    assert {"/etc/ssl/certs", "/etc/ssl/openssl.cnf", "/etc/pki/tls/certs"} <= mounted
    assert {"/etc/pki/ca-trust", "/etc/ca-certificates"} <= mounted
    assert not mounted & {"/etc/ssl", "/etc/pki", "/etc/pki/tls", "/etc/ssl/private"}
    assert not any(path.endswith("/private") for path in mounted)


def sandbox_with_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolver: bool
) -> runtime.BwrapSandbox:
    monkeypatch.setattr(runtime, "build_filter", lambda machine: b"filter")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    state = runtime._state_directory()
    profile = Profile()
    if resolver:
        profile = replace(profile, resolv_conf=str(runtime._write_resolver(state)))
    return runtime.BwrapSandbox(profile, limits.Rlimits(1024), [], state, {})


@pytest.mark.parametrize("resolver", [False, True])
@pytest.mark.parametrize("lost", ["seccomp.bpf", "resolv.conf", "everything", "owner"])
def test_cleaned_up_state_files_are_made_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolver: bool, lost: str
) -> None:
    sandbox = sandbox_with_state(tmp_path, monkeypatch, resolver)
    first = sandbox._filter.parent
    sandbox._ensure_state()
    assert sandbox._filter.parent == first  # nothing missing, nothing changed
    if lost == "everything":
        shutil.rmtree(first)
    elif lost == "owner":
        uid = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: uid + 1)
    else:
        (first / lost).unlink(missing_ok=True)
    sandbox._ensure_state()
    changed = lost != "resolv.conf" or resolver
    assert (sandbox._filter.parent != first) is changed
    assert sandbox._filter.read_bytes() == b"filter"
    if resolver:
        assert Path(str(sandbox.profile.resolv_conf)).parent == sandbox._filter.parent
        assert "nameserver" in Path(str(sandbox.profile.resolv_conf)).read_text()
    assert len(list(tmp_path.glob("fast-sandbox-*"))) == 1  # the old one is removed
    sandbox.close()
    assert not list(tmp_path.glob("fast-sandbox-*"))


def test_state_is_removed_with_the_sandbox_and_checked_before_a_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = sandbox_with_state(tmp_path, monkeypatch, False)
    shutil.rmtree(sandbox._filter.parent)
    seen: list[bool] = []

    def run(argv: list[str], **kwargs: Any) -> Completed:
        filters = [Path(arg) for arg in argv if arg.endswith("seccomp.bpf")]
        seen.append(len(filters) == 1 and filters[0].is_file())
        return Completed(0, b"", b"", False, False)

    monkeypatch.setattr(runtime, "run", run)
    asyncio.run(sandbox.run(MOUNTS, "true", "/", 5))
    assert seen == [True]
    del sandbox, run
    import gc

    gc.collect()
    assert not list(tmp_path.glob("fast-sandbox-*"))
