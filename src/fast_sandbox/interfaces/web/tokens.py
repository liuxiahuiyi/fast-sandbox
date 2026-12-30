"""Access tokens of the signed-in user."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from fast_sandbox.core.errors import InvalidArgument
from fast_sandbox.interfaces.web.guard import Endpoints
from fast_sandbox.interfaces.web.requests import json_object
from fast_sandbox.services.audit import audited
from fast_sandbox.services.authentication import NEVER


class TokenEndpoints(Endpoints):
    @staticmethod
    def _token(token: Any) -> dict[str, Any]:
        return {
            "id": token.id,
            "name": token.name,
            "scopes": sorted(token.scopes),
            "created_at": token.created_at,
            "expires_at": token.expires_at,
            "never_expires": token.expires_at >= NEVER,
            "revoked_at": token.revoked_at,
            "last_used_at": token.last_used_at,
        }

    async def list_tokens(self, request: Request) -> Response:
        who, _ = await self._who(request)
        tokens = await self.services.tokens.list(who.username)
        return JSONResponse({"tokens": [self._token(t) for t in tokens]})

    async def create_token(self, request: Request) -> Response:
        who = await self._session_writer(request)
        body = await json_object(request)
        scopes, days = body.get("scopes"), body.get("expires_days", 90)
        if not isinstance(scopes, list) or not (days is None or type(days) is int):
            raise InvalidArgument("scopes must be a list; expires_days an integer or null")
        name = str(body.get("name", ""))
        args = {"name": name, "scopes": scopes, "days": days}
        async with audited(self.services.audit, who, "create_access_token", args) as record:
            secret, token = await self.services.tokens.create(
                who.username, name, frozenset(map(str, scopes)), days
            )
            record["token_id"] = token.id
        return JSONResponse({"secret": secret, **self._token(token)}, status_code=201)

    async def revoke_token(self, request: Request) -> Response:
        who = await self._session_writer(request)
        token_id = request.path_params["token_id"]
        args = {"token_id": token_id}
        async with audited(self.services.audit, who, "revoke_access_token", args):
            await self.services.tokens.revoke(who.username, token_id)
        return JSONResponse({})
