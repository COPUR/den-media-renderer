# den-media-renderer (`DEN-66` / `DEC-7` / `DEN-69`)

Self-hosted, self-owned open-source video, burned-caption, `-14 LUFS` audio normalization, and vertical/square Shorts rendering sub-product inside the **Daily EV News Agent (`DEN`)** bounded context (`NEWS-13`, `NEWS-15`). Zero paid SaaS video/avatar APIs; dry-run by default (`publishingEnabled: false`).

## 1. Point of View and value pitch

- **Who it serves:** `DEN` weekly editorial automation (`DEN-58`), local voice synthesis (`DEN-65` `Kizagan-TTS-v1.0`), and the owner's review/approval workflow.
- **Problem solved:** Replaces expensive SaaS video/avatar APIs (`DEN-63`) with a deterministic local OSS composition pipeline where voice (`WAV` from `Kizagan-TTS-v1.0`) and visuals (`Pillow` storyboard cards, thumbnails, RGBA caption/title overlays) are produced separately and combined cleanly with Homebrew/Linux `ffmpeg`.
- **Supported weekly formats (per the owner directive, 5 Dec 2026):**
  1. **15-minute `16:9` (`1920x1080`) main episodes:** unconditional `weekly-global-ev` (`global`) and conditional `weekly-tr-ev-tariff` (`tr`, fail-closed unless `trTariffTriggerActive=true` from weekly TR regulation/tariff/charging news).
  2. **YouTube Shorts / Reels / TikTok / X clips cut from main episodes:** strictly `<= 180 seconds` (`3 minutes`), `9:16` vertical (`1080x1920`) or `1:1` square (`1080x1080`).

## 2. Exposed services and contracts

| Service | Interface | Version | Exposure | Spec | ASP Status |
|---|---|---|---|---|---|
| `den-media-renderer` REST API | HTTP / OpenAPI `3.1.0` | `1.0.0` | Internal (`Bearer` token + scope) | [`contracts/openapi.yaml`](contracts/openapi.yaml) | Tracked in [`api-manifest.yaml`](api-manifest.yaml) |
| `den.media.video.rendered.v1` | Event / AsyncAPI `3.0.0` | `1.0.0` | Internal Kafka outbox | [`contracts/asyncapi.yaml`](contracts/asyncapi.yaml) | Tracked in [`api-manifest.yaml`](api-manifest.yaml) |

- **OpenAPI 3.1.0 (`contracts/openapi.yaml`):** Uses JSON Schema `Draft 2020-12` (`type: ["string", "null"]`, zero `nullable`), RFC 9457 `application/problem+json` errors, `Idempotency-Key` 24-hour replay/`409` enforcement, and `dryRun=true` defaults.
- **AsyncAPI 3.0.0 (`contracts/asyncapi.yaml`):** Emits `den.media.video.rendered.v1` with CloudEvents `1.0` headers (`ce_id`, `ce_type`, `ce_specversion`, `ce_source`, `ce_time`, valid non-zero W3C `traceparent`, `mandateid`) and `additionalProperties: false`.

## 3. ASP registration (`Api-Souq-Plus`)

- **Manifest:** [`api-manifest.yaml`](api-manifest.yaml) (`serviceId: den-media-renderer`, `card: DEN-66`, `benchmarkCard: DEN-69`, `decision: DEC-7`).
- **Status:** `registeredExternally: false` (held in-repo during `DEN-66`/`DEN-69` delivery; zero external push to `COPUR/Api-Souq-Plus`).

## 4. Architecture Vision (BDAT)

- **4.1 Business (`business-architect`):** Produces weekly global EV (`15 min`, `16:9`) + conditional TR EV/tariff (`15 min`, `16:9`) episodes plus `<= 180s` `9:16`/`1:1` clips without recurring SaaS render spend (`paidSaasAllowed: false`).
- **4.2 Data (`data-architect`):** Transactional SQLite unit-of-work (`SqliteRenderUnitOfWork`) commits `render_jobs`, 24-hour SHA-256 `idempotency_receipts`, and `outbox_events` atomically in a single ACID commit; large rendered `.mp4`/`.wav`/`.png` artifacts stay out of Git (`.gitignore`).
- **4.3 Application (`application-architect`):** Hexagonal `domain/` (pure Python stdlib, AST-verified zero framework imports), `application/service.py` (`MediaRenderService`), and `infrastructure/` (`PillowVisualRenderer`, `FfmpegMediaComposer`, `SqliteRenderUnitOfWork`, FastAPI `web/app.py`).
- **4.4 Technology (`technology-architect`):**
  - Pinned Python `3.13.18` / `>=3.13,<3.14` (`pyproject.toml` + hash-verified `uv.lock`), pinned container base `python:3.13.18-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3` (`cvedetector-scan` verified `0 CRIT / 0 KEV`) built via `uv export --frozen --no-dev` + `uv pip install --require-hashes` (no dev dependencies in runtime image).
  - Server-side Bearer token-to-scope registry (`DEN_RENDERER_TOKEN_SCOPES` / `DEN_RENDERER_API_TOKEN` + `DEN_RENDERER_API_SCOPES`, fail-closed) and `DEN_ALLOWED_AUDIO_ROOTS` filesystem containment (`is_relative_to`).
  - Local OSS **`ffmpeg version 9.1`** (`libx264`, `h264_videotoolbox`, `aac`, `loudnorm=I=-14:TP=-1.5:LRA=11`, `overlay`, `scale`, `crop`).
  - CI (`.github/workflows/ci.yml`): SHA-pinned GitHub Actions running `uv sync --frozen`, `ruff`, domain AST import gate, `pytest` (`> 85%` coverage gate), `docker build`, and `gitleaks`.

## 5. Domain position, rules, KPIs, and `DEN-69` 5-Minute Capacity Benchmark

- **Domain position & strict boundaries:** Sub-product inside `DEN` (`daily-ev-news-agent` family); zero cross-family runtime coupling; `publishingEnabled` hardcoded `false`; Shorts strictly rejected above `180 s`; `weekly-tr-ev-tariff` rejected fail-closed (`422`) when `trTariffTriggerActive=false`.
- **Measured `DEN-69` Local Dry-Run Benchmark (5 Dec 2026):**
  - **Host:** `Apple M1 Max`, `32 GB` RAM (`34,359,738,368` bytes), `macOS 27.2.1` (`Build 26B131`, `arm64`), Python `3.13.15`, `ffmpeg version 9.1`.
  - **Voice cache verified on disk:** `$HOME/.cache/den-voice-synth/models/Kizagan-TTS-v1.0-a22aac87` (`model.safetensors` `4.58 GB`, `audiovae.pth` `376.95 MB`, `examples/quickstart.wav` `645 KB`, pinned revision `a22aac87ee3d84c3757f06efec5cfa08f426e02b`). *(Note: upstream `Kizagan-TTS-v1.0/inference.py` targets `device="cuda"` with reference `metrics.json` `RTF ~ 0.36` on NVIDIA RTX PRO 6000; `torch`/`voxcpm` is not installed in this macOS renderer venv and belongs to `DEN-65` `den-voice-synth`.)*
  - **Measured `ffmpeg` + `Pillow` 5-Minute (`300 s`, `1920x1080`, `24 fps`, `-14 LUFS`, burned captions + thumbnail) + `45 s` `9:16` Short Cut:**
    - **Portable `libx264`:** `301.042 s` main `16:9` render in **`39.677 s`** + `45.0 s` `9:16` Short cut in **`3.456 s`** (**`43.133 s`** total composition).
    - **Hardware `h264_videotoolbox`:** `300.708 s` main `16:9` render in **`32.235 s`** + `45.0 s` `9:16` Short cut in **`4.842 s`** (**`37.077 s`** total composition).
  - **Decision Outcome (`< 1 hour` rule):** Local video + audio normalization + Shorts composition runs in **~0.6–0.7 minutes** (`< 1 minute`, leaving >59 minutes of headroom under the `1 hour` threshold even after `DEN-65` Kizagan-TTS synthesis time). **Recommendation: STAY LOCAL-ONLY (`DEC-7`, zero paid SaaS spend).**
