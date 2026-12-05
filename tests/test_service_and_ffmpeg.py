"""Integration & unit tests for MediaRenderService, Pillow visuals, real ffmpeg composition, idempotency, and outbox."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import subprocess

import jsonschema
import pytest
import yaml

from den_media_renderer.application import MediaRenderService
from den_media_renderer.domain import (
    ConflictDomainError,
    CutShortCommand,
    ForbiddenDomainError,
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

REPO_ROOT = Path(__file__).resolve().parents[1]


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


def _make_service(
    tmp_path: Path, *, allowed_audio_roots: tuple[Path, ...] | None = None
) -> tuple[MediaRenderService, AdjustableClock]:
    clock = AdjustableClock(datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc))
    composer = FfmpegMediaComposer(video_encoder="libx264", fps=12, preset="ultrafast")
    service = MediaRenderService(
        work_root=tmp_path / "work",
        visuals=PillowVisualRenderer(),
        audio=composer,
        composer=composer,
        uow=SqliteRenderUnitOfWork(tmp_path / "den.sqlite3"),
        clock=clock,
        allowed_audio_roots=allowed_audio_roots if allowed_audio_roots is not None else (tmp_path,),
    )
    return service, clock


def _validate_asyncapi_event(headers: dict[str, object], payload: dict[str, object]) -> None:
    asyncapi = yaml.safe_load((REPO_ROOT / "contracts" / "asyncapi.yaml").read_text(encoding="utf-8"))
    headers_schema = asyncapi["components"]["schemas"]["CloudEventHeaders"]
    payload_schema = asyncapi["components"]["messages"]["MediaVideoRendered"]["payload"]
    checker = jsonschema.FormatChecker()
    jsonschema.Draft202012Validator(headers_schema, format_checker=checker).validate(headers)
    jsonschema.Draft202012Validator(payload_schema, format_checker=checker).validate(payload)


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
    assert "EPDK Official Bulletin" in Path(job.captions_artifact_path).read_text(encoding="utf-8") or (
        "Turkey EV battery incentives" in Path(job.captions_artifact_path).read_text(encoding="utf-8")
    )

    replayed = service.render_episode(cmd)
    assert replayed.idempotent_replay is True
    assert replayed.job_id == job.job_id
    assert len(service.list_outbox_events()) == 1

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
    for ev in events:
        _validate_asyncapi_event(
            {
                "ce_id": ev.ce_id,
                "ce_type": ev.ce_type,
                "ce_specversion": ev.ce_specversion,
                "ce_source": ev.ce_source,
                "ce_time": ev.ce_time,
                "traceparent": ev.traceparent,
                "mandateid": ev.mandateid,
            },
            ev.payload,
        )

    assert events[0].traceparent == "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    assert events[0].mandateid == "mandate-den66-01"

    clock.current = clock.current + timedelta(hours=25)
    fresh_after_ttl = service.render_episode(cmd)
    assert fresh_after_ttl.idempotent_replay is False
    assert fresh_after_ttl.job_id != job.job_id


def test_negative_paths_containment_ffmpeg_sanitization_and_out_of_bounds_window(tmp_path: Path) -> None:
    allowed_dir = tmp_path / "inputs"
    allowed_dir.mkdir(parents=True)
    service, _ = _make_service(tmp_path, allowed_audio_roots=(allowed_dir,))
    seg = StoryboardSegment(title="S1", caption="C1", start_seconds=0.0, end_seconds=2.0)

    # Path outside allowed_audio_roots rejected with 403 ForbiddenDomainError
    outside_wav = tmp_path / "outside.wav"
    _create_sine_wav(outside_wav, seconds=1.0)
    with pytest.raises(ForbiddenDomainError, match="outside"):
        service.render_episode(
            RenderEpisodeCommand(
                topic_key=TopicKey.WEEKLY_GLOBAL_EV,
                locale=Locale.GLOBAL,
                title="Outside Voice",
                voice_wav_path=str(outside_wav),
                mandate_id="mandate-1",
                idempotency_key="idem-outside-voice",
                segments=(seg,),
            )
        )

    # Missing file inside allowed_audio_roots does not reflect full path
    with pytest.raises(SemanticValidationDomainError, match="not found"):
        service.render_episode(
            RenderEpisodeCommand(
                topic_key=TopicKey.WEEKLY_GLOBAL_EV,
                locale=Locale.GLOBAL,
                title="Missing Voice",
                voice_wav_path=str(allowed_dir / "missing.wav"),
                mandate_id="mandate-1",
                idempotency_key="idem-missing-voice",
                segments=(seg,),
            )
        )

    # Corrupt audio inside allowed_audio_roots triggers ffmpeg error WITHOUT stderr leakage
    corrupt_wav = allowed_dir / "corrupt.wav"
    corrupt_wav.write_text("SECRET_STDERR_MARKER_DO_NOT_LEAK", encoding="utf-8")
    with pytest.raises(SemanticValidationDomainError) as exc_info:
        service.render_episode(
            RenderEpisodeCommand(
                topic_key=TopicKey.WEEKLY_GLOBAL_EV,
                locale=Locale.GLOBAL,
                title="Corrupt Voice",
                voice_wav_path=str(corrupt_wav),
                mandate_id="mandate-1",
                idempotency_key="idem-corrupt-voice",
                segments=(seg,),
            )
        )
    assert exc_info.value.code == "ffmpeg_execution_failed"
    assert "corrupt.wav" not in exc_info.value.message
    assert "Invalid data" not in exc_info.value.message
    assert "SECRET_STDERR_MARKER" not in exc_info.value.message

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

    voice_wav = allowed_dir / "voice2.wav"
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
