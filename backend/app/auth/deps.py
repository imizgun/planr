"""FastAPI dependencies for the current user and server-side role checks."""
from collections.abc import Callable
from functools import lru_cache

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.auth.oidc import EntraOIDCClient
from app.auth.service import get_session_user
from app.config import get_settings
from app.db import get_session
from app.models import ROLES, User


@lru_cache
def _oidc_client() -> EntraOIDCClient:
    return EntraOIDCClient(get_settings())


def get_oidc_client() -> EntraOIDCClient:
    if not get_settings().auth_enabled:
        raise HTTPException(status_code=503, detail="Login is not configured")
    return _oidc_client()


def get_optional_user(request: Request, session: Session = Depends(get_session)) -> User | None:
    """The logged-in, non-blocked user, or None for guests."""
    user = get_session_user(session, request.cookies.get(get_settings().session_cookie_name))
    if user is None or user.is_blocked:
        return None
    return user


def require_user(request: Request, session: Session = Depends(get_session)) -> User:
    user = get_session_user(session, request.cookies.get(get_settings().session_cookie_name))
    if user is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if user.is_blocked:
        raise HTTPException(status_code=403, detail="Account is blocked")
    return user


def require_role(*roles: str) -> Callable[..., User]:
    """Dependency factory: `user: User = Depends(require_role("moderator", "admin"))`."""
    unknown = set(roles) - set(ROLES)
    if unknown:
        raise ValueError(f"unknown roles: {sorted(unknown)}")

    def dependency(user: User = Depends(require_user)) -> User:
        if user.role not in roles:
            raise HTTPException(status_code=403, detail="Insufficient role")
        return user

    return dependency
