"""YouTube channel connection (Google OAuth 2.0 & Demo Channel simulation) routes."""

import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_current_user, get_optional_user
from app.models import User, YouTubeChannel
from app.rate_limit import rate_limit
from app.schemas import DemoChannelConnectRequest, YouTubeChannelOut
from app.security import encrypt_secret, sign_oauth_state, verify_oauth_state
from app.services.youtube import (
    YOUTUBE_SCOPES,
    YouTubeError,
    build_google_oauth_url,
    exchange_code_for_tokens,
    fetch_my_youtube_channel,
)

router = APIRouter(prefix="/api/youtube", tags=["youtube"])


def _to_channel_out(ch: YouTubeChannel) -> YouTubeChannelOut:
    return YouTubeChannelOut(
        id=ch.id,
        channel_id=ch.channel_id,
        channel_title=ch.channel_title,
        channel_handle=ch.channel_handle,
        thumbnail_url=ch.thumbnail_url,
        is_demo=ch.is_demo,
        requires_reconnect=ch.requires_reconnect,
        last_error=ch.last_error,
        scopes=ch.scopes,
        created_at=ch.created_at,
    )


@router.get("/channels", response_model=list[YouTubeChannelOut])
def list_channels(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    channels = db.scalars(
        select(YouTubeChannel)
        .where(YouTubeChannel.user_id == current_user.id)
        .order_by(YouTubeChannel.created_at.desc())
    ).all()
    return [_to_channel_out(c) for c in channels]


@router.get(
    "/oauth/start",
    dependencies=[Depends(rate_limit("youtube_oauth", limit=20, window_seconds=300))],
)
def start_google_oauth(current_user: User = Depends(get_current_user)):
    settings = get_settings()
    if not settings.google_oauth_configured:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Google OAuth credentials (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET) are not configured. "
                "See the setup guide on the Channels page or connect a Demo Channel when DEMO_MODE=true."
            ),
        )
    state = sign_oauth_state(current_user.id)
    auth_url = build_google_oauth_url(state)
    return {"auth_url": auth_url}


@router.get("/oauth/callback")
def google_oauth_callback(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    current_user: User | None = Depends(get_optional_user),
    db: Session = Depends(get_db),
):
    if error:
        return RedirectResponse(
            url=f"/channels?{urlencode({'oauth_error': error})}",
            status_code=status.HTTP_302_FOUND,
        )

    if not code or not state:
        return RedirectResponse(
            url=f"/channels?{urlencode({'oauth_error': 'Missing authorization code or state.'})}",
            status_code=status.HTTP_302_FOUND,
        )

    state_data = verify_oauth_state(state)
    if not state_data:
        return RedirectResponse(
            url=f"/channels?{urlencode({'oauth_error': 'OAuth state expired or invalid. Please try again.'})}",
            status_code=status.HTTP_302_FOUND,
        )

    state_user_id = str(state_data.get("uid", ""))
    if not current_user or current_user.id != state_user_id:
        return RedirectResponse(
            url=f"/login?{urlencode({'next': '/channels', 'oauth_error': 'Session mismatch during OAuth callback.'})}",
            status_code=status.HTTP_302_FOUND,
        )

    try:
        tokens = exchange_code_for_tokens(code)
        access_token = str(tokens["access_token"])
        refresh_token = tokens.get("refresh_token")
        expires_in = int(tokens.get("expires_in", 3600))
        scope_str = str(tokens.get("scope") or " ".join(YOUTUBE_SCOPES))
        profile = fetch_my_youtube_channel(access_token)
    except YouTubeError as exc:
        return RedirectResponse(
            url=f"/channels?{urlencode({'oauth_error': str(exc)})}",
            status_code=status.HTTP_302_FOUND,
        )

    channel_id = str(profile["channel_id"])
    existing = db.scalar(
        select(YouTubeChannel).where(
            YouTubeChannel.user_id == current_user.id,
            YouTubeChannel.channel_id == channel_id,
        )
    )
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=expires_in)

    if existing:
        existing.channel_title = str(profile["channel_title"])
        existing.channel_handle = profile.get("channel_handle")
        existing.thumbnail_url = profile.get("thumbnail_url")
        existing.encrypted_access_token = encrypt_secret(access_token)
        if refresh_token:
            existing.encrypted_refresh_token = encrypt_secret(str(refresh_token))
        existing.token_expires_at = expires_at
        existing.scopes = scope_str
        existing.requires_reconnect = False
        existing.last_error = None
        existing.is_demo = False
    else:
        existing = YouTubeChannel(
            user_id=current_user.id,
            channel_id=channel_id,
            channel_title=str(profile["channel_title"]),
            channel_handle=profile.get("channel_handle"),
            thumbnail_url=profile.get("thumbnail_url"),
            is_demo=False,
            requires_reconnect=False,
            encrypted_access_token=encrypt_secret(access_token),
            encrypted_refresh_token=encrypt_secret(str(refresh_token)) if refresh_token else None,
            token_expires_at=expires_at,
            scopes=scope_str,
        )
        db.add(existing)

    db.commit()
    return RedirectResponse(
        url=f"/channels?{urlencode({'connected': existing.channel_title})}",
        status_code=status.HTTP_302_FOUND,
    )


@router.post("/demo-connect", response_model=YouTubeChannelOut, status_code=status.HTTP_201_CREATED)
def connect_demo_channel(
    payload: DemoChannelConnectRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    settings = get_settings()
    if not settings.demo_mode:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Demo YouTube channels are disabled when DEMO_MODE=false.",
        )

    demo_id = f"demo-{uuid.uuid4().hex[:10]}"
    handle = payload.channel_handle.strip()
    if not handle.startswith("@"):
        handle = f"@{handle}"

    ch = YouTubeChannel(
        user_id=current_user.id,
        channel_id=demo_id,
        channel_title=f"{payload.channel_title.strip()} [DEMO]",
        channel_handle=handle,
        is_demo=True,
        requires_reconnect=False,
        encrypted_access_token=encrypt_secret("demo-access-token"),
        encrypted_refresh_token=encrypt_secret("demo-refresh-token"),
        token_expires_at=datetime.now(timezone.utc) + timedelta(days=365),
        scopes="demo.simulation",
    )
    db.add(ch)
    db.commit()
    db.refresh(ch)
    return _to_channel_out(ch)


@router.delete("/channels/{channel_record_id}")
def disconnect_channel(
    channel_record_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ch = db.scalar(
        select(YouTubeChannel).where(
            YouTubeChannel.id == channel_record_id,
            YouTubeChannel.user_id == current_user.id,
        )
    )
    if not ch:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Channel not found.")
    db.delete(ch)
    db.commit()
    return {"ok": True}
