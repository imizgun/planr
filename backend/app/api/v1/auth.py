"""Login via Microsoft Entra ID (OIDC authorization code flow + PKCE) and session management.

The browser is redirected back to the SPA after the callback. Outcome is signalled by a query parameter
on the return path: `auth=first_login` for a newly created account, or `auth_error=<reason>` where reason is
`domain` (not a university account), `blocked`, `cancelled` or `failed`.
"""
import datetime as dt
import logging
import secrets
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth.deps import get_oidc_client, require_user
from app.auth.oidc import EntraOIDCClient, OIDCError, new_pkce_pair
from app.auth.service import (
    LOGIN_TX_COOKIE,
    LOGIN_TX_TTL_SECONDS,
    LoginTransaction,
    create_session,
    decode_login_tx,
    delete_session,
    email_domain_allowed,
    encode_login_tx,
    safe_return_path,
    upsert_user,
)
from app.config import get_settings
from app.db import get_session
from app.models import User
from app.schemas import MeResponse

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["auth"])

AUTH_PATH = "/api/v1/auth"


def _with_param(path: str, key: str, value: str) -> str:
    parts = urlsplit(path)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in ("auth", "auth_error")]
    query.append((key, value))
    return urlunsplit(("", "", parts.path, urlencode(query), parts.fragment))


def _redirect(location: str) -> RedirectResponse:
    response = RedirectResponse(location, status_code=302)
    response.headers["Cache-Control"] = "no-store"
    return response


def _fail(return_to: str, reason: str) -> RedirectResponse:
    response = _redirect(_with_param(return_to, "auth_error", reason))
    _clear_login_tx(response)
    return response


def _clear_login_tx(response: Response) -> None:
    settings = get_settings()
    response.delete_cookie(
        LOGIN_TX_COOKIE, path=AUTH_PATH, secure=settings.cookie_secure, httponly=True, samesite="lax"
    )


@router.get("/auth/login", status_code=302, response_class=RedirectResponse)
def login(
    return_to: str | None = Query(default=None, description="Same-origin path to return to after login"),
    oidc: EntraOIDCClient = Depends(get_oidc_client),
) -> RedirectResponse:
    """Redirects the browser to the Microsoft login page."""
    settings = get_settings()
    return_path = safe_return_path(return_to)
    verifier, challenge = new_pkce_pair()
    tx = LoginTransaction(
        state=secrets.token_urlsafe(32), nonce=secrets.token_urlsafe(32), code_verifier=verifier,
        return_to=return_path,
    )
    try:
        url = oidc.authorization_url(state=tx.state, nonce=tx.nonce, code_challenge=challenge)
    except OIDCError as exc:
        log.warning("login unavailable: %s", exc)
        return _fail(return_path, "failed")
    response = _redirect(url)
    response.set_cookie(
        LOGIN_TX_COOKIE,
        encode_login_tx(tx, settings),
        max_age=LOGIN_TX_TTL_SECONDS,
        path=AUTH_PATH,
        secure=settings.cookie_secure,
        httponly=True,
        samesite="lax",  # must survive the top-level redirect back from login.microsoftonline.com
    )
    return response


@router.get("/auth/callback", status_code=302, response_class=RedirectResponse)
def callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    session: Session = Depends(get_session),
    oidc: EntraOIDCClient = Depends(get_oidc_client),
) -> RedirectResponse:
    """Redirect target registered in Entra ID: verifies the response and starts a session."""
    settings = get_settings()
    tx = decode_login_tx(request.cookies.get(LOGIN_TX_COOKIE), settings)
    if tx is None:  # expired, tampered with, or not started by this browser (login CSRF)
        return _fail("/", "failed")
    if error:
        log.info("login not completed: %s", error)
        return _fail(tx.return_to, "cancelled" if error == "access_denied" else "failed")
    if not code or not state or not secrets.compare_digest(state, tx.state):
        return _fail(tx.return_to, "failed")

    try:
        identity = oidc.redeem_code(code=code, code_verifier=tx.code_verifier, nonce=tx.nonce)
    except OIDCError as exc:
        log.warning("login failed: %s", exc)
        return _fail(tx.return_to, "failed")

    # Checked before anything is stored: no personal data of non-university accounts is kept.
    if not email_domain_allowed(identity.email, settings):
        log.info("login rejected: e-mail domain not allowed")
        return _fail(tx.return_to, "domain")

    user, created = upsert_user(session, identity, settings)
    if user.is_blocked:
        session.commit()
        return _fail(tx.return_to, "blocked")

    token = create_session(session, user, settings)
    session.commit()

    response = _redirect(_with_param(tx.return_to, "auth", "first_login") if created else tx.return_to)
    _clear_login_tx(response)
    response.set_cookie(
        settings.session_cookie_name,
        token,
        max_age=settings.session_ttl_hours * 3600,
        path="/",
        secure=settings.cookie_secure,
        httponly=True,
        samesite="lax",
    )
    return response


@router.post("/auth/logout", status_code=204)
def logout(request: Request, session: Session = Depends(get_session)) -> Response:
    """Ends the current session (idempotent). The Microsoft account session is left untouched."""
    settings = get_settings()
    delete_session(session, request.cookies.get(settings.session_cookie_name))
    session.commit()
    response = Response(status_code=204)
    response.delete_cookie(
        settings.session_cookie_name, path="/", secure=settings.cookie_secure, httponly=True, samesite="lax"
    )
    return response


@router.get("/me", response_model=MeResponse, tags=["account"])
def me(user: User = Depends(require_user)) -> MeResponse:
    """The logged-in user. 401 for guests, 403 for blocked accounts."""
    return MeResponse(
        schema_version=get_settings().schema_version,
        id=user.id,
        email=user.email,
        name=user.name,
        role=user.role,
        reputation=user.reputation,
        created_at=user.created_at.astimezone(dt.UTC).isoformat(),
    )
