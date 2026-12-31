from __future__ import annotations

import contextlib
import os
import socket
import sqlite3
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from playwright.sync_api import Browser, Error, sync_playwright

from fast_sandbox.adapters.storage.sql import create_tables
from fast_sandbox.app import Application, create_application
from fast_sandbox.config import Config

# tmp_path lives under /tmp (set before pytest creates its base directory).
os.environ.setdefault("PYTEST_DEBUG_TEMPROOT", "/tmp")

PROJECT = "demo"
PROXY_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
SKILL = "---\nname: {name}\ndescription: A test skill.\n---\nDo the thing.\n"


def write(path: Path, content: str, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(mode)
    return path


def project_dir(base: Path, project: str = PROJECT) -> Path:
    return base / "workspace" / project


def tenant_dir(base: Path, tenant: str = "alice", project: str = PROJECT) -> Path:
    return project_dir(base, project) / "tenants" / tenant


def home_dir(base: Path, tenant: str = "alice") -> Path:
    return base / "home" / "tenants" / tenant


def data_roots(config: Config) -> tuple[Path, Path]:
    """The two data directories, as the maintenance at startup takes them."""
    return config.tenancy.workspace_root, config.tenancy.tenant_home_root


def add_project(
    config: Config, name: str, *, auto_join: bool = True, members: dict[str, str] | None = None
) -> None:
    """Create a project directly, as if a user had made it before the server started."""
    create_tables(config.database.path)
    insert_project(
        config.database.path,
        config.tenancy.workspace_root,
        name,
        auto_join=auto_join,
        members=members,
    )


def insert_project(
    database: Path,
    workspace: Path,
    name: str,
    *,
    auto_join: bool = True,
    members: dict[str, str] | None = None,
) -> None:
    """Put a project into a database whose tables exist, also while a server is running."""
    for part in ("tenants", "shared", "shared_skills"):
        (workspace / name / part).mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "insert or ignore into projects (name, auto_join, created_by, created_at)"
            " values (?, ?, 'owner', 0)",
            (name, auto_join),
        )
        for user, role in (members or {}).items():
            db.execute(
                "insert or replace into project_members (project, username, role, created_at)"
                " values (?, ?, ?, 0)",
                (name, user, role),
            )


def make_config(base: Path, port: int = 8443, **sections: dict[str, object]) -> Config:
    project = project_dir(base)
    shared, skills = project / "shared", project / "shared_skills"
    home = base / "home" / "shared_home"
    write(shared / "docs" / "guide.txt", "shared guide\n")
    write(skills / "pdf-tools" / "SKILL.md", SKILL.format(name="pdf-tools"))
    write(skills / "pdf-tools" / "scripts" / "run.sh", "#!/bin/sh\necho ran\n", 0o755)
    write(home / ".mytool" / "token", "shared-token\n")
    write(home / ".npmrc", "shared-npmrc\n")
    public_key = base / "proxy.pem"
    public_key.write_bytes(
        PROXY_KEY.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    data: dict[str, object] = {
        "ui": {"login": "proxy-jwt", "proxy_header": "X-Auth", "proxy_public_key": public_key},
        "server": {"listen": f"127.0.0.1:{port}", "public_url": f"http://127.0.0.1:{port}"},
        "tenancy": {"workspace_root": base / "workspace", "tenant_home_root": base / "home"},
        "sandbox": {"allow_degraded": ["proc", "network", "limits"]},
        "database": {"url": f"sqlite:///{base}/db/fs.db"},
        "audit": {"path": base / "log" / "audit.jsonl"},
    }
    data.update(sections)
    config = Config.model_validate(data)
    add_project(config, PROJECT)
    return config


@dataclass
class Server:
    url: str
    base: Path
    application: Application


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def serve(config: Config, base: Path) -> Iterator[Server]:
    application = create_application(config)
    host, port = config.server.host_port
    server = uvicorn.Server(
        uvicorn.Config(application.asgi, host=host, port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "server did not start"
        time.sleep(0.02)
    try:
        yield Server(config.server.public_url, base, application)
    finally:
        server.should_exit = True
        thread.join(timeout=20)


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    yield from serve(make_config(tmp_path, free_port()), tmp_path)


@pytest.fixture
def root_server(tmp_path: Path) -> Iterator[Server]:
    """A server where "root" is a system administrator."""
    config = make_config(tmp_path, free_port(), auth={"admins": ["root"]})
    yield from serve(config, tmp_path)


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    """Google Chrome. Tests are skipped without it unless REQUIRE_BROWSER=1 (set in CI)."""
    with sync_playwright() as playwright:
        try:
            launched = playwright.chromium.launch(channel="chrome")
        except Error as error:
            if os.environ.get("REQUIRE_BROWSER") == "1":
                raise
            pytest.skip(f"Google Chrome is not available: {str(error).splitlines()[0]}")
        yield launched
        launched.close()
