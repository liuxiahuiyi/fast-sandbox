"""Old access tokens."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import time
from pathlib import Path

import pytest

from fast_sandbox.adapters.storage.sql import SqlTokens, create_database, create_tables
from fast_sandbox.core import errors
from fast_sandbox.core.identity import SCOPE_READ
from fast_sandbox.services import authentication
from fast_sandbox.services.authentication import TokenService


def rows(path: Path) -> dict[str, int]:
    with contextlib.closing(sqlite3.connect(path)) as db:
        query = "select username, count(*) from access_tokens group by username"
        return dict(db.execute(query).fetchall())


def insert(path: Path, user: str, name: str, *, expires: int, revoked: int | None) -> None:
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "insert into access_tokens (id, username, name, hash, scopes, created_at,"
            " expires_at, revoked_at) values (?, ?, ?, ?, ?, 0, ?, ?)",
            (f"{user}-{name}", user, name, f"{user}-{name}", SCOPE_READ, expires, revoked),
        )


def test_old_tokens_are_deleted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(authentication, "MAX_INACTIVE_TOKENS", 3)
    path = tmp_path / "db" / "fs.db"
    create_tables(path)
    now, day = int(time.time()), 86400
    later, long_ago = now + day, now - 31 * day
    insert(path, "alice", "revoked-long-ago", expires=later, revoked=long_ago)
    insert(path, "alice", "expired-long-ago", expires=long_ago, revoked=None)
    insert(path, "alice", "revoked-recently", expires=later, revoked=now - 29 * day)
    insert(path, "alice", "expired-recently", expires=now - 29 * day, revoked=None)
    insert(path, "alice", "active", expires=later, revoked=None)
    insert(path, "bob", "revoked-long-ago", expires=later, revoked=long_ago)

    async def scenario() -> None:
        engine = create_database(path)
        repository = SqlTokens(engine)
        service = TokenService(repository)
        assert await repository.count_active("alice", now) == 1
        await service.create("alice", "new", frozenset({SCOPE_READ}))
        names = {t.name for t in await service.list("alice")}
        assert names == {"revoked-recently", "expired-recently", "active", "new"}
        for index in range(5):  # more than are kept: the oldest go first
            insert(path, "alice", f"r{index}", expires=later, revoked=now - 100 + index)
        await service.create("alice", "newer", frozenset({SCOPE_READ}))
        names = {t.name for t in await service.list("alice")}
        assert names == {"active", "new", "newer", "r2", "r3", "r4"}
        await engine.dispose()

    asyncio.run(scenario())
    assert rows(path)["bob"] == 1  # only the caller's own


@pytest.mark.parametrize(("active", "allowed"), [(19, True), (20, False)])
def test_only_active_tokens_count_towards_the_limit(
    tmp_path: Path, active: int, allowed: bool
) -> None:
    path = tmp_path / "db" / "fs.db"
    create_tables(path)
    later = int(time.time()) + 86400
    for index in range(active):
        insert(path, "alice", f"a{index}", expires=later, revoked=None)
    for index in range(30):
        insert(path, "alice", f"gone{index}", expires=later, revoked=int(time.time()))

    async def scenario() -> None:
        engine = create_database(path)
        create = TokenService(SqlTokens(engine)).create("alice", "new", frozenset({SCOPE_READ}))
        if allowed:
            await create
        else:
            with pytest.raises(errors.InvalidArgument, match="too many active"):
                await create
        await engine.dispose()

    asyncio.run(scenario())
