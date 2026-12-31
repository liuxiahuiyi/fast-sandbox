"""Projects and sandboxes: mounts, placeholders, and the database tables."""

from __future__ import annotations

import asyncio
import contextlib
import platform
import shutil
import sqlite3
from pathlib import Path

import pytest

from fast_sandbox.adapters.sandbox.bwrap import Profile, build_argv
from fast_sandbox.adapters.sandbox.runtime import Settings, create_sandbox
from fast_sandbox.adapters.storage import sql
from fast_sandbox.core import errors
from fast_sandbox.core.identity import ALL_SCOPES, Principal
from fast_sandbox.ports.sandbox import Mounts
from tests.conftest import add_project, make_config, write
from tests.support.execution import Harness
from tests.support.sandbox import MOUNTS, pairs


def in_project(name: str, tenant: str = "alice") -> Principal:
    return Principal(tenant, tenant, ALL_SCOPES, "ui", project=name)


def test_home_is_mounted_before_the_shared_entries() -> None:
    mounts = Mounts(**{**MOUNTS.__dict__, "home_root": "/homes/alice"})
    argv = build_argv(mounts, Profile(), "true", "/", system=[])
    assert pairs(argv, "--bind") == [("/ws/alice", "/"), ("/homes/alice", "/home/svc")]
    entry = argv.index("/home/svc/.npmrc")
    assert argv.index("/homes/alice") < entry and argv.index("/ws/alice") < argv.index(
        "/homes/alice"
    )


def test_each_project_has_its_own_mounts_and_shares_home(tmp_path: Path) -> None:
    async def scenario() -> None:
        h = Harness(tmp_path)
        add_project(make_config(tmp_path), "other")
        await h.service.execute(in_project("demo"), "true")
        await h.service.execute(in_project("other"), "true")
        first, second = (call[0] for call in h.sandbox.calls)
        assert first.tenant_root.endswith("/demo/tenants/alice")
        assert second.tenant_root.endswith("/other/tenants/alice")
        assert first.home_root == second.home_root == str(h.home)
        assert first.shared_root != second.shared_root
        assert [n for _, n in first.skills] == ["pdf-tools"] and second.skills == ()
        assert [n for _, n in second.home_entries] == [".mytool", ".npmrc"]
        await h.engine.dispose()

    asyncio.run(scenario())


def test_home_placeholders_stay_while_any_project_is_running(tmp_path: Path) -> None:
    async def scenario() -> None:
        h = Harness(tmp_path)
        add_project(make_config(tmp_path), "other")
        await h.service.execute(in_project("demo"), "true")
        shutil.rmtree(tmp_path / "home" / "shared_home" / ".mytool")
        h.service._running["alice", "other"] = 1
        await h.service.execute(in_project("demo"), "true")
        assert (h.home / ".mytool").is_dir()
        h.service._running["alice", "other"] = 0
        await h.service.execute(in_project("demo"), "true")
        assert not (h.home / ".mytool").exists()
        await h.engine.dispose()

    asyncio.run(scenario())


def test_a_project_is_busy_from_the_moment_a_command_is_accepted(tmp_path: Path) -> None:
    async def scenario() -> None:
        h = Harness(tmp_path, max_per_tenant=1)
        h.sandbox.release = asyncio.Event()
        first = asyncio.create_task(h.service.execute(in_project("demo"), "true"))
        await asyncio.sleep(0.2)
        queued = asyncio.create_task(h.service.execute(in_project("demo"), "true"))
        await asyncio.sleep(0.05)
        gate = h.files.workspace.gate
        with pytest.raises(errors.Conflict), gate.closing("demo"):
            pass
        with gate.closing("other"):
            pass
        h.sandbox.release.set()
        await asyncio.gather(first, queued)
        # Nothing runs, so the project may close; while it does, nothing new is accepted.
        with gate.closing("demo"), pytest.raises(errors.NotFound):
            await h.service.execute(in_project("demo"), "true")
        h.sandbox.fail = True
        with pytest.raises(errors.ExecFailed):
            await h.service.execute(in_project("demo"), "true")
        with gate.closing("demo"):  # a failed command is not left behind
            pass
        await h.engine.dispose()

    asyncio.run(scenario())


def test_tables_are_created_once_and_kept(tmp_path: Path) -> None:
    path = tmp_path / "data" / "fs.db"
    sql.create_tables(path)
    assert path.stat().st_mode & 0o777 == 0o600 and path.parent.stat().st_mode & 0o777 == 0o700
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        tables = {row[0] for row in db.execute("select name from sqlite_master where type='table'")}
        db.execute("insert into projects values ('p', 1, 'alice', 0)")
    assert tables == {
        "access_tokens",
        "mount_placeholders",
        "project_members",
        "projects",
        "ui_sessions",
    }
    sql.create_tables(path)  # a restart
    with contextlib.closing(sqlite3.connect(path)) as db:
        assert db.execute("select name from projects").fetchall() == [("p",)]


@pytest.mark.linux
def test_real_sandbox_shows_shared_content_over_personal(tmp_path: Path) -> None:
    if platform.system() != "Linux":
        pytest.skip("needs Linux")
    sandbox = create_sandbox(Settings(allow_degraded=frozenset({"proc", "network", "limits"})))
    if "execute" in sandbox.report:
        pytest.skip(sandbox.report["execute"])
    root, home, shared = tmp_path / "tenant", tmp_path / "home", tmp_path / "shared"
    for name in ("skills/review", "shared", "etc", "dev", "proc", "usr", "bin", "sbin", "lib",
                 "lib64", "tmp", "root/h"):  # fmt: skip
        (root / name).mkdir(parents=True, exist_ok=True)
    write(root / "skills" / "review" / "f", "personal")
    write(shared / "review" / "f", "shared")
    write(shared / "rc", "shared-rc")
    write(home / "rc", "personal-rc")
    mounts = Mounts(
        tenant_root=str(root),
        home="/root/h",
        shared_root=None,
        skills=((str(shared / "review"), "review"),),
        home_entries=((str(shared / "rc"), "rc"),),
        home_root=str(home),
    )
    script = "cat /skills/review/f; cat /root/h/rc; echo new > /root/h/made; echo x > /root/h/rc"
    result = asyncio.run(sandbox.run(mounts, script, "/", 30))
    assert result.stdout == "sharedshared-rc" and result.exit_code != 0
    assert (root / "skills" / "review" / "f").read_text() == "personal"
    assert (home / "rc").read_text() == "personal-rc"
    assert (home / "made").read_text() == "new\n"
