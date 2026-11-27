from __future__ import annotations

import logging
import os
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

from google.api_core.exceptions import GoogleAPIError

from .config import Settings
from .db import Database
from .hls_fetch import fetch_hotscope_video, fetch_luluvid_video
from .import_queue import ImportQueue
from .ingest_repository import IngestRepository
from .job_invoker import CloudRunJobInvoker
from .maintenance import MaintenanceRepository, maintain
from .secure_fetch import fetch_media
from .source_adapters import resolve_source
from .storage import StorageRepository, load_configured_csek
from .telemetry import configure_logging


def retry_database_capacity(action, *, wait_seconds=90, clock=time.monotonic,
                            sleep=time.sleep):
    """Yield briefly when Cloud SQL's connection slots are full.

    Queue and maintenance state is durable, so a scheduled job can exit cleanly
    after this window and retry on the next invocation.
    """
    deadline = clock() + wait_seconds
    while True:
        try:
            return action()
        except Exception as error:
            current = error
            for _ in range(3):
                if any(isinstance(arg, dict) and arg.get("C") == "53300"
                       for arg in getattr(current, "args", ())):
                    break
                current = getattr(current, "orig", None) or getattr(current, "__cause__", None)
                if current is None:
                    raise
            else:
                raise
            remaining = deadline - clock()
            if remaining <= 0:
                logging.getLogger(__name__).warning("database_connection_capacity")
                return None
            sleep(min(5, remaining))


def drain(
    repository,
    storage,
    *,
    max_bytes: int,
    fetcher=fetch_media,
    resolver=resolve_source,
    hls_fetcher=fetch_hotscope_video,
    luluvid_fetcher=fetch_luluvid_video,
    invoke_detect=lambda _run_id: None,
) -> int:
    completed = 0
    while work := repository.claim_fetch():
        started = time.monotonic()
        try:
            if work.source_kind == "archive":
                object_name, generation, size = storage.archive_to_temporary(
                    work, max_bytes
                )
                source = SimpleNamespace(source_adapter="archive-object")
                fetched = SimpleNamespace(
                    final_url="",
                    content_type=work.content_type,
                    sha256=work.archive_sha256,
                )
            else:
                source = resolver(work.source_url)
                if source.source_adapter == "hotscope":
                    fetched = hls_fetcher(source.final_url, page_url=source.page_url, max_bytes=max_bytes)
                elif (source.source_adapter in {"luluvid", "justpaste"}
                      and urlsplit(source.final_url).path.lower().endswith(".m3u8")):
                    fetched = luluvid_fetcher(source.final_url, page_url=source.page_url,
                                              referer=source.media_referer, max_bytes=max_bytes)
                else:
                    options = {"referer": source.media_referer} if source.media_referer else {}
                    fetched = fetcher(source.final_url, max_bytes=max_bytes, **options)
                object_name, generation, size = storage.upload_temporary(
                    work.run_id,
                    fetched.data,
                    fetched.content_type,
                    fetched.sha256,
                )
            if repository.complete_fetch(
                work,
                final_url=fetched.final_url,
                source_adapter=source.source_adapter,
                content_type=fetched.content_type,
                sha256=fetched.sha256,
                object_name=object_name,
                generation=generation,
                size=size,
            ):
                completed += 1
                invoke_detect(work.run_id)
        except (ValueError, RuntimeError, GoogleAPIError) as error:
            rejected = isinstance(error, ValueError)
            repository.fail_fetch(
                work,
                "source_rejected" if rejected else "fetch_failed",
                retryable=not rejected,
            )
        finally:
            logging.getLogger(__name__).info('processing_phase', extra={
                'phase': 'fetch', 'run_id': work.run_id,
                'duration_seconds': round(time.monotonic() - started, 3),
            })
    return completed


def dispatch_until_idle(queue, repository, fetch, invokers, *, deadline, clock=time.monotonic, sleep=time.sleep):
    """Reuse one CPU dispatcher while queued videos wait for processing slots."""
    while clock() < deadline:
        for run_id, mode in repository.recover_processing():
            invokers[mode](run_id)
        queue.dispatch(lambda _: None)
        fetch()
        if not queue.has_pending():
            return
        sleep(min(5, max(0, deadline - clock())))


def main() -> None:
    # Leave enough of the 900-second Cloud Run task limit for connection
    # retries, releasing the dispatcher lease, and container shutdown.
    deadline = time.monotonic() + 600
    configure_logging()
    settings = Settings.from_env()
    settings.validate()
    database = Database(
        settings.cloud_sql_instance,
        settings.db_user,
        settings.db_name,
        settings.cloud_sql_ip_type,
    )
    csek = load_configured_csek(
        settings.project_id, settings.csek_file, settings.csek_secret
    )
    storage = StorageRepository(
        settings.project_id,
        settings.bucket,
        settings.source_prefix,
        settings.staging_prefix,
        csek,
    )
    queue = ImportQueue(database)
    owner = None
    try:
        if os.getenv("FACE_INGEST_MODE", "drain") == "maintenance":
            retry_database_capacity(lambda: maintain(MaintenanceRepository(database), storage,
                                                     deadline=deadline))
            return
        owner = retry_database_capacity(queue.acquire_dispatch)
        if owner is None:
            return
        invokers = {mode: CloudRunJobInvoker(
                settings.project_id,
                os.getenv("FACE_REGION", "us-central1"),
                os.getenv("FACE_INTERACTIVE_JOB", "face-interactive-gpu"),
                env={"FACE_INTERACTIVE_MODE": mode},
            ) for mode in ('detect','match')}
        repository = IngestRepository(database)
        dispatch_until_idle(
            queue, repository,
            lambda: drain(repository, storage,
                          max_bytes=int(os.getenv("FACE_MAX_INGEST_BYTES", "262144000")),
                          invoke_detect=invokers['detect']),
            invokers, deadline=deadline,
        )
    finally:
        try:
            if owner is not None:
                retry_database_capacity(lambda: queue.release_dispatch(owner))
        finally:
            database.close()


if __name__ == "__main__":
    main()
