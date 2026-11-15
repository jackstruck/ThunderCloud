from worker.ingest_drain import drain
from worker.ingest_repository import FetchWork
from worker.secure_fetch import FetchResult
from worker.source_adapters import ResolvedSource


class Repository:
    def __init__(self):
        self.work = [
            FetchWork(
                "operation",
                "00000000-0000-4000-8000-000000000000",
                "https://example.test/a.jpg",
                1,
                "lease",
            )
        ]
        self.completed = []
        self.failed = []

    def claim_fetch(self):
        return self.work.pop(0) if self.work else None

    def complete_fetch(self, work, **values):
        self.completed.append((work, values))
        return True

    def fail_fetch(self, work, code, retryable):
        self.failed.append((work, code, retryable))


class Storage:
    def upload_temporary(self, run_id, data, content_type, digest):
        assert data == b"\xff\xd8\xffimage"
        return f"submissions-temporary/{run_id}/source.jpg", 3, len(data)


def test_drain_fetches_uploads_and_advances_work():
    repository = Repository()

    def fetcher(url, *, max_bytes):
        assert max_bytes == 100
        return FetchResult(url, "image/jpeg", b"\xff\xd8\xffimage", "a" * 64)

    resolver = lambda url: ResolvedSource(url, "direct")
    assert (
        drain(
            repository,
            Storage(),
            max_bytes=100,
            fetcher=fetcher,
            resolver=resolver,
        )
        == 1
    )
    assert not repository.failed
    assert repository.completed[0][1]["generation"] == 3


def test_policy_rejection_is_terminal_and_sanitized():
    repository = Repository()

    def fetcher(*_args, **_kwargs):
        raise ValueError("internal detail")

    assert (
        drain(
            repository,
            Storage(),
            max_bytes=100,
            fetcher=fetcher,
            resolver=lambda url: ResolvedSource(url, "direct"),
        )
        == 0
    )
    assert repository.failed[0][1:] == ("source_rejected", False)


def test_transient_fetch_error_is_retryable():
    repository = Repository()

    def fetcher(*_args, **_kwargs):
        raise RuntimeError("connection failed")

    drain(
        repository,
        Storage(),
        max_bytes=100,
        fetcher=fetcher,
        resolver=lambda url: ResolvedSource(url, "direct"),
    )
    assert repository.failed[0][1:] == ("fetch_failed", True)


def test_hotscope_drain_uses_hls_and_preserves_page_attribution():
    repository = Repository()
    page = 'https://hotscope.tv/video/abc'
    playlist = 'https://cdn.hotscope.tv/videos/abc/playlist.m3u8'
    def hls(url, *, page_url, max_bytes):
        assert (url, page_url, max_bytes) == (playlist, page, 100)
        return FetchResult(page, 'video/mp4', b'\xff\xd8\xffimage', 'a' * 64)
    def direct(*args, **kwargs):
        raise AssertionError('HLS must not use direct MP4 fetching')
    assert drain(repository, Storage(), max_bytes=100, fetcher=direct, hls_fetcher=hls,
                 resolver=lambda url: ResolvedSource(playlist, 'hotscope', page)) == 1
    assert repository.completed[0][1]['final_url'] == page
    assert repository.completed[0][1]['source_adapter'] == 'hotscope'


def test_luluvid_and_justpaste_playlists_use_hls_downloader():
    for adapter in ['luluvid', 'justpaste']:
        repository = Repository()
        page = 'https://luluvid.com/abc'
        playlist = 'https://cdn.example/master.m3u8?token=x'
        def hls(url, *, page_url, referer, max_bytes):
            assert (url, page_url, referer, max_bytes) == (playlist, page, 'https://luluvdo.com/', 100)
            return FetchResult(page, 'video/mp4', b'\xff\xd8\xffimage', 'a' * 64)
        def direct(*args, **kwargs):
            raise AssertionError('playlist passed to direct media downloader')
        assert drain(repository, Storage(), max_bytes=100, fetcher=direct, luluvid_fetcher=hls,
                     resolver=lambda url: ResolvedSource(playlist, adapter, page, 'https://luluvdo.com/')) == 1
        assert repository.completed[0][1]['final_url'] == page
        assert repository.completed[0][1]['source_adapter'] == adapter


def test_dispatcher_reuses_capacity_until_queue_is_empty():
    from unittest.mock import Mock

    from worker.ingest_drain import dispatch_until_idle

    queue, repository, fetch, detect = Mock(), Mock(), Mock(), Mock()
    queue.has_pending.side_effect = [True, False]
    repository.recover_processing.side_effect = [[], [('recovered-run', 'detect')]]
    elapsed = [0]
    def sleep(seconds):
        elapsed[0] += seconds
    dispatch_until_idle(queue, repository, fetch, {'detect': detect},
                        deadline=20, clock=lambda: elapsed[0], sleep=sleep)
    assert queue.dispatch.call_count == fetch.call_count == 2
    detect.assert_called_once_with('recovered-run')
    assert elapsed[0] == 5


def test_dispatcher_yields_at_runtime_limit_with_pending_work():
    from unittest.mock import Mock

    from worker.ingest_drain import dispatch_until_idle

    queue, repository, fetch = Mock(), Mock(), Mock()
    queue.has_pending.return_value = True
    repository.recover_processing.return_value = []
    elapsed = [0]
    def sleep(seconds):
        elapsed[0] += seconds
    dispatch_until_idle(queue, repository, fetch, {}, deadline=7,
                        clock=lambda: elapsed[0], sleep=sleep)
    assert queue.dispatch.call_count == 2
    assert elapsed[0] == 7


def test_database_capacity_retry_recovers_without_losing_dispatch():
    from pg8000.exceptions import DatabaseError
    from worker.ingest_drain import retry_database_capacity

    elapsed = [0]
    attempts = [0]

    def acquire():
        attempts[0] += 1
        if attempts[0] < 3:
            raise DatabaseError({"C": "53300", "M": "connection slots full"})
        return "dispatch-owner"

    assert retry_database_capacity(acquire, wait_seconds=20,
                                   clock=lambda: elapsed[0],
                                   sleep=lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds)) == "dispatch-owner"
    assert attempts[0] == 3
    assert elapsed[0] == 10


def test_database_capacity_retry_yields_to_next_schedule():
    from pg8000.exceptions import DatabaseError
    from worker.ingest_drain import retry_database_capacity

    elapsed = [0]

    def full():
        raise DatabaseError({"C": "53300", "M": "connection slots full"})

    assert retry_database_capacity(full, wait_seconds=6,
                                   clock=lambda: elapsed[0],
                                   sleep=lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds)) is None
    assert elapsed[0] == 6


def test_database_capacity_retry_does_not_hide_other_sql_errors():
    import pytest
    from pg8000.exceptions import DatabaseError
    from worker.ingest_drain import retry_database_capacity

    with pytest.raises(DatabaseError):
        retry_database_capacity(lambda: (_ for _ in ()).throw(
            DatabaseError({"C": "42P01", "M": "missing table"})), wait_seconds=1)
