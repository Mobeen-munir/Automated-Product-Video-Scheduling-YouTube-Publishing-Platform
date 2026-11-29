"""Tests for YouTube OAuth token encryption, refresh handling, and resumable chunked upload."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.models import YouTubeChannel
from app.security import decrypt_secret, encrypt_secret
from app.services.youtube import (
    YouTubeAuthRevokedError,
    ensure_valid_access_token,
    upload_video_resumable,
)
from tests.conftest import make_test_mp4_bytes, register_and_login


def test_tokens_encrypted_at_rest_and_never_exposed_in_api(app_env, client: TestClient):
    secret_access = "ya29.super-secret-access-token"
    secret_refresh = "1//super-secret-refresh-token"

    ciphertext = encrypt_secret(secret_access)
    assert secret_access not in ciphertext
    assert decrypt_secret(ciphertext) == secret_access

    headers = register_and_login(client, "oauthuser@example.com")
    with app_env["SessionLocal"]() as db:
        from app.models import User

        user = db.query(User).filter(User.email == "oauthuser@example.com").first()
        ch = YouTubeChannel(
            user_id=user.id,
            channel_id="UC_REAL_123",
            channel_title="Real Channel",
            encrypted_access_token=encrypt_secret(secret_access),
            encrypted_refresh_token=encrypt_secret(secret_refresh),
            token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            scopes="https://www.googleapis.com/auth/youtube.upload",
        )
        db.add(ch)
        db.commit()

    resp = client.get("/api/youtube/channels")
    assert resp.status_code == 200
    body_text = resp.text
    assert secret_access not in body_text
    assert secret_refresh not in body_text
    assert "encrypted_access_token" not in body_text


def test_token_refresh_and_revocation(app_env, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id.apps.googleusercontent.com")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    from app.config import get_settings

    get_settings.cache_clear()

    with app_env["SessionLocal"]() as db:
        from app.models import User
        from app.security import hash_password

        u = User(email="ref@example.com", full_name="Ref", password_hash=hash_password("Pass12345!"))
        db.add(u)
        db.flush()
        ch = YouTubeChannel(
            user_id=u.id,
            channel_id="UC_REF_1",
            channel_title="Refreshable",
            encrypted_access_token=encrypt_secret("expired-token"),
            encrypted_refresh_token=encrypt_secret("valid-refresh"),
            token_expires_at=datetime.now(timezone.utc) - timedelta(minutes=10),
        )
        db.add(ch)
        db.commit()

        def mock_post(self, url, **kwargs):
            return httpx.Response(
                200,
                json={"access_token": "fresh-access-token", "expires_in": 3600},
            )

        monkeypatch.setattr(httpx.Client, "post", mock_post)
        token = ensure_valid_access_token(db, ch)
        assert token == "fresh-access-token"
        assert decrypt_secret(ch.encrypted_access_token) == "fresh-access-token"

        # Now simulate revoked refresh token (invalid_grant)
        def mock_revoked(self, url, **kwargs):
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Token expired/revoked"})

        monkeypatch.setattr(httpx.Client, "post", mock_revoked)
        with pytest.raises(YouTubeAuthRevokedError):
            ensure_valid_access_token(db, ch, force_refresh=True)
        assert ch.requires_reconnect is True


def test_resumable_upload_protocol(tmp_path: Path, monkeypatch):
    video_file = tmp_path / "sample.mp4"
    # 300 KiB payload with 256 KiB chunk size -> 2 chunk PUTs (308 then 200)
    monkeypatch.setenv("YOUTUBE_UPLOAD_CHUNK_SIZE_MB", "1")
    from app.config import get_settings

    get_settings.cache_clear()

    payload = make_test_mp4_bytes(extra_size=300 * 1024)
    video_file.write_bytes(payload)

    calls = []

    def mock_post(self, url, **kwargs):
        calls.append(("POST", url))
        return httpx.Response(
            200,
            headers={"Location": "https://upload.example.com/resumable/session123"},
        )

    put_count = {"n": 0}

    def mock_put(self, url, **kwargs):
        put_count["n"] += 1
        calls.append(("PUT", url, kwargs.get("headers", {}).get("Content-Range")))
        return httpx.Response(200, json={"id": "ytVid999"})

    monkeypatch.setattr(httpx.Client, "post", mock_post)
    monkeypatch.setattr(httpx.Client, "put", mock_put)

    recorded_uris = []
    res = upload_video_resumable(
        access_token="valid-token",
        video_path=video_file,
        mime_type="video/mp4",
        title="Resumable Test",
        description="Desc",
        raw_tags="a, b",
        visibility="unlisted",
        category_id="22",
        on_session_uri=recorded_uris.append,
    )

    assert res.video_id == "ytVid999"
    assert res.video_url == "https://www.youtube.com/watch?v=ytVid999"
    assert recorded_uris == ["https://upload.example.com/resumable/session123"]
    assert put_count["n"] == 1
