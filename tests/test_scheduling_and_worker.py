"""Tests for scheduling, cancellation, worker job claiming, retries, and idempotency."""

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.models import PublishJob, Video, YouTubeChannel
from app.services.publisher import (
    claim_next_due_job,
    process_job,
    recover_stale_locks,
    run_worker_tick,
)
from app.services.youtube import (
    YouTubeAuthRevokedError,
    YouTubeQuotaError,
    YouTubeTransientError,
    YouTubeUploadResult,
)
from tests.conftest import make_test_mp4_bytes, register_and_login


def _setup_video_and_channel(client: TestClient, email: str = "sched@example.com"):
    headers = register_and_login(client, email)
    prod = client.post("/api/products", json={"name": "Studio Mic"}, headers=headers).json()
    ch = client.post(
        "/api/youtube/demo-connect",
        json={"channel_title": "Creator Channel", "channel_handle": "@creator"},
        headers=headers,
    ).json()
    vid = client.post(
        f"/api/products/{prod['id']}/videos",
        files={"file": ("mic.mp4", make_test_mp4_bytes(), "video/mp4")},
        data={"yt_title": "Studio Mic Review", "yt_visibility": "public"},
        headers=headers,
    ).json()
    return headers, prod, ch, vid


def test_schedule_reschedule_cancel_and_demo_worker_publish(app_env, client: TestClient):
    headers, _prod, ch, vid = _setup_video_and_channel(client)

    future_1 = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
    s1 = client.post(
        f"/api/videos/{vid['id']}/schedule",
        json={"youtube_channel_id": ch["id"], "scheduled_for": future_1},
        headers=headers,
    )
    assert s1.status_code == 200
    assert s1.json()["status"] == "scheduled"
    first_job_id = s1.json()["latest_job"]["id"]

    # Reschedule cancels old pending job and creates a new pending job
    future_2 = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()
    s2 = client.post(
        f"/api/videos/{vid['id']}/schedule",
        json={"youtube_channel_id": ch["id"], "scheduled_for": future_2},
        headers=headers,
    )
    assert s2.status_code == 200
    second_job_id = s2.json()["latest_job"]["id"]
    assert second_job_id != first_job_id

    with app_env["SessionLocal"]() as db:
        assert db.get(PublishJob, first_job_id).status == "cancelled"
        assert db.get(PublishJob, second_job_id).status == "pending"

    # Cancel returns video to draft
    c_resp = client.post(f"/api/videos/{vid['id']}/cancel", headers=headers)
    assert c_resp.status_code == 200
    assert c_resp.json()["status"] == "draft"
    assert c_resp.json()["latest_job"]["status"] == "cancelled"

    # Schedule due now and run worker tick
    due_now = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    s3 = client.post(
        f"/api/videos/{vid['id']}/schedule",
        json={"youtube_channel_id": ch["id"], "scheduled_for": due_now},
        headers=headers,
    )
    assert s3.status_code == 200

    with app_env["SessionLocal"]() as db:
        processed = run_worker_tick(db, "test-worker-1")
        assert processed == 1
        # Second tick must process 0 jobs (idempotent)
        assert run_worker_tick(db, "test-worker-2") == 0

    after = client.get(f"/api/videos/{vid['id']}").json()
    assert after["status"] == "published"
    assert after["is_demo_publish"] is True
    assert after["youtube_video_id"].startswith("demo-yt-")
    assert len(after["latest_job"]["attempt_logs"]) == 1
    assert after["latest_job"]["attempt_logs"][0]["status"] == "succeeded"


def test_transient_retry_then_success_and_no_duplicate_upload(app_env, client: TestClient, monkeypatch):
    headers, _prod, ch, vid = _setup_video_and_channel(client, "retry@example.com")

    # Convert demo channel to a real channel record for mocking real YouTube upload path
    with app_env["SessionLocal"]() as db:
        channel = db.get(YouTubeChannel, ch["id"])
        channel.is_demo = False
        channel.token_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
        db.commit()

    due_now = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    client.post(
        f"/api/videos/{vid['id']}/schedule",
        json={"youtube_channel_id": ch["id"], "scheduled_for": due_now},
        headers=headers,
    )

    upload_calls = {"count": 0}

    def fake_upload(**kwargs):
        upload_calls["count"] += 1
        if upload_calls["count"] == 1:
            raise YouTubeTransientError("Simulated 503 outage")
        return YouTubeUploadResult(
            video_id="ytReal12345",
            video_url="https://www.youtube.com/watch?v=ytReal12345",
            is_demo=False,
        )

    monkeypatch.setattr("app.services.publisher.upload_video_resumable", fake_upload)

    # First attempt fails transiently and reschedules with backoff
    with app_env["SessionLocal"]() as db:
        assert run_worker_tick(db, "worker-a") == 1
        job = db.query(PublishJob).filter(PublishJob.video_id == vid["id"]).order_by(PublishJob.created_at.desc()).first()
        assert job.status == "pending"
        assert job.attempts == 1
        assert job.next_retry_at is not None
        assert db.get(Video, vid["id"]).status == "scheduled"
        # Make retry due immediately for test
        job.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()

    # Second attempt succeeds
    with app_env["SessionLocal"]() as db:
        assert run_worker_tick(db, "worker-b") == 1
        assert upload_calls["count"] == 2

    final_vid = client.get(f"/api/videos/{vid['id']}").json()
    assert final_vid["status"] == "published"
    assert final_vid["youtube_video_id"] == "ytReal12345"
    assert final_vid["youtube_video_url"] == "https://www.youtube.com/watch?v=ytReal12345"
    assert len(final_vid["latest_job"]["attempt_logs"]) == 2

    # Idempotency guard: if a job somehow has youtube_video_id set and is re-processed,
    # it must NOT invoke upload_video_resumable again.
    with app_env["SessionLocal"]() as db:
        job = db.query(PublishJob).filter(PublishJob.video_id == vid["id"]).first()
        job.status = "running"
        job.locked_at = datetime.now(timezone.utc) - timedelta(hours=2)
        db.commit()
        recovered = recover_stale_locks(db)
        assert recovered == 1
        assert upload_calls["count"] == 2  # unchanged!


def test_revoked_token_and_quota_errors_fail_without_retry(app_env, client: TestClient, monkeypatch):
    headers, _prod, ch, vid = _setup_video_and_channel(client, "err@example.com")

    with app_env["SessionLocal"]() as db:
        channel = db.get(YouTubeChannel, ch["id"])
        channel.is_demo = False
        channel.token_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
        db.commit()

    due_now = (datetime.now(timezone.utc) - timedelta(seconds=2)).isoformat()
    client.post(
        f"/api/videos/{vid['id']}/schedule",
        json={"youtube_channel_id": ch["id"], "scheduled_for": due_now},
        headers=headers,
    )

    def raise_quota(**kwargs):
        raise YouTubeQuotaError("Quota exceeded for today", code="quotaExceeded")

    monkeypatch.setattr("app.services.publisher.upload_video_resumable", raise_quota)

    with app_env["SessionLocal"]() as db:
        assert run_worker_tick(db, "worker-q") == 1

    v_after = client.get(f"/api/videos/{vid['id']}").json()
    assert v_after["status"] == "failed"
    assert "Quota exceeded" in v_after["last_error"]
    assert v_after["latest_job"]["status"] == "failed"
    assert v_after["latest_job"]["attempts"] == 1
    assert v_after["latest_job"]["attempt_logs"][0]["error_code"] == "quotaExceeded"

    # Also test auth revocation when token refresh fails
    def raise_revoked(db, channel, force_refresh=False):
        channel.requires_reconnect = True
        channel.last_error = "invalid_grant"
        db.commit()
        raise YouTubeAuthRevokedError("Token revoked")

    monkeypatch.setattr("app.services.publisher.ensure_valid_access_token", raise_revoked)

    # Reset channel reconnect flag to trigger retry endpoint
    with app_env["SessionLocal"]() as db:
        channel = db.get(YouTubeChannel, ch["id"])
        channel.requires_reconnect = False
        db.commit()

    r_retry = client.post(f"/api/videos/{vid['id']}/retry", headers=headers)
    assert r_retry.status_code == 200

    with app_env["SessionLocal"]() as db:
        run_worker_tick(db, "worker-auth")
        channel = db.get(YouTubeChannel, ch["id"])
        assert channel.requires_reconnect is True
