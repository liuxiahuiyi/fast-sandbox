"""Users of projects on a running test server."""

from __future__ import annotations

import socket
import time
from pathlib import Path
from typing import Any

import httpx

from tests.conftest import (
    Server,
    insert_project,
    project_dir,
)
from tests.support.server import mcp_session, session
from tests.support.tree import pack


class User:
    """A signed-in browser session."""

    def __init__(self, server: Server, name: str) -> None:
        self.server, self.name = server, name
        self.http, self.headers = session(server, name)

    def get(self, url: str, **params: str) -> httpx.Response:
        return self.http.get(f"/api/v1/{url}", params=params)

    def send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        kwargs["headers"] = {**self.headers, **kwargs.get("headers", {})}
        return self.http.request(method, f"/api/v1/{url}", **kwargs)

    def create(self, name: str, auto_join: bool = True) -> httpx.Response:
        return self.send("POST", "projects", json={"name": name, "auto_join": auto_join})

    def owns(self, name: str, auto_join: bool = True) -> None:
        """Make this user the administrator of a new project, however it came to exist."""
        base = self.server.base
        insert_project(
            base / "db" / "fs.db",
            base / "workspace",
            name,
            auto_join=auto_join,
            members={self.name: "admin"},
        )

    def upload(self, project: str, path: str, files: dict[str, str], scope: str) -> httpx.Response:
        return self.send(
            "POST",
            f"projects/{project}/tree",
            params={"path": path, "scope": scope},
            content=pack(files),
            headers={"Content-Type": "application/zip"},
        )

    def put(self, project: str, path: str, size: int = 1) -> httpx.Response:
        """Upload one file of ``size`` bytes."""
        directory, _, name = path.rpartition("/")
        return self.send(
            "POST",
            f"projects/{project}/upload",
            params={"path": directory or "/", "overwrite": "true"},
            files={"file": (name, b"x" * size)},
        )

    def delete(self, project: str, path: str) -> httpx.Response:
        return self.send("DELETE", f"projects/{project}/tree", params={"path": path})

    def names(self, project: str, path: str = "/") -> list[str]:
        response = self.get(f"projects/{project}/list", path=path)
        assert response.status_code == 200, response.text
        return [entry["name"] for entry in response.json()["entries"]]

    def projects(self) -> dict[str, str | None]:
        return {p["name"]: p["role"] for p in self.get("projects").json()["projects"]}

    @property
    def home(self) -> str:
        return str(self.get("me").json()["home"])


def members(user: User, project: str) -> dict[str, str]:
    body = user.get(f"projects/{project}/members").json()
    return {m["username"]: m["role"] for m in body["members"]}


def mcp(
    server: Server, headers: dict[str, str], calls: list[tuple[str, dict[str, Any]]]
) -> list[Any]:
    """The result of each call, with these headers."""
    return mcp_session(server.url, headers, calls)[1:]


class Held:
    """A request whose headers have been sent and whose body is still being held back."""

    def __init__(self, user: User, method: str, url: str, body: bytes, kind: str) -> None:
        host, port = user.server.url.removeprefix("http://").split(":")
        headers = {
            **user.headers,
            "Cookie": "; ".join(f"{k}={v}" for k, v in user.http.cookies.items()),
            "Host": f"{host}:{port}",
            "Content-Type": kind,
            "Content-Length": str(len(body)),
            "Connection": "close",
        }
        head = f"{method} /api/v1/{url} HTTP/1.1\r\n"
        head += "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        self.socket = socket.create_connection((host, int(port)), timeout=20)
        self.socket.sendall((head + "\r\n").encode() + body[:1])
        self.rest = body[1:]
        time.sleep(0.3)  # the server has authorized it and waits for the body

    def finish(self) -> int:
        self.socket.sendall(self.rest)
        answer = b""
        while chunk := self.socket.recv(65536):
            answer += chunk
        self.socket.close()
        return int(answer.split()[1])


def shared_of(server: Server, *parts: str) -> Path:
    """Inside the shared content of the project "alpha"."""
    return project_dir(server.base, "alpha").joinpath(*parts)


def administrator_of_alpha(server: Server) -> User:
    """The administrator of the project "alpha", not of the system."""
    user = User(server, "boss")
    user.owns("alpha")
    return user
