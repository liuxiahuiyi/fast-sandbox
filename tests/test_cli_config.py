"""Configuration validation and the command line."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from fast_sandbox import app, cli
from fast_sandbox.config import ConfigError, load_config


def toml(base: Path, extra: str = "", tenant: str = "dynamic", url: str | None = None) -> Path:
    path = base / "c.toml"
    path.write_text(
        f'[tenancy]\nworkspace_root = "{base}/ws"\ntenant = "{tenant}"\n'
        f'shared_skills_root = "{base}/skills"\n'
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


@pytest.mark.parametrize("tenant", ["Alice", "../x", "", "1abc", "a" * 64])
def test_invalid_static_tenant(tmp_path: Path, tenant: str) -> None:
    with pytest.raises(ConfigError):
        load_config(toml(tmp_path, tenant=tenant))


def test_paths_must_not_overlap(tmp_path: Path) -> None:
    def config(**changes: str) -> Path:
        path = toml(tmp_path)
        text = path.read_text()
        for old, new in changes.items():
            text = text.replace(f"{tmp_path}/{old}", new)
        path.write_text(text)
        return path

    for changes in (
        {"skills": f"{tmp_path}/ws/skills"},  # shared inside the workspace
        {"db/fs.db": f"{tmp_path}/ws/fs.db"},  # database visible to sandboxes
        {"log/a.jsonl": f"{tmp_path}/skills/a.jsonl"},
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


def test_cli_skills_check_and_fix(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = str(toml(tmp_path))
    script = tmp_path / "skills" / "demo" / "scripts" / "a.sh"
    script.parent.mkdir(parents=True)
    (tmp_path / "skills" / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: d\n---\nbody\n"
    )
    script.write_text("#!/bin/sh\n")
    script.chmod(0o644)
    assert run_cli("skills", "check", "--config", config) == 1
    assert "not executable" in capsys.readouterr().out
    assert run_cli("skills", "fix", "--config", config) == 0
    assert os.access(script, os.X_OK)


def test_cli_check_env_and_serve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "skills").mkdir()
    config = str(toml(tmp_path, tenant="solo"))
    served: dict[str, Any] = {}
    monkeypatch.setattr("uvicorn.run", lambda asgi, **kw: served.update(kw))
    assert run_cli("check-env", "--config", config) in (0, 1)
    assert (tmp_path / "ws" / "solo" / "skills").is_dir()  # static tenants exist at startup
    assert run_cli("serve", "--config", config) == 0
    assert served["host"] == "127.0.0.1" and served["proxy_headers"] is False
    assert run_cli("serve", "--config", str(tmp_path / "missing.toml")) == 2


def test_startup_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "skills").mkdir()
    text = (
        toml(tmp_path)
        .read_text()
        .replace("[database]", f'shared_root = "{tmp_path}/absent"\n[database]')
    )
    with pytest.raises(ConfigError, match="does not exist"):
        app.create_application(load_config(_write(tmp_path, text)))
    monkeypatch.setattr(app, "service_home", lambda: "/tmp/svc")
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
    ws = tmp_path / "ws" / "alice"
    ws.mkdir(parents=True)
    old, fresh, user = ws / ".fs-tmp-old", ws / ".fs-tmp-new", ws / "keep"
    for path in (old, fresh, user):
        path.write_text("x")
    os.utime(old, (0, 0))
    os.utime(user, (0, 0))
    app.remove_stale_uploads(load_config(toml(tmp_path)))
    assert not old.exists() and fresh.exists() and user.exists()
