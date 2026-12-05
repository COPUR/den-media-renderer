"""Reproducible 5-minute (300 s) dry-run local capacity benchmark for DEN-69."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time

from den_media_renderer.application import MediaRenderService
from den_media_renderer.domain import (
    CutShortCommand,
    Locale,
    RenderEpisodeCommand,
    ShortAspectRatio,
    StoryboardSegment,
    TopicKey,
)
from den_media_renderer.infrastructure.ffmpeg import FfmpegMediaComposer
from den_media_renderer.infrastructure.persistence import SqliteRenderUnitOfWork, SystemClock
from den_media_renderer.infrastructure.visuals import PillowVisualRenderer


DEFAULT_MODEL_DIR = Path(
    os.getenv(
        "DEN_VOICE_SYNTH_MODEL_DIR",
        str(Path.home() / ".cache" / "den-voice-synth" / "models" / "Kizagan-TTS-v1.0-a22aac87"),
    )
).expanduser()
DEFAULT_QUICKSTART_WAV = Path(
    os.getenv(
        "DEN_VOICE_SYNTH_QUICKSTART_WAV",
        str(DEFAULT_MODEL_DIR / "examples" / "quickstart.wav"),
    )
).expanduser()


def _sys_info() -> dict[str, object]:
    brand = "unknown"
    mem_bytes = 0
    if sys.platform == "darwin":
        brand = subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"], text=True).strip()
        mem_bytes = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip())
    return {
        "os": platform.platform(),
        "machine": platform.machine(),
        "chip": brand,
        "ram_gb": round(mem_bytes / (1024**3), 2) if mem_bytes else None,
        "python_version": platform.python_version(),
    }


def _prepare_5min_voice_wav(quickstart_wav: Path, target_wav: Path, target_seconds: float = 300.0) -> float:
    ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    if quickstart_wav.is_file():
        cmd = [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-stream_loop",
            "-1",
            "-i",
            str(quickstart_wav),
            "-t",
            f"{target_seconds:.1f}",
            "-ar",
            "48000",
            "-ac",
            "1",
            str(target_wav),
        ]
    else:
        cmd = [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=220:sample_rate=48000:duration={target_seconds:.1f}",
            "-af",
            "volume=-18dB",
            str(target_wav),
        ]
    started = time.perf_counter()
    subprocess.run(cmd, check=True)
    return round(time.perf_counter() - started, 3)


def run_benchmark(encoder: str = "libx264", duration_seconds: float = 300.0) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="den-bench-") as tmp:
        root = Path(tmp)
        voice_wav = root / "voice_300s_48k.wav"
        voice_prep_s = _prepare_5min_voice_wav(DEFAULT_QUICKSTART_WAV, voice_wav, duration_seconds)

        composer = FfmpegMediaComposer(video_encoder=encoder, fps=24, preset="veryfast")
        visuals = PillowVisualRenderer()
        uow = SqliteRenderUnitOfWork(root / "bench.sqlite3")
        service = MediaRenderService(
            work_root=root / "work",
            visuals=visuals,
            audio=composer,
            composer=composer,
            uow=uow,
            clock=SystemClock(),
            allowed_audio_roots=(root,),
        )

        # Build 10 chapters across 300 seconds (30s each) to reflect weekly EV briefing structure
        chapter_count = 10
        step = duration_seconds / chapter_count
        segments = tuple(
            StoryboardSegment(
                title=f"EV Segment {i + 1}: Charging & Tariff Intelligence",
                caption=f"Chapter {i + 1} weekly EV ecosystem telemetry, battery supply & regulatory summary.",
                start_seconds=round(i * step, 2),
                end_seconds=round((i + 1) * step, 2),
                source_badge="IEA / ICCT / EPDK Verified Feed",
            )
            for i in range(chapter_count)
        )

        main_job = service.render_episode(
            RenderEpisodeCommand(
                topic_key=TopicKey.WEEKLY_GLOBAL_EV,
                locale=Locale.GLOBAL,
                title="DEN Weekly Global EV Briefing (5-Min Capacity Benchmark)",
                subtitle="DEN-69 DRY-RUN",
                voice_wav_path=str(voice_wav),
                mandate_id="mandate-den69-benchmark",
                idempotency_key="bench-main-300s-001",
                segments=segments,
                dry_run=True,
                traceparent="00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
            )
        )

        short_job = service.cut_short_from_main(
            CutShortCommand(
                source_main_job_id=main_job.job_id,
                aspect_ratio=ShortAspectRatio.VERTICAL_9_16,
                start_seconds=10.0,
                duration_seconds=45.0,
                title="Weekly EV Highlight Short (45s 9:16)",
                caption_overlay="9:16 Vertical Short cut from local 16:9 main render",
                mandate_id="mandate-den69-benchmark",
                idempotency_key="bench_short_one",
                dry_run=True,
            )
        )

        model_files_present = {
            "model_safetensors_exists": (DEFAULT_MODEL_DIR / "model.safetensors").is_file(),
            "audiovae_pth_exists": (DEFAULT_MODEL_DIR / "audiovae.pth").is_file(),
            "quickstart_wav_exists": DEFAULT_QUICKSTART_WAV.is_file(),
        }

        return {
            "benchmark_utc": datetime.now(timezone.utc).isoformat(),
            "hardware": _sys_info(),
            "ffmpeg_version": composer.ffmpeg_version(),
            "video_encoder": encoder,
            "model_cache": model_files_present,
            "voice_fixture_prep_seconds": voice_prep_s,
            "main_5min_render": {
                "job_id": main_job.job_id,
                "resolution": main_job.resolution,
                "target_lufs": main_job.target_lufs,
                "measured_duration_seconds": main_job.duration_seconds,
                "wall_clock_seconds": main_job.wall_clock_seconds,
                "dry_run": main_job.dry_run,
                "publishing_enabled": main_job.publishing_enabled,
            },
            "short_45s_9_16_cut": {
                "job_id": short_job.job_id,
                "resolution": short_job.resolution,
                "measured_duration_seconds": short_job.duration_seconds,
                "wall_clock_seconds": short_job.wall_clock_seconds,
            },
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--encoder", default="libx264")
    parser.add_argument("--duration-seconds", type=float, default=300.0)
    args = parser.parse_args()
    result = run_benchmark(encoder=args.encoder, duration_seconds=args.duration_seconds)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
