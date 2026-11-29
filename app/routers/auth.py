"""Authentication routes: register, login, logout, and current session profile."""

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.dependencies import SESSION_COOKIE_NAME, get_current_auth
from app.models import User, UserSession
from app.rate_limit import client_ip, rate_limit
from app.schemas import LoginRequest, RegisterRequest, UserOut
from app.security import (
    generate_session_tokens,
    hash_password,
    sign_session_cookie,
    verify_password,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _issue_session(response: Response, request: Request, db: Session, user: User) -> str:
    settings = get_settings()
    raw_token, token_hash, csrf_token = generate_session_tokens()
    expires_at = datetime.now(timezone.utc) + timedelta(hours=settings.session_ttl_hours)

    sess = UserSession(
        user_id=user.id,
        token_hash=token_hash,
        csrf_token=csrf_token,
        expires_at=expires_at,
        user_agent=(request.headers.get("user-agent") or "")[:512],
        ip_address=client_ip(request),
    )
    db.add(sess)
    db.commit()

    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=sign_session_cookie(raw_token),
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=settings.session_ttl_hours * 3600,
        path="/",
    )
    return csrf_token


@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit("auth_register", limit=10, window_seconds=300))],
)
def register(payload: RegisterRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    existing = db.scalar(select(User).where(User.email == payload.email))
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )

    user = User(
        email=payload.email,
        full_name=payload.full_name,
        password_hash=hash_password(payload.password),
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    csrf_token = _issue_session(response, request, db, user)
    return {
        "user": UserOut(
            id=user.id,
            email=user.email,
            full_name=user.full_name,
            created_at=user.created_at,
        ),
        "csrf_token": csrf_token,
    }


@router.post(
    "/login",
    dependencies=[Depends(rate_limit("auth_login", limit=15, window_seconds=300))],
)
def login(payload: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == payload.email))
    if not user or not verify_password(payload.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This account has been deactivated.",
        )

    csrf_token = _issue_session(response, request, db, user)
    return {
        "user": UserOut(
            id=user.id,
            email=user.email,
            full_name=user.full_name,
            created_at=user.created_at,
        ),
        "csrf_token": csrf_token,
    }


@router.post("/logout")
def logout(
    response: Response,
    auth_ctx: tuple[User, UserSession] = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    _, sess = auth_ctx
    sess.revoked_at = datetime.now(timezone.utc)
    db.commit()
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/me")
def me(auth_ctx: tuple[User, UserSession] = Depends(get_current_auth)):
    user, sess = auth_ctx
    return {
        "user": UserOut(
            id=user.id,
            email=user.email,
            full_name=user.full_name,
            created_at=user.created_at,
        ),
        "csrf_token": sess.csrf_token,
    }
