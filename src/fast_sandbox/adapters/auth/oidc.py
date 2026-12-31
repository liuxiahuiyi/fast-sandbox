"""OpenID Connect authorization code flow with PKCE."""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote_plus, urlencode

import httpx
import jwt

from fast_sandbox.adapters.auth.jwt_common import ALGORITHMS, LEEWAY, KeySet
from fast_sandbox.core.errors import Unauthenticated
from fast_sandbox.ports.identity import LoginRedirect

log = logging.getLogger(__name__)


class OidcProvider:
    def __init__(
        self,
        issuer: str,
        client_id: str,
        client_secret: str | None,
        user_claim: str,
        user_source: str = "id_token",
    ) -> None:
        self._source = user_source
        self._issuer = issuer
        self._client_id = client_id
        self._secret = client_secret
        self._claim = user_claim
        self._metadata: dict[str, Any] | None = None
        self._keys: KeySet | None = None

    async def _discover(self) -> dict[str, Any]:
        if self._metadata is None:
            url = self._issuer.rstrip("/") + "/.well-known/openid-configuration"
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    response = await client.get(url)
                    response.raise_for_status()
                metadata: dict[str, Any] = response.json()
                if metadata.get("issuer") != self._issuer:
                    raise Unauthenticated("issuer in discovery document does not match")
                self._keys = KeySet(metadata["jwks_uri"])
            except (httpx.HTTPError, ValueError, KeyError) as error:
                log.warning("OIDC discovery failed for %s: %r", url, error)
                raise Unauthenticated(
                    "cannot reach the identity provider; check ui.oidc_issuer"
                ) from None
            self._metadata = metadata
        return self._metadata

    async def from_headers(self, headers: Mapping[str, str]) -> str | None:
        return None

    async def begin(self, redirect_uri: str) -> LoginRedirect:
        metadata = await self._discover()
        state = {
            "state": secrets.token_urlsafe(24),
            "nonce": secrets.token_urlsafe(24),
            "verifier": secrets.token_urlsafe(48),
        }
        digest = hashlib.sha256(state["verifier"].encode()).digest()
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self._client_id,
                "redirect_uri": redirect_uri,
                "scope": "openid profile",
                "state": state["state"],
                "nonce": state["nonce"],
                "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
                "code_challenge_method": "S256",
            }
        )
        endpoint = metadata["authorization_endpoint"]
        joint = "&" if "?" in endpoint else "?"  # the endpoint may come with a query of its own
        return LoginRedirect(f"{endpoint}{joint}{query}", state)

    async def complete(
        self, query: Mapping[str, str], state: Mapping[str, str], redirect_uri: str
    ) -> str:
        if not state.get("state") or query.get("state") != state["state"]:
            raise Unauthenticated("login state does not match; start again")
        metadata = await self._discover()
        data = {
            "grant_type": "authorization_code",
            "code": query.get("code", ""),
            "redirect_uri": redirect_uri,
            "client_id": self._client_id,
            "code_verifier": state.get("verifier", ""),
        }
        auth = httpx.Auth()  # adds nothing
        if self._secret:
            # client_secret_basic is the OIDC default when the provider lists no methods.
            methods = metadata.get("token_endpoint_auth_methods_supported") or []
            if "client_secret_post" in methods and "client_secret_basic" not in methods:
                data["client_secret"] = self._secret
            else:  # RFC 6749 2.3.1: both parts are form-encoded first
                auth = httpx.BasicAuth(quote_plus(self._client_id), quote_plus(self._secret))
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(metadata["token_endpoint"], data=data, auth=auth)
            tokens = response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise _failed(
                f"token endpoint unreachable or not JSON ({type(error).__name__})"
            ) from None
        if not isinstance(tokens, dict):
            tokens = {}
        wanted = "access_token" if self._source == "userinfo" else "id_token"
        if response.status_code != 200 or not tokens.get(wanted):
            # Error codes are safe to show; token values are never included.
            detail = f"{tokens.get('error', '')} {tokens.get('error_description', '')}".strip()
            detail = detail or f"response fields: {', '.join(sorted(tokens))}"
            if wanted == "id_token" and tokens.get("access_token"):
                detail += '; set ui.oidc_user_source = "userinfo" if the provider sends no id_token'
            raise _failed(f"no {wanted}, HTTP {response.status_code}: {detail[:300]}")
        if self._source == "userinfo":
            claims = await self._userinfo(metadata, str(tokens["access_token"]))
        else:
            claims = await self._id_token(str(tokens["id_token"]), state)
        username = claims.get(self._claim)
        if not isinstance(username, str) or not username:
            names = ", ".join(sorted(claims))
            raise _failed(f'{self._source} has no "{self._claim}"; set auth.user_claim to: {names}')
        return username

    async def _id_token(self, id_token: str, state: Mapping[str, str]) -> dict[str, Any]:
        try:
            assert self._keys is not None  # noqa: S101
            claims: dict[str, Any] = jwt.decode(
                id_token,
                await self._keys.key_for(id_token),
                algorithms=ALGORITHMS,
                audience=self._client_id,
                issuer=self._issuer,
                leeway=LEEWAY,
                options={"require": ["exp", "iss", "aud"]},
            )
        except (jwt.PyJWTError, OSError, TypeError, ValueError) as error:
            raise _failed(f"id_token rejected: {type(error).__name__}: {error}") from None
        if claims.get("nonce") != state.get("nonce"):
            raise _failed("nonce does not match")
        return claims

    async def _userinfo(self, metadata: dict[str, Any], access_token: str) -> dict[str, Any]:
        """The access token came straight from the token endpoint; PKCE binds it to this login."""
        url = metadata.get("userinfo_endpoint")
        if not url:
            raise _failed("the provider has no userinfo_endpoint")
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(
                    url, headers={"Authorization": f"Bearer {access_token}"}
                )
            claims = response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise _failed(f"userinfo unreachable or not JSON ({type(error).__name__})") from None
        if response.status_code != 200 or not isinstance(claims, dict) or "sub" not in claims:
            fields = ", ".join(sorted(claims)) if isinstance(claims, dict) else ""
            raise _failed(f"userinfo rejected the token, HTTP {response.status_code}: {fields}")
        return claims


def _failed(reason: str) -> Unauthenticated:
    log.warning("OIDC login failed: %s", reason)
    return Unauthenticated(f"login failed: {reason}")
