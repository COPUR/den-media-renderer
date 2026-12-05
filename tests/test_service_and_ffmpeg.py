"""Integration & unit tests for MediaRenderService, Pillow visuals, real ffmpeg composition, idempotency, and outbox."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import subprocess

import pytest

from den_media_renderer.application import MediaRenderService
from den_media_renderer.domain import (
    ConflictDomainError,
    CutShortCommand,
    Locale,
    NotFoundDomainError,
    RenderEpisodeCommand,
    SemanticValidationDomainError,
    ShortAspectRatio,
    StoryboardSegment,
    TopicKey,
)
from den_media_renderer.infrastructure.ffmpeg import FfmpegMediaComposer
from den_media_renderer.infrastructure.persistence import SqliteRenderUnitOfWork
from den_media_renderer.infrastructure.visuals import PillowVisualRenderer


class AdjustableClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current


def _create_sine_wav(path: Path, seconds: float = 4.0) -> None:
    ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=48000:duration={seconds:.1f}",
            str(path),
        ],
        check=True,
    )


def _make_service(tmp_path: Path) -> tuple[MediaRenderService, AdjustableClock]:
    clock = AdjustableClock(datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc))
    composer = FfmpegMediaComposer(video_encoder="libx264", fps=12, preset="ultrafast")
    service = MediaRenderService(
        work_root=tmp_path / "work",
        visuals=PillowVisualRenderer(),
        audio=composer,
        composer=composer,
        uow=SqliteRenderUnitOfWork(tmp_path / "den.sqlite3"),
        clock=clock,
    )
    return service, clock


def test_real_ffmpeg_episode_and_both_shorts_formats_with_idempotency_and_outbox(tmp_path: Path) -> None:
    service, clock = _make_service(tmp_path)
    voice_wav = tmp_path / "voice.wav"
    _create_sine_wav(voice_wav, seconds=4.0)

    segments = (
        StoryboardSegment(
            title="Global EV Charging Corridors",
            caption="Europe and GCC fast-charging deployment reached record growth.",
            start_seconds=0.0,
            end_seconds=2.0,
            source_badge="IEA Global EV Outlook",
        ),
        StoryboardSegment(
            title="TR Tariff & Localization Update",
            caption="Turkey EV battery incentives updated for Q4 deployments.",
            start_seconds=2.0,
            end_seconds=4.0,
            source_badge="EPDK Official Bulletin",
        ),
    )

    cmd = RenderEpisodeCommand(
        topic_key=TopicKey.WEEKLY_TR_EV_TARIFF,
        locale=Locale.TR,
        title="Weekly TR EV & Charging Briefing",
        subtitle="DEC-7 OSS",
        voice_wav_path=str(voice_wav),
        mandate_id="mandate-den66-01",
        idempotency_key="idem-main-tr-001",
        segments=segments,
        tr_tariff_trigger_active=True,
        dry_run=True,
        traceparent="00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
    )

    job = service.render_episode(cmd)
    assert job.idempotent_replay is False
    assert job.publishing_enabled is False
    assert job.dry_run is True
    assert job.resolution == "1920x1080"
    assert job.target_lufs == -14.0
    assert 3.5 <= job.duration_seconds <= 4.6
    assert Path(job.video_artifact_path).is_file()
    assert Path(job.captions_artifact_path).is_file()
    assert Path(job.thumbnail_artifact_path).is_file()
    assert "EPDK Official Bulletin" or "Global EV" in Path(job.captions_artifact_path).read_text(encoding="utf-8")

    # Idempotent replay within 24h returns identical job without duplicate outbox
    replayed = service.render_episode(cmd)
    assert replayed.idempotent_replay is True
    assert replayed.job_id == job.job_id
    assert len(service.list_outbox_events()) == 1

    # Conflicting payload on same Idempotency-Key -> 409 Conflict
    with pytest.raises(ConflictDomainError):
        service.render_episode(
            RenderEpisodeCommand(
                topic_key=TopicKey.WEEKLY_GLOBAL_EV,
                locale=Locale.GLOBAL,
                title="Different Episode Title",
                voice_wav_path=str(voice_wav),
                mandate_id="mandate-den66-01",
                idempotency_key="idem-main-tr-001",
                segments=segments,
            )
        )

    # Cut 9:16 vertical Short & 1:1 square Short from main 16:9 MP4
    vertical_short = service.cut_short_from_main(
        CutShortCommand(
            source_main_job_id=job.job_id,
            aspect_ratio=ShortAspectRatio.VERTICAL_9_16,
            start_seconds=0.5,
            duration_seconds=2.0,
            title="Vertical 9:16 EV Highlight",
            caption_overlay="EV battery surge in 2 seconds",
            mandate_id="mandate-den66-01",
            idempotency_key="test_short_one",
        )
    )
    assert vertical_short.resolution == "1080x1920"
    assert vertical_short.source_main_job_id == job.job_id
    assert Path(vertical_short.video_artifact_path).is_file()

    square_short = service.cut_short_from_main(
        CutShortCommand(
            source_main_job_id=job.job_id,
            aspect_ratio=ShortAspectRatio.SQUARE_1_1,
            start_seconds=1.0,
            duration_seconds=2.0,
            title="Square 1:1 X Clip",
            mandate_id="mandate-den66-01",
            idempotency_key="test_short_two",
        )
    )
    assert square_short.resolution == "1080x1080"

    events = service.list_outbox_events()
    assert len(events) == 3
    assert all(ev.ce_type == "den.media.video.rendered.v1" for ev in events)
    assert events[0].traceparent == "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    assert events[0].mandateid == "mandate-den66-01"

    # After 24h expiry, same Idempotency-Key can execute fresh render
    clock.current = clock.current + timedelta(hours=25)
    fresh_after_ttl = service.render_episode(cmd)
    assert fresh_after_ttl.idempotent_replay is False
    assert fresh_after_ttl.job_id != job.job_id


def test_negative_paths_missing_voice_missing_source_job_and_out_of_bounds_window(tmp_path: Path) -> None:
    service, _ = _make_service(tmp_path)
    seg = StoryboardSegment(title="S1", caption="C1", start_seconds=0.0, end_seconds=2.0)

    with pytest.raises(SemanticValidationDomainError, match="does not exist"):
        service.render_episode(
            RenderEpisodeCommand(
                topic_key=TopicKey.WEEKLY_GLOBAL_EV,
                locale=Locale.GLOBAL,
                title="Missing Voice",
                voice_wav_path=str(tmp_path / "missing.wav"),
                mandate_id="mandate-1",
                idempotency_key="idem-missing-voice",
                segments=(seg,),
            )
        )

    with pytest.raises(NotFoundDomainError):
        service.get_job("ren-nonexistent")

    with pytest.raises(NotFoundDomainError):
        service.cut_short_from_main(
            CutShortCommand(
                source_main_job_id="ren-nonexistent",
                aspect_ratio=ShortAspectRatio.VERTICAL_9_16,
                start_seconds=0.0,
                duration_seconds=2.0,
                title="Missing Source",
                mandate_id="mandate-1",
                idempotency_key="idem-missing-src",
            )
        )

    voice_wav = tmp_path / "voice2.wav"
    _create_sine_wav(voice_wav, seconds=2.0)
    main_job = service.render_episode(
        RenderEpisodeCommand(
            topic_key=TopicKey.WEEKLY_GLOBAL_EV,
            locale=Locale.GLOBAL,
            title="Short Window Test",
            voice_wav_path=str(voice_wav),
            mandate_id="mandate-1",
            idempotency_key="idem-window-main",
            segments=(seg,),
        )
    )

    with pytest.raises(SemanticValidationDomainError, match="exceeds source"):
        service.cut_short_from_main(
            CutShortCommand(
                source_main_job_id=main_job.job_id,
                aspect_ratio=ShortAspectRatio.SQUARE_1_1,
                start_seconds=1.5,
                duration_seconds=3.0,
                title="Window Too Far",
                mandate_id="mandate-1",
                idempotency_key="idem-window-oob",
            )
        )
