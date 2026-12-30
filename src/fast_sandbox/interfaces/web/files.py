"""Files and folders of a project."""

from __future__ import annotations

import asyncio
import mimetypes
import tempfile
from collections.abc import Iterator
from typing import Any, BinaryIO
from urllib.parse import quote

from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from fast_sandbox.core.errors import InvalidArgument, TooLarge
from fast_sandbox.core.identity import SCOPE_WRITE
from fast_sandbox.core.paths import normalize_name
from fast_sandbox.interfaces.web.guard import Endpoints
from fast_sandbox.interfaces.web.requests import capped, json_object, length_within, read_body
from fast_sandbox.services.audit import audited
from fast_sandbox.services.files import Listing

_IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
           ".gif": "image/gif", ".webp": "image/webp"}  # fmt: skip


def _stream(handle: BinaryIO) -> Iterator[bytes]:
    with handle:
        while chunk := handle.read(65536):
            yield chunk


def _entry(item: Listing) -> dict[str, Any]:
    return {
        "path": item.path,
        "type": item.entry.kind,
        "size": item.entry.size,
        "modified_at": int(item.entry.mtime),
        "read_only": item.read_only,
    }


class FileEndpoints(Endpoints):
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
                        **_entry(item),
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
        return JSONResponse(_entry(item))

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
        if not length_within(request, limit):
            raise TooLarge(f"send at most {limit} bytes, with a Content-Length header")
        path = request.query_params.get("path", "")
        version = request.query_params.get("version", "")
        if not version:
            raise InvalidArgument("pass the version returned when the file was opened")
        data = await read_body(request, limit)
        async with audited(self.services.audit, who, "save", {"path": path}) as record:
            written = await self.services.files.save(who, path, data, version)
            record.update(bytes=written.size, sha256=written.sha256)
        return JSONResponse({"size": written.size, "version": written.sha256})

    async def upload(self, request: Request) -> Response:
        who = await self._editor(request)
        who.require(SCOPE_WRITE)
        limit = self.services.upload_max_bytes
        if not length_within(request, limit + 1024 * 1024):
            raise TooLarge(f"upload at most {limit} bytes, with a Content-Length header")
        directory = request.query_params.get("path", "/").rstrip("/")
        overwrite = request.query_params.get("overwrite") == "true"
        # Content-Length can lie about a chunked body, so the bytes are counted as they arrive.
        counted = Request(request.scope, capped(request.receive, limit + 1024 * 1024))
        async with counted.form(max_files=1, max_fields=1) as form:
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

    async def make_directory(self, request: Request) -> Response:
        who = await self._editor(request)
        body = await json_object(request)
        path = str(body.get("path", ""))
        async with audited(self.services.audit, who, "mkdir", {"path": path}):
            await self.services.files.mkdir(who, path, bool(body.get("parents")))
        return JSONResponse({"path": path}, status_code=201)

    async def upload_tree(self, request: Request) -> Response:
        who = await self._editor(request)
        who.require(SCOPE_WRITE)
        limit = self.services.tree.max_bytes
        if not length_within(request, limit):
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
