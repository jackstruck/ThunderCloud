"""Bounded, versioned media conversion for Telegram archive imports."""

from __future__ import annotations

import json
import math
import subprocess
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

VERSION = 2
MAX_IMAGE_BYTES = 26_214_400
TARGET_IMAGE_BYTES = 24 * 1024 * 1024
MAX_IMAGE_PIXELS = 50_000_000
MAX_VIDEO_BYTES = 262_144_000
TARGET_VIDEO_BYTES = 230 * 1024 * 1024
MAX_VIDEO_SECONDS = 2700
SEGMENT_SECONDS = 900


@dataclass(frozen=True)
class Output:
    path: Path
    content_type: str
    segment_index: int
    start_ms: int | None = None
    end_ms: int | None = None


class NeedsReview(RuntimeError):
    pass


class InvalidColorSpace(NeedsReview):
    pass


def run(*args: str, timeout: int = 7200) -> None:
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        # FFmpeg may echo input paths and metadata containing private captions.
        if "Invalid color space" in result.stderr:
            raise InvalidColorSpace("Video has invalid color metadata")
        raise NeedsReview(f"Media validation/conversion failed ({Path(args[0]).name}, exit {result.returncode})")


def inspect_video(path: Path) -> dict:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        capture_output=True, text=True, timeout=120,
    )
    if result.returncode:
        raise NeedsReview("Video metadata could not be read")
    info = json.loads(result.stdout)
    if not any(stream.get("codec_type") == "video" for stream in info.get("streams", [])):
        raise NeedsReview("No video stream")
    try:
        duration = float(info["format"]["duration"])
    except (KeyError, TypeError, ValueError) as exc:
        raise NeedsReview("Video duration is unknown") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise NeedsReview("Video duration is invalid")
    return {"duration": duration, "streams": info["streams"]}


def verify_video(path: Path, *, max_bytes: int = MAX_VIDEO_BYTES) -> float:
    if path.stat().st_size > max_bytes:
        raise NeedsReview("Video exceeds processing byte limit")
    duration = inspect_video(path)["duration"]
    if duration > MAX_VIDEO_SECONDS:
        raise NeedsReview("Video exceeds processing duration limit")
    run("ffmpeg", "-v", "error", "-xerror", "-i", str(path), "-f", "null", "-")
    return duration


def decoded_video_stats(path: Path) -> tuple[int, float]:
    """Decode the complete video stream even when container duration is unreadable."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path),
             "-map", "0:v:0", "-progress", "pipe:1", "-f", "null", "-"],
            capture_output=True, text=True, timeout=7200,
        )
    except subprocess.TimeoutExpired as exc:
        raise NeedsReview("Video decode exceeded the review time limit") from exc
    if result.returncode:
        raise NeedsReview("Video stream could not be fully decoded")
    frames = 0
    seconds = 0.0
    for line in result.stdout.splitlines():
        if line.startswith("frame="):
            try:
                frames = int(line.split("=", 1)[1].strip())
            except ValueError:
                pass
        elif line.startswith("out_time="):
            try:
                hours, minutes, remaining = line.split("=", 1)[1].split(":")
                seconds = int(hours) * 3600 + int(minutes) * 60 + float(remaining)
            except ValueError:
                pass
    if frames <= 0 or not math.isfinite(seconds) or seconds <= 0:
        raise NeedsReview("Decoded video has no measurable frame coverage")
    return frames, seconds


def recover_unreadable_video(source: Path, work: Path) -> list[Output]:
    """Encode every decodable frame; retain the original's damaged audio only there."""
    original_frames, original_seconds = decoded_video_stats(source)
    target = work / "recovered.mp4"
    try:
        run("ffmpeg", "-nostdin", "-v", "error", "-xerror", "-fflags", "+genpts",
            "-y", "-i", str(source), "-map", "0:v:0", "-an", "-c:v", "libx264",
            "-threads", "2", "-preset", "veryfast", "-crf", "20", "-pix_fmt",
            "yuv420p", "-movflags", "+faststart", str(target))
    except subprocess.TimeoutExpired as exc:
        raise NeedsReview("Video recovery exceeded the review time limit") from exc
    recovered = inspect_video(target)
    recovered_frames, recovered_seconds = decoded_video_stats(target)
    if (recovered_frames != original_frames or
            abs(recovered_seconds - original_seconds) > 2 or
            abs(recovered["duration"] - original_seconds) > 2):
        raise NeedsReview("Recovered video does not cover every original frame")
    return video_outputs(target, work)


def image_outputs(source: Path, work: Path) -> list[Output]:
    try:
        with Image.open(source) as opened:
            fmt = opened.format
            if opened.width * opened.height > 200_000_000:
                raise NeedsReview("Image is too large to decode safely")
            opened.load()
            if (fmt in {"JPEG", "PNG"} and source.stat().st_size <= MAX_IMAGE_BYTES
                    and opened.width * opened.height <= MAX_IMAGE_PIXELS):
                return [Output(source, "image/jpeg" if fmt == "JPEG" else "image/png", 0)]
            image = ImageOps.exif_transpose(opened)
            if image.width * image.height > MAX_IMAGE_PIXELS:
                scale = math.sqrt(MAX_IMAGE_PIXELS / (image.width * image.height))
                image = image.resize((max(1, int(image.width * scale)),
                                      max(1, int(image.height * scale))), Image.Resampling.LANCZOS)
            if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
                image = image.convert("RGBA")
                target = work / "image.png"
                image.save(target, format="PNG", optimize=True)
                if target.stat().st_size <= TARGET_IMAGE_BYTES:
                    with Image.open(target) as check:
                        check.load()
                    return [Output(target, "image/png", 0)]
                # Keep alpha; reduce dimensions rather than silently flattening.
                for _ in range(8):
                    image = image.resize((max(1, int(image.width * 0.8)),
                                          max(1, int(image.height * 0.8))), Image.Resampling.LANCZOS)
                    image.save(target, format="PNG", optimize=True)
                    if target.stat().st_size <= TARGET_IMAGE_BYTES:
                        with Image.open(target) as check:
                            check.load()
                        return [Output(target, "image/png", 0)]
                raise NeedsReview("Transparent image could not meet processing limit")
            image = image.convert("RGB")
            target = work / "image.jpg"
            for scale_pass in range(9):
                for quality in (92, 85, 78):
                    image.save(target, format="JPEG", quality=quality, optimize=True)
                    if target.stat().st_size <= TARGET_IMAGE_BYTES:
                        with Image.open(target) as check:
                            check.load()
                        return [Output(target, "image/jpeg", 0)]
                image = image.resize((max(1, int(image.width * 0.8)),
                                      max(1, int(image.height * 0.8))), Image.Resampling.LANCZOS)
            raise NeedsReview("Image could not meet processing limit")
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise NeedsReview("Image could not be decoded") from exc


def encode_range(source: Path, work: Path, start: float, end: float, tag: str) -> Path:
    target = work / f"{tag}.mp4"
    run("ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source),
        "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}",
        "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "libx264",
        "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-movflags", "+faststart", str(target))
    return target


def video_outputs(source: Path, work: Path) -> list[Output]:
    try:
        info = inspect_video(source)
    except NeedsReview as error:
        if str(error) not in {"Video metadata could not be read",
                              "Video duration is unknown", "Video duration is invalid"}:
            raise
        return recover_unreadable_video(source, work)
    duration = info["duration"]
    video_stream = next(stream for stream in info["streams"] if stream.get("codec_type") == "video")
    # Some damaged MP4s have an audio track that continues after the last video
    # frame. The processed video should cover the available video, while the
    # immutable original still retains the trailing audio.
    try:
        stream_duration = float(video_stream.get("duration"))
    except (TypeError, ValueError):
        stream_duration = duration
    if not math.isfinite(stream_duration) or stream_duration <= 0:
        stream_duration = duration
    processing_duration = min(duration,stream_duration)
    # FFprobe sometimes omits invalid VUI colour fields instead of calling them
    # reserved. FFmpeg's decoder error also identifies this repairable case.
    codec_filter = {"h264": "h264_metadata", "hevc": "hevc_metadata"}.get(
        video_stream.get("codec_name"))
    color_filter = (codec_filter + "=colour_primaries=2:transfer_characteristics=2:"
                    "matrix_coefficients=2") if codec_filter else None
    metadata_filter = color_filter if any(video_stream.get(field) == "reserved" for field in
                                          ("color_space", "color_transfer", "color_primaries")) else None
    if (source.suffix.lower() == ".mp4" and source.stat().st_size <= MAX_VIDEO_BYTES
            and duration <= MAX_VIDEO_SECONDS and metadata_filter is None):
        try:
            verify_video(source)
            return [Output(source, "video/mp4", 0)]
        except InvalidColorSpace:
            metadata_filter = color_filter
        except NeedsReview:
            pass  # A broken or incompatible MP4 can be re-encoded.
    conversion_source = source
    if duration <= MAX_VIDEO_SECONDS:
        remux = work / "remux.mp4"
        try:
            args = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source),
                    "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy"]
            if metadata_filter:
                args.extend(["-bsf:v", metadata_filter])
            run(*args, "-movflags", "+faststart", str(remux))
            if metadata_filter:
                conversion_source = remux
            if remux.stat().st_size <= MAX_VIDEO_BYTES:
                verify_video(remux)
                return [Output(remux, "video/mp4", 0)]
        except InvalidColorSpace:
            if color_filter and metadata_filter is None:
                normalized = work / "normalized.mp4"
                try:
                    run("ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source),
                        "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
                        "-bsf:v", color_filter, "-movflags", "+faststart", str(normalized))
                    conversion_source = normalized
                    if normalized.stat().st_size <= MAX_VIDEO_BYTES:
                        verify_video(normalized)
                        return [Output(normalized, "video/mp4", 0)]
                except NeedsReview:
                    pass
        except NeedsReview:
            pass
    intervals = [(float(start), min(float(start + SEGMENT_SECONDS), processing_duration))
                 for start in range(0, math.ceil(processing_duration), SEGMENT_SECONDS)]
    if len(intervals) > 1 and intervals[-1][1] - intervals[-1][0] < 1:
        intervals[-2] = (intervals[-2][0], processing_duration)
        intervals.pop()
    results = []

    def convert(start: float, end: float, tag: str) -> None:
        if end - start < .05:
            raise NeedsReview("Video segment is too short to encode")
        target = encode_range(conversion_source, work, start, end, tag)
        if target.stat().st_size > TARGET_VIDEO_BYTES:
            target.unlink(missing_ok=True)
            if end - start < 30:
                raise NeedsReview("Short video segment still exceeds processing limit")
            middle = (start + end) / 2
            convert(start, middle, tag + "a")
            convert(middle, end, tag + "b")
            return
        verified_duration = verify_video(target)
        if abs(verified_duration - (end - start)) > 2:
            raise NeedsReview("Encoded video segment has an unexpected duration")
        results.append((start, end, target))

    for index, (start, end) in enumerate(intervals):
        convert(start, end, str(index))
    results.sort()
    if not results or abs(results[0][0]) > .001 or abs(results[-1][1] - processing_duration) > .001:
        raise NeedsReview("Video segment coverage is incomplete")
    for left, right in zip(results, results[1:]):
        if abs(left[1] - right[0]) > .001:
            raise NeedsReview("Video segment coverage has a gap")
    return [Output(path, "video/mp4", index, round(start * 1000), round(end * 1000))
            for index, (start, end, path) in enumerate(results)]
