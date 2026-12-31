"""Limits on large MCP requests."""

from __future__ import annotations

import asyncio
import json
import time
import tracemalloc
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from fast_sandbox.adapters.storage.sql import SqlTokens, create_database
from fast_sandbox.core import errors
from fast_sandbox.core.identity import ALL_SCOPES
from fast_sandbox.interfaces.mcp import bodies
from fast_sandbox.services.authentication import TokenService
from tests.conftest import Server, free_port, make_config, serve


def call(arguments: dict[str, Any], tool: str = "ls") -> bytes:
    params = {"name": tool, "arguments": arguments}
    return json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    ).encode()


@pytest.mark.parametrize(
    ("body", "values"),
    [
        (b"", 0),
        (b'{"a":1}', 1),
        (b"[1,2,3]", 3),
        (b'["a,b{[",2]', 2),
        (b'"\\",{[" , {}', 2),
        (b'"\\\\",[', 2),
        (b'[1,"unterminated,{', 2),
    ],
)
def test_values_are_counted_outside_strings(body: bytes, values: int) -> None:
    assert bodies.count_values(body) == values


def test_a_long_string_full_of_separators_is_counted_quickly() -> None:
    body = b'{"content":"' + b'a,{\\"[' * 2_000_000 + b'"}'
    started = time.monotonic()
    assert bodies.count_values(body) == 1
    assert time.monotonic() - started < 3


def messages(*chunks: bytes) -> Any:
    queue = [
        {"type": "http.request", "body": c, "more_body": i < len(chunks) - 1}
        for i, c in enumerate(chunks)
    ]

    async def receive() -> Any:
        return queue.pop(0) if queue else {"type": "http.disconnect"}

    receive.queue = queue  # type: ignore[attr-defined]
    return receive


def test_the_body_is_replayed_and_later_messages_passed_on() -> None:
    async def scenario() -> None:
        async with bodies.Bodies(100).admit("a", messages(b"ab", b"cd")) as again:
            assert (await again())["body"] == b"abcd"
            assert (await again())["type"] == "http.disconnect"

        async def gone() -> Any:
            return {"type": "http.disconnect"}

        async with bodies.Bodies(100).admit("a", gone) as again:
            assert (await again())["body"] == b""

    asyncio.run(scenario())


def test_body_size_and_value_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bodies, "MAX_VALUES", 10)

    async def scenario() -> None:
        limited = bodies.Bodies(40)
        async with limited.admit("a", messages(b"[" + b"1," * 9 + b"1]")):
            pass
        for chunks, error in (
            ((b"x" * 41,), errors.TooLarge),
            ((b"x" * 30, b"x" * 30), errors.TooLarge),
            ((b"[" + b"1," * 10 + b"1]",), errors.InvalidArgument),
        ):
            with pytest.raises(error):
                async with limited.admit("a", messages(*chunks)):
                    pass

    asyncio.run(scenario())


def test_few_large_bodies_are_held_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bodies, "LARGE_BYTES", 4)
    monkeypatch.setattr(bodies, "LARGE_PER_TENANT", 1)
    monkeypatch.setattr(bodies, "LARGE_TOTAL", 2)
    monkeypatch.setattr(bodies, "WAIT_SECONDS", 0.2)

    async def scenario() -> None:
        limited = bodies.Bodies(100)

        async def large(tenant: str) -> None:
            async with limited.admit(tenant, messages(b"12345", b"rest")):
                pass

        monkeypatch.setattr(bodies, "carries_content", lambda body: True)
        async with limited.admit("a", messages(b"12345")):
            receive = messages(b"12345", b"unread")
            with pytest.raises(errors.QuotaExceeded):
                async with limited.admit("a", receive):
                    pass
            assert len(receive.queue) == 1  # the rest was not read
            async with limited.admit("a", messages(b"1234")):
                pass  # small ones are not held back
            async with limited.admit("b", messages(b"12345")):
                with pytest.raises(errors.QuotaExceeded):  # the total
                    await large("c")
            await large("c")
        await large("a")
        assert limited._total._value == 2 and limited._tenants["a"]._value == 1

    asyncio.run(scenario())


UNTERMINATED = [b'"', b'"abc', b'"abc\\', b'"\\"', b'{"a":"\\"\\"', b'"\\\\\\']


@pytest.mark.parametrize("body", UNTERMINATED)
def test_an_unterminated_string_hides_the_rest(body: bytes) -> None:
    assert bodies.count_values(b"[" + body + b",{[") <= 2


@pytest.mark.parametrize(
    "body",
    [
        b'"' + b'\\"' * 1_000_000,
        b'"' + b'\\"' * 1_000_000 + b"\\",
        b'"' * 2_000_001,
        b'{"a":' + b'"\\' * 1_000_000,
        b'"' + b"\\" * 2_000_001,
    ],
    ids=["escaped quotes", "then a backslash", "quotes", "pairs", "backslashes"],
)
def test_counting_takes_linear_time(body: bytes) -> None:
    started = time.monotonic()
    bodies.count_values(body)
    assert time.monotonic() - started < 3  # hours, if the search restarted at every quote


def slow(*chunks: bytes, then: float) -> Any:
    """Gives ``chunks``, announcing more, and the rest ``then`` seconds later."""
    queue = list(chunks)

    async def receive() -> Any:
        if queue:
            return {"type": "http.request", "body": queue.pop(0), "more_body": True}
        await asyncio.sleep(then)
        return {"type": "http.request", "body": b"", "more_body": False}

    return receive


def test_a_stalled_large_body_gives_up_its_place(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bodies, "LARGE_BYTES", 4)
    monkeypatch.setattr(bodies, "READ_SECONDS", 0.2)

    monkeypatch.setattr(bodies, "carries_content", lambda body: True)

    async def scenario() -> None:
        limited = bodies.Bodies(100)
        started = time.monotonic()
        with pytest.raises(errors.InvalidArgument, match="too long"):
            async with limited.admit("a", slow(b"12345", then=60)):
                pass
        assert time.monotonic() - started < 5
        assert limited._total._value == bodies.LARGE_TOTAL
        assert limited._tenants["a"]._value == bodies.LARGE_PER_TENANT
        # In time, or too small to hold a place: nothing is cut off.
        for receive in (slow(b"12345", then=0.05), slow(b"12", then=0.4)):
            async with limited.admit("a", receive):
                await asyncio.sleep(0.3)  # the deadline is for reading only

    asyncio.run(scenario())


def test_a_slow_sender_takes_no_shared_place(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bodies, "LARGE_BYTES", 4)
    monkeypatch.setattr(bodies, "LARGE_TOTAL", 1)
    monkeypatch.setattr(bodies, "WAIT_SECONDS", 0.2)
    monkeypatch.setattr(bodies, "carries_content", lambda body: True)

    async def scenario() -> None:
        limited = bodies.Bodies(100)

        async def send(tenant: str, receive: Any) -> bytes:
            async with limited.admit(tenant, receive) as again:
                return bytes((await again())["body"])

        stalled = [
            asyncio.create_task(send(t, slow(b"12345", then=60))) for t in ("a", "a", "b", "b")
        ]
        await asyncio.sleep(0.1)
        assert limited._total._value == 1
        assert await send("c", messages(b"12345", b"678")) == b"12345678"
        with pytest.raises(errors.QuotaExceeded):  # their own places are taken
            await send("a", messages(b"12345"))
        for task in stalled:
            task.cancel()
        await asyncio.gather(*stalled, return_exceptions=True)
        assert limited._tenants["a"]._value == bodies.LARGE_PER_TENANT

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("body", "allowed"),
    [
        (call({}, "write_file"), True),
        (call({}, "edit_file"), True),
        (call({}, "execute"), False),
        (call({}, "ls"), False),
        (b'{"method":"ping"}', False),
        (b'{"method":"tools/call"}', False),
        (b'{"method":"tools/call","params":[]}', False),
        (b'[{"method":"tools/call","params":{"name":"write_file"}}]', False),
        (b"not json", False),
        (b"\xff\xfe", False),
        (call({}, "write_file").decode().encode("utf-16"), False),
        (b"[" * 100_000, False),
    ],
)
def test_which_requests_may_be_large(body: bytes, allowed: bool) -> None:
    assert bodies.carries_content(body) is allowed


def test_counting_stops_at_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bodies, "MAX_VALUES", 10)
    for values in (9, 10):
        assert bodies.count_values(b"[" + b"1," * (values - 1) + b"1]") == values
    assert bodies.count_values(b"[" + b"1," * 1000 + b"1]") == 11
    # Strings without separators cannot be JSON once there are too many of them.
    assert bodies.count_values(b'x""' * 22) == 0
    assert bodies.count_values(b'x""' * 23) == 11


@pytest.mark.parametrize("unit", [b'x""', b'ab""', b'""', b'"":', b",", b'{"a":"b",'])
def test_counting_needs_little_memory(unit: bytes) -> None:
    body = unit * (8 * 1024 * 1024 // len(unit))
    tracemalloc.start()
    try:
        started = time.monotonic()
        bodies.count_values(body)
        assert time.monotonic() - started < 3
        assert tracemalloc.get_traced_memory()[1] < 1024 * 1024  # nothing like a copy
    finally:
        tracemalloc.stop()


def test_a_long_string_is_not_copied_while_counting() -> None:
    body = b'{"content":"' + b"a" * (8 * 1024 * 1024) + b'"}'
    tracemalloc.start()
    try:
        assert bodies.count_values(body) == 1
        assert tracemalloc.get_traced_memory()[1] < 1024 * 1024
    finally:
        tracemalloc.stop()


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    yield from serve(make_config(tmp_path, free_port()), tmp_path)


def token(server: Server) -> dict[str, str]:
    async def create() -> str:
        engine = create_database(server.base / "db" / "fs.db")
        try:
            secret, _ = await TokenService(SqlTokens(engine)).create("alice", "t", ALL_SCOPES)
            return secret
        finally:
            await engine.dispose()

    return {
        "Authorization": f"Bearer {asyncio.run(create())}",
        "X-Project": "demo",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }


def test_mcp_refuses_bodies_of_countless_values(server: Server) -> None:
    headers = token(server)
    with httpx.Client(base_url=server.url, headers=headers, timeout=60) as client:
        big = "," * (2 * 1024 * 1024)
        written = client.post(
            "/mcp", content=call({"file_path": "/big", "content": big}, "write_file")
        )
        assert written.status_code == 200 and '"isError":false' in written.text.replace(" ", "")
        for tool, arguments in (("ls", {"path": "/", "x": big}), ("execute", {"command": big})):
            refused = client.post("/mcp", content=call(arguments, tool))
            assert refused.status_code == 413 and "write_file" in refused.json()["message"]
        many = client.post("/mcp", content=call({"path": "/", "x": [{}] * 100_001}))
        assert many.status_code == 400 and "JSON values" in many.json()["message"]
        huge = client.post("/mcp", content=b" " * (22 * 1024 * 1024))
        assert huge.status_code == 413
        assert client.post("/mcp", content=call({"path": "/"})).status_code == 200
    unknown = httpx.post(f"{server.url}/mcp", content=call({"x": [{}] * 100_001}))
    assert unknown.status_code == 401  # nothing is read for a caller without a credential
