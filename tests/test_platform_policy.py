"""Agent platform tokens: the configurable user claim, lifetime cap and default scopes."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError

from fast_sandbox.adapters.auth.platform_jwt import PlatformJwtVerifier
from fast_sandbox.core import errors
from tests.conftest import Server, free_port, make_config, serve


def signing_key(tmp_path: Path) -> tuple[rsa.RSAPrivateKey, Path]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwks = tmp_path / "jwks.json"
    jwks.write_text(json.dumps({"keys": [{**jwk, "kid": "k1", "alg": "RS256", "use": "sig"}]}))
    return key, jwks


def token(key: rsa.RSAPrivateKey, audience: Any, **claims: Any) -> str:
    body = {"iss": "platform", "aud": audience, "sub": "agent-1", "exp": int(time.time()) + 60}
    return jwt.encode({**body, **claims}, key, algorithm="RS256", headers={"kid": "k1"})


@contextmanager
def platform_server(tmp_path: Path, **auth: object) -> Iterator[tuple[Server, rsa.RSAPrivateKey]]:
    key, jwks = signing_key(tmp_path)
    settings = {"platform_issuer": "platform", "platform_jwks": str(jwks), **auth}
    running = cast(
        Generator[Server], serve(make_config(tmp_path, free_port(), auth=settings), tmp_path)
    )
    try:
        yield next(running), key
    finally:
        running.close()


def test_cas_style_token_over_http(tmp_path: Path) -> None:
    """A service-to-service token: audience list, person in sender_sub, no scope."""
    options = {"platform_user_claim": "sender_sub", "platform_max_lifetime": 86400}
    options["platform_default_scopes"] = ["sandbox:files.read"]
    with platform_server(tmp_path, **options) as (server, key):
        resource = f"{server.url}/mcp"
        day = int(time.time()) + 86400 - 60
        value = token(key, [resource], sub="agent-1", sender_sub="zhangsan", exp=day)
        headers = {"Authorization": f"Bearer {value}"}
        me = httpx.get(f"{server.url}/api/v1/me", headers=headers).json()
        assert me["username"] == "zhangsan"
        assert (
            httpx.get(f"{server.url}/api/v1/projects/demo/list?path=/", headers=headers).status_code
            == 200
        )
        other = token(key, ["https://elsewhere/mcp"], sender_sub="zhangsan", exp=day)
        assert (
            httpx.get(
                f"{server.url}/api/v1/me", headers={"Authorization": f"Bearer {other}"}
            ).status_code
            == 401
        )


def test_defaults_keep_the_previous_behaviour(tmp_path: Path) -> None:
    key, jwks = signing_key(tmp_path)
    verifier = PlatformJwtVerifier("platform", str(jwks), "aud")
    found = asyncio.run(verifier.verify(token(key, "aud")))
    assert found.username == "agent-1" and found.scopes == frozenset()
    with pytest.raises(errors.Unauthenticated, match="lifetime"):
        asyncio.run(verifier.verify(token(key, "aud", exp=int(time.time()) + 3600)))


def test_lifetime_cap_boundaries(tmp_path: Path) -> None:
    key, jwks = signing_key(tmp_path)
    verifier = PlatformJwtVerifier("platform", str(jwks), "aud", max_lifetime=3600)

    def verify(lifetime: int) -> None:
        asyncio.run(verifier.verify(token(key, "aud", exp=int(time.time()) + lifetime)))

    verify(3600 + 30)  # inside the 60 second clock allowance
    with pytest.raises(errors.Unauthenticated, match="lifetime"):
        verify(3600 + 300)


def test_default_scopes_apply_only_without_a_scope_claim(tmp_path: Path) -> None:
    key, jwks = signing_key(tmp_path)
    verifier = PlatformJwtVerifier(
        "platform", str(jwks), "aud", default_scopes=frozenset({"sandbox:files.read"})
    )
    assert asyncio.run(verifier.verify(token(key, "aud"))).scopes == {"sandbox:files.read"}
    assert asyncio.run(verifier.verify(token(key, "aud", scope=""))).scopes == frozenset()
    scoped = asyncio.run(verifier.verify(token(key, "aud", scope="sandbox:execute")))
    assert scoped.scopes == {"sandbox:execute"}


@pytest.mark.parametrize("claims", [{"sender_sub": ""}, {"sender_sub": 7}, {}])
def test_unusable_user_claim_is_refused(tmp_path: Path, claims: dict[str, Any]) -> None:
    key, jwks = signing_key(tmp_path)
    verifier = PlatformJwtVerifier("platform", str(jwks), "aud", user_claims=("sender_sub",))
    with pytest.raises(errors.Unauthenticated, match="sender_sub"):
        asyncio.run(verifier.verify(token(key, "aud", **claims)))


def test_configuration_validation(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="unknown scopes"):
        make_config(tmp_path, auth={"platform_default_scopes": ["root"]})
    for empty in ("", [], ["sub", ""]):
        with pytest.raises(ValidationError, match="platform_user_claim"):
            make_config(tmp_path, auth={"platform_user_claim": empty})
    with pytest.raises(ValidationError):
        make_config(tmp_path, auth={"platform_max_lifetime": 0})
    config = make_config(tmp_path, auth={"platform_max_lifetime": 86400})
    assert config.auth.platform_max_lifetime == 86400 and config.auth.platform_user_claim == ["sub"]


def test_first_present_user_claim_names_the_user(tmp_path: Path) -> None:
    """A person's agent is named by sender_sub; an unattended agent only has sub."""
    key, jwks = signing_key(tmp_path)
    verifier = PlatformJwtVerifier("platform", str(jwks), "aud", user_claims=("sender_sub", "sub"))

    def user(**claims: Any) -> str:
        return asyncio.run(verifier.verify(token(key, "aud", **claims))).username

    assert user(sender_sub="zhangsan") == "zhangsan"
    assert user() == "agent-1"
    for unusable in ("", None, 7):  # present but unusable: do not turn into the agent
        with pytest.raises(errors.Unauthenticated, match="sender_sub"):
            user(sender_sub=unusable)


@pytest.mark.parametrize("prefix", ["", "/base"])
def test_protected_resource_metadata(tmp_path: Path, prefix: str) -> None:
    _, jwks = signing_key(tmp_path)
    port = free_port()
    public = f"http://127.0.0.1:{port}{prefix}"
    config = make_config(
        tmp_path,
        port,
        server={"listen": f"127.0.0.1:{port}", "public_url": public},
        auth={"platform_issuer": "platform", "platform_jwks": str(jwks)},
    )
    running = cast(Generator[Server], serve(config, tmp_path))
    next(running)
    try:
        root = f"http://127.0.0.1:{port}"
        url = f"{root}/.well-known/oauth-protected-resource{prefix}/mcp"
        body = httpx.get(url).json()
        assert body["resource"] == f"{public}/mcp"
        assert body["authorization_servers"] == ["platform"]
        assert body["bearer_methods_supported"] == ["header"]
        refused = httpx.post(f"{root}/mcp", json={})
        assert refused.status_code == 401
        assert refused.headers["www-authenticate"] == f'Bearer resource_metadata="{url}"'
        assert httpx.get(f"{url}/other").status_code == 404
    finally:
        running.close()


def test_no_metadata_without_a_platform(tmp_path: Path) -> None:
    running = cast(Generator[Server], serve(make_config(tmp_path, free_port()), tmp_path))
    server = next(running)
    try:
        url = f"{server.url}/.well-known/oauth-protected-resource/mcp"
        assert httpx.get(url).status_code == 404
        assert httpx.post(f"{server.url}/mcp", json={}).headers["www-authenticate"] == "Bearer"
    finally:
        running.close()


def test_actor_claim_is_configurable(tmp_path: Path) -> None:
    key, jwks = signing_key(tmp_path)
    standard = PlatformJwtVerifier("platform", str(jwks), "aud")
    by_sub = PlatformJwtVerifier(
        "platform", str(jwks), "aud", user_claims=("sender_sub", "sub"), actor_claim="sub"
    )

    def actor(verifier: PlatformJwtVerifier, **claims: Any) -> str | None:
        return asyncio.run(verifier.verify(token(key, "aud", **claims))).actor

    assert actor(standard, act={"sub": "bot"}) == "bot"
    assert actor(standard, act="bot") == "bot"
    assert actor(standard) is None and actor(standard, act={}) is None
    assert actor(by_sub, sender_sub="zhangsan") == "agent-1"


def test_actor_claim_reaches_the_audit_log(tmp_path: Path) -> None:
    options: dict[str, object] = {
        "platform_user_claim": "sender_sub",
        "platform_actor_claim": "sub",
        "platform_default_scopes": ["sandbox:files.write"],
    }
    with platform_server(tmp_path, **options) as (server, key):
        value = token(key, f"{server.url}/mcp", sender_sub="zhangsan")
        made = httpx.post(
            f"{server.url}/api/v1/projects/demo/dirs",
            json={"path": "/made"},
            headers={"Authorization": f"Bearer {value}"},
        )
        assert made.status_code == 201, made.text
        log = server.application.audit
        assert log is not None
    records = [json.loads(line) for line in audit_file(tmp_path).read_text().splitlines()]
    assert records[-1]["actor"] == "agent-1" and records[-1]["sub"] == "zhangsan"


def test_new_policy_defaults_and_validation(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    assert config.auth.platform_actor_claim == "act" and config.auth.pat_allow_never is False
    with pytest.raises(ValidationError, match="platform_actor_claim"):
        make_config(tmp_path, auth={"platform_actor_claim": ""})


def audit_file(tmp_path: Path) -> Path:
    path = make_config(tmp_path).audit.path
    assert path is not None
    return Path(path)
