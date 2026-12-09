"""Login flow against a fake Microsoft Entra ID served through httpx.MockTransport.

The real OIDC client code runs: discovery, JWKS, code redemption with PKCE and ID token validation.
"""
import base64
import datetime as dt
import hashlib
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import func, select

from app.auth.deps import get_oidc_client
from app.auth.oidc import EntraOIDCClient
from app.auth.service import LOGIN_TX_COOKIE
from app.config import get_settings
from app.main import app
from app.models import User, UserSession

TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT_ID = "planr-client-id"
CLIENT_SECRET = "planr-client-secret"
AUTHORITY = "https://login.example.test"
ISSUER = f"{AUTHORITY}/{TENANT}/v2.0"
REDIRECT_URI = "http://testserver/api/v1/auth/callback"


class FakeEntra:
    """Authorization server double. Tests tweak `claims` / `fail_token` before completing a login."""

    def __init__(self) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = "test-key"
        self.codes: dict[str, dict] = {}
        self.claims: dict = {}
        self.fail_token = False
        self.signing_key = None  # set to sign ID tokens with a key the JWKS does not publish

    def authorize(self, authorization_url: str, **claims) -> dict:
        """What the browser does at the login page: returns the callback query parameters."""
        params = {k: v[0] for k, v in parse_qs(urlsplit(authorization_url).query).items()}
        code = f"code-{len(self.codes)}"
        self.codes[code] = params
        self.claims = {
            "tid": TENANT,
            "oid": "oid-alice",
            "email": "Alice@studms.ug.edu.pl",
            "name": "Alice Kowalska",
            **claims,
        }
        return {"code": code, "state": params["state"]}

    def id_token(self, nonce: str) -> str:
        now = int(time.time())
        body = {"iss": ISSUER, "aud": CLIENT_ID, "iat": now, "nbf": now, "exp": now + 3600, "nonce": nonce,
                "sub": "pairwise-sub", **self.claims}
        body = {k: v for k, v in body.items() if v is not None}
        return jwt.encode(body, self.signing_key or self.key, algorithm="RS256", headers={"kid": self.kid})

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"{ISSUER}/.well-known/openid-configuration":
            return httpx.Response(200, json={
                "issuer": ISSUER,
                "authorization_endpoint": f"{AUTHORITY}/{TENANT}/oauth2/v2.0/authorize",
                "token_endpoint": f"{AUTHORITY}/{TENANT}/oauth2/v2.0/token",
                "jwks_uri": f"{AUTHORITY}/{TENANT}/discovery/v2.0/keys",
            })
        if url == f"{AUTHORITY}/{TENANT}/discovery/v2.0/keys":
            jwk = jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
            return httpx.Response(200, json={"keys": [{**jwk, "kid": self.kid, "use": "sig", "alg": "RS256"}]})
        if url == f"{AUTHORITY}/{TENANT}/oauth2/v2.0/token":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            issued = self.codes.pop(form.get("code"), None)
            challenge = base64.urlsafe_b64encode(
                hashlib.sha256(form.get("code_verifier", "").encode()).digest()
            ).rstrip(b"=").decode()
            if (
                self.fail_token
                or issued is None
                or form.get("client_secret") != CLIENT_SECRET
                or form.get("redirect_uri") != REDIRECT_URI
                or issued["code_challenge"] != challenge
            ):
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"id_token": self.id_token(issued["nonce"]), "token_type": "Bearer"})
        return httpx.Response(404)


@pytest.fixture
def entra(monkeypatch):
    for name, value in {
        "PLANR_ENTRA_AUTHORITY": AUTHORITY,
        "PLANR_ENTRA_TENANT_ID": TENANT,
        "PLANR_ENTRA_CLIENT_ID": CLIENT_ID,
        "PLANR_ENTRA_CLIENT_SECRET": CLIENT_SECRET,
        "PLANR_AUTH_REDIRECT_URI": REDIRECT_URI,
        "PLANR_AUTH_ALLOWED_EMAIL_DOMAINS": '["ug.edu.pl"]',
        "PLANR_SECRET_KEY": "test-secret-key",
        "PLANR_COOKIE_SECURE": "false",  # TestClient talks plain HTTP
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    fake = FakeEntra()
    oidc = EntraOIDCClient(get_settings(), http=httpx.Client(transport=httpx.MockTransport(fake.handler)))
    app.dependency_overrides[get_oidc_client] = lambda: oidc
    yield fake
    app.dependency_overrides.pop(get_oidc_client, None)
    get_settings.cache_clear()


def start_login(client, return_to: str | None = None) -> str:
    params = {"return_to": return_to} if return_to else {}
    response = client.get("/api/v1/auth/login", params=params, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["cache-control"] == "no-store"
    location = response.headers["location"]
    query = parse_qs(urlsplit(location).query)
    assert query["code_challenge_method"] == ["S256"]
    assert query["client_id"] == [CLIENT_ID]
    assert query["redirect_uri"] == [REDIRECT_URI]
    return location


def finish_login(client, entra, return_to: str | None = None, **claims) -> httpx.Response:
    params = entra.authorize(start_login(client, return_to), **claims)
    return client.get("/api/v1/auth/callback", params=params, follow_redirects=False)


def test_first_login_creates_student_and_session(client, entra, session):
    response = finish_login(client, entra, return_to="/plan?program=inf-3")
    assert response.status_code == 302
    location = urlsplit(response.headers["location"])
    assert location.path == "/plan"
    assert parse_qs(location.query) == {"program": ["inf-3"], "auth": ["first_login"]}

    set_cookie = response.headers.get_list("set-cookie")
    session_cookie = next(c for c in set_cookie if c.startswith("planr_session="))
    assert "HttpOnly" in session_cookie and "SameSite=lax" in session_cookie and "Path=/" in session_cookie

    me = client.get("/api/v1/me")
    assert me.status_code == 200
    body = me.json()
    assert body["email"] == "alice@studms.ug.edu.pl"
    assert body["name"] == "Alice Kowalska"
    assert body["role"] == "student"
    assert body["reputation"] == get_settings().initial_reputation

    # The cookie holds an opaque token; only its hash is stored.
    token = client.cookies.get("planr_session")
    stored = session.scalars(select(UserSession)).one()
    assert stored.token_hash == hashlib.sha256(token.encode()).hexdigest()


def test_second_login_reuses_account_and_refreshes_profile(client, entra, session):
    finish_login(client, entra)
    response = finish_login(client, entra, name="Alice Nowak", email="alice.nowak@ug.edu.pl")
    assert response.headers["location"] == "/"  # no first_login marker
    assert session.scalar(select(func.count()).select_from(User)) == 1
    user = session.scalars(select(User)).one()
    assert (user.name, user.email) == ("Alice Nowak", "alice.nowak@ug.edu.pl")


def test_email_falls_back_to_preferred_username(client, entra):
    finish_login(client, entra, email=None, preferred_username="bob@ug.edu.pl")
    assert client.get("/api/v1/me").json()["email"] == "bob@ug.edu.pl"


def test_foreign_domain_is_rejected_and_not_stored(client, entra, session):
    response = finish_login(client, entra, email="mallory@gmail.com")
    assert parse_qs(urlsplit(response.headers["location"]).query) == {"auth_error": ["domain"]}
    assert client.get("/api/v1/me").status_code == 401
    assert session.scalar(select(func.count()).select_from(User)) == 0


def test_lookalike_domain_is_rejected(client, entra):
    response = finish_login(client, entra, email="eve@evilug.edu.pl")
    assert "auth_error=domain" in response.headers["location"]


def test_blocked_account_cannot_log_in(client, entra, session):
    finish_login(client, entra)
    client.post("/api/v1/auth/logout")
    session.execute(User.__table__.update().values(is_blocked=True))
    session.commit()
    response = finish_login(client, entra)
    assert "auth_error=blocked" in response.headers["location"]
    assert client.get("/api/v1/me").status_code == 401


def test_blocking_cuts_off_existing_session(client, entra, session):
    finish_login(client, entra)
    session.execute(User.__table__.update().values(is_blocked=True))
    session.commit()
    assert client.get("/api/v1/me").status_code == 403


def test_state_mismatch_is_rejected(client, entra, session):
    params = entra.authorize(start_login(client))
    response = client.get(
        "/api/v1/auth/callback", params={**params, "state": "forged"}, follow_redirects=False
    )
    assert "auth_error=failed" in response.headers["location"]
    assert session.scalar(select(func.count()).select_from(User)) == 0


def test_callback_without_login_cookie_is_rejected(client, entra):
    params = entra.authorize(start_login(client))
    client.cookies.delete(LOGIN_TX_COOKIE, path="/api/v1/auth")
    response = client.get("/api/v1/auth/callback", params=params, follow_redirects=False)
    assert response.headers["location"] == "/?auth_error=failed"


def test_tampered_login_cookie_is_rejected(client, entra):
    params = entra.authorize(start_login(client))
    value = client.cookies.get(LOGIN_TX_COOKIE)
    client.cookies.set(LOGIN_TX_COOKIE, value[:-4] + "AAAA", path="/api/v1/auth")
    response = client.get("/api/v1/auth/callback", params=params, follow_redirects=False)
    assert response.headers["location"] == "/?auth_error=failed"


def test_cancelled_login(client, entra):
    start_login(client, "/plan")
    response = client.get(
        "/api/v1/auth/callback", params={"error": "access_denied", "state": "x"}, follow_redirects=False
    )
    assert response.headers["location"] == "/plan?auth_error=cancelled"


def test_token_endpoint_error(client, entra):
    entra.fail_token = True
    response = finish_login(client, entra)
    assert "auth_error=failed" in response.headers["location"]


@pytest.mark.parametrize(
    "claims",
    [
        {"tid": "99999999-0000-0000-0000-000000000000"},  # another tenant
        {"aud": "someone-else"},
        {"iss": "https://evil.example/v2.0"},
        {"exp": int(time.time()) - 3600},
        {"oid": None},
    ],
)
def test_invalid_id_token_is_rejected(client, entra, session, claims):
    response = finish_login(client, entra, **claims)
    assert "auth_error=failed" in response.headers["location"]
    assert session.scalar(select(func.count()).select_from(User)) == 0


def test_id_token_signed_with_unknown_key_is_rejected(client, entra):
    entra.signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    response = finish_login(client, entra)
    assert "auth_error=failed" in response.headers["location"]


@pytest.mark.parametrize("target", ["https://evil.example/", "//evil.example/", "/\\evil.example", "plan"])
def test_open_redirect_is_prevented(client, entra, target):
    response = finish_login(client, entra, return_to=target)
    assert response.headers["location"].startswith("/?") or response.headers["location"] == "/"


def test_logout(client, entra, session):
    finish_login(client, entra)
    response = client.post("/api/v1/auth/logout")
    assert response.status_code == 204
    assert client.get("/api/v1/me").status_code == 401
    assert session.scalar(select(func.count()).select_from(UserSession)) == 0
    assert client.post("/api/v1/auth/logout").status_code == 204  # idempotent


def test_expired_session(client, entra, session):
    finish_login(client, entra)
    session.execute(
        UserSession.__table__.update().values(expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1))
    )
    session.commit()
    assert client.get("/api/v1/me").status_code == 401


def test_me_requires_login(client):
    assert client.get("/api/v1/me").status_code == 401


def test_login_unavailable_when_not_configured(client, monkeypatch):
    monkeypatch.setenv("PLANR_ENTRA_CLIENT_ID", "")
    get_settings.cache_clear()
    try:
        assert client.get("/api/v1/auth/login", follow_redirects=False).status_code == 503
    finally:
        get_settings.cache_clear()


def test_secure_cookies_by_default(client, entra, monkeypatch):
    monkeypatch.setenv("PLANR_COOKIE_SECURE", "true")
    get_settings.cache_clear()
    response = client.get("/api/v1/auth/login", follow_redirects=False)
    assert "Secure" in response.headers["set-cookie"]
