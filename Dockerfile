FROM python:3.13.18-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEN_MEDIA_PORT=8095 \
    DEN_RENDER_DRY_RUN_DEFAULT=true \
    DEN_PUBLISHING_ENABLED=false

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg=7:5.1.6-0+deb12u1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system den \
    && useradd --system --gid den --create-home den

WORKDIR /app

COPY pyproject.toml requirements.txt ./
RUN pip install --no-cache-dir --require-hashes=false -r requirements.txt

COPY src ./src
COPY contracts ./contracts
COPY api-manifest.yaml ./api-manifest.yaml
RUN pip install --no-cache-dir --no-deps . \
    && mkdir -p /var/lib/den-media-renderer \
    && chown -R den:den /app /var/lib/den-media-renderer

USER den

EXPOSE 8095

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8095/health', timeout=3)"

CMD ["uvicorn", "den_media_renderer.infrastructure.web.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8095"]
