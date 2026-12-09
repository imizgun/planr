"""Minimal OpenID Connect relying party for Microsoft Entra ID (authorization code flow + PKCE).

The backend is a confidential client: the code is redeemed with the client secret *and* the PKCE verifier.
The ID token is validated (signature against the tenant JWKS, issuer, audience, expiry, nonce, tenant).
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt

from app.config import Settings

METADATA_TTL_SECONDS = 24 * 3600
SCOPES = "openid profile email"


class OIDCError(Exception):
    """The identity provider response could not be used (network error, invalid token, ...)."""


@dataclass(frozen=True)
class Identity:
    tenant_id: str
    subject: str  # Entra object id ('oid'), stable per user and tenant
    email: str
    name: str


def new_pkce_pair() -> tuple[str, str]:
    """(code_verifier, S256 code_challenge)"""
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


class EntraOIDCClient:
    def __init__(self, settings: Settings, http: httpx.Client | None = None) -> None:
        self._settings = settings
        self._http = http or httpx.Client(timeout=settings.auth_timeout_seconds)
        self._lock = threading.Lock()
        self._metadata: dict[str, Any] | None = None
        self._metadata_at = 0.0
        self._jwks: jwt.PyJWKSet | None = None

    @property
    def _issuer_base(self) -> str:
        return f"{self._settings.entra_authority.rstrip('/')}/{self._settings.entra_tenant_id}/v2.0"

    # --- provider metadata -------------------------------------------------------------------

    def _get_json(self, url: str) -> dict[str, Any]:
        try:
            response = self._http.get(url)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise OIDCError(f"cannot fetch {url}: {exc}") from exc

    def metadata(self) -> dict[str, Any]:
        with self._lock:
            if self._metadata is None or time.monotonic() - self._metadata_at > METADATA_TTL_SECONDS:
                self._metadata = self._get_json(f"{self._issuer_base}/.well-known/openid-configuration")
                self._metadata_at = time.monotonic()
                self._jwks = None
            return self._metadata

    def _signing_key(self, kid: str | None) -> jwt.PyJWK:
        jwks_uri = self.metadata()["jwks_uri"]
        for attempt in range(2):
            with self._lock:
                if self._jwks is None or attempt == 1:  # unknown kid -> keys were rotated, refetch once
                    try:
                        self._jwks = jwt.PyJWKSet.from_dict(self._get_json(jwks_uri))
                    except jwt.PyJWKSetError as exc:
                        raise OIDCError(f"invalid JWKS: {exc}") from exc
                for key in self._jwks.keys:
                    if key.key_id == kid:
                        return key
        raise OIDCError(f"unknown signing key {kid!r}")

    # --- flow ----------------------------------------------------------------------------------

    def authorization_url(self, *, state: str, nonce: str, code_challenge: str) -> str:
        params = {
            "client_id": self._settings.entra_client_id,
            "response_type": "code",
            "redirect_uri": self._settings.auth_redirect_uri,
            "response_mode": "query",
            "scope": SCOPES,
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "prompt": "select_account",
        }
        return f"{self.metadata()['authorization_endpoint']}?{urlencode(params)}"

    def redeem_code(self, *, code: str, code_verifier: str, nonce: str) -> Identity:
        data = {
            "client_id": self._settings.entra_client_id,
            "client_secret": self._settings.entra_client_secret.get_secret_value(),
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self._settings.auth_redirect_uri,
            "code_verifier": code_verifier,
            "scope": SCOPES,
        }
        try:
            response = self._http.post(self.metadata()["token_endpoint"], data=data)
        except httpx.HTTPError as exc:
            raise OIDCError(f"token request failed: {exc}") from exc
        if response.status_code != 200:
            # Entra error bodies hold error/error_description only, never secrets.
            raise OIDCError(f"token endpoint returned {response.status_code}: {response.text[:500]}")
        try:
            id_token = response.json()["id_token"]
        except (ValueError, KeyError) as exc:
            raise OIDCError("token response without id_token") from exc
        return self.validate_id_token(id_token, nonce=nonce)

    def validate_id_token(self, id_token: str, *, nonce: str) -> Identity:
        try:
            header = jwt.get_unverified_header(id_token)
            claims = jwt.decode(
                id_token,
                self._signing_key(header.get("kid")).key,
                algorithms=["RS256"],
                audience=self._settings.entra_client_id,
                issuer=self.metadata()["issuer"],
                options={"require": ["exp", "iat", "iss", "aud", "nonce", "tid", "oid"]},
                leeway=60,
            )
        except jwt.InvalidTokenError as exc:
            raise OIDCError(f"invalid ID token: {exc}") from exc
        if not secrets.compare_digest(str(claims["nonce"]), nonce):
            raise OIDCError("ID token nonce mismatch")
        if claims["tid"] != self._settings.entra_tenant_id:
            raise OIDCError("ID token from a foreign tenant")
        email = claims.get("email") or claims.get("preferred_username") or claims.get("upn") or ""
        return Identity(
            tenant_id=str(claims["tid"]),
            subject=str(claims["oid"]),
            email=str(email).strip().lower(),
            name=str(claims.get("name") or "").strip(),
        )
