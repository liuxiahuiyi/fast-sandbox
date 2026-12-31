"""Sending a file, or a folder as a zip archive: shared by the web API and MCP transfers."""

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
