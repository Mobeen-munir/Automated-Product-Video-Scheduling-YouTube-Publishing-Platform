"""Video upload, metadata management, scheduling, cancellation, and status tracking routes."""

import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.dependencies import get_current_user
from app.models import Product, ProductImage, PublishJob, User, Video, YouTubeChannel
from app.rate_limit import rate_limit
from app.schemas import (
    PublishAttemptOut,
    PublishJobOut,
    ScheduleRequest,
    VideoOut,
    VideoUpdate,
)
from app.services.publisher import cancel_video_schedule, schedule_video_publish
from app.services.storage import get_storage_backend
from app.services.validation import validate_and_spool_video

router = APIRouter(prefix="/api", tags=["videos"])

VALID_VISIBILITIES = {"private", "unlisted", "public"}


def _job_to_out(job: PublishJob | None) -> PublishJobOut | None:
    if not job:
        return None
    return PublishJobOut(
        id=job.id,
        status=job.status,
        scheduled_for=job.scheduled_for,
        next_retry_at=job.next_retry_at,
        attempts=job.attempts,
        max_attempts=job.max_attempts,
        youtube_video_id=job.youtube_video_id,
        youtube_video_url=job.youtube_video_url,
        last_error=job.last_error,
        completed_at=job.completed_at,
        cancelled_at=job.cancelled_at,
        created_at=job.created_at,
        attempt_logs=[
            PublishAttemptOut(
                id=att.id,
                attempt_number=att.attempt_number,
                status=att.status,
                worker_id=att.worker_id,
                started_at=att.started_at,
                finished_at=att.finished_at,
                error_code=att.error_code,
                error_message=att.error_message,
                youtube_video_id=att.youtube_video_id,
            )
            for att in job.attempt_logs
        ],
    )


def _video_to_out(video: Video) -> VideoOut:
    storage = get_storage_backend(video.storage_backend)
    latest_job = video.publish_jobs[0] if video.publish_jobs else None
    return VideoOut(
        id=video.id,
        product_id=video.product_id,
        product_name=video.product.name if video.product else "Product",
        youtube_channel_id=video.youtube_channel_id,
        youtube_channel_title=video.youtube_channel.channel_title if video.youtube_channel else None,
        thumbnail_image_id=video.thumbnail_image_id,
        original_filename=video.original_filename,
        storage_backend=video.storage_backend,
        mime_type=video.mime_type,
        file_size_bytes=video.file_size_bytes,
        yt_title=video.yt_title,
        yt_description=video.yt_description,
        yt_tags=video.yt_tags,
        yt_visibility=video.yt_visibility,
        yt_category_id=video.yt_category_id,
        status=video.status,
        scheduled_for=video.scheduled_for,
        published_at=video.published_at,
        youtube_video_id=video.youtube_video_id,
        youtube_video_url=video.youtube_video_url,
        is_demo_publish=video.is_demo_publish,
        last_error=video.last_error,
        preview_url=storage.generate_signed_url(video.storage_key),
        created_at=video.created_at,
        updated_at=video.updated_at,
        latest_job=_job_to_out(latest_job),
    )


def _load_owned_video(db: Session, video_id: str, user_id: str) -> Video:
    video = db.scalar(
        select(Video)
        .options(
            selectinload(Video.product),
            selectinload(Video.youtube_channel),
            selectinload(Video.publish_jobs).selectinload(PublishJob.attempt_logs),
        )
        .where(Video.id == video_id, Video.user_id == user_id)
        .execution_options(populate_existing=True)
    )
    if not video:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video not found.")
    return video


def _validate_owned_channel(db: Session, channel_id: str, user_id: str) -> YouTubeChannel:
    channel = db.scalar(
        select(YouTubeChannel).where(
            YouTubeChannel.id == channel_id,
            YouTubeChannel.user_id == user_id,
        )
    )
    if not channel:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Selected YouTube channel was not found.",
        )
    if channel.requires_reconnect:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Selected YouTube channel requires OAuth reconnection before scheduling.",
        )
    return channel


def _validate_owned_thumbnail(
    db: Session, thumbnail_image_id: str, product_id: str, user_id: str
) -> ProductImage:
    img = db.scalar(
        select(ProductImage).where(
            ProductImage.id == thumbnail_image_id,
            ProductImage.product_id == product_id,
            ProductImage.user_id == user_id,
        )
    )
    if not img:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Selected thumbnail image was not found for this product.",
        )
    return img


@router.get("/videos", response_model=list[VideoOut])
def list_videos(
    status_filter: str | None = Query(default=None, alias="status"),
    product_id: str | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    stmt = (
        select(Video)
        .options(
            selectinload(Video.product),
            selectinload(Video.youtube_channel),
            selectinload(Video.publish_jobs).selectinload(PublishJob.attempt_logs),
        )
        .where(Video.user_id == current_user.id)
    )
    if status_filter and status_filter != "all":
        stmt = stmt.where(Video.status == status_filter)
    if product_id:
        stmt = stmt.where(Video.product_id == product_id)

    videos = db.scalars(stmt.order_by(Video.created_at.desc())).all()
    return [_video_to_out(v) for v in videos]


@router.post(
    "/products/{product_id}/videos",
    response_model=VideoOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit("upload_video", limit=20, window_seconds=600))],
)
async def upload_video_for_product(
    product_id: str,
    file: UploadFile = File(...),
    yt_title: str = Form(...),
    yt_description: str = Form(default=""),
    yt_tags: str = Form(default=""),
    yt_visibility: str = Form(default="private"),
    yt_category_id: str = Form(default="22"),
    youtube_channel_id: str | None = Form(default=None),
    thumbnail_image_id: str | None = Form(default=None),
    scheduled_for: str | None = Form(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    product = db.scalar(
        select(Product).where(Product.id == product_id, Product.user_id == current_user.id)
    )
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found.")

    clean_title = yt_title.strip()
    if not clean_title or len(clean_title) > 100:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="YouTube title must be between 1 and 100 characters.",
        )
    if yt_visibility not in VALID_VISIBILITIES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Visibility must be private, unlisted, or public.",
        )

    channel: YouTubeChannel | None = None
    if youtube_channel_id and youtube_channel_id.strip():
        channel = _validate_owned_channel(db, youtube_channel_id.strip(), current_user.id)

    thumb_id: str | None = None
    if thumbnail_image_id and thumbnail_image_id.strip():
        _validate_owned_thumbnail(db, thumbnail_image_id.strip(), product.id, current_user.id)
        thumb_id = thumbnail_image_id.strip()

    parsed_schedule: datetime | None = None
    if scheduled_for and scheduled_for.strip():
        try:
            parsed_schedule = datetime.fromisoformat(scheduled_for.strip().replace("Z", "+00:00"))
            if parsed_schedule.tzinfo is None:
                parsed_schedule = parsed_schedule.replace(tzinfo=timezone.utc)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid scheduled_for ISO datetime.",
            ) from exc
        if not channel:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Select a YouTube channel when scheduling a video.",
            )

    validated = await validate_and_spool_video(file)
    storage = get_storage_backend()
    ext = Path(validated.original_filename).suffix.lower() or ".mp4"
    storage_key = f"users/{current_user.id}/products/{product.id}/videos/{uuid.uuid4().hex}{ext}"

    try:
        storage.put_file(storage_key, validated.temp_path, validated.mime_type)
    finally:
        validated.temp_path.unlink(missing_ok=True)

    video = Video(
        user_id=current_user.id,
        product_id=product.id,
        youtube_channel_id=channel.id if channel else None,
        thumbnail_image_id=thumb_id,
        original_filename=validated.original_filename,
        storage_key=storage_key,
        storage_backend=storage.backend_name,
        mime_type=validated.mime_type,
        file_size_bytes=validated.size_bytes,
        yt_title=clean_title,
        yt_description=yt_description.strip()[:5000],
        yt_tags=yt_tags.strip()[:500],
        yt_visibility=yt_visibility,
        yt_category_id=(yt_category_id.strip() or "22")[:20],
        status="draft",
    )
    db.add(video)
    db.commit()
    db.refresh(video)

    if parsed_schedule and channel:
        schedule_video_publish(db, video, channel, parsed_schedule)

    return _video_to_out(_load_owned_video(db, video.id, current_user.id))


@router.get("/videos/{video_id}", response_model=VideoOut)
def get_video(
    video_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return _video_to_out(_load_owned_video(db, video_id, current_user.id))


@router.patch("/videos/{video_id}", response_model=VideoOut)
def update_video_metadata(
    video_id: str,
    payload: VideoUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    video = _load_owned_video(db, video_id, current_user.id)
    if video.status in {"publishing", "published"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot edit metadata while video status is '{video.status}'.",
        )

    data = payload.model_dump(exclude_unset=True)
    if "youtube_channel_id" in data:
        cid = data["youtube_channel_id"]
        if cid:
            _validate_owned_channel(db, cid, current_user.id)
        else:
            data["youtube_channel_id"] = None

    if "thumbnail_image_id" in data:
        tid = data["thumbnail_image_id"]
        if tid:
            _validate_owned_thumbnail(db, tid, video.product_id, current_user.id)
        else:
            data["thumbnail_image_id"] = None

    for key, val in data.items():
        if isinstance(val, str):
            val = val.strip()
        setattr(video, key, val)

    db.commit()
    return _video_to_out(_load_owned_video(db, video.id, current_user.id))


@router.post("/videos/{video_id}/schedule", response_model=VideoOut)
def schedule_video(
    video_id: str,
    payload: ScheduleRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    video = _load_owned_video(db, video_id, current_user.id)
    channel = _validate_owned_channel(db, payload.youtube_channel_id, current_user.id)

    if payload.yt_title is not None:
        video.yt_title = payload.yt_title.strip()
    if payload.yt_description is not None:
        video.yt_description = payload.yt_description.strip()
    if payload.yt_tags is not None:
        video.yt_tags = payload.yt_tags.strip()
    if payload.yt_visibility is not None:
        video.yt_visibility = payload.yt_visibility
    if payload.thumbnail_image_id is not None:
        if payload.thumbnail_image_id:
            _validate_owned_thumbnail(db, payload.thumbnail_image_id, video.product_id, current_user.id)
            video.thumbnail_image_id = payload.thumbnail_image_id
        else:
            video.thumbnail_image_id = None

    sched_dt = payload.scheduled_for
    if sched_dt.tzinfo is None:
        sched_dt = sched_dt.replace(tzinfo=timezone.utc)

    try:
        schedule_video_publish(db, video, channel, sched_dt)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return _video_to_out(_load_owned_video(db, video.id, current_user.id))


@router.post("/videos/{video_id}/cancel", response_model=VideoOut)
def cancel_video(
    video_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    video = _load_owned_video(db, video_id, current_user.id)
    try:
        cancel_video_schedule(db, video)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return _video_to_out(_load_owned_video(db, video.id, current_user.id))


@router.post("/videos/{video_id}/retry", response_model=VideoOut)
def retry_failed_video(
    video_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    video = _load_owned_video(db, video_id, current_user.id)
    if video.status != "failed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only failed videos can be retried.",
        )
    if not video.youtube_channel_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Select a YouTube channel before retrying.",
        )
    channel = _validate_owned_channel(db, video.youtube_channel_id, current_user.id)
    schedule_video_publish(db, video, channel, datetime.now(timezone.utc))
    return _video_to_out(_load_owned_video(db, video.id, current_user.id))


@router.delete("/videos/{video_id}")
def delete_video(
    video_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    video = _load_owned_video(db, video_id, current_user.id)
    if video.status == "publishing":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot delete a video while it is actively uploading to YouTube.",
        )
    try:
        get_storage_backend(video.storage_backend).delete(video.storage_key)
    except Exception:
        pass
    db.delete(video)
    db.commit()
    return {"ok": True}
