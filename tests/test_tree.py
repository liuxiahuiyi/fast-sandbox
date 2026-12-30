"""Folder upload and removal (docs/DESIGN.md section 20), over HTTP."""

from __future__ import annotations

import io
import os
import stat
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from fast_sandbox.core import errors
from fast_sandbox.core.identity import SCOPE_READ
from fast_sandbox.services.archive import MAX_ENTRIES, read_zip
from fast_sandbox.services.files import FileService
from tests.conftest import SKILL, Server, data_roots, free_port, make_config, serve
from tests.test_server import session, token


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


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    auth: dict[str, object] = {"admins": ["root"]}
    limits: dict[str, object] = {"upload_mb": 1, "storage_mb": 2}
    config = make_config(tmp_path, free_port(), auth=auth, limits=limits)
    yield from serve(config, tmp_path)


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


def test_folder_becomes_a_subdirectory_and_is_replaced_as_a_whole(server: Server) -> None:
    api = Api(server)
    first = pack(
        {"proj/a.txt": "1", "proj/sub/b.txt": "2", "proj/.git/x": "", "__MACOSX/y": ""},
        {"proj/a.txt": 0o100755},
    )
    response = api.upload("/work", first)
    assert response.status_code == 201, response.text
    assert response.json() == {"path": "/work/proj", "files": 2, "size": 2}
    root = server.base / "workspace" / "demo" / "tenants" / "alice" / "work"
    assert (root / "proj" / "sub" / "b.txt").read_text() == "2"
    assert os.access(root / "proj" / "a.txt", os.X_OK) and not (root / "proj" / ".git").exists()
    (root / "sibling").write_text("kept")
    assert api.upload("/work", pack({"proj/c.txt": "3"})).status_code == 201
    assert sorted(p.name for p in (root / "proj").iterdir()) == ["c.txt"]
    assert sorted(p.name for p in root.iterdir()) == ["proj", "sibling"]  # no temporaries


@pytest.mark.parametrize(
    ("content", "status", "code"),
    [
        (b"not a zip", 400, "INVALID_ARGUMENT"),
        (pack({}), 400, "INVALID_ARGUMENT"),
        (pack({"a.txt": "x"}), 400, "INVALID_ARGUMENT"),
        (pack({"a/x": "", "b/y": ""}), 400, "INVALID_ARGUMENT"),
        (pack({"a/../../x": ""}), 400, "PATH_ESCAPE"),
        (pack({"/etc/x": ""}), 400, "PATH_ESCAPE"),
        (pack({"a/link": "/etc"}, {"a/link": stat.S_IFLNK | 0o777}), 400, "INVALID_ARGUMENT"),
        (pack({"a/x": "", "a/x/y": ""}), 400, "INVALID_ARGUMENT"),
        (pack({"a/big": "0" * (1024 * 1024 + 1)}), 400, "INVALID_ARGUMENT"),
        (pack({".fs-tmp-x/y": ""}), 400, "INVALID_NAME"),
    ],
)
def test_bad_archives_change_nothing(
    server: Server, content: bytes, status: int, code: str
) -> None:
    api = Api(server)
    response = api.upload("/work", content)
    if code == "INVALID_ARGUMENT" and response.status_code == 413:
        status, code = 413, "TOO_LARGE"
    assert (response.status_code, response.json()["error"]) == (status, code), response.text
    assert api.get("list", path="/work").status_code == 404


def test_unpacked_size_is_counted_not_trusted(server: Server) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("bomb/a", b"0" * 3_000_000)
    response = Api(server).upload("/", buffer.getvalue())
    assert response.status_code == 413 and len(buffer.getvalue()) < 10_000


def test_request_checks_and_quota(server: Server) -> None:
    api = Api(server)
    url = f"{server.url}/api/v1/projects/demo/tree?path=/"
    wrong = httpx.post(url, content=b"x", headers={**api.auth, "Content-Type": "text/plain"})
    assert wrong.status_code == 400
    assert api.upload("/", b"0" * (1024 * 1024 + 1)).status_code == 413
    assert api.upload("/", pack({"a/x": "1"}), scope="team").status_code == 400
    for index in range(2):
        assert api.upload("/", pack({f"d{index}/x": "0" * 900_000})).status_code in (201, 413)
    big = io.BytesIO()
    with zipfile.ZipFile(big, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("d9/x", b"0" * 900_000)
    assert api.upload("/", big.getvalue()).status_code == 507
    reader = Api(server, scopes=frozenset({SCOPE_READ}))
    assert reader.upload("/", pack({"r/x": ""})).status_code == 403
    assert reader.delete("/d0").status_code == 403
    assert httpx.post(url, content=pack({"a/x": ""})).status_code == 401
    assert httpx.delete(url).status_code == 401


@pytest.mark.parametrize(
    ("path", "folder", "status"),
    [
        ("/", "skills", 403),
        ("/", "tmp", 403),
        ("/", "shared", 403),
        ("/", "usr", 403),
        ("/", "{home_top}", 403),
        ("/{home_top}", "nobody", 201),
        ("/shared", "x", 403),
        ("/skills", "pdf-tools", 403),
        ("/skills/pdf-tools", "scripts", 403),
    ],
)
def test_personal_destinations(server: Server, path: str, folder: str, status: int) -> None:
    top = server.application.services.files.home.split("/")[1]  # "home" on Linux
    path, folder = path.format(home_top=top), folder.format(home_top=top)
    content = pack(skill(folder) if path.startswith("/skills") else {f"{folder}/x": ""})
    assert Api(server).upload(path, content).status_code == status


def test_destination_of_another_type(server: Server) -> None:
    api = Api(server)
    api.upload("/", pack({"a/x": "1"}))
    assert api.upload("/a", pack({"x/y": ""})).json()["error"] == "NOT_DIRECTORY"
    assert api.upload("/a/x", pack({"y/z": ""})).status_code == 400


def test_skill_rules(server: Server) -> None:
    api = Api(server)
    good = skill("demo", **{"scripts/run.sh": "#!/bin/sh\n", "references/r.md": "r"})
    assert api.upload("/skills", pack(good)).status_code == 201
    base = server.base / "workspace" / "demo" / "tenants" / "alice" / "skills" / "demo"
    assert os.access(base / "scripts" / "run.sh", os.X_OK)
    assert not os.access(base / "references" / "r.md", os.X_OK)
    for bad, code in (
        ({"demo/readme.md": "x"}, "SKILL_INVALID"),
        (skill("demo", **{"extra.txt": "x"}), "SKILL_LAYOUT"),
        (skill("demo", **{"other/x": "x"}), "SKILL_LAYOUT"),
        ({"demo/SKILL.md": SKILL.format(name="else")}, "SKILL_INVALID"),
        (skill("Bad_Name"), "SKILL_INVALID"),
    ):
        response = api.upload("/skills", pack(bad))
        assert response.json()["error"] == code, response.text
    assert (base / "scripts" / "run.sh").exists()  # failed uploads change nothing
    assert api.upload("/skills/demo", pack({"assets/a": "1"})).status_code == 201
    assert api.upload("/skills/demo", pack({"scripts/b.sh": "x"})).status_code == 201
    assert os.access(base / "scripts" / "b.sh", os.X_OK)
    assert api.upload("/skills/demo", pack({"other/a": ""})).json()["error"] == "SKILL_LAYOUT"
    missing = api.upload("/skills/none", pack({"assets/a": ""}))
    assert missing.json()["error"] == "SKILL_INVALID"


@pytest.mark.parametrize("path", ["/shared", "/skills", "/home"])
def test_shared_upload_needs_an_administrator(server: Server, path: str) -> None:
    response = Api(server).upload(path, pack(skill("demo")), scope="shared")
    assert response.status_code == 403 and response.json()["error"] == "FORBIDDEN"


def test_administrator_changes_shared_content_for_everyone(server: Server) -> None:
    admin, user = Api(server, "root"), Api(server)
    home = admin.get("me").json()["home"]
    assert admin.get("me").json()["system_admin"] and not user.get("me").json()["system_admin"]

    assert admin.upload("/shared", pack({"team/a.md": "hello"}), "shared").status_code == 201
    assert user.get("read", path="/shared/team/a.md").json()["text"] == "hello"

    good = pack(skill("review", **{"scripts/r.sh": "x"}))
    assert admin.upload("/skills", good, "shared").status_code == 201
    assert "review" in user.names("/skills")
    assert os.access(server.base / "workspace/demo/shared_skills/review/scripts/r.sh", os.X_OK)

    folder = pack({".cli/token.json": "{}"})
    assert admin.upload(home, folder, "shared").status_code == 201, "new HOME folder"
    assert admin.upload(home, pack({".netrc": "secret"}), "shared").status_code == 201
    assert user.get("read", path=f"{home}/.cli/token.json").json()["text"] == "{}"
    assert user.get("read", path=f"{home}/.netrc").json()["text"] == "secret"
    shared_home = server.base / "home" / "shared_home"
    assert stat.S_IMODE((shared_home / ".cli").stat().st_mode) == 0o700
    assert stat.S_IMODE((shared_home / ".netrc").stat().st_mode) == 0o600
    assert stat.S_IMODE((shared_home / ".cli" / "token.json").stat().st_mode) == 0o600
    deeper = admin.upload(f"{home}/.cli", pack({"profiles/p": "1"}), "shared")
    assert deeper.status_code == 201
    absent = admin.upload(f"{home}/.absent", pack({"d/x": ""}), "shared")
    assert absent.status_code == 404
    assert admin.upload("/elsewhere", pack({"x/y": ""}), "shared").status_code == 400

    # Ordinary users cannot remove any of it; the administrator can.
    targets = [
        "/shared/team/a.md", "/shared/team", "/skills/review",
        f"{home}/.netrc", f"{home}/.cli/profiles", f"{home}/.cli",
    ]  # fmt: skip
    for path in targets:
        denied = user.delete(path)
        assert denied.status_code == 403 and denied.json()["error"] == "READ_ONLY", path
    assert admin.delete("/skills/review/SKILL.md").json()["error"] == "SKILL_INVALID"
    for path in targets:
        response = admin.delete(path)
        assert response.status_code == 200, (path, response.text)
        assert response.json()["removed"] == "shared"
    assert "review" not in user.names("/skills") and ".netrc" not in user.names(home)


def test_delete_personal_content_and_required_directories(server: Server) -> None:
    api = Api(server)
    api.upload("/", pack({"a/b/c": "1"}))
    assert api.delete("/a").json() == {"path": "/a", "removed": "personal"}
    assert api.delete("/a").status_code == 404
    home = api.get("me").json()["home"]
    admin = Api(server, "root")
    for path in ("/", "/skills", "/tmp", "/shared", home, "/" + home.split("/")[1]):
        for who in (api, admin):
            assert who.delete(path).json()["error"] == "PROTECTED", path
    assert api.delete("/usr").status_code == 404
    assert api.delete("/../x").json()["error"] == "PATH_ESCAPE"


def test_shared_skill_shadows_personal_and_is_removed_first(server: Server) -> None:
    api, admin = Api(server), Api(server, "root")
    admin.upload("/skills", pack(skill("mine")), "shared")
    own = server.base / "workspace" / "demo" / "tenants" / "root" / "skills" / "mine"
    api.upload("/skills", pack(skill("other")))
    own.mkdir(parents=True)
    (own / "SKILL.md").write_text(SKILL.format(name="mine"))
    assert admin.delete("/skills/mine").json()["removed"] == "shared"
    assert own.exists()
    assert admin.delete("/skills/mine").json()["removed"] == "personal"


def test_bearer_token_on_file_endpoints_only(server: Server) -> None:
    api = Api(server)
    headers = api.auth
    url = f"{server.url}/api/v1/projects/demo"
    root = f"{server.url}/api/v1"
    files = {"file": ("a.txt", b"x")}
    assert httpx.post(f"{url}/upload?path=/", files=files, headers=headers).status_code == 201
    assert api.get("download", path="/a.txt").content == b"x"
    made = httpx.post(f"{url}/dirs", json={"path": "/d"}, headers=headers)
    assert made.status_code == 201
    body = {"name": "n", "scopes": [SCOPE_READ]}
    assert httpx.get(f"{root}/tokens", headers=headers).status_code == 401
    assert httpx.post(f"{root}/tokens", json=body, headers=headers).status_code == 401
    assert httpx.post(f"{root}/logout", headers=headers).status_code == 401
    bad = {"Authorization": "Bearer fsb_nope"}
    assert httpx.get(f"{url}/list", headers=bad).status_code == 401
    audit = (server.base / "log" / "audit.jsonl").read_text()
    assert '"channel": "pat"' in audit


def test_browser_session_still_needs_csrf(server: Server) -> None:
    client, headers = session(server, "root")
    content, kind = pack({"a/x": "1"}), {"Content-Type": "application/zip"}
    assert (
        client.post("/api/v1/projects/demo/tree?path=/", content=content, headers=kind).status_code
        == 403
    )
    ok = client.post(
        "/api/v1/projects/demo/tree?path=/", content=content, headers={**headers, **kind}
    )
    assert ok.status_code == 201
    assert client.delete("/api/v1/projects/demo/tree?path=/a").status_code == 403
    assert client.delete("/api/v1/projects/demo/tree?path=/a", headers=headers).status_code == 200


def test_archive_limits_and_names(monkeypatch: pytest.MonkeyPatch) -> None:
    many = pack({f"a/{i}": "" for i in range(MAX_ENTRIES + 1)})
    with pytest.raises(errors.TooLarge):
        read_zip(io.BytesIO(many), 10_000)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.mkdir("d/empty")
        archive.writestr("d/中文.txt", "x")
    result = read_zip(io.BytesIO(buffer.getvalue()), 100)
    assert ("empty",) in result.folders and ("中文.txt",) in result.files


def test_replace_failure_restores_the_old_folder(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fast_sandbox.adapters.filesystem.jail import LocalTree

    api = Api(server)
    api.upload("/", pack({"a/keep": "old"}))
    real = LocalTree.rename

    def fail_second(tree: LocalTree, parts: tuple[str, ...], name: str) -> None:
        if parts[-1].startswith(".fs-tmp-") and name == "a" and not fail_second.done:  # type: ignore[attr-defined]
            fail_second.done = True  # type: ignore[attr-defined]
            raise errors.QuotaExceeded("disk full")
        real(tree, parts, name)

    fail_second.done = False  # type: ignore[attr-defined]
    monkeypatch.setattr(LocalTree, "rename", fail_second)
    assert api.upload("/", pack({"a/new": "new"})).status_code == 507
    root = server.base / "workspace" / "demo" / "tenants" / "alice"
    assert (root / "a" / "keep").read_text() == "old"
    assert not list(root.glob(".fs-tmp-*"))


def test_service_is_typed(server: Server) -> None:
    assert isinstance(server.application.services.files, FileService)


def test_stale_staging_folders_are_removed(tmp_path: Path) -> None:
    from fast_sandbox.services.maintenance import remove_stale_uploads

    config = make_config(tmp_path)
    assert config.tenancy.workspace_root / "demo" / "shared"
    stale = [
        tmp_path / "workspace/demo/tenants/alice/.fs-tmp-a",
        config.tenancy.workspace_root / "demo" / "shared" / ".fs-tmp-b",
    ]
    for folder in stale:
        (folder / "inner").mkdir(parents=True)
        os.utime(folder, (0, 0))
    fresh = config.tenancy.workspace_root / "demo" / "shared" / ".fs-tmp-new"
    fresh.mkdir()
    remove_stale_uploads(data_roots(config))
    assert not any(f.exists() for f in stale) and fresh.exists()


@pytest.mark.parametrize(
    ("destination", "content", "script"),
    [
        ("/skills", skill("s", **{"scripts/a/b/x.sh": "x"}), "s/scripts/a/b/x.sh"),
        ("/skills/s", {"scripts/x.sh": "x"}, "s/scripts/x.sh"),
        ("/skills/s/scripts", {"a/x.sh": "x"}, "s/scripts/a/x.sh"),
        ("/skills/s/scripts/a", {"b/x.sh": "x"}, "s/scripts/a/b/x.sh"),
    ],
)
def test_scripts_are_executable_wherever_they_are_uploaded(
    server: Server, destination: str, content: dict[str, str], script: str
) -> None:
    admin = Api(server, "root")
    assert admin.upload("/skills", pack(skill("s")), "shared").status_code == 201
    assert admin.upload(destination, pack(content), "shared").status_code == 201
    assert os.access(server.base / "workspace" / "demo" / "shared_skills" / script, os.X_OK)
    assert "s" in Api(server).names("/skills")  # still a valid skill for everyone
