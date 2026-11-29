"""Google OAuth 2.0 and YouTube Data API v3 integration with resumable uploads."""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urlencode

import httpx
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import YouTubeChannel
from app.security import decrypt_secret, encrypt_secret

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
YOUTUBE_CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"
YOUTUBE_UPLOAD_INIT_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
YOUTUBE_THUMBNAIL_URL = "https://www.googleapis.com/upload/youtube/v3/thumbnails/set"

YOUTUBE_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]


class YouTubeError(Exception):
    """Base exception for YouTube API integration."""

    def __init__(self, message: str, code: str = "youtube_error", retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class YouTubeAuthRevokedError(YouTubeError):
    def __init__(self, message: str = "YouTube access was revoked or expired. Please reconnect your channel.") -> None:
        super().__init__(message, code="auth_revoked", retryable=False)


class YouTubeQuotaError(YouTubeError):
    def __init__(self, message: str, code: str = "quota_exceeded") -> None:
        super().__init__(message, code=code, retryable=False)


class YouTubeTransientError(YouTubeError):
    def __init__(self, message: str, code: str = "transient_error") -> None:
        super().__init__(message, code=code, retryable=True)


class YouTubeSessionExpiredError(YouTubeError):
    def __init__(self, message: str = "Resumable upload session expired.") -> None:
        super().__init__(message, code="resumable_session_expired", retryable=True)


@dataclass
class YouTubeUploadResult:
    video_id: str
    video_url: str
    is_demo: bool = False
    warning: str | None = None


def build_google_oauth_url(state: str) -> str:
    settings = get_settings()
    if not settings.google_oauth_configured:
        raise YouTubeError(
            "Google OAuth client credentials are not configured.",
            code="oauth_not_configured",
        )
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": " ".join(YOUTUBE_SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


def exchange_code_for_tokens(code: str) -> dict[str, object]:
    settings = get_settings()
    if not settings.google_oauth_configured:
        raise YouTubeError("Google OAuth is not configured.", code="oauth_not_configured")

    with httpx.Client(timeout=20.0) as client:
        resp = client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "redirect_uri": settings.google_redirect_uri,
                "grant_type": "authorization_code",
            },
        )
    if resp.status_code != 200:
        detail = _extract_google_error(resp)
        raise YouTubeError(f"Google token exchange failed: {detail}", code="oauth_exchange_failed")
    return resp.json()


def fetch_my_youtube_channel(access_token: str) -> dict[str, str | None]:
    with httpx.Client(timeout=20.0) as client:
        resp = client.get(
            YOUTUBE_CHANNELS_URL,
            params={"part": "snippet", "mine": "true"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
    if resp.status_code == 401:
        raise YouTubeAuthRevokedError("Access token rejected while fetching YouTube channel.")
    if resp.status_code == 403:
        raise YouTubeQuotaError(_extract_google_error(resp))
    if resp.status_code != 200:
        raise YouTubeError(
            f"Unable to fetch YouTube channel profile: {_extract_google_error(resp)}",
            code="channel_fetch_failed",
        )
    items = resp.json().get("items") or []
    if not items:
        raise YouTubeError(
            "No YouTube channel found for this Google account. Create a YouTube channel first.",
            code="no_channel",
        )
    item = items[0]
    snippet = item.get("snippet", {})
    thumbs = snippet.get("thumbnails", {})
    thumb_url = (thumbs.get("default") or thumbs.get("medium") or {}).get("url")
    return {
        "channel_id": item["id"],
        "channel_title": snippet.get("title") or "YouTube Channel",
        "channel_handle": snippet.get("customUrl"),
        "thumbnail_url": thumb_url,
    }


def _extract_google_error(resp: httpx.Response) -> str:
    try:
        payload = resp.json()
        err = payload.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or str(err)
            errors = err.get("errors") or []
            reason = errors[0].get("reason") if errors and isinstance(errors[0], dict) else None
            return f"{msg} ({reason})" if reason else str(msg)
        desc = payload.get("error_description") or payload.get("error")
        if desc:
            return str(desc)
    except Exception:
        pass
    return f"HTTP {resp.status_code}"


def _extract_error_reason(resp: httpx.Response) -> str | None:
    try:
        payload = resp.json()
        err = payload.get("error")
        if isinstance(err, dict):
            errors = err.get("errors") or []
            if errors and isinstance(errors[0], dict):
                return errors[0].get("reason")
        if isinstance(err, str):
            return err
    except Exception:
        pass
    return None


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def ensure_valid_access_token(db: Session, channel: YouTubeChannel, force_refresh: bool = False) -> str:
    """Return a valid decrypted OAuth access token, refreshing via refresh_token when needed."""
    if channel.is_demo:
        return "demo-token"

    if channel.requires_reconnect:
        raise YouTubeAuthRevokedError(
            channel.last_error or "Channel requires reconnection via Google OAuth."
        )

    now = datetime.now(timezone.utc)
    expires_at = _ensure_utc(channel.token_expires_at)
    needs_refresh = force_refresh or not expires_at or expires_at <= (now + timedelta(minutes=5))

    if not needs_refresh:
        return decrypt_secret(channel.encrypted_access_token)

    refresh_token = decrypt_secret(channel.encrypted_refresh_token or "")
    if not refresh_token:
        channel.requires_reconnect = True
        channel.last_error = "Missing OAuth refresh token. Please reconnect your YouTube channel."
        db.commit()
        raise YouTubeAuthRevokedError(channel.last_error)

    settings = get_settings()
    if not settings.google_oauth_configured:
        raise YouTubeError("Google OAuth credentials are not configured on the server.")

    try:
        with httpx.Client(timeout=20.0) as client:
            resp = client.post(
                GOOGLE_TOKEN_URL,
                data={
                    "client_id": settings.google_client_id,
                    "client_secret": settings.google_client_secret,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                },
            )
    except httpx.RequestError as exc:
        raise YouTubeTransientError(f"Network error refreshing YouTube token: {exc}") from exc

    if resp.status_code != 200:
        reason = _extract_error_reason(resp)
        detail = _extract_google_error(resp)
        if resp.status_code in {400, 401} or reason == "invalid_grant":
            channel.requires_reconnect = True
            channel.last_error = f"Google OAuth refresh failed ({detail}). Please reconnect."
            db.commit()
            raise YouTubeAuthRevokedError(channel.last_error)
        raise YouTubeTransientError(f"Temporary error refreshing token: {detail}")

    data = resp.json()
    new_access = data["access_token"]
    expires_in = int(data.get("expires_in", 3600))
    channel.encrypted_access_token = encrypt_secret(new_access)
    if data.get("refresh_token"):
        channel.encrypted_refresh_token = encrypt_secret(data["refresh_token"])
    channel.token_expires_at = now + timedelta(seconds=expires_in)
    channel.requires_reconnect = False
    channel.last_error = None
    db.commit()
    return new_access


def _parse_tags(raw_tags: str) -> list[str]:
    tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    return tags[:30]


def _initiate_resumable_upload(
    client: httpx.Client,
    access_token: str,
    title: str,
    description: str,
    tags: list[str],
    visibility: str,
    category_id: str,
    mime_type: str,
    total_bytes: int,
) -> str:
    metadata = {
        "snippet": {
            "title": title[:100],
            "description": description[:5000],
            "tags": tags,
            "categoryId": category_id or "22",
        },
        "status": {
            "privacyStatus": visibility if visibility in {"private", "unlisted", "public"} else "private",
            "selfDeclaredMadeForKids": False,
        },
    }
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json; charset=UTF-8",
        "X-Upload-Content-Length": str(total_bytes),
        "X-Upload-Content-Type": mime_type,
    }
    resp = client.post(
        YOUTUBE_UPLOAD_INIT_URL,
        params={"uploadType": "resumable", "part": "snippet,status"},
        headers=headers,
        content=json.dumps(metadata),
    )
    _raise_for_youtube_http(resp, context="initiate upload")
    upload_uri = resp.headers.get("location") or resp.headers.get("Location")
    if not upload_uri:
        raise YouTubeTransientError("YouTube did not return a resumable upload session URI.")
    return upload_uri


def _query_upload_offset(client: httpx.Client, upload_uri: str, total_bytes: int) -> int:
    """Query YouTube resumable upload offset when resuming an interrupted upload."""
    resp = client.put(
        upload_uri,
        headers={
            "Content-Length": "0",
            "Content-Range": f"bytes */{total_bytes}",
        },
    )
    if resp.status_code == 308:
        range_header = resp.headers.get("range") or resp.headers.get("Range")
        if range_header:
            match = re.match(r"bytes=0-(\d+)", range_header)
            if match:
                return int(match.group(1)) + 1
        return 0
    if resp.status_code in {404, 410}:
        raise YouTubeSessionExpiredError("Previous resumable upload URI expired.")
    if resp.status_code in {200, 201}:
        # Already completed previously!
        return total_bytes
    _raise_for_youtube_http(resp, context="query upload offset")
    return 0


def _raise_for_youtube_http(resp: httpx.Response, context: str) -> None:
    if resp.status_code in {200, 201, 308}:
        return
    reason = _extract_error_reason(resp)
    detail = _extract_google_error(resp)

    if resp.status_code == 401:
        raise YouTubeAuthRevokedError(f"YouTube authorization failed during {context}: {detail}")
    if resp.status_code == 403:
        if reason in {"quotaExceeded", "dailyLimitExceeded", "uploadLimitExceeded"}:
            raise YouTubeQuotaError(f"YouTube API quota/upload limit reached: {detail}", code=reason)
        raise YouTubeError(f"YouTube permission denied during {context}: {detail}", code=reason or "forbidden")
    if resp.status_code in {404, 410}:
        raise YouTubeSessionExpiredError(f"Upload session expired during {context}: {detail}")
    if resp.status_code in {429, 500, 502, 503, 504}:
        raise YouTubeTransientError(f"YouTube temporary error during {context}: {detail}", code=f"http_{resp.status_code}")
    raise YouTubeError(f"YouTube API error during {context}: {detail}", code=reason or f"http_{resp.status_code}")


def upload_video_resumable(
    access_token: str,
    video_path: Path,
    mime_type: str,
    title: str,
    description: str,
    raw_tags: str,
    visibility: str,
    category_id: str,
    existing_session_uri: str | None = None,
    on_session_uri: Callable[[str], None] | None = None,
) -> YouTubeUploadResult:
    """Perform chunked resumable upload to YouTube Data API v3."""
    settings = get_settings()
    total_bytes = video_path.stat().st_size
    chunk_size = max(256 * 1024, settings.youtube_chunk_size_bytes)
    tags = _parse_tags(raw_tags)

    with httpx.Client(timeout=120.0) as client:
        upload_uri = existing_session_uri
        offset = 0

        if upload_uri:
            try:
                offset = _query_upload_offset(client, upload_uri, total_bytes)
            except YouTubeSessionExpiredError:
                upload_uri = None
                offset = 0

        if not upload_uri:
            upload_uri = _initiate_resumable_upload(
                client=client,
                access_token=access_token,
                title=title,
                description=description,
                tags=tags,
                visibility=visibility,
                category_id=category_id,
                mime_type=mime_type,
                total_bytes=total_bytes,
            )
            if on_session_uri:
                on_session_uri(upload_uri)

        with video_path.open("rb") as fh:
            fh.seek(offset)
            while offset < total_bytes:
                chunk = fh.read(chunk_size)
                if not chunk:
                    break
                end_byte = offset + len(chunk) - 1
                try:
                    resp = client.put(
                        upload_uri,
                        headers={
                            "Content-Type": mime_type,
                            "Content-Length": str(len(chunk)),
                            "Content-Range": f"bytes {offset}-{end_byte}/{total_bytes}",
                        },
                        content=chunk,
                    )
                except httpx.RequestError as exc:
                    raise YouTubeTransientError(
                        f"Network error during video chunk upload at byte {offset}: {exc}"
                    ) from exc

                if resp.status_code in {200, 201}:
                    data = resp.json()
                    yt_id = data["id"]
                    return YouTubeUploadResult(
                        video_id=yt_id,
                        video_url=f"https://www.youtube.com/watch?v={yt_id}",
                        is_demo=False,
                    )

                if resp.status_code == 308:
                    range_header = resp.headers.get("range") or resp.headers.get("Range")
                    if range_header:
                        match = re.match(r"bytes=0-(\d+)", range_header)
                        if match:
                            offset = int(match.group(1)) + 1
                            fh.seek(offset)
                            continue
                    offset = end_byte + 1
                    continue

                _raise_for_youtube_http(resp, context="chunk upload")

    raise YouTubeTransientError("Upload loop exited before YouTube returned a video ID.")


def upload_thumbnail(access_token: str, youtube_video_id: str, image_bytes: bytes, mime_type: str) -> str | None:
    """Attempt to set custom thumbnail; returns warning string if rejected (non-fatal)."""
    try:
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(
                YOUTUBE_THUMBNAIL_URL,
                params={"videoId": youtube_video_id, "uploadType": "media"},
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": mime_type,
                },
                content=image_bytes,
            )
        if resp.status_code in {200, 201}:
            return None
        return f"Video uploaded, but thumbnail could not be set: {_extract_google_error(resp)}"
    except httpx.RequestError as exc:
        return f"Video uploaded, but thumbnail upload encountered a network error: {exc}"
