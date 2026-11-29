"""Tests for authentication, CSRF protection, session revocation, rate limiting, and authorization."""

from fastapi.testclient import TestClient

from tests.conftest import make_test_mp4_bytes, register_and_login


def test_protected_pages_require_login(client: TestClient):
    for path in ["/dashboard", "/products", "/channels"]:
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 302
        assert "/login" in resp.headers["location"]


def test_csrf_and_logout_invalidate_session(client: TestClient):
    headers = register_and_login(client, "alice@example.com")

    # Missing CSRF rejected on state-changing endpoint
    no_csrf = client.post("/api/products", json={"name": "Widget"})
    assert no_csrf.status_code == 403

    # Valid CSRF succeeds
    ok_resp = client.post("/api/products", json={"name": "Widget"}, headers=headers)
    assert ok_resp.status_code == 201

    # Logout revokes session server-side
    saved_cookie = client.cookies.get("autovid_session")
    assert saved_cookie
    logout_resp = client.post("/api/auth/logout", headers=headers)
    assert logout_resp.status_code == 200

    # Replaying old session cookie fails
    client.cookies.set("autovid_session", saved_cookie)
    me_resp = client.get("/api/auth/me")
    assert me_resp.status_code == 401


def test_cross_user_resource_isolation(app_env):
    from app.main import create_app

    app = create_app()
    with TestClient(app) as client_a, TestClient(app) as client_b:
        headers_a = register_and_login(client_a, "owner@example.com", full_name="Owner")
        headers_b = register_and_login(client_b, "other@example.com", full_name="Other")

        # User A creates product, demo channel, and video
        prod = client_a.post("/api/products", json={"name": "Private Product"}, headers=headers_a).json()
        ch = client_a.post(
            "/api/youtube/demo-connect",
            json={"channel_title": "Owner Channel", "channel_handle": "@owner"},
            headers=headers_a,
        ).json()
        vid = client_a.post(
            f"/api/products/{prod['id']}/videos",
            files={"file": ("promo.mp4", make_test_mp4_bytes(), "video/mp4")},
            data={"yt_title": "Owner Promo"},
            headers=headers_a,
        ).json()

        # User B cannot read or mutate User A's product, video, or channel
        assert client_b.get(f"/api/products/{prod['id']}").status_code == 404
        assert client_b.patch(f"/api/products/{prod['id']}", json={"name": "Hacked"}, headers=headers_b).status_code == 404
        assert client_b.delete(f"/api/products/{prod['id']}", headers=headers_b).status_code == 404

        assert client_b.get(f"/api/videos/{vid['id']}").status_code == 404
        assert client_b.patch(f"/api/videos/{vid['id']}", json={"yt_title": "Hacked"}, headers=headers_b).status_code == 404
        assert client_b.post(
            f"/api/videos/{vid['id']}/schedule",
            json={"youtube_channel_id": ch["id"], "scheduled_for": "2030-01-01T12:00:00Z"},
            headers=headers_b,
        ).status_code == 404
        assert client_b.post(f"/api/videos/{vid['id']}/cancel", headers=headers_b).status_code == 404
        assert client_b.delete(f"/api/videos/{vid['id']}", headers=headers_b).status_code == 404
        assert client_b.delete(f"/api/youtube/channels/{ch['id']}", headers=headers_b).status_code == 404


def test_rate_limiting_blocks_excess_login_attempts(app_env, monkeypatch):
    from app.config import get_settings
    from app.main import create_app
    from app.rate_limit import rate_limiter

    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    get_settings.cache_clear()
    rate_limiter.reset()

    app = create_app()
    with TestClient(app) as tc:
        for i in range(15):
            r = tc.post("/api/auth/login", json={"email": "nobody@example.com", "password": "bad"})
            assert r.status_code == 401
        r16 = tc.post("/api/auth/login", json={"email": "nobody@example.com", "password": "bad"})
        assert r16.status_code == 429
        assert "Retry-After" in r16.headers
