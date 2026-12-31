"""The services the transport layers are given by the composition root."""

from __future__ import annotations

from dataclasses import dataclass

from fast_sandbox.core.identity import Principal
from fast_sandbox.interfaces.receiving import Uploads
from fast_sandbox.ports.audit import AuditSink
from fast_sandbox.ports.identity import IdentityProvider
from fast_sandbox.services.authentication import BearerAuthenticator, SessionService, TokenService
from fast_sandbox.services.execution import ExecutionService
from fast_sandbox.services.files import FileService
from fast_sandbox.services.packing import PackService
from fast_sandbox.services.projects import ProjectService
from fast_sandbox.services.search import SearchService
from fast_sandbox.services.tickets import TicketService
from fast_sandbox.services.tree import TreeService


@dataclass
class Services:
    files: FileService
    search: SearchService
    tree: TreeService
    packing: PackService
    tickets: TicketService
    uploads: Uploads
    execution: ExecutionService
    projects: ProjectService
    bearer: BearerAuthenticator
    tokens: TokenService
    sessions: SessionService
    audit: AuditSink
    provider: IdentityProvider | None
    public_url: str
    upload_max_bytes: int
    anonymous: Principal | None = None  # set when authentication is disabled
    platform_issuer: str | None = None  # set when agent platform tokens are accepted
