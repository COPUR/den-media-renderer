"""Hexagonal ports (pure abstractions, zero concrete framework dependencies)."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from .models import (
    IdempotencyRecord,
    Locale,
    OutboxEvent,
    RenderFormat,
    RenderJob,
    StoryboardSegment,
    TopicKey,
    VisualBundle,
)


class ClockPort(Protocol):
    def now(self) -> datetime: ...


class VisualRendererPort(Protocol):
    def render_storyboard(
        self,
        *,
        job_dir: str,
        title: str,
        subtitle: str | None,
        topic_key: TopicKey,
        locale: Locale,
        fmt: RenderFormat,
        segments: tuple[StoryboardSegment, ...],
    ) -> VisualBundle: ...

    def render_short_overlay(
        self,
        *,
        job_dir: str,
        title: str,
        caption_overlay: str | None,
        fmt: RenderFormat,
        duration_seconds: float,
    ) -> tuple[str, str, str]: ...


class AudioPipelinePort(Protocol):
    def normalize_audio(self, *, voice_wav_path: str, output_wav_path: str, target_lufs: float) -> float: ...


class VideoComposerPort(Protocol):
    def ffmpeg_version(self) -> str: ...

    def compose_episode(
        self,
        *,
        normalized_wav_path: str,
        visuals: VisualBundle,
        segments: tuple[StoryboardSegment, ...],
        output_mp4_path: str,
        fmt: RenderFormat,
    ) -> tuple[float, str]: ...

    def cut_short(
        self,
        *,
        source_mp4_path: str,
        overlay_png_path: str,
        output_mp4_path: str,
        start_seconds: float,
        duration_seconds: float,
        fmt: RenderFormat,
        target_lufs: float,
    ) -> tuple[float, str]: ...


class RenderUnitOfWorkPort(Protocol):
    def get_job(self, job_id: str) -> RenderJob | None: ...

    def find_idempotency(self, scope: str, key: str) -> IdempotencyRecord | None: ...

    def commit_render(
        self,
        *,
        job: RenderJob,
        outbox_event: OutboxEvent,
        idempotency_record: IdempotencyRecord,
    ) -> None: ...

    def list_outbox_events(self) -> list[OutboxEvent]: ...
