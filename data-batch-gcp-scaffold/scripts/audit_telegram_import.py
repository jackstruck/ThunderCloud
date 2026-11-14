#!/usr/bin/env python3
"""Audit durable Telegram archive and queue receipts without downloading media."""

from __future__ import annotations

import argparse
import json
import sys

from google.cloud import secretmanager, storage
from google.cloud.sql.connector import Connector, IPTypes

from worker.storage import has_customer_encryption, load_csek_secret


def rows(cursor, channel_id: int, limit: int | None):
    cursor.execute("""SELECT message_id,attachment_index,original_object_name,
        original_generation,original_bytes,expected_output_count
        FROM telegram_media_item WHERE channel_id=%s AND state='queued'
        ORDER BY message_id,attachment_index""", (channel_id,))
    items = cursor.fetchall()
    if limit is not None:
        items = items[:limit]
    keys = [(row[0], row[1]) for row in items]
    if not keys:
        return items, []
    cursor.execute("""SELECT o.message_id,o.attachment_index,o.segment_index,
        o.object_name,o.object_generation,o.sha256,o.object_bytes,o.content_type,
        o.idempotency_key,o.queue_id,q.idempotency_key,q.payload::text,q.state,
        q.run_id,r.source_sha256,r.state
        FROM telegram_media_output o
        LEFT JOIN import_queue q ON q.queue_id=o.queue_id
        LEFT JOIN media_run r ON r.run_id=q.run_id
        WHERE o.channel_id=%s AND (o.message_id,o.attachment_index) IN
            (SELECT message_id,attachment_index FROM telegram_media_item
             WHERE channel_id=%s AND state='queued')
        ORDER BY o.message_id,o.attachment_index,o.segment_index""",
        (channel_id, channel_id))
    outputs = cursor.fetchall()
    if limit is not None:
        selected = set(keys)
        outputs = [row for row in outputs if (row[0], row[1]) in selected]
    return items, outputs


def check_receipts(items, outputs, bucket_name: str):
    problems = []
    by_item = {}
    for row in outputs:
        by_item.setdefault((row[0], row[1]), []).append(row)
    for item in items:
        message_id, index, name, generation, size, expected = item
        label = f"{message_id}:{index}"
        if not name or not generation or not size:
            problems.append((label, "missing_original_receipt"))
        segments = by_item.get((message_id, index), [])
        if expected is None or len(segments) != expected:
            problems.append((label, "incomplete_output_inventory"))
        for row in segments:
            (_, _, segment, object_name, object_generation, sha256, object_bytes,
             content_type, key, queue_id, queue_key, payload_text, queue_state,
             run_id, run_sha256, run_state) = row
            output_label = f"{label}:{segment}"
            if not queue_id or queue_key != key or payload_text is None:
                problems.append((output_label, "missing_or_mismatched_queue_receipt"))
                continue
            payload = json.loads(payload_text)
            source = payload.get("source", {})
            expected_source = {"kind": "archive", "bucket": bucket_name,
                               "object_name": object_name, "generation": object_generation,
                               "sha256": sha256, "bytes": object_bytes,
                               "content_type": content_type}
            if any(source.get(field) != value for field, value in expected_source.items()):
                problems.append((output_label, "queue_source_differs_from_output_receipt"))
            if queue_state not in ("pending", "leased", "submitted"):
                problems.append((output_label, "queue_failed_or_missing"))
            if queue_state == "submitted" and (not run_id or run_sha256 != sha256):
                problems.append((output_label, "run_differs_from_output_receipt"))
            if run_state == "failed":
                problems.append((output_label, "run_failed"))
    return problems


def check_objects(items, outputs, project: str, bucket_name: str, csek_name: str):
    key = load_csek_secret(project, csek_name)
    bucket = storage.Client(project=project).bucket(bucket_name)
    objects = {}
    for message_id, index, name, generation, size, _ in items:
        if name and generation and size:
            objects[(name, generation)] = (size, f"{message_id}:{index}")
    for row in outputs:
        objects[(row[3], row[4])] = (row[6], f"{row[0]}:{row[1]}:{row[2]}")
    problems = []
    for (name, generation), (size, label) in objects.items():
        try:
            blob = bucket.blob(name, generation=int(generation), encryption_key=key)
            blob.reload(if_generation_match=int(generation))
            if int(blob.generation) != generation or int(blob.size) != size:
                problems.append((label, "archive_metadata_differs_from_receipt"))
            elif not has_customer_encryption(blob):
                problems.append((label, "archive_encryption_missing"))
        except Exception as error:
            problems.append((label, f"archive_lookup_{type(error).__name__}"))
    return len(objects), problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel-id", type=int, default=4465483202)
    parser.add_argument("--project", default="teak-banner-dome")
    parser.add_argument("--instance", default="teak-banner-dome:us-central1:face-batch-pg")
    parser.add_argument("--database", default="face_index")
    parser.add_argument("--bucket", default="teak-banner-dome-bulk-videos")
    parser.add_argument("--csek-secret", default="face-batch-gcs-csek")
    parser.add_argument("--limit", type=int, help="Audit the first N completed items")
    parser.add_argument("--verify-gcs", action="store_true",
                        help="Check pinned object metadata in Cloud Storage")
    args = parser.parse_args()
    if args.channel_id <= 0 or args.limit is not None and args.limit <= 0:
        parser.error("channel ID and limit must be positive")
    password = secretmanager.SecretManagerServiceClient().access_secret_version(request={
        "name": f"projects/{args.project}/secrets/face-batch-postgres-admin-password/versions/latest"
    }).payload.data.decode().strip()
    with Connector(refresh_strategy="LAZY") as connector:
        connection = connector.connect(args.instance, "pg8000", user="postgres",
                                       password=password, db=args.database, ip_type=IPTypes.PUBLIC)
        try:
            cursor = connection.cursor()
            try:
                items, outputs = rows(cursor, args.channel_id, args.limit)
            finally:
                cursor.close()
        finally:
            connection.close()
    problems = check_receipts(items, outputs, args.bucket)
    object_count = None
    if args.verify_gcs:
        object_count, object_problems = check_objects(
            items, outputs, args.project, args.bucket, args.csek_secret)
        problems.extend(object_problems)
    print(json.dumps({"audited_items": len(items), "audited_outputs": len(outputs),
                      "audited_objects": object_count, "problems": len(problems),
                      "samples": [{"item": label, "reason": reason}
                                  for label, reason in problems[:20]]}, sort_keys=True))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
