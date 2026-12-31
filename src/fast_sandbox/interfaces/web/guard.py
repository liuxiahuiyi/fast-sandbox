"""Who is asking, and in which project: what every endpoint starts with."""

from __future__ import annotations

import hmac
from urllib.parse import urlsplit

from starlette.requests import Request

from fast_sandbox.core.errors import PermissionDenied
from fast_sandbox.core.identity import Principal
from fast_sandbox.interfaces.bearer import bearer_credential
from fast_sandbox.interfaces.context import Services

SESSION_COOKIE = "fs_session"


class Endpoints:
    """The base of each group of endpoints."""

    def __init__(self, services: Services) -> None:
        self.services = services
        parsed = urlsplit(services.public_url)
        self.origin = f"{parsed.scheme}://{parsed.netloc}"

    async def _who(self, request: Request) -> tuple[Principal, str]:
        if self.services.anonymous:
            return self.services.anonymous, ""
        return await self.services.sessions.resolve(request.cookies.get(SESSION_COOKIE, ""))

    async def _reader(self, request: Request) -> Principal:
        """A Bearer credential if one is sent, otherwise the browser session."""
        if self.services.anonymous:
            return self.services.anonymous
        if credential := bearer_credential(request.headers.get("authorization", "")):
            return await self.services.bearer.authenticate(credential)
        return (await self._who(request))[0]

    async def _writer(self, request: Request) -> Principal:
        """A state-changing file request. CSRF protection applies to browser sessions only."""
        if bearer_credential(request.headers.get("authorization", "")):
            return await self._reader(request)
        return await self._session_writer(request)

    async def _session_writer(self, request: Request) -> Principal:
        """A state-changing request that needs the browser session, origin and CSRF token."""
        who, csrf = await self._who(request)
        if self.services.anonymous:  # the gateway has checked Host and Origin
            return who
        if request.headers.get("origin") != self.origin:
            raise PermissionDenied("request origin does not match public_url")
        # As bytes: comparing text fails on anything but ASCII, and anyone can send that.
        given = request.headers.get("x-csrf-token", "").encode("latin-1")
        if not hmac.compare_digest(given, csrf.encode()):
            raise PermissionDenied("missing or wrong CSRF token")
        return who

    # -- the project of a request ----------------------------------------------

    async def _enter(self, request: Request, who: Principal) -> Principal:
        return await self.services.projects.enter(who, request.path_params["project"])

    async def _member(self, request: Request) -> Principal:
        return await self._enter(request, await self._reader(request))

    async def _editor(self, request: Request) -> Principal:
        return await self._enter(request, await self._writer(request))

    async def _session_member(self, request: Request) -> Principal:
        """For reads that only the browser session may make."""
        return await self._enter(request, (await self._who(request))[0])

    async def _session_editor(self, request: Request) -> Principal:
        """For changes that only the browser session may make."""
        return await self._enter(request, await self._session_writer(request))
