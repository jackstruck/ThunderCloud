#!/usr/bin/env python3
"""Read-only diagnostics for archived Telegram media awaiting review.

Run inside the Telegram importer image with a scratch directory outside the
Codespace workspace. This command never changes SQL, GCS, or queue state.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from google.cloud import secretmanager
from google.cloud.sql.connector import Connector, IPTypes

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker.storage import load_csek_secret
from worker.telegram_conversion import NeedsReview, inspect_video
from worker.telegram_import import Archive, channel_ids

SAMPLE_FRACTIONS = (0.0, 0.25, 0.5, 0.75, 0.9, 0.99)


def sample_times(duration: float | None) -> list[float]:
    if duration is None:
        return [0.0]
    return sorted({round(max(0.0, duration * fraction), 3)
                   for fraction in SAMPLE_FRACTIONS})


def decodes_frame(path: Path, at_seconds: float) -> bool:
    try:
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{at_seconds:.3f}",
             "-i", str(path), "-map", "0:v:0", "-frames:v", "1",
             "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
            capture_output=True, timeout=120,
        )
    except subprocess.TimeoutExpired:
        return False
    # FFmpeg may exit successfully without producing any frame.
    return result.returncode == 0 and result.stdout.startswith(b"\xff\xd8")


def summarize_video(path: Path) -> dict:
    try:
        info = inspect_video(path)
    except (NeedsReview, ValueError, json.JSONDecodeError) as error:
        return {"metadata_error": type(error).__name__,
                "frame_checks": [{"at_seconds": 0.0,
                                  "decodes": decodes_frame(path, 0.0)}]}
    video = next(stream for stream in info["streams"]
                 if stream.get("codec_type") == "video")
    audio = next((stream for stream in info["streams"]
                  if stream.get("codec_type") == "audio"), None)
    def duration(stream):
        try:
            value = float(stream["duration"])
        except (KeyError, TypeError, ValueError):
            return None
        return round(value, 3) if math.isfinite(value) and value > 0 else None
    video_duration = duration(video)
    return {
        "format_duration_seconds": round(info["duration"], 3),
        "video_duration_seconds": video_duration,
        "audio_duration_seconds": duration(audio) if audio else None,
        "video_codec": video.get("codec_name"),
        "frame_checks": [
            {"at_seconds": at, "decodes": decodes_frame(path, at)}
            for at in sample_times(video_duration or info["duration"])
        ],
    }


def review_item(archive: Archive, item: tuple, scratch: Path) -> dict:
    message_id, index, mime, error_code, name, generation, sha256, size = item
    result = {"message_id": message_id, "attachment_index": index,
              "mime_type": mime, "last_error_code": error_code,
              "original_bytes": size}
    if not all((name, generation, sha256, size)):
        result["review_error"] = "missing_original_receipt"
        return result
    if shutil.disk_usage(scratch).free < int(size) + 1024**3:
        result["review_error"] = "insufficient_scratch_space"
        return result
    with tempfile.TemporaryDirectory(prefix="tc-review-", dir=scratch) as directory:
        target = Path(directory) / "original.mp4"
        try:
            archive.restore_original({"original_name": name,
                "original_generation": generation,
                "original_sha256": sha256, "original_bytes": size,
                "mime": mime}, target)
            result["archive_verified"] = True
            result.update(summarize_video(target))
        except Exception as error:
            # Never print exception text: storage errors can contain object names.
            result["review_error"] = type(error).__name__
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--all", action="store_true", help="Review all needs_review items")
    choice.add_argument("--message-id", type=int, help="Review one message ID")
    parser.add_argument("--channel-id", type=int, help="Normalized positive channel ID")
    parser.add_argument("--scratch", type=Path, default=Path("/tmp"))
    args = parser.parse_args()
    if args.message_id is not None and args.message_id <= 0:
        parser.error("--message-id must be positive")
    args.scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    project = os.getenv("FACE_PROJECT_ID", "teak-banner-dome")
    channel_id = args.channel_id or channel_ids(project)[0]
    password = secretmanager.SecretManagerServiceClient().access_secret_version(
        request={"name": f"projects/{project}/secrets/face-batch-postgres-admin-password/versions/latest"}
    ).payload.data.decode().strip()
    with Connector() as connector:
        connection = connector.connect(
            os.getenv("FACE_CLOUD_SQL_INSTANCE", f"{project}:us-central1:face-batch-pg"),
            "pg8000", user="postgres", password=password,
            db=os.getenv("FACE_DB_NAME", "face_index"), ip_type=IPTypes.PUBLIC,
        )
        cursor = connection.cursor()
        try:
            cursor.execute("""SELECT message_id,attachment_index,mime_type,last_error_code,
                original_object_name,original_generation,original_sha256,original_bytes
                FROM telegram_media_item WHERE channel_id=%s AND state='needs_review'
                  AND (%s::bigint IS NULL OR message_id=%s)
                ORDER BY message_id,attachment_index""",
                (channel_id, args.message_id, args.message_id))
            items = cursor.fetchall()
        finally:
            connection.rollback()
            cursor.close()
            connection.close()
    if not items:
        parser.error("No needs_review item matched")
    key = load_csek_secret(project, os.getenv("FACE_CSEK_SECRET", "face-batch-gcs-csek"))
    archive = Archive(project, os.getenv("FACE_BUCKET", "teak-banner-dome-bulk-videos"), key)
    for item in items:
        print(json.dumps(review_item(archive, item, args.scratch), sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
