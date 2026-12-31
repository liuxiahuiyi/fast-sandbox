"""Configuration validation and the command line."""

from __future__ import annotations

import contextlib
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from fast_sandbox import app, cli
from fast_sandbox.config import ConfigError, load_config
from fast_sandbox.services.maintenance import remove_stale_uploads
from tests.conftest import data_roots


def toml(base: Path, extra: str = "", url: str | None = None) -> Path:
    path = base / "c.toml"
    path.write_text(
        f'[tenancy]\nworkspace_root = "{base}/ws"\ntenant_home_root = "{base}/homes"\n'
        f'[database]\nurl = "{url or f"sqlite:///{base}/db/fs.db"}"\n'
        f'[audit]\npath = "{base}/log/a.jsonl"\n'
        f'[sandbox]\nallow_degraded = ["proc", "network", "limits"]\n'
        f"[ui]\nenabled = false\n{extra}"
    )
    return path


@pytest.mark.parametrize(
    "extra",
    [
        "unknown = 1\n",
        "[server]\npublic_url = 'ftp://x'\n",
        "[auth]\nplatform_issuer = 'only-half'\n",
        "[limits]\nupload_mb = 0\n",
    ],
)
def test_invalid_config(tmp_path: Path, extra: str) -> None:
    with pytest.raises(ConfigError):
        load_config(toml(tmp_path, extra))


@pytest.mark.parametrize("name", ["home_mb", "shared_mb", "projects_per_user"])
def test_project_limits_have_defaults_and_a_minimum(tmp_path: Path, name: str) -> None:
    default = {"home_mb": 1024, "shared_mb": 1024, "projects_per_user": 10}[name]
    assert getattr(load_config(toml(tmp_path)).limits, name) == default
    assert getattr(load_config(toml(tmp_path, f"[limits]\n{name} = 1\n")).limits, name) == 1
    with pytest.raises(ConfigError):
        load_config(toml(tmp_path, f"[limits]\n{name} = 0\n"))


def test_paths_must_not_overlap(tmp_path: Path) -> None:
    def config(**changes: str) -> Path:
        path = toml(tmp_path)
        text = path.read_text()
        for old, new in changes.items():
            text = text.replace(f"{tmp_path}/{old}", new)
        path.write_text(text)
        return path

    for changes in (
        {"homes": f"{tmp_path}/ws/homes"},  # one root inside the other
        {"db/fs.db": f"{tmp_path}/ws/fs.db"},  # database visible to sandboxes
        {"log/a.jsonl": f"{tmp_path}/homes/a.jsonl"},
        {"ws": "relative/ws"},
    ):
        with pytest.raises(ConfigError):
            load_config(config(**changes))


def test_login_settings_and_database_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for login in ("oidc", "proxy-jwt"):
        text = toml(tmp_path).read_text()
        text = text.replace("enabled = false", f'enabled = true\nlogin = "{login}"')
        with pytest.raises(ConfigError, match="requires"):
            load_config(_write(tmp_path, text))
    with pytest.raises(ConfigError):
        load_config(toml(tmp_path, url="postgresql://x/y"))
    monkeypatch.setenv("FAST_SANDBOX_DATABASE_URL", f"sqlite:///{tmp_path}/env.db")
    assert load_config(toml(tmp_path)).database.path == tmp_path / "env.db"


def _write(base: Path, text: str) -> Path:
    path = base / "login.toml"
    path.write_text(text)
    return path


def run_cli(*args: str) -> int:
    with pytest.raises(SystemExit) as stop:
        cli.main(list(args))
    return int(stop.value.code or 0)


def test_cli_token(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = str(toml(tmp_path))
    assert run_cli("token", "--config", config, "--user", "alice") == 0
    assert capsys.readouterr().out.startswith("fsb_")
    for args in (["--user", "Bad Name"], ["--user", "alice", "--days", "366"],
                 ["--user", "alice", "--scope", "root"]):  # fmt: skip
        assert run_cli("token", "--config", config, *args) == 2


def shared_skill(tmp_path: Path, project: str, mode: int) -> Path:
    skill = tmp_path / "ws" / project / "shared_skills" / "demo"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: d\n---\nbody\n")
    script = skill / "scripts" / "a.sh"
    script.write_text("#!/bin/sh\n")
    script.chmod(mode)
    return script


def test_cli_skills_check_and_fix(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = str(toml(tmp_path))
    assert run_cli("skills", "check", "--config", config) == 0  # no projects yet
    broken = shared_skill(tmp_path, "one", 0o644)
    other = shared_skill(tmp_path, "two", 0o644)
    (tmp_path / "ws" / "_trash" / "old" / "shared_skills").mkdir(parents=True)
    assert run_cli("skills", "check", "--config", config) == 1
    out = capsys.readouterr().out
    assert "one/demo: " in out and "not executable" in out and "_trash" not in out
    assert run_cli("skills", "fix", "--config", config, "--project", "one") == 0
    assert os.access(broken, os.X_OK) and not os.access(other, os.X_OK)
    assert run_cli("skills", "check", "--config", config, "--project", "two") == 1
    assert run_cli("skills", "fix", "--config", config) == 0
    assert os.access(other, os.X_OK)
    assert run_cli("skills", "check", "--config", config, "--project", "absent") == 1
    assert "no such project" in capsys.readouterr().out


@pytest.mark.parametrize("project", ["empty", "linked"])
def test_cli_skills_fix_without_a_script_to_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], project: str
) -> None:
    config = str(toml(tmp_path))
    skills = tmp_path / "ws" / project / "shared_skills"
    skills.mkdir(parents=True)
    outside = tmp_path / "outside.sh"
    outside.write_text("#!/bin/sh\n")
    outside.chmod(0o644)
    if project == "linked":  # a link and a folder under scripts/ are left alone
        script = shared_skill(tmp_path, project, 0o755)
        (script.parent / "link.sh").symlink_to(outside)
        (script.parent / "sub").mkdir()
    capsys.readouterr()
    run_cli("skills", "fix", "--config", config)
    assert "made executable" not in capsys.readouterr().out
    assert not os.access(outside, os.X_OK)


def test_cli_check_env_and_serve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = str(toml(tmp_path))
    served: dict[str, Any] = {}
    monkeypatch.setattr("uvicorn.run", lambda asgi, **kw: served.update(kw))
    assert run_cli("check-env", "--config", config) in (0, 1)
    assert (tmp_path / "ws").is_dir() and (tmp_path / "homes" / "shared_home").is_dir()
    assert run_cli("serve", "--config", config) == 0
    assert served["host"] == "127.0.0.1" and served["proxy_headers"] is False
    assert run_cli("serve", "--config", str(tmp_path / "missing.toml")) == 2


@pytest.mark.skipif(os.getuid() == 0, reason="root ignores file permissions")
def test_data_directories_must_be_writable(tmp_path: Path) -> None:
    (tmp_path / "ws").mkdir(mode=0o500)
    with pytest.raises(ConfigError, match="not writable"):
        app.create_application(load_config(toml(tmp_path)))


def test_startup_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app.storage, "service_home", lambda: "/tmp/svc")
    with pytest.raises(ConfigError, match="collides"):
        app.create_application(load_config(toml(tmp_path)))
    monkeypatch.undo()
    unknown = (
        toml(tmp_path)
        .read_text()
        .replace("enabled = false", 'enabled = true\nlogin = "no-such-plugin"')
    )
    with pytest.raises(ConfigError, match=r"unknown ui\.login"):
        app.create_application(load_config(_write(tmp_path, unknown)))


def test_stale_uploads_are_removed_at_startup(tmp_path: Path) -> None:
    ws = tmp_path / "ws" / "demo" / "tenants" / "alice"
    home = tmp_path / "homes" / "shared_home"
    ws.mkdir(parents=True)
    home.mkdir(parents=True)
    old, fresh, user = ws / ".fs-tmp-old", ws / ".fs-tmp-new", ws / "keep"
    shared = home / ".fs-tmp-shared"
    for path in (old, fresh, user, shared):
        path.write_text("x")
    for path in (old, user, shared):
        os.utime(path, (0, 0))
    remove_stale_uploads(data_roots(load_config(toml(tmp_path))))
    assert not old.exists() and not shared.exists() and not fresh.exists() and user.exists()


def test_cli_project(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = str(toml(tmp_path))
    create = ("project", "create", "--config", config, "--user", "alice")
    assert run_cli(*create, "open") == 0
    assert run_cli(*create, "closed", "--no-auto-join") == 0
    assert "alice is its administrator" in capsys.readouterr().out
    assert (tmp_path / "ws" / "closed" / "shared_skills").is_dir()
    with contextlib.closing(sqlite3.connect(tmp_path / "db" / "fs.db")) as db:
        projects = dict(db.execute("select name, auto_join from projects"))
        roles = db.execute("select project, username, role from project_members").fetchall()
    assert projects == {"open": 1, "closed": 0}
    assert sorted(roles) == [("closed", "alice", "admin"), ("open", "alice", "admin")]
    assert '"create_project"' in (tmp_path / "log" / "a.jsonl").read_text()
    for args in ([*create, "open"], [*create, "Bad Name"],
                 ["project", "create", "--config", config, "--user", "Bad User", "x"]):  # fmt: skip
        assert run_cli(*args) == 2
