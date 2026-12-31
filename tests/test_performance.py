"""Regressions for performance defects: what is recomputed and what blocks what."""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from fast_sandbox.adapters.filesystem.jail import LocalTree
from fast_sandbox.adapters.sandbox import limits, runtime
from fast_sandbox.adapters.sandbox.bwrap import Profile
from fast_sandbox.adapters.sandbox.process import Completed
from fast_sandbox.core import errors
from fast_sandbox.interfaces.mcp.file_tools import MAX_OUTPUT_CHARS, _numbered
from fast_sandbox.ports.sandbox import Mounts
from fast_sandbox.services import search as search_module
from fast_sandbox.services import skills
from fast_sandbox.services import tree as tree_module
from fast_sandbox.services.archive import MEMORY_BYTES, read_zip
from tests.conftest import SKILL, free_port, make_config, serve, write
from tests.support.execution import Harness
from tests.support.files import ALICE, build, search_of
from tests.support.sandbox import Host, state
from tests.support.server import mcp_calls, token
from tests.support.tree import Api, pack, skill


def test_long_commands_do_not_occupy_the_shared_thread_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()

    def blocking(argv: list[str], **kwargs: Any) -> Completed:
        release.wait(20)
        return Completed(0, b"", b"", False, False)

    monkeypatch.setattr(runtime, "run", blocking)
    sandbox = runtime.BwrapSandbox(
        Profile(), limits.Rlimits(1024), [], state(tmp_path), {}, workers=4
    )
    mounts = Mounts(tenant_root="/ws/a", home="/home/svc", shared_root=None)

    async def scenario() -> None:
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
        commands = [asyncio.create_task(sandbox.run(mounts, "x", "/", 30)) for _ in range(4)]
        await asyncio.sleep(0.2)
        await asyncio.wait_for(asyncio.to_thread(time.sleep, 0), 2)  # a file operation
        release.set()
        await asyncio.gather(*commands)

    asyncio.run(scenario())


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real = skills.check_skill

    def check(tree: Any, parts: tuple[str, ...]) -> str | None:
        calls.append(parts[-1])
        return real(tree, parts)

    monkeypatch.setattr(skills, "check_skill", check)
    return calls


def catalog_of(tmp_path: Path, *names: str) -> skills.Catalog:
    for name in names:
        write(tmp_path / name / "SKILL.md", SKILL.format(name=name))
    homes = tmp_path.with_name(tmp_path.name + "-homes")
    homes.mkdir(exist_ok=True)
    return skills.Catalog(LocalTree(str(tmp_path)), LocalTree(str(homes)))


def test_shared_skills_are_validated_once(tmp_path: Path, counted: list[str]) -> None:
    catalog = catalog_of(tmp_path, "one", "two")
    for _ in range(20):
        assert catalog.shared_skills() == {"one", "two"}
    assert catalog.shared_skills(fresh=True) == {"one", "two"}  # unchanged files
    assert sorted(counted) == ["one", "two"]


def test_added_and_removed_skills_are_seen_at_once(tmp_path: Path, counted: list[str]) -> None:
    catalog = catalog_of(tmp_path, "one")
    assert catalog.shared_skills() == {"one"}
    write(tmp_path / "two" / "SKILL.md", SKILL.format(name="two"))
    assert catalog.shared_skills() == {"one", "two"}
    (tmp_path / "one" / "SKILL.md").unlink()
    (tmp_path / "one").rmdir()
    assert catalog.shared_skills() == {"two"}
    assert counted == ["one", "two"]


@pytest.mark.parametrize("change", ["content", "mode", "nested", "invalidate"])
def test_changes_inside_a_skill_are_detected(
    tmp_path: Path, counted: list[str], monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    script = write(tmp_path / "one" / "scripts" / "a" / "run.sh", "#!/bin/sh\n", 0o755)
    catalog = catalog_of(tmp_path, "one")
    assert catalog.shared_skills() == {"one"}
    time.sleep(0.02)  # file time stamps have a coarse resolution on some systems
    if change == "content":
        (tmp_path / "one" / "SKILL.md").write_text("broken")
    elif change == "mode":
        script.chmod(0o644)
    elif change == "nested":
        os.symlink("/etc", script.parent / "link")
    else:
        catalog.invalidate()
    if change != "invalidate":
        assert catalog.shared_skills() == {"one"}  # trusted for a few seconds
        monkeypatch.setattr(skills, "RECHECK_SECONDS", 0.0)
    assert catalog.shared_skills() == (set() if change != "invalidate" else {"one"})
    assert counted == ["one", "one"]


def test_listing_own_skills_looks_at_shared_skills_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = build(tmp_path)
    files.workspace.view("demo", "alice")
    for index in range(10):
        name = f"own{index}"
        write(
            tmp_path / f"workspace/demo/tenants/alice/skills/{name}/SKILL.md",
            SKILL.format(name=name),
        )
    calls: list[bool] = []
    real = skills.Catalog.shared_skills

    def counted_calls(self: skills.Catalog, *, fresh: bool = False) -> set[str]:
        calls.append(fresh)
        return real(self, fresh=fresh)

    monkeypatch.setattr(skills.Catalog, "shared_skills", counted_calls)
    assert asyncio.run(files.skill_problems(ALICE)) == {}
    assert len(calls) == 1, "shared skills must not be listed again for every own skill"


def test_glob_stops_at_its_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = build(tmp_path)
    for index in range(5):
        asyncio.run(files.write(ALICE, f"/g/{index}.txt", [b""]))
    assert not asyncio.run(search_of(files).glob(ALICE, "*", "/g")).truncated
    monkeypatch.setattr(search_module, "MAX_GLOB_RESULTS", 3)
    result = asyncio.run(search_of(files).glob(ALICE, "*", "/g"))
    assert result.truncated and len(result.paths) == 3
    monkeypatch.setattr(search_module, "GLOB_SECONDS", -1.0)
    assert asyncio.run(search_of(files).glob(ALICE, "*", "/g")) == search_module.GlobResult(
        [], True
    )


@pytest.mark.parametrize(("tenants", "limit"), [(1, 2), (4, 4)])
def test_concurrent_searches_are_limited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tenants: int, limit: int
) -> None:
    files = build(tmp_path)
    running = peak = 0
    guard = threading.Lock()
    real = files.workspace.view

    def slow_view(project: str, tenant: str) -> Any:
        nonlocal running, peak
        with guard:
            running += 1
            peak = max(peak, running)
        time.sleep(0.05)
        with guard:
            running -= 1
        return real(project, tenant)

    monkeypatch.setattr(files.workspace, "view", slow_view)

    async def scenario() -> None:
        who = [replace(ALICE, username=f"u{i}", tenant=f"u{i}") for i in range(tenants)]
        searches: list[Any] = [search_of(files).grep(who[i % tenants], "x") for i in range(12)]
        searches += [search_of(files).glob(who[i % tenants], "*") for i in range(4)]
        await asyncio.gather(*searches)

    asyncio.run(scenario())
    assert 1 <= peak <= limit


def test_unpacked_content_is_not_held_in_memory() -> None:
    size = MEMORY_BYTES + 1_000_000
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("d/big", b"a" * size)
        archive.writestr("d/small", b"tail")
    result = read_zip(buffer, 2 * size)
    try:
        assert result.store._rolled  # type: ignore[attr-defined]  # on disk
        assert result.files[("small",)].head(10) == b"tail"
        chunks = list(result.files[("big",)].chunks())
        assert sum(map(len, chunks)) == size and max(map(len, chunks)) <= 65536
    finally:
        result.close()


def test_read_output_is_bounded() -> None:
    long_line = _numbered(["x" * 1_000_000, "next"], 1)
    assert "[line truncated, 1000000 characters]" in long_line and len(long_line) < 3000
    many = _numbered(["y" * 1000] * 1000, 11)
    assert len(many) <= MAX_OUTPUT_CHARS + 100
    last_shown = int(many.split("\n")[-2].split("\t")[0])
    assert many.endswith(f"(output truncated; continue with offset={last_shown})")
    assert _numbered(["a", "b"], 3) == "     3\ta\n     4\tb"


def test_sandbox_pool_is_sized_by_max_concurrency(monkeypatch: pytest.MonkeyPatch) -> None:
    Host(monkeypatch)
    sandbox = runtime.create_sandbox(runtime.Settings(max_concurrency=23))
    assert isinstance(sandbox, runtime.BwrapSandbox)
    assert sandbox._pool._max_workers == 23


def test_execute_rechecks_shared_skills_at_once(tmp_path: Path) -> None:
    """A mount must not rely on a cached result: bwrap would use whatever is there now."""

    async def scenario() -> None:
        harness = Harness(tmp_path)
        await harness.service.execute(ALICE, "true")
        time.sleep(0.02)
        (tmp_path / "workspace" / "demo" / "shared_skills" / "pdf-tools" / "SKILL.md").write_text(
            "broken"
        )
        await harness.service.execute(ALICE, "true")
        first, second = (call[0].skills for call in harness.sandbox.calls)
        assert [name for _, name in first] == ["pdf-tools"] and second == ()
        await harness.engine.dispose()

    asyncio.run(scenario())


def test_changes_through_the_server_apply_at_once(tmp_path: Path) -> None:
    auth: dict[str, object] = {"admins": ["root"]}
    for server in serve(make_config(tmp_path, free_port(), auth=auth), tmp_path):
        admin = Api(server, "root")
        admin.upload("/skills", pack(skill("demo", **{"scripts/a/run.sh": "x"})), "shared")
        assert "demo" in admin.names("/skills")
        # A nested removal leaves the skill directory itself untouched.
        assert admin.delete("/skills/demo/scripts/a/run.sh").status_code == 200
        response = admin.upload("/skills/demo/scripts", pack({"a/new.sh": "y"}), "shared")
        assert response.status_code == 201, response.text
        assert admin.get("read", path="/skills/demo/scripts/a/new.sh").json()["text"] == "y"


@pytest.mark.parametrize("change", ["upload", "delete"])
def test_shared_changes_invalidate_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    invalidated: list[bool] = []
    monkeypatch.setattr(skills.Catalog, "invalidate", lambda self: invalidated.append(True))
    auth: dict[str, object] = {"admins": ["root"]}
    for server in serve(make_config(tmp_path, free_port(), auth=auth), tmp_path):
        admin = Api(server, "root")
        admin.upload("/", pack({"own/x": ""}))
        admin.delete("/own")
        assert invalidated == []  # personal changes leave the shared cache alone
        if change == "upload":
            admin.upload("/shared", pack({"a/x": ""}), "shared")
        else:
            assert admin.delete("/shared/docs").status_code == 200
        assert invalidated == [True]


def test_concurrent_unpacking_is_limited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    running = peak = 0
    guard = threading.Lock()

    def slow_read(source: Any, max_bytes: int) -> Any:
        nonlocal running, peak
        with guard:
            running += 1
            peak = max(peak, running)
        time.sleep(0.05)
        with guard:
            running -= 1
        return read_zip(source, max_bytes)

    monkeypatch.setattr(tree_module, "read_zip", slow_read)
    service = tree_module.TreeService(
        build(tmp_path).workspace, max_bytes=1000, shared_max_bytes=1000
    )

    async def scenario() -> None:
        people = [replace(ALICE, username=f"u{i}", tenant=f"u{i}") for i in range(8)]
        content = pack({"a/x": "1"})
        await asyncio.gather(*(service.upload(p, "personal", "/", io.BytesIO(content))
                               for p in people))  # fmt: skip

    asyncio.run(scenario())
    assert peak == tree_module.MAX_UNPACKING


@pytest.mark.parametrize(
    "content", [pack({"a/x": "1"}), pack({"a/x": "1", "b/y": "2"}), pack({"a/big": "0" * 2000})]
)
def test_unpacked_temporary_files_are_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes
) -> None:
    stores: list[Any] = []
    real = tempfile.SpooledTemporaryFile

    def tracked(*args: Any, **kwargs: Any) -> Any:
        stores.append(real(*args, **kwargs))
        return stores[-1]

    monkeypatch.setattr(tempfile, "SpooledTemporaryFile", tracked)
    service = tree_module.TreeService(
        build(tmp_path).workspace, max_bytes=1000, shared_max_bytes=1000
    )
    with contextlib.suppress(errors.SandboxError):
        asyncio.run(service.upload(ALICE, "personal", "/", io.BytesIO(content)))
    assert stores and all(store.closed for store in stores)


def test_size_limits_of_the_tools(tmp_path: Path) -> None:
    limits_mb: dict[str, object] = {"read_mb": 1, "upload_mb": 3}
    for server in serve(make_config(tmp_path, free_port(), limits=limits_mb), tmp_path):
        credential = token(server)
        one_mb = 1024 * 1024
        calls: list[tuple[str, dict[str, Any]]] = [
            ("write_file", {"file_path": "/ok", "content": "x" * one_mb}),
            ("read_file", {"file_path": "/ok"}),
            ("write_file", {"file_path": "/no", "content": "x" * (one_mb + 1)}),
        ]
        _, written, read, refused = mcp_calls(server.url, credential, calls)
        assert not written.is_error
        assert "[line truncated, 1048576 characters]" in read.content[0].text
        assert len(read.content[0].text) < 3000
        assert refused.is_error and "TOO_LARGE" in refused.content[0].text
        # A body far over the tool limit is refused before it is parsed.
        oversized = httpx.post(
            f"{server.url}/mcp",
            content=b"x" * (3 * one_mb + 1),
            headers={
                "Authorization": f"Bearer {credential}",
                "X-Project": "demo",
                "Content-Type": "application/json",
            },
        )
        assert oversized.status_code == 413
