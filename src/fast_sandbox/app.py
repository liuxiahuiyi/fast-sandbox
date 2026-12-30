"""Composition root: builds services from the configuration and wires adapters to ports."""

from __future__ import annotations

import asyncio
import logging
import os
import pwd
import shutil
import time
from dataclasses import dataclass
from importlib.metadata import entry_points
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import ASGIApp

from fast_sandbox.adapters.audit.jsonl import JsonlAudit
from fast_sandbox.adapters.auth.oidc import OidcProvider
from fast_sandbox.adapters.auth.platform_jwt import PlatformJwtVerifier
from fast_sandbox.adapters.auth.proxy_jwt import ProxyJwtProvider
from fast_sandbox.adapters.filesystem.jail import LocalTree
from fast_sandbox.adapters.sandbox.runtime import CapabilityError, Settings, create_sandbox
from fast_sandbox.adapters.storage.sql import (
    SqlPlaceholders,
    SqlProjects,
    SqlSessions,
    SqlTokens,
    create_database,
    create_tables,
)
from fast_sandbox.config import Config, ConfigError
from fast_sandbox.core.identity import ALL_SCOPES, Principal, tenant_for
from fast_sandbox.core.paths import TEMP_PREFIX, split
from fast_sandbox.interfaces.context import Services
from fast_sandbox.interfaces.web.app import build_app
from fast_sandbox.ports.identity import IdentityProvider
from fast_sandbox.services.audit import audited
from fast_sandbox.services.authentication import BearerAuthenticator, SessionService, TokenService
from fast_sandbox.services.execution import ExecutionService
from fast_sandbox.services.files import FileService
from fast_sandbox.services.gate import ProjectGate
from fast_sandbox.services.projects import ProjectService
from fast_sandbox.services.replace import kept_name, original_name
from fast_sandbox.services.search import SearchService
from fast_sandbox.services.skills import check_skill
from fast_sandbox.services.tenancy import SHARED_SKILLS, TRASH, Layout
from fast_sandbox.services.tree import TreeService
from fast_sandbox.services.usage import Usage
from fast_sandbox.services.workspace import Workspace

log = logging.getLogger(__name__)
PLUGIN_GROUP = "fast_sandbox.identity_providers"
__all__ = [
    "Application",
    "CapabilityError",
    "create_application",
    "create_project",
    "service_home",
    "skill_report",
    "skill_roots",
    "token_service",
]


def service_home() -> str:
    """HOME of the user running the service; the sandbox uses the same path."""
    return pwd.getpwuid(os.getuid()).pw_dir


@dataclass
class Application:
    services: Services
    engine: AsyncEngine
    audit: JsonlAudit
    sandbox_report: dict[str, str]
    asgi: ASGIApp

    async def close(self) -> None:
        await self.engine.dispose()
        self.audit.close()


def token_service(config: Config) -> tuple[TokenService, AsyncEngine]:
    """For the local ``token`` command, without probing the sandbox."""
    create_tables(config.database.path)
    engine = create_database(config.database.path)
    return TokenService(SqlTokens(engine), allow_never=config.auth.pat_allow_never), engine


def create_project(config: Config, user: str, name: str, *, auto_join: bool) -> None:
    """For the local ``project`` command: servers without the web page need it too."""

    async def create() -> None:
        _prepare_directories(config)
        create_tables(config.database.path)
        engine = create_database(config.database.path)
        audit = JsonlAudit(config.audit.path, config.audit.max_mb * 1024 * 1024, config.audit.keep)
        repository = SqlProjects(engine)
        projects = ProjectService(
            repository,
            SqlPlaceholders(engine),
            _layout(config),
            ProjectGate(repository),
            audit,
            per_user=config.limits.projects_per_user,
        )
        who = Principal(tenant_for(user), user, ALL_SCOPES, "cli", project=name)
        try:
            args = {"name": name, "auto_join": auto_join}
            async with audited(audit, who, "create_project", args):
                await projects.create(who, name, auto_join)
        finally:
            await engine.dispose()
            audit.close()

    asyncio.run(create())


def _layout(config: Config) -> Layout:
    tenancy = config.tenancy
    workspace = LocalTree(str(tenancy.workspace_root.resolve()))
    homes = LocalTree(str(tenancy.tenant_home_root.resolve()))
    try:
        return Layout(workspace, homes, LocalTree, split(service_home()))
    except ValueError as error:
        raise ConfigError(str(error)) from error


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


def _identity_provider(config: Config) -> IdentityProvider | None:
    ui = config.ui
    if not ui.enabled or config.auth.disabled:
        return None
    claim = config.auth.user_claim
    if ui.login == "oidc" and ui.oidc_issuer and ui.oidc_client_id:
        secret = None
        if ui.oidc_client_secret_file:
            secret = ui.oidc_client_secret_file.read_text(encoding="utf-8").strip()
        return OidcProvider(ui.oidc_issuer, ui.oidc_client_id, secret, claim, ui.oidc_user_source)
    if ui.login == "proxy-jwt" and ui.proxy_header and ui.proxy_public_key:
        return ProxyJwtProvider(ui.proxy_header, ui.proxy_public_key, claim)
    for plugin in entry_points(group=PLUGIN_GROUP, name=ui.login):
        provider: IdentityProvider = plugin.load()(options=ui.options, user_claim=claim)
        return provider
    raise ConfigError(f'unknown ui.login "{ui.login}": no plugin named so is installed')


def _prepare_directories(config: Config) -> None:
    tenancy = config.tenancy
    for directory in (tenancy.workspace_root, tenancy.tenant_home_root):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not os.access(directory, os.W_OK):
            raise ConfigError(f"directory is not writable: {directory}")
    if os.getuid() == 0:
        log.warning("running as root; prefer an unprivileged service user")


def _restore(directory: str, aside: str) -> None:
    """A folder was set aside for a replacement that never finished: give it back."""
    name = original_name(aside)
    target = os.path.join(directory, name)
    if os.path.lexists(target):
        target = os.path.join(directory, kept_name(name))
    try:
        os.rename(os.path.join(directory, aside), target)
    except OSError as error:
        log.warning("cannot restore %s: %s", target, error)


def remove_stale_uploads(config: Config) -> None:
    """Temporary files and folders left behind by a killed process."""
    tenancy = config.tenancy
    cutoff = time.time() - 3600
    for root in (tenancy.workspace_root, tenancy.tenant_home_root):
        for directory, folders, files in os.walk(root):
            for name in [n for n in folders if original_name(n)]:
                folders.remove(name)  # not walked: it moves
                _restore(directory, name)
            for name in [*folders, *files]:
                path = os.path.join(directory, name)
                if not name.startswith(TEMP_PREFIX):
                    continue
                # Tenants control these trees. A file that cannot be removed must not stop the
                # server from starting.
                try:
                    if os.lstat(path).st_mtime >= cutoff:
                        continue
                    if name in folders and not os.path.islink(path):
                        shutil.rmtree(path, ignore_errors=True)
                        folders.remove(name)
                    else:
                        os.unlink(path)
                except OSError as error:
                    log.warning("cannot remove the stale upload %s: %s", path, error)


def create_application(config: Config) -> Application:
    _prepare_directories(config)
    remove_stale_uploads(config)
    create_tables(config.database.path)
    engine = create_database(config.database.path)
    audit = JsonlAudit(config.audit.path, config.audit.max_mb * 1024 * 1024, config.audit.keep)

    limits = config.limits
    layout = _layout(config)

    layout.empty_trash()
    mb = 1024 * 1024
    projects = SqlProjects(engine)
    gate = ProjectGate(projects)
    usage = Usage(
        storage_max_bytes=limits.storage_mb * mb,
        home_max_bytes=limits.home_mb * mb,
        max_files=limits.max_files,
    )
    workspace = Workspace(layout, gate, usage)
    files = FileService(
        workspace,
        read_max_bytes=limits.read_mb * mb,
        write_max_bytes=limits.read_mb * mb,  # what a tool can read back
    )
    sandbox = create_sandbox(
        Settings(
            network=config.sandbox.network,
            memory=config.sandbox.memory_bytes,
            cpu_percent=config.sandbox.cpu_percent,
            allow_degraded=frozenset(config.sandbox.allow_degraded),
            required_commands=config.sandbox.required_commands,
            max_concurrency=config.sandbox.max_concurrency,
        )
    )
    for name, value in sandbox.report.items():
        log.info("sandbox %s: %s", name, value)
    placeholders = SqlPlaceholders(engine)
    execution = ExecutionService(
        workspace,
        sandbox,
        placeholders,
        default_timeout=config.sandbox.timeout,
        max_concurrency=config.sandbox.max_concurrency,
        max_per_tenant=config.sandbox.max_per_tenant,
    )

    anonymous = None
    if config.auth.disabled:
        name = config.auth.disabled_user
        anonymous = Principal(
            name,
            tenant_for(name),
            ALL_SCOPES,
            "anonymous",
            admin=name in config.auth.admins,
        )
        log.warning("AUTHENTICATION IS DISABLED: every request acts as user %s", name)
    public_url = config.server.public_url
    auth = config.auth
    platform = (
        PlatformJwtVerifier(
            auth.platform_issuer,
            auth.platform_jwks,
            f"{public_url}/mcp",
            user_claims=tuple(auth.platform_user_claim),
            max_lifetime=auth.platform_max_lifetime,
            default_scopes=auth.platform_default_scopes,
            actor_claim=auth.platform_actor_claim,
        )
        if auth.platform_issuer and auth.platform_jwks
        else None
    )
    tokens = TokenService(SqlTokens(engine), allow_never=auth.pat_allow_never)
    services = Services(
        files=files,
        search=SearchService(workspace, read_max_bytes=limits.read_mb * mb),
        tree=TreeService(
            workspace, max_bytes=limits.upload_mb * mb, shared_max_bytes=limits.shared_mb * mb
        ),
        execution=execution,
        projects=ProjectService(
            projects,
            placeholders,
            layout,
            gate,
            audit,
            per_user=limits.projects_per_user,
            on_delete=usage.forget_project,
        ),
        bearer=BearerAuthenticator(tokens, platform, auth.admins),
        tokens=tokens,
        sessions=SessionService(SqlSessions(engine), admins=auth.admins),
        audit=audit,
        provider=_identity_provider(config),
        public_url=public_url,
        upload_max_bytes=limits.upload_mb * 1024 * 1024,
        anonymous=anonymous,
        platform_issuer=auth.platform_issuer if platform else None,
    )

    async def shutdown() -> None:
        await application.close()

    asgi = build_app(services, ui=config.ui.enabled, shutdown=shutdown)
    application = Application(services, engine, audit, sandbox.report, asgi)
    return application
