"""Signing in and out, and who is signed in."""

from __future__ import annotations

import contextlib
import json
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from fast_sandbox.core.errors import Unauthenticated
from fast_sandbox.core.identity import Principal
from fast_sandbox.interfaces.bearer import bearer_credential
from fast_sandbox.interfaces.context import Services
from fast_sandbox.interfaces.web.guard import SESSION_COOKIE, Endpoints
from fast_sandbox.ports.identity import RedirectIdentityProvider

STATE_COOKIE = "fs_login"


class SessionEndpoints(Endpoints):
    def __init__(self, services: Services) -> None:
        super().__init__(services)
        self.secure = urlsplit(services.public_url).scheme == "https"
        self.callback = f"{services.public_url}/home/callback"

    def _start_session(self, response: Response, session_id: str) -> None:
        response.set_cookie(
            SESSION_COOKIE,
            session_id,
            max_age=self.services.sessions.ttl_seconds,
            httponly=True,
            secure=self.secure,
            samesite="strict",
        )

    async def me(self, request: Request) -> Response:
        provider = self.services.provider
        if bearer_credential(request.headers.get("authorization", "")):
            return JSONResponse(self._profile(await self._reader(request), ""))
        username = None
        try:
            who, csrf = await self._who(request)
        except Unauthenticated:
            username = await provider.from_headers(request.headers) if provider else None
            if username is None:
                raise
        else:
            # A gateway that now names someone else takes over from the previous session.
            if provider and not self.services.anonymous:
                with contextlib.suppress(Unauthenticated):
                    username = await provider.from_headers(request.headers)
            if username == who.username:
                username = None
            elif username is not None:
                await self.services.sessions.destroy(request.cookies.get(SESSION_COOKIE, ""))
        if username is not None:
            session_id = await self.services.sessions.create(username)
            who, csrf = await self.services.sessions.resolve(session_id)
            response = JSONResponse(self._profile(who, csrf))
            self._start_session(response, session_id)
            return response
        return JSONResponse(self._profile(who, csrf))

    def _profile(self, who: Principal, csrf: str) -> dict[str, Any]:
        return {
            "username": who.username,
            "tenant": who.tenant,
            "system_admin": who.admin,
            "home": self.services.files.home,
            "csrf_token": csrf,
            "upload_max_bytes": self.services.upload_max_bytes,
            "read_max_bytes": self.services.files.read_max_bytes,
            "mcp_url": f"{self.services.public_url}/mcp",
            "token_never_allowed": self.services.tokens.allow_never,
        }

    async def login(self, request: Request) -> Response:
        provider = self.services.provider
        if not isinstance(provider, RedirectIdentityProvider):
            # A gateway signs users in: loading the page again is all there is to do.
            return RedirectResponse(f"{self.services.public_url}/home", status_code=302)
        redirect = await provider.begin(self.callback)
        response = RedirectResponse(redirect.url, status_code=302)
        response.set_cookie(
            STATE_COOKIE,
            quote(json.dumps(redirect.state)),
            max_age=600,
            path="/home",
            httponly=True,
            secure=self.secure,
            samesite="lax",  # sent when the identity provider redirects back
        )
        return response

    async def login_callback(self, request: Request) -> Response:
        provider = self.services.provider
        if not isinstance(provider, RedirectIdentityProvider):
            raise Unauthenticated("this server does not use redirect login")
        try:
            state = json.loads(unquote(request.cookies.get(STATE_COOKIE, "")) or "{}")
        except ValueError:
            state = {}
        username = await provider.complete(request.query_params, state, self.callback)
        response = RedirectResponse(f"{self.services.public_url}/home", status_code=302)
        self._start_session(response, await self.services.sessions.create(username))
        response.delete_cookie(STATE_COOKIE, path="/home")
        return response

    async def logout(self, request: Request) -> Response:
        await self._session_writer(request)
        await self.services.sessions.destroy(request.cookies.get(SESSION_COOKIE, ""))
        response = JSONResponse({})
        response.delete_cookie(SESSION_COOKIE)
        return response
