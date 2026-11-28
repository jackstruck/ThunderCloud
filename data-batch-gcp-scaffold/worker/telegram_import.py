"""Checkpointed Telegram user-channel import into the ordinary archive queue."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import mimetypes
import os
import shutil
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from google.api_core.exceptions import PreconditionFailed
from google.cloud import secretmanager, storage
from telethon import TelegramClient
from telethon.errors import (AuthKeyUnregisteredError, FileReferenceExpiredError,
                             FloodPremiumWaitError, FloodWaitError, SessionRevokedError, UserDeactivatedError,
                             UserDeactivatedBanError)
from telethon.sessions import StringSession

from .db import Database
from .import_queue import ImportQueue, QueueFull
from .operator_submission import validate_payload
from .storage import has_customer_encryption, load_csek_secret
from .telegram_conversion import NeedsReview, VERSION, image_outputs, video_outputs

RETRY_SECONDS = (60, 300, 1800, 7200, 43200)


class LowDiskError(RuntimeError):
    pass


def log_item_event(event: str, item: dict, *, alert: bool = True, **fields) -> None:
    """Log identifiers and fixed error categories, never exception text or media."""
    print(json.dumps({"event":event,"message_id":item["message_id"],
                      "attachment_index":item["index"],**fields},sort_keys=True),
          file=sys.stderr if alert else sys.stdout,flush=True)


def secret(project: str, name: str) -> str:
    client = secretmanager.SecretManagerServiceClient()
    response = client.access_secret_version(request={
        "name": f"projects/{project}/secrets/face-telegram-{name}/versions/latest"})
    return response.payload.data.decode().strip()


def channel_ids(project: str) -> list[int]:
    """Accept canonical -100 peer IDs while retaining positive IDs in receipts."""
    configured = os.getenv("FACE_TELEGRAM_CHANNEL_IDS") or secret(project,"channel-id")
    ids = []
    for value in configured.split(","):
        value = value.strip()
        if value.startswith("-100"):
            value = value[4:]
        if not value.isdecimal() or int(value) <= 0:
            raise ValueError("Telegram channel IDs must be positive or -100 peer IDs")
        ident = int(value)
        if ident in ids:
            raise ValueError("Telegram channel IDs must be distinct")
        ids.append(ident)
    return ids


def batch_id(channel_id: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"telegram:{channel_id}"))


def item_key(channel_id: int, message_id: int, index: int = 0) -> str:
    return f"{channel_id}:{message_id}:{index}"


def output_key(channel_id: int, message_id: int, index: int, segment: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL,
        f"telegram:{item_key(channel_id,message_id,index)}:v{VERSION}:{segment}"))


def classify(message) -> str | None:
    if getattr(message, "sticker", None):
        return None
    if getattr(message, "photo", None):
        return "image"
    if getattr(message, "video", None) or getattr(message, "video_note", None):
        return "video"
    document = getattr(message, "document", None)
    mime = getattr(document, "mime_type", "") or ""
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("video/"):
        return "video"
    return None


class Repository:
    def __init__(self, database: Database, channel_id: int):
        self.database, self.channel_id = database, channel_id

    @contextmanager
    def transaction(self):
        connection = self.database.connect()
        cursor = connection.cursor()
        try:
            yield cursor
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def state(self) -> dict:
        with self.transaction() as cursor:
            cursor.execute("INSERT INTO telegram_channel_state(channel_id) VALUES (%s) ON CONFLICT DO NOTHING",
                           (self.channel_id,))
            cursor.execute("""SELECT backfill_snapshot_max_id,backfill_cursor,backfill_complete,
                last_scanned_message_id FROM telegram_channel_state WHERE channel_id=%s""",
                (self.channel_id,))
            row = cursor.fetchone()
        return dict(zip(("snapshot", "cursor", "complete", "last_scanned"), row))

    def begin_scan(self, snapshot: int, *, backfill: bool) -> None:
        with self.transaction() as cursor:
            if backfill:
                cursor.execute("""UPDATE telegram_channel_state SET backfill_snapshot_max_id=%s,
                    last_scan_started_at=now() WHERE channel_id=%s AND backfill_snapshot_max_id IS NULL""",
                    (snapshot, self.channel_id))
            else:
                cursor.execute("""UPDATE telegram_channel_state SET last_scan_started_at=now()
                    WHERE channel_id=%s""", (self.channel_id,))

    def record_message(self, message, *, backfill: bool) -> bool:
        kind = classify(message)
        with self.transaction() as cursor:
            if kind:
                file = getattr(message, "file", None)
                mime = getattr(file, "mime_type", None)
                cursor.execute("""INSERT INTO telegram_media_item
                    (channel_id,message_id,attachment_index,grouped_id,posted_at,media_id,
                     mime_type,filename,reported_bytes)
                    VALUES (%s,%s,0,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT DO NOTHING""",
                    (self.channel_id, message.id, getattr(message, "grouped_id", None),
                     message.date, getattr(getattr(message, "photo", None) or
                                           getattr(message, "document", None), "id", None),
                     mime, getattr(file, "name", None), getattr(file, "size", None)))
            if backfill:
                cursor.execute("""UPDATE telegram_channel_state SET backfill_cursor=%s,
                    scanned_message_count=scanned_message_count+1,
                    excluded_message_count=excluded_message_count+%s
                    WHERE channel_id=%s AND backfill_cursor<%s""",
                    (message.id,int(not kind),self.channel_id,message.id))
        return bool(kind)

    def finish_scan(self, snapshot: int, *, backfill: bool,
                    scanned: int, excluded: int) -> None:
        with self.transaction() as cursor:
            if backfill:
                cursor.execute("""UPDATE telegram_channel_state SET backfill_cursor=%s,
                    backfill_complete=true,last_scanned_message_id=%s,last_scan_succeeded_at=now()
                    WHERE channel_id=%s AND backfill_snapshot_max_id=%s""",
                    (snapshot, snapshot, self.channel_id, snapshot))
            else:
                cursor.execute("""UPDATE telegram_channel_state SET last_scanned_message_id=%s,
                    last_scan_succeeded_at=now(),
                    scanned_message_count=scanned_message_count+%s,
                    excluded_message_count=excluded_message_count+%s
                    WHERE channel_id=%s AND backfill_complete
                    AND last_scanned_message_id<=%s""",
                    (snapshot, scanned, excluded, self.channel_id, snapshot))
            if cursor.rowcount != 1:
                raise RuntimeError("Scan checkpoint changed concurrently")

    def claim(self, allowed_ids: list[int] | None = None):
        owner = str(uuid.uuid4())
        pilot_filter = "AND message_id = ANY(%s::bigint[])" if allowed_ids is not None else ""
        parameters = (self.channel_id, allowed_ids, owner) if allowed_ids is not None else (
            self.channel_id, owner)
        with self.transaction() as cursor:
            cursor.execute(f"""WITH candidate AS (
                SELECT channel_id,message_id,attachment_index FROM telegram_media_item
                WHERE channel_id=%s AND next_attempt_at<=now() AND
                  (state IN ('pending','archived') OR (state='leased' AND lease_expires_at<now()))
                  {pilot_filter}
                ORDER BY message_id,attachment_index FOR UPDATE SKIP LOCKED LIMIT 1
            ) UPDATE telegram_media_item t SET state='leased',lease_owner=%s,
                lease_expires_at=now()+interval '2 hours',updated_at=now()
              FROM candidate c WHERE t.channel_id=c.channel_id AND t.message_id=c.message_id
                AND t.attachment_index=c.attachment_index
              RETURNING t.message_id,t.attachment_index,t.mime_type,t.filename,
                t.reported_bytes,t.original_object_name,t.original_generation,
                t.original_sha256,t.original_bytes,t.expected_output_count,t.attempts""",
                parameters)
            row = cursor.fetchone()
        if not row:
            return None
        return {**dict(zip(("message_id","index","mime","filename","reported_bytes",
                            "original_name","original_generation","original_sha256",
                            "original_bytes","expected_outputs","attempts"), row)), "owner": owner}

    def heartbeat(self, item) -> None:
        with self.transaction() as cursor:
            cursor.execute("""UPDATE telegram_media_item SET lease_expires_at=now()+interval '2 hours'
                WHERE channel_id=%s AND message_id=%s AND attachment_index=%s
                AND lease_owner=%s AND state='leased'""",
                (self.channel_id,item["message_id"],item["index"],item["owner"]))
            if cursor.rowcount != 1:
                cursor.execute("""SELECT state FROM telegram_media_item
                    WHERE channel_id=%s AND message_id=%s AND attachment_index=%s""",
                    (self.channel_id,item["message_id"],item["index"]))
                row = cursor.fetchone()
                if row is None or row[0] != "queued":
                    raise RuntimeError("Telegram item lease was lost")

    def save_original(self, item, receipt) -> None:
        with self.transaction() as cursor:
            cursor.execute("""UPDATE telegram_media_item SET original_object_name=%s,
                original_generation=%s,original_sha256=%s,original_bytes=%s,updated_at=now()
                WHERE channel_id=%s AND message_id=%s AND attachment_index=%s
                AND lease_owner=%s AND state='leased'
                AND (original_object_name IS NULL OR
                  (original_object_name=%s AND original_generation=%s
                   AND original_sha256=%s AND original_bytes=%s))""",
                (receipt["object_name"],receipt["generation"],receipt["sha256"],receipt["bytes"],
                 self.channel_id,item["message_id"],item["index"],item["owner"],
                 receipt["object_name"],receipt["generation"],receipt["sha256"],receipt["bytes"]))
            if cursor.rowcount != 1:
                raise RuntimeError("Telegram original receipt changed or item lease was lost")

    def save_output(self, item, segment, receipt, output) -> None:
        key = output_key(self.channel_id,item["message_id"],item["index"],segment)
        with self.transaction() as cursor:
            cursor.execute("""INSERT INTO telegram_media_output
                (channel_id,message_id,attachment_index,converter_version,segment_index,
                 start_ms,end_ms,object_name,object_generation,sha256,object_bytes,content_type,idempotency_key)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (channel_id,message_id,attachment_index,converter_version,segment_index)
                DO UPDATE SET updated_at=now()
                WHERE telegram_media_output.object_name=EXCLUDED.object_name
                  AND telegram_media_output.object_generation=EXCLUDED.object_generation
                  AND telegram_media_output.sha256=EXCLUDED.sha256
                  AND telegram_media_output.object_bytes=EXCLUDED.object_bytes
                  AND telegram_media_output.content_type=EXCLUDED.content_type
                  AND telegram_media_output.idempotency_key=EXCLUDED.idempotency_key
                  AND telegram_media_output.start_ms IS NOT DISTINCT FROM EXCLUDED.start_ms
                  AND telegram_media_output.end_ms IS NOT DISTINCT FROM EXCLUDED.end_ms
                RETURNING segment_index""",
                (self.channel_id,item["message_id"],item["index"],VERSION,segment,
                 output.start_ms,output.end_ms,receipt["object_name"],receipt["generation"],
                 receipt["sha256"],receipt["bytes"],output.content_type,key))
            if cursor.fetchone() is None:
                raise RuntimeError("Existing Telegram output has different archived content")

    def set_expected_outputs(self, item, count: int) -> None:
        with self.transaction() as cursor:
            cursor.execute("""UPDATE telegram_media_item SET expected_output_count=%s,updated_at=now()
                WHERE channel_id=%s AND message_id=%s AND attachment_index=%s
                AND lease_owner=%s AND state='leased'
                AND (expected_output_count IS NULL OR expected_output_count=%s)""",
                (count,self.channel_id,item["message_id"],item["index"],item["owner"],count))
            if cursor.rowcount != 1:
                raise RuntimeError("Telegram output count changed or item lease was lost")

    def outputs(self, item) -> list[dict]:
        with self.transaction() as cursor:
            cursor.execute("""SELECT segment_index,object_name,object_generation,sha256,
                object_bytes,content_type,idempotency_key,queue_id FROM telegram_media_output
                WHERE channel_id=%s AND message_id=%s AND attachment_index=%s
                AND converter_version=%s ORDER BY segment_index""",
                (self.channel_id,item["message_id"],item["index"],VERSION))
            rows = cursor.fetchall()
        return [dict(zip(("segment","object_name","generation","sha256","bytes",
                          "content_type","key","queue_id"), row)) for row in rows]

    def mark_queued(self, item, segment: int, queue_id: str) -> None:
        with self.transaction() as cursor:
            cursor.execute("""UPDATE telegram_media_output SET queue_id=%s,state='queued',updated_at=now()
                WHERE channel_id=%s AND message_id=%s AND attachment_index=%s
                AND converter_version=%s AND segment_index=%s AND
                (queue_id IS NULL OR queue_id=%s)""",
                (queue_id,self.channel_id,item["message_id"],item["index"],VERSION,segment,queue_id))
            if cursor.rowcount != 1:
                raise RuntimeError("Telegram output queue receipt changed")

    def finish_item(self, item) -> None:
        with self.transaction() as cursor:
            cursor.execute("""UPDATE telegram_media_item SET state='queued',lease_owner=NULL,
                lease_expires_at=NULL,last_error_code=NULL,updated_at=now()
                WHERE channel_id=%s AND message_id=%s AND attachment_index=%s
                AND lease_owner=%s AND state='leased'""",
                (self.channel_id,item["message_id"],item["index"],item["owner"]))
            if cursor.rowcount != 1:
                raise RuntimeError("Telegram item lease was lost")

    def release(self, item, code: str, *, capacity: bool = False, terminal: bool = False,
                retry_seconds: int | None = None) -> None:
        attempts = item["attempts"] + (0 if capacity else 1)
        delay = retry_seconds if retry_seconds is not None else (
            300 if capacity else RETRY_SECONDS[min(attempts - 1,len(RETRY_SECONDS)-1)])
        state = "needs_review" if terminal or attempts >= 5 else (
            "archived" if item["original_name"] else "pending")
        with self.transaction() as cursor:
            cursor.execute("""UPDATE telegram_media_item SET state=%s,attempts=%s,
                next_attempt_at=now()+(%s * interval '1 second'),last_error_code=%s,
                lease_owner=NULL,lease_expires_at=NULL,updated_at=now()
                WHERE channel_id=%s AND message_id=%s AND attachment_index=%s
                AND lease_owner=%s AND state='leased'""",
                (state,attempts,delay,code,self.channel_id,item["message_id"],item["index"],item["owner"]))
            if cursor.rowcount != 1:
                raise RuntimeError("Telegram item lease was lost before failure checkpoint")

    def defer_downloads(self, seconds: int) -> None:
        """Apply Telegram's account-wide download cooldown to unarchived items."""
        with self.transaction() as cursor:
            cursor.execute("""UPDATE telegram_media_item
                SET next_attempt_at=GREATEST(next_attempt_at,
                    now()+(%s * interval '1 second'))
                WHERE channel_id=%s AND state='pending'
                  AND original_object_name IS NULL""", (seconds,self.channel_id))

    def counts(self) -> dict:
        with self.transaction() as cursor:
            cursor.execute("""SELECT state,count(*) FROM telegram_media_item
                WHERE channel_id=%s GROUP BY state""", (self.channel_id,))
            item_states = dict(cursor.fetchall())
            cursor.execute("""SELECT count(*) FILTER (WHERE original_object_name IS NOT NULL),
                count(*) FILTER (WHERE expected_output_count IS NOT NULL)
                FROM telegram_media_item WHERE channel_id=%s""", (self.channel_id,))
            archived_originals, prepared_items = cursor.fetchone()
            cursor.execute("""SELECT count(*),count(*) FILTER (WHERE queue_id IS NOT NULL)
                FROM telegram_media_output WHERE channel_id=%s""", (self.channel_id,))
            outputs,queued = cursor.fetchone()
            cursor.execute("""SELECT count(DISTINCT (o.message_id,o.attachment_index))
                FROM telegram_media_output o JOIN telegram_media_item i
                USING (channel_id,message_id,attachment_index)
                WHERE o.channel_id=%s AND o.object_name<>i.original_object_name""",
                (self.channel_id,))
            converted_items = cursor.fetchone()[0]
            cursor.execute("""SELECT COALESCE(sum(duplicates),0) FROM (
                SELECT count(*)-1 AS duplicates FROM telegram_media_item
                WHERE channel_id=%s AND original_sha256 IS NOT NULL
                GROUP BY original_sha256 HAVING count(*)>1) repeated""", (self.channel_id,))
            repeated_originals = cursor.fetchone()[0]
            cursor.execute("""SELECT q.state,count(*) FROM telegram_media_output o
                JOIN import_queue q ON q.queue_id=o.queue_id
                WHERE o.channel_id=%s GROUP BY q.state""", (self.channel_id,))
            queue_states = dict(cursor.fetchall())
            cursor.execute("""SELECT op.kind,op.state,count(*) FROM telegram_media_output o
                JOIN import_queue q ON q.queue_id=o.queue_id
                JOIN run_operation op ON op.run_id=q.run_id
                WHERE o.channel_id=%s GROUP BY op.kind,op.state""", (self.channel_id,))
            operation_states = {}
            for kind, operation_state, count in cursor.fetchall():
                operation_states.setdefault(kind, {})[operation_state] = count
            cursor.execute("""SELECT count(*) FROM telegram_media_item
                WHERE channel_id=%s AND last_error_code='partial_video_salvage'""",
                (self.channel_id,))
            partial_video_items = cursor.fetchone()[0]
            cursor.execute("""SELECT COALESCE(r.state,q.state,'not_queued'),count(*)
                FROM telegram_media_output o
                LEFT JOIN import_queue q ON q.queue_id=o.queue_id
                LEFT JOIN media_run r ON r.run_id=q.run_id
                WHERE o.channel_id=%s GROUP BY 1""", (self.channel_id,))
            run_states = dict(cursor.fetchall())
            cursor.execute("""SELECT last_scan_succeeded_at,backfill_complete,last_scanned_message_id,
                scanned_message_count,excluded_message_count
                FROM telegram_channel_state WHERE channel_id=%s""", (self.channel_id,))
            state = cursor.fetchone()
        return {"items": item_states,"archived_original_items":archived_originals,
                "prepared_items":prepared_items,"converted_items":converted_items,
                "repeated_originals":int(repeated_originals),"outputs": outputs,
                "queued_outputs": queued,"queue_states":queue_states,
                "output_handoff":{"waiting_for_processor":
                    queue_states.get("pending",0)+queue_states.get("leased",0),
                    "submitted_to_processor":queue_states.get("submitted",0),
                    "handoff_failed":queue_states.get("failed",0),
                    "not_handed_off":outputs-queued},
                "processing_operations":operation_states,
                "partial_video_items":partial_video_items,
                "run_states":run_states,
                "last_scan_succeeded_at": state[0].isoformat() if state and state[0] else None,
                "backfill_complete": state[1] if state else False,
                "last_scanned_message_id": state[2] if state else 0,
                "scanned_messages": state[3] if state else 0,
                "excluded_messages": state[4] if state else 0}

    def inventory_summary(self) -> dict:
        """Return bounded, non-sensitive samples for planning a processing pilot."""
        with self.transaction() as cursor:
            cursor.execute("""SELECT count(*),
                count(*) FILTER (WHERE mime_type LIKE 'image/%'),
                count(*) FILTER (WHERE mime_type LIKE 'video/%'),
                COALESCE(sum(reported_bytes),0),
                count(*) FILTER (WHERE reported_bytes IS NULL),
                min(message_id),max(message_id)
                FROM telegram_media_item WHERE channel_id=%s""", (self.channel_id,))
            total, images, videos, bytes_reported, unknown_bytes, first, last = cursor.fetchone()
            cursor.execute("""SELECT count(*) FILTER (WHERE reported_bytes>26214400
                    AND mime_type LIKE 'image/%'),
                count(*) FILTER (WHERE reported_bytes>262144000
                    AND mime_type LIKE 'video/%'),
                count(*) FILTER (WHERE mime_type LIKE 'video/%'
                    AND mime_type<>'video/mp4'),
                count(*) FILTER (WHERE grouped_id IS NOT NULL)
                FROM telegram_media_item WHERE channel_id=%s""", (self.channel_id,))
            large_images, large_videos, non_mp4_videos, album_items = cursor.fetchone()
            cursor.execute("""SELECT
                count(*) FILTER (WHERE reported_bytes < 26214400),
                count(*) FILTER (WHERE reported_bytes >= 26214400 AND reported_bytes < 262144000),
                count(*) FILTER (WHERE reported_bytes >= 262144000 AND reported_bytes < 1073741824),
                count(*) FILTER (WHERE reported_bytes >= 1073741824)
                FROM telegram_media_item WHERE channel_id=%s""", (self.channel_id,))
            size_bands = cursor.fetchone()
            cursor.execute("""SELECT message_id,mime_type,reported_bytes,grouped_id
                FROM telegram_media_item WHERE channel_id=%s
                ORDER BY message_id LIMIT 5""", (self.channel_id,))
            oldest = cursor.fetchall()
            cursor.execute("""SELECT message_id,mime_type,reported_bytes,grouped_id
                FROM telegram_media_item WHERE channel_id=%s AND mime_type LIKE 'image/%'
                ORDER BY reported_bytes DESC NULLS LAST,message_id LIMIT 5""", (self.channel_id,))
            largest_images = cursor.fetchall()
            cursor.execute("""SELECT message_id,mime_type,reported_bytes,grouped_id
                FROM telegram_media_item WHERE channel_id=%s AND mime_type LIKE 'video/%'
                ORDER BY reported_bytes DESC NULLS LAST,message_id LIMIT 5""", (self.channel_id,))
            largest_videos = cursor.fetchall()
            cursor.execute("""SELECT message_id,mime_type,reported_bytes,grouped_id
                FROM telegram_media_item WHERE channel_id=%s
                ORDER BY reported_bytes DESC NULLS LAST,message_id LIMIT 5""", (self.channel_id,))
            largest = cursor.fetchall()
            cursor.execute("""SELECT message_id,mime_type,reported_bytes,grouped_id
                FROM telegram_media_item WHERE channel_id=%s
                AND (grouped_id IS NOT NULL OR
                     (mime_type LIKE 'video/%' AND mime_type<>'video/mp4'))
                ORDER BY message_id LIMIT 10""", (self.channel_id,))
            special = cursor.fetchall()
            cursor.execute("""SELECT scanned_message_count,excluded_message_count
                FROM telegram_channel_state WHERE channel_id=%s""", (self.channel_id,))
            scan_totals = cursor.fetchone() or (0,0)
        def samples(rows):
            return [dict(zip(("message_id","mime_type","reported_bytes","grouped_id"),row))
                    for row in rows]
        return {"total_items":total,"images":images,"videos":videos,
                "scanned_messages":scan_totals[0],"excluded_messages":scan_totals[1],
                "reported_total_bytes":int(bytes_reported),"unknown_size_items":unknown_bytes,
                "first_message_id":first,"last_message_id":last,
                "over_25_mib_images":large_images,"over_250_mib_videos":large_videos,
                "non_mp4_videos":non_mp4_videos,"album_items":album_items,
                "size_bands":{"under_25_mib":size_bands[0],"25_to_250_mib":size_bands[1],
                              "250_mib_to_1_gib":size_bands[2],"at_least_1_gib":size_bands[3]},
                "samples":{"oldest":samples(oldest),"largest":samples(largest),
                           "largest_images":samples(largest_images),
                           "largest_videos":samples(largest_videos),
                           "album_or_non_mp4":samples(special)}}

    def requeue(self, message_id: int, index: int) -> None:
        with self.transaction() as cursor:
            cursor.execute("""UPDATE telegram_media_item SET state=CASE
                WHEN original_object_name IS NULL THEN 'pending' ELSE 'archived' END,
                attempts=0,next_attempt_at=now(),last_error_code=NULL,updated_at=now()
                WHERE channel_id=%s AND message_id=%s AND attachment_index=%s
                AND state='needs_review'""", (self.channel_id,message_id,index))
            if cursor.rowcount != 1:
                raise ValueError("A needs_review item with that ID was not found")


class Archive:
    def __init__(self, project: str, bucket_name: str, key: bytes):
        self.bucket = storage.Client(project=project).bucket(bucket_name)
        self.key = key

    def upload(self, source: Path, name: str, content_type: str) -> dict:
        digest = hashlib.sha256()
        with source.open("rb") as stream:
            for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
                digest.update(chunk)
        expected = digest.hexdigest()
        size = source.stat().st_size
        if size <= 0:
            raise NeedsReview("Downloaded media is empty")
        blob = self.bucket.blob(name, encryption_key=self.key, chunk_size=8 * 1024 * 1024)
        try:
            blob.upload_from_filename(str(source),content_type=content_type,if_generation_match=0)
        except PreconditionFailed:
            pass
        blob.reload()
        if not has_customer_encryption(blob) or int(blob.size) != size:
            raise RuntimeError("Archived object metadata differs from downloaded media")
        # A timeout after successful upload must not convert a different object into a receipt.
        remote_digest = hashlib.sha256()
        with blob.open("rb",if_generation_match=int(blob.generation)) as stream:
            for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
                remote_digest.update(chunk)
        if remote_digest.hexdigest() != expected:
            raise RuntimeError("Archived object digest differs from downloaded media")
        return {"object_name":name,"generation":int(blob.generation),"sha256":expected,
                "bytes":size,"content_type":content_type}

    def restore_original(self, item: dict, target: Path) -> dict:
        """Recover exactly the previously checkpointed original, never a newer object."""
        generation = int(item["original_generation"])
        blob = self.bucket.blob(item["original_name"],encryption_key=self.key,
                                generation=generation)
        blob.reload(if_generation_match=generation)
        if (int(blob.generation) != generation or int(blob.size) != item["original_bytes"]
                or not has_customer_encryption(blob)):
            raise RuntimeError("Archived original metadata differs from its SQL receipt")
        blob.download_to_filename(str(target),if_generation_match=generation)
        digest = hashlib.sha256()
        with target.open("rb") as stream:
            for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
                digest.update(chunk)
        if target.stat().st_size != item["original_bytes"] or digest.hexdigest() != item["original_sha256"]:
            raise RuntimeError("Archived original bytes differ from its SQL receipt")
        return {"object_name":item["original_name"],"generation":generation,
                "sha256":item["original_sha256"],"bytes":item["original_bytes"],
                "content_type":blob.content_type or item["mime"] or "application/octet-stream"}


class LeaseHeartbeat:
    def __init__(self, repository: Repository, item):
        self.repository, self.item = repository, item
        self.stop = threading.Event()
        self.error = None
        self.thread = threading.Thread(target=self._run,daemon=True)

    def _run(self):
        while not self.stop.wait(60):
            try:
                self.repository.heartbeat(self.item)
            except Exception as error:
                self.error = error
                return

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join(timeout=10)
        if self.error:
            raise self.error


def handoff(repo: Repository, queue: ImportQueue, archive: Archive, item, principal: str,
            page_url: str | None) -> None:
    outputs = repo.outputs(item)
    expected = item["expected_outputs"]
    if expected is None or len(outputs) != expected:
        raise RuntimeError("Telegram output inventory is incomplete")
    for output in outputs:
        if output["queue_id"]:
            continue
        payload = {"handling_policy":"retain_and_enroll","selection_policy":"all_tracks",
                   "source":{"kind":"archive","bucket":archive.bucket.name,
                             "object_name":output["object_name"],"generation":output["generation"],
                             "sha256":output["sha256"],"bytes":output["bytes"],
                             "content_type":output["content_type"],"page_url":page_url}}
        validate_payload(payload)
        queue_id = queue.enqueue(batch_id(repo.channel_id),principal,output["key"],payload)
        repo.mark_queued(item,output["segment"],queue_id)
    repo.finish_item(item)


async def scan(telegram: TelegramClient, channel, repo: Repository, *, weekly: bool = False) -> dict:
    state = repo.state()
    backfill = not state["complete"]
    if not backfill and not weekly:
        return {"phase":"already_inventoried","scanned":0,"media_found":0,
                "snapshot_max_id":state["last_scanned"]}
    latest = await telegram.get_messages(channel,limit=1)
    current_max = latest[0].id if latest else 0
    snapshot = state["snapshot"] if backfill and state["snapshot"] is not None else current_max
    cursor = state["cursor"] if backfill else state["last_scanned"]
    repo.begin_scan(snapshot,backfill=backfill)
    seen = selected = 0
    async for message in telegram.iter_messages(
            channel,min_id=cursor,max_id=snapshot+1,reverse=True,wait_time=1):
        if message.id > snapshot:
            continue
        selected += int(repo.record_message(message,backfill=backfill))
        seen += 1
    repo.finish_scan(snapshot,backfill=backfill,scanned=seen,excluded=seen-selected)
    return {"phase":"backfill" if backfill else "weekly","scanned":seen,
            "media_found":selected,"snapshot_max_id":snapshot}


async def process_item(telegram: TelegramClient, channel, repo: Repository,
                       queue: ImportQueue, archive: Archive, item, scratch: Path,
                       principal: str, page_url: str | None) -> None:
    with LeaseHeartbeat(repo,item):
        if item["expected_outputs"] is not None:
            handoff(repo,queue,archive,item,principal,page_url)
            return
        work = scratch / f"{item['message_id']}-{item['index']}"
        work.mkdir(mode=0o700,parents=True,exist_ok=True)
        declared = item["original_bytes"] or item["reported_bytes"] or 0
        if declared and shutil.disk_usage(work).free < declared * 3 + 10 * 1024**3:
            raise LowDiskError("Scratch disk cannot hold this item and conversion files")
        # Scratch is not authoritative. Start clean after a stopped VM or interrupted download.
        for old in work.iterdir():
            if old.is_file(): old.unlink()
        try:
            if item["original_name"]:
                ext = Path(item["original_name"]).suffix
                source = work / f"original{ext}"
                original = archive.restore_original(item,source)
                guessed = original["content_type"]
                media_type = item["mime"] or mimetypes.guess_type(source.name)[0] or guessed
                if media_type.startswith("image/"):
                    kind = "image"
                elif media_type.startswith("video/"):
                    kind = "video"
                else:
                    raise NeedsReview("Archived original media type is unknown")
            else:
                message = await telegram.get_messages(channel,ids=item["message_id"])
                if not message or classify(message) is None:
                    raise NeedsReview("Telegram message is unavailable or its media changed")
                media_id = getattr(getattr(message,"photo",None) or
                                   getattr(message,"document",None),"id",None)
                # Inventory freezes media identity; edits require human review.
                with repo.transaction() as cursor:
                    cursor.execute("""SELECT media_id FROM telegram_media_item WHERE channel_id=%s
                        AND message_id=%s AND attachment_index=%s""",
                        (repo.channel_id,item["message_id"],item["index"]))
                    original_media_id = cursor.fetchone()[0]
                if original_media_id != media_id:
                    raise NeedsReview("Telegram message media changed after inventory")
                try:
                    path = await telegram.download_media(message,file=str(work / "original"))
                except FileReferenceExpiredError:
                    message = await telegram.get_messages(channel,ids=item["message_id"])
                    path = await telegram.download_media(message,file=str(work / "original"))
                if not path:
                    raise NeedsReview("Telegram media download returned no file")
                source = Path(path)
                if source.parent != work or not source.is_file():
                    raise RuntimeError("Telegram download escaped scratch directory")
                if item["reported_bytes"] and source.stat().st_size != item["reported_bytes"]:
                    raise NeedsReview("Telegram download size differs from inventory")
                kind = classify(message)
                guessed = mimetypes.guess_type(source.name)[0] or item["mime"] or "application/octet-stream"
                ext = source.suffix.lower() or (".jpg" if kind == "image" else ".bin")
                original_name = (f"videos/telegram/{repo.channel_id}/original/"
                                 f"{item['message_id']}-{item['index']}{ext}")
                original = archive.upload(source,original_name,guessed)
                repo.save_original(item,original)
                item["original_name"] = original_name
            if shutil.disk_usage(work).free < source.stat().st_size * 2 + 10 * 1024**3:
                raise LowDiskError("Scratch disk is too full to convert this item")
            outputs = image_outputs(source,work) if kind == "image" else video_outputs(source,work)
            for output in outputs:
                if output.path == source and guessed == output.content_type:
                    receipt = original
                else:
                    suffix = ".jpg" if output.content_type == "image/jpeg" else (
                        ".png" if output.content_type == "image/png" else ".mp4")
                    name = (f"videos/telegram/{repo.channel_id}/processed/v{VERSION}/"
                            f"{item['message_id']}-{item['index']}-{output.segment_index}{suffix}")
                    receipt = archive.upload(output.path,name,output.content_type)
                repo.save_output(item,output.segment_index,receipt,output)
            repo.set_expected_outputs(item,len(outputs))
            item["expected_outputs"] = len(outputs)
            handoff(repo,queue,archive,item,principal,page_url)
        finally:
            shutil.rmtree(work,ignore_errors=True)


def checkpoint_flood_wait(repo: Repository, item: dict,
                          error: FloodWaitError | FloodPremiumWaitError) -> None:
    # Telegram's download limit applies to the user account, not to one file.
    # Neither this item nor its peers should exhaust the five-attempt review limit.
    server_seconds = int(error.seconds)
    seconds = max(60,server_seconds)
    repo.release(item,"flood_wait",capacity=True,retry_seconds=seconds)
    repo.defer_downloads(seconds)
    log_item_event("flood_wait",item,alert=False,retry_seconds=seconds,
                   server_wait_seconds=server_seconds,error_type=type(error).__name__)


def create_telegram_client(session: str, api_id: int, api_hash: str) -> TelegramClient:
    # Telethon retries file-part requests in place for short waits. This keeps
    # already downloaded bytes instead of restarting the file after every wait.
    return TelegramClient(StringSession(session),api_id,api_hash,receive_updates=False,
                          flood_sleep_threshold=300,raise_last_call_error=True)


async def main_async(args) -> None:
    project = os.getenv("FACE_PROJECT_ID","teak-banner-dome")
    configured_ids = channel_ids(project)
    database = Database(os.environ["FACE_CLOUD_SQL_INSTANCE"],os.environ["FACE_DB_USER"],
                        os.environ.get("FACE_DB_NAME","face_index"),
                        os.environ.get("FACE_CLOUD_SQL_IP_TYPE","PRIVATE"))
    repos = {channel_id: Repository(database,channel_id) for channel_id in configured_ids}
    try:
        if args.command == "status":
            print(json.dumps({str(ident): repo.counts() for ident,repo in repos.items()},sort_keys=True))
            return
        if args.command == "requeue":
            repo = repos[args.channel_id]
            repo.requeue(args.message_id,args.attachment_index)
            print(json.dumps({"channel_id":args.channel_id,"requeued_message_id":args.message_id,
                              "attachment_index":args.attachment_index}))
            return
        api_id = int(secret(project,"api-id"))
        api_hash = secret(project,"api-hash")
        session = secret(project,"session")
        telegram = create_telegram_client(session,api_id,api_hash)
        await telegram.connect()
        try:
            if not await telegram.is_user_authorized():
                raise RuntimeError("Telegram user session is revoked")
            channels = {}
            async for dialog in telegram.iter_dialogs():
                ident = getattr(dialog.entity,"id",None)
                if ident in repos and dialog.is_channel:
                    channels[ident] = dialog.entity
            if len(channels) != len(repos):
                raise RuntimeError("A configured Telegram channel is not accessible")
            for ident,repo in repos.items():
                result = await scan(telegram,channels[ident],repo,weekly=args.command == "weekly")
                if args.command == "inventory":
                    result["inventory"] = repo.inventory_summary()
                print(json.dumps({"channel_id":ident,**result},sort_keys=True))
            if args.command == "inventory":
                return
            csek = load_csek_secret(project,os.getenv("FACE_CSEK_SECRET","face-batch-gcs-csek"))
            archive = Archive(project,os.getenv("FACE_BUCKET","teak-banner-dome-bulk-videos"),csek)
            queue = ImportQueue(database)
            scratch = Path(os.getenv("FACE_TELEGRAM_SCRATCH","/scratch/telegram"))
            scratch.mkdir(mode=0o700,parents=True,exist_ok=True)
            principal = os.environ["FACE_SUBMISSION_PRINCIPAL"]
            deadline = time.monotonic()+min(args.max_seconds,6*24*3600)
            processed = 0
            stop = False
            while processed < args.max_items and time.monotonic() < deadline and not stop:
                claimed = False
                for ident,repo in repos.items():
                    if processed >= args.max_items or time.monotonic() >= deadline:
                        break
                    item = repo.claim(args.pilot_message_ids)
                    if item is None:
                        continue
                    claimed = True
                    channel = channels[ident]
                    username = getattr(channel,"username",None)
                    page_url = f"https://t.me/{username}/{item['message_id']}" if username else None
                    try:
                        await process_item(telegram,channel,repo,queue,archive,item,scratch,
                                           principal,page_url)
                    except QueueFull:
                        repo.release(item,"queue_full",capacity=True)
                        log_item_event("queue_full",item,alert=False,channel_id=ident)
                        stop = True
                        break
                    except LowDiskError:
                        repo.release(item,"low_disk",capacity=True)
                        log_item_event("low_disk",item,channel_id=ident)
                        stop = True
                        break
                    except (FloodWaitError,FloodPremiumWaitError) as error:
                        checkpoint_flood_wait(repo,item,error)
                        stop = True
                        break
                    except NeedsReview:
                        repo.release(item,"media_needs_review",terminal=True)
                        log_item_event("media_needs_review",item,channel_id=ident)
                    except (AuthKeyUnregisteredError,SessionRevokedError,
                            UserDeactivatedError,UserDeactivatedBanError) as error:
                        repo.release(item,"session_revoked",retry_seconds=3600)
                        log_item_event("session_revoked",item,channel_id=ident)
                        raise RuntimeError("Telegram user session is revoked") from error
                    except Exception as error:
                        repo.release(item,"transient_failure")
                        log_item_event("transient_failure",item,channel_id=ident,
                                       error_type=type(error).__name__)
                    processed += 1
                if not claimed:
                    break
            print(json.dumps({"processed_this_pass":processed,
                              "status":{str(ident):repo.counts() for ident,repo in repos.items()}},
                             sort_keys=True))
        finally:
            await telegram.disconnect()
    finally:
        database.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=("inventory","run","weekly","status","requeue"))
    parser.add_argument("--max-items",type=int,default=1_000_000)
    parser.add_argument("--max-seconds",type=int,default=6*24*3600)
    parser.add_argument("--message-id",type=int)
    parser.add_argument("--channel-id",type=int)
    parser.add_argument("--attachment-index",type=int,default=0)
    parser.add_argument("--pilot-message-ids",help="Comma-separated inventory message IDs for a bounded pilot")
    args = parser.parse_args()
    if args.max_items <= 0 or args.max_seconds <= 0:
        parser.error("Limits must be positive")
    if args.command == "requeue" and (args.message_id is None or args.message_id <= 0 or args.attachment_index < 0):
        parser.error("requeue requires a positive --message-id and nonnegative --attachment-index")
    if args.command == "requeue" and args.channel_id is None:
        parser.error("requeue requires --channel-id")
    if args.pilot_message_ids:
        if args.command != "run" or args.max_items > 50:
            parser.error("Pilot IDs require run with --max-items at most 50")
        try:
            ids = [int(value) for value in args.pilot_message_ids.split(",")]
        except ValueError:
            parser.error("Pilot message IDs must be comma-separated positive integers")
        if not ids or len(ids) > 50 or len(ids) != len(set(ids)) or any(value <= 0 for value in ids):
            parser.error("Pilot requires 1-50 distinct positive message IDs")
        args.pilot_message_ids = ids
    else:
        args.pilot_message_ids = None
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
