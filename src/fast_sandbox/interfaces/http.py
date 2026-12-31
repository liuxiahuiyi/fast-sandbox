"""Shared HTTP helpers and the outer ASGI middleware."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from fast_sandbox.core.errors import (
    InvalidArgument,
    PermissionDenied,
    SandboxError,
    Unauthenticated,
)
from fast_sandbox.core.identity import ALL_SCOPES, Principal
from fast_sandbox.interfaces.context import Services
from fast_sandbox.interfaces.mcp.bodies import Bodies
from fast_sandbox.interfaces.mcp.common import PRINCIPAL_KEY
from fast_sandbox.interfaces.mcp.transfer import TRANSFER, handle_transfer

_STATUS = {
    "UNAUTHENTICATED": 401,
    "FORBIDDEN": 403,
    "READ_ONLY": 403,
    "PROTECTED": 403,
    "NOT_FOUND": 404,
    "ALREADY_EXISTS": 409,
    "CONFLICT": 409,
    "TOO_LARGE": 413,
    "INVALID_ARGUMENT": 400,
    "QUOTA_EXCEEDED": 507,
}
_SECURITY_HEADERS = [
    (b"content-security-policy",
     b"default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
]  # fmt: skip


def error_response(error: SandboxError, challenge: str = "Bearer") -> JSONResponse:
    headers = {"WWW-Authenticate": challenge} if error.code == "UNAUTHENTICATED" else None
    return JSONResponse(
        {"error": error.code, "message": error.message},
        status_code=_STATUS.get(error.code, 400),
        headers=headers,
    )


def _is_transfer(scope: Scope) -> bool:
    return TRANSFER in parse_qs(scope["query_string"].decode("latin-1"), keep_blank_values=True)


class Gateway:
    """Authenticate /mcp with a Bearer credential and add security headers everywhere."""

    def __init__(self, app: ASGIApp, services: Services, max_body_bytes: int) -> None:
        self.app = app
        self.bodies = Bodies(max_body_bytes)
        self.services = services
        public = urlsplit(services.public_url).hostname or ""
        self.hosts = {"localhost", "127.0.0.1", "::1", public}
        # RFC 9728 3.1: the well-known prefix goes between the host and the path of the resource.
        base = urlsplit(services.public_url)
        self.metadata_path = f"/.well-known/oauth-protected-resource{base.path}/mcp"
        self.challenge = "Bearer"
        if services.platform_issuer:
            url = f"{base.scheme}://{base.netloc}{self.metadata_path}"
            self.challenge = f'Bearer resource_metadata="{url}"'

    def _check_source(self, scope: Scope) -> None:
        """Without authentication, stop other web sites from driving the server.

        The Host check defeats DNS rebinding and the Origin check cross-site requests.
        """
        headers = dict(scope["headers"])
        host = headers.get(b"host", b"").decode("latin-1")
        origin = headers.get(b"origin", b"").decode("latin-1")
        if urlsplit(f"//{host}").hostname not in self.hosts:
            raise PermissionDenied("unexpected Host header; use the address in server.public_url")
        if origin and urlsplit(origin).netloc != host:
            raise PermissionDenied("cross-origin requests are not allowed")

    async def _in_project(self, scope: Scope, who: Principal) -> Principal:
        """The caller acting in the project the request names."""
        name = dict(scope["headers"]).get(b"x-project", b"").decode("latin-1").strip()
        if not name:
            raise InvalidArgument("send the project name in the X-Project header")
        return await self.services.projects.enter(who, name)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_secured(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", []), *_SECURITY_HEADERS]
            await send(message)

        if scope["path"] == self.metadata_path and self.services.platform_issuer:
            metadata = {
                "resource": f"{self.services.public_url}/mcp",
                "authorization_servers": [self.services.platform_issuer],
                "bearer_methods_supported": ["header"],
                "scopes_supported": sorted(ALL_SCOPES),
            }
            await JSONResponse(metadata)(scope, receive, send_secured)
            return

        anonymous = self.services.anonymous
        if anonymous:
            try:
                self._check_source(scope)
            except SandboxError as error:
                await error_response(error)(scope, receive, send_secured)
                return
            scope[PRINCIPAL_KEY] = anonymous
        if scope["path"].rstrip("/") == "/mcp" and _is_transfer(scope):
            # Authenticated by its one-time ticket, not like other requests.
            try:
                await handle_transfer(self.services, scope, receive, send_secured)
            except SandboxError as error:  # raised before anything was sent
                await error_response(error, self.challenge)(scope, receive, send_secured)
            return
        if anonymous:
            if scope["path"].rstrip("/") == "/mcp":
                try:
                    scope[PRINCIPAL_KEY] = await self._in_project(scope, anonymous)
                except SandboxError as error:
                    await error_response(error)(scope, receive, send_secured)
                    return
        elif scope["path"].rstrip("/") == "/mcp":
            header = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
            kind, _, credential = header.partition(" ")
            try:
                if kind.lower() != "bearer" or not credential.strip():
                    raise Unauthenticated("a Bearer credential is required")
                who = await self.services.bearer.authenticate(credential.strip())
                scope[PRINCIPAL_KEY] = await self._in_project(scope, who)
            except SandboxError as error:
                await error_response(error, self.challenge)(scope, receive, send_secured)
                return
        if scope["path"].rstrip("/") != "/mcp" or scope["method"] != "POST":
            await self.app(scope, receive, send_secured)
            return
        try:
            async with self.bodies.admit(scope[PRINCIPAL_KEY].tenant, receive) as replay:
                await self.app(scope, replay, send_secured)
        except SandboxError as error:  # from reading the body, before the application ran
            await error_response(error)(scope, receive, send_secured)
