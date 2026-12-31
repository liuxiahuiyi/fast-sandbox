"""File transfers on the MCP address.

The commands returned by the ``upload`` and ``download`` tools post to ``/mcp?transfer=...`` like
an MCP request, with a Bearer credential and the project header, so that whatever lets MCP
through, a gateway for one, lets the transfer through too. The credential is a one-time ticket:
the caller's own credential stays on the server and is checked again here, with the same rights
and rules as any other request of theirs.
"""

from __future__ import annotations

import asyncio
import tempfile

from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.types import Receive, Scope, Send

from fast_sandbox.core.errors import (
    InvalidArgument,
    NotFound,
    TooLarge,
    Unauthenticated,
)
from fast_sandbox.core.identity import SCOPE_WRITE, Principal
from fast_sandbox.core.paths import normalize_name
from fast_sandbox.interfaces.context import Services
from fast_sandbox.interfaces.downloads import download_response
from fast_sandbox.services.audit import audited
from fast_sandbox.services.tickets import Transfer

TRANSFER = "transfer"  # the query parameter that makes a request on /mcp a transfer
_MEMORY_BYTES = 8 * 1024 * 1024  # larger uploads go to disk


async def handle_transfer(services: Services, scope: Scope, receive: Receive, send: Send) -> None:
    """Raises ``SandboxError`` before anything has been sent."""
    request = Request(scope, receive)
    try:
        response = await _respond(services, request)
    except ClientDisconnect:  # cancelled: nothing to report, or to whom
        response = Response(status_code=400)
    await response(scope, receive, send)


async def _caller(services: Services, ticket: Transfer) -> Principal:
    """Who the ticket was issued to, as they are now."""
    if ticket.credential is None:
        if services.anonymous is None:
            raise Unauthenticated("a Bearer credential is required")
        who = services.anonymous
    else:
        who = await services.bearer.authenticate(ticket.credential)
    who = await services.projects.enter(who, ticket.project)
    if who.project_id != ticket.project_id:  # deleted, and the name used again
        raise NotFound("no such project")
    return who


async def _respond(services: Services, request: Request) -> Response:
    if request.method != "POST":
        return Response(status_code=405, headers={"Allow": "POST"})
    kind, _, secret = request.headers.get("authorization", "").partition(" ")
    if kind.lower() != "bearer" or not secret.strip():
        raise Unauthenticated("a Bearer credential is required")
    ticket = services.tickets.redeem(secret.strip())
    who = await _caller(services, ticket)
    query = request.query_params
    if query[TRANSFER] != ticket.action:
        raise InvalidArgument("this credential is for another transfer")
    if ticket.action == "download":
        return await download_response(services, who, ticket.path)
    if query.get("kind") not in ("file", "folder"):
        raise InvalidArgument("not a transfer request")
    return await _upload(services, who, request, ticket, query["kind"] == "folder")


async def _upload(
    services: Services, who: Principal, request: Request, ticket: Transfer, folder: bool
) -> Response:
    """Put a file, or a folder sent as a zip archive, into the directory of the ticket.

    Only the caller's own tree and HOME can be written, never shared content: like the other
    tools, an agent acting wrongly must not affect other users, also an administrator's agent.
    """
    who.require(SCOPE_WRITE)  # before anything is read
    limit = services.upload_max_bytes
    directory = ticket.path
    target = f"{directory.rstrip('/')}/{normalize_name(ticket.name)}"
    with tempfile.SpooledTemporaryFile(max_size=_MEMORY_BYTES) as spool:
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise TooLarge(f"upload at most {limit} bytes")
            await asyncio.to_thread(spool.write, chunk)
        spool.seek(0)
        answer: dict[str, object]
        if folder:
            args = {"scope": "personal", "path": directory}
            async with audited(services.audit, who, "upload_tree", args) as record:
                done = await services.tree.upload(
                    who, "personal", directory, spool, name=ticket.name
                )
                record.update(
                    result=done.path, files=done.files, bytes=done.size, sha256=done.sha256
                )
            answer = {"path": done.path, "files": done.files, "size": done.size}
        else:
            args = {"path": target, "scope": "personal"}
            async with audited(services.audit, who, "upload", args) as record:
                written = await services.files.write(
                    who, target, iter(lambda: spool.read(65536), b""), max_bytes=limit
                )
                record.update(bytes=written.size, sha256=written.sha256)
            answer = {"path": target, "size": written.size}
    return JSONResponse(answer, status_code=201)
