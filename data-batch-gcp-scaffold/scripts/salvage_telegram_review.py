#!/usr/bin/env python3
"""Recover the sound video prefix of reviewed Telegram originals.

This is an explicit operator action for archived, damaged videos. The immutable
original is retained. A v3 output receipt records the actual recovered interval;
ordinary Telegram conversion continues to require complete video coverage.
Run with --message-id for a pilot, then --all. No Telegram session is needed.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from google.cloud import secretmanager
from google.cloud.sql.connector import Connector, IPTypes

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker.import_queue import ImportQueue
from worker.operator_submission import validate_payload
from worker.storage import load_csek_secret
from worker.telegram_conversion import (MAX_VIDEO_SECONDS, TARGET_VIDEO_BYTES,
                                         NeedsReview, inspect_video, verify_video)
from worker.telegram_import import Archive, Repository, batch_id

CHANNEL_ID = 4465483202
SALVAGE_VERSION = 3


class PasswordDatabase:
    def __init__(self, project: str):
        self.connector = Connector(refresh_strategy="LAZY")
        self.instance = f"{project}:us-central1:face-batch-pg"
        self.password = secretmanager.SecretManagerServiceClient().access_secret_version(
            request={"name": f"projects/{project}/secrets/face-batch-postgres-admin-password/versions/latest"}
        ).payload.data.decode().strip()

    def connect(self):
        return self.connector.connect(self.instance, "pg8000", user="postgres",
                                      password=self.password, db="face_index", ip_type=IPTypes.PUBLIC)

    def close(self):
        self.connector.close()


def decoded_frames(path: Path) -> tuple[int, int]:
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path),
         "-map", "0:v:0", "-progress", "pipe:1", "-f", "null", "-"],
        capture_output=True, text=True, timeout=7200,
    )
    frames = 0
    for line in result.stdout.splitlines():
        if line.startswith("frame="):
            frames = int(line.split("=", 1)[1].strip())
    return frames, result.returncode


def recover_prefix(source: Path, target: Path) -> tuple[int, int, float]:
    info = inspect_video(source)
    expected = float(info["duration"])
    video = next(stream for stream in info["streams"] if stream.get("codec_type") == "video")
    try:
        expected = min(expected, float(video["duration"]))
    except (KeyError, TypeError, ValueError):
        pass
    if not math.isfinite(expected) or expected <= 0 or expected > MAX_VIDEO_SECONDS:
        raise ValueError("invalid original video duration")
    original_frames, original_code = decoded_frames(source)
    if original_code == 0 or original_frames == 0:
        raise ValueError("original is complete or has no recoverable video frames")
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(source),
         "-map", "0:v:0", "-an", "-fps_mode", "passthrough", "-c:v", "libx264",
         "-threads", "2", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
         "-movflags", "+faststart", "-y", str(target)],
        capture_output=True, timeout=7200,
    )
    # FFmpeg returns nonzero on the original's broken packet, after writing a
    # complete MP4 containing the frames before it. Never accept its exit code
    # as proof of success; validate the output independently.
    if not target.is_file() or target.stat().st_size > TARGET_VIDEO_BYTES:
        raise ValueError("recovered copy is missing or too large")
    duration = verify_video(target)
    recovered_frames, recovered_code = decoded_frames(target)
    if (recovered_code != 0 or recovered_frames != original_frames or duration < 5 or
            duration > expected + 2 or (result.returncode == 0 and duration < expected - 2)):
        raise ValueError("recovered copy failed frame count or duration checks")
    return original_frames, round(duration * 1000), expected


def select_items(repo: Repository, message_id: int | None) -> list[tuple]:
    with repo.transaction() as cursor:
        cursor.execute("""SELECT message_id,attachment_index,mime_type,original_object_name,
            original_generation,original_sha256,original_bytes
            FROM telegram_media_item WHERE channel_id=%s AND state='needs_review'
              AND last_error_code='media_needs_review'
              AND original_object_name IS NOT NULL
              AND (%s::bigint IS NULL OR message_id=%s)
            ORDER BY message_id,attachment_index""",
            (CHANNEL_ID, message_id, message_id))
        return cursor.fetchall()


def principal_for_channel(repo: Repository) -> str:
    with repo.transaction() as cursor:
        cursor.execute("""SELECT DISTINCT q.principal FROM telegram_media_output o
            JOIN import_queue q ON q.queue_id=o.queue_id WHERE o.channel_id=%s""", (CHANNEL_ID,))
        rows = cursor.fetchall()
    if len(rows) != 1:
        raise RuntimeError("channel does not have one established queue principal")
    return rows[0][0]


def save_partial(repo: Repository, queue: ImportQueue, archive: Archive,
                 principal: str, row: tuple, target: Path, end_ms: int) -> str:
    message_id, index, _, _, _, _, _ = row
    name = (f"videos/telegram/{CHANNEL_ID}/processed/v{SALVAGE_VERSION}/"
            f"{message_id}-{index}-0.mp4")
    receipt = archive.upload(target, name, "video/mp4")
    key = str(uuid.uuid5(uuid.NAMESPACE_URL,
        f"telegram:{CHANNEL_ID}:{message_id}:{index}:v{SALVAGE_VERSION}:0"))
    with repo.transaction() as cursor:
        cursor.execute("""INSERT INTO telegram_media_output
            (channel_id,message_id,attachment_index,converter_version,segment_index,
             start_ms,end_ms,object_name,object_generation,sha256,object_bytes,
             content_type,idempotency_key)
            VALUES (%s,%s,%s,%s,0,0,%s,%s,%s,%s,%s,'video/mp4',%s)
            ON CONFLICT (channel_id,message_id,attachment_index,converter_version,segment_index)
            DO UPDATE SET updated_at=now()
            WHERE telegram_media_output.object_name=EXCLUDED.object_name
              AND telegram_media_output.object_generation=EXCLUDED.object_generation
              AND telegram_media_output.sha256=EXCLUDED.sha256
              AND telegram_media_output.object_bytes=EXCLUDED.object_bytes
              AND telegram_media_output.start_ms=0
              AND telegram_media_output.end_ms=EXCLUDED.end_ms
            RETURNING segment_index""",
            (CHANNEL_ID,message_id,index,SALVAGE_VERSION,end_ms,receipt["object_name"],
             receipt["generation"],receipt["sha256"],receipt["bytes"],key))
        if cursor.fetchone() is None:
            raise RuntimeError("existing salvage output has different content")
    payload = {"handling_policy":"retain_and_enroll","selection_policy":"all_tracks",
               "source":{"kind":"archive","bucket":archive.bucket.name,
                         "object_name":receipt["object_name"],"generation":receipt["generation"],
                         "sha256":receipt["sha256"],"bytes":receipt["bytes"],
                         "content_type":"video/mp4","page_url":None}}
    validate_payload(payload)
    queue_id = queue.enqueue(batch_id(CHANNEL_ID),principal,key,payload)
    with repo.transaction() as cursor:
        cursor.execute("""UPDATE telegram_media_output SET queue_id=%s,state='queued',updated_at=now()
            WHERE channel_id=%s AND message_id=%s AND attachment_index=%s
              AND converter_version=%s AND segment_index=0 AND (queue_id IS NULL OR queue_id=%s)""",
            (queue_id,CHANNEL_ID,message_id,index,SALVAGE_VERSION,queue_id))
        if cursor.rowcount != 1:
            raise RuntimeError("salvage queue receipt changed")
        cursor.execute("""UPDATE telegram_media_item SET state='queued',expected_output_count=1,
            last_error_code='partial_video_salvage',updated_at=now()
            WHERE channel_id=%s AND message_id=%s AND attachment_index=%s
              AND state='needs_review' AND original_generation=%s""",
            (CHANNEL_ID,message_id,index,row[4]))
        if cursor.rowcount != 1:
            raise RuntimeError("review item changed before salvage handoff")
    return queue_id


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--all", action="store_true")
    choice.add_argument("--message-id", type=int)
    parser.add_argument("--scratch", type=Path, default=Path("/tmp"))
    parser.add_argument("--apply", action="store_true", help="Upload and enqueue validated copies")
    args = parser.parse_args()
    project = os.getenv("FACE_PROJECT_ID", "teak-banner-dome")
    db = PasswordDatabase(project)
    try:
        repo = Repository(db, CHANNEL_ID)
        rows = select_items(repo, args.message_id)
        if not rows:
            parser.error("no matching review originals")
        principal = principal_for_channel(repo) if args.apply else None
        queue = ImportQueue(db)
        archive = Archive(project, "teak-banner-dome-bulk-videos",
                          load_csek_secret(project, "face-batch-gcs-csek"))
        for row in rows:
            message_id, index, mime, name, generation, sha256, size = row
            result = {"message_id":message_id,"attachment_index":index}
            with tempfile.TemporaryDirectory(dir=args.scratch,prefix="tc-salvage-") as scratch:
                try:
                    source = Path(scratch)/"original.mp4"
                    target = Path(scratch)/"partial.mp4"
                    archive.restore_original({"original_name":name,"original_generation":generation,
                        "original_sha256":sha256,"original_bytes":size,"mime":mime},source)
                    frames, end_ms, expected = recover_prefix(source,target)
                except (ValueError, NeedsReview, subprocess.TimeoutExpired) as error:
                    result.update(status="skipped",reason=type(error).__name__)
                    if args.apply:
                        with repo.transaction() as cursor:
                            cursor.execute("""UPDATE telegram_media_item
                                SET last_error_code='unrecoverable_video_skipped',updated_at=now()
                                WHERE channel_id=%s AND message_id=%s AND attachment_index=%s
                                  AND state='needs_review' AND last_error_code='media_needs_review'""",
                                (CHANNEL_ID,message_id,index))
                else:
                    result.update(recovered_frames=frames,recovered_seconds=end_ms/1000,
                                  original_seconds=round(expected,3))
                    if args.apply:
                        result["queue_id"] = save_partial(repo,queue,archive,principal,row,target,end_ms)
                        result["status"] = "queued_partial"
                    else:
                        result["status"] = "recoverable"
            print(json.dumps(result,sort_keys=True),flush=True)
    finally:
        db.close()


if __name__ == "__main__":
    main()
