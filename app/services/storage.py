"""Cloudflare R2 (S3-compatible) and local development fallback storage backends."""

import os
import shutil
import tempfile
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlencode

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

from app.config import get_settings
from app.security import sign_local_storage_url


class StorageBackend(ABC):
    backend_name: str

    @abstractmethod
    def put_file(self, storage_key: str, source_path: Path, content_type: str) -> None:
        """Store a local file at the private storage key."""

    @abstractmethod
    def put_bytes(self, storage_key: str, data: bytes, content_type: str) -> None:
        """Store raw bytes at the private storage key."""

    @abstractmethod
    def generate_signed_url(self, storage_key: str, expires_seconds: int | None = None) -> str:
        """Return a time-limited signed URL for private preview access."""

    @abstractmethod
    def open_for_upload(self, storage_key: str) -> tuple[Path, bool]:
        """Return (local_file_path, should_delete_after_use) for uploading to YouTube."""

    @abstractmethod
    def delete(self, storage_key: str) -> None:
        """Delete an object if it exists."""

    @abstractmethod
    def exists(self, storage_key: str) -> bool:
        """Check whether an object exists in storage."""


class LocalStorageBackend(StorageBackend):
    """Local development storage with HMAC-signed time-limited preview URLs."""

    backend_name = "local"

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = root_dir.resolve()
        self.root_dir.mkdir(parents=True, exist_ok=True)

    def resolve_safe_path(self, storage_key: str) -> Path:
        clean_key = storage_key.lstrip("/\\")
        target = (self.root_dir / clean_key).resolve()
        if not target.is_relative_to(self.root_dir):
            raise ValueError("Invalid storage key path traversal attempt.")
        return target

    def put_file(self, storage_key: str, source_path: Path, content_type: str) -> None:
        target = self.resolve_safe_path(storage_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_path, target)

    def put_bytes(self, storage_key: str, data: bytes, content_type: str) -> None:
        target = self.resolve_safe_path(storage_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def generate_signed_url(self, storage_key: str, expires_seconds: int | None = None) -> str:
        settings = get_settings()
        ttl = expires_seconds or settings.signed_url_ttl_seconds
        expires = int((datetime.now(timezone.utc) + timedelta(seconds=ttl)).timestamp())
        sig = sign_local_storage_url(storage_key, expires)
        qs = urlencode({"key": storage_key, "expires": expires, "sig": sig})
        return f"/api/storage/signed?{qs}"

    def open_for_upload(self, storage_key: str) -> tuple[Path, bool]:
        target = self.resolve_safe_path(storage_key)
        if not target.exists():
            raise FileNotFoundError(f"Video object missing in local storage: {storage_key}")
        return target, False

    def delete(self, storage_key: str) -> None:
        target = self.resolve_safe_path(storage_key)
        if target.exists():
            target.unlink(missing_ok=True)

    def exists(self, storage_key: str) -> bool:
        return self.resolve_safe_path(storage_key).exists()


class R2StorageBackend(StorageBackend):
    """Cloudflare R2 private object storage via S3-compatible API."""

    backend_name = "r2"

    def __init__(self) -> None:
        settings = get_settings()
        if not settings.r2_configured:
            raise RuntimeError(
                "STORAGE_MODE is set to 'r2' but Cloudflare R2 credentials are incomplete."
            )
        self.bucket = settings.r2_bucket_name
        self.client = boto3.client(
            "s3",
            endpoint_url=settings.effective_r2_endpoint,
            aws_access_key_id=settings.r2_access_key_id,
            aws_secret_access_key=settings.r2_secret_access_key,
            region_name="auto",
            config=BotoConfig(signature_version="s3v4"),
        )

    def put_file(self, storage_key: str, source_path: Path, content_type: str) -> None:
        with source_path.open("rb") as fh:
            self.client.upload_fileobj(
                fh,
                self.bucket,
                storage_key,
                ExtraArgs={"ContentType": content_type},
            )

    def put_bytes(self, storage_key: str, data: bytes, content_type: str) -> None:
        self.client.put_object(
            Bucket=self.bucket,
            Key=storage_key,
            Body=data,
            ContentType=content_type,
        )

    def generate_signed_url(self, storage_key: str, expires_seconds: int | None = None) -> str:
        settings = get_settings()
        ttl = expires_seconds or settings.signed_url_ttl_seconds
        return self.client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": storage_key},
            ExpiresIn=ttl,
        )

    def open_for_upload(self, storage_key: str) -> tuple[Path, bool]:
        suffix = Path(storage_key).suffix or ".bin"
        fd, tmp_name = tempfile.mkstemp(prefix="r2_dl_", suffix=suffix)
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            self.client.download_file(self.bucket, storage_key, str(tmp_path))
            return tmp_path, True
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    def delete(self, storage_key: str) -> None:
        try:
            self.client.delete_object(Bucket=self.bucket, Key=storage_key)
        except ClientError:
            pass

    def exists(self, storage_key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=storage_key)
            return True
        except ClientError:
            return False


def get_storage_backend(backend_override: str | None = None) -> StorageBackend:
    settings = get_settings()
    mode = backend_override or settings.effective_storage_mode
    if mode == "r2":
        return R2StorageBackend()
    return LocalStorageBackend(settings.local_storage_path)


def read_storage_bytes(storage_key: str, backend_name: str) -> bytes:
    backend = get_storage_backend(backend_name)
    path, should_delete = backend.open_for_upload(storage_key)
    try:
        return path.read_bytes()
    finally:
        if should_delete:
            path.unlink(missing_ok=True)
