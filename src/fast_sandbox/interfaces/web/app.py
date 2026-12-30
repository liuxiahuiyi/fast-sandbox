"""Assemble the ASGI application: MCP, the web API and the static UI."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, PlainTextResponse, Response
from starlette.routing import BaseRoute, Route
from starlette.types import ASGIApp

from fast_sandbox.interfaces.context import Services
from fast_sandbox.interfaces.http import Gateway
from fast_sandbox.interfaces.mcp.server import build_mcp
from fast_sandbox.interfaces.web.api import WebApi

_STATIC = Path(__file__).parent / "static"


def _file(name: str) -> Callable[[Request], Awaitable[Response]]:
    async def endpoint(request: Request) -> Response:
        return FileResponse(_STATIC / name, headers={"Cache-Control": "no-cache"})

    return endpoint


async def _health(request: Request) -> Response:
    return PlainTextResponse("ok")


def build_app(
    services: Services,
    *,
    ui: bool,
    startup: Callable[[], Awaitable[None]] | None = None,
    shutdown: Callable[[], Awaitable[None]] | None = None,
) -> ASGIApp:
    mcp = build_mcp(services)
    # JSON escaping can grow content, so leave headroom above the file size limit.
    max_body = services.files.write_max_bytes * 2 + 1024 * 1024
    mcp_app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        # Every request needs a Bearer credential, which DNS rebinding cannot supply.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        max_request_body_size=max_body,
    )

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        if startup:
            await startup()
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            if shutdown:
                await shutdown()

    routes: list[BaseRoute] = [*mcp_app.routes, Route("/healthz", _health)]
    if ui:
        routes += WebApi(services).routes()
        routes += [
            Route("/home", _file("index.html")),
            Route("/home/app.js", _file("app.js")),
            Route("/home/zip.js", _file("zip.js")),
            Route("/home/app.css", _file("app.css")),
        ]
    return Gateway(Starlette(routes=routes, lifespan=lifespan), services, max_body)
