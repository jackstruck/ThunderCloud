from __future__ import annotations

import asyncio
import datetime
import hashlib
import io
import os
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image
from telethon.errors import FloodPremiumWaitError, FloodWaitError

from worker.telegram_conversion import (InvalidColorSpace, Output, image_outputs,
                                        verify_video, video_outputs)
from worker.telegram_import import (Archive, Repository, batch_id, checkpoint_flood_wait,
                                    channel_ids, classify, create_telegram_client, output_key,
                                    process_item, scan)
from worker import telegram_controller
from worker.telegram_controller import start


class FakeRepository:
    def __init__(self):
        self.snapshot = None
        self.cursor = 0
        self.complete = False
        self.last_scanned = 0
        self.scanned_count = 0
        self.excluded_count = 0
        self.rows = set()

    def state(self):
        return {"snapshot": self.snapshot,"cursor": self.cursor,
                "complete": self.complete,"last_scanned": self.last_scanned}

    def begin_scan(self, snapshot, *, backfill):
        if backfill and self.snapshot is None:
            self.snapshot = snapshot

    def record_message(self, message, *, backfill):
        if classify(message):
            self.rows.add(message.id)
        if backfill and message.id > self.cursor:
            self.cursor = max(self.cursor,message.id)
            self.scanned_count += 1
            self.excluded_count += int(classify(message) is None)
        return bool(classify(message))

    def finish_scan(self, snapshot, *, backfill, scanned, excluded):
        if backfill:
            self.complete = True
            self.cursor = snapshot
        else:
            self.scanned_count += scanned
            self.excluded_count += excluded
        self.last_scanned = snapshot


class FakeTelegram:
    def __init__(self, messages):
        self.messages = messages
        self.latest_reads = 0

    async def get_messages(self, _channel, limit):
        assert limit == 1
        self.latest_reads += 1
        return self.messages[-1:] if self.messages else []

    async def iter_messages(self, _channel, *, min_id, max_id, reverse, wait_time):
        assert reverse and wait_time == 1
        for message in self.messages:
            if min_id < message.id < max_id:
                yield message


class InterruptedTelegram(FakeTelegram):
    async def iter_messages(self, _channel, *, min_id, max_id, reverse, wait_time):
        async for item in super().iter_messages(
                _channel,min_id=min_id,max_id=max_id,reverse=reverse,wait_time=wait_time):
            if item.id == 3:
                raise ConnectionError("synthetic interrupted scan")
            yield item


class ReceiptCursor:
    rowcount = 1

    def execute(self, sql, parameters):
        assert sql.count("%s") == len(parameters), (sql.count("%s"),len(parameters))

    def fetchone(self):
        return (0,)

    def close(self):
        pass


class ReceiptConnection:
    def cursor(self):
        return ReceiptCursor()

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


class ReceiptDatabase:
    def connect(self):
        return ReceiptConnection()


class ClaimCursor(ReceiptCursor):
    def __init__(self, calls):
        self.calls = calls

    def execute(self, sql, parameters):
        super().execute(sql,parameters)
        self.calls.append((sql,parameters))

    def fetchone(self):
        return None


class ClaimConnection(ReceiptConnection):
    def __init__(self, calls):
        self.calls = calls

    def cursor(self):
        return ClaimCursor(self.calls)


class ClaimDatabase(ReceiptDatabase):
    def __init__(self):
        self.calls = []

    def connect(self):
        return ClaimConnection(self.calls)


def message(ident, kind="photo"):
    return SimpleNamespace(id=ident, photo=object() if kind == "photo" else None,
                           video=object() if kind == "video" else None,
                           video_note=None,document=None,sticker=None)


class TelegramImportTests(unittest.TestCase):
    def test_channel_ids_normalize_peer_form_and_reject_duplicates(self):
        with patch.dict(os.environ,{"FACE_TELEGRAM_CHANNEL_IDS":"4465483202,-1004467313971"}):
            self.assertEqual(channel_ids("test"),[4465483202,4467313971])
        with patch.dict(os.environ,{"FACE_TELEGRAM_CHANNEL_IDS":"4467313971,-1004467313971"}):
            with self.assertRaises(ValueError):
                channel_ids("test")

    def test_both_flood_waits_pause_downloads_without_consuming_item_attempts(self):
        class Repo:
            def __init__(self): self.calls = []
            def release(self, item, code, **kwargs): self.calls.append(("release",item,code,kwargs))
            def defer_downloads(self, seconds): self.calls.append(("defer",seconds))

        item = {"message_id": 6475,"index": 0,"attempts": 4}
        for error_type in (FloodWaitError,FloodPremiumWaitError):
            repo = Repo()
            with patch("sys.stdout",new_callable=io.StringIO) as stdout:
                checkpoint_flood_wait(repo,item,error_type(None,120))
            self.assertEqual(repo.calls,[("release",item,"flood_wait",
                                          {"capacity":True,"retry_seconds":120}),
                                         ("defer",120)])
            self.assertIn('"event": "flood_wait"',stdout.getvalue())
            self.assertNotIn("transient_failure",stdout.getvalue())

    def test_telegram_client_waits_inside_partial_download_and_preserves_error_type(self):
        with patch("worker.telegram_import.StringSession",return_value="session") as string_session, \
             patch("worker.telegram_import.TelegramClient",return_value=object()) as client:
            create_telegram_client("test-session",123,"test-hash")
        string_session.assert_called_once_with("test-session")
        client.assert_called_once_with("session",123,"test-hash",receive_updates=False,
                                       flood_sleep_threshold=300,raise_last_call_error=True)

    def test_heartbeat_accepts_item_queued_just_before_tick(self):
        repository = Repository(ReceiptDatabase(),4465483202)
        item = {"message_id":905,"index":0,"owner":"00000000-0000-0000-0000-000000000001"}
        cursor = Mock(rowcount=0)
        cursor.fetchone.return_value = ("queued",)
        with patch.object(repository,"transaction",return_value=nullcontext(cursor)):
            repository.heartbeat(item)
        cursor.fetchone.return_value = ("leased",)
        with patch.object(repository,"transaction",return_value=nullcontext(cursor)):
            with self.assertRaisesRegex(RuntimeError,"lease was lost"):
                repository.heartbeat(item)

    def test_backfill_and_weekly_watermark(self):
        repository = FakeRepository()
        client = FakeTelegram([message(1),message(2,"video"),message(3,"text")])
        result = asyncio.run(scan(client,object(),repository))
        self.assertEqual((result["scanned"],result["media_found"]),(3,2))
        self.assertEqual(repository.rows,{1,2})
        self.assertEqual(repository.last_scanned,3)
        self.assertEqual((repository.scanned_count,repository.excluded_count),(3,1))
        client.messages.append(message(4))
        self.assertEqual(asyncio.run(scan(client,object(),repository))["scanned"],0)
        self.assertEqual(client.latest_reads,1)
        result = asyncio.run(scan(client,object(),repository,weekly=True))
        self.assertEqual((result["scanned"],result["media_found"]),(1,1))
        self.assertEqual(client.latest_reads,2)
        self.assertEqual(repository.last_scanned,4)
        self.assertEqual((repository.scanned_count,repository.excluded_count),(4,1))

    def test_interrupted_backfill_resumes_without_skipping_media(self):
        repository = FakeRepository()
        messages = [message(i) for i in range(1,5)]
        with self.assertRaises(ConnectionError):
            asyncio.run(scan(InterruptedTelegram(messages),object(),repository))
        self.assertEqual(repository.cursor,2)
        self.assertFalse(repository.complete)
        self.assertEqual(repository.last_scanned,0)
        self.assertEqual(repository.scanned_count,2)
        result = asyncio.run(scan(FakeTelegram(messages),object(),repository))
        self.assertEqual(result["scanned"],2)
        self.assertEqual(repository.rows,{1,2,3,4})
        self.assertEqual(repository.last_scanned,4)
        self.assertEqual(repository.scanned_count,4)

    def test_interrupted_weekly_scan_does_not_advance_watermark(self):
        repository = FakeRepository()
        repository.complete = True
        repository.last_scanned = 1
        messages = [message(i) for i in range(1,5)]
        with self.assertRaises(ConnectionError):
            asyncio.run(scan(InterruptedTelegram(messages),object(),repository,weekly=True))
        self.assertEqual(repository.last_scanned,1)
        self.assertEqual(repository.scanned_count,0)
        result = asyncio.run(scan(FakeTelegram(messages),object(),repository,weekly=True))
        self.assertEqual(result["scanned"],3)
        self.assertEqual(repository.last_scanned,4)
        self.assertEqual(repository.scanned_count,3)

    def test_stable_keys_and_media_scope(self):
        self.assertEqual(batch_id(4465483202),batch_id(4465483202))
        self.assertNotEqual(output_key(4465483202,1,0,0),output_key(4465483202,1,0,1))
        self.assertIsNone(classify(message(1,"text")))
        self.assertEqual(classify(message(1,"photo")),"image")

    def test_small_generated_media_is_processable(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            photo = root / "photo.jpg"
            Image.new("RGB",(64,64),(30,40,50)).save(photo)
            self.assertEqual(image_outputs(photo,root)[0].path,photo)
            video = root / "video.mp4"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc=size=64x64:rate=4",
                            "-t","1","-c:v","libx264","-pix_fmt","yuv420p",str(video)],
                           check=True,capture_output=True)
            outputs = video_outputs(video,root)
            self.assertEqual(len(outputs),1)
            self.assertEqual(outputs[0].content_type,"video/mp4")

    def test_reserved_h264_color_metadata_is_remuxed(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            clean = root / "clean.mp4"
            source = root / "reserved.mp4"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i",
                            "testsrc=size=64x64:rate=4","-t","1","-c:v","libx264",
                            "-pix_fmt","yuv420p",str(clean)],check=True,capture_output=True)
            subprocess.run(["ffmpeg","-v","error","-i",str(clean),"-c","copy",
                            "-bsf:v","h264_metadata=colour_primaries=3:"
                            "transfer_characteristics=3:matrix_coefficients=3",str(source)],
                           check=True,capture_output=True)
            outputs = video_outputs(source,root)
            self.assertEqual(len(outputs),1)
            self.assertNotEqual(outputs[0].path,source)
            self.assertEqual(outputs[0].content_type,"video/mp4")
            metadata = subprocess.run(["ffprobe","-v","error","-select_streams","v:0",
                                       "-show_entries","stream=color_space,color_primaries,color_transfer",
                                       "-of","json",str(outputs[0].path)],check=True,
                                      capture_output=True,text=True)
            self.assertNotIn("reserved",metadata.stdout)

    def test_decoder_color_error_repairs_unreported_metadata(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            source = root / "source.mp4"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i",
                            "testsrc=size=64x64:rate=4","-t","1","-c:v","libx264",
                            "-pix_fmt","yuv420p",str(source)],check=True,capture_output=True)
            def verify(path, **kwargs):
                if path == source:
                    raise InvalidColorSpace("Video has invalid color metadata")
                return verify_video(path,**kwargs)
            with patch("worker.telegram_conversion.verify_video",side_effect=verify):
                outputs = video_outputs(source,root)
            self.assertEqual(len(outputs),1)
            self.assertNotEqual(outputs[0].path,source)
            self.assertEqual(verify_video(outputs[0].path),1.0)

    def test_large_reserved_video_encodes_from_repaired_remux(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            clean = root / "clean.mp4"
            source = root / "reserved.mp4"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i",
                            "testsrc=size=64x64:rate=4","-t","1","-c:v","libx264",
                            "-pix_fmt","yuv420p",str(clean)],check=True,capture_output=True)
            subprocess.run(["ffmpeg","-v","error","-i",str(clean),"-c","copy",
                            "-bsf:v","h264_metadata=colour_primaries=3:"
                            "transfer_characteristics=3:matrix_coefficients=3",str(source)],
                           check=True,capture_output=True)
            from worker import telegram_conversion
            with patch.object(telegram_conversion,"MAX_VIDEO_BYTES",1), \
                 patch.object(telegram_conversion,"encode_range",
                              wraps=telegram_conversion.encode_range) as encode:
                outputs = video_outputs(source,root)
            self.assertEqual(len(outputs),1)
            self.assertEqual(encode.call_args.args[0],root / "remux.mp4")
            self.assertEqual(verify_video(outputs[0].path),1.0)

    def test_fallback_conversion_uses_video_span_when_audio_outlasts_it(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            source = root / "trailing.mp4"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i",
                            "testsrc=size=64x64:rate=4:duration=1","-f","lavfi","-i",
                            "sine=frequency=440:duration=2","-c:v","libx264","-pix_fmt",
                            "yuv420p","-c:a","aac",str(source)],check=True,capture_output=True)
            from worker.telegram_conversion import NeedsReview
            from worker import telegram_conversion
            def verify(path, **kwargs):
                if path in (source,root / "remux.mp4"):
                    raise NeedsReview("Decoder could not validate input")
                return verify_video(path,**kwargs)
            with patch.object(telegram_conversion,"verify_video",side_effect=verify):
                outputs = video_outputs(source,root)
            self.assertEqual(len(outputs),1)
            self.assertEqual(outputs[0].end_ms,1000)
            self.assertLess(verify_video(outputs[0].path),2)

    def test_unreadable_duration_recovers_all_frames_without_damaged_audio(self):
        from worker import telegram_conversion
        from worker.telegram_conversion import NeedsReview, inspect_video
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.mp4"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i",
                            "testsrc=size=64x64:rate=4:duration=1","-f","lavfi","-i",
                            "sine=frequency=440:duration=1","-c:v","libx264","-pix_fmt",
                            "yuv420p","-c:a","aac",str(source)],check=True,capture_output=True)
            def unreadable_original(path):
                if path == source:
                    raise NeedsReview("Video duration is unknown")
                return inspect_video(path)
            with patch.object(telegram_conversion,"inspect_video",side_effect=unreadable_original):
                outputs = video_outputs(source,root)
            self.assertEqual(len(outputs),1)
            self.assertNotEqual(outputs[0].path,source)
            self.assertEqual(telegram_conversion.decoded_video_stats(source)[0],
                             telegram_conversion.decoded_video_stats(outputs[0].path)[0])
            self.assertFalse(any(stream.get("codec_type") == "audio" for stream in
                                 inspect_video(outputs[0].path)["streams"]))

    def test_unreadable_duration_rejects_missing_recovered_frames(self):
        from worker import telegram_conversion
        from worker.telegram_conversion import NeedsReview, inspect_video
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.mp4"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i",
                            "testsrc=size=64x64:rate=4","-t","1","-c:v","libx264",
                            "-pix_fmt","yuv420p",str(source)],check=True,capture_output=True)
            def unreadable_original(path):
                if path == source:
                    raise NeedsReview("Video duration is unknown")
                return inspect_video(path)
            with patch.object(telegram_conversion,"inspect_video",side_effect=unreadable_original), \
                 patch.object(telegram_conversion,"decoded_video_stats",
                              side_effect=[(4,1.0),(3,1.0)]):
                with self.assertRaisesRegex(NeedsReview,"every original frame"):
                    video_outputs(source,root)

    def test_receipt_checkpoint_queries_bind_all_values(self):
        repository = Repository(ReceiptDatabase(),4465483202)
        item = {"message_id":10,"index":0,"owner":"00000000-0000-0000-0000-000000000001",
                "attempts":0,"original_name":None}
        receipt = {"object_name":"videos/telegram/4465483202/original/10-0.jpg",
                   "generation":1,"sha256":"a"*64,"bytes":123}
        repository.save_original(item,receipt)
        repository.save_output(item,0,receipt,Output(Path("/tmp/example.jpg"),"image/jpeg",0))
        repository.set_expected_outputs(item,1)
        repository.release(item,"test",capacity=True)
        scanned = message(11)
        scanned.date = datetime.datetime.now(datetime.timezone.utc)
        repository.record_message(scanned,backfill=True)
        repository.finish_scan(11,backfill=False,scanned=2,excluded=1)

    def test_pilot_claim_restricts_inventory_ids(self):
        database = ClaimDatabase()
        repository = Repository(database,4465483202)
        self.assertIsNone(repository.claim([7,19,42]))
        sql,parameters = database.calls[-1]
        self.assertIn("message_id = ANY(%s::bigint[])",sql)
        self.assertEqual(parameters[0:2],(4465483202,[7,19,42]))
        self.assertIsNone(repository.claim())
        self.assertNotIn("message_id = ANY",database.calls[-1][0])

    def test_archived_original_resumes_without_telegram(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            photo = root / "photo.jpg"
            Image.new("RGB",(64,64),(30,40,50)).save(photo)
            digest = hashlib.sha256(photo.read_bytes()).hexdigest()
            receipt = {"object_name":"videos/telegram/4465483202/original/10-0.jpg",
                       "generation":7,"sha256":digest,"bytes":photo.stat().st_size,
                       "content_type":"image/jpeg"}
            item = {"message_id":10,"index":0,"original_name":receipt["object_name"],
                    "original_generation":7,"original_sha256":digest,
                    "original_bytes":photo.stat().st_size,"reported_bytes":photo.stat().st_size,
                    "mime":"image/jpeg","expected_outputs":None}

            class FakeArchive:
                bucket = SimpleNamespace(name="test-bucket")

                def restore_original(self, _item, target):
                    target.write_bytes(photo.read_bytes())
                    return receipt

                def upload(self, *_args):
                    raise AssertionError("Already archived original must not be uploaded again")

            class FakeRepo:
                channel_id = 4465483202
                output = None
                finished = False

                def save_output(self, _item, _segment, saved_receipt, _output):
                    self.output = {"segment":0,"object_name":saved_receipt["object_name"],
                                   "generation":saved_receipt["generation"],
                                   "sha256":saved_receipt["sha256"],"bytes":saved_receipt["bytes"],
                                   "content_type":saved_receipt["content_type"],
                                   "key":output_key(self.channel_id,10,0,0),"queue_id":None}

                def set_expected_outputs(self, _item, count):
                    assert count == 1

                def outputs(self, _item):
                    return [self.output]

                def mark_queued(self, _item, _segment, queue_id):
                    assert queue_id == "00000000-0000-0000-0000-000000000001"

                def finish_item(self, _item):
                    self.finished = True

            class FakeQueue:
                def enqueue(self, *_args):
                    return "00000000-0000-0000-0000-000000000001"

            class NoTelegram:
                async def get_messages(self, *_args, **_kwargs):
                    raise AssertionError("Archived original must not need Telegram message")

            repo = FakeRepo()
            with patch("worker.telegram_import.shutil.disk_usage",
                       return_value=SimpleNamespace(free=100*1024**3)):
                asyncio.run(process_item(NoTelegram(),object(),repo,FakeQueue(),FakeArchive(),
                                         item,root/"scratch","test@example.com",None))
            self.assertTrue(repo.finished)
            self.assertFalse((root/"scratch"/"10-0").exists())

    def test_archive_restore_pins_generation_and_checks_digest(self):
        with tempfile.TemporaryDirectory() as root:
            data = b"saved original bytes"
            calls = []

            class FakeBlob:
                generation = 7
                size = len(data)
                content_type = "image/jpeg"
                _properties = {"customerEncryption":{"encryptionAlgorithm":"AES256"}}

                def reload(self, **kwargs):
                    calls.append(("reload",kwargs))

                def download_to_filename(self, path, **kwargs):
                    calls.append(("download",kwargs))
                    Path(path).write_bytes(data)

            class FakeBucket:
                def blob(self, name, **kwargs):
                    calls.append(("blob",name,kwargs))
                    return FakeBlob()

            archive = Archive.__new__(Archive)
            archive.bucket = FakeBucket()
            archive.key = b"test-key"
            item = {"original_name":"videos/telegram/4465483202/original/10-0.jpg",
                    "original_generation":7,"original_bytes":len(data),
                    "original_sha256":hashlib.sha256(data).hexdigest(),"mime":"image/jpeg"}
            receipt = archive.restore_original(item,Path(root)/"original.jpg")
            self.assertEqual(receipt["sha256"],item["original_sha256"])
            self.assertEqual(calls[0][2]["generation"],7)
            self.assertEqual(calls[1][1]["if_generation_match"],7)
            self.assertEqual(calls[2][1]["if_generation_match"],7)
            with self.assertRaises(RuntimeError):
                archive.restore_original({**item,"original_sha256":"0"*64},Path(root)/"bad.jpg")

    def test_pilot_controller_rejects_missing_or_duplicate_ids_before_api_call(self):
        with self.assertRaises(ValueError):
            start("pilot",None)
        with self.assertRaises(ValueError):
            start("pilot",[7,7])
        with self.assertRaises(ValueError):
            start("backfill",[7])

    def test_status_controller_can_start_while_import_gate_is_closed(self):
        calls = []
        metadata = {"fingerprint":"test","items":[
            {"key":"telegram-run-enabled","value":"false"},
            {"key":"telegram-run-mode","value":"backfill"}]}

        def request(_session, method, url, **kwargs):
            calls.append((method,url))
            if url.endswith("/operations/test-operation"):
                return {"status":"DONE"}
            if method == "GET":
                return {"status":"TERMINATED","metadata":metadata}
            if url.endswith("/setMetadata"):
                metadata["items"] = kwargs["json"]["items"]
                return {"name":"test-operation"}
            return {}

        env = {"FACE_PROJECT_ID":"teak-banner-dome","FACE_TELEGRAM_ZONE":"us-central1-a",
               "FACE_TELEGRAM_VM":"face-telegram-import"}
        with patch.dict(os.environ,env), \
             patch.object(telegram_controller.google.auth,"default",return_value=(object(),None)), \
             patch.object(telegram_controller,"AuthorizedSession",return_value=object()), \
             patch.object(telegram_controller,"request_json",side_effect=request):
            self.assertEqual(start("backfill")["state"],"gated")
            self.assertEqual(start("status")["action"],"started")
        self.assertEqual(sum(url.endswith("/start") for _,url in calls),1)
        self.assertEqual(dict((item["key"],item["value"]) for item in metadata["items"])[
            "telegram-run-mode"],"status")

    def test_controller_reports_failed_metadata_operation(self):
        with patch.object(telegram_controller,"request_json",return_value={
                "status":"DONE","error":{"errors":[{"code":"SERVICE_ACCOUNT_ACCESS_DENIED"}]}}):
            with self.assertRaisesRegex(RuntimeError,"SERVICE_ACCOUNT_ACCESS_DENIED"):
                telegram_controller.wait_operation(object(),"projects/p/zones/z","op")

    def test_stall_alert_requires_a_full_day_without_handoff(self):
        now = datetime.datetime(2026,11,25,tzinfo=datetime.timezone.utc)
        with patch("sys.stdout",new_callable=io.StringIO) as stdout:
            self.assertFalse(telegram_controller.log_stall_if_due(now-datetime.timedelta(hours=23),now=now))
            self.assertTrue(telegram_controller.log_stall_if_due(now-datetime.timedelta(hours=25),now=now))
        self.assertEqual(stdout.getvalue().count("telegram_backfill_stalled"),1)

    def test_scheduled_backfill_waits_for_due_media_without_starting_vm(self):
        calls = []
        metadata = {"fingerprint":"test","items":[
            {"key":"telegram-run-enabled","value":"true"}]}

        def request(_session, method, url, **_kwargs):
            calls.append((method,url))
            return {"status":"TERMINATED","metadata":metadata}

        env = {"FACE_PROJECT_ID":"teak-banner-dome","FACE_TELEGRAM_ZONE":"us-central1-a",
               "FACE_TELEGRAM_VM":"face-telegram-import"}
        with patch.dict(os.environ,env), \
             patch.object(telegram_controller.google.auth,"default",return_value=(object(),None)), \
             patch.object(telegram_controller,"AuthorizedSession",return_value=object()), \
             patch.object(telegram_controller,"request_json",side_effect=request), \
             patch.object(telegram_controller,"historical_handoff_complete",return_value=False), \
             patch.object(telegram_controller,"historical_work_health",return_value=(False,None)):
            self.assertEqual(start("backfill",scheduled=True)["action"],"waiting_for_due_history")
        self.assertEqual([method for method,_ in calls],["GET"])

    def test_scheduled_backfill_pauses_after_handoff(self):
        calls = []
        metadata = {"fingerprint":"test","items":[
            {"key":"telegram-run-enabled","value":"true"}]}

        def request(_session, method, url, **_kwargs):
            calls.append((method,url))
            return {"status":"TERMINATED","metadata":metadata} if method == "GET" else {}

        env = {"FACE_PROJECT_ID":"teak-banner-dome","FACE_REGION":"us-central1",
               "FACE_TELEGRAM_ZONE":"us-central1-a","FACE_TELEGRAM_VM":"face-telegram-import"}
        with patch.dict(os.environ,env), \
             patch.object(telegram_controller.google.auth,"default",return_value=(object(),None)), \
             patch.object(telegram_controller,"AuthorizedSession",return_value=object()), \
             patch.object(telegram_controller,"request_json",side_effect=request), \
             patch.object(telegram_controller,"historical_handoff_complete",return_value=True):
            self.assertEqual(start("backfill",scheduled=True)["action"],"backfill_schedule_paused")
        self.assertTrue(any(url.endswith("/face-telegram-backfill:pause") for _,url in calls))
        self.assertFalse(any(url.endswith("/start") for _,url in calls))

    def test_handoff_waits_for_every_media_item(self):
        class Cursor:
            def __init__(self, channels, active):
                self.channels,self.active = channels,active
            def execute(self, *_): pass
            def fetchall(self): return self.channels
            def fetchone(self): return (self.active,)
            def close(self): pass
        class Connection:
            def __init__(self, cursor): self._cursor=cursor
            def cursor(self): return self._cursor
            def close(self): pass
        class Database:
            def __init__(self, cursor): self._cursor=cursor
            def connect(self): return Connection(self._cursor)
            def close(self): pass
        env={"FACE_CLOUD_SQL_INSTANCE":"test","FACE_DB_USER":"test"}
        with patch.dict(os.environ,env):
            for channels,active,expected in (([],False,False), ([(4465483202,False)],False,False),
                                             ([(4465483202,True)],True,False),
                                             ([(4465483202,True)],False,True)):
                with patch.object(telegram_controller,"Database",return_value=Database(
                        Cursor(channels,active))):
                    self.assertEqual(telegram_controller.historical_handoff_complete(),expected)
            env["FACE_TELEGRAM_CHANNEL_IDS"] = "4465483202,-1004467313971"
            with patch.dict(os.environ,env):
                with patch.object(telegram_controller,"Database",return_value=Database(
                        Cursor([(4465483202,True)],False))):
                    self.assertFalse(telegram_controller.historical_handoff_complete())

    def test_new_channel_scan_starts_when_no_media_is_ready(self):
        class Cursor:
            def execute(self, *_): pass
            def fetchone(self): return (0,None)
            def fetchall(self): return [(4465483202,)]
            def close(self): pass
        class Connection:
            def cursor(self): return Cursor()
            def close(self): pass
        class Database:
            def __init__(self, *_): pass
            def connect(self): return Connection()
            def close(self): pass
        env={"FACE_CLOUD_SQL_INSTANCE":"test","FACE_DB_USER":"test",
             "FACE_TELEGRAM_CHANNEL_IDS":"4465483202,-1004467313971"}
        with patch.dict(os.environ,env), patch.object(telegram_controller,"Database",Database):
            self.assertEqual(telegram_controller.historical_work_health(),(True,None))


if __name__ == "__main__":
    unittest.main()
