"""Transactional SQLite persistence for render jobs, 24h idempotency receipts, and CloudEvents outbox."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading

from ...domain import (
    IdempotencyRecord,
    Locale,
    OutboxEvent,
    RenderFormat,
    RenderJob,
    TopicKey,
)


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class SqliteRenderUnitOfWork:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS render_jobs (
                    job_id TEXT PRIMARY KEY,
                    topic_key TEXT NOT NULL,
                    locale TEXT NOT NULL,
                    format TEXT NOT NULL,
                    aspect_ratio TEXT NOT NULL,
                    resolution TEXT NOT NULL,
                    duration_seconds REAL NOT NULL,
                    target_lufs REAL NOT NULL,
                    video_artifact_path TEXT NOT NULL,
                    captions_artifact_path TEXT NOT NULL,
                    thumbnail_artifact_path TEXT NOT NULL,
                    ffmpeg_version TEXT NOT NULL,
                    video_encoder TEXT NOT NULL,
                    wall_clock_seconds REAL NOT NULL,
                    dry_run INTEGER NOT NULL,
                    mandate_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    publishing_enabled INTEGER NOT NULL,
                    source_main_job_id TEXT
                );
                CREATE TABLE IF NOT EXISTS idempotency_receipts (
                    scope TEXT NOT NULL,
                    key TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    PRIMARY KEY (scope, key)
                );
                CREATE TABLE IF NOT EXISTS outbox_events (
                    ce_id TEXT PRIMARY KEY,
                    ce_type TEXT NOT NULL,
                    ce_specversion TEXT NOT NULL,
                    ce_source TEXT NOT NULL,
                    ce_time TEXT NOT NULL,
                    traceparent TEXT NOT NULL,
                    mandateid TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                """
            )

    def get_job(self, job_id: str) -> RenderJob | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM render_jobs WHERE job_id = ?", (job_id.strip(),)
            ).fetchone()
        if row is None:
            return None
        return RenderJob(
            job_id=row["job_id"],
            topic_key=TopicKey(row["topic_key"]),
            locale=Locale(row["locale"]),
            format=RenderFormat(row["format"]),
            aspect_ratio=row["aspect_ratio"],
            resolution=row["resolution"],
            duration_seconds=float(row["duration_seconds"]),
            target_lufs=float(row["target_lufs"]),
            video_artifact_path=row["video_artifact_path"],
            captions_artifact_path=row["captions_artifact_path"],
            thumbnail_artifact_path=row["thumbnail_artifact_path"],
            ffmpeg_version=row["ffmpeg_version"],
            video_encoder=row["video_encoder"],
            wall_clock_seconds=float(row["wall_clock_seconds"]),
            dry_run=bool(row["dry_run"]),
            mandate_id=row["mandate_id"],
            created_at=datetime.fromisoformat(row["created_at"]),
            publishing_enabled=bool(row["publishing_enabled"]),
            source_main_job_id=row["source_main_job_id"],
            idempotent_replay=False,
        )

    def find_idempotency(self, scope: str, key: str) -> IdempotencyRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM idempotency_receipts WHERE scope = ? AND key = ?", (scope, key)
            ).fetchone()
        if row is None:
            return None
        return IdempotencyRecord(
            scope=row["scope"],
            key=row["key"],
            request_hash=row["request_hash"],
            response_json=row["response_json"],
            created_at=datetime.fromisoformat(row["created_at"]),
            expires_at=datetime.fromisoformat(row["expires_at"]),
        )

    def commit_render(
        self,
        *,
        job: RenderJob,
        outbox_event: OutboxEvent,
        idempotency_record: IdempotencyRecord,
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO render_jobs (
                    job_id, topic_key, locale, format, aspect_ratio, resolution,
                    duration_seconds, target_lufs, video_artifact_path,
                    captions_artifact_path, thumbnail_artifact_path, ffmpeg_version,
                    video_encoder, wall_clock_seconds, dry_run, mandate_id,
                    created_at, publishing_enabled, source_main_job_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.job_id,
                    job.topic_key.value,
                    job.locale.value,
                    job.format.value,
                    job.aspect_ratio,
                    job.resolution,
                    job.duration_seconds,
                    job.target_lufs,
                    job.video_artifact_path,
                    job.captions_artifact_path,
                    job.thumbnail_artifact_path,
                    job.ffmpeg_version,
                    job.video_encoder,
                    job.wall_clock_seconds,
                    int(job.dry_run),
                    job.mandate_id,
                    job.created_at.isoformat(),
                    int(job.publishing_enabled),
                    job.source_main_job_id,
                ),
            )
            self._conn.execute(
                """
                INSERT OR REPLACE INTO idempotency_receipts (
                    scope, key, request_hash, response_json, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    idempotency_record.scope,
                    idempotency_record.key,
                    idempotency_record.request_hash,
                    idempotency_record.response_json,
                    idempotency_record.created_at.isoformat(),
                    idempotency_record.expires_at.isoformat(),
                ),
            )
            self._conn.execute(
                """
                INSERT INTO outbox_events (
                    ce_id, ce_type, ce_specversion, ce_source, ce_time,
                    traceparent, mandateid, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    outbox_event.ce_id,
                    outbox_event.ce_type,
                    outbox_event.ce_specversion,
                    outbox_event.ce_source,
                    outbox_event.ce_time,
                    outbox_event.traceparent,
                    outbox_event.mandateid,
                    json.dumps(outbox_event.payload, sort_keys=True),
                ),
            )

    def list_outbox_events(self) -> list[OutboxEvent]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM outbox_events ORDER BY ce_time ASC").fetchall()
        return [
            OutboxEvent(
                ce_id=row["ce_id"],
                ce_type=row["ce_type"],
                ce_specversion=row["ce_specversion"],
                ce_source=row["ce_source"],
                ce_time=row["ce_time"],
                traceparent=row["traceparent"],
                mandateid=row["mandateid"],
                payload=json.loads(row["payload_json"]),
            )
            for row in rows
        ]
