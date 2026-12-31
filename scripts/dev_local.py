"""Run a throwaway local server with sample data, for trying the tools and the UI.

    uv run python scripts/dev_local.py

Everything lives in /tmp/fast-sandbox, with a sample project "demo" that alice administers. For
development only: it creates a login session without an identity provider.

To test a real OpenID Connect login, create ./dev.local.toml (ignored by git):

    [auth]
    user_claim = "preferred_username"
    [ui]
    login = "oidc"
    oidc_issuer = "https://idp.example.com/realms/agents"
    oidc_client_id = "..."
    # oidc_client_secret_file = "/absolute/path"   # confidential clients only; not in /tmp
    # oidc_user_source = "userinfo"   # if the provider returns no id_token

and register http://127.0.0.1:8443/home/callback as a redirect URI. It is used once
oidc_client_id is filled in.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import tomllib
from pathlib import Path
from typing import Any

import uvicorn

from fast_sandbox.app import create_application
from fast_sandbox.config import Config
from fast_sandbox.core.errors import AlreadyExists
from fast_sandbox.core.identity import ALL_SCOPES, Principal
from fast_sandbox.services.authentication import TokenService
from fast_sandbox.services.projects import ProjectService

BASE = Path("/tmp/fast-sandbox")  # noqa: S108
PORT = 8443
TOKEN_NAME = "local"  # noqa: S105 - the name of the token this script makes
PROJECT = "demo"
URL = f"http://127.0.0.1:{PORT}"
SKILL = "---\nname: hello\ndescription: A sample shared skill.\n---\nSay hello.\n"


OVERRIDES = Path(__file__).resolve().parent.parent / "dev.local.toml"


def overrides() -> dict[str, Any]:
    """Login settings of the developer, or nothing if they are not complete yet."""
    if not OVERRIDES.exists():
        return {}
    data = tomllib.loads(OVERRIDES.read_text(encoding="utf-8"))
    disabled = data.get("auth", {}).get("disabled")
    return data if disabled or data.get("ui", {}).get("oidc_client_id") else {}


def samples() -> dict[str, str]:
    return {
        f"workspace/{PROJECT}/shared/guide.txt": "shared, read-only\n",
        f"workspace/{PROJECT}/shared_skills/hello/SKILL.md": SKILL,
        "home/shared_home/.mytool/token": "shared-token\n",
    }


def write_samples(files: dict[str, str]) -> None:
    for name, content in files.items():
        path = BASE / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def prepare() -> Config:
    BASE.mkdir(mode=0o700, exist_ok=True)
    if BASE.stat().st_uid != os.getuid():  # /tmp is shared with other local users
        raise SystemExit(f"{BASE} belongs to another user")
    write_samples({n: c for n, c in samples().items() if n.startswith("home/")})
    data: dict[str, Any] = {
        "server": {"listen": f"127.0.0.1:{PORT}", "public_url": URL},
        "tenancy": {"workspace_root": BASE / "workspace", "tenant_home_root": BASE / "home"},
        "sandbox": {"allow_degraded": ["proc", "network", "limits"]},
        "auth": {"admins": ["alice"]},  # so that projects can be created on the page
        # Never contacted: the session below replaces the login.
        "ui": {"login": "oidc", "oidc_issuer": "https://idp.invalid", "oidc_client_id": "dev"},
        "database": {"url": f"sqlite:///{BASE}/db/fs.db"},
        "audit": {"path": BASE / "log" / "audit.jsonl"},
    }
    for section, values in overrides().items():
        data[section] = {**data.get(section, {}), **values}
    return Config.model_validate(data)


async def local_token(tokens: TokenService) -> str:
    """A fresh token for this run. Earlier ones are revoked so restarts never hit the limit."""
    for old in await tokens.list("alice"):
        if old.name == TOKEN_NAME and old.revoked_at is None:
            await tokens.revoke("alice", old.id)
    secret, _ = await tokens.create("alice", TOKEN_NAME, ALL_SCOPES)
    return secret


async def sample_project(projects: ProjectService) -> None:
    """The project of the samples, administered by alice."""
    alice = Principal("alice", "alice", ALL_SCOPES, "ui", admin=True)
    with contextlib.suppress(AlreadyExists):
        await projects.create(alice, PROJECT, auto_join=True)
    # After creating: a project cannot be created over existing files.
    write_samples({n: c for n, c in samples().items() if n.startswith("workspace/")})


def main() -> None:
    application = create_application(prepare())
    services = application.services

    async def credentials() -> tuple[str, str]:
        await sample_project(services.projects)
        token = await local_token(services.tokens)
        session = await services.sessions.create("alice")
        await application.engine.dispose()  # connections belong to this event loop
        return token, session

    token, session = asyncio.run(credentials())
    if overrides().get("auth", {}).get("disabled"):
        ui = f"UI     open {URL}/home (authentication is disabled)"
    elif overrides():
        ui = f"UI     open {URL}/home and log in"
    else:
        if OVERRIDES.exists():
            print(f"{OVERRIDES.name}: oidc_client_id is empty, using a local session instead")
        ui = (
            f"UI     open {URL}/home, run this in the browser console, then reload:\n"
            f'       document.cookie = "fs_session={session}; path=/"'
        )
    print(f"""
{ui}

MCP    claude mcp add --transport http sandbox {URL}/mcp \\
         --header "Authorization: Bearer {token}" --header "X-Project: {PROJECT}"
""")
    uvicorn.run(application.asgi, host="127.0.0.1", port=PORT)


if __name__ == "__main__":
    main()
