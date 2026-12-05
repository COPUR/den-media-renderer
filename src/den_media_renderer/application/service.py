"""Application service orchestrating voice normalization, visuals, ffmpeg composition, idempotency, and outbox."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import time
import uuid

from ..domain import (
    CE_SOURCE,
    CE_SPECVERSION,
    CE_TYPE_RENDERED,
    IDEMPOTENCY_TTL_HOURS,
    TARGET_LUFS,
    ConflictDomainError,
    CutShortCommand,
    IdempotencyRecord,
    NotFoundDomainError,
    OutboxEvent,
    RenderEpisodeCommand,
    RenderFormat,
    RenderJob,
    SemanticValidationDomainError,
    ShortAspectRatio,
    ensure_valid_traceparent,
    resolution_for_format,
    validate_safe_file_path,
)
from ..domain.ports import (
    AudioPipelinePort,
    ClockPort,
    RenderUnitOfWorkPort,
    VideoComposerPort,
    VisualRendererPort,
)


def _canonical_hash(payload: dict) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _job_to_json(job: RenderJob) -> str:
    raw = asdict(job)
    raw["topic_key"] = job.topic_key.value
    raw["locale"] = job.locale.value
    raw["format"] = job.format.value
    raw["created_at"] = job.created_at.isoformat()
    return json.dumps(raw, sort_keys=True)


def _job_from_json(raw_json: str, *, replay: bool) -> RenderJob:
    data = json.loads(raw_json)
    from ..domain.models import Locale, TopicKey

    return RenderJob(
        job_id=data["job_id"],
        topic_key=TopicKey(data["topic_key"]),
        locale=Locale(data["locale"]),
        format=RenderFormat(data["format"]),
        aspect_ratio=data["aspect_ratio"],
        resolution=data["resolution"],
        duration_seconds=float(data["duration_seconds"]),
        target_lufs=float(data["target_lufs"]),
        video_artifact_path=data["video_artifact_path"],
        captions_artifact_path=data["captions_artifact_path"],
        thumbnail_artifact_path=data["thumbnail_artifact_path"],
        ffmpeg_version=data["ffmpeg_version"],
        video_encoder=data["video_encoder"],
        wall_clock_seconds=float(data["wall_clock_seconds"]),
        dry_run=bool(data["dry_run"]),
        mandate_id=data["mandate_id"],
        created_at=datetime.fromisoformat(data["created_at"]),
        publishing_enabled=bool(data.get("publishing_enabled", False)),
        source_main_job_id=data.get("source_main_job_id"),
        idempotent_replay=replay,
    )


class MediaRenderService:
    def __init__(
        self,
        *,
        work_root: Path,
        visuals: VisualRendererPort,
        audio: AudioPipelinePort,
        composer: VideoComposerPort,
        uow: RenderUnitOfWorkPort,
        clock: ClockPort,
        allowed_audio_roots: tuple[Path, ...] | None = None,
    ) -> None:
        self._work_root = work_root.expanduser().resolve()
        self._work_root.mkdir(parents=True, exist_ok=True)
        self._allowed_audio_roots = (
            tuple(root.expanduser().resolve() for root in allowed_audio_roots)
            if allowed_audio_roots is not None
            else (self._work_root,)
        )
        self._visuals = visuals
        self._audio = audio
        self._composer = composer
        self._uow = uow
        self._clock = clock

    def render_episode(self, command: RenderEpisodeCommand) -> RenderJob:
        command.validate()
        voice_path = validate_safe_file_path(
            command.voice_wav_path,
            "voiceWavPath",
            allowed_roots=self._allowed_audio_roots,
        )
        request_hash = _canonical_hash(
            {
                "topic_key": command.topic_key.value,
                "locale": command.locale.value,
                "title": command.title,
                "subtitle": command.subtitle,
                "voice_wav_path": str(voice_path),
                "mandate_id": command.mandate_id,
                "tr_tariff_trigger_active": command.tr_tariff_trigger_active,
                "dry_run": command.dry_run,
                "segments": [asdict(s) for s in command.segments],
            }
        )
        replay = self._check_idempotency("render_episode", command.idempotency_key, request_hash)
        if replay is not None:
            return replay

        if not voice_path.is_file():
            raise SemanticValidationDomainError(
                "Voice WAV input file was not found.",
                code="voice_input_missing",
            )

        started = time.perf_counter()
        job_id = f"ren-{uuid.uuid4().hex[:12]}"
        job_dir = validate_safe_file_path(
            str(self._work_root / job_id),
            "jobDir",
            allowed_roots=(self._work_root,),
        )
        job_dir.mkdir(parents=True, exist_ok=True)

        aspect_ratio, width, height = resolution_for_format(RenderFormat.MAIN_16_9)
        resolution = f"{width}x{height}"

        norm_wav = validate_safe_file_path(
            str(job_dir / "voice_norm_48k.wav"),
            "normalizedWavPath",
            allowed_roots=(job_dir,),
        )
        _ = self._audio.normalize_audio(
            voice_wav_path=str(voice_path),
            output_wav_path=str(norm_wav),
            target_lufs=TARGET_LUFS,
        )

        visuals = self._visuals.render_storyboard(
            job_dir=str(job_dir),
            title=command.title,
            subtitle=command.subtitle,
            topic_key=command.topic_key,
            locale=command.locale,
            fmt=RenderFormat.MAIN_16_9,
            segments=command.segments,
        )

        output_mp4 = validate_safe_file_path(
            str(job_dir / f"{job_id}_16_9.mp4"),
            "outputMp4Path",
            allowed_roots=(job_dir,),
        )
        duration_seconds, encoder = self._composer.compose_episode(
            normalized_wav_path=str(norm_wav),
            visuals=visuals,
            segments=command.segments,
            output_mp4_path=str(output_mp4),
            fmt=RenderFormat.MAIN_16_9,
        )
        wall_clock = round(time.perf_counter() - started, 3)

        now = self._clock.now()
        traceparent = ensure_valid_traceparent(command.traceparent)
        job = RenderJob(
            job_id=job_id,
            topic_key=command.topic_key,
            locale=command.locale,
            format=RenderFormat.MAIN_16_9,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            duration_seconds=round(duration_seconds, 3),
            target_lufs=TARGET_LUFS,
            video_artifact_path=str(output_mp4),
            captions_artifact_path=visuals.srt_path,
            thumbnail_artifact_path=visuals.thumbnail_path,
            ffmpeg_version=self._composer.ffmpeg_version(),
            video_encoder=encoder,
            wall_clock_seconds=wall_clock,
            dry_run=command.dry_run,
            mandate_id=command.mandate_id,
            created_at=now,
            publishing_enabled=False,
            source_main_job_id=None,
            idempotent_replay=False,
        )
        event = self._build_outbox_event(job=job, traceparent=traceparent, now=now)
        idem = IdempotencyRecord(
            scope="render_episode",
            key=command.idempotency_key.strip(),
            request_hash=request_hash,
            response_json=_job_to_json(job),
            created_at=now,
            expires_at=now + timedelta(hours=IDEMPOTENCY_TTL_HOURS),
        )
        self._uow.commit_render(job=job, outbox_event=event, idempotency_record=idem)
        return job

    def cut_short_from_main(self, command: CutShortCommand) -> RenderJob:
        command.validate()
        request_hash = _canonical_hash(
            {
                "source_main_job_id": command.source_main_job_id,
                "aspect_ratio": command.aspect_ratio.value,
                "start_seconds": command.start_seconds,
                "duration_seconds": command.duration_seconds,
                "title": command.title,
                "caption_overlay": command.caption_overlay,
                "mandate_id": command.mandate_id,
                "dry_run": command.dry_run,
            }
        )
        replay = self._check_idempotency("cut_short", command.idempotency_key, request_hash)
        if replay is not None:
            return replay

        source_job = self._uow.get_job(command.source_main_job_id)
        if source_job is None:
            raise NotFoundDomainError(f"Source main render job not found: {command.source_main_job_id}")
        if source_job.format != RenderFormat.MAIN_16_9:
            raise SemanticValidationDomainError(
                "Shorts must be cut from a MAIN_16_9 main episode render job.",
                code="invalid_source_format",
            )
        if command.start_seconds + command.duration_seconds > source_job.duration_seconds + 0.5:
            raise SemanticValidationDomainError(
                "Requested Short clip window exceeds source main episode duration.",
                code="short_window_out_of_bounds",
            )

        source_video = validate_safe_file_path(
            source_job.video_artifact_path,
            "sourceVideoArtifactPath",
            allowed_roots=(self._work_root,),
        )

        fmt = (
            RenderFormat.SHORT_VERTICAL_9_16
            if command.aspect_ratio == ShortAspectRatio.VERTICAL_9_16
            else RenderFormat.SHORT_SQUARE_1_1
        )
        aspect_ratio, width, height = resolution_for_format(fmt)
        resolution = f"{width}x{height}"

        started = time.perf_counter()
        job_id = f"sht-{uuid.uuid4().hex[:12]}"
        job_dir = validate_safe_file_path(
            str(self._work_root / job_id),
            "jobDir",
            allowed_roots=(self._work_root,),
        )
        job_dir.mkdir(parents=True, exist_ok=True)

        overlay_png, thumb_png, srt_path = self._visuals.render_short_overlay(
            job_dir=str(job_dir),
            title=command.title,
            caption_overlay=command.caption_overlay,
            fmt=fmt,
            duration_seconds=command.duration_seconds,
        )
        output_mp4 = validate_safe_file_path(
            str(job_dir / f"{job_id}_{aspect_ratio.replace(':', 'x')}.mp4"),
            "outputMp4Path",
            allowed_roots=(job_dir,),
        )
        actual_duration, encoder = self._composer.cut_short(
            source_mp4_path=str(source_video),
            overlay_png_path=overlay_png,
            output_mp4_path=str(output_mp4),
            start_seconds=command.start_seconds,
            duration_seconds=command.duration_seconds,
            fmt=fmt,
            target_lufs=TARGET_LUFS,
        )
        wall_clock = round(time.perf_counter() - started, 3)

        now = self._clock.now()
        traceparent = ensure_valid_traceparent(command.traceparent)
        job = RenderJob(
            job_id=job_id,
            topic_key=source_job.topic_key,
            locale=source_job.locale,
            format=fmt,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            duration_seconds=round(actual_duration, 3),
            target_lufs=TARGET_LUFS,
            video_artifact_path=str(output_mp4),
            captions_artifact_path=srt_path,
            thumbnail_artifact_path=thumb_png,
            ffmpeg_version=self._composer.ffmpeg_version(),
            video_encoder=encoder,
            wall_clock_seconds=wall_clock,
            dry_run=command.dry_run,
            mandate_id=command.mandate_id,
            created_at=now,
            publishing_enabled=False,
            source_main_job_id=source_job.job_id,
            idempotent_replay=False,
        )
        event = self._build_outbox_event(job=job, traceparent=traceparent, now=now)
        idem = IdempotencyRecord(
            scope="cut_short",
            key=command.idempotency_key.strip(),
            request_hash=request_hash,
            response_json=_job_to_json(job),
            created_at=now,
            expires_at=now + timedelta(hours=IDEMPOTENCY_TTL_HOURS),
        )
        self._uow.commit_render(job=job, outbox_event=event, idempotency_record=idem)
        return job

    def get_job(self, job_id: str) -> RenderJob:
        job = self._uow.get_job(job_id)
        if job is None:
            raise NotFoundDomainError(f"Render job not found: {job_id}")
        return job

    def list_outbox_events(self) -> list[OutboxEvent]:
        return self._uow.list_outbox_events()

    def _check_idempotency(self, scope: str, key: str, request_hash: str) -> RenderJob | None:
        existing = self._uow.find_idempotency(scope, key.strip())
        if existing is None:
            return None
        if existing.expires_at <= self._clock.now():
            return None
        if existing.request_hash != request_hash:
            raise ConflictDomainError(
                f"Idempotency-Key '{key}' already used with different request payload for {scope}."
            )
        return _job_from_json(existing.response_json, replay=True)

    @staticmethod
    def _build_outbox_event(*, job: RenderJob, traceparent: str, now: datetime) -> OutboxEvent:
        return OutboxEvent(
            ce_id=f"evt_{uuid.uuid4().hex[:16]}",
            ce_type=CE_TYPE_RENDERED,
            ce_specversion=CE_SPECVERSION,
            ce_source=CE_SOURCE,
            ce_time=now.isoformat(),
            traceparent=traceparent,
            mandateid=job.mandate_id,
            payload={
                "jobId": job.job_id,
                "topicKey": job.topic_key.value,
                "locale": job.locale.value,
                "format": job.format.value,
                "aspectRatio": job.aspect_ratio,
                "resolution": job.resolution,
                "durationSeconds": job.duration_seconds,
                "targetLufs": job.target_lufs,
                "ffmpegVersion": job.ffmpeg_version,
                "videoEncoder": job.video_encoder,
                "captionsBurned": True,
                "dryRun": job.dry_run,
                "publishingEnabled": False,
                "videoArtifactPath": job.video_artifact_path,
                "captionsArtifactPath": job.captions_artifact_path,
                "thumbnailArtifactPath": job.thumbnail_artifact_path,
                "sourceMainJobId": job.source_main_job_id,
                "mandateId": job.mandate_id,
                "renderedAt": job.created_at.isoformat(),
            },
        )
