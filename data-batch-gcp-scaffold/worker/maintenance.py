from __future__ import annotations

import uuid
import random
import time
from dataclasses import dataclass

from google.api_core.exceptions import GoogleAPIError, NotFound

EXPIRATION_BATCH_SIZE = 100
MAINTENANCE_SECONDS = 600


@dataclass(frozen=True)
class CleanupObject:
    cleanup_id: str
    object_name: str
    generation: int
    lease_owner: str
    attempt_count: int
    object_bucket: str | None = None


class MaintenanceRepository:
    def __init__(self, database, lease_seconds: int = 300):
        self.database = database
        self.lease_seconds = lease_seconds

    def expire_runs(self) -> int:
        connection = self.database.connect()
        cursor = connection.cursor()
        try:
            cursor.execute("SET LOCAL statement_timeout = '120s'")
            # Several maintenance jobs can be invoked at once. Only one may
            # sweep media_run; other jobs can still drain cleanup leases.
            cursor.execute("SELECT pg_try_advisory_xact_lock(8675311)")
            if not cursor.fetchone()[0]:
                connection.commit()
                return 0
            cursor.execute(
                """WITH due AS (
                       SELECT run_id FROM media_run
                       WHERE expires_at <= now() AND state <> 'expired'
                       ORDER BY expires_at,run_id
                       FOR UPDATE SKIP LOCKED LIMIT %s
                   ) UPDATE media_run run SET state = 'expired', cancel_requested = true,
                          outcome = NULL, retryable = false,
                          updated_at = now(), completed_at = COALESCE(completed_at, now()),
                          row_version = row_version + 1
                   FROM due WHERE run.run_id=due.run_id
                   RETURNING run.run_id""",
                (EXPIRATION_BATCH_SIZE,),
            )
            expired_ids = [str(row[0]) for row in cursor.fetchall()]
            if not expired_ids:
                connection.commit()
                return 0
            cursor.execute(
                """INSERT INTO run_cleanup_object
                     (run_id, object_name, object_generation)
                   SELECT run_id, object_name, object_generation FROM media_run
                   WHERE run_id = ANY(%s::uuid[]) AND object_name IS NOT NULL
                     AND object_generation IS NOT NULL
                   UNION ALL
                   SELECT run_id, preview_object_name, preview_generation
                   FROM submission_face_group WHERE run_id = ANY(%s::uuid[])
                   UNION ALL
                   SELECT run_id, representative_object_name, representative_generation
                   FROM submission_face_group WHERE run_id = ANY(%s::uuid[])
                     AND representative_object_name IS NOT NULL
                     AND representative_generation IS NOT NULL
                   ON CONFLICT (object_name, object_generation) DO NOTHING""",
                (expired_ids, expired_ids, expired_ids),
            )
            cursor.execute(
                """DELETE FROM submission_face_group face
                   USING media_run run
                   WHERE face.run_id=run.run_id AND run.run_id=ANY(%s::uuid[])
                     AND run.handling_policy='search_then_discard'""",
                (expired_ids,),
            )
            connection.commit()
            return len(expired_ids)
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def claim_cleanup(self) -> CleanupObject | None:
        connection = self.database.connect()
        cursor = connection.cursor()
        owner = str(uuid.uuid4())
        try:
            cursor.execute(
                """WITH candidate AS (
                     SELECT cleanup_id FROM run_cleanup_object
                     WHERE state = 'queued' OR
                           (state = 'leased' AND lease_expires_at < now())
                     ORDER BY created_at, cleanup_id
                     FOR UPDATE SKIP LOCKED LIMIT 1
                   )
                   UPDATE run_cleanup_object cleanup
                   SET state = 'leased', lease_owner = %s,
                       lease_expires_at = now() + (%s * interval '1 second'),
                       attempt_count = attempt_count + 1, updated_at = now()
                   FROM candidate WHERE cleanup.cleanup_id = candidate.cleanup_id
                   RETURNING cleanup.cleanup_id, cleanup.object_name,
                             cleanup.object_generation, cleanup.attempt_count, cleanup.object_bucket""",
                (owner, self.lease_seconds),
            )
            row = cursor.fetchone()
            connection.commit()
            if not row:
                return None
            return CleanupObject(
                str(row[0]), str(row[1]), int(row[2]), owner, int(row[3]), row[4]
            )
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def unresolved_uploads(self) -> list[tuple[str, str]]:
        connection = self.database.connect()
        cursor = connection.cursor()
        try:
            cursor.execute(
                """SELECT run_id, object_name FROM media_run
                   WHERE state IN ('cancelled','expired') AND source_kind = 'upload'
                     AND object_name IS NOT NULL AND object_generation IS NULL"""
            )
            return [(str(row[0]), str(row[1])) for row in cursor.fetchall()]
        finally:
            connection.rollback()
            cursor.close()
            connection.close()

    def record_orphan(self, run_id: str, object_name: str, generation: int) -> None:
        connection = self.database.connect()
        cursor = connection.cursor()
        try:
            cursor.execute(
                """UPDATE media_run SET object_generation = %s, updated_at = now()
                   WHERE run_id = %s AND object_name = %s AND object_generation IS NULL""",
                (generation, run_id, object_name),
            )
            cursor.execute(
                """INSERT INTO run_cleanup_object
                     (run_id, object_name, object_generation)
                   VALUES (%s,%s,%s)
                   ON CONFLICT (object_name, object_generation) DO NOTHING""",
                (run_id, object_name, generation),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def finish_cleanup(
        self, item: CleanupObject, error_code: str | None = None
    ) -> None:
        connection = self.database.connect()
        cursor = connection.cursor()
        try:
            retry = error_code is not None and item.attempt_count < 5
            state = "queued" if retry else ("failed" if error_code else "succeeded")
            cursor.execute(
                """UPDATE run_cleanup_object SET state = %s, last_error_code = %s,
                          lease_owner = NULL, lease_expires_at = NULL, updated_at = now()
                   WHERE cleanup_id = %s AND state = 'leased' AND lease_owner = %s""",
                (state, error_code, item.cleanup_id, item.lease_owner),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def claim_gallery_cleanup(self) -> CleanupObject | None:
        connection = self.database.connect()
        cursor = connection.cursor()
        owner = str(uuid.uuid4())
        try:
            cursor.execute(
                """WITH candidate AS (
                     SELECT cleanup_id FROM gallery_cleanup_object
                     WHERE delete_after <= now() AND
                       (state = 'queued' OR (state = 'leased' AND lease_expires_at < now()))
                     ORDER BY delete_after, cleanup_id
                     FOR UPDATE SKIP LOCKED LIMIT 1
                   )
                   UPDATE gallery_cleanup_object cleanup
                   SET state = 'leased', lease_owner = %s,
                       lease_expires_at = now() + (%s * interval '1 second'),
                       attempt_count = attempt_count + 1, updated_at = now()
                   FROM candidate WHERE cleanup.cleanup_id = candidate.cleanup_id
                   RETURNING cleanup.cleanup_id, cleanup.object_name,
                             cleanup.object_generation, cleanup.attempt_count""",
                (owner, self.lease_seconds),
            )
            row = cursor.fetchone()
            connection.commit()
            if not row:
                return None
            return CleanupObject(
                str(row[0]), str(row[1]), int(row[2]), owner, int(row[3])
            )
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def finish_gallery_cleanup(
        self, item: CleanupObject, error_code: str | None = None
    ) -> None:
        connection = self.database.connect()
        cursor = connection.cursor()
        try:
            retry = error_code is not None and item.attempt_count < 5
            state = "queued" if retry else ("failed" if error_code else "succeeded")
            cursor.execute(
                """UPDATE gallery_cleanup_object SET state = %s, last_error_code = %s,
                          lease_owner = NULL, lease_expires_at = NULL, updated_at = now()
                   WHERE cleanup_id = %s AND state = 'leased' AND lease_owner = %s
                   RETURNING representative_id""",
                (state, error_code, item.cleanup_id, item.lease_owner),
            )
            row = cursor.fetchone()
            if row and state == "succeeded":
                cursor.execute(
                    """DELETE FROM subject_representative_face
                       WHERE representative_id = %s AND NOT active""",
                    (row[0],),
                )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()


def expire_runs_with_retry(repository, *, sleep=time.sleep) -> int:
    for attempt in range(4):
        try:
            return repository.expire_runs()
        except Exception as error:
            if (not any(isinstance(arg, dict) and arg.get("C") == "40P01"
                        for arg in getattr(error, "args", ())) or attempt == 3):
                raise
            sleep(random.uniform(0.25, 0.75) * (attempt + 1))
    raise AssertionError("unreachable")


def maintain(repository, storage, *, deadline=None, clock=time.monotonic) -> dict[str, int]:
    deadline = clock() + MAINTENANCE_SECONDS if deadline is None else deadline
    expired = 0
    while clock() < deadline:
        count = expire_runs_with_retry(repository)
        expired += count
        if count < EXPIRATION_BATCH_SIZE:
            break
    for run_id, object_name in repository.unresolved_uploads():
        if clock() >= deadline:
            break
        try:
            generation = storage.temporary_generation(object_name)
        except NotFound:
            continue
        repository.record_orphan(run_id, object_name, generation)
    deleted = failed = 0
    while clock() < deadline and (item := repository.claim_cleanup()):
        try:
            if item.object_name.startswith("training-media/"):
                storage.delete_retained(
                    item.object_bucket, item.object_name, item.generation
                )
            else:
                storage.delete_temporary(item.object_name, item.generation)
        except NotFound:
            # The idempotent desired state is already true.
            repository.finish_cleanup(item)
            deleted += 1
        except (GoogleAPIError, OSError, RuntimeError, ValueError):
            repository.finish_cleanup(item, "deletion_failed")
            failed += 1
        else:
            repository.finish_cleanup(item)
            deleted += 1
    gallery_deleted = 0
    while clock() < deadline and (item := repository.claim_gallery_cleanup()):
        try:
            storage.delete_gallery_face(item.object_name, item.generation)
        except NotFound:
            repository.finish_gallery_cleanup(item)
            gallery_deleted += 1
        except (GoogleAPIError, OSError, RuntimeError, ValueError):
            repository.finish_gallery_cleanup(item, "gallery_deletion_failed")
            failed += 1
        else:
            repository.finish_gallery_cleanup(item)
            gallery_deleted += 1
    return {
        "expired": expired,
        "deleted": deleted,
        "gallery_deleted": gallery_deleted,
        "failed": failed,
    }
