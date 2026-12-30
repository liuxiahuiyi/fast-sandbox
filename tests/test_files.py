"""Tenant file rules, exercised through the file service."""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from fast_sandbox.adapters.filesystem.jail import LocalTree
from fast_sandbox.core import errors
from fast_sandbox.core.identity import ALL_SCOPES, SCOPE_READ, Principal
from fast_sandbox.core.paths import split
from fast_sandbox.ports.storage import Project
from fast_sandbox.services.files import FileService
from fast_sandbox.services.gate import ProjectGate
from fast_sandbox.services.search import SearchService
from fast_sandbox.services.tenancy import Layout
from fast_sandbox.services.usage import Usage
from fast_sandbox.services.workspace import Workspace
from tests.conftest import SKILL, make_config

ALICE = Principal("alice", "alice", ALL_SCOPES, "ui", project="demo")


def run[T](work: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(work)


def build(base: Path, storage: int = 10_000_000, home: int = 10_000_000) -> FileService:
    config = make_config(base)
    layout = Layout(
        LocalTree(str(config.tenancy.workspace_root)),
        LocalTree(str(config.tenancy.tenant_home_root)),
        LocalTree,
        ("home", "svc"),
    )

    class Projects:
        """Just enough of the repository for the gate: every project is open."""

        async def get(self, name: str) -> Project:
            return Project(name, True, "owner", 0)

        async def role(self, name: str, username: str) -> str | None:
            return "member"

    usage = Usage(storage_max_bytes=storage, home_max_bytes=home, max_files=200_000)
    workspace = Workspace(layout, ProjectGate(Projects()), usage)  # type: ignore[arg-type]
    return FileService(
        workspace,
        read_max_bytes=100_000,
        write_max_bytes=100_000,
    )


_SEARCHES: dict[FileService, SearchService] = {}


def search_of(files: FileService) -> SearchService:
    """The search service on the same files: one per file service, as in the application."""
    if files not in _SEARCHES:
        _SEARCHES[files] = SearchService(files.workspace, read_max_bytes=files.read_max_bytes)
    return _SEARCHES[files]


@pytest.fixture
def files(tmp_path: Path) -> FileService:
    return build(tmp_path)


def names(files: FileService, path: str) -> list[str]:
    return [item.entry.name for item in run(files.ls(ALICE, path))]


def test_write_read_edit_delete(files: FileService) -> None:
    run(files.write(ALICE, "/project/a.txt", [b"one\ntwo\ntwo\n"]))
    assert run(files.read(ALICE, "/project/a.txt", offset=1, limit=1)).text == "two"
    with pytest.raises(errors.EditAmbiguous):
        run(files.edit(ALICE, "/project/a.txt", "two", "2"))
    assert run(files.edit(ALICE, "/project/a.txt", "two", "2", replace_all=True))[0] == 2
    assert run(search_of(files).glob(ALICE, "**/*.txt", "/project")).paths == ["/project/a.txt"]
    match = run(search_of(files).grep(ALICE, "one", "/project")).matches[0]
    assert (match.path, match.line) == ("/project/a.txt", 1)
    run(files.delete(ALICE, "/project"))
    with pytest.raises(errors.NotFound):
        run(files.read(ALICE, "/project/a.txt"))


def test_system_directories_are_invisible(files: FileService) -> None:
    listing = names(files, "/")
    assert {"usr", "bin", "etc", "proc", "dev", "lib"}.isdisjoint(listing)
    assert {"home", "shared", "skills", "tmp"} <= set(listing)
    with pytest.raises(errors.NotFound):
        run(files.ls(ALICE, "/usr"))
    with pytest.raises(errors.InvalidName):
        run(files.write(ALICE, "/etc/passwd", [b"x"]))


@pytest.mark.parametrize(
    "path", ["/", "/skills", "//skills/", "/skills/.", "/home", "/home/svc", "home/./svc/"]
)
def test_protected_directories(files: FileService, path: str) -> None:
    with pytest.raises(errors.Protected):
        run(files.delete(ALICE, path))


@pytest.mark.parametrize("path", ["/skills", "/home", "/home/svc"])
def test_protected_directories_cannot_become_files(files: FileService, path: str) -> None:
    with pytest.raises(errors.IsDirectory):
        run(files.write(ALICE, path, [b"x"]))


@pytest.mark.parametrize(
    "path",
    [
        "/shared/docs/guide.txt",
        "/shared/new",
        "/skills/pdf-tools/SKILL.md",
        "/skills/pdf-tools/scripts/new.sh",
        "/home/svc/.mytool/token",
        "/home/svc/.mytool/other",
        "/home/svc/.npmrc",
    ],
)
def test_shared_content_is_read_only(files: FileService, path: str) -> None:
    with pytest.raises(errors.ReadOnly):
        run(files.write(ALICE, path, [b"x"]))
    with pytest.raises(errors.ReadOnly):
        run(files.delete(ALICE, path))


def test_shared_content_shadows_tenant_content(files: FileService, tmp_path: Path) -> None:
    run(files.ls(ALICE, "/"))
    own = tmp_path / "home" / "tenants" / "alice" / ".npmrc"
    own.write_text("mine\n")
    assert run(files.read(ALICE, "/home/svc/.npmrc")).text == "shared-npmrc"
    (tmp_path / "home" / "shared_home" / ".npmrc").unlink()
    assert run(files.read(ALICE, "/home/svc/.npmrc")).text == "mine"
    assert run(files.read(ALICE, "/skills/pdf-tools/SKILL.md")).total_lines > 0
    assert "pdf-tools" in names(files, "/skills")


def test_tenants_are_separate(files: FileService) -> None:
    bob = Principal("bob", "bob", ALL_SCOPES, "ui", project="demo")
    run(files.write(ALICE, "/secret.txt", [b"alice"]))
    with pytest.raises(errors.NotFound):
        run(files.read(bob, "/secret.txt"))
    with pytest.raises(errors.PathEscape):
        run(files.read(bob, "/../alice/secret.txt"))


def test_scopes(files: FileService) -> None:
    reader = Principal("alice", "alice", frozenset({SCOPE_READ}), "pat", project="demo")
    with pytest.raises(errors.PermissionDenied):
        run(files.write(reader, "/a", [b"x"]))


def test_symlinks_are_never_followed(files: FileService, tmp_path: Path) -> None:
    run(files.ls(ALICE, "/"))
    root = tmp_path / "workspace" / "demo" / "tenants" / "alice"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("host secret")
    os.symlink(outside, root / "dirlink")
    os.symlink(outside / "secret", root / "filelink")
    for path in ("/dirlink/secret", "/filelink"):
        with pytest.raises(errors.PathEscape):
            run(files.read(ALICE, path))
        with pytest.raises(errors.PathEscape):
            run(files.write(ALICE, path, [b"x"]))
    assert run(search_of(files).grep(ALICE, "host secret")).matches == []
    run(files.delete(ALICE, "/dirlink"))  # removes the link only
    assert (outside / "secret").read_text() == "host secret"


def test_directory_repair_does_not_follow_symlinks(files: FileService, tmp_path: Path) -> None:
    run(files.ls(ALICE, "/"))
    root = tmp_path / "workspace" / "demo" / "tenants" / "alice"
    victim = tmp_path / "victim"
    victim.mkdir()
    os.rename(root / "home", tmp_path / "old-home")
    os.symlink(victim, root / "home")
    run(files.ls(ALICE, "/"))
    assert list(victim.iterdir()) == []
    assert (root / "home" / "svc").is_dir() and not (root / "home").is_symlink()


def test_special_files_are_not_read(files: FileService, tmp_path: Path) -> None:
    run(files.ls(ALICE, "/"))
    os.mkfifo(tmp_path / "workspace" / "demo" / "tenants" / "alice" / "pipe")
    with pytest.raises(errors.InvalidArgument):
        run(files.read(ALICE, "/pipe"))


def test_skill_rules(files: FileService, tmp_path: Path) -> None:
    with pytest.raises(errors.SkillInvalid):
        run(files.write(ALICE, "/skills/demo/scripts/a.sh", [b"x"]))
    with pytest.raises(errors.SkillInvalid):
        run(files.write(ALICE, "/skills/demo/SKILL.md", [b"no frontmatter"]))
    assert "demo" not in names(files, "/skills")  # nothing is left behind
    with pytest.raises(errors.SkillLayout):
        run(files.write(ALICE, "/skills/file.txt", [b"x"]))
    with pytest.raises(errors.SkillLayout):
        run(files.mkdir(ALICE, "/skills/demo"))
    run(files.write(ALICE, "/skills/demo/SKILL.md", [SKILL.format(name="demo").encode()]))
    run(files.write(ALICE, "/skills/demo/scripts/a.sh", [b"#!/bin/sh\n"]))
    script = (
        tmp_path
        / "workspace"
        / "demo"
        / "tenants"
        / "alice"
        / "skills"
        / "demo"
        / "scripts"
        / "a.sh"
    )
    assert os.access(script, os.X_OK)
    with pytest.raises(errors.SkillLayout):
        run(files.write(ALICE, "/skills/demo/extra.txt", [b"x"]))
    with pytest.raises(errors.SkillInvalid):
        run(files.delete(ALICE, "/skills/demo/SKILL.md"))
    assert run(files.skill_problems(ALICE)) == {}
    run(files.delete(ALICE, "/skills/demo"))
    assert names(files, "/skills") == ["pdf-tools"]


def test_storage_quota(tmp_path: Path) -> None:
    files = build(tmp_path, storage=100)
    run(files.write(ALICE, "/a", [b"x" * 80]))
    with pytest.raises(errors.QuotaExceeded):
        run(files.write(ALICE, "/b", [b"x" * 80]))
    assert names(files, "/").count("b") == 0


@settings(max_examples=200, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.lists(st.sampled_from(["..", ".", "", "a", "link", "\0", "x" * 300, "ü"]), max_size=6))
def test_paths_stay_inside_the_root(tmp_path: Path, parts: list[str]) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    if not root.exists():
        root.mkdir()
        outside.mkdir()
        os.symlink(outside, root / "link")
    tree = LocalTree(str(root))
    with contextlib.suppress(errors.SandboxError):
        tree.write(split("/".join(parts)), [b"x"], overwrite=True, max_bytes=10)
    assert list(outside.iterdir()) == []
