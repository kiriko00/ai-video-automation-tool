"""Validate and normalize provider media and perform local FFmpeg operations."""

from __future__ import annotations

import os
import shutil
import subprocess
import wave
from functools import lru_cache
from pathlib import Path

import av
import imageio_ffmpeg
from PIL import Image, ImageOps

from .storage import StudioError

SAMPLE_RATE = 48_000
FPS = 30
LEAD = 0.12
TAIL = 0.16
AUDIO_FORMATS = "aac,flac,matroska,webm,mov,mp3,ogg,wav"


@lru_cache(maxsize=1)
def ffmpeg_binary() -> str:
    try:
        return (
            os.environ.get("IMAGEIO_FFMPEG_EXE")
            or shutil.which("ffmpeg")
            or imageio_ffmpeg.get_ffmpeg_exe()
        )
    except RuntimeError as exc:
        raise StudioError(
            "FFmpeg is unavailable. Install FFmpeg or set IMAGEIO_FFMPEG_EXE."
        ) from exc


def ffmpeg(*args, cwd=None, timeout=600) -> str:
    try:
        result = subprocess.run(
            [
                ffmpeg_binary(),
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                *map(str, args),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=cwd,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StudioError(f"FFmpeg could not finish: {exc}") from exc
    if result.returncode:
        raise StudioError(f"FFmpeg could not process the media. {result.stderr.strip()[-1500:]}")
    return result.stdout


def normalize_audio(source: Path, target: Path, *, music=False) -> None:
    target_loudness = -20 if music else -16
    maximum_seconds = 1800 if music else 600
    ffmpeg(
        "-protocol_whitelist",
        "file,pipe",
        "-format_whitelist",
        AUDIO_FORMATS,
        "-i",
        source,
        "-map",
        "0:a:0",
        "-af",
        f"loudnorm=I={target_loudness}:TP=-1.5:LRA=7",
        "-ar",
        SAMPLE_RATE,
        "-ac",
        2 if music else 1,
        "-c:a",
        "pcm_s16le",
        "-t",
        maximum_seconds + 1,
        target,
    )
    seconds = wav_seconds(target)
    if seconds <= 0:
        raise StudioError("The audio file contains no playable samples.")
    if seconds > maximum_seconds:
        raise StudioError(
            f"The audio track is longer than the {maximum_seconds // 60}-minute limit."
        )


def wav_seconds(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as track:
            return track.getnframes() / track.getframerate()
    except (OSError, EOFError, wave.Error) as exc:
        raise StudioError("The saved audio could not be read. Refresh or replace it.") from exc


def video_info(path: Path) -> tuple[float, str, str]:
    try:
        # Higgsfield animation models deliver MP4. Explicit demuxing avoids playlist inputs.
        with av.open(str(path), format="mov") as container:
            stream = container.streams.video[0]
            frame = next(container.decode(stream), None)
            duration = (
                float(stream.duration * stream.time_base)
                if stream.duration
                else ((container.duration or 0) / av.time_base)
            )
            if (
                not frame
                or duration <= 0
                or not (16 <= frame.width <= 8192 and 16 <= frame.height <= 8192)
            ):
                raise StudioError("The video has no playable frames at a supported frame size.")
            return duration, stream.codec_context.name, frame.format.name
    except (OSError, av.FFmpegError, IndexError) as exc:
        raise StudioError("The provider result is not a playable MP4 animation.") from exc


def ingest(source: Path, target: Path, stage: str) -> None:
    if stage in {"image", "reference"}:
        try:
            with Image.open(source, formats=("PNG", "JPEG", "WEBP", "AVIF")) as image:
                if image.width * image.height > 32_000_000:
                    raise StudioError("The illustration exceeds the supported image size.")
                normalized = ImageOps.exif_transpose(image).convert("RGBA")
                base = Image.new("RGBA", normalized.size, "white")
                base.alpha_composite(normalized)
                base.convert("RGB").save(target, format="PNG")
        except (OSError, Image.DecompressionBombError) as exc:
            raise StudioError("The provider result could not be decoded as an image.") from exc
    elif stage == "voice":
        normalize_audio(source, target)
    elif stage == "video":
        _, codec, pixel_format = video_info(source)
        encode = (
            ["-c:v", "copy"]
            if (codec, pixel_format) == ("h264", "yuv420p")
            else [
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-crf",
                "18",
                "-pix_fmt",
                "yuv420p",
            ]
        )
        ffmpeg(
            "-protocol_whitelist",
            "file,pipe",
            "-f",
            "mov",
            "-i",
            source,
            "-map",
            "0:v:0",
            "-an",
            *encode,
            "-movflags",
            "+faststart",
            target,
        )
    else:
        raise StudioError("Unknown media stage.")
