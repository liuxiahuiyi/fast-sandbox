"""Wiring of the server."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import ASGIApp

from fast_sandbox.adapters.audit.jsonl import JsonlAudit
from fast_sandbox.adapters.sandbox.runtime import Settings, create_sandbox
from fast_sandbox.adapters.storage.sql import (
    SqlPlaceholders,
    SqlProjects,
    SqlSessions,
    SqlTokens,
    create_database,
    create_tables,
)
from fast_sandbox.app.identity import anonymous_principal, identity_provider, platform_verifier
from fast_sandbox.app.storage import claim_data, open_audit, open_layout, prepare_directories
from fast_sandbox.config import Config
from fast_sandbox.interfaces.asgi import build_app
from fast_sandbox.interfaces.context import Services
from fast_sandbox.interfaces.receiving import Uploads
from fast_sandbox.services.authentication import BearerAuthenticator, SessionService, TokenService
from fast_sandbox.services.execution import ExecutionService
from fast_sandbox.services.files import FileService
from fast_sandbox.services.gate import ProjectGate
from fast_sandbox.services.maintenance import remove_stale_uploads
from fast_sandbox.services.packing import PackService
from fast_sandbox.services.projects import ProjectService
from fast_sandbox.services.search import SearchService
from fast_sandbox.services.tickets import TicketService
from fast_sandbox.services.tree import TreeService
from fast_sandbox.services.usage import Usage
from fast_sandbox.services.workspace import Workspace

log = logging.getLogger(__name__)


@dataclass
class Application:
    services: Services
    engine: AsyncEngine
    audit: JsonlAudit
    sandbox_report: dict[str, str]
    asgi: ASGIApp
    claim: int | None = None  # the lock on the data directories, when this process holds it

    async def close(self) -> None:
        await self.engine.dispose()
        self.audit.close()
        if self.claim is not None:
            os.close(self.claim)
            self.claim = None


def create_application(config: Config) -> Application:
    prepare_directories(config)
    # Another process may be serving from here (``check-env`` runs this too): then leave its
    # temporary files alone.
    claim = claim_data(config)
    if claim is not None:
        remove_stale_uploads((config.tenancy.workspace_root, config.tenancy.tenant_home_root))
    create_tables(config.database.path)
    engine = create_database(config.database.path)
    audit = open_audit(config)

    limits = config.limits
    layout = open_layout(config)

    if claim is not None:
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

    anonymous = anonymous_principal(config)
    public_url = config.server.public_url
    auth = config.auth
    platform = platform_verifier(config)
    tokens = TokenService(SqlTokens(engine), allow_never=auth.pat_allow_never)
    services = Services(
        files=files,
        search=SearchService(workspace, read_max_bytes=limits.read_mb * mb),
        tree=TreeService(
            workspace, max_bytes=limits.upload_mb * mb, shared_max_bytes=limits.shared_mb * mb
        ),
        packing=PackService(workspace, max_bytes=limits.upload_mb * mb),
        tickets=TicketService(),
        uploads=Uploads(),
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
        provider=identity_provider(config),
        public_url=public_url,
        upload_max_bytes=limits.upload_mb * mb,
        anonymous=anonymous,
        platform_issuer=auth.platform_issuer if platform else None,
    )

    async def shutdown() -> None:
        await application.close()

    asgi = build_app(services, ui=config.ui.enabled, shutdown=shutdown)
    application = Application(services, engine, audit, sandbox.report, asgi, claim)
    return application
