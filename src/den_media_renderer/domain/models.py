"""Pure hexagonal domain models and invariants for DEN-66 video/Shorts composition."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
import re
import secrets
from typing import Any

from .exceptions import ForbiddenDomainError, SemanticValidationDomainError, ValidationDomainError

MAX_SHORT_DURATION_SECONDS = 180.0
MIN_IDEMPOTENCY_KEY_LENGTH = 8
MAX_IDEMPOTENCY_KEY_LENGTH = 128
TARGET_LUFS = -14.0
IDEMPOTENCY_TTL_HOURS = 24
CE_SPECVERSION = "1.0"
CE_TYPE_RENDERED = "den.media.video.rendered.v1"
CE_SOURCE = "/daily-ev-news-agent/den-media-renderer"
TRACEPARENT_RE = re.compile(r"^00-(?!0{32})[0-9a-f]{32}-(?!0{16})[0-9a-f]{16}-[0-9a-f]{2}$")


class TopicKey(StrEnum):
    WEEKLY_GLOBAL_EV = "weekly-global-ev"
    WEEKLY_TR_EV_TARIFF = "weekly-tr-ev-tariff"


ALLOWED_TOPICS = {TopicKey.WEEKLY_GLOBAL_EV, TopicKey.WEEKLY_TR_EV_TARIFF}


class Locale(StrEnum):
    GLOBAL = "global"
    TR = "tr"


class RenderFormat(StrEnum):
    MAIN_16_9 = "main_16_9"
    SHORT_VERTICAL_9_16 = "short_vertical_9_16"
    SHORT_SQUARE_1_1 = "short_square_1_1"


class ShortAspectRatio(StrEnum):
    VERTICAL_9_16 = "9:16"
    SQUARE_1_1 = "1:1"


def resolution_for_format(fmt: RenderFormat) -> tuple[str, int, int]:
    if fmt == RenderFormat.MAIN_16_9:
        return ("16:9", 1920, 1080)
    if fmt == RenderFormat.SHORT_VERTICAL_9_16:
        return ("9:16", 1080, 1920)
    return ("1:1", 1080, 1080)


def ensure_valid_traceparent(candidate: str | None) -> str:
    if candidate is None:
        trace_id = secrets.token_hex(16)
        while trace_id == "0" * 32:
            trace_id = secrets.token_hex(16)
        span_id = secrets.token_hex(8)
        while span_id == "0" * 16:
            span_id = secrets.token_hex(8)
        return f"00-{trace_id}-{span_id}-01"

    cleaned = candidate.strip()
    if not cleaned or not TRACEPARENT_RE.match(cleaned):
        raise ValidationDomainError(
            "traceparent header must match W3C format '00-<32hex>-<16hex>-<2hex>' with non-zero IDs.",
            code="invalid_traceparent",
        )
    return cleaned


def validate_idempotency_key(raw_key: str) -> str:
    cleaned = (raw_key or "").strip()
    if not cleaned:
        raise ValidationDomainError(
            "Idempotency-Key header is required.",
            code="idempotency_key_required",
        )
    if len(cleaned) < MIN_IDEMPOTENCY_KEY_LENGTH or len(cleaned) > MAX_IDEMPOTENCY_KEY_LENGTH:
        raise ValidationDomainError(
            f"Idempotency-Key must be between {MIN_IDEMPOTENCY_KEY_LENGTH} and "
            f"{MAX_IDEMPOTENCY_KEY_LENGTH} characters.",
            code="idempotency_key_invalid",
        )
    return cleaned


def validate_safe_file_path(
    raw_path: str,
    field_name: str,
    *,
    allowed_roots: tuple[Path, ...] | None = None,
) -> Path:
    if not raw_path or not raw_path.strip() or "\x00" in raw_path:
        raise ValidationDomainError(f"{field_name} is required.", code="invalid_path")
    cleaned = raw_path.strip()
    candidate = Path(cleaned)
    if ".." in candidate.parts:
        raise ValidationDomainError(
            f"{field_name} must not contain '..' traversal segments.",
            code="unsafe_path",
        )
    resolved = candidate.expanduser().resolve(strict=False)
    if allowed_roots is not None:
        normalized_roots = tuple(root.expanduser().resolve(strict=False) for root in allowed_roots)
        if not normalized_roots or not any(resolved.is_relative_to(root) for root in normalized_roots):
            raise ForbiddenDomainError(
                f"{field_name} resolves outside permitted media directories.",
                code="forbidden_path",
            )
    return resolved


@dataclass(frozen=True)
class StoryboardSegment:
    title: str
    caption: str
    start_seconds: float
    end_seconds: float
    source_badge: str | None = None

    def __post_init__(self) -> None:
        if not self.title or not self.title.strip():
            raise ValidationDomainError("Segment title is required.")
        if not self.caption or not self.caption.strip():
            raise ValidationDomainError("Segment caption is required.")
        if self.start_seconds < 0:
            raise ValidationDomainError("Segment start_seconds must be >= 0.")
        if self.end_seconds <= self.start_seconds:
            raise ValidationDomainError("Segment end_seconds must be greater than start_seconds.")

    @property
    def duration_seconds(self) -> float:
        return round(self.end_seconds - self.start_seconds, 3)


@dataclass(frozen=True)
class RenderEpisodeCommand:
    topic_key: TopicKey
    locale: Locale
    title: str
    voice_wav_path: str
    mandate_id: str
    idempotency_key: str
    segments: tuple[StoryboardSegment, ...]
    subtitle: str | None = None
    tr_tariff_trigger_active: bool = False
    dry_run: bool = True
    traceparent: str | None = None

    def validate(self) -> None:
        if len(self.title.strip()) < 3:
            raise ValidationDomainError("Episode title must be at least 3 characters.")
        if len(self.mandate_id.strip()) < 3:
            raise ValidationDomainError("mandateId must be at least 3 characters.")
        validate_idempotency_key(self.idempotency_key)
        ensure_valid_traceparent(self.traceparent)
        if not self.segments:
            raise ValidationDomainError("At least one storyboard segment is required.")
        validate_safe_file_path(self.voice_wav_path, "voiceWavPath")
        if self.topic_key == TopicKey.WEEKLY_TR_EV_TARIFF and not self.tr_tariff_trigger_active:
            raise SemanticValidationDomainError(
                "Conditional weekly-tr-ev-tariff episode is disabled until weekly TR "
                "regulation/tariff/charging news triggers it.",
                code="tr_tariff_trigger_inactive",
            )


@dataclass(frozen=True)
class CutShortCommand:
    source_main_job_id: str
    aspect_ratio: ShortAspectRatio
    start_seconds: float
    duration_seconds: float
    title: str
    mandate_id: str
    idempotency_key: str
    caption_overlay: str | None = None
    dry_run: bool = True
    traceparent: str | None = None

    def validate(self) -> None:
        if len(self.source_main_job_id.strip()) < 6:
            raise ValidationDomainError("sourceMainJobId is required.")
        if len(self.title.strip()) < 3:
            raise ValidationDomainError("Short clip title must be at least 3 characters.")
        if len(self.mandate_id.strip()) < 3:
            raise ValidationDomainError("mandateId must be at least 3 characters.")
        validate_idempotency_key(self.idempotency_key)
        ensure_valid_traceparent(self.traceparent)
        if self.start_seconds < 0:
            raise ValidationDomainError("startSeconds must be >= 0.")
        if self.duration_seconds <= 0 or self.duration_seconds > MAX_SHORT_DURATION_SECONDS:
            raise SemanticValidationDomainError(
                f"YouTube Shorts/Reels/TikTok clips must be > 0 and <= {int(MAX_SHORT_DURATION_SECONDS)} seconds.",
                code="short_duration_limit_exceeded",
            )


@dataclass(frozen=True)
class VisualBundle:
    slide_paths: tuple[str, ...]
    overlay_paths: tuple[str, ...]
    thumbnail_path: str
    srt_path: str


@dataclass(frozen=True)
class RenderJob:
    job_id: str
    topic_key: TopicKey
    locale: Locale
    format: RenderFormat
    aspect_ratio: str
    resolution: str
    duration_seconds: float
    target_lufs: float
    video_artifact_path: str
    captions_artifact_path: str
    thumbnail_artifact_path: str
    ffmpeg_version: str
    video_encoder: str
    wall_clock_seconds: float
    dry_run: bool
    mandate_id: str
    created_at: datetime
    publishing_enabled: bool = False
    source_main_job_id: str | None = None
    idempotent_replay: bool = False


@dataclass(frozen=True)
class OutboxEvent:
    ce_id: str
    ce_type: str
    ce_specversion: str
    ce_source: str
    ce_time: str
    traceparent: str
    mandateid: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IdempotencyRecord:
    scope: str
    key: str
    request_hash: str
    response_json: str
    created_at: datetime
    expires_at: datetime
