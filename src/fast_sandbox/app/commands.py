"""What the local command line does without starting the server."""

from __future__ import annotations

import asyncio
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncEngine

from fast_sandbox.adapters.filesystem.jail import LocalTree
from fast_sandbox.adapters.storage.sql import (
    SqlPlaceholders,
    SqlProjects,
    SqlTokens,
    create_database,
    create_tables,
)
from fast_sandbox.app.storage import open_audit, open_layout, prepare_directories
from fast_sandbox.config import Config
from fast_sandbox.core.identity import ALL_SCOPES, Principal, tenant_for
from fast_sandbox.ports.storage import AccessToken
from fast_sandbox.services.audit import audited
from fast_sandbox.services.authentication import TokenService
from fast_sandbox.services.gate import ProjectGate
from fast_sandbox.services.projects import ProjectService
from fast_sandbox.services.skills import check_skill
from fast_sandbox.services.tenancy import SHARED_SKILLS, TRASH


def token_service(config: Config) -> tuple[TokenService, AsyncEngine]:
    """For the local ``token`` command, without probing the sandbox."""
    create_tables(config.database.path)
    engine = create_database(config.database.path)
    return TokenService(SqlTokens(engine), allow_never=config.auth.pat_allow_never), engine


def create_token(
    config: Config, user: str, name: str, scopes: frozenset[str], days: int
) -> tuple[str, AccessToken]:
    """For the local ``token`` command. Audited as the web page's tokens are."""

    async def create() -> tuple[str, AccessToken]:
        prepare_directories(config)
        service, engine = token_service(config)
        audit = open_audit(config)
        who = Principal(tenant_for(user), user, ALL_SCOPES, "cli")
        try:
            args = {"name": name, "scopes": sorted(scopes), "days": days}
            async with audited(audit, who, "create_access_token", args) as record:
                secret, token = await service.create(user, name, scopes, days)
                record["token_id"] = token.id
            return secret, token
        finally:
            await engine.dispose()
            audit.close()

    return asyncio.run(create())


def create_project(config: Config, user: str, name: str, *, auto_join: bool) -> None:
    """For the local ``project`` command: servers without the web page need it too."""

    async def create() -> None:
        prepare_directories(config)
        create_tables(config.database.path)
        engine = create_database(config.database.path)
        audit = open_audit(config)
        repository = SqlProjects(engine)
        projects = ProjectService(
            repository,
            SqlPlaceholders(engine),
            open_layout(config),
            ProjectGate(repository),
            audit,
            per_user=config.limits.projects_per_user,
        )
        # Whoever can run this on the server acts as a system administrator; ``user`` is the one
        # who will administer the project.
        who = Principal(tenant_for(user), user, ALL_SCOPES, "cli", project=name, admin=True)
        try:
            args = {"name": name, "auto_join": auto_join}
            async with audited(audit, who, "create_project", args):
                await projects.create(who, name, auto_join)
        finally:
            await engine.dispose()
            audit.close()

    asyncio.run(create())


def skill_report(root: Path) -> dict[str, str | None]:
    """Problem (or None) of every directory below a skills root."""
    tree = LocalTree(str(root.resolve()))
    return {e.name: check_skill(tree, (e.name,)) for e in tree.listdir(()) if e.kind == "dir"}


def skill_roots(config: Config, project: str | None = None) -> dict[str, Path]:
    """The shared skills directory of every project, or of one."""
    workspace = config.tenancy.workspace_root
    if project is None:
        names = sorted(p.name for p in workspace.glob("*") if p.name != TRASH)
    else:
        names = [project]
    found = {name: workspace / name / SHARED_SKILLS for name in names}
    return {name: path for name, path in found.items() if path.is_dir()}
