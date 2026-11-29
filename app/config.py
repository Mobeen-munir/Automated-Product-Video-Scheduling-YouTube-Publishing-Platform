"""Application configuration loaded from environment variables."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _is_placeholder(value: str | None) -> bool:
    if not value:
        return True
    lower = value.strip().lower()
    return (
        lower.startswith("replace-with-")
        or lower.startswith("your-")
        or lower in {"changeme", "placeholder", "none", "null"}
    )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "AutoVid Publisher"
    app_env: Literal["development", "test", "production"] = "development"
    app_base_url: str = "http://localhost:8000"
    app_secret_key: str = "dev-insecure-secret-change-me-32-chars-minimum"
    token_encryption_key: str = ""

    cookie_secure: bool = False
    session_ttl_hours: int = Field(default=168, ge=1, le=720)
    rate_limit_enabled: bool = True

    database_url: str = "sqlite:///./data/app.db"

    storage_mode: Literal["auto", "r2", "local"] = "auto"
    local_storage_dir: str = "./data/storage"
    signed_url_ttl_seconds: int = Field(default=900, ge=60, le=86400)

    r2_account_id: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_bucket_name: str = ""
    r2_endpoint_url: str = ""

    max_video_size_mb: int = Field(default=500, ge=1, le=5120)
    max_image_size_mb: int = Field(default=10, ge=1, le=50)
    max_images_per_product: int = Field(default=12, ge=1, le=50)

    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = "http://localhost:8000/api/youtube/oauth/callback"

    demo_mode: bool = True

    embedded_worker: bool = True
    worker_poll_interval_seconds: float = Field(default=5.0, ge=0.5, le=300.0)
    worker_lock_timeout_seconds: int = Field(default=900, ge=30, le=7200)
    job_max_attempts: int = Field(default=4, ge=1, le=10)
    youtube_upload_chunk_size_mb: int = Field(default=8, ge=1, le=64)

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def r2_configured(self) -> bool:
        has_endpoint = not _is_placeholder(self.r2_endpoint_url) or not _is_placeholder(
            self.r2_account_id
        )
        return (
            has_endpoint
            and not _is_placeholder(self.r2_access_key_id)
            and not _is_placeholder(self.r2_secret_access_key)
            and not _is_placeholder(self.r2_bucket_name)
        )

    @property
    def effective_r2_endpoint(self) -> str:
        if not _is_placeholder(self.r2_endpoint_url):
            return self.r2_endpoint_url.rstrip("/")
        return f"https://{self.r2_account_id}.r2.cloudflarestorage.com"

    @property
    def effective_storage_mode(self) -> Literal["r2", "local"]:
        if self.storage_mode == "r2":
            return "r2"
        if self.storage_mode == "local":
            return "local"
        return "r2" if self.r2_configured else "local"

    @property
    def google_oauth_configured(self) -> bool:
        return not _is_placeholder(self.google_client_id) and not _is_placeholder(
            self.google_client_secret
        )

    @property
    def local_storage_path(self) -> Path:
        return Path(self.local_storage_dir).resolve()

    @property
    def max_video_size_bytes(self) -> int:
        return self.max_video_size_mb * 1024 * 1024

    @property
    def max_image_size_bytes(self) -> int:
        return self.max_image_size_mb * 1024 * 1024

    @property
    def youtube_chunk_size_bytes(self) -> int:
        # YouTube resumable upload chunks must be multiples of 256 KiB.
        return self.youtube_upload_chunk_size_mb * 1024 * 1024


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
