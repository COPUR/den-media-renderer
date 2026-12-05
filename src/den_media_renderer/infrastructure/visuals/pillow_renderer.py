"""Pillow visual storyboard, burned-caption overlay, thumbnail, and SRT renderer."""

from __future__ import annotations

from pathlib import Path
import textwrap

from PIL import Image, ImageDraw, ImageFont

from ...domain import (
    Locale,
    RenderFormat,
    StoryboardSegment,
    TopicKey,
    VisualBundle,
    resolution_for_format,
)


def _format_srt_timestamp(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hours = ms_total // 3_600_000
    minutes = (ms_total % 3_600_000) // 60_000
    secs = (ms_total % 60_000) // 1000
    millis = ms_total % 1000
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _load_font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    candidates = [
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


class PillowVisualRenderer:
    """Renders broadcast slide PNGs, RGBA title/caption overlays, thumbnails, and SRT captions."""

    def render_storyboard(
        self,
        *,
        job_dir: str,
        title: str,
        subtitle: str | None,
        topic_key: TopicKey,
        locale: Locale,
        fmt: RenderFormat,
        segments: tuple[StoryboardSegment, ...],
    ) -> VisualBundle:
        out_dir = Path(job_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        _, width, height = resolution_for_format(fmt)

        title_font = _load_font(max(24, int(height * 0.044)))
        body_font = _load_font(max(18, int(height * 0.028)))
        badge_font = _load_font(max(14, int(height * 0.020)))

        slide_paths: list[str] = []
        srt_lines: list[str] = []
        total_segments = len(segments)

        for idx, seg in enumerate(segments, start=1):
            img = Image.new("RGB", (width, height), color=(11, 18, 32))
            draw = ImageDraw.Draw(img)

            # Top broadcast header band
            draw.rectangle([(0, 0), (width, int(height * 0.13))], fill=(18, 38, 68))
            header_label = (
                f"DAILY EV NEWS AGENT  |  {topic_key.value.upper()}  |  {locale.value.upper()}  |  "
                f"CHAPTER {idx}/{total_segments}"
            )
            draw.text((int(width * 0.04), int(height * 0.045)), header_label, fill=(96, 211, 148), font=badge_font)

            # Episode title + segment heading
            draw.text(
                (int(width * 0.04), int(height * 0.18)),
                "\n".join(textwrap.wrap(title, width=52)[:2]),
                fill=(241, 245, 249),
                font=title_font,
            )
            draw.text(
                (int(width * 0.04), int(height * 0.34)),
                "\n".join(textwrap.wrap(seg.title, width=60)[:2]),
                fill=(56, 189, 248),
                font=body_font,
            )
            if seg.source_badge:
                draw.rounded_rectangle(
                    [(int(width * 0.04), int(height * 0.48)), (int(width * 0.56), int(height * 0.55))],
                    radius=12,
                    fill=(30, 41, 59),
                    outline=(56, 189, 248),
                    width=2,
                )
                draw.text(
                    (int(width * 0.055), int(height * 0.50)),
                    f"Source: {seg.source_badge[:72]}",
                    fill=(203, 213, 225),
                    font=badge_font,
                )

            # Burned-in high-contrast caption banner (bottom third)
            cap_top = int(height * 0.74)
            draw.rectangle([(int(width * 0.03), cap_top), (int(width * 0.97), int(height * 0.93))], fill=(15, 23, 42))
            draw.rectangle([(int(width * 0.03), cap_top), (int(width * 0.038), int(height * 0.93))], fill=(16, 185, 129))
            wrapped_caption = "\n".join(textwrap.wrap(seg.caption, width=72)[:3])
            draw.text(
                (int(width * 0.055), cap_top + int(height * 0.03)),
                wrapped_caption,
                fill=(255, 255, 255),
                font=body_font,
            )

            slide_path = out_dir / f"slide_{idx:03d}.png"
            img.save(slide_path, format="PNG")
            slide_paths.append(str(slide_path))

            srt_lines.append(
                f"{idx}\n{_format_srt_timestamp(seg.start_seconds)} --> {_format_srt_timestamp(seg.end_seconds)}\n"
                f"{seg.caption.strip()}\n"
            )

        # Transparent RGBA title pill overlay composited by ffmpeg overlay filter
        overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        ov_draw = ImageDraw.Draw(overlay)
        pill_x1 = int(width * 0.74)
        pill_y1 = int(height * 0.03)
        pill_x2 = int(width * 0.97)
        pill_y2 = int(height * 0.095)
        ov_draw.rounded_rectangle([(pill_x1, pill_y1), (pill_x2, pill_y2)], radius=14, fill=(16, 185, 129, 225))
        badge_text = subtitle[:28] if subtitle else "DRY-RUN | -14 LUFS"
        ov_draw.text((pill_x1 + 16, pill_y1 + 14), badge_text, fill=(11, 18, 32, 255), font=badge_font)
        overlay_path = out_dir / "title_overlay.png"
        overlay.save(overlay_path, format="PNG")

        # Broadcast thumbnail PNG
        thumb = Image.new("RGB", (width, height), color=(14, 24, 44))
        t_draw = ImageDraw.Draw(thumb)
        t_draw.rectangle([(0, 0), (width, int(height * 0.16))], fill=(16, 185, 129))
        t_draw.text((int(width * 0.05), int(height * 0.05)), "DAILY EV NEWS AGENT", fill=(11, 18, 32), font=title_font)
        t_draw.text(
            (int(width * 0.05), int(height * 0.30)),
            "\n".join(textwrap.wrap(title, width=38)[:3]),
            fill=(248, 250, 252),
            font=title_font,
        )
        t_draw.text(
            (int(width * 0.05), int(height * 0.76)),
            f"{topic_key.value} ({locale.value}) - OSS Pipeline",
            fill=(148, 163, 184),
            font=body_font,
        )
        thumb_path = out_dir / "thumbnail.png"
        thumb.save(thumb_path, format="PNG")

        srt_path = out_dir / "captions.srt"
        srt_path.write_text("\n".join(srt_lines), encoding="utf-8")

        return VisualBundle(
            slide_paths=tuple(slide_paths),
            overlay_paths=(str(overlay_path),),
            thumbnail_path=str(thumb_path),
            srt_path=str(srt_path),
        )

    def render_short_overlay(
        self,
        *,
        job_dir: str,
        title: str,
        caption_overlay: str | None,
        fmt: RenderFormat,
        duration_seconds: float,
    ) -> tuple[str, str, str]:
        out_dir = Path(job_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        _, width, height = resolution_for_format(fmt)

        title_font = _load_font(max(24, int(width * 0.042)))
        cap_font = _load_font(max(20, int(width * 0.032)))

        overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        draw.rectangle([(0, 0), (width, int(height * 0.14))], fill=(11, 18, 32, 200))
        draw.text(
            (int(width * 0.05), int(height * 0.04)),
            "\n".join(textwrap.wrap(title, width=32)[:2]),
            fill=(248, 250, 252, 255),
            font=title_font,
        )
        caption_text = (caption_overlay or title).strip()
        draw.rectangle([(int(width * 0.05), int(height * 0.78)), (int(width * 0.95), int(height * 0.92))], fill=(15, 23, 42, 215))
        draw.text(
            (int(width * 0.08), int(height * 0.81)),
            "\n".join(textwrap.wrap(caption_text, width=36)[:2]),
            fill=(96, 211, 148, 255),
            font=cap_font,
        )
        overlay_path = out_dir / "short_overlay.png"
        overlay.save(overlay_path, format="PNG")

        thumb = Image.new("RGB", (width, height), (15, 23, 42))
        t_draw = ImageDraw.Draw(thumb)
        t_draw.text((int(width * 0.06), int(height * 0.35)), "\n".join(textwrap.wrap(title, width=28)[:3]), fill=(255, 255, 255), font=title_font)
        thumb_path = out_dir / "short_thumbnail.png"
        thumb.save(thumb_path, format="PNG")

        srt_path = out_dir / "short_captions.srt"
        srt_path.write_text(
            f"1\n{_format_srt_timestamp(0.0)} --> {_format_srt_timestamp(duration_seconds)}\n{caption_text}\n",
            encoding="utf-8",
        )
        return str(overlay_path), str(thumb_path), str(srt_path)
