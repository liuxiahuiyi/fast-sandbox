"""JSON API of the web UI and of scripts.

File endpoints accept a Bearer credential or the session cookie. Access token management and
logout accept the session cookie only.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import mimetypes
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from typing import Any, BinaryIO
from urllib.parse import quote, unquote, urlsplit

from starlette.datastructures import UploadFile
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import Message, Receive

from fast_sandbox.core.errors import (
    InvalidArgument,
    PermissionDenied,
    SandboxError,
    TooLarge,
    Unauthenticated,
)
from fast_sandbox.core.identity import SCOPE_WRITE, Principal
from fast_sandbox.core.paths import normalize_name
from fast_sandbox.interfaces.context import Services
from fast_sandbox.interfaces.http import error_response
from fast_sandbox.ports.identity import RedirectIdentityProvider
from fast_sandbox.services.audit import audited
from fast_sandbox.services.authentication import NEVER
from fast_sandbox.services.projects import Membership

SESSION_COOKIE = "fs_session"
MAX_JSON_BYTES = 64 * 1024  # paths, names and scopes


def _capped(receive: Receive, limit: int) -> Receive:
    received = 0

    async def counted() -> Message:
        nonlocal received
        message = await receive()
        received += len(message.get("body", b""))
        if received > limit:
            raise TooLarge(f"send at most {limit} bytes")
        return message

    return counted


async def _read_body(request: Request, limit: int) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise TooLarge(f"send at most {limit} bytes")
    return bytes(body)


STATE_COOKIE = "fs_login"
_IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
           ".gif": "image/gif", ".webp": "image/webp"}  # fmt: skip
Handler = Callable[[Request], Awaitable[Response]]


def _stream(handle: BinaryIO) -> Iterator[bytes]:
    with handle:
        while chunk := handle.read(65536):
            yield chunk


class WebApi:
    def __init__(self, services: Services) -> None:
        self.services = services
        parsed = urlsplit(services.public_url)
        self.origin = f"{parsed.scheme}://{parsed.netloc}"
        self.secure = parsed.scheme == "https"
        self.callback = f"{services.public_url}/home/callback"

    def routes(self) -> list[Route]:
        project = "/api/v1/projects/{project}"
        table: list[tuple[str, str, Handler]] = [
            ("GET", "/api/v1/me", self.me),
            ("GET", "/api/v1/tokens", self.list_tokens),
            ("POST", "/api/v1/tokens", self.create_token),
            ("POST", "/api/v1/tokens/{token_id}/revoke", self.revoke_token),
            ("POST", "/api/v1/logout", self.logout),
            ("GET", "/api/v1/projects", self.list_projects),
            ("POST", "/api/v1/projects", self.create_project),
            ("GET", project, self.get_project),
            ("PATCH", project, self.update_project),
            ("DELETE", project, self.delete_project),
            ("POST", f"{project}/join", self.join_project),
            ("GET", f"{project}/members", self.list_members),
            ("PUT", f"{project}/members/{{username}}", self.set_member),
            ("DELETE", f"{project}/members/{{username}}", self.remove_member),
            ("GET", f"{project}/list", self.list_directory),
            ("GET", f"{project}/stat", self.stat),
            ("GET", f"{project}/read", self.read),
            ("GET", f"{project}/raw", self.raw),
            ("GET", f"{project}/download", self.download),
            ("GET", f"{project}/content", self.load_content),
            ("PUT", f"{project}/content", self.save_content),
            ("POST", f"{project}/upload", self.upload),
            ("POST", f"{project}/dirs", self.make_directory),
            ("POST", f"{project}/tree", self.upload_tree),
            ("DELETE", f"{project}/tree", self.delete_tree),
            ("GET", f"{project}/shadowed", self.list_shadowed),
            ("DELETE", f"{project}/shadowed", self.delete_shadowed),
            ("GET", "/home/login", self.login),
            ("GET", "/home/callback", self.login_callback),
        ]
        return [
            Route(path, self._wrap(handler), methods=[method]) for method, path, handler in table
        ]

    def _wrap(self, handler: Handler) -> Handler:
        async def endpoint(request: Request) -> Response:
            try:
                response = await handler(request)
            except SandboxError as error:
                response = error_response(error)
            except ClientDisconnect:  # cancelled by the user: nothing to report, or to whom
                response = Response(status_code=400)
            response.headers.setdefault("Cache-Control", "no-store")
            return response

        return endpoint

    # -- sessions --------------------------------------------------------------

    async def _who(self, request: Request) -> tuple[Principal, str]:
        if self.services.anonymous:
            return self.services.anonymous, ""
        return await self.services.sessions.resolve(request.cookies.get(SESSION_COOKIE, ""))

    async def _reader(self, request: Request) -> Principal:
        """A Bearer credential if one is sent, otherwise the browser session."""
        if self.services.anonymous:
            return self.services.anonymous
        kind, _, credential = request.headers.get("authorization", "").partition(" ")
        if kind.lower() == "bearer" and credential.strip():
            return await self.services.bearer.authenticate(credential.strip())
        return (await self._who(request))[0]

    async def _writer(self, request: Request) -> Principal:
        """A state-changing file request. CSRF protection applies to browser sessions only."""
        if request.headers.get("authorization", "")[:7].lower() == "bearer ":
            return await self._reader(request)
        return await self._session_writer(request)

    async def _session_writer(self, request: Request) -> Principal:
        """A state-changing request that needs the browser session, origin and CSRF token."""
        who, csrf = await self._who(request)
        if self.services.anonymous:  # the gateway has checked Host and Origin
            return who
        if request.headers.get("origin") != self.origin:
            raise PermissionDenied("request origin does not match public_url")
        if not hmac.compare_digest(request.headers.get("x-csrf-token", ""), csrf):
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
        if request.headers.get("authorization", "")[:7].lower() == "bearer ":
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

    # -- reading ---------------------------------------------------------------

    async def list_directory(self, request: Request) -> Response:
        who = await self._member(request)
        path = request.query_params.get("path", "/")
        entries = await self.services.files.ls(who, path)
        problems = (
            await self.services.files.skill_problems(who) if path.strip("/") == "skills" else {}
        )
        return JSONResponse(
            {
                "entries": [
                    {
                        "name": item.entry.name,
                        "path": item.path,
                        "type": item.entry.kind,
                        "size": item.entry.size,
                        "modified_at": int(item.entry.mtime),
                        "read_only": item.read_only,
                        "problem": problems.get(item.entry.name),
                    }
                    for item in entries
                ],
                "truncated": entries.truncated,
            }
        )

    async def stat(self, request: Request) -> Response:
        who = await self._member(request)
        item = await self.services.files.stat(who, request.query_params.get("path", "/"))
        return JSONResponse(
            {
                "path": item.path,
                "type": item.entry.kind,
                "size": item.entry.size,
                "modified_at": int(item.entry.mtime),
                "read_only": item.read_only,
            }
        )

    async def read(self, request: Request) -> Response:
        who = await self._member(request)
        query = request.query_params
        try:
            offset, limit = int(query.get("offset", 0)), int(query.get("limit", 2000))
        except ValueError:
            raise InvalidArgument("offset and limit must be integers") from None
        page = await self.services.files.read(who, query.get("path", "/"), offset, limit)
        return JSONResponse(
            {
                "text": page.text,
                "first_line": page.first_line,
                "total_lines": page.total_lines,
                "binary": page.binary,
                "size": page.size,
            }
        )

    async def raw(self, request: Request) -> Response:
        who = await self._member(request)
        path = request.query_params.get("path", "")
        media_type = _IMAGES.get(path[path.rfind(".") :].lower())
        if media_type is None:
            raise InvalidArgument("only images can be shown inline")
        handle, _entry = await self.services.files.open(who, path)
        return StreamingResponse(_stream(handle), media_type=media_type)

    async def download(self, request: Request) -> Response:
        who = await self._member(request)
        path = request.query_params.get("path", "")
        async with audited(self.services.audit, who, "download", {"path": path}) as record:
            handle, entry = await self.services.files.open(who, path)
            record["bytes"] = entry.size
        name = quote(entry.name, safe="")
        return StreamingResponse(
            _stream(handle),
            media_type=mimetypes.guess_type(entry.name)[0] or "application/octet-stream",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{name}"},
        )

    async def load_content(self, request: Request) -> Response:
        who = await self._member(request)
        text, version = await self.services.files.load(who, request.query_params.get("path", ""))
        return JSONResponse({"text": text, "version": version})

    # -- writing ---------------------------------------------------------------

    async def save_content(self, request: Request) -> Response:
        who = await self._editor(request)
        who.require(SCOPE_WRITE)  # before anything is read
        limit = self.services.files.write_max_bytes
        length = request.headers.get("content-length", "")
        if not length.isdigit() or int(length) > limit:
            raise TooLarge(f"send at most {limit} bytes, with a Content-Length header")
        path = request.query_params.get("path", "")
        version = request.query_params.get("version", "")
        if not version:
            raise InvalidArgument("pass the version returned when the file was opened")
        data = await _read_body(request, limit)
        async with audited(self.services.audit, who, "save", {"path": path}) as record:
            written = await self.services.files.save(who, path, data, version)
            record.update(bytes=written.size, sha256=written.sha256)
        return JSONResponse({"size": written.size, "version": written.sha256})

    async def upload(self, request: Request) -> Response:
        who = await self._editor(request)
        who.require(SCOPE_WRITE)
        limit = self.services.upload_max_bytes
        length = request.headers.get("content-length", "")
        if not length.isdigit() or int(length) > limit + 1024 * 1024:
            raise TooLarge(f"upload at most {limit} bytes, with a Content-Length header")
        directory = request.query_params.get("path", "/").rstrip("/")
        overwrite = request.query_params.get("overwrite") == "true"
        # Content-Length can lie about a chunked body, so the bytes are counted as they arrive.
        capped = Request(request.scope, _capped(request.receive, limit + 1024 * 1024))
        async with capped.form(max_files=1, max_fields=1) as form:
            upload = form.get("file")
            if not isinstance(upload, UploadFile) or not upload.filename:
                raise InvalidArgument("send one file in the multipart field 'file'")
            path = f"{directory}/{normalize_name(upload.filename)}"
            source = upload.file
            await asyncio.to_thread(source.seek, 0)
            async with audited(self.services.audit, who, "upload", {"path": path}) as record:
                written = await self.services.files.write(
                    who,
                    path,
                    iter(lambda: source.read(65536), b""),
                    overwrite=overwrite,
                    max_bytes=limit,
                )
                record.update(bytes=written.size, sha256=written.sha256)
        return JSONResponse({"path": path, "size": written.size}, status_code=201)

    async def _body(self, request: Request) -> dict[str, Any]:
        try:
            body = json.loads(await _read_body(request, MAX_JSON_BYTES))
        except (ValueError, RecursionError):
            body = None
        if not isinstance(body, dict):
            raise InvalidArgument("expected a JSON object")
        return body

    async def make_directory(self, request: Request) -> Response:
        who = await self._editor(request)
        body = await self._body(request)
        path = str(body.get("path", ""))
        async with audited(self.services.audit, who, "mkdir", {"path": path}):
            await self.services.files.mkdir(who, path, bool(body.get("parents")))
        return JSONResponse({"path": path}, status_code=201)

    async def upload_tree(self, request: Request) -> Response:
        who = await self._editor(request)
        who.require(SCOPE_WRITE)
        limit = self.services.tree.max_bytes
        length = request.headers.get("content-length", "")
        if not length.isdigit() or int(length) > limit:
            raise TooLarge(f"send at most {limit} bytes, with a Content-Length header")
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/zip":
            raise InvalidArgument("send the folder as application/zip")
        scope = request.query_params.get("scope", "personal")
        path = request.query_params.get("path", "/")
        args = {"scope": scope, "path": path}
        with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as spool:
            received = 0
            async for chunk in request.stream():
                received += len(chunk)
                if received > limit:
                    raise TooLarge(f"send at most {limit} bytes")
                await asyncio.to_thread(spool.write, chunk)
            spool.seek(0)
            async with audited(self.services.audit, who, "upload_tree", args) as record:
                done = await self.services.tree.upload(who, scope, path, spool)
                record.update(
                    result=done.path, files=done.files, bytes=done.size, sha256=done.sha256
                )
        return JSONResponse(
            {"path": done.path, "files": done.files, "size": done.size}, status_code=201
        )

    async def delete_tree(self, request: Request) -> Response:
        who = await self._editor(request)
        path = request.query_params.get("path", "")
        async with audited(self.services.audit, who, "delete_tree", {"path": path}) as record:
            removed = record["removed"] = await self.services.tree.remove(who, path)
        return JSONResponse({"path": path, "removed": removed})

    # -- shadowed content ------------------------------------------------------

    async def list_shadowed(self, request: Request) -> Response:
        who = await self._session_member(request)
        entries = await self.services.execution.shadowed(who)
        return JSONResponse(
            {
                "entries": [
                    {
                        "path": item.path,
                        "type": item.kind,
                        "size": item.size,
                        "modified_at": int(item.mtime),
                    }
                    for item in entries
                ]
            }
        )

    async def delete_shadowed(self, request: Request) -> Response:
        who = await self._session_editor(request)
        path = request.query_params.get("path", "")
        async with audited(self.services.audit, who, "delete_shadowed", {"path": path}):
            await self.services.execution.delete_shadowed(who, path)
        return JSONResponse({})

    # -- projects --------------------------------------------------------------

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
        body = await self._body(request)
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
        auto_join = (await self._body(request)).get("auto_join")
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
        role = str((await self._body(request)).get("role", ""))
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

    # -- access tokens ---------------------------------------------------------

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
        body = await self._body(request)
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
