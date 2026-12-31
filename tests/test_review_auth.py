"""Authentication, configuration and sandbox setup: inputs that used to slip through or crash."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import platform
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from fast_sandbox import cli
from fast_sandbox.adapters.auth.jwt_common import KeySet
from fast_sandbox.adapters.sandbox import network, runtime
from fast_sandbox.config.models import Sandbox
from fast_sandbox.config.models import Server as ServerConfig
from fast_sandbox.ports.sandbox import Mounts
from tests.conftest import Server, free_port, make_config, serve
from tests.support.sandbox import Host
from tests.test_cli_config import run_cli, toml
from tests.test_robustness import Jwks, jwks

__all__ = ["jwks"]


# -- configuration ---------------------------------------------------------------


@pytest.mark.parametrize("listen", ["127.0.0.1:1", "0.0.0.0:65535", "[::1]:8443", "localhost:8443"])
def test_listen_addresses(listen: str) -> None:
    assert ServerConfig(listen=listen).host_port[0]


@pytest.mark.parametrize(
    "listen",
    ["8443", ":8443", "[]:8443", "127.0.0.1", "host:", "host:0", "host:65536", "host:x", "host:-1"],
)
def test_a_listen_address_names_its_host_and_port(listen: str) -> None:
    with pytest.raises(ValueError, match="host:port"):
        ServerConfig(listen=listen)


@pytest.mark.parametrize(("field", "value"), [("cpu", "1%"), ("cpu", "400%"), ("memory", "1K")])
def test_the_smallest_limits(field: str, value: str) -> None:
    assert getattr(Sandbox.model_validate({field: value}), field) == value


@pytest.mark.parametrize(
    ("field", "value"), [("cpu", "0%"), ("cpu", "05%"), ("memory", "0M"), ("memory", "0G")]
)
def test_a_limit_of_nothing_is_refused(field: str, value: str) -> None:
    with pytest.raises(ValueError, match=field):
        Sandbox.model_validate({field: value})


# -- sandbox setup ----------------------------------------------------------------


def test_an_unknown_architecture_disables_execute_only(monkeypatch: pytest.MonkeyPatch) -> None:
    Host(monkeypatch)
    monkeypatch.setattr(platform, "machine", lambda: "riscv64")
    made: list[str] = []
    monkeypatch.setattr("tempfile.mkdtemp", lambda **kw: made.append("x"))
    sandbox = runtime.create_sandbox(runtime.Settings())
    assert "riscv64" in sandbox.report["execute"] and not made  # nothing left behind


def test_blocked_addresses_are_rules_not_routes() -> None:
    """A host route more specific than the blocked range would win over a blackhole route."""
    script = network.pasta_prefix(["169.254.0.0/16"])
    block = script[script.index("-ec") + 1]
    assert "ip rule add to" in block and "blackhole" in block and "ip route" not in block


def test_the_check_script_runs_the_servers_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = Path(__file__).parents[1] / "scripts" / "verify_sandbox.py"
    spec = importlib.util.spec_from_file_location("verify_sandbox", path)
    assert spec and spec.loader
    script = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec.loader.exec_module(script)
    monkeypatch.setattr(script, "host_addresses", lambda: ["10.0.0.1"])
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")  # the script is for Linux
    box = script.Layout(tmp_path, "alice", "/home/svc")
    argv = box.argv("true")
    assert argv[0] == "pasta" and "10.0.0.1" in argv and "--seccomp" in argv
    assert "/etc/ld.so.conf" in argv and str(box.seccomp) in argv
    offline = box.argv("true", network=False)
    assert offline[0] == "/bin/sh" and "--share-net" not in offline
    assert "/skills/pdf-tools" not in box.argv("true", mounts=Mounts(str(tmp_path), "/h", None))


# -- tokens -----------------------------------------------------------------------


@pytest.fixture
def platform_server(tmp_path: Path) -> Iterator[Server]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    keys = tmp_path / "jwks.json"
    keys.write_text(json.dumps({"keys": [{**jwk, "kid": "k1"}]}))
    auth: dict[str, object] = {"platform_issuer": "p", "platform_jwks": str(keys)}
    yield from serve(make_config(tmp_path, free_port(), auth=auth), tmp_path)


@pytest.mark.parametrize("algorithm", ["ES256", "EdDSA", "HS256", "none"])
def test_an_algorithm_that_does_not_fit_the_key_is_unauthorized(
    platform_server: Server, algorithm: str
) -> None:
    def part(data: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    token = f"{part({'alg': algorithm, 'kid': 'k1'})}.{part({'sub': 'a'})}.AAAA"
    response = httpx.post(
        f"{platform_server.url}/mcp", headers={"Authorization": f"Bearer {token}"}, json={}
    )
    assert response.status_code == 401


def public_keys(count: int, **fields: str) -> list[dict[str, Any]]:
    made = []
    for _ in range(count):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        made.append({**jwk, "alg": "RS256", **fields})
    return made


@pytest.mark.parametrize(("count", "found"), [(1, True), (2, False)])
def test_a_token_need_not_name_the_only_published_key(jwks: Jwks, count: int, found: bool) -> None:
    jwks.keys = public_keys(count, kid="k") if count == 1 else public_keys(1, kid="a")
    if count == 2:
        jwks.keys += public_keys(1, kid="b")
    nameless = jwt.encode({}, "s" * 32)

    async def scenario() -> None:
        keys = KeySet(jwks.url)
        if found:
            assert await keys.key_for(nameless)
        else:
            with pytest.raises(jwt.PyJWTError):
                await keys.key_for(nameless)

    asyncio.run(scenario())


def test_one_published_key_without_a_name_is_used(jwks: Jwks) -> None:
    jwks.keys = public_keys(1)

    async def scenario() -> None:
        assert await KeySet(jwks.url).key_for(jwt.encode({}, "s" * 32))

    asyncio.run(scenario())


def test_tokens_made_on_the_command_line_are_audited(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = str(toml(tmp_path))
    assert run_cli("token", "--config", config, "--user", "alice", "--name", "ci") == 0
    secret = capsys.readouterr().out.strip()
    assert run_cli("token", "--config", config, "--user", "alice", "--days", "999") == 2
    log = (tmp_path / "log" / "a.jsonl").read_text()
    records = [json.loads(line) for line in log.splitlines()]
    made, refused = records
    assert made["tool"] == "create_access_token" and made["channel"] == "cli"
    assert made["sub"] == "alice" and made["args"]["name"] == "ci" and made["token_id"]
    assert made["outcome"] == "ok" and refused["outcome"] == "error" and secret not in log
    assert cli.DEFAULT_CONFIG


# -- the browser session ------------------------------------------------------------
