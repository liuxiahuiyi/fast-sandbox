"""Folder uploads over HTTP."""

from __future__ import annotations

import io
import zipfile
from typing import Any

import httpx

from tests.conftest import SKILL, Server
from tests.support.server import token


def pack(files: dict[str, str], modes: dict[str, int] | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in files.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = (modes or {}).get(name, 0o100644) << 16
            archive.writestr(info, content)
    return buffer.getvalue()


def skill(name: str, **extra: str) -> dict[str, str]:
    files = {f"{name}/SKILL.md": SKILL.format(name=name)}
    files.update({f"{name}/{path}": content for path, content in extra.items()})
    return files


class Api:
    def __init__(self, server: Server, user: str = "alice", **kw: Any) -> None:
        self.url = server.url
        self.auth = {"Authorization": f"Bearer {token(server, user, **kw)}"}

    def upload(self, path: str, content: bytes, scope: str | None = None) -> httpx.Response:
        params = {"path": path, **({"scope": scope} if scope else {})}
        headers = {**self.auth, "Content-Type": "application/zip"}
        return httpx.post(
            f"{self.url}/api/v1/projects/demo/tree", params=params, content=content, headers=headers
        )

    def delete(self, path: str) -> httpx.Response:
        url = f"{self.url}/api/v1/projects/demo/tree"
        return httpx.delete(url, params={"path": path}, headers=self.auth, timeout=60)

    def get(self, endpoint: str, **params: str) -> httpx.Response:
        prefix = "" if endpoint == "me" else "projects/demo/"
        url = f"{self.url}/api/v1/{prefix}{endpoint}"
        return httpx.get(url, params=params, headers=self.auth)

    def names(self, path: str) -> list[str]:
        return [e["name"] for e in self.get("list", path=path).json()["entries"]]
