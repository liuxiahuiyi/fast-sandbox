"""The upload and download tools: the commands they return are run here against a real server."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from fast_sandbox.core import errors
from fast_sandbox.core.identity import ALL_SCOPES, SCOPE_READ, SCOPE_WRITE
from fast_sandbox.services import tickets
from tests.conftest import SKILL, Server, free_port, make_config, project_dir, serve, write
from tests.support.projects import User, mcp
from tests.support.server import mcp_calls
from tests.support.tree import pack

MB = 1024 * 1024
needs_tools = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("sh", "curl", "zip", "unzip")),
    reason="curl, zip and unzip are needed to run the commands",
)


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    limits: dict[str, object] = {"upload_mb": 2}
    auth: dict[str, object] = {"admins": ["root"]}
    config = make_config(tmp_path / "srv", free_port(), limits=limits, auth=auth)
    yield from serve(config, tmp_path / "srv")


@pytest.fixture
def local(tmp_path: Path) -> Path:
    """The user's machine."""
    folder = tmp_path / "local"
    folder.mkdir()
    return folder


def remote(server: Server, *parts: str) -> Path:
    return project_dir(server.base).joinpath("tenants", "alice", *parts)


def headers(
    server: Server,
    scopes: frozenset[str] = ALL_SCOPES,
    *,
    user: str = "alice",
    project: str = "demo",
) -> dict[str, str]:
    tokens = server.application.services.tokens
    secret, _ = asyncio.run(tokens.create(user, "t", scopes))
    return {"Authorization": f"Bearer {secret}", "X-Project": project}


def mcp_tools(server: Server, auth: dict[str, str]) -> list[Any]:
    credential = auth["Authorization"].split()[1]
    tools, *_ = mcp_calls(server.url, credential, [])
    return list(tools)


def ask(
    server: Server, auth: dict[str, str], tool: str, source: str, destination: str
) -> tuple[bool, str]:
    arguments = {"source": source, "destination": destination}
    (result,) = mcp(server, auth, [(tool, arguments)])
    return result.is_error, result.content[0].text


def command(server: Server, auth: dict[str, str], tool: str, source: str, destination: str) -> str:
    failed, text = ask(server, auth, tool, source, destination)
    assert not failed, text
    assert "Nothing has been transferred yet" in text and "LOCAL shell" in text
    return text.split("```sh\n", 1)[1].rsplit("\n```", 1)[0]


def run(script: str, cwd: Path, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/sh", "-c", script], cwd=cwd, capture_output=True, text=True, timeout=60,
        env={**os.environ, **env},
    )  # fmt: skip


def done(result: subprocess.CompletedProcess[str]) -> str:
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def refused(result: subprocess.CompletedProcess[str], *expected: str) -> None:
    assert result.returncode != 0, result.stdout
    for text in expected:
        assert text in result.stdout + result.stderr, result.stdout + result.stderr


# -- the commands ----------------------------------------------------------------------


def test_the_command_goes_to_the_mcp_address_with_a_one_time_credential(server: Server) -> None:
    auth = headers(server)
    token = auth["Authorization"].split()[1]
    for tool, source in (("upload", "a.txt"), ("download", "/shared/docs/guide.txt")):
        script = command(server, auth, tool, source, "/in" if tool == "upload" else "out")
        assert token not in script  # the access token never reaches the model
        (ticket,) = set(re.findall(r"'Authorization: Bearer (fst_[\w-]+)'", script))
        assert "'X-Project: demo'" in script
        urls = re.findall(r"'(http[^']+)'", script)
        assert urls and all(u.startswith(f"{server.url}/mcp?transfer={tool}") for u in urls)
        assert "-X POST" in script and "/api/" not in script
        log = (server.base / "log" / "audit.jsonl").read_text()
        assert ticket not in log and token not in log
    assert '"upload_command"' in log and '"download_command"' in log


@needs_tools
@pytest.mark.parametrize(
    "name",
    ["a.txt", "空 格 & 'quote' $x.bin", "-dash", ".hidden", "[id].tsx", "{a,b}.txt", "x]y[.txt"],
)
def test_a_file_goes_up_and_comes_down(server: Server, local: Path, name: str) -> None:
    auth = headers(server)
    content = os.urandom(100_000)
    (local / name).write_bytes(content)
    out = done(run(command(server, auth, "upload", name, "/in/deeper"), local))
    assert json.loads(out.strip()) == {"path": f"/in/deeper/{name}", "size": len(content)}
    assert remote(server, "in", "deeper", name).read_bytes() == content

    script = command(server, auth, "download", f"/in/deeper/{name}", "back")
    assert "downloaded to" in done(run(script, local))
    assert (local / "back" / name).read_bytes() == content
    assert (local / "back" / name).stat().st_mode & 0o777 == 0o644
    assert [p.name for p in (local / "back").iterdir()] == [name]  # no temporary file left


@needs_tools
def test_a_folder_goes_up_and_comes_down(server: Server, local: Path) -> None:
    auth = headers(server)
    source = local / "项目 资料"
    write(source / "说明.md", "内容")
    write(source / "sub" / "run.sh", "#!/bin/sh\n", 0o755)
    (source / "empty").mkdir()
    (source / "link").symlink_to("/etc/passwd")  # links are left on the local machine
    out = done(run(command(server, auth, "upload", "项目 资料/", "/in"), local))
    assert json.loads(out.strip())["path"] == "/in/项目 资料"
    top = remote(server, "in", "项目 资料")
    assert (top / "说明.md").read_text() == "内容" and (top / "empty").is_dir()
    assert os.access(top / "sub" / "run.sh", os.X_OK)
    assert not (top / "link").exists() and not (top / "link").is_symlink()

    done(run(command(server, auth, "download", "/in/项目 资料", "back"), local))
    back = local / "back" / "项目 资料"
    assert (back / "说明.md").read_text() == "内容" and (back / "empty").is_dir()
    assert os.access(back / "sub" / "run.sh", os.X_OK)
    assert [p.name for p in (local / "back").iterdir()] == ["项目 资料"]


@needs_tools
def test_names_that_look_like_patterns(server: Server, local: Path) -> None:
    auth = headers(server)
    names = ["a[1].txt", "a1.txt", "*", "?", "-x", "@list", "a b"]
    for name in names:
        write(local / "box" / name, name)
    done(run(command(server, auth, "upload", "box", "/"), local))
    assert {p.name: p.read_text() for p in remote(server, "box").iterdir()} == {n: n for n in names}


@needs_tools
@pytest.mark.skipif(os.getuid() == 0, reason="root ignores file permissions")
@pytest.mark.parametrize("locked", ["sub", "sub/secret"])
def test_a_folder_that_cannot_be_read_completely_is_not_uploaded(
    server: Server, local: Path, locked: str
) -> None:
    """It would replace the remote folder with one that misses files."""
    auth = headers(server)
    write(local / "box" / "kept", "1")
    write(local / "box" / "sub" / "secret", "2")
    done(run(command(server, auth, "upload", "box", "/"), local))
    script = command(server, auth, "upload", "box", "/")
    (local / "box" / locked).chmod(0)
    try:
        assert run(script, local).returncode != 0
    finally:
        (local / "box" / locked).chmod(0o700)
    assert remote(server, "box", "sub", "secret").read_text() == "2"


@needs_tools
def test_a_name_with_a_line_break_is_refused(server: Server, local: Path) -> None:
    auth = headers(server)
    write(local / "box" / "two\nlines", "x")
    refused(run(command(server, auth, "upload", "box", "/"), local), "line break")
    assert not remote(server, "box").exists()


@needs_tools
def test_a_download_that_cannot_be_unpacked_leaves_nothing(server: Server, local: Path) -> None:
    auth = headers(server)
    tools = local.parent / "broken"
    tools.mkdir()
    (tools / "unzip").write_text('#!/bin/sh\nmkdir -p "$4/docs"; exit 9\n')
    (tools / "unzip").chmod(0o755)
    script = command(server, auth, "download", "/shared/docs", "out")
    result = run(script, local, PATH=f"{tools}{os.pathsep}{os.environ['PATH']}")
    assert result.returncode != 0 and list((local / "out").iterdir()) == []


@needs_tools
def test_empty_folders_and_files(server: Server, local: Path) -> None:
    auth = headers(server)
    (local / "nothing").mkdir()
    (local / "zero").write_bytes(b"")
    done(run(command(server, auth, "upload", "nothing", "/"), local))
    done(run(command(server, auth, "upload", "zero", "/"), local))
    assert remote(server, "nothing").is_dir() and remote(server, "zero").read_bytes() == b""


@needs_tools
def test_the_home_directory_of_the_local_machine(server: Server, local: Path) -> None:
    auth = headers(server)
    write(local / "my files" / "a", "a")
    done(run(command(server, auth, "upload", "~/my files", "/"), local, HOME=str(local)))
    assert remote(server, "my files", "a").read_text() == "a"
    script = command(server, auth, "download", "/my files", "~/again")
    done(run(script, local.parent, HOME=str(local)))
    assert (local / "again" / "my files" / "a").read_text() == "a"
    script = command(server, auth, "download", "/my files/a", "~")
    done(run(script, local.parent, HOME=str(local)))
    assert (local / "a").read_text() == "a"


@needs_tools
def test_the_whole_tree_downloads_under_the_project_name(server: Server, local: Path) -> None:
    auth = headers(server)
    done(run(command(server, auth, "download", "/", "all"), local))
    assert (local / "all" / "demo" / "shared" / "docs" / "guide.txt").exists()


@needs_tools
@pytest.mark.parametrize("folder", [False, True])
def test_a_local_directory_that_starts_with_a_dash(
    server: Server, local: Path, folder: bool
) -> None:
    auth = headers(server)
    source = "/shared/docs" if folder else "/shared/docs/guide.txt"
    done(run(command(server, auth, "download", source, "-out"), local))
    found = local / "-out" / ("docs/guide.txt" if folder else "guide.txt")
    assert found.read_text() == "shared guide\n"


@needs_tools
@pytest.mark.parametrize("folder", [False, True])
def test_nothing_local_is_overwritten_by_a_download(
    server: Server, local: Path, folder: bool
) -> None:
    auth = headers(server)
    source = "/shared/docs" if folder else "/shared/docs/guide.txt"
    name = "docs" if folder else "guide.txt"
    write(local / "out" / name, "mine")
    refused(run(command(server, auth, "download", source, "out"), local), "exists already")
    assert (local / "out" / name).read_text() == "mine"


@needs_tools
def test_uploading_again_replaces(server: Server, local: Path) -> None:
    auth = headers(server)
    write(local / "box" / "old", "1")
    write(local / "f", "1")
    for _ in range(2):
        done(run(command(server, auth, "upload", "box", "/"), local))
        done(run(command(server, auth, "upload", "f", "/"), local))
    (local / "box" / "old").rename(local / "box" / "new")
    (local / "f").write_text("2")
    done(run(command(server, auth, "upload", "box", "/"), local))
    done(run(command(server, auth, "upload", "f", "/"), local))
    assert sorted(p.name for p in remote(server, "box").iterdir()) == ["new"]
    assert remote(server, "f").read_text() == "2"


@needs_tools
def test_what_the_server_refuses_is_shown_and_fails(server: Server, local: Path) -> None:
    auth = headers(server)
    write(local / "f", "x")
    refused(run(command(server, auth, "upload", "f", "/shared"), local), "READ_ONLY", "HTTP 403")
    (local / "big").write_bytes(b"x" * (2 * MB + 1))
    refused(run(command(server, auth, "upload", "big", "/"), local), "TOO_LARGE", "HTTP 413")
    assert not remote(server, "big").exists()
    (local / "full").write_bytes(b"x" * (2 * MB))  # exactly the limit
    done(run(command(server, auth, "upload", "full", "/"), local))
    write(local / "box" / "SKILL.md", "no frontmatter")
    refused(run(command(server, auth, "upload", "box", "/skills"), local), "SKILL_INVALID")
    refused(run(command(server, auth, "upload", "absent", "/"), local), "no such file or folder")
    script = command(server, auth, "download", "/full", "out")
    remote(server, "full").unlink()  # gone between the call and the command
    refused(run(script, local), "NOT_FOUND", "HTTP 404")
    assert list((local / "out").iterdir()) == []  # nothing half downloaded


@needs_tools
@pytest.mark.parametrize("missing", ["zip", "unzip"])
def test_a_missing_tool_is_named(server: Server, local: Path, missing: str) -> None:
    auth = headers(server)
    write(local / "box" / "f", "x")
    tools = local.parent / "tools"
    tools.mkdir()
    for tool in ("sh", "curl", "mktemp", "rm", "cat", "find", "dirname", "mkdir", "mv", "chmod",
                 "zip", "unzip"):  # fmt: skip
        if tool != missing:
            (tools / tool).symlink_to(str(shutil.which(tool)))
    if missing == "zip":
        script = command(server, auth, "upload", "box", "/")
    else:
        script = command(server, auth, "download", "/shared/docs", "out")
    refused(run(script, local, PATH=str(tools)), f"{missing} is not installed")
    assert not remote(server, "box").exists()


@needs_tools
def test_paths_cannot_inject_commands(server: Server, local: Path) -> None:
    auth = headers(server)
    for source in ("$(touch pwned)", "`touch pwned`", "a'; touch pwned; '", 'a"; touch pwned'):
        script = command(server, auth, "upload", source, "/x$(touch pwned)")
        refused(run(script, local), "no such file")
        script = command(server, auth, "download", "/shared/docs/guide.txt", source)
        run(script, local)
    assert not list(local.rglob("pwned"))


# -- what the tools refuse --------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "source", "destination", "code"),
    [
        ("upload", "", "/", "INVALID_ARGUMENT"),
        ("upload", "/", "/", "INVALID_ARGUMENT"),
        ("upload", ".", "/", "INVALID_ARGUMENT"),
        ("upload", "a/..", "/", "INVALID_ARGUMENT"),
        ("upload", "~", "/", "INVALID_ARGUMENT"),
        ("upload", "a", "/..", "PATH_ESCAPE"),
        ("download", "/missing", "out", "NOT_FOUND"),
        ("download", "/usr", "out", "NOT_FOUND"),
        ("download", "/shared/docs", "", "INVALID_ARGUMENT"),
        ("download", "/shared/docs", "a\0b", "INVALID_ARGUMENT"),
    ],
)
def test_what_the_tools_refuse(
    server: Server, tool: str, source: str, destination: str, code: str
) -> None:
    failed, text = ask(server, headers(server), tool, source, destination)
    assert failed and code in text, text


@pytest.mark.parametrize(
    ("scopes", "tool", "allowed"),
    [
        ({SCOPE_READ}, "upload", False),
        ({SCOPE_READ}, "download", True),
        ({SCOPE_WRITE}, "upload", True),
        ({SCOPE_WRITE}, "download", False),
    ],
)
def test_scopes(server: Server, scopes: set[str], tool: str, allowed: bool) -> None:
    source = "f" if tool == "upload" else "/shared/docs/guide.txt"
    failed, text = ask(server, headers(server, frozenset(scopes)), tool, source, "/x")
    assert failed is not allowed, text


# -- the transfer requests themselves ---------------------------------------------------


def post(
    server: Server, auth: dict[str, str], query: dict[str, str], content: bytes = b""
) -> httpx.Response:
    return httpx.post(f"{server.url}/mcp", params=query, content=content, headers=auth)


def ticket(
    server: Server, auth: dict[str, str], tool: str, source: str, destination: str
) -> dict[str, str]:
    """The headers of the command a tool returns."""
    script = command(server, auth, tool, source, destination)
    (secret,) = set(re.findall(r"Bearer (fst_[\w-]+)", script))
    return {"Authorization": f"Bearer {secret}", "X-Project": "demo"}


DOWNLOAD = {"transfer": "download"}
UPLOAD = {"transfer": "upload", "kind": "file"}


def down(server: Server, auth: dict[str, str], path: str = "/shared/docs/guide.txt") -> Any:
    return ticket(server, auth, "download", path, "out")


def up(server: Server, auth: dict[str, str], name: str = "f", path: str = "/") -> dict[str, str]:
    return ticket(server, auth, "upload", name, path)


def test_a_credential_works_once(server: Server) -> None:
    auth = headers(server)
    once = down(server, auth)
    assert post(server, once, DOWNLOAD).text == "shared guide\n"
    again = post(server, once, DOWNLOAD)
    assert again.status_code == 401 and "call the tool again" in again.json()["message"]
    failed = up(server, auth)  # a refused transfer uses it up too
    assert post(server, failed, {"transfer": "upload", "kind": "other"}, b"x").status_code == 400
    assert post(server, failed, UPLOAD, b"x").status_code == 401
    assert not remote(server, "f").exists()


def test_a_credential_expires(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    once = down(server, headers(server))
    monkeypatch.setattr(time, "monotonic", lambda: 10.0**12)
    assert post(server, once, DOWNLOAD).status_code == 401


def test_only_a_credential_of_this_server_transfers(server: Server) -> None:
    auth = headers(server)
    assert post(server, {"X-Project": "demo"}, DOWNLOAD).status_code == 401
    wrong = {"Authorization": "Bearer fst_wrong", "X-Project": "demo"}
    answer = post(server, wrong, DOWNLOAD)
    assert answer.status_code == 401 and answer.headers["www-authenticate"].startswith("Bearer")
    # Neither the access token itself nor a browser session.
    assert post(server, auth, DOWNLOAD).status_code == 401
    session = User(server, "alice")
    assert session.http.post("/mcp", params=DOWNLOAD).status_code == 401
    # A ticket is no credential for anything else.
    once = down(server, auth)
    assert post(server, once, {}, b"{}").status_code == 401
    listing = httpx.get(f"{server.url}/api/v1/projects/demo/list", headers=once)
    assert listing.status_code == 401


def test_a_credential_is_for_one_operation(server: Server) -> None:
    auth = headers(server)
    assert post(server, down(server, auth), UPLOAD, b"x").status_code == 400
    assert post(server, up(server, auth), DOWNLOAD).status_code == 400
    # What is transferred is fixed by the ticket, not by the request.
    once = down(server, auth)
    answer = post(server, once, {**DOWNLOAD, "path": "/shared"})
    assert answer.text == "shared guide\n"
    once = up(server, auth, "f")
    answer = post(server, once, {**UPLOAD, "path": "/shared", "name": "g"}, b"x")
    assert answer.json() == {"path": "/f", "size": 1}


@pytest.mark.parametrize("change", ["revoked", "expired"])
def test_the_token_is_checked_again_at_the_transfer(server: Server, change: str) -> None:
    auth = headers(server)
    once = down(server, auth)
    tokens = server.application.services.tokens
    if change == "revoked":
        (token,) = asyncio.run(tokens.list("alice"))
        asyncio.run(tokens.revoke("alice", token.id))
    else:
        with contextlib.closing(sqlite3.connect(server.base / "db" / "fs.db")) as db, db:
            db.execute("update access_tokens set expires_at = 1")
    assert post(server, once, DOWNLOAD).status_code == 401


def test_the_project_is_checked_again_at_the_transfer(server: Server) -> None:
    auth = headers(server)
    once = down(server, auth)
    database = server.base / "db" / "fs.db"
    with contextlib.closing(sqlite3.connect(database)) as db, db:
        db.execute("update projects set created_at = 5 where name = 'demo'")  # made again
    assert post(server, once, DOWNLOAD).status_code == 404
    once = down(server, auth)
    with contextlib.closing(sqlite3.connect(database)) as db, db:
        db.execute("update projects set auto_join = 0")
        db.execute("delete from project_members")
    assert post(server, once, DOWNLOAD).status_code == 404


def test_the_scope_is_needed_to_ask(server: Server) -> None:
    writer = headers(server, frozenset({SCOPE_WRITE}))
    reader = headers(server, frozenset({SCOPE_READ}))
    for auth, tool, source in ((reader, "upload", "f"), (writer, "download", "/shared/docs")):
        failed, text = ask(server, auth, tool, source, "x")
        assert failed and "FORBIDDEN" in text


def test_nothing_is_read_from_a_caller_who_may_not_write(server: Server) -> None:
    """A token that lost the scope between asking and sending."""
    auth = headers(server, frozenset({SCOPE_WRITE}))
    once = up(server, auth)
    with contextlib.closing(sqlite3.connect(server.base / "db" / "fs.db")) as db, db:
        db.execute("update access_tokens set scopes = ?", (SCOPE_READ,))
    assert post(server, once, UPLOAD, b"x" * (3 * MB)).status_code == 403


def test_a_folder_upload_is_cut_off_at_the_limit(server: Server) -> None:
    """Also when what arrives is no archive at all: it is not all received first."""
    once = up(server, headers(server), "box")
    answer = post(server, once, {"transfer": "upload", "kind": "folder"}, b"x" * (3 * MB))
    assert answer.status_code == 413, answer.text


@pytest.mark.parametrize("top", ["box", "other"])
def test_the_folder_sent_is_the_one_asked_for(server: Server, top: str) -> None:
    once = up(server, headers(server), "box")
    answer = post(server, once, {"transfer": "upload", "kind": "folder"}, pack({f"{top}/f": "x"}))
    assert answer.status_code == (201 if top == "box" else 400), answer.text
    assert not remote(server, "other").exists()


def test_only_post_transfers(server: Server) -> None:
    once = down(server, headers(server))
    answer = httpx.get(f"{server.url}/mcp", params=DOWNLOAD, headers=once)
    assert answer.status_code == 405 and answer.headers["allow"] == "POST"
    assert post(server, once, DOWNLOAD).status_code == 200  # not used up
    # Without the parameter /mcp is MCP as before.
    auth = headers(server)
    assert httpx.post(f"{server.url}/mcp", headers=auth, content=b"x").status_code != 201


def test_a_folder_archive_without_a_length_is_limited_too(server: Server) -> None:
    def chunks() -> Iterator[bytes]:
        for _ in range(3):
            yield b"x" * MB

    once = up(server, headers(server), "big")
    answer = httpx.post(f"{server.url}/mcp", params=UPLOAD, content=chunks(), headers=once)
    assert answer.status_code == 413 and not remote(server, "big").exists()


def test_an_aborted_upload_leaves_nothing(server: Server, caplog: pytest.LogCaptureFixture) -> None:
    once = up(server, headers(server))
    host, port = server.url.removeprefix("http://").split(":")
    head = f"POST /mcp?transfer=upload&kind=file HTTP/1.1\r\nHost: {host}:{port}\r\n"
    head += "".join(f"{k}: {v}\r\n" for k, v in once.items()) + "Content-Length: 100\r\n\r\nx"
    with socket.create_connection((host, int(port))) as client:
        client.sendall(head.encode())
    time.sleep(0.5)
    assert not remote(server, "f").exists()
    assert "Exception in ASGI application" not in caplog.text


# -- shared content ----------------------------------------------------------------------


@needs_tools
@pytest.mark.parametrize("name", ["boss", "root", "member"])
def test_nobody_writes_shared_content_through_the_tools(
    server: Server, local: Path, name: str
) -> None:
    """Not even the administrators, who can on the web page."""
    User(server, "boss").owns("alpha")
    home = str(User(server, "root").home)
    project = project_dir(server.base, "alpha")
    shared_home = server.base / "home" / "shared_home"
    write(project / "shared_skills" / "tool" / "SKILL.md", SKILL.format(name="tool"))
    write(project / "shared" / "docs" / "kept", "kept")
    before = {p: p.read_bytes() for p in [*project.rglob("*"), *shared_home.rglob("*")]
              if p.is_file() and "tenants" not in p.parts}  # fmt: skip
    auth = headers(server, user=name, project="alpha")
    write(local / "kept", "changed")
    write(local / "tool" / "SKILL.md", SKILL.format(name="tool"))
    write(local / "docs" / "new", "x")
    write(local / ".npmrc", "x")
    write(local / ".mytool" / "token", "x")
    for source, destination in (
        ("kept", "/shared"),
        ("kept", "/shared/docs"),
        ("docs", "/shared"),
        ("tool", "/skills"),
        ("kept", "/skills/tool/references"),
        (".npmrc", home),
        (".mytool", home),
        ("kept", f"{home}/.mytool"),
    ):
        script = command(server, auth, "upload", source, destination)
        refused(run(script, local), "READ_ONLY")
    after = {p: p.read_bytes() for p in [*project.rglob("*"), *shared_home.rglob("*")]
             if p.is_file() and "tenants" not in p.parts}  # fmt: skip
    assert after == before


@needs_tools
def test_what_is_not_shared_is_still_personal(server: Server, local: Path) -> None:
    """Under /skills and HOME, next to the shared entries."""
    home = str(User(server, "root").home)
    write(local / "mine" / "SKILL.md", SKILL.format(name="mine"))
    write(local / ".own", "x")
    auth = headers(server, user="root")
    done(run(command(server, auth, "upload", "mine", "/skills"), local))
    done(run(command(server, auth, "upload", ".own", home), local))
    assert (project_dir(server.base) / "tenants" / "root" / "skills" / "mine").is_dir()
    assert not (project_dir(server.base) / "shared_skills" / "mine").exists()
    assert not (server.base / "home" / "shared_home" / ".own").exists()


def test_the_tools_offer_no_way_to_name_a_scope(server: Server) -> None:
    (tools,) = [mcp_tools(server, headers(server))]
    (upload,) = [t for t in tools if t.name == "upload"]
    assert set(upload.input_schema["properties"]) == {"source", "destination"}


# -- the tickets themselves --------------------------------------------------------------


def test_each_tenant_keeps_a_limited_number_of_unused_tickets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tickets, "MAX_PER_TENANT", 3)
    now = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    service = tickets.TicketService()

    def issue(tenant: str, path: str) -> str:
        return service.issue(tickets.Transfer("download", tenant, "demo", 0, "secret", path))

    other = issue("bob", "/b")
    mine = [issue("alice", f"/{n}") for n in range(5)]
    for gone in mine[:2]:
        with pytest.raises(errors.Unauthenticated):
            service.redeem(gone)
    assert [service.redeem(s).path for s in mine[2:]] == ["/2", "/3", "/4"]
    assert service.redeem(other).path == "/b"
    issue("alice", "/old")
    now[0] = tickets.TTL_SECONDS  # exactly expired
    issue("alice", "/new")
    assert len(service._issued) == 1  # expired ones are dropped
    assert "secret" not in repr(tickets.Transfer("download", "a", "demo", 0, "secret", "/"))


def test_without_authentication(tmp_path: Path) -> None:
    config = make_config(tmp_path, free_port(), auth={"disabled": True})
    for server in serve(config, tmp_path):
        anyone = {"X-Project": "demo"}
        once = ticket(server, anyone, "download", "/shared/docs/guide.txt", "o")
        evil = {**once, "Origin": "http://evil.example"}
        assert post(server, evil, DOWNLOAD).status_code == 403
        assert post(server, once, DOWNLOAD).text == "shared guide\n"
        assert post(server, anyone, DOWNLOAD).status_code == 401  # a ticket is still needed


def test_a_ticket_without_a_credential_needs_disabled_authentication(server: Server) -> None:
    """Such tickets are only issued when authentication is off; one must not work otherwise."""
    service = server.application.services.tickets
    secret = service.issue(tickets.Transfer("download", "alice", "demo", 0, None, "/shared"))
    auth = {"Authorization": f"Bearer {secret}", "X-Project": "demo"}
    assert post(server, auth, DOWNLOAD).status_code == 401


# -- names and settings of the local machine that changed what was sent --------------------


@needs_tools
def test_a_name_that_looks_like_a_range_sends_that_file(server: Server, local: Path) -> None:
    auth = headers(server)
    for name, content in (("a1.txt", "ONE"), ("a2.txt", "TWO"), ("a[1-2].txt", "BRACKETS")):
        (local / name).write_text(content)
    done(run(command(server, auth, "upload", "a[1-2].txt", "/in"), local))
    assert [p.name for p in remote(server, "in").iterdir()] == ["a[1-2].txt"]
    assert remote(server, "in", "a[1-2].txt").read_text() == "BRACKETS"


@needs_tools
def test_cdpath_does_not_send_another_folder(server: Server, local: Path) -> None:
    auth = headers(server)
    write(local / "sub" / "proj" / "mine", "x")
    write(local / "other" / "sub" / "proj" / "WRONG", "x")
    script = command(server, auth, "upload", "sub/proj", "/in")
    done(run(script, local, CDPATH=str(local / "other")))
    assert [p.name for p in remote(server, "in", "proj").iterdir()] == ["mine"]


@needs_tools
@pytest.mark.parametrize("name", ["Icon\r", "a\rb", "a\nb"])
def test_names_zip_cannot_list_are_refused(server: Server, local: Path, name: str) -> None:
    auth = headers(server)
    write(local / "box" / "kept", "x")
    write(local / "box" / name, "x")
    refused(run(command(server, auth, "upload", "box", "/"), local), "line break")
    assert not remote(server, "box").exists()


@needs_tools
@pytest.mark.parametrize("folder", [False, True])
def test_what_appears_during_a_download_is_not_overwritten(
    server: Server, local: Path, folder: bool
) -> None:
    auth = headers(server)
    source = "/shared/docs" if folder else "/shared/docs/guide.txt"
    name = "docs" if folder else "guide.txt"
    # A curl that creates the target while "downloading", before running the real one.
    tools = local.parent / "racing"
    tools.mkdir()
    appear = local / "out" / name
    make = f"mkdir -p '{appear}'" if folder else f"echo mine > '{appear}'"
    (tools / "curl").write_text(f'#!/bin/sh\n{make}\nexec {shutil.which("curl")} "$@"\n')
    (tools / "curl").chmod(0o755)
    script = command(server, auth, "download", source, "out")
    refused(run(script, local, PATH=f"{tools}{os.pathsep}{os.environ['PATH']}"), "exists already")
    if folder:
        assert list(appear.iterdir()) == []
    else:
        assert appear.read_text() == "mine\n"
    assert [p.name for p in (local / "out").iterdir()] == [name]


# -- repositories ----------------------------------------------------------------------


@needs_tools
def test_a_repository_keeps_its_history_through_download_and_upload(
    server: Server, local: Path
) -> None:
    auth = headers(server)
    head = remote(server, "repo", ".git", "HEAD")
    write(local / "repo" / ".git" / "HEAD", "ref: refs/heads/main\n")
    write(local / "repo" / ".git" / "objects" / "ab" / "cdef", "object")
    write(local / "repo" / "code.py", "v1")
    done(run(command(server, auth, "upload", "repo", "/"), local))
    assert head.read_text() == "ref: refs/heads/main\n"
    done(run(command(server, auth, "download", "/repo", "work"), local))
    (local / "work" / "repo" / "code.py").write_text("v2")
    done(run(command(server, auth, "upload", "work/repo", "/"), local))
    assert head.read_text() == "ref: refs/heads/main\n"
    assert remote(server, "repo", ".git", "objects", "ab", "cdef").read_text() == "object"
    assert remote(server, "repo", "code.py").read_text() == "v2"


@needs_tools
def test_control_characters_in_names_survive_a_download(server: Server, local: Path) -> None:
    auth = headers(server)
    write(remote(server, "odd", "tab\there"), "x")
    write(remote(server, "odd", "tabhere"), "y")
    done(run(command(server, auth, "download", "/odd", "out"), local))
    got = {p.name: p.read_text() for p in (local / "out" / "odd").iterdir()}
    assert got == {"tab\there": "x", "tabhere": "y"}
