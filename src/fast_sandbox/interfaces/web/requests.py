"""Reading request bodies within limits."""

from __future__ import annotations

import json
from typing import Any

from starlette.requests import Request
from starlette.types import Message, Receive

from fast_sandbox.core.errors import InvalidArgument, TooLarge

MAX_JSON_BYTES = 64 * 1024  # paths, names and scopes


def length_within(request: Request, limit: int) -> bool:
    """Whether the request declares a Content-Length of at most ``limit``."""
    length = request.headers.get("content-length", "")
    return length.isdigit() and int(length) <= limit


def capped(receive: Receive, limit: int) -> Receive:
    received = 0

    async def counted() -> Message:
        nonlocal received
        message = await receive()
        received += len(message.get("body", b""))
        if received > limit:
            raise TooLarge(f"send at most {limit} bytes")
        return message

    return counted


async def read_body(request: Request, limit: int) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise TooLarge(f"send at most {limit} bytes")
    return bytes(body)


async def json_object(request: Request) -> dict[str, Any]:
    try:
        body = json.loads(await read_body(request, MAX_JSON_BYTES))
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        raise InvalidArgument("expected a JSON object")
    return body
