"""HTTP FastAPI endpoint, auth (401/403), Idempotency-Key, and ProblemDetails tests."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

from fastapi.testclient import TestClient

from den_media_renderer.application import MediaRenderService
from den_media_renderer.infrastructure.ffmpeg import FfmpegMediaComposer
from den_media_renderer.infrastructure.persistence import SqliteRenderUnitOfWork, SystemClock
from den_media_renderer.infrastructure.visuals import PillowVisualRenderer
from den_media_renderer.infrastructure.web import create_app


def _make_wav(path: Path) -> None:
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
            "sine=frequency=330:sample_rate=48000:duration=3.0",
            str(path),
        ],
        check=True,
    )


def _client(tmp_path: Path, token: str = "test-den-media-token") -> TestClient:
    composer = FfmpegMediaComposer(video_encoder="libx264", fps=12, preset="ultrafast")
    service = MediaRenderService(
        work_root=tmp_path / "work",
        visuals=PillowVisualRenderer(),
        audio=composer,
        composer=composer,
        uow=SqliteRenderUnitOfWork(tmp_path / "http.sqlite3"),
        clock=SystemClock(),
    )
    app = create_app(service=service, composer=composer, api_token=token)
    return TestClient(app)


def test_http_auth_negative_401_403_and_happy_path_episode_short_outbox(tmp_path: Path) -> None:
    client = _client(tmp_path)
    voice_wav = tmp_path / "http_voice.wav"
    _make_wav(voice_wav)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["publishingEnabled"] is False

    # Fail-closed when API token missing/invalid or scope missing
    unauth = client.get("/api/v1/outbox/events")
    assert unauth.status_code == 401
    assert unauth.headers["content-type"].startswith("application/problem+json")

    bad_token = client.get("/api/v1/outbox/events", headers={"Authorization": "Bearer wrong"})
    assert bad_token.status_code == 401

    wrong_scope = client.post(
        "/api/v1/renders",
        headers={
            "Authorization": "Bearer test-den-media-token",
            "X-DEN-Scopes": "media:read",
            "Idempotency-Key": "idem-http-403",
        },
        json={},
    )
    assert wrong_scope.status_code == 403

    # Fail-closed when runtime token itself is unconfigured
    unconfigured = _client(tmp_path, token="")
    assert unconfigured.get("/api/v1/outbox/events", headers={"Authorization": "Bearer any"}).status_code == 401

    auth_headers = {
        "Authorization": "Bearer test-den-media-token",
        "X-DEN-Scopes": "media:render media:read",
    }
    payload = {
        "topicKey": "weekly-global-ev",
        "locale": "global",
        "title": "Global EV Briefing HTTP Test",
        "voiceWavPath": str(voice_wav),
        "mandateId": "mandate-http-1",
        "dryRun": True,
        "segments": [
            {
                "title": "Solid-State Milestone",
                "caption": "Pilot lines scaled in 2026.",
                "startSeconds": 0.0,
                "endSeconds": 3.0,
                "sourceBadge": "EV Tech Wire",
            }
        ],
    }

    missing_idem = client.post("/api/v1/renders", headers=auth_headers, json=payload)
    assert missing_idem.status_code == 400

    created = client.post(
        "/api/v1/renders",
        headers={**auth_headers, "Idempotency-Key": "idem-http-main-01"},
        json=payload,
    )
    assert created.status_code == 201
    job_id = created.json()["jobId"]
    assert created.json()["dryRun"] is True
    assert created.json()["publishingEnabled"] is False

    replay = client.post(
        "/api/v1/renders",
        headers={**auth_headers, "Idempotency-Key": "idem-http-main-01"},
        json=payload,
    )
    assert replay.status_code == 200
    assert replay.json()["idempotentReplay"] is True

    conflict = client.post(
        "/api/v1/renders",
        headers={**auth_headers, "Idempotency-Key": "idem-http-main-01"},
        json={**payload, "title": "Tampered Replay"},
    )
    assert conflict.status_code == 409

    short_res = client.post(
        "/api/v1/renders/shorts",
        headers={**auth_headers, "Idempotency-Key": "idem-http-short-01"},
        json={
            "sourceMainJobId": job_id,
            "aspectRatio": "9:16",
            "startSeconds": 0.0,
            "durationSeconds": 2.0,
            "title": "HTTP Short Clip",
            "mandateId": "mandate-http-1",
            "dryRun": True,
        },
    )
    assert short_res.status_code == 201
    assert short_res.json()["resolution"] == "1080x1920"

    fetched = client.get(f"/api/v1/renders/{job_id}", headers=auth_headers)
    assert fetched.status_code == 200
    assert fetched.json()["jobId"] == job_id

    missing_job = client.get("/api/v1/renders/ren-does-not-exist", headers=auth_headers)
    assert missing_job.status_code == 404

    events = client.get("/api/v1/outbox/events", headers=auth_headers)
    assert events.status_code == 200
    assert len(events.json()) == 2
