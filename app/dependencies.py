"""FastAPI dependencies for authentication, CSRF protection, and authorization."""

import hmac
from datetime import datetime, timezone

from fastapi import Cookie, Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User, UserSession
from app.security import hash_token, unsign_session_cookie

SESSION_COOKIE_NAME = "autovid_session"


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def get_optional_session(
    request: Request,
    db: Session = Depends(get_db),
    session_cookie: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
) -> tuple[User, UserSession] | None:
    if not session_cookie:
        return None
    raw_token = unsign_session_cookie(session_cookie)
    if not raw_token:
        return None

    token_h = hash_token(raw_token)
    sess = db.scalar(
        select(UserSession).where(
            UserSession.token_hash == token_h,
            UserSession.revoked_at.is_(None),
        )
    )
    if not sess:
        return None

    now = datetime.now(timezone.utc)
    if _ensure_utc(sess.expires_at) <= now:
        return None

    user = db.get(User, sess.user_id)
    if not user or not user.is_active:
        return None

    request.state.user = user
    request.state.csrf_token = sess.csrf_token
    return user, sess


def get_optional_user(
    auth_ctx: tuple[User, UserSession] | None = Depends(get_optional_session),
) -> User | None:
    return auth_ctx[0] if auth_ctx else None


def get_current_auth(
    request: Request,
    auth_ctx: tuple[User, UserSession] | None = Depends(get_optional_session),
    x_csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> tuple[User, UserSession]:
    if not auth_ctx:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )

    user, sess = auth_ctx
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        if not x_csrf_token or not hmac.compare_digest(x_csrf_token, sess.csrf_token):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid or missing CSRF token.",
            )
    return user, sess


def get_current_user(
    auth_ctx: tuple[User, UserSession] = Depends(get_current_auth),
) -> User:
    return auth_ctx[0]
