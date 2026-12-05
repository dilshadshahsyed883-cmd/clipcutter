import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from app.modules.studio import youtube
from app.modules.studio.groq import GroqConfigStore
from app.modules.studio.store import Store
from app.modules.studio.transcripts import (
    MultipartAudio, TranscriptCreate, TranscriptQueue, format_srt
)

URL = "https://www.youtube.com/watch?v=NMeVJDrpQO8"


class TranscriptContractTests(unittest.TestCase):
    def test_youtube_request_validation(self):
        request = TranscriptCreate.model_validate({"source": URL, "request_id": "a" * 32})
        self.assertEqual(request.source, URL)
        for source in ("https://youtube.com.evil.test/watch?v=NMeVJDrpQO8",
                       "http://www.youtube.com/watch?v=NMeVJDrpQO8",
                       "https://www.youtube.com/playlist?list=abc"):
            with self.subTest(source=source), self.assertRaises(ValueError):
                TranscriptCreate.model_validate({"source": source, "request_id": "b" * 32})

    def test_audio_only_command_never_selects_video(self):
        args = youtube.command(URL, Path("/private"), 1000, audio_only=True)
        self.assertIn("ba", args)
        self.assertIn("-x", args)
        self.assertIn("--audio-format", args)
        self.assertEqual(args[args.index("--audio-format") + 1], "mp3")
        self.assertNotIn("bv[height<=1080][ext=mp4]", args)
        self.assertNotIn("--merge-output-format", args)
        self.assertEqual(args[-2:], ["--", URL])

    def test_audio_only_verification(self):
        audio = {"codec_type": "audio"}
        good = {"streams": [audio], "format": {"duration": "12.5"}}
        with patch.object(youtube.subprocess, "run",
                          return_value=MagicMock(stdout=json.dumps(good).encode())):
            youtube.verify(Path("source.mp3"), audio_only=True)
        bad = {"streams": [audio, {"codec_type": "video", "height": 720, "width": 1280}],
               "format": {"duration": "12.5"}}
        with patch.object(youtube.subprocess, "run",
                          return_value=MagicMock(stdout=json.dumps(bad).encode())):
            with self.assertRaisesRegex(RuntimeError, "media verification"):
                youtube.verify(Path("source.mp3"), audio_only=True)

    def test_srt_format_uses_global_timestamps(self):
        value = format_srt([
            {"start": 1.25, "end": 2.5, "text": "Hello world"},
            {"start": 61.0, "end": 63.125, "text": "Second line"},
        ])
        self.assertIn("00:00:01,250 --> 00:00:02,500", value)
        self.assertIn("00:01:01,000 --> 00:01:03,125", value)
        self.assertIn("Hello world", value)

    def test_multipart_audio_stream_marks_upload_completion(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "part.mp3"
            path.write_bytes(b"audio-payload")
            marked = []
            body = MultipartAudio(path, "whisper-large-v3-turbo", lambda: marked.append(True))
            raw = b"".join(body)
            self.assertEqual(len(raw), body.length)
            self.assertIn(b'name="timestamp_granularities[]"', raw)
            self.assertIn(b"verbose_json", raw)
            self.assertIn(b"audio-payload", raw)
            self.assertIn(b"name=\"file\"", raw)
            self.assertEqual(marked, [True])


class TranscriptStoreTests(unittest.TestCase):
    def test_queue_state_persistence_pause_retry_and_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store("owner", Path(tmp).resolve())
            queue = TranscriptQueue(store)
            request = TranscriptCreate.model_validate({"source": URL, "request_id": "c" * 32})
            job = queue.create(request)
            self.assertEqual(job["state"], "pending")
            self.assertEqual(job["name"], "")
            with store.connect() as con:
                columns = {row["name"] for row in con.execute("PRAGMA table_info(transcript_jobs)")}
            self.assertIn("name", columns)
            self.assertEqual(queue.list()["jobs"][0]["id"], job["id"])

            queue.set_paused(True)
            self.assertIsNone(queue.claim())
            self.assertTrue(queue.list()["paused"])
            queue.set_paused(False)
            claimed = queue.claim()
            self.assertEqual(claimed["state"], "downloading")

            queue.fail(job["id"], "Groq unavailable")
            retried = queue.retry(job["id"])
            self.assertEqual(retried["state"], "pending")
            self.assertEqual(retried["message"], "Queued for retry")
            cancelled = queue.cancel(job["id"])
            self.assertEqual(cancelled["state"], "cancelled")

    def test_existing_transcript_database_migrates_name_without_losing_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store("owner", Path(tmp).resolve())
            jid = "e" * 32
            with store.connect() as con:
                con.execute("""CREATE TABLE transcript_jobs (
                    id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, owner TEXT NOT NULL,
                    source TEXT NOT NULL, state TEXT NOT NULL, progress REAL, message TEXT NOT NULL,
                    transcript TEXT NOT NULL DEFAULT '', segments TEXT NOT NULL DEFAULT '[]',
                    model TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
                )""")
                con.execute("""INSERT INTO transcript_jobs
                    (id,request_id,owner,source,state,progress,message,transcript,segments,model,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (jid, "e" * 32, "owner", URL, "completed", 100, "Transcript ready",
                     "existing transcript", "[]", "whisper-large-v3-turbo", 1, 1))
            queue = TranscriptQueue(store)
            saved = queue.get(jid)
            self.assertEqual(saved["name"], "")
            self.assertEqual(saved["transcript"], "existing transcript")
            with store.connect() as con:
                columns = {row["name"] for row in con.execute("PRAGMA table_info(transcript_jobs)")}
            self.assertIn("name", columns)

    def test_rename_and_delete_are_owner_scoped_and_processing_is_protected(self):
        from fastapi import HTTPException
        from app.modules.studio.transcripts import TranscriptRename

        with tempfile.TemporaryDirectory() as tmp:
            store = Store("owner", Path(tmp).resolve())
            queue = TranscriptQueue(store)
            request = TranscriptCreate.model_validate({"source": URL, "request_id": "d" * 32})
            job = queue.create(request)
            renamed = queue.rename(job["id"], TranscriptRename.model_validate({"name": "  Interview highlights  "}))
            self.assertEqual(renamed["name"], "Interview highlights")
            queue.claim()
            with self.assertRaises(HTTPException):
                queue.delete(job["id"])
            queue.fail(job["id"], "Groq unavailable")
            self.assertTrue(queue.delete(job["id"])["deleted"])
            self.assertEqual(queue.list()["jobs"], [])

    def test_groq_key_is_write_only_and_clearable(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store("owner", Path(tmp).resolve())
            config = GroqConfigStore(store)
            secret = "gsk_" + "x" * 40
            saved = config.save({"api_key": secret, "model": "whisper-large-v3"})
            self.assertTrue(saved["api_key_configured"])
            self.assertNotIn(secret, str(saved))
            self.assertEqual(config.snapshot(), (secret, "whisper-large-v3"))
            cleared = config.save({"api_key": "", "model": "whisper-large-v3-turbo",
                                   "clear_api_key": True})
            self.assertFalse(cleared["api_key_configured"])
            self.assertEqual(config.snapshot(), ("", "whisper-large-v3-turbo"))


if __name__ == "__main__":
    unittest.main()
