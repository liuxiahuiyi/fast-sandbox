"""The development script's tokens, and what token options do to tokens that already exist."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from scripts import dev_local
from scripts.dev_local import local_token

from fast_sandbox.app import create_application, token_service
from fast_sandbox.core.errors import InvalidArgument
from fast_sandbox.core.identity import ALL_SCOPES, SCOPE_READ, Principal
from tests.conftest import make_config


def test_restarts_never_reach_the_token_limit(tmp_path: Path) -> None:
    async def run() -> None:
        tokens, engine = token_service(make_config(tmp_path))
        try:
            await tokens.create("alice", "mine", frozenset({SCOPE_READ}))
            secrets = [await local_token(tokens) for _ in range(25)]  # the limit is 20
            assert (await tokens.verify(secrets[-1])).name == "local"
            active = sorted(t.name for t in await tokens.list("alice") if t.revoked_at is None)
            assert active == ["local", "mine"]  # other tokens are left alone
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_turning_never_expiring_tokens_off_keeps_existing_ones(tmp_path: Path) -> None:
    """``auth.pat_allow_never`` only stops new tokens; existing ones must be revoked."""

    async def run() -> None:
        allowed, engine = token_service(make_config(tmp_path, auth={"pat_allow_never": True}))
        try:
            secret, _ = await allowed.create("alice", "ci", frozenset({SCOPE_READ}), None)
        finally:
            await engine.dispose()
        off, engine = token_service(make_config(tmp_path))
        try:
            assert (await off.verify(secret)).name == "ci"
            with pytest.raises(InvalidArgument, match="pat_allow_never"):
                await off.create("alice", "new", frozenset({SCOPE_READ}), None)
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_the_sample_user_is_a_system_administrator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dev_local, "BASE", tmp_path / "base")
    monkeypatch.setattr(dev_local, "OVERRIDES", tmp_path / "absent.toml")
    assert "alice" in dev_local.prepare().auth.admins


def test_the_sample_project_is_created_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dev_local, "BASE", tmp_path / "base")
    monkeypatch.setattr(dev_local, "OVERRIDES", tmp_path / "absent.toml")
    application = create_application(dev_local.prepare())
    projects = application.services.projects

    async def run() -> None:
        await dev_local.sample_project(projects)
        await dev_local.sample_project(projects)  # a restart
        alice = Principal("alice", "alice", ALL_SCOPES, "ui")
        (made,) = await projects.list(alice)
        assert (made.project.name, made.role) == ("demo", "admin")
        inside = await projects.enter(alice, "demo")
        files = application.services.files
        assert (await files.read(inside, "/shared/guide.txt")).total_lines == 1
        assert [i.entry.name for i in await files.ls(inside, "/skills")] == ["hello"]
        await application.close()

    asyncio.run(run())
