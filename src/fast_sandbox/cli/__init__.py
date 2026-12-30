"""Command line: ``serve``, ``check-env``, ``token``, ``project`` and ``skills``."""

from __future__ import annotations

import argparse
import asyncio
import logging
import stat
import sys
from pathlib import Path

import uvicorn

from fast_sandbox.app import (
    CapabilityError,
    create_application,
    create_project,
    service_home,
    skill_report,
    skill_roots,
    token_service,
)
from fast_sandbox.config import Config, ConfigError, load_config
from fast_sandbox.core.errors import SandboxError
from fast_sandbox.core.identity import SCOPE_READ, SCOPE_WRITE, tenant_for

DEFAULT_CONFIG = "/etc/fast-sandbox/config.toml"


def _serve(config: Config) -> int:
    application = create_application(config)
    host, port = config.server.host_port
    uvicorn.run(application.asgi, host=host, port=port, proxy_headers=False, server_header=False)
    return 0


def _check_env(config: Config) -> int:
    application = create_application(config)
    print(f"service HOME: {service_home()}")
    for name, value in application.sandbox_report.items():
        print(f"{name}: {value}")
    asyncio.run(application.close())
    return 1 if "execute" in application.sandbox_report else 0


def _token(config: Config, args: argparse.Namespace) -> int:
    async def create() -> None:
        service, engine = token_service(config)
        try:
            tenant_for(args.user)
            secret, token = await service.create(
                args.user, args.name, frozenset(args.scope or (SCOPE_READ, SCOPE_WRITE)), args.days
            )
        finally:
            await engine.dispose()
        print(secret)
        print(f"id={token.id} scopes={' '.join(sorted(token.scopes))}", file=sys.stderr)

    asyncio.run(create())
    return 0


def _project(config: Config, args: argparse.Namespace) -> int:
    create_project(config, args.user, args.name, auto_join=not args.no_auto_join)
    print(f"created project {args.name}; {args.user} is its administrator")
    return 0


def _skills(config: Config, args: argparse.Namespace) -> int:
    roots = skill_roots(config, args.project)
    if args.project is not None and not roots:
        print(f"no such project: {args.project}")
        return 1
    failed = False
    for project, root in roots.items():
        if args.action == "fix":
            for script in root.glob("*/scripts/**/*"):
                if script.is_file() and not script.is_symlink():
                    mode = stat.S_IMODE(script.stat().st_mode)
                    if mode | 0o111 != mode:
                        script.chmod(mode | 0o111)
                        print(f"made executable: {script}")
        for name, problem in skill_report(root).items():
            print(f"{project}/{name}: {problem or 'ok'}")
            failed = failed or problem is not None
    return 1 if failed else 0


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", type=Path, default=Path(DEFAULT_CONFIG))
    parser = argparse.ArgumentParser(prog="fast-sandbox")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", parents=[common], help="run the server")
    commands.add_parser("check-env", parents=[common], help="report what this host supports")
    token = commands.add_parser("token", parents=[common], help="create an access token locally")
    token.add_argument("--user", required=True)
    token.add_argument("--name", default="cli")
    token.add_argument("--days", type=int, default=90)
    token.add_argument("--scope", action="append", help="repeatable; default: read and write")
    project = commands.add_parser("project", parents=[common], help="create a project locally")
    project.add_argument("action", choices=("create",))
    project.add_argument("name")
    project.add_argument("--user", required=True, help="becomes its administrator")
    project.add_argument("--no-auto-join", action="store_true", help="only invited members")
    skills = commands.add_parser("skills", parents=[common], help="check shared skills")
    skills.add_argument("action", choices=("check", "fix"))
    skills.add_argument("--project", help="default: every project")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", force=True
    )
    try:
        config = load_config(args.config)
        if args.command == "serve":
            code = _serve(config)
        elif args.command == "check-env":
            code = _check_env(config)
        elif args.command == "token":
            code = _token(config, args)
        elif args.command == "project":
            code = _project(config, args)
        else:
            code = _skills(config, args)
    except (ConfigError, CapabilityError, SandboxError) as error:
        print(f"fast-sandbox: {error}", file=sys.stderr)
        code = 2
    sys.exit(code)
