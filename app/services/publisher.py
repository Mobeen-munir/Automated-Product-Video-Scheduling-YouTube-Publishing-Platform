"""Persistent job scheduling, idempotent locking, retries, and background publishing."""

import logging
import socket
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import ProductImage, PublishAttempt, PublishJob, Video, YouTubeChannel
from app.services.storage import get_storage_backend, read_storage_bytes
from app.services.youtube import (
    YouTubeAuthRevokedError,
    YouTubeError,
    YouTubeTransientError,
    YouTubeUploadResult,
    ensure_valid_access_token,
    upload_thumbnail,
    upload_video_resumable,
)

logger = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def default_worker_id() -> str:
    return f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"


def schedule_video_publish(
    db: Session,
    video: Video,
    channel: YouTubeChannel,
    scheduled_for: datetime,
) -> PublishJob:
    """Create or reschedule a persistent publish job for a video."""
    settings = get_settings()
    scheduled_utc = _ensure_utc(scheduled_for)
    assert scheduled_utc is not None

    if video.status == "published":
        raise ValueError("Video is already published to YouTube.")
    if video.status == "publishing":
        raise ValueError("Video is currently publishing and cannot be modified.")

    # Cancel any prior pending jobs for this video before creating the new schedule
    existing_pending = db.scalars(
        select(PublishJob).where(
            PublishJob.video_id == video.id,
            PublishJob.status == "pending",
        )
    ).all()
    now = utcnow()
    for job in existing_pending:
        job.status = "cancelled"
        job.cancelled_at = now

    job = PublishJob(
        video_id=video.id,
        user_id=video.user_id,
        youtube_channel_id=channel.id,
        status="pending",
        idempotency_key=f"pub-{video.id}-{uuid.uuid4().hex}",
        scheduled_for=scheduled_utc,
        next_retry_at=None,
        attempts=0,
        max_attempts=settings.job_max_attempts,
    )
    db.add(job)

    video.youtube_channel_id = channel.id
    video.scheduled_for = scheduled_utc
    video.status = "scheduled"
    video.last_error = None
    db.commit()
    db.refresh(job)
    return job


def cancel_video_schedule(db: Session, video: Video) -> None:
    """Cancel pending publish jobs and return video to draft status."""
    if video.status == "publishing":
        raise ValueError("Cannot cancel a job that is actively uploading.")
    if video.status == "published":
        raise ValueError("Video is already published.")

    now = utcnow()
    pending_jobs = db.scalars(
        select(PublishJob).where(
            PublishJob.video_id == video.id,
            PublishJob.status == "pending",
        )
    ).all()
    for job in pending_jobs:
        job.status = "cancelled"
        job.cancelled_at = now

    video.status = "draft"
    video.scheduled_for = None
    db.commit()


def recover_stale_locks(db: Session) -> int:
    """Recover jobs stuck in 'running' state after a worker crash."""
    settings = get_settings()
    cutoff = utcnow() - timedelta(seconds=settings.worker_lock_timeout_seconds)
    stale_jobs = db.scalars(
        select(PublishJob).where(
            PublishJob.status == "running",
            PublishJob.locked_at.is_not(None),
            PublishJob.locked_at < cutoff,
        )
    ).all()

    recovered = 0
    for job in stale_jobs:
        video = db.get(Video, job.video_id)
        if job.youtube_video_id or (video and video.youtube_video_id):
            # Upload already succeeded before crash; finalize cleanly instead of re-uploading!
            yt_id = job.youtube_video_id or (video.youtube_video_id if video else None)
            yt_url = job.youtube_video_url or (
                f"https://www.youtube.com/watch?v={yt_id}" if yt_id else None
            )
            job.status = "completed"
            job.completed_at = utcnow()
            job.locked_at = None
            job.locked_by = None
            if video:
                video.status = "published"
                video.youtube_video_id = yt_id
                video.youtube_video_url = yt_url
                video.published_at = video.published_at or utcnow()
        elif job.attempts < job.max_attempts:
            job.status = "pending"
            job.next_retry_at = utcnow() + timedelta(seconds=10)
            job.locked_at = None
            job.locked_by = None
            job.last_error = "Recovered from stale worker lock after process interruption."
            if video and video.status == "publishing":
                video.status = "scheduled"
        else:
            job.status = "failed"
            job.locked_at = None
            job.locked_by = None
            job.last_error = "Worker timed out after maximum retry attempts."
            if video:
                video.status = "failed"
                video.last_error = job.last_error
        recovered += 1

    if recovered:
        db.commit()
    return recovered


def claim_next_due_job(db: Session, worker_id: str) -> PublishJob | None:
    """Atomically claim one due pending job using an optimistic status update."""
    now = utcnow()
    candidates = db.scalars(
        select(PublishJob)
        .where(
            PublishJob.status == "pending",
            PublishJob.scheduled_for <= now,
            or_(PublishJob.next_retry_at.is_(None), PublishJob.next_retry_at <= now),
        )
        .order_by(PublishJob.scheduled_for.asc(), PublishJob.created_at.asc())
        .limit(5)
    ).all()

    for candidate in candidates:
        res = db.execute(
            update(PublishJob)
            .where(
                and_(
                    PublishJob.id == candidate.id,
                    PublishJob.status == "pending",
                )
            )
            .values(
                status="running",
                locked_at=now,
                locked_by=worker_id,
                attempts=candidate.attempts + 1,
                updated_at=now,
            )
        )
        if res.rowcount == 1:
            db.commit()
            db.expire_all()
            return db.get(PublishJob, candidate.id)

    db.rollback()
    return None


def _compute_backoff_seconds(attempt_number: int) -> int:
    # 15s, 60s, 240s...
    return min(900, 15 * (4 ** max(0, attempt_number - 1)))


def process_job(db: Session, job: PublishJob, worker_id: str) -> None:
    """Execute a claimed publish job with idempotency and detailed attempt logging."""
    video = db.get(Video, job.video_id)
    if not video:
        job.status = "failed"
        job.last_error = "Associated video record no longer exists."
        job.locked_at = None
        job.locked_by = None
        db.commit()
        return

    attempt = PublishAttempt(
        job_id=job.id,
        attempt_number=job.attempts,
        status="started",
        worker_id=worker_id,
        started_at=utcnow(),
    )
    db.add(attempt)
    video.status = "publishing"
    db.commit()

    try:
        # Idempotency guard: never re-upload if a prior attempt already produced a YouTube video ID
        if job.youtube_video_id or video.youtube_video_id:
            yt_id = job.youtube_video_id or video.youtube_video_id
            yt_url = job.youtube_video_url or video.youtube_video_url
            _mark_job_succeeded(db, job, video, attempt, yt_id, yt_url, video.is_demo_publish)
            return

        channel_id = job.youtube_channel_id or video.youtube_channel_id
        channel = db.get(YouTubeChannel, channel_id) if channel_id else None
        if not channel or channel.user_id != video.user_id:
            raise YouTubeError("Connected YouTube channel not found for this video.", code="missing_channel")

        storage = get_storage_backend(video.storage_backend)
        if not storage.exists(video.storage_key):
            raise YouTubeError("Video file is missing from storage.", code="missing_video_file")

        if channel.is_demo:
            settings = get_settings()
            if not settings.demo_mode:
                raise YouTubeError(
                    "Demo YouTube channels are disabled when DEMO_MODE=false.",
                    code="demo_disabled",
                )
            demo_yt_id = f"demo-yt-{video.id.replace('-', '')[:11]}"
            demo_url = f"/videos/{video.id}#demo-published"
            _mark_job_succeeded(db, job, video, attempt, demo_yt_id, demo_url, is_demo=True)
            return

        result = _execute_real_youtube_upload(db, job, video, channel)
        _mark_job_succeeded(
            db,
            job,
            video,
            attempt,
            result.video_id,
            result.video_url,
            is_demo=False,
            warning=result.warning,
        )

    except YouTubeTransientError as exc:
        _handle_job_error(db, job, video, attempt, code=exc.code, message=str(exc), retryable=True)
    except YouTubeError as exc:
        _handle_job_error(db, job, video, attempt, code=exc.code, message=str(exc), retryable=exc.retryable)
    except Exception as exc:
        logger.exception("Unexpected error publishing video %s", video.id)
        _handle_job_error(
            db,
            job,
            video,
            attempt,
            code="unexpected_error",
            message=f"Unexpected publishing failure: {exc}",
            retryable=True,
        )


def _execute_real_youtube_upload(
    db: Session,
    job: PublishJob,
    video: Video,
    channel: YouTubeChannel,
) -> YouTubeUploadResult:
    storage = get_storage_backend(video.storage_backend)
    local_path, should_delete = storage.open_for_upload(video.storage_key)

    def _save_session_uri(uri: str) -> None:
        job.resumable_session_uri = uri
        db.commit()

    try:
        access_token = ensure_valid_access_token(db, channel)
        try:
            result = upload_video_resumable(
                access_token=access_token,
                video_path=local_path,
                mime_type=video.mime_type,
                title=video.yt_title,
                description=video.yt_description,
                raw_tags=video.yt_tags,
                visibility=video.yt_visibility,
                category_id=video.yt_category_id,
                existing_session_uri=job.resumable_session_uri,
                on_session_uri=_save_session_uri,
            )
        except YouTubeAuthRevokedError:
            # Force refresh once on 401 in case token was invalidated early
            access_token = ensure_valid_access_token(db, channel, force_refresh=True)
            result = upload_video_resumable(
                access_token=access_token,
                video_path=local_path,
                mime_type=video.mime_type,
                title=video.yt_title,
                description=video.yt_description,
                raw_tags=video.yt_tags,
                visibility=video.yt_visibility,
                category_id=video.yt_category_id,
                existing_session_uri=job.resumable_session_uri,
                on_session_uri=_save_session_uri,
            )

        # Persist YouTube ID immediately so any subsequent step cannot trigger duplicate upload
        job.youtube_video_id = result.video_id
        job.youtube_video_url = result.video_url
        video.youtube_video_id = result.video_id
        video.youtube_video_url = result.video_url
        db.commit()

        # Optional custom thumbnail upload
        if video.thumbnail_image_id:
            thumb_img = db.get(ProductImage, video.thumbnail_image_id)
            if thumb_img and thumb_img.user_id == video.user_id:
                try:
                    img_bytes = read_storage_bytes(thumb_img.storage_key, thumb_img.storage_backend)
                    result.warning = upload_thumbnail(
                        access_token=access_token,
                        youtube_video_id=result.video_id,
                        image_bytes=img_bytes,
                        mime_type=thumb_img.mime_type,
                    )
                except Exception as exc:
                    result.warning = f"Video uploaded, but thumbnail could not be uploaded: {exc}"

        return result
    finally:
        if should_delete and local_path.exists():
            local_path.unlink(missing_ok=True)


def _mark_job_succeeded(
    db: Session,
    job: PublishJob,
    video: Video,
    attempt: PublishAttempt,
    youtube_video_id: str | None,
    youtube_video_url: str | None,
    is_demo: bool,
    warning: str | None = None,
) -> None:
    now = utcnow()
    attempt.status = "succeeded"
    attempt.finished_at = now
    attempt.youtube_video_id = youtube_video_id
    attempt.error_message = warning

    job.status = "completed"
    job.youtube_video_id = youtube_video_id
    job.youtube_video_url = youtube_video_url
    job.completed_at = now
    job.locked_at = None
    job.locked_by = None
    job.last_error = warning

    video.status = "published"
    video.youtube_video_id = youtube_video_id
    video.youtube_video_url = youtube_video_url
    video.is_demo_publish = is_demo
    video.published_at = video.published_at or now
    video.last_error = warning
    db.commit()


def _handle_job_error(
    db: Session,
    job: PublishJob,
    video: Video,
    attempt: PublishAttempt,
    code: str,
    message: str,
    retryable: bool,
) -> None:
    now = utcnow()
    attempt.status = "failed"
    attempt.finished_at = now
    attempt.error_code = code
    attempt.error_message = message

    job.locked_at = None
    job.locked_by = None
    job.last_error = message

    if retryable and job.attempts < job.max_attempts:
        delay = _compute_backoff_seconds(job.attempts)
        job.status = "pending"
        job.next_retry_at = now + timedelta(seconds=delay)
        video.status = "scheduled"
        video.last_error = f"Attempt {job.attempts} failed ({message}). Retrying in {delay}s."
    else:
        job.status = "failed"
        job.next_retry_at = None
        video.status = "failed"
        video.last_error = message

    db.commit()


def run_worker_tick(db: Session, worker_id: str) -> int:
    """Recover stale locks and process all currently due jobs. Returns count processed."""
    recover_stale_locks(db)
    processed = 0
    while True:
        job = claim_next_due_job(db, worker_id)
        if not job:
            break
        process_job(db, job, worker_id)
        processed += 1
    return processed
