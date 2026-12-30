"""How callers are authenticated, as configured."""

from __future__ import annotations

import logging
from importlib.metadata import entry_points

from fast_sandbox.adapters.auth.oidc import OidcProvider
from fast_sandbox.adapters.auth.platform_jwt import PlatformJwtVerifier
from fast_sandbox.adapters.auth.proxy_jwt import ProxyJwtProvider
from fast_sandbox.config import Config, ConfigError
from fast_sandbox.core.identity import ALL_SCOPES, Principal, tenant_for
from fast_sandbox.ports.identity import IdentityProvider

log = logging.getLogger(__name__)
PLUGIN_GROUP = "fast_sandbox.identity_providers"


def identity_provider(config: Config) -> IdentityProvider | None:
    ui = config.ui
    if not ui.enabled or config.auth.disabled:
        return None
    claim = config.auth.user_claim
    if ui.login == "oidc" and ui.oidc_issuer and ui.oidc_client_id:
        secret = None
        if ui.oidc_client_secret_file:
            secret = ui.oidc_client_secret_file.read_text(encoding="utf-8").strip()
        return OidcProvider(ui.oidc_issuer, ui.oidc_client_id, secret, claim, ui.oidc_user_source)
    if ui.login == "proxy-jwt" and ui.proxy_header and ui.proxy_public_key:
        return ProxyJwtProvider(ui.proxy_header, ui.proxy_public_key, claim)
    for plugin in entry_points(group=PLUGIN_GROUP, name=ui.login):
        provider: IdentityProvider = plugin.load()(options=ui.options, user_claim=claim)
        return provider
    raise ConfigError(f'unknown ui.login "{ui.login}": no plugin named so is installed')


def anonymous_principal(config: Config) -> Principal | None:
    """Who every request acts as when authentication is disabled."""
    if not config.auth.disabled:
        return None
    name = config.auth.disabled_user
    principal = Principal(
        name,
        tenant_for(name),
        ALL_SCOPES,
        "anonymous",
        admin=name in config.auth.admins,
    )
    log.warning("AUTHENTICATION IS DISABLED: every request acts as user %s", name)
    return principal


def platform_verifier(config: Config) -> PlatformJwtVerifier | None:
    """Accepts tokens of the agent platform, if one is configured."""
    public_url = config.server.public_url
    auth = config.auth
    return (
        PlatformJwtVerifier(
            auth.platform_issuer,
            auth.platform_jwks,
            f"{public_url}/mcp",
            user_claims=tuple(auth.platform_user_claim),
            max_lifetime=auth.platform_max_lifetime,
            default_scopes=auth.platform_default_scopes,
            actor_claim=auth.platform_actor_claim,
        )
        if auth.platform_issuer and auth.platform_jwks
        else None
    )
