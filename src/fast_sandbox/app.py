"""Composition root: builds services from the configuration and wires adapters to ports."""

from __future__ import annotations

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
    SqlSessions,
    SqlTokens,
    create_database,
    migrate,
)
from fast_sandbox.config import Config, ConfigError
from fast_sandbox.core.identity import ALL_SCOPES, Principal, tenant_for
from fast_sandbox.core.paths import TEMP_PREFIX, split
from fast_sandbox.interfaces.context import Services
from fast_sandbox.interfaces.web.app import build_app
from fast_sandbox.ports.identity import IdentityProvider
from fast_sandbox.services.authentication import BearerAuthenticator, SessionService, TokenService
from fast_sandbox.services.execution import ExecutionService
from fast_sandbox.services.files import FileService
from fast_sandbox.services.skills import Catalog, check_skill
from fast_sandbox.services.tenancy import Tenants
from fast_sandbox.services.tree import TreeService

log = logging.getLogger(__name__)
PLUGIN_GROUP = "fast_sandbox.identity_providers"
__all__ = [
    "Application",
    "CapabilityError",
    "create_application",
    "service_home",
    "skill_report",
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
    migrate(config.database.path)
    engine = create_database(config.database.path)
    return TokenService(SqlTokens(engine), allow_never=config.auth.pat_allow_never), engine


def skill_report(root: Path) -> dict[str, str | None]:
    """Problem (or None) of every directory below a skills root."""
    tree = LocalTree(str(root.resolve()))
    return {e.name: check_skill(tree, (e.name,)) for e in tree.listdir(()) if e.kind == "dir"}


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
    tenancy.workspace_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    shared = [tenancy.shared_root, tenancy.shared_skills_root, *config.sandbox.shared_home]
    for directory in filter(None, shared):
        if not directory.is_dir():
            raise ConfigError(f"shared directory does not exist: {directory}")
        if config.auth.admins and not os.access(directory, os.W_OK):
            log.warning("administrators cannot change %s: not writable", directory)
    if os.getuid() == 0:
        log.warning("running as root; prefer an unprivileged service user")


def remove_stale_uploads(config: Config) -> None:
    """Temporary files and folders left behind by a killed process."""
    tenancy = config.tenancy
    roots = [tenancy.workspace_root, tenancy.shared_root, tenancy.shared_skills_root]
    cutoff = time.time() - 3600
    for root in filter(None, [*roots, *config.sandbox.shared_home]):
        for directory, folders, files in os.walk(root):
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
    migrate(config.database.path)
    engine = create_database(config.database.path)
    audit = JsonlAudit(config.audit.path, config.audit.max_mb * 1024 * 1024, config.audit.keep)

    tenancy, limits = config.tenancy, config.limits
    workspace = LocalTree(str(tenancy.workspace_root.resolve()))
    shared = LocalTree(str(tenancy.shared_root.resolve())) if tenancy.shared_root else None
    skills = (
        LocalTree(str(tenancy.shared_skills_root.resolve())) if tenancy.shared_skills_root else None
    )
    homes = tuple(LocalTree(str(p.resolve())) for p in config.sandbox.shared_home)
    try:
        tenants = Tenants(workspace, LocalTree, split(service_home()))
    except ValueError as error:
        raise ConfigError(str(error)) from error
    if tenancy.tenant != "dynamic":
        tenants.open(tenancy.tenant)

    files = FileService(
        tenants,
        shared,
        Catalog(skills, homes),
        read_max_bytes=limits.read_mb * 1024 * 1024,
        write_max_bytes=limits.read_mb * 1024 * 1024,  # what a tool can read back
        storage_max_bytes=limits.storage_mb * 1024 * 1024,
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
    execution = ExecutionService(
        files,
        sandbox,
        SqlPlaceholders(engine),
        default_timeout=config.sandbox.timeout,
        max_concurrency=config.sandbox.max_concurrency,
        max_per_tenant=config.sandbox.max_per_tenant,
    )

    anonymous = None
    if config.auth.disabled:
        name = config.auth.disabled_user
        anonymous = Principal(
            name,
            tenant_for(name, tenancy.tenant),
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
        tree=TreeService(files, max_bytes=limits.upload_mb * 1024 * 1024),
        execution=execution,
        bearer=BearerAuthenticator(tokens, platform, tenancy.tenant, auth.admins),
        tokens=tokens,
        sessions=SessionService(SqlSessions(engine), tenancy.tenant, admins=auth.admins),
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
