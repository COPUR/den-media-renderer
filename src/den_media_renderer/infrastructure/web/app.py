"""FastAPI REST adapter with fail-closed bearer/scope auth, Idempotency-Key, and RFC 9457 ProblemDetails."""

import hmac
import os
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ...application import MediaRenderService
from ...domain import (
    CutShortCommand,
    Locale,
    MediaDomainError,
    RenderEpisodeCommand,
    RenderJob,
    ShortAspectRatio,
    StoryboardSegment,
    TopicKey,
    UnauthorizedDomainError,
)
from ..ffmpeg import FfmpegMediaComposer
from ..persistence import SqliteRenderUnitOfWork, SystemClock
from ..visuals import PillowVisualRenderer


class StoryboardSegmentSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=160)
    caption: str = Field(min_length=1, max_length=500)
    start_seconds: float = Field(alias="startSeconds", ge=0)
    end_seconds: float = Field(alias="endSeconds", gt=0)
    source_badge: str | None = Field(default=None, alias="sourceBadge")


class RenderEpisodeHttpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    topic_key: TopicKey = Field(alias="topicKey")
    locale: Locale
    title: str = Field(min_length=3, max_length=180)
    subtitle: str | None = None
    voice_wav_path: str = Field(alias="voiceWavPath", min_length=3)
    mandate_id: str = Field(alias="mandateId", min_length=3, max_length=128)
    tr_tariff_trigger_active: bool = Field(default=False, alias="trTariffTriggerActive")
    dry_run: bool = Field(default=True, alias="dryRun")
    segments: list[StoryboardSegmentSchema] = Field(min_length=1, max_length=120)


class CutShortHttpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    source_main_job_id: str = Field(alias="sourceMainJobId", min_length=6, max_length=128)
    aspect_ratio: ShortAspectRatio = Field(alias="aspectRatio")
    start_seconds: float = Field(alias="startSeconds", ge=0)
    duration_seconds: float = Field(alias="durationSeconds", gt=0, le=180)
    title: str = Field(min_length=3, max_length=160)
    caption_overlay: str | None = Field(default=None, alias="captionOverlay")
    mandate_id: str = Field(alias="mandateId", min_length=3, max_length=128)
    dry_run: bool = Field(default=True, alias="dryRun")


class RenderJobHttpView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    jobId: str
    topicKey: str
    locale: str
    format: str
    aspectRatio: str
    resolution: str
    durationSeconds: float
    targetLufs: float
    videoArtifactPath: str
    captionsArtifactPath: str
    thumbnailArtifactPath: str
    sourceMainJobId: str | None
    ffmpegVersion: str
    videoEncoder: str
    wallClockSeconds: float
    dryRun: bool
    publishingEnabled: bool
    mandateId: str
    createdAt: str
    idempotentReplay: bool

    @classmethod
    def from_domain(cls, job: RenderJob) -> "RenderJobHttpView":
        return cls(
            jobId=job.job_id,
            topicKey=job.topic_key.value,
            locale=job.locale.value,
            format=job.format.value,
            aspectRatio=job.aspect_ratio,
            resolution=job.resolution,
            durationSeconds=job.duration_seconds,
            targetLufs=job.target_lufs,
            videoArtifactPath=job.video_artifact_path,
            captionsArtifactPath=job.captions_artifact_path,
            thumbnailArtifactPath=job.thumbnail_artifact_path,
            sourceMainJobId=job.source_main_job_id,
            ffmpegVersion=job.ffmpeg_version,
            videoEncoder=job.video_encoder,
            wallClockSeconds=job.wall_clock_seconds,
            dryRun=job.dry_run,
            publishingEnabled=job.publishing_enabled,
            mandateId=job.mandate_id,
            createdAt=job.created_at.isoformat(),
            idempotentReplay=job.idempotent_replay,
        )


def _problem_response(status_code: int, title: str, detail: str, code: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        media_type="application/problem+json",
        content={
            "type": f"https://den.internal/problems/{code}",
            "title": title,
            "status": status_code,
            "detail": detail,
            "code": code,
        },
    )


def create_app(
    *,
    service: MediaRenderService | None = None,
    composer: FfmpegMediaComposer | None = None,
    api_token: str | None = None,
) -> FastAPI:
    work_root = Path(os.getenv("DEN_MEDIA_WORK_ROOT", "work/renders"))
    db_path = Path(os.getenv("DEN_MEDIA_DB_PATH", str(work_root / "den_media.sqlite3")))
    active_composer = composer or FfmpegMediaComposer(
        video_encoder=os.getenv("DEN_VIDEO_ENCODER", "libx264"),
    )
    active_service = service or MediaRenderService(
        work_root=work_root,
        visuals=PillowVisualRenderer(),
        audio=active_composer,
        composer=active_composer,
        uow=SqliteRenderUnitOfWork(db_path),
        clock=SystemClock(),
    )
    expected_token = api_token if api_token is not None else os.getenv("DEN_RENDERER_API_TOKEN", "")

    app = FastAPI(title="DEN Media Renderer", version="1.0.0")

    @app.exception_handler(MediaDomainError)
    async def domain_error_handler(_request: Request, exc: MediaDomainError) -> JSONResponse:
        return _problem_response(exc.status_code, exc.__class__.__name__, exc.message, exc.code)

    def require_auth(
        required_scope: str,
    ):
        def _dependency(request: Request) -> str:
            authorization = request.headers.get("Authorization")
            x_scopes = request.headers.get("X-DEN-Scopes")
            if not expected_token:
                raise UnauthorizedDomainError(
                    "Renderer runtime token is not configured (fail-closed).",
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    code="auth_not_configured",
                )
            if not authorization or not authorization.startswith("Bearer "):
                raise UnauthorizedDomainError(
                    "Bearer Authorization header is required.",
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    code="unauthorized",
                )
            presented = authorization.removeprefix("Bearer ").strip()
            if not hmac.compare_digest(presented, expected_token):
                raise UnauthorizedDomainError(
                    "Invalid bearer token.",
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    code="invalid_token",
                )
            scopes = {s.strip() for s in (x_scopes or "media:render media:read").split() if s.strip()}
            if required_scope not in scopes:
                raise UnauthorizedDomainError(
                    f"Missing required scope: {required_scope}",
                    status_code=status.HTTP_403_FORBIDDEN,
                    code="insufficient_scope",
                )
            return "authorized-operator"

        return _dependency

    @app.get("/health")
    def get_health() -> dict[str, object]:
        return {
            "status": "ok",
            "ffmpegVersion": active_composer.ffmpeg_version(),
            "publishingEnabled": False,
        }

    @app.post("/api/v1/renders", status_code=status.HTTP_201_CREATED)
    def render_episode(
        body: RenderEpisodeHttpRequest,
        _actor: Annotated[str, Depends(require_auth("media:render"))],
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
        traceparent: Annotated[str | None, Header(alias="traceparent")] = None,
    ) -> JSONResponse:
        if not idempotency_key or not idempotency_key.strip():
            return _problem_response(400, "Missing Header", "Idempotency-Key header is required.", "idempotency_key_required")
        cmd = RenderEpisodeCommand(
            topic_key=body.topic_key,
            locale=body.locale,
            title=body.title,
            subtitle=body.subtitle,
            voice_wav_path=body.voice_wav_path,
            mandate_id=body.mandate_id,
            idempotency_key=idempotency_key,
            segments=tuple(
                StoryboardSegment(
                    title=s.title,
                    caption=s.caption,
                    start_seconds=s.start_seconds,
                    end_seconds=s.end_seconds,
                    source_badge=s.source_badge,
                )
                for s in body.segments
            ),
            tr_tariff_trigger_active=body.tr_tariff_trigger_active,
            dry_run=body.dry_run,
            traceparent=traceparent,
        )
        job = active_service.render_episode(cmd)
        code = status.HTTP_200_OK if job.idempotent_replay else status.HTTP_201_CREATED
        return JSONResponse(status_code=code, content=RenderJobHttpView.from_domain(job).model_dump())

    @app.post("/api/v1/renders/shorts", status_code=status.HTTP_201_CREATED)
    def cut_short(
        body: CutShortHttpRequest,
        _actor: Annotated[str, Depends(require_auth("media:render"))],
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
        traceparent: Annotated[str | None, Header(alias="traceparent")] = None,
    ) -> JSONResponse:
        if not idempotency_key or not idempotency_key.strip():
            return _problem_response(400, "Missing Header", "Idempotency-Key header is required.", "idempotency_key_required")
        cmd = CutShortCommand(
            source_main_job_id=body.source_main_job_id,
            aspect_ratio=body.aspect_ratio,
            start_seconds=body.start_seconds,
            duration_seconds=body.duration_seconds,
            title=body.title,
            caption_overlay=body.caption_overlay,
            mandate_id=body.mandate_id,
            idempotency_key=idempotency_key,
            dry_run=body.dry_run,
            traceparent=traceparent,
        )
        job = active_service.cut_short_from_main(cmd)
        code = status.HTTP_200_OK if job.idempotent_replay else status.HTTP_201_CREATED
        return JSONResponse(status_code=code, content=RenderJobHttpView.from_domain(job).model_dump())

    @app.get("/api/v1/renders/{job_id}")
    def get_render_job(
        job_id: str,
        _actor: Annotated[str, Depends(require_auth("media:read"))],
    ) -> dict[str, object]:
        return RenderJobHttpView.from_domain(active_service.get_job(job_id)).model_dump()

    @app.get("/api/v1/outbox/events")
    def list_outbox_events(
        _actor: Annotated[str, Depends(require_auth("media:read"))],
    ) -> list[dict[str, object]]:
        events = active_service.list_outbox_events()
        return [
            {
                "ce_id": e.ce_id,
                "ce_type": e.ce_type,
                "ce_specversion": e.ce_specversion,
                "ce_source": e.ce_source,
                "ce_time": e.ce_time,
                "traceparent": e.traceparent,
                "mandateid": e.mandateid,
                "payload": e.payload,
            }
            for e in events
        ]

    return app
