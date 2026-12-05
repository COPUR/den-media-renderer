"""HTTP FastAPI endpoint, fail-closed server-side auth scopes, Idempotency-Key, ProblemDetails & OpenAPI parity tests."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

from fastapi.testclient import TestClient
import jsonschema
import pytest
import yaml

from den_media_renderer.application import MediaRenderService
from den_media_renderer.infrastructure.ffmpeg import FfmpegMediaComposer
from den_media_renderer.infrastructure.persistence import SqliteRenderUnitOfWork, SystemClock
from den_media_renderer.infrastructure.visuals import PillowVisualRenderer
from den_media_renderer.infrastructure.web import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]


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


def _validate_openapi_response(path: str, method: str, status_code: int, body: object) -> None:
    openapi = yaml.safe_load((REPO_ROOT / "contracts" / "openapi.yaml").read_text(encoding="utf-8"))
    op = openapi["paths"][path][method.lower()]
    resp_spec = op["responses"][str(status_code)]
    content = resp_spec["content"]
    media = "application/problem+json" if "application/problem+json" in content else "application/json"
    schema = content[media]["schema"]

    def _resolve(node: object) -> object:
        if isinstance(node, dict):
            if "$ref" in node:
                ref = str(node["$ref"])
                assert ref.startswith("#/components/schemas/")
                name = ref.removeprefix("#/components/schemas/")
                return _resolve(openapi["components"]["schemas"][name])
            return {k: _resolve(v) for k, v in node.items()}
        if isinstance(node, list):
            return [_resolve(item) for item in node]
        return node

    resolved_schema = _resolve(schema)
    jsonschema.Draft202012Validator(resolved_schema, format_checker=jsonschema.FormatChecker()).validate(body)


def _client(
    tmp_path: Path,
    *,
    token_scopes: dict[str, set[str]] | None = None,
    api_token: str | None = None,
    allowed_audio_roots: tuple[Path, ...] | None = None,
) -> TestClient:
    inputs_dir = tmp_path / "inputs"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    composer = FfmpegMediaComposer(video_encoder="libx264", fps=12, preset="ultrafast")
    roots = allowed_audio_roots if allowed_audio_roots is not None else (inputs_dir,)
    service = MediaRenderService(
        work_root=tmp_path / "work",
        visuals=PillowVisualRenderer(),
        audio=composer,
        composer=composer,
        uow=SqliteRenderUnitOfWork(tmp_path / "http.sqlite3"),
        clock=SystemClock(),
        allowed_audio_roots=roots,
    )
    resolved_scopes = (
        token_scopes
        if token_scopes is not None
        else {
            "test-den-media-token": {"media:render", "media:read"},
            "read-only-token": {"media:read"},
            "no-scope-token": set(),
        }
    )
    app = create_app(
        service=service,
        composer=composer,
        api_token=api_token,
        token_scopes=None if api_token is not None else resolved_scopes,
        allowed_audio_roots=roots,
    )
    return TestClient(app)


def test_http_auth_fail_closed_scopes_boundary_422_containment_and_openapi_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(tmp_path)
    voice_wav = tmp_path / "inputs" / "http_voice.wav"
    _make_wav(voice_wav)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["publishingEnabled"] is False
    _validate_openapi_response("/health", "get", 200, health.json())

    # 1. Fail-closed 401 checks
    unauth = client.get("/api/v1/outbox/events")
    assert unauth.status_code == 401
    assert unauth.headers["content-type"].startswith("application/problem+json")
    _validate_openapi_response("/api/v1/outbox/events", "get", 401, unauth.json())

    bad_token = client.get("/api/v1/outbox/events", headers={"Authorization": "Bearer wrong"})
    assert bad_token.status_code == 401
    _validate_openapi_response("/api/v1/outbox/events", "get", 401, bad_token.json())

    # 2. Fail-closed 403 checks: server-side scope mapping ONLY (forged X-DEN-Scopes ignored)
    forged_scope_on_read_token = client.post(
        "/api/v1/renders",
        headers={
            "Authorization": "Bearer read-only-token",
            "X-DEN-Scopes": "media:render media:read",
            "Idempotency-Key": "idem-http-403-1",
        },
        json={},
    )
    assert forged_scope_on_read_token.status_code == 403
    assert forged_scope_on_read_token.json()["code"] == "insufficient_scope"
    _validate_openapi_response("/api/v1/renders", "post", 403, forged_scope_on_read_token.json())

    forged_scope_on_empty_token = client.get(
        "/api/v1/outbox/events",
        headers={
            "Authorization": "Bearer no-scope-token",
            "X-DEN-Scopes": "media:read",
        },
    )
    assert forged_scope_on_empty_token.status_code == 403
    assert forged_scope_on_empty_token.json()["code"] == "insufficient_scope"
    _validate_openapi_response("/api/v1/outbox/events", "get", 403, forged_scope_on_empty_token.json())

    # Env DEN_RENDERER_API_TOKEN without DEN_RENDERER_API_SCOPES also fails closed (403)
    monkeypatch.setenv("DEN_RENDERER_API_TOKEN", "env-token-no-scopes")
    monkeypatch.delenv("DEN_RENDERER_API_SCOPES", raising=False)
    monkeypatch.delenv("DEN_RENDERER_TOKEN_SCOPES", raising=False)
    env_app = create_app(
        service=MediaRenderService(
            work_root=tmp_path / "env_work",
            visuals=PillowVisualRenderer(),
            audio=FfmpegMediaComposer(),
            composer=FfmpegMediaComposer(),
            uow=SqliteRenderUnitOfWork(tmp_path / "env.sqlite3"),
            clock=SystemClock(),
        ),
    )
    env_res = TestClient(env_app).get(
        "/api/v1/outbox/events",
        headers={"Authorization": "Bearer env-token-no-scopes", "X-DEN-Scopes": "media:read"},
    )
    assert env_res.status_code == 403
    assert env_res.json()["code"] == "insufficient_scope"

    # Env DEN_RENDERER_TOKEN_SCOPES JSON map + DEN_ALLOWED_AUDIO_ROOTS parsing
    monkeypatch.delenv("DEN_RENDERER_API_TOKEN", raising=False)
    monkeypatch.setenv("DEN_RENDERER_TOKEN_SCOPES", '{"json-read-tok":["media:read"]}')
    monkeypatch.setenv("DEN_ALLOWED_AUDIO_ROOTS", str(tmp_path / "inputs"))
    monkeypatch.setenv("DEN_MEDIA_WORK_ROOT", str(tmp_path / "json_work"))
    json_env_client = TestClient(create_app())
    assert json_env_client.get("/api/v1/outbox/events", headers={"Authorization": "Bearer json-read-tok"}).status_code == 200
    assert (
        json_env_client.post(
            "/api/v1/renders",
            headers={"Authorization": "Bearer json-read-tok", "Idempotency-Key": "idem-json-403"},
            json={},
        ).status_code
        == 403
    )
    monkeypatch.delenv("DEN_RENDERER_TOKEN_SCOPES", raising=False)
    monkeypatch.delenv("DEN_ALLOWED_AUDIO_ROOTS", raising=False)

    # Unconfigured runtime token -> 401
    unconfigured = _client(tmp_path, token_scopes={})
    assert unconfigured.get("/api/v1/outbox/events", headers={"Authorization": "Bearer any"}).status_code == 401

    auth_headers = {"Authorization": "Bearer test-den-media-token"}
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

    # 3. Missing / out-of-bounds Idempotency-Key and malformed traceparent -> 400 ProblemDetails
    missing_idem = client.post("/api/v1/renders", headers=auth_headers, json=payload)
    assert missing_idem.status_code == 400
    assert missing_idem.headers["content-type"].startswith("application/problem+json")
    _validate_openapi_response("/api/v1/renders", "post", 400, missing_idem.json())

    too_long_idem = client.post(
        "/api/v1/renders",
        headers={**auth_headers, "Idempotency-Key": "k" * 129},
        json=payload,
    )
    assert too_long_idem.status_code == 400
    assert too_long_idem.json()["code"] == "idempotency_key_invalid"
    _validate_openapi_response("/api/v1/renders", "post", 400, too_long_idem.json())

    bad_trace = client.post(
        "/api/v1/renders",
        headers={
            **auth_headers,
            "Idempotency-Key": "idem-bad-trace-01",
            "traceparent": "00-" + ("0" * 32) + "-" + ("0" * 16) + "-01",
        },
        json=payload,
    )
    assert bad_trace.status_code == 400
    assert bad_trace.json()["code"] == "invalid_traceparent"
    _validate_openapi_response("/api/v1/renders", "post", 400, bad_trace.json())

    # 4. Path traversal outside root (403) and '..' segment (400)
    outside_wav = tmp_path / "outside_voice.wav"
    _make_wav(outside_wav)
    outside_res = client.post(
        "/api/v1/renders",
        headers={**auth_headers, "Idempotency-Key": "idem-outside-root-01"},
        json={**payload, "voiceWavPath": str(outside_wav)},
    )
    assert outside_res.status_code == 403
    assert outside_res.json()["code"] == "forbidden_path"
    _validate_openapi_response("/api/v1/renders", "post", 403, outside_res.json())

    dotdot_res = client.post(
        "/api/v1/renders",
        headers={**auth_headers, "Idempotency-Key": "idem-dotdot-01"},
        json={**payload, "voiceWavPath": "../outside_voice.wav"},
    )
    assert dotdot_res.status_code == 400
    assert dotdot_res.json()["code"] == "unsafe_path"
    _validate_openapi_response("/api/v1/renders", "post", 400, dotdot_res.json())

    # 5. HTTP 422 checks (conditional TR trigger inactive + Pydantic extra='forbid' ProblemDetails)
    tr_inactive = client.post(
        "/api/v1/renders",
        headers={**auth_headers, "Idempotency-Key": "idem-tr-inactive-http"},
        json={
            **payload,
            "topicKey": "weekly-tr-ev-tariff",
            "locale": "tr",
            "trTariffTriggerActive": False,
        },
    )
    assert tr_inactive.status_code == 422
    assert tr_inactive.headers["content-type"].startswith("application/problem+json")
    assert tr_inactive.json()["code"] == "tr_tariff_trigger_inactive"
    _validate_openapi_response("/api/v1/renders", "post", 422, tr_inactive.json())

    extra_field = client.post(
        "/api/v1/renders",
        headers={**auth_headers, "Idempotency-Key": "idem-extra-field-01"},
        json={**payload, "unexpectedField": "boom"},
    )
    assert extra_field.status_code == 422
    assert extra_field.headers["content-type"].startswith("application/problem+json")
    _validate_openapi_response("/api/v1/renders", "post", 422, extra_field.json())

    # 6. Sanitized ffmpeg failure (no stderr details leaked)
    corrupt_wav = tmp_path / "inputs" / "bad_http.wav"
    corrupt_wav.write_text("SECRET_TOKEN_OR_PATH", encoding="utf-8")
    corrupt_res = client.post(
        "/api/v1/renders",
        headers={**auth_headers, "Idempotency-Key": "idem-corrupt-http-01"},
        json={**payload, "voiceWavPath": str(corrupt_wav)},
    )
    assert corrupt_res.status_code == 422
    assert corrupt_res.json()["code"] == "ffmpeg_execution_failed"
    assert "SECRET_TOKEN_OR_PATH" not in corrupt_res.json()["detail"]
    assert "bad_http.wav" not in corrupt_res.json()["detail"]
    _validate_openapi_response("/api/v1/renders", "post", 422, corrupt_res.json())

    # 7. Happy path Episode Render (201) + Replay (200) + Conflict (409)
    created = client.post(
        "/api/v1/renders",
        headers={**auth_headers, "Idempotency-Key": "idem-http-main-01"},
        json=payload,
    )
    assert created.status_code == 201
    _validate_openapi_response("/api/v1/renders", "post", 201, created.json())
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
    _validate_openapi_response("/api/v1/renders", "post", 200, replay.json())

    conflict = client.post(
        "/api/v1/renders",
        headers={**auth_headers, "Idempotency-Key": "idem-http-main-01"},
        json={**payload, "title": "Tampered Replay"},
    )
    assert conflict.status_code == 409
    _validate_openapi_response("/api/v1/renders", "post", 409, conflict.json())

    # 8. Shorts endpoint 400/404/422 + OpenAPI parity
    missing_short_idem = client.post(
        "/api/v1/renders/shorts",
        headers=auth_headers,
        json={
            "sourceMainJobId": job_id,
            "aspectRatio": "9:16",
            "startSeconds": 0.0,
            "durationSeconds": 2.0,
            "title": "Short Missing Idem",
            "mandateId": "mandate-http-1",
        },
    )
    assert missing_short_idem.status_code == 400
    _validate_openapi_response("/api/v1/renders/shorts", "post", 400, missing_short_idem.json())

    missing_short_src = client.post(
        "/api/v1/renders/shorts",
        headers={**auth_headers, "Idempotency-Key": "idem-http-short-404"},
        json={
            "sourceMainJobId": "ren-missing-999",
            "aspectRatio": "9:16",
            "startSeconds": 0.0,
            "durationSeconds": 2.0,
            "title": "Short Missing Source",
            "mandateId": "mandate-http-1",
        },
    )
    assert missing_short_src.status_code == 404
    _validate_openapi_response("/api/v1/renders/shorts", "post", 404, missing_short_src.json())

    short_over_180 = client.post(
        "/api/v1/renders/shorts",
        headers={**auth_headers, "Idempotency-Key": "idem-http-short-181"},
        json={
            "sourceMainJobId": job_id,
            "aspectRatio": "9:16",
            "startSeconds": 0.0,
            "durationSeconds": 181.0,
            "title": "Too Long Short HTTP",
            "mandateId": "mandate-http-1",
            "dryRun": True,
        },
    )
    assert short_over_180.status_code == 422
    assert short_over_180.headers["content-type"].startswith("application/problem+json")
    assert short_over_180.json()["code"] == "short_duration_limit_exceeded"
    _validate_openapi_response("/api/v1/renders/shorts", "post", 422, short_over_180.json())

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
    _validate_openapi_response("/api/v1/renders/shorts", "post", 201, short_res.json())

    # 9. GET /renders/{jobId} and GET /outbox/events schema parity
    fetched = client.get(f"/api/v1/renders/{job_id}", headers=auth_headers)
    assert fetched.status_code == 200
    assert fetched.json()["jobId"] == job_id
    _validate_openapi_response("/api/v1/renders/{jobId}", "get", 200, fetched.json())

    missing_job = client.get("/api/v1/renders/ren-does-not-exist", headers=auth_headers)
    assert missing_job.status_code == 404
    _validate_openapi_response("/api/v1/renders/{jobId}", "get", 404, missing_job.json())

    events = client.get("/api/v1/outbox/events", headers=auth_headers)
    assert events.status_code == 200
    assert len(events.json()) == 2
    _validate_openapi_response("/api/v1/outbox/events", "get", 200, events.json())
