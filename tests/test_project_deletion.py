"""Deleting projects and using their names again."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from fast_sandbox.adapters.filesystem.jail import LocalTree
from fast_sandbox.core import errors
from tests.conftest import Server, free_port, make_config, project_dir, serve, write
from tests.support.files import build
from tests.support.projects import User


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    config = make_config(tmp_path, free_port(), auth={"admins": ["root"]})
    yield from serve(config, tmp_path)


def test_a_failed_deletion_leaves_the_project_as_it_was(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = User(server, "alice")
    alice.create("alpha")
    alice.put("alpha", "/keep.txt")
    layout = server.application.services.files.workspace._layout

    def refuse(project: str, name: str) -> None:
        raise errors.Conflict("disk says no")

    monkeypatch.setattr(layout, "detach_project", refuse)
    assert alice.send("DELETE", "projects/alpha").status_code == 409
    assert "keep.txt" in alice.names("alpha")
    monkeypatch.undo()
    assert alice.send("DELETE", "projects/alpha").status_code == 200


def test_files_without_a_record_are_neither_handed_over_nor_deleted(server: Server) -> None:
    secret = project_dir(server.base, "ghost") / "shared" / "secret.txt"
    write(secret, "old")
    alice = User(server, "alice")
    refused = alice.create("ghost")
    assert refused.status_code == 409 and "earlier project" in refused.text
    assert secret.read_text() == "old" and "ghost" not in alice.projects()


def test_empty_folders_of_an_interrupted_creation_are_reused(server: Server) -> None:
    (project_dir(server.base, "half") / "shared" / "deep").mkdir(parents=True)
    assert User(server, "alice").create("half").status_code == 201


def test_what_cannot_be_erased_is_erased_at_the_next_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    files = build(tmp_path)
    layout = files.workspace._layout
    write(tmp_path / "workspace" / "gone" / "shared" / "f", "x")
    layout.detach_project("gone", "gone-1")
    layout.detach_project("gone", "gone-2")  # repeating it is harmless
    trash = tmp_path / "workspace" / "_trash"

    def refuse(*args: object, **kwargs: object) -> None:
        raise OSError("busy")

    monkeypatch.setattr(LocalTree, "remove", refuse)
    layout.erase("gone-1")
    assert (trash / "gone-1").exists() and "cannot erase" in caplog.text
    monkeypatch.undo()
    layout.erase("never-there")
    layout.empty_trash()
    assert list(trash.iterdir()) == []
