"""Projects and their members."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from fast_sandbox.core.errors import InvalidArgument
from fast_sandbox.interfaces.web.guard import Endpoints
from fast_sandbox.interfaces.web.requests import json_object
from fast_sandbox.services.audit import audited
from fast_sandbox.services.projects import Membership


class ProjectEndpoints(Endpoints):
    @staticmethod
    def _project(membership: Membership) -> dict[str, Any]:
        return {
            "name": membership.project.name,
            "role": membership.role,
            "auto_join": membership.project.auto_join,
        }

    async def list_projects(self, request: Request) -> Response:
        who = await self._reader(request)
        found = await self.services.projects.list(who)
        return JSONResponse({"projects": [self._project(m) for m in found]})

    async def create_project(self, request: Request) -> Response:
        who = await self._session_writer(request)
        body = await json_object(request)
        name, auto_join = body.get("name"), body.get("auto_join", True)
        if not isinstance(name, str) or not isinstance(auto_join, bool):
            raise InvalidArgument("send a project name and optionally auto_join true or false")
        args = {"name": name, "auto_join": auto_join}
        async with audited(self.services.audit, who, "create_project", args):
            made = await self.services.projects.create(who, name, auto_join)
        return JSONResponse(self._project(made), status_code=201)

    async def get_project(self, request: Request) -> Response:
        who = await self._member(request)
        return JSONResponse(self._project(await self.services.projects.get(who)))

    async def join_project(self, request: Request) -> Response:
        who = await self._session_writer(request)
        joined = await self.services.projects.join(who, request.path_params["project"])
        return JSONResponse(self._project(joined))

    async def update_project(self, request: Request) -> Response:
        who = await self._session_editor(request)
        auto_join = (await json_object(request)).get("auto_join")
        if not isinstance(auto_join, bool):
            raise InvalidArgument("auto_join must be true or false")
        args = {"auto_join": auto_join}
        async with audited(self.services.audit, who, "update_project", args):
            await self.services.projects.set_auto_join(who, auto_join)
        return JSONResponse(self._project(await self.services.projects.get(who)))

    async def delete_project(self, request: Request) -> Response:
        who = await self._session_editor(request)
        async with audited(self.services.audit, who, "delete_project", {}):
            await self.services.projects.delete(who)
        return JSONResponse({})

    async def list_members(self, request: Request) -> Response:
        who = await self._session_member(request)
        members = await self.services.projects.members(who)
        return JSONResponse(
            {"members": [{"username": user, "role": role} for user, role in members.items()]}
        )

    async def set_member(self, request: Request) -> Response:
        who = await self._session_editor(request)
        username = request.path_params["username"]
        role = str((await json_object(request)).get("role", ""))
        args = {"username": username, "role": role}
        async with audited(self.services.audit, who, "set_member", args):
            await self.services.projects.set_member(who, username, role)
        return JSONResponse(args)

    async def remove_member(self, request: Request) -> Response:
        who = await self._session_editor(request)
        args = {"username": request.path_params["username"]}
        async with audited(self.services.audit, who, "remove_member", args):
            await self.services.projects.remove_member(who, args["username"])
        return JSONResponse({})
