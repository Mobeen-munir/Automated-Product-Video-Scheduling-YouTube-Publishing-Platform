"""Pydantic request and response schemas."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator


VisibilityType = Literal["private", "unlisted", "public"]


class RegisterRequest(BaseModel):
    email: str = Field(min_length=5, max_length=255)
    full_name: str = Field(min_length=2, max_length=120)
    password: str = Field(min_length=8, max_length=128)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        email = value.strip().lower()
        if "@" not in email or "." not in email.split("@")[-1]:
            raise ValueError("Please enter a valid email address.")
        return email

    @field_validator("full_name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Full name must be at least 2 characters.")
        return cleaned


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return value.strip().lower()


class UserOut(BaseModel):
    id: str
    email: str
    full_name: str
    created_at: datetime


class ProductCreate(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    sku: str | None = Field(default=None, max_length=80)
    category: str | None = Field(default=None, max_length=120)
    price: str | None = Field(default=None, max_length=40)
    product_url: str | None = Field(default=None, max_length=500)
    description: str = Field(default="", max_length=5000)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Product name must be at least 2 characters.")
        return cleaned


class ProductUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=200)
    sku: str | None = Field(default=None, max_length=80)
    category: str | None = Field(default=None, max_length=120)
    price: str | None = Field(default=None, max_length=40)
    product_url: str | None = Field(default=None, max_length=500)
    description: str | None = Field(default=None, max_length=5000)


class ProductImageOut(BaseModel):
    id: str
    product_id: str
    angle_label: str
    original_filename: str
    mime_type: str
    file_size_bytes: int
    sort_order: int
    preview_url: str
    created_at: datetime


class ProductOut(BaseModel):
    id: str
    name: str
    sku: str | None
    category: str | None
    price: str | None
    product_url: str | None
    description: str
    images: list[ProductImageOut] = []
    video_count: int = 0
    created_at: datetime
    updated_at: datetime


class VideoUpdate(BaseModel):
    yt_title: str | None = Field(default=None, min_length=1, max_length=100)
    yt_description: str | None = Field(default=None, max_length=5000)
    yt_tags: str | None = Field(default=None, max_length=500)
    yt_visibility: VisibilityType | None = None
    yt_category_id: str | None = Field(default=None, max_length=20)
    youtube_channel_id: str | None = None
    thumbnail_image_id: str | None = None


class ScheduleRequest(BaseModel):
    scheduled_for: datetime
    youtube_channel_id: str
    yt_title: str | None = Field(default=None, min_length=1, max_length=100)
    yt_description: str | None = Field(default=None, max_length=5000)
    yt_tags: str | None = Field(default=None, max_length=500)
    yt_visibility: VisibilityType | None = None
    thumbnail_image_id: str | None = None


class PublishAttemptOut(BaseModel):
    id: str
    attempt_number: int
    status: str
    worker_id: str
    started_at: datetime
    finished_at: datetime | None
    error_code: str | None
    error_message: str | None
    youtube_video_id: str | None


class PublishJobOut(BaseModel):
    id: str
    status: str
    scheduled_for: datetime
    next_retry_at: datetime | None
    attempts: int
    max_attempts: int
    youtube_video_id: str | None
    youtube_video_url: str | None
    last_error: str | None
    completed_at: datetime | None
    cancelled_at: datetime | None
    created_at: datetime
    attempt_logs: list[PublishAttemptOut] = []


class VideoOut(BaseModel):
    id: str
    product_id: str
    product_name: str
    youtube_channel_id: str | None
    youtube_channel_title: str | None
    thumbnail_image_id: str | None
    original_filename: str
    storage_backend: str
    mime_type: str
    file_size_bytes: int
    yt_title: str
    yt_description: str
    yt_tags: str
    yt_visibility: str
    yt_category_id: str
    status: str
    scheduled_for: datetime | None
    published_at: datetime | None
    youtube_video_id: str | None
    youtube_video_url: str | None
    is_demo_publish: bool
    last_error: str | None
    preview_url: str
    created_at: datetime
    updated_at: datetime
    latest_job: PublishJobOut | None = None


class YouTubeChannelOut(BaseModel):
    id: str
    channel_id: str
    channel_title: str
    channel_handle: str | None
    thumbnail_url: str | None
    is_demo: bool
    requires_reconnect: bool
    last_error: str | None
    scopes: str
    created_at: datetime


class DemoChannelConnectRequest(BaseModel):
    channel_title: str = Field(default="Demo Product Studio", min_length=2, max_length=120)
    channel_handle: str = Field(default="@demoproductstudio", min_length=2, max_length=60)
