"""SQLAlchemy Core implementations of the persistence ports."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from sqlalchemy import Delete, Row, create_engine, delete, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from fast_sandbox.adapters.storage.schema import (
    access_tokens,
    metadata,
    mount_placeholders,
    project_members,
    projects,
    ui_sessions,
)
from fast_sandbox.ports.storage import ROLE_ADMIN, AccessToken, Placeholder, Project, UiSession


def create_tables(path: Path) -> None:
    """Create the database file and its tables. The file is readable by the service user only."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    engine = create_engine(f"sqlite:///{path}")
    try:
        metadata.create_all(engine)  # only what does not exist yet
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

    async def count_active(self, username: str, now: int) -> int:
        query = select(func.count()).select_from(access_tokens).where(
            access_tokens.c.username == username,
            access_tokens.c.revoked_at.is_(None),
            access_tokens.c.expires_at > now,
        )  # fmt: skip
        async with self._engine.connect() as db:
            return int((await db.execute(query)).scalar_one())

    async def purge(self, username: str, before: int, now: int, keep: int) -> None:
        mine = access_tokens.c.username == username
        ended = func.coalesce(access_tokens.c.revoked_at, access_tokens.c.expires_at)
        inactive = or_(access_tokens.c.revoked_at.is_not(None), access_tokens.c.expires_at <= now)
        newest = (
            select(access_tokens.c.id)
            .where(mine, inactive)
            .order_by(ended.desc(), access_tokens.c.id)
            .limit(keep)
        )
        stale = or_(ended < before, access_tokens.c.id.not_in(newest))
        async with self._engine.begin() as db:
            await db.execute(delete(access_tokens).where(mine, inactive, stale))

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

    async def add(self, tenant: str, project: str, placeholder: Placeholder) -> None:
        async with self._engine.begin() as db:
            await db.execute(self._delete(tenant, project, placeholder.path))
            await db.execute(
                insert(mount_placeholders).values(
                    tenant=tenant,
                    project=project,
                    path=placeholder.path,
                    kind=placeholder.kind,
                    created_at=int(time.time()),
                )
            )

    async def list_for(self, tenant: str, project: str) -> list[Placeholder]:
        query = select(mount_placeholders).where(
            mount_placeholders.c.tenant == tenant, mount_placeholders.c.project == project
        )
        async with self._engine.connect() as db:
            return [Placeholder(row.path, row.kind) for row in await db.execute(query)]

    async def remove(self, tenant: str, project: str, path: str) -> None:
        async with self._engine.begin() as db:
            await db.execute(self._delete(tenant, project, path))

    async def remove_project(self, project: str) -> None:
        async with self._engine.begin() as db:
            await db.execute(
                delete(mount_placeholders).where(mount_placeholders.c.project == project)
            )

    @staticmethod
    def _delete(tenant: str, project: str, path: str) -> Delete:
        return delete(mount_placeholders).where(
            mount_placeholders.c.tenant == tenant,
            mount_placeholders.c.project == project,
            mount_placeholders.c.path == path,
        )


def _project(row: Row[Any]) -> Project:
    return Project(row.name, bool(row.auto_join), row.created_by, row.created_at)


class SqlProjects:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def create(self, project: Project) -> bool:
        try:
            async with self._engine.begin() as db:
                await db.execute(
                    insert(projects).values(
                        name=project.name,
                        auto_join=project.auto_join,
                        created_by=project.created_by,
                        created_at=project.created_at,
                    )
                )
                await db.execute(
                    insert(project_members).values(
                        project=project.name,
                        username=project.created_by,
                        role=ROLE_ADMIN,
                        created_at=project.created_at,
                    )
                )
        except IntegrityError:
            return False
        return True

    async def get(self, name: str) -> Project | None:
        async with self._engine.connect() as db:
            row = (await db.execute(select(projects).where(projects.c.name == name))).first()
        return _project(row) if row else None

    async def list_all(self) -> list[Project]:
        async with self._engine.connect() as db:
            rows = await db.execute(select(projects).order_by(projects.c.name))
            return [_project(row) for row in rows]

    async def memberships(self, username: str) -> dict[str, str]:
        query = select(project_members).where(project_members.c.username == username)
        async with self._engine.connect() as db:
            return {row.project: row.role for row in await db.execute(query)}

    async def count_created_by(self, username: str) -> int:
        query = select(func.count()).select_from(projects).where(projects.c.created_by == username)
        async with self._engine.connect() as db:
            return int((await db.execute(query)).scalar_one())

    async def set_auto_join(self, name: str, auto_join: bool) -> None:
        statement = update(projects).where(projects.c.name == name)
        async with self._engine.begin() as db:
            await db.execute(statement.values(auto_join=auto_join))

    async def delete(self, name: str) -> None:
        async with self._engine.begin() as db:
            await db.execute(delete(project_members).where(project_members.c.project == name))
            await db.execute(delete(projects).where(projects.c.name == name))

    async def role(self, project: str, username: str) -> str | None:
        query = select(project_members.c.role).where(
            project_members.c.project == project, project_members.c.username == username
        )
        async with self._engine.connect() as db:
            row = (await db.execute(query)).first()
        return str(row.role) if row else None

    async def members(self, project: str) -> dict[str, str]:
        query = (
            select(project_members)
            .where(project_members.c.project == project)
            .order_by(project_members.c.username)
        )
        async with self._engine.connect() as db:
            return {row.username: row.role for row in await db.execute(query)}

    async def set_role(self, project: str, username: str, role: str) -> None:
        async with self._engine.begin() as db:
            await db.execute(self._member(project, username))
            await db.execute(
                insert(project_members).values(
                    project=project, username=username, role=role, created_at=int(time.time())
                )
            )

    async def remove_member(self, project: str, username: str) -> None:
        async with self._engine.begin() as db:
            await db.execute(self._member(project, username))

    @staticmethod
    def _member(project: str, username: str) -> Delete:
        return delete(project_members).where(
            project_members.c.project == project, project_members.c.username == username
        )
