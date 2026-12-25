"""SQLAlchemy Core implementations of the persistence ports."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import Row, create_engine, delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from fast_sandbox.adapters.storage.schema import access_tokens, mount_placeholders, ui_sessions
from fast_sandbox.ports.storage import AccessToken, Placeholder, UiSession

_MIGRATIONS = Path(__file__).parent / "migrations"


def migrate(path: Path) -> None:
    """Create or upgrade the database file. The file is readable by the service user only."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as connection:
            config = AlembicConfig()
            config.set_main_option("script_location", str(_MIGRATIONS))
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
    finally:
        engine.dispose()


def create_database(path: Path) -> AsyncEngine:
    return create_async_engine(f"sqlite+aiosqlite:///{path}", connect_args={"timeout": 30})


def _token(row: Row[Any]) -> AccessToken:
    return AccessToken(
        id=row.id,
        username=row.username,
        name=row.name,
        scopes=frozenset(row.scopes.split()),
        created_at=row.created_at,
        expires_at=row.expires_at,
        revoked_at=row.revoked_at,
        last_used_at=row.last_used_at,
    )


class SqlTokens:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def add(self, token: AccessToken, secret_hash: str) -> None:
        async with self._engine.begin() as db:
            await db.execute(
                insert(access_tokens).values(
                    id=token.id,
                    username=token.username,
                    name=token.name,
                    hash=secret_hash,
                    scopes=" ".join(sorted(token.scopes)),
                    created_at=token.created_at,
                    expires_at=token.expires_at,
                )
            )

    async def find_by_hash(self, secret_hash: str) -> AccessToken | None:
        async with self._engine.connect() as db:
            query = select(access_tokens).where(access_tokens.c.hash == secret_hash)
            row = (await db.execute(query)).first()
        return _token(row) if row else None

    async def list_for(self, username: str) -> list[AccessToken]:
        query = (
            select(access_tokens)
            .where(access_tokens.c.username == username)
            .order_by(access_tokens.c.created_at.desc())
        )
        async with self._engine.connect() as db:
            return [_token(row) for row in await db.execute(query)]

    async def revoke(self, username: str, token_id: str, at: int) -> bool:
        statement = (
            update(access_tokens)
            .where(
                access_tokens.c.id == token_id,
                access_tokens.c.username == username,
                access_tokens.c.revoked_at.is_(None),
            )
            .values(revoked_at=at)
        )
        async with self._engine.begin() as db:
            return (await db.execute(statement)).rowcount > 0

    async def touch(self, token_id: str, at: int) -> None:
        statement = update(access_tokens).where(access_tokens.c.id == token_id)
        async with self._engine.begin() as db:
            await db.execute(statement.values(last_used_at=at))


class SqlSessions:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def add(self, id_hash: str, session: UiSession) -> None:
        async with self._engine.begin() as db:
            await db.execute(
                insert(ui_sessions).values(
                    id_hash=id_hash,
                    username=session.username,
                    csrf_token=session.csrf_token,
                    expires_at=session.expires_at,
                )
            )

    async def get(self, id_hash: str) -> UiSession | None:
        query = select(ui_sessions).where(ui_sessions.c.id_hash == id_hash)
        async with self._engine.connect() as db:
            row = (await db.execute(query)).first()
        return UiSession(row.username, row.csrf_token, row.expires_at) if row else None

    async def delete(self, id_hash: str) -> None:
        async with self._engine.begin() as db:
            await db.execute(delete(ui_sessions).where(ui_sessions.c.id_hash == id_hash))

    async def purge_expired(self, now: int) -> None:
        async with self._engine.begin() as db:
            await db.execute(delete(ui_sessions).where(ui_sessions.c.expires_at <= now))


class SqlPlaceholders:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def add(self, tenant: str, placeholder: Placeholder) -> None:
        async with self._engine.begin() as db:
            await self._delete(db, tenant, placeholder.path)
            await db.execute(
                insert(mount_placeholders).values(
                    tenant=tenant,
                    path=placeholder.path,
                    kind=placeholder.kind,
                    created_at=int(time.time()),
                )
            )

    async def list_for(self, tenant: str) -> list[Placeholder]:
        query = select(mount_placeholders).where(mount_placeholders.c.tenant == tenant)
        async with self._engine.connect() as db:
            return [Placeholder(row.path, row.kind) for row in await db.execute(query)]

    async def remove(self, tenant: str, path: str) -> None:
        async with self._engine.begin() as db:
            await self._delete(db, tenant, path)

    @staticmethod
    async def _delete(db: Any, tenant: str, path: str) -> None:
        await db.execute(
            delete(mount_placeholders).where(
                mount_placeholders.c.tenant == tenant, mount_placeholders.c.path == path
            )
        )
