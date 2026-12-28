from __future__ import annotations

import os
import socket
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

from fast_sandbox.app import Application, create_application
from fast_sandbox.config import Config

# tmp_path lives under /tmp (set before pytest creates its base directory).
os.environ.setdefault("PYTEST_DEBUG_TEMPROOT", "/tmp")

PROXY_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
SKILL = "---\nname: {name}\ndescription: A test skill.\n---\nDo the thing.\n"


def write(path: Path, content: str, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(mode)
    return path


def make_config(base: Path, port: int = 8443, **sections: dict[str, object]) -> Config:
    shared, skills, home = base / "shared", base / "shared-skills", base / "shared-home"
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
        "tenancy": {
            "workspace_root": base / "workspace",
            "shared_root": shared,
            "shared_skills_root": skills,
        },
        "sandbox": {
            "shared_home": [home],
            "allow_degraded": ["proc", "network", "limits"],
        },
        "database": {"url": f"sqlite:///{base}/db/fs.db"},
        "audit": {"path": base / "log" / "audit.jsonl"},
    }
    data.update(sections)
    return Config.model_validate(data)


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
