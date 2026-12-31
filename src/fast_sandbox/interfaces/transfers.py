"""Sending and storing files and folders: shared by the web API and MCP transfers."""

from __future__ import annotations

import contextlib
import mimetypes
from collections.abc import Iterator
from typing import IO
from urllib.parse import quote

from starlette.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from fast_sandbox.core.errors import IsDirectory
from fast_sandbox.core.identity import Principal
from fast_sandbox.interfaces.context import Services
from fast_sandbox.services.audit import audited
from fast_sandbox.services.packing import Packed
from fast_sandbox.services.tree import Uploaded


def stream(handle: IO[bytes]) -> Iterator[bytes]:
    with contextlib.closing(handle):
        while chunk := handle.read(65536):
            yield chunk


def attachment(name: str) -> dict[str, str]:
    return {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}"}


class PackedResponse(StreamingResponse):
    """Sends an archive and closes it, also when the client goes away."""

    def __init__(self, packed: Packed) -> None:
        headers = attachment(f"{packed.name}.zip") | {"Content-Length": str(packed.size)}
        super().__init__(stream(packed.handle), media_type="application/zip", headers=headers)
        self.packed = packed

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.packed.close()


async def download_response(services: Services, who: Principal, path: str) -> Response:
    async with audited(services.audit, who, "download", {"path": path}) as record:
        try:
            handle, entry = await services.files.open(who, path)
        except IsDirectory:
            packed = await services.packing.folder(who, path)
            record["bytes"] = packed.size
            return PackedResponse(packed)
        record["bytes"] = entry.size
    return StreamingResponse(
        stream(handle),
        media_type=mimetypes.guess_type(entry.name)[0] or "application/octet-stream",
        headers=attachment(entry.name),
    )


async def store_folder(
    services: Services,
    who: Principal,
    scope: str,
    path: str,
    source: IO[bytes],
    *,
    name: str | None = None,
) -> Uploaded:
    """Store a folder that arrived as a zip archive, and record it."""
    args = {"scope": scope, "path": path}
    async with audited(services.audit, who, "upload_tree", args) as record:
        done = await services.tree.upload(who, scope, path, source, name=name)
        record.update(result=done.path, files=done.files, bytes=done.size, sha256=done.sha256)
    return done
