"""Login transaction cookie, account provisioning and server-side sessions."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.oidc import Identity
from app.config import Settings
from app.models import User, UserSession

LOGIN_TX_COOKIE = "planr_login"
LOGIN_TX_TTL_SECONDS = 600


# --- login transaction (state, nonce, PKCE verifier, return path) --------------------------------


@dataclass(frozen=True)
class LoginTransaction:
    state: str
    nonce: str
    code_verifier: str
    return_to: str


def _sign(secret: str, payload: bytes) -> str:
    return base64.urlsafe_b64encode(hmac.new(secret.encode(), payload, hashlib.sha256).digest()).decode()


def encode_login_tx(tx: LoginTransaction, settings: Settings) -> str:
    body = {"s": tx.state, "n": tx.nonce, "v": tx.code_verifier, "r": tx.return_to,
            "e": int(time.time()) + LOGIN_TX_TTL_SECONDS}
    payload = base64.urlsafe_b64encode(json.dumps(body, separators=(",", ":")).encode())
    return f"{payload.decode()}.{_sign(settings.secret_key.get_secret_value(), payload)}"


def decode_login_tx(value: str | None, settings: Settings) -> LoginTransaction | None:
    """Returns None for a missing, tampered or expired cookie."""
    if not value or "." not in value:
        return None
    payload, signature = value.rsplit(".", 1)
    expected = _sign(settings.secret_key.get_secret_value(), payload.encode())
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        body = json.loads(base64.urlsafe_b64decode(payload))
        if int(body["e"]) < time.time():
            return None
        return LoginTransaction(state=body["s"], nonce=body["n"], code_verifier=body["v"], return_to=body["r"])
    except (ValueError, KeyError, TypeError):
        return None


def safe_return_path(value: str | None) -> str:
    """Only same-origin absolute paths are allowed (prevents open redirects)."""
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    if any(ord(ch) < 0x20 for ch in value):
        return "/"
    return value


# --- accounts ------------------------------------------------------------------------------------


def email_domain_allowed(email: str, settings: Settings) -> bool:
    if email.count("@") != 1:
        return False
    domain = email.rsplit("@", 1)[1]
    for allowed in settings.auth_allowed_email_domains:
        allowed = allowed.strip().lower().lstrip("@")
        if allowed and (domain == allowed or domain.endswith("." + allowed)):
            return True
    return False


def upsert_user(session: Session, identity: Identity, settings: Settings) -> tuple[User, bool]:
    """Finds or creates the account for an identity; refreshes e-mail and name. Returns (user, created)."""
    now = dt.datetime.now(dt.UTC)
    query = select(User).where(User.idp_tenant_id == identity.tenant_id, User.idp_subject == identity.subject)
    user = session.scalars(query).one_or_none()
    created = False
    if user is None:
        user = User(
            idp_tenant_id=identity.tenant_id,
            idp_subject=identity.subject,
            email=identity.email,
            name=identity.name,
            role="student",
            reputation=settings.initial_reputation,
            is_blocked=False,
            created_at=now,
            last_login_at=now,
        )
        session.add(user)
        try:
            session.flush()
            created = True
        except IntegrityError:  # concurrent first login of the same person
            session.rollback()
            user = session.scalars(query).one()
    user.email = identity.email
    user.name = identity.name or user.name
    user.last_login_at = now
    return user, created


# --- sessions ------------------------------------------------------------------------------------


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(session: Session, user: User, settings: Settings) -> str:
    """Stores a new session and returns the opaque token for the cookie."""
    now = dt.datetime.now(dt.UTC)
    session.execute(delete(UserSession).where(UserSession.expires_at < now))
    token = secrets.token_urlsafe(32)
    session.add(
        UserSession(
            token_hash=_hash_token(token),
            user_id=user.id,
            created_at=now,
            expires_at=now + dt.timedelta(hours=settings.session_ttl_hours),
        )
    )
    return token


def get_session_user(session: Session, token: str | None) -> User | None:
    if not token:
        return None
    row = session.scalars(
        select(UserSession).where(
            UserSession.token_hash == _hash_token(token), UserSession.expires_at > dt.datetime.now(dt.UTC)
        )
    ).one_or_none()
    return row.user if row else None


def delete_session(session: Session, token: str | None) -> None:
    if token:
        session.execute(delete(UserSession).where(UserSession.token_hash == _hash_token(token)))


def delete_user_sessions(session: Session, user_id: int) -> None:
    """Logs a user out everywhere (e.g. after blocking the account)."""
    session.execute(delete(UserSession).where(UserSession.user_id == user_id))
