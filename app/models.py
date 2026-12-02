"""Pydantic v2 schemas for YT Airlock metadata, outbox/published items, OAuth state, and jobs."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PrivacyStatus = Literal["private", "unlisted", "public"]
MediaAspectType = Literal["short", "standard", "square", "unknown"]
JobState = Literal[
    "queued",
    "uploading",
    "processing",
    "setting_thumbnail",
    "completed",
    "failed",
]


class VideoMetadata(BaseModel):
    """Contract schema for outbox/<slug>/metadata.json and YouTube Data API v3."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    title: str = Field(
        default="Untitled Video",
        min_length=1,
        max_length=100,
        description="YouTube video title (1-100 characters).",
    )
    description: str = Field(
        default="",
        max_length=5000,
        description="Full video description (up to 5,000 characters).",
    )
    tags: list[str] = Field(
        default_factory=list,
        description="List of search tags.",
    )
    categoryId: str = Field(
        default="28",
        min_length=1,
        max_length=10,
        description="YouTube numeric category ID (e.g., '28' for Science & Technology).",
    )
    privacyStatus: PrivacyStatus = Field(
        default="private",
        description="Forced to 'private' whenever omitted to prevent accidental public uploads.",
    )
    publishAt: Optional[str] = Field(
        default=None,
        description="ISO 8601 UTC timestamp for scheduled release (requires privacyStatus='private').",
    )
    notifySubscribers: bool = Field(
        default=True,
        description="Whether YouTube should send notifications to channel subscribers.",
    )
    selfDeclaredMadeForKids: bool = Field(
        default=False,
        description="Explicit COPPA declaration required by YouTube Data API v3.",
    )
    hasPaidProductPlacement: bool = Field(
        default=False,
        description="Explicit paid promotion flag (mandatory since November 16, 2026).",
    )
    containsSyntheticMedia: bool = Field(
        default=False,
        description="Explicit altered/synthetic media disclosure flag.",
    )

    @field_validator("title", mode="before")
    @classmethod
    def normalize_title(cls, value: object) -> str:
        if value is None:
            return "Untitled Video"
        cleaned = str(value).strip()
        if not cleaned:
            raise ValueError("Video title cannot be empty.")
        return cleaned

    @field_validator("description", mode="before")
    @classmethod
    def normalize_description(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value)

    @field_validator("tags", mode="before")
    @classmethod
    def normalize_tags(cls, value: object) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            raw_items = value.split(",")
        elif isinstance(value, list):
            raw_items = [str(item) for item in value]
        else:
            raise ValueError("Tags must be a list of strings or a comma-separated string.")

        seen: set[str] = set()
        cleaned_tags: list[str] = []
        for item in raw_items:
            tag = item.strip()
            if tag and tag.lower() not in seen:
                seen.add(tag.lower())
                cleaned_tags.append(tag)
        return cleaned_tags

    @field_validator("categoryId", mode="before")
    @classmethod
    def normalize_category_id(cls, value: object) -> str:
        if value is None or str(value).strip() == "":
            return "28"
        cleaned = str(value).strip()
        if not cleaned.isdigit():
            raise ValueError("categoryId must be a numeric YouTube category ID (e.g., '28').")
        return cleaned

    @field_validator("privacyStatus", mode="before")
    @classmethod
    def enforce_safe_privacy_default(cls, value: object) -> str:
        """Safety lock: omitting privacyStatus in YouTube API v3 defaults to public.
        Always coerce None or empty strings to 'private'."""
        if value is None:
            return "private"
        cleaned = str(value).strip().lower()
        if not cleaned:
            return "private"
        if cleaned not in {"private", "unlisted", "public"}:
            raise ValueError("privacyStatus must be 'private', 'unlisted', or 'public'.")
        return cleaned

    @field_validator("publishAt", mode="before")
    @classmethod
    def validate_publish_at_utc(cls, value: object) -> Optional[str]:
        if value is None:
            return None
        raw = str(value).strip()
        if not raw:
            return None

        iso_candidate = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        try:
            parsed = datetime.fromisoformat(iso_candidate)
        except ValueError as exc:
            raise ValueError(
                "publishAt must be a valid ISO 8601 datetime with timezone (e.g., '2026-12-01T18:00:00Z')."
            ) from exc

        if parsed.tzinfo is None:
            raise ValueError(
                "publishAt must include an explicit timezone offset or 'Z' for UTC."
            )

        utc_dt = parsed.astimezone(timezone.utc)
        return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    @model_validator(mode="after")
    def validate_schedule_privacy_rule(self) -> "VideoMetadata":
        if self.publishAt is not None and self.privacyStatus != "private":
            raise ValueError(
                "Scheduled uploads (publishAt) require privacyStatus to be set to 'private'."
            )
        return self


class PublishRequest(VideoMetadata):
    """Payload submitted by the human reviewer from the UI to publish a queued item."""

    processingTimeoutSeconds: int = Field(
        default=300,
        ge=30,
        le=1800,
        description="Maximum seconds to poll videos.list(processingDetails) before timing out.",
    )


class OutboxItem(BaseModel):
    """Detected subfolder status inside outbox/<slug>/."""

    slug: str
    has_video: bool
    video_filename: Optional[str] = None
    video_size_bytes: int = 0
    video_size_human: str = "0 B"
    video_extension: Optional[str] = None
    has_thumbnail: bool
    thumbnail_filename: Optional[str] = None
    thumbnail_size_bytes: int = 0
    thumbnail_size_human: str = "0 B"
    thumbnail_dimensions: Optional[str] = None
    aspect_ratio: Optional[str] = None
    media_type: MediaAspectType = "unknown"
    has_metadata_file: bool
    privacy_was_defaulted: bool = False
    metadata: VideoMetadata
    warnings: list[str] = Field(default_factory=list)
    ready_to_publish: bool
    updated_at: str


class PublishReceipt(BaseModel):
    """Schema written to publish_receipt.json inside published/<slug>/ upon completion."""

    video_id: str
    studio_url: str
    youtube_url: str
    published_at_utc: str
    title: str
    privacy_status: PrivacyStatus
    video_file: str
    thumbnail_file: Optional[str] = None


class PublishedItem(PublishReceipt):
    """Archived folder representation returned by GET /api/published."""

    slug: str
    video_size_bytes: int = 0
    video_size_human: str = "0 B"
    has_thumbnail: bool = False
    thumbnail_size_bytes: int = 0
    thumbnail_size_human: str = "0 B"
    thumbnail_dimensions: Optional[str] = None
    aspect_ratio: Optional[str] = None
    media_type: MediaAspectType = "unknown"
    metadata: VideoMetadata


class AuthStatusResponse(BaseModel):
    """OAuth 2.0 readiness and channel connection status."""

    client_secrets_present: bool
    token_present: bool
    authenticated: bool
    scopes: list[str] = Field(default_factory=list)
    safe_scopes_verified: bool = True
    channel_title: Optional[str] = None
    channel_id: Optional[str] = None
    error: Optional[str] = None


class JobStatus(BaseModel):
    """Live state of an asynchronous YouTube upload + processing + thumbnail job."""

    job_id: str
    slug: str
    archived_slug: Optional[str] = None
    status: JobState
    upload_progress: float = Field(default=0.0, ge=0.0, le=100.0)
    has_thumbnail: bool = False
    thumbnail_applied: bool = False
    video_id: Optional[str] = None
    studio_url: Optional[str] = None
    watch_url: Optional[str] = None
    error: Optional[str] = None
    logs: list[str] = Field(default_factory=list)
    created_at: str
    updated_at: str


class PublishAcceptedResponse(BaseModel):
    """Response returned immediately when a publish BackgroundTask is enqueued."""

    job_id: str
    slug: str
    status: JobState
