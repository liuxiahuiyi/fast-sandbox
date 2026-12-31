"""The data directories of the server."""

from __future__ import annotations

import logging
import os
import pwd

from fast_sandbox.adapters.audit.jsonl import JsonlAudit
from fast_sandbox.adapters.filesystem.jail import LocalTree
from fast_sandbox.config import Config, ConfigError
from fast_sandbox.core.paths import split
from fast_sandbox.services.tenancy import Layout

log = logging.getLogger(__name__)


def service_home() -> str:
    """HOME of the user running the service; the sandbox uses the same path."""
    return pwd.getpwuid(os.getuid()).pw_dir


def open_audit(config: Config) -> JsonlAudit:
    audit = config.audit
    return JsonlAudit(audit.path, audit.max_mb * 1024 * 1024, audit.keep)


def prepare_directories(config: Config) -> None:
    tenancy = config.tenancy
    for directory in (tenancy.workspace_root, tenancy.tenant_home_root):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not os.access(directory, os.W_OK):
            raise ConfigError(f"directory is not writable: {directory}")
    if os.getuid() == 0:
        log.warning("running as root; prefer an unprivileged service user")


def open_layout(config: Config) -> Layout:
    tenancy = config.tenancy
    workspace = LocalTree(str(tenancy.workspace_root.resolve()))
    homes = LocalTree(str(tenancy.tenant_home_root.resolve()))
    try:
        return Layout(workspace, homes, LocalTree, split(service_home()))
    except ValueError as error:
        raise ConfigError(str(error)) from error
