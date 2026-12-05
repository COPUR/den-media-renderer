"""Domain boundary, invariants, OpenAPI 3.1 (Draft 2020-12), AsyncAPI 3.0 & ASP manifest tests."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
import yaml

from den_media_renderer.domain import (
    MAX_SHORT_DURATION_SECONDS,
    CutShortCommand,
    ForbiddenDomainError,
    Locale,
    RenderEpisodeCommand,
    SemanticValidationDomainError,
    ShortAspectRatio,
    StoryboardSegment,
    TopicKey,
    ValidationDomainError,
    ensure_valid_traceparent,
    validate_safe_file_path,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_domain_has_zero_framework_imports() -> None:
    forbidden = ("fastapi", "pydantic", "uvicorn", "PIL", "sqlite3", "subprocess", "httpx")
    domain_dir = REPO_ROOT / "src" / "den_media_renderer" / "domain"
    for py_file in domain_dir.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module]
            for mod in modules:
                assert not any(mod == bad or mod.startswith(f"{bad}.") for bad in forbidden), (
                    f"Forbidden framework import '{mod}' in domain file {py_file}"
                )


def test_contracts_satisfy_openapi_31_asyncapi_30_and_in_repo_manifest() -> None:
    openapi_text = (REPO_ROOT / "contracts" / "openapi.yaml").read_text(encoding="utf-8")
    assert "nullable:" not in openapi_text
    openapi = yaml.safe_load(openapi_text)
    assert openapi["openapi"] == "3.1.0"
    assert openapi["jsonSchemaDialect"] == "https://json-schema.org/draft/2020-12/schema"
    assert "/api/v1/renders" in openapi["paths"]
    assert "/api/v1/renders/shorts" in openapi["paths"]
    outbox_payload_ref = openapi["components"]["schemas"]["OutboxEventView"]["properties"]["payload"]
    assert outbox_payload_ref == {"$ref": "#/components/schemas/MediaVideoRenderedPayload"}
    assert openapi["components"]["schemas"]["MediaVideoRenderedPayload"]["additionalProperties"] is False
    for code in ("400", "401", "403", "404", "409", "422"):
        assert code in openapi["paths"]["/api/v1/renders/shorts"]["post"]["responses"]
    for code in ("400", "401", "403", "404"):
        assert code in openapi["paths"]["/api/v1/renders/{jobId}"]["get"]["responses"]
    for code in ("401", "403"):
        assert code in openapi["paths"]["/api/v1/outbox/events"]["get"]["responses"]

    asyncapi = yaml.safe_load((REPO_ROOT / "contracts" / "asyncapi.yaml").read_text(encoding="utf-8"))
    assert asyncapi["asyncapi"] == "3.0.0"
    channel = asyncapi["channels"]["mediaVideoRendered"]
    assert channel["address"] == "den.media.video.rendered.v1"
    assert "CloudEventHeaders" not in asyncapi["components"]["messages"]
    headers = asyncapi["components"]["schemas"]["CloudEventHeaders"]
    assert asyncapi["components"]["messages"]["MediaVideoRendered"]["headers"] == {
        "$ref": "#/components/schemas/CloudEventHeaders"
    }
    assert headers["additionalProperties"] is False
    assert set(headers["required"]) >= {
        "ce_id",
        "ce_type",
        "ce_specversion",
        "ce_source",
        "ce_time",
        "traceparent",
        "mandateid",
    }

    manifest = yaml.safe_load((REPO_ROOT / "api-manifest.yaml").read_text(encoding="utf-8"))
    assert manifest["metadata"]["registeredExternally"] is False
    assert manifest["spec"]["formats"]["shorts"]["maxDurationSeconds"] == 180
    assert set(manifest["spec"]["formats"]["shorts"]["allowedAspects"]) == {"9:16", "1:1"}


def test_domain_rejects_short_over_180s_inactive_tr_trigger_and_traversal(tmp_path: Path) -> None:
    with pytest.raises(SemanticValidationDomainError, match="180"):
        CutShortCommand(
            source_main_job_id="ren-123456",
            aspect_ratio=ShortAspectRatio.VERTICAL_9_16,
            start_seconds=0.0,
            duration_seconds=MAX_SHORT_DURATION_SECONDS + 1.0,
            title="Too Long Short",
            mandate_id="mandate-1",
            idempotency_key="idem-short-too-long",
        ).validate()

    seg = StoryboardSegment(title="EV Update", caption="Caption text", start_seconds=0.0, end_seconds=10.0)
    with pytest.raises(SemanticValidationDomainError, match="weekly-tr-ev-tariff"):
        RenderEpisodeCommand(
            topic_key=TopicKey.WEEKLY_TR_EV_TARIFF,
            locale=Locale.TR,
            title="TR EV Tariff Special",
            voice_wav_path="/tmp/voice.wav",
            mandate_id="mandate-1",
            idempotency_key="idem-tr-inactive",
            segments=(seg,),
            tr_tariff_trigger_active=False,
        ).validate()

    with pytest.raises(ValidationDomainError, match="traversal"):
        RenderEpisodeCommand(
            topic_key=TopicKey.WEEKLY_GLOBAL_EV,
            locale=Locale.GLOBAL,
            title="Global EV",
            voice_wav_path="../secret/voice.wav",
            mandate_id="mandate-1",
            idempotency_key="idem-traversal-1",
            segments=(seg,),
        ).validate()

    with pytest.raises(ValidationDomainError, match="128"):
        RenderEpisodeCommand(
            topic_key=TopicKey.WEEKLY_GLOBAL_EV,
            locale=Locale.GLOBAL,
            title="Global EV",
            voice_wav_path=str(tmp_path / "ok.wav"),
            mandate_id="mandate-1",
            idempotency_key="k" * 129,
            segments=(seg,),
        ).validate()

    safe_root = tmp_path / "inputs"
    safe_root.mkdir()
    outside_file = tmp_path / "outside.wav"
    outside_file.write_bytes(b"data")
    with pytest.raises(ForbiddenDomainError, match="outside"):
        validate_safe_file_path(str(outside_file), "voiceWavPath", allowed_roots=(safe_root,))


def test_traceparent_generates_when_absent_and_rejects_malformed_or_zero_inputs() -> None:
    generated = ensure_valid_traceparent(None)
    assert generated.startswith("00-")
    parts = generated.split("-")
    assert len(parts) == 4
    assert parts[1] != "0" * 32
    assert parts[2] != "0" * 16

    zero_trace = "00-" + ("0" * 32) + "-" + ("0" * 16) + "-01"
    with pytest.raises(ValidationDomainError, match="traceparent"):
        ensure_valid_traceparent(zero_trace)
    with pytest.raises(ValidationDomainError, match="traceparent"):
        ensure_valid_traceparent("not-a-valid-traceparent")
