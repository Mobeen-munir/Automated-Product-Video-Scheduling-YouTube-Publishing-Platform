"""Server-side validation for uploaded videos and product images."""

import io
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from fastapi import HTTPException, UploadFile, status
from PIL import Image, UnidentifiedImageError

from app.config import get_settings

ALLOWED_VIDEO_EXTENSIONS = {".mp4", ".mov", ".webm", ".mkv", ".avi"}
ALLOWED_VIDEO_MIMES = {
    "video/mp4",
    "video/quicktime",
    "video/webm",
    "video/x-matroska",
    "video/x-msvideo",
    "video/avi",
    "application/octet-stream",  # Verified via magic bytes below
}

ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_IMAGE_MIMES = {
    "image/jpeg",
    "image/png",
    "image/webp",
    "application/octet-stream",
}

CHUNK_SIZE = 1024 * 1024  # 1 MiB


@dataclass
class ValidatedUpload:
    temp_path: Path
    original_filename: str
    mime_type: str
    size_bytes: int


def sanitize_filename(filename: str | None, fallback: str) -> str:
    if not filename:
        return fallback
    base = os.path.basename(filename).strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base)
    return cleaned[:180] or fallback


def _detect_video_mime_from_header(header: bytes, ext: str) -> str | None:
    if len(header) < 12:
        return None
    # ISO Base Media File Format (MP4 / MOV): box size + 'ftyp'
    if header[4:8] == b"ftyp":
        brand = header[8:12]
        if brand == b"qt  " or ext == ".mov":
            return "video/quicktime"
        return "video/mp4"
    # Matroska / WebM EBML header: 1A 45 DF A3
    if header[:4] == b"\x1a\x45\xdf\xa3":
        if ext == ".webm":
            return "video/webm"
        return "video/x-matroska"
    # AVI RIFF....AVI
    if header[:4] == b"RIFF" and header[8:12] == b"AVI ":
        return "video/x-msvideo"
    return None


async def validate_and_spool_video(upload: UploadFile) -> ValidatedUpload:
    """Validate video extension, MIME, magic bytes, and size while spooling to a temp file."""
    settings = get_settings()
    filename = sanitize_filename(upload.filename, "product-video.mp4")
    ext = Path(filename).suffix.lower()

    if ext not in ALLOWED_VIDEO_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Unsupported video format '{ext or 'unknown'}'. "
                f"Allowed formats: {', '.join(sorted(ALLOWED_VIDEO_EXTENSIONS))}."
            ),
        )

    declared_mime = (upload.content_type or "application/octet-stream").lower().split(";")[0].strip()
    if declared_mime not in ALLOWED_VIDEO_MIMES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported video MIME type '{declared_mime}'.",
        )

    max_bytes = settings.max_video_size_bytes
    fd, tmp_name = tempfile.mkstemp(prefix="autovid_vid_", suffix=ext)
    tmp_path = Path(tmp_name)
    total_size = 0
    header = b""

    try:
        with os.fdopen(fd, "wb") as out_f:
            while True:
                chunk = await upload.read(CHUNK_SIZE)
                if not chunk:
                    break
                if total_size == 0:
                    header = chunk[:64]
                elif len(header) < 64:
                    header += chunk[: 64 - len(header)]

                total_size += len(chunk)
                if total_size > max_bytes:
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail=f"Video exceeds the {settings.max_video_size_mb} MB limit.",
                    )
                out_f.write(chunk)

        if total_size == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Uploaded video file is empty.",
            )

        detected_mime = _detect_video_mime_from_header(header, ext)
        if not detected_mime:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="File content does not match a supported video container (MP4, MOV, WebM, MKV, or AVI).",
            )

        return ValidatedUpload(
            temp_path=tmp_path,
            original_filename=filename,
            mime_type=detected_mime,
            size_bytes=total_size,
        )
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


async def validate_image_bytes(upload: UploadFile) -> tuple[bytes, str, str]:
    """Validate product image file extension, size, and integrity via Pillow."""
    settings = get_settings()
    filename = sanitize_filename(upload.filename, "product-image.jpg")
    ext = Path(filename).suffix.lower()

    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Unsupported image format '{ext or 'unknown'}'. "
                f"Allowed formats: {', '.join(sorted(ALLOWED_IMAGE_EXTENSIONS))}."
            ),
        )

    declared_mime = (upload.content_type or "application/octet-stream").lower().split(";")[0].strip()
    if declared_mime not in ALLOWED_IMAGE_MIMES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported image MIME type '{declared_mime}'.",
        )

    data = await upload.read(settings.max_image_size_bytes + 1)
    if len(data) == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded image file is empty.",
        )
    if len(data) > settings.max_image_size_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Image exceeds the {settings.max_image_size_mb} MB limit.",
        )

    try:
        with Image.open(io.BytesIO(data)) as img:
            img.verify()
        with Image.open(io.BytesIO(data)) as img:
            fmt = (img.format or "").upper()
    except (UnidentifiedImageError, Exception) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is not a valid image.",
        ) from exc

    format_to_mime = {
        "JPEG": "image/jpeg",
        "PNG": "image/png",
        "WEBP": "image/webp",
    }
    mime = format_to_mime.get(fmt)
    if not mime:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported image encoding '{fmt}'. Use JPEG, PNG, or WebP.",
        )

    return data, filename, mime
