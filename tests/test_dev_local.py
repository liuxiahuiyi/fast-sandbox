"""The development script's tokens, and what token options do to tokens that already exist."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from scripts.dev_local import local_token

from fast_sandbox.app import token_service
from fast_sandbox.core.errors import InvalidArgument
from fast_sandbox.core.identity import SCOPE_READ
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
