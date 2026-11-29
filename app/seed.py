"""Idempotent seed script creating a demo user, products, angle images, and sample videos."""

import io
import uuid
from datetime import datetime, timedelta, timezone

from PIL import Image, ImageDraw
from sqlalchemy import select

from app.database import Base, SessionLocal, engine
from app.models import (
    Product,
    ProductImage,
    PublishAttempt,
    PublishJob,
    User,
    Video,
    YouTubeChannel,
)
from app.security import encrypt_secret, hash_password
from app.services.storage import get_storage_backend


def _make_sample_png(title: str, angle: str, bg_rgb: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (640, 400), color=bg_rgb)
    draw = ImageDraw.Draw(img)
    draw.rectangle([24, 24, 616, 376], outline=(255, 255, 255), width=3)
    draw.text((48, 140), title, fill=(255, 255, 255))
    draw.text((48, 190), f"Product Angle: {angle}", fill=(220, 235, 255))
    draw.text((48, 240), "AutoVid Sample Asset", fill=(180, 200, 220))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _minimal_mp4_bytes() -> bytes:
    """Return a minimal valid MP4 container header + mdat payload for local exploration."""
    ftyp = (
        b"\x00\x00\x00\x18"
        b"ftypisom"
        b"\x00\x00\x02\x00"
        b"isomiso2mp41"
    )
    free = b"\x00\x00\x00\x08free"
    mdat = b"\x00\x00\x00\x18mdat" + (b"\x00" * 16)
    return ftyp + free + mdat


def seed_demo_data() -> None:
    Base.metadata.create_all(bind=engine)
    storage = get_storage_backend()

    with SessionLocal() as db:
        existing = db.scalar(select(User).where(User.email == "demo@example.com"))
        if existing:
            print("Demo data already exists (demo@example.com). Skipping seed.")
            return

        now = datetime.now(timezone.utc)
        user = User(
            email="demo@example.com",
            full_name="Demo Creator",
            password_hash=hash_password("DemoPass123!"),
        )
        db.add(user)
        db.flush()

        channel = YouTubeChannel(
            user_id=user.id,
            channel_id="demo-studio-001",
            channel_title="Demo Product Studio [DEMO]",
            channel_handle="@demoproductstudio",
            is_demo=True,
            requires_reconnect=False,
            encrypted_access_token=encrypt_secret("demo-access-token"),
            encrypted_refresh_token=encrypt_secret("demo-refresh-token"),
            token_expires_at=now + timedelta(days=365),
            scopes="demo.simulation",
        )
        db.add(channel)
        db.flush()

        p1 = Product(
            user_id=user.id,
            name="AeroPulse ANC Headphones",
            sku="AP-ANC-2026",
            category="Consumer Electronics",
            price="$189.00",
            product_url="https://example.com/products/aeropulse-anc",
            description="Wireless hybrid active noise-cancelling headphones with 45-hour battery life and spatial audio.",
        )
        p2 = Product(
            user_id=user.id,
            name="Lumina Smart Desk Lamp",
            sku="LM-DESK-09",
            category="Home Office",
            price="$79.00",
            product_url="https://example.com/products/lumina-lamp",
            description="Stepless color-temperature LED desk lamp with USB-C fast charging base.",
        )
        db.add_all([p1, p2])
        db.flush()

        angles = [
            ("Front", (30, 58, 138)),
            ("Side Profile", (15, 118, 110)),
            ("Top Detail", (88, 28, 135)),
        ]
        p1_images: list[ProductImage] = []
        for idx, (angle, color) in enumerate(angles):
            png_bytes = _make_sample_png(p1.name, angle, color)
            key = f"users/{user.id}/products/{p1.id}/images/{uuid.uuid4().hex}.png"
            storage.put_bytes(key, png_bytes, "image/png")
            img = ProductImage(
                product_id=p1.id,
                user_id=user.id,
                angle_label=angle,
                original_filename=f"aeropulse_{angle.lower().replace(' ', '_')}.png",
                storage_key=key,
                storage_backend=storage.backend_name,
                mime_type="image/png",
                file_size_bytes=len(png_bytes),
                sort_order=idx,
            )
            db.add(img)
            p1_images.append(img)

        p2_png = _make_sample_png(p2.name, "Studio Hero", (180, 83, 9))
        p2_key = f"users/{user.id}/products/{p2.id}/images/{uuid.uuid4().hex}.png"
        storage.put_bytes(p2_key, p2_png, "image/png")
        p2_img = ProductImage(
            product_id=p2.id,
            user_id=user.id,
            angle_label="Studio Hero",
            original_filename="lumina_hero.png",
            storage_key=p2_key,
            storage_backend=storage.backend_name,
            mime_type="image/png",
            file_size_bytes=len(p2_png),
            sort_order=0,
        )
        db.add(p2_img)
        db.flush()

        mp4_data = _minimal_mp4_bytes()

        def _store_sample_video(product_id: str, name: str) -> str:
            vkey = f"users/{user.id}/products/{product_id}/videos/{uuid.uuid4().hex}.mp4"
            storage.put_bytes(vkey, mp4_data, "video/mp4")
            return vkey

        # 1. Draft video
        v_draft = Video(
            user_id=user.id,
            product_id=p1.id,
            youtube_channel_id=channel.id,
            thumbnail_image_id=p1_images[0].id,
            original_filename="aeropulse_launch_cut.mp4",
            storage_key=_store_sample_video(p1.id, "aeropulse_launch_cut.mp4"),
            storage_backend=storage.backend_name,
            mime_type="video/mp4",
            file_size_bytes=len(mp4_data),
            yt_title="AeroPulse ANC Headphones - 360° Product Showcase",
            yt_description="Experience studio-grade noise cancellation with AeroPulse ANC.",
            yt_tags="headphones,anc,audio,product launch",
            yt_visibility="public",
            status="draft",
        )

        # 2. Scheduled video (2 hours from now)
        sched_time = now + timedelta(hours=2)
        v_sched = Video(
            user_id=user.id,
            product_id=p1.id,
            youtube_channel_id=channel.id,
            thumbnail_image_id=p1_images[1].id,
            original_filename="aeropulse_unboxing_short.mp4",
            storage_key=_store_sample_video(p1.id, "aeropulse_unboxing_short.mp4"),
            storage_backend=storage.backend_name,
            mime_type="video/mp4",
            file_size_bytes=len(mp4_data),
            yt_title="AeroPulse ANC Unboxing & Side Design Tour",
            yt_description="Quick tour of the anodized aluminum hinges and memory foam earcups.",
            yt_tags="unboxing,headphones,aeropulse",
            yt_visibility="unlisted",
            status="scheduled",
            scheduled_for=sched_time,
        )

        # 3. Published (Demo Simulated) video
        v_pub = Video(
            user_id=user.id,
            product_id=p2.id,
            youtube_channel_id=channel.id,
            thumbnail_image_id=p2_img.id,
            original_filename="lumina_lamp_promo.mp4",
            storage_key=_store_sample_video(p2.id, "lumina_lamp_promo.mp4"),
            storage_backend=storage.backend_name,
            mime_type="video/mp4",
            file_size_bytes=len(mp4_data),
            yt_title="Lumina Smart Desk Lamp - Workspace Lighting Upgrade",
            yt_description="Adaptive warm-to-cool LED task lighting for late-night creators.",
            yt_tags="desk setup,smart lamp,home office",
            yt_visibility="public",
            status="published",
            scheduled_for=now - timedelta(hours=4),
            published_at=now - timedelta(hours=4),
            youtube_video_id="demo-yt-lumina001",
            youtube_video_url="#demo-published",
            is_demo_publish=True,
        )

        # 4. Failed video (with attempt history)
        v_fail = Video(
            user_id=user.id,
            product_id=p2.id,
            youtube_channel_id=channel.id,
            original_filename="lumina_timelapse.mp4",
            storage_key=_store_sample_video(p2.id, "lumina_timelapse.mp4"),
            storage_backend=storage.backend_name,
            mime_type="video/mp4",
            file_size_bytes=len(mp4_data),
            yt_title="Lumina Lamp Color Temp Timelapse",
            yt_description="2700K to 6500K stepless dimming demo.",
            yt_tags="lighting,timelapse",
            yt_visibility="private",
            status="failed",
            scheduled_for=now - timedelta(hours=1),
            last_error="Sample error: YouTube daily quota exceeded (quotaExceeded).",
        )

        db.add_all([v_draft, v_sched, v_pub, v_fail])
        db.flush()

        v_pub.youtube_video_url = f"/videos/{v_pub.id}#demo-published"

        job_sched = PublishJob(
            video_id=v_sched.id,
            user_id=user.id,
            youtube_channel_id=channel.id,
            status="pending",
            idempotency_key=f"pub-{v_sched.id}-seed",
            scheduled_for=sched_time,
            attempts=0,
            max_attempts=4,
        )
        job_pub = PublishJob(
            video_id=v_pub.id,
            user_id=user.id,
            youtube_channel_id=channel.id,
            status="completed",
            idempotency_key=f"pub-{v_pub.id}-seed",
            scheduled_for=now - timedelta(hours=4),
            attempts=1,
            max_attempts=4,
            youtube_video_id="demo-yt-lumina001",
            youtube_video_url=v_pub.youtube_video_url,
            completed_at=now - timedelta(hours=4),
        )
        job_fail = PublishJob(
            video_id=v_fail.id,
            user_id=user.id,
            youtube_channel_id=channel.id,
            status="failed",
            idempotency_key=f"pub-{v_fail.id}-seed",
            scheduled_for=now - timedelta(hours=1),
            attempts=1,
            max_attempts=4,
            last_error="Sample error: YouTube daily quota exceeded (quotaExceeded).",
        )
        db.add_all([job_sched, job_pub, job_fail])
        db.flush()

        db.add(
            PublishAttempt(
                job_id=job_pub.id,
                attempt_number=1,
                status="succeeded",
                worker_id="seed-worker",
                started_at=now - timedelta(hours=4),
                finished_at=now - timedelta(hours=4),
                youtube_video_id="demo-yt-lumina001",
            )
        )
        db.add(
            PublishAttempt(
                job_id=job_fail.id,
                attempt_number=1,
                status="failed",
                worker_id="seed-worker",
                started_at=now - timedelta(hours=1),
                finished_at=now - timedelta(hours=1),
                error_code="quotaExceeded",
                error_message="Sample error: YouTube daily quota exceeded (quotaExceeded).",
            )
        )

        db.commit()
        print("Seeded demo account: demo@example.com / DemoPass123!")


if __name__ == "__main__":
    seed_demo_data()
