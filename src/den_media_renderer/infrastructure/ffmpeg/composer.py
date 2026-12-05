"""Subprocess ffmpeg / ffprobe composition and -14 LUFS normalization adapter."""

from __future__ import annotations

import logging
from pathlib import Path
import shutil
import subprocess

from ...domain import (
    RenderFormat,
    SemanticValidationDomainError,
    StoryboardSegment,
    VisualBundle,
    resolution_for_format,
)

LOGGER = logging.getLogger(__name__)


def _run_tool(cmd: list[str]) -> str:
    proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        tool_name = Path(cmd[0]).name
        LOGGER.warning("Media tool %s exited with %s: %s", tool_name, proc.returncode, proc.stderr[-600:])
        raise SemanticValidationDomainError(
            f"Media tool {tool_name} failed with exit code {proc.returncode}.",
            code="ffmpeg_execution_failed",
        )
    return proc.stdout.strip()


class FfmpegMediaComposer:
    def __init__(
        self,
        *,
        ffmpeg_bin: str | None = None,
        ffprobe_bin: str | None = None,
        video_encoder: str = "libx264",
        fps: int = 24,
        preset: str = "veryfast",
    ) -> None:
        self._ffmpeg = ffmpeg_bin or shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
        self._ffprobe = ffprobe_bin or shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
        self._video_encoder = video_encoder
        self._fps = fps
        self._preset = preset
        self._cached_version: str | None = None

    def ffmpeg_version(self) -> str:
        if self._cached_version is None:
            out = _run_tool([self._ffmpeg, "-version"])
            self._cached_version = out.splitlines()[0] if out else "unknown"
        return self._cached_version

    def probe_duration(self, media_path: str) -> float:
        out = _run_tool(
            [
                self._ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                media_path,
            ]
        )
        return float(out)

    def normalize_audio(self, *, voice_wav_path: str, output_wav_path: str, target_lufs: float) -> float:
        cmd = [
            self._ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            voice_wav_path,
            "-af",
            f"loudnorm=I={target_lufs:.1f}:TP=-1.5:LRA=11",
            "-ar",
            "48000",
            "-ac",
            "2",
            output_wav_path,
        ]
        _run_tool(cmd)
        return self.probe_duration(output_wav_path)

    def compose_episode(
        self,
        *,
        normalized_wav_path: str,
        visuals: VisualBundle,
        segments: tuple[StoryboardSegment, ...],
        output_mp4_path: str,
        fmt: RenderFormat,
    ) -> tuple[float, str]:
        out_path = Path(output_mp4_path)
        concat_path = out_path.parent / "slides.ffconcat"
        lines = ["ffconcat version 1.0"]
        for slide_path, seg in zip(visuals.slide_paths, segments, strict=True):
            escaped = slide_path.replace("'", "'\\''")
            lines.append(f"file '{escaped}'")
            lines.append(f"duration {seg.duration_seconds:.3f}")
        last_escaped = visuals.slide_paths[-1].replace("'", "'\\''")
        lines.append(f"file '{last_escaped}'")
        concat_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        overlay_png = visuals.overlay_paths[0]
        _, width, height = resolution_for_format(fmt)
        cmd = [
            self._ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_path),
            "-i",
            overlay_png,
            "-i",
            normalized_wav_path,
            "-filter_complex",
            f"[0:v]scale={width}:{height},fps={self._fps}[bg];[bg][1:v]overlay=0:0,format=yuv420p[v]",
            "-map",
            "[v]",
            "-map",
            "2:a",
            "-c:v",
            self._video_encoder,
        ]
        if self._video_encoder == "libx264":
            cmd.extend(["-preset", self._preset, "-crf", "23"])
        cmd.extend(
            [
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                "-shortest",
                str(out_path),
            ]
        )
        _run_tool(cmd)
        return self.probe_duration(str(out_path)), self._video_encoder

    def cut_short(
        self,
        *,
        source_mp4_path: str,
        overlay_png_path: str,
        output_mp4_path: str,
        start_seconds: float,
        duration_seconds: float,
        fmt: RenderFormat,
        target_lufs: float,
    ) -> tuple[float, str]:
        _, width, height = resolution_for_format(fmt)
        vf = (
            f"[0:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},fps={self._fps}[cropped];"
            f"[cropped][1:v]overlay=0:0,format=yuv420p[v]"
        )
        cmd = [
            self._ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{start_seconds:.3f}",
            "-t",
            f"{duration_seconds:.3f}",
            "-i",
            source_mp4_path,
            "-i",
            overlay_png_path,
            "-filter_complex",
            vf,
            "-map",
            "[v]",
            "-map",
            "0:a",
            "-af",
            f"loudnorm=I={target_lufs:.1f}:TP=-1.5:LRA=11",
            "-c:v",
            self._video_encoder,
        ]
        if self._video_encoder == "libx264":
            cmd.extend(["-preset", self._preset, "-crf", "23"])
        cmd.extend(
            [
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                "-shortest",
                output_mp4_path,
            ]
        )
        _run_tool(cmd)
        return self.probe_duration(output_mp4_path), self._video_encoder
