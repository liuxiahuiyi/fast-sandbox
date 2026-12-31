"""Files and folders of a project."""

from __future__ import annotations

import asyncio
import contextlib
import mimetypes
import tempfile
from collections.abc import Iterator
from typing import IO, Any
from urllib.parse import quote

from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from fast_sandbox.core.errors import InvalidArgument, IsDirectory, TooLarge
from fast_sandbox.core.identity import SCOPE_WRITE
from fast_sandbox.core.paths import normalize_name
from fast_sandbox.interfaces.web.guard import Endpoints
from fast_sandbox.interfaces.web.requests import capped, json_object, length_within, read_body
from fast_sandbox.services.audit import audited
from fast_sandbox.services.files import Listing
from fast_sandbox.services.packing import Packed

_IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
           ".gif": "image/gif", ".webp": "image/webp"}  # fmt: skip


def _stream(handle: IO[bytes]) -> Iterator[bytes]:
    with contextlib.closing(handle):
        while chunk := handle.read(65536):
            yield chunk


def _scope(value: object) -> str:
    if value == "personal" or value == "shared":
        return value
    raise InvalidArgument('scope must be "personal" or "shared"')


def _attachment(name: str) -> dict[str, str]:
    return {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}"}


class _PackedResponse(StreamingResponse):
    """Sends an archive and closes it, also when the client goes away."""

    def __init__(self, packed: Packed) -> None:
        headers = _attachment(f"{packed.name}.zip") | {"Content-Length": str(packed.size)}
        super().__init__(_stream(packed.handle), media_type="application/zip", headers=headers)
        self.packed = packed

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.packed.close()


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
            try:
                handle, entry = await self.services.files.open(who, path)
            except IsDirectory:
                packed = await self.services.packing.folder(who, path)
                record["bytes"] = packed.size
                return _PackedResponse(packed)
            record["bytes"] = entry.size
        return StreamingResponse(
            _stream(handle),
            media_type=mimetypes.guess_type(entry.name)[0] or "application/octet-stream",
            headers=_attachment(entry.name),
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
        scope = _scope(request.query_params.get("scope", "personal"))
        data = await read_body(request, limit)
        args = {"path": path, "scope": scope}
        async with audited(self.services.audit, who, "save", args) as record:
            if scope == "shared":
                written = await self.services.tree.save_file(
                    who, path, data, version, max_bytes=limit
                )
            else:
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
        scope = _scope(request.query_params.get("scope", "personal"))
        # Content-Length can lie about a chunked body, so the bytes are counted as they arrive.
        counted = Request(request.scope, capped(request.receive, limit + 1024 * 1024))
        async with counted.form(max_files=1, max_fields=1) as form:
            upload = form.get("file")
            if not isinstance(upload, UploadFile) or not upload.filename:
                raise InvalidArgument("send one file in the multipart field 'file'")
            name = normalize_name(upload.filename)
            path = f"{directory}/{name}"
            source = upload.file
            await asyncio.to_thread(source.seek, 0)
            args = {"path": path, "scope": scope}
            async with audited(self.services.audit, who, "upload", args) as record:
                if scope == "shared":
                    written = await self.services.tree.upload_file(
                        who, directory, name, source, overwrite=overwrite, max_bytes=limit
                    )
                else:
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
        scope = _scope(body.get("scope", "personal"))
        parents = bool(body.get("parents"))
        async with audited(self.services.audit, who, "mkdir", {"path": path, "scope": scope}):
            if scope == "shared":
                await self.services.tree.make_directory(who, path, parents)
            else:
                await self.services.files.mkdir(who, path, parents)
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
