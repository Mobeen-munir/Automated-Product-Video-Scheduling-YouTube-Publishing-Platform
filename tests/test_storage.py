"""Tests for private local storage signed URLs, HTTP Range streaming, and R2 config detection."""

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.security import sign_local_storage_url
from app.services.storage import get_storage_backend
from tests.conftest import make_test_mp4_bytes


def test_local_signed_url_range_and_tamper_protection(app_env, client: TestClient):
    storage = get_storage_backend("local")
    data = make_test_mp4_bytes(extra_size=200)
    key = "users/u1/products/p1/videos/test.mp4"
    storage.put_bytes(key, data, "video/mp4")

    signed_url = storage.generate_signed_url(key, expires_seconds=300)

    # Full fetch succeeds
    full_resp = client.get(signed_url)
    assert full_resp.status_code == 200
    assert full_resp.content == data

    # Partial byte range request succeeds for <video> seeking
    range_resp = client.get(signed_url, headers={"Range": "bytes=0-15"})
    assert range_resp.status_code == 206
    assert range_resp.headers["Content-Range"].startswith("bytes 0-15/")
    assert range_resp.content == data[:16]

    # Tampered signature rejected
    tampered = signed_url[:-4] + "0000"
    assert client.get(tampered).status_code == 403

    # Expired signature rejected
    past_exp = int((datetime.now(timezone.utc) - timedelta(seconds=10)).timestamp())
    past_sig = sign_local_storage_url(key, past_exp)
    expired_resp = client.get(f"/api/storage/signed?key={key}&expires={past_exp}&sig={past_sig}")
    assert expired_resp.status_code == 403

    # Path traversal rejected
    future_exp = int((datetime.now(timezone.utc) + timedelta(seconds=60)).timestamp())
    trav_key = "../../etc/passwd"
    trav_sig = sign_local_storage_url(trav_key, future_exp)
    assert client.get(f"/api/storage/signed?key={trav_key}&expires={future_exp}&sig={trav_sig}").status_code == 403
