"""Configuration schema (docs/DESIGN.md section 10)."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from fast_sandbox.core.identity import ALL_SCOPES, is_tenant_name

DATABASE_ENV = "FAST_SANDBOX_DATABASE_URL"


class ConfigError(Exception):
    pass


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Server(_Section):
    listen: str = "127.0.0.1:8443"
    public_url: str = "http://127.0.0.1:8443"

    @field_validator("public_url")
    @classmethod
    def _url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("public_url must be an http(s) URL")
        return value.rstrip("/")

    @field_validator("listen")
    @classmethod
    def _listen(cls, value: str) -> str:
        # An empty host would mean every interface: that has to be written out.
        host, _, port = value.rpartition(":")
        number = int(port) if port.isascii() and port.isdigit() else 0
        if not host.strip("[]") or not 0 < number < 65536:
            raise ValueError("listen must be host:port, such as 127.0.0.1:8443")
        return value

    @property
    def host_port(self) -> tuple[str, int]:
        host, _, port = self.listen.rpartition(":")
        return host.strip("[]"), int(port)


class Auth(_Section):
    platform_issuer: str | None = None
    platform_jwks: str | None = None
    # The claim that names the user, or several: the first one the token has is used. Platforms
    # that act for a person often name the person in a claim of their own.
    platform_user_claim: list[str] = ["sub"]
    platform_max_lifetime: int = Field(default=300, ge=1)  # seconds; longer tokens are refused
    platform_default_scopes: frozenset[str] = frozenset()  # used when a token has no scope claim
    # The claim that names the calling agent in the audit log. RFC 8693 calls it "act".
    platform_actor_claim: str = Field(default="act", min_length=1)
    pat_allow_never: bool = False  # may users create access tokens that never expire
    user_claim: str = "preferred_username"
    admins: frozenset[str] = frozenset()  # system administrators
    disabled: bool = False  # no authentication at all: everyone acts as ``disabled_user``
    disabled_user: str = "dev"
    disabled_allow_remote: bool = False  # also when listening beyond this machine

    @field_validator("platform_user_claim", mode="before")
    @classmethod
    def _claim_list(cls, value: object) -> object:
        claims = [value] if isinstance(value, str) else value
        if isinstance(claims, list) and (not claims or "" in claims):
            raise ValueError("platform_user_claim needs at least one claim name, none empty")
        return claims

    @field_validator("platform_default_scopes")
    @classmethod
    def _known_scopes(cls, value: frozenset[str]) -> frozenset[str]:
        unknown = value - ALL_SCOPES
        if unknown:
            raise ValueError(f"unknown scopes: {', '.join(sorted(unknown))}")
        return value

    @model_validator(mode="after")
    def _pair(self) -> Auth:
        if bool(self.platform_issuer) != bool(self.platform_jwks):
            raise ValueError("platform_issuer and platform_jwks must be set together")
        return self


class Tenancy(_Section):
    workspace_root: Path  # projects: tenant roots, shared directory and shared skills
    tenant_home_root: Path  # the HOME of every user, and the shared HOME

    @model_validator(mode="after")
    def _check(self) -> Tenancy:
        _require_disjoint([self.workspace_root, self.tenant_home_root])
        return self


class Sandbox(_Section):
    network: Literal["allow", "deny"] = "allow"
    timeout: int = Field(default=60, ge=1, le=600)
    memory: str = Field(default="512M", pattern=r"^[1-9]\d*[KMG]$")
    cpu: str = Field(default="100%", pattern=r"^[1-9]\d*%$")
    max_concurrency: int = Field(default=8, ge=1)
    max_per_tenant: int = Field(default=2, ge=1)
    required_commands: tuple[str, ...] = ("sh", "python3")
    allow_degraded: frozenset[Literal["proc", "network", "limits"]] = frozenset()

    @property
    def memory_bytes(self) -> int:
        return int(self.memory[:-1]) << (10 * ("KMG".index(self.memory[-1]) + 1))

    @property
    def cpu_percent(self) -> int:
        return int(self.cpu[:-1])


class Limits(_Section):
    read_mb: int = Field(default=10, ge=1)
    upload_mb: int = Field(default=100, ge=1)
    storage_mb: int = Field(default=1024, ge=1)  # per user and project
    home_mb: int = Field(default=1024, ge=1)  # per user
    shared_mb: int = Field(default=1024, ge=1)  # per project: shared directory and skills
    projects_per_user: int = Field(default=10, ge=1)
    # Files, folders and links per user and project, and per HOME: empty ones use no bytes.
    max_files: int = Field(default=200_000, ge=1)


class Ui(_Section):
    enabled: bool = True
    login: str = "oidc"
    oidc_issuer: str | None = None
    oidc_client_id: str | None = None
    oidc_client_secret_file: Path | None = None
    # "userinfo" is for providers that return no id_token from the token endpoint.
    oidc_user_source: Literal["id_token", "userinfo"] = "id_token"
    proxy_header: str | None = None
    proxy_public_key: Path | None = None
    options: dict[str, Any] = Field(default_factory=dict)

    def missing_login_settings(self) -> list[str]:
        needed = {
            "oidc": ("oidc_issuer", "oidc_client_id"),
            "proxy-jwt": ("proxy_header", "proxy_public_key"),
        }.get(self.login, ())
        return [name for name in needed if getattr(self, name) is None]


class Database(_Section):
    url: str

    @field_validator("url")
    @classmethod
    def _sqlite(cls, value: str) -> str:
        if not value.startswith("sqlite:///"):
            raise ValueError("only sqlite:///<path> is supported")
        return value

    @property
    def path(self) -> Path:
        return Path(self.url.removeprefix("sqlite:///"))


class Audit(_Section):
    path: Path
    max_mb: int = Field(default=100, ge=1)
    keep: int = Field(default=10, ge=1)


class Config(_Section):
    server: Server = Server()
    auth: Auth = Auth()
    tenancy: Tenancy
    sandbox: Sandbox = Sandbox()
    limits: Limits = Limits()
    ui: Ui = Ui(enabled=False)
    database: Database
    audit: Audit

    @model_validator(mode="after")
    def _authentication(self) -> Config:
        if not self.auth.disabled:
            if self.ui.enabled and (missing := self.ui.missing_login_settings()):
                raise ValueError(f'ui.login = "{self.ui.login}" requires: {", ".join(missing)}')
            return self
        if not is_tenant_name(self.auth.disabled_user):
            raise ValueError("auth.disabled_user must be a valid tenant name")
        host = self.server.host_port[0]
        if host not in ("127.0.0.1", "::1", "localhost") and not self.auth.disabled_allow_remote:
            raise ValueError(
                "auth.disabled with a non-local server.listen lets anyone on the network run "
                "commands; set auth.disabled_allow_remote = true if that is intended"
            )
        return self

    @model_validator(mode="after")
    def _private_files_outside_mounts(self) -> Config:
        """The database and audit log must not be reachable from any sandbox."""
        mounted = [self.tenancy.workspace_root, self.tenancy.tenant_home_root]
        for private in (self.database.path, self.audit.path):
            if not private.is_absolute():
                raise ValueError(f"{private} must be an absolute path")
            if any(private.resolve().is_relative_to(root.resolve()) for root in mounted):
                raise ValueError(f"{private} must be outside every mounted directory")
        return self


def _require_disjoint(roots: list[Path]) -> None:
    for root in roots:
        if not root.is_absolute() or root == Path("/"):
            raise ValueError(f"{root} must be an absolute path below /")
    resolved = [root.resolve() for root in roots]
    for i, one in enumerate(resolved):
        for other in resolved[i + 1 :]:
            if one.is_relative_to(other) or other.is_relative_to(one):
                raise ValueError(f"directories must not contain each other: {one}, {other}")


def load_config(path: Path) -> Config:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        if url := os.environ.get(DATABASE_ENV):
            data.setdefault("database", {})["url"] = url
        return Config.model_validate(data)
    except (OSError, tomllib.TOMLDecodeError, ValidationError) as error:
        raise ConfigError(f"{path}: {error}") from error
