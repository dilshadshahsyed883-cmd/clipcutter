"""Owner-scoped YouTube-to-Groq transcript queue.

Audio is downloaded through the existing YouTube proxy/runtime, split into
small MP3 chunks, sent to Groq Speech-to-Text, and stored as timestamped text.
"""
import fcntl
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from threading import Event, Thread
from typing import Literal
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.auth import Principal, current_principal
from app.modules.admin.security import require_csrf
from .contracts import youtube_link
from .groq import GROQ_API, MODELS, GroqConfigStore
from .store import Store, safe_dir
from . import youtube

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/transcripts")
MAX_AUDIO_CHUNK = 20 * 1024 * 1024
CHUNK_SECONDS = 900
MAX_CHUNKS = 200
GROQ_TIMEOUT = httpx.Timeout(300, connect=15, write=90, pool=15)


class TranscriptCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: str = Field(min_length=1, max_length=2048)
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")

    @field_validator("source")
    @classmethod
    def validate_source(cls, value):
        try:
            return youtube_link(value.strip())
        except ValueError as exc:
            raise ValueError(str(exc)) from None


class TranscriptRename(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=120)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value):
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("Transcript name must contain printable characters")
        return value


class TranscriptQueue:
    def __init__(self, store):
        self.store = store
        with store.connect() as con:
            con.executescript("""
            CREATE TABLE IF NOT EXISTS transcript_jobs (
                id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL UNIQUE,
                owner TEXT NOT NULL,
                source TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL,
                progress REAL,
                message TEXT NOT NULL,
                transcript TEXT NOT NULL DEFAULT '',
                segments TEXT NOT NULL DEFAULT '[]',
                model TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS transcript_jobs_queue
                ON transcript_jobs(owner,state,created_at);
            CREATE TABLE IF NOT EXISTS transcript_queue_control (
                id INTEGER PRIMARY KEY CHECK(id=1),
                paused INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO transcript_queue_control(id,paused) VALUES(1,0);
            """)
            columns = {row["name"] for row in con.execute("PRAGMA table_info(transcript_jobs)")}
            if "name" not in columns:
                try:
                    con.execute("ALTER TABLE transcript_jobs ADD COLUMN name TEXT NOT NULL DEFAULT ''")
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" not in str(exc).lower():
                        raise

    @staticmethod
    def public(row, detail=False):
        result = {
            "id": row["id"], "source": row["source"], "name": row["name"], "state": row["state"],
            "progress": row["progress"], "message": row["message"],
            "model": row["model"], "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        try:
            segments = json.loads(row["segments"])
        except (ValueError, TypeError):
            segments = []
        if detail:
            result["transcript"] = row["transcript"]
            result["segments"] = segments
        else:
            result["has_timestamps"] = row["state"] == "completed" and bool(segments)
        return result

    def create(self, data):
        now = int(time.time())
        with self.store.admission(), self.store.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            prior = con.execute("SELECT * FROM transcript_jobs WHERE request_id=? AND owner=?",
                                (data.request_id, self.store.owner)).fetchone()
            if prior:
                if prior["source"] != data.source:
                    raise HTTPException(409, "Request ID already used for another YouTube URL")
                return self.public(prior)
            pending = con.execute("""SELECT count(*) FROM transcript_jobs
                WHERE owner=? AND state IN ('pending','downloading','uploading','transcribing')""",
                (self.store.owner,)).fetchone()[0]
            if pending >= 100:
                raise HTTPException(409, "Transcript queue limit reached")
            jid = uuid4().hex
            con.execute("""INSERT INTO transcript_jobs
                (id,request_id,owner,source,state,progress,message,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (jid, data.request_id, self.store.owner, data.source, "pending", 0,
                 "Queued for audio download", now, now))
            row = con.execute("SELECT * FROM transcript_jobs WHERE id=?", (jid,)).fetchone()
            return self.public(row)

    def list(self):
        with self.store.connect() as con:
            rows = con.execute("""SELECT * FROM transcript_jobs WHERE owner=?
                ORDER BY created_at DESC,id DESC LIMIT 200""", (self.store.owner,)).fetchall()
            paused = bool(con.execute("SELECT paused FROM transcript_queue_control WHERE id=1").fetchone()[0])
        return {"jobs": [self.public(row) for row in rows], "paused": paused}

    def row(self, con, jid):
        if not re.fullmatch(r"[a-f0-9]{32}", jid or ""):
            raise HTTPException(404, "Transcript request not found")
        row = con.execute("SELECT * FROM transcript_jobs WHERE id=? AND owner=?",
                          (jid, self.store.owner)).fetchone()
        if not row:
            raise HTTPException(404, "Transcript request not found")
        return row

    def get(self, jid):
        with self.store.connect() as con:
            return self.public(self.row(con, jid), detail=True)

    def update(self, jid, state, progress=None, message=""):
        with self.store.connect() as con:
            con.execute("""UPDATE transcript_jobs SET state=?,progress=?,message=?,updated_at=?
                WHERE id=? AND owner=?""",
                (state, progress, str(message)[:300], int(time.time()), jid, self.store.owner))

    def complete(self, jid, text, segments, model):
        with self.store.connect() as con:
            con.execute("""UPDATE transcript_jobs SET state='completed',progress=100,
                message='Transcript ready',transcript=?,segments=?,model=?,updated_at=?
                WHERE id=? AND owner=?""",
                (text, json.dumps(segments, ensure_ascii=False, separators=(",", ":")),
                 model, int(time.time()), jid, self.store.owner))

    def fail(self, jid, message):
        with self.store.connect() as con:
            con.execute("""UPDATE transcript_jobs SET state='failed',progress=NULL,message=?,updated_at=?
                WHERE id=? AND owner=?""",
                (str(message)[:300], int(time.time()), jid, self.store.owner))

    def retry(self, jid):
        with self.store.admission(), self.store.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = self.row(con, jid)
            if row["state"] != "failed":
                raise HTTPException(409, "Only failed transcript jobs can be retried")
            con.execute("""UPDATE transcript_jobs SET state='pending',progress=0,
                message='Queued for retry',transcript='',segments='[]',model='',updated_at=?
                WHERE id=? AND owner=?""", (int(time.time()), jid, self.store.owner))
            return self.public(self.row(con, jid))

    def rename(self, jid, data):
        with self.store.admission(), self.store.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            self.row(con, jid)
            con.execute("UPDATE transcript_jobs SET name=?,updated_at=? WHERE id=? AND owner=?",
                        (data.name, int(time.time()), jid, self.store.owner))
            return self.public(self.row(con, jid))

    def delete(self, jid):
        with self.store.admission(), self.store.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = self.row(con, jid)
            if row["state"] in ("downloading", "uploading", "transcribing"):
                raise HTTPException(409, "Wait for processing to finish before deleting this transcript")
            con.execute("DELETE FROM transcript_jobs WHERE id=? AND owner=?", (jid, self.store.owner))
            return {"deleted": True, "id": jid}

    def cancel(self, jid):
        with self.store.admission(), self.store.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = self.row(con, jid)
            if row["state"] != "pending":
                raise HTTPException(409, "Only pending transcript jobs can be cancelled")
            con.execute("""UPDATE transcript_jobs SET state='cancelled',message='Cancelled by owner',
                updated_at=? WHERE id=? AND owner=?""",
                (int(time.time()), jid, self.store.owner))
            return self.public(self.row(con, jid))

    def set_paused(self, paused):
        with self.store.connect() as con:
            con.execute("UPDATE transcript_queue_control SET paused=? WHERE id=1", (int(paused),))
        return {"paused": bool(paused)}

    def claim(self):
        with self.store.admission(), self.store.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            paused = con.execute("SELECT paused FROM transcript_queue_control WHERE id=1").fetchone()[0]
            if paused:
                return None
            row = con.execute("""SELECT * FROM transcript_jobs WHERE owner=? AND state='pending'
                ORDER BY created_at,id LIMIT 1""", (self.store.owner,)).fetchone()
            if not row:
                return None
            con.execute("""UPDATE transcript_jobs SET state='downloading',progress=1,
                message='Downloading YouTube audio',updated_at=? WHERE id=? AND state='pending'""",
                (int(time.time()), row["id"]))
            return self.public(self.row(con, row["id"]))

    def recover_interrupted(self):
        with self.store.connect() as con:
            con.execute("""UPDATE transcript_jobs SET state='failed',progress=NULL,
                message='Worker restarted during processing; retry this transcript',
                updated_at=? WHERE owner=? AND state IN ('downloading','uploading','transcribing')""",
                (int(time.time()), self.store.owner))


def _probe_duration(path):
    try:
        result = subprocess.run(
            ["/usr/bin/ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, timeout=30, check=True)
        duration = float(result.stdout.strip())
        if not math.isfinite(duration) or not 0 < duration <= 86400:
            raise ValueError()
        return duration
    except (ValueError, OSError, subprocess.SubprocessError):
        raise RuntimeError("Audio duration verification failed") from None


def split_audio(audio, folder):
    """Convert to small 16 kHz mono MP3 parts below Groq's upload cap."""
    output = Path(folder)
    command = [
        "/usr/bin/ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(audio), "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000",
        "-c:a", "libmp3lame", "-b:a", "48k", "-f", "segment",
        "-segment_time", str(CHUNK_SECONDS), "-reset_timestamps", "1",
        str(output / "chunk-%04d.mp3"),
    ]
    try:
        result = subprocess.run(command, capture_output=True, timeout=3600)
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("Audio preparation for Groq failed") from None
    if result.returncode:
        raise RuntimeError("Audio preparation for Groq failed")
    paths = sorted(output.glob("chunk-*.mp3"))
    if not paths or len(paths) > MAX_CHUNKS:
        raise RuntimeError("Audio produced an unsupported number of transcript parts")
    chunks, offset = [], 0.0
    for path in paths:
        if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= MAX_AUDIO_CHUNK:
            raise RuntimeError("Prepared audio part failed size verification")
        duration = _probe_duration(path)
        chunks.append((path, offset, duration))
        offset += duration
    return chunks


class MultipartAudio(httpx.SyncByteStream):
    """Small streaming multipart body; marks the queue transcribing after upload."""

    def __init__(self, path, model, on_uploaded):
        self.path = Path(path)
        self.boundary = "clipcutter-" + secrets.token_hex(16)
        self.on_uploaded = on_uploaded
        fields = (
            ("model", model),
            ("response_format", "verbose_json"),
            ("timestamp_granularities[]", "segment"),
        )
        self.prefix = b"".join(
            (f"--{self.boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n"
             f"{value}\r\n").encode("utf-8") for name, value in fields
        )
        self.file_header = (
            f"--{self.boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"{self.path.name}\"\r\nContent-Type: audio/mpeg\r\n\r\n"
        ).encode("ascii")
        self.suffix = f"\r\n--{self.boundary}--\r\n".encode("ascii")
        self.length = len(self.prefix) + len(self.file_header) + self.path.stat().st_size + len(self.suffix)

    def __iter__(self):
        yield self.prefix
        yield self.file_header
        with self.path.open("rb") as source:
            for block in iter(lambda: source.read(256 * 1024), b""):
                yield block
        self.on_uploaded()
        yield self.suffix


class RetryableGroq(RuntimeError):
    pass


def groq_transcribe(path, api_key, model, on_uploaded):
    body = MultipartAudio(path, model, on_uploaded)
    headers = {
        "Authorization": "Bearer " + api_key,
        "Accept": "application/json",
        "Content-Type": "multipart/form-data; boundary=" + body.boundary,
        "Content-Length": str(body.length),
    }
    try:
        with httpx.Client(timeout=GROQ_TIMEOUT, follow_redirects=False, trust_env=False) as client:
            response = client.post(GROQ_API + "/audio/transcriptions", headers=headers, content=body)
    except httpx.TimeoutException:
        raise RetryableGroq("Groq transcription timed out") from None
    except httpx.HTTPError:
        raise RetryableGroq("Groq connection interrupted") from None
    if response.status_code == 429 or response.status_code >= 500:
        raise RetryableGroq("Groq is temporarily unavailable or rate limited")
    if response.status_code in (401, 403):
        raise RuntimeError("Groq rejected the API key; check GPU Config")
    if response.status_code == 413:
        raise RuntimeError("Groq rejected an audio part that exceeded its upload limit")
    if response.status_code != 200:
        raise RuntimeError("Groq transcription request failed (HTTP " + str(response.status_code) + ")")
    if len(response.content) > 10 * 1024 * 1024:
        raise RuntimeError("Groq transcript response exceeded the allowed size")
    try:
        payload = response.json()
    except ValueError:
        raise RuntimeError("Groq returned an invalid transcript response") from None
    if not isinstance(payload, dict):
        raise RuntimeError("Groq returned an invalid transcript response")
    text = payload.get("text")
    if not isinstance(text, str):
        text = ""
    segments = []
    raw_segments = payload.get("segments", [])
    if isinstance(raw_segments, list):
        for item in raw_segments:
            if not isinstance(item, dict) or not isinstance(item.get("text"), str):
                continue
            try:
                start, end = float(item["start"]), float(item["end"])
            except (KeyError, TypeError, ValueError):
                continue
            if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end < start:
                continue
            phrase = item["text"].strip()
            if phrase:
                segments.append({"start": start, "end": end, "text": phrase})
    if not text.strip() and segments:
        text = " ".join(item["text"] for item in segments)
    if not text.strip():
        raise RuntimeError("Groq returned an empty transcript")
    return text.strip(), segments


def _process_job(store, job):
    queue = TranscriptQueue(store)
    jid = job["id"]
    audio_dir = safe_dir(store.root / "transcript-audio")
    audio = audio_dir / (jid + ".mp3")
    try:
        api_key, model = GroqConfigStore(store).snapshot()
        if not api_key:
            raise RuntimeError("Groq API key is not configured in GPU Config")
        queue.update(jid, "downloading", 2, "Downloading audio only through the existing YouTube engine")
        youtube.download(
            store, job["source"], audio, youtube.LIMIT,
            progress=lambda size: queue.update(
                jid, "downloading", 10,
                "Downloading audio · " + format(size / (1024 * 1024), ".1f") + " MiB received"
            ),
            audio_only=True, wait_for_lock=True,
        )
        all_segments, text_parts = [], []
        with tempfile.TemporaryDirectory(prefix="groq-parts-", dir=audio_dir) as temporary:
            chunks = split_audio(audio, temporary)
            if not chunks:
                raise RuntimeError("No audio parts were prepared")
            for index, (path, offset, duration) in enumerate(chunks, 1):
                upload_progress = 15 + 75 * (index - 1) / len(chunks)

                def uploaded(index=index, progress=upload_progress):
                    queue.update(
                        jid, "transcribing", progress,
                        "Groq is transcribing audio part " + str(index) + " of " + str(len(chunks))
                    )

                queue.update(
                    jid, "uploading", upload_progress,
                    "Uploading audio part " + str(index) + " of " + str(len(chunks)) + " to Groq"
                )
                for attempt in range(3):
                    try:
                        part_text, part_segments = groq_transcribe(path, api_key, model, uploaded)
                        break
                    except RetryableGroq:
                        if attempt == 2:
                            raise
                        queue.update(
                            jid, "uploading", upload_progress,
                            "Groq temporarily unavailable; retrying part " + str(index)
                        )
                        time.sleep(2 ** attempt)
                text_parts.append(part_text)
                for item in part_segments:
                    all_segments.append({
                        "start": round(offset + item["start"], 3),
                        "end": round(offset + item["end"], 3),
                        "text": item["text"],
                    })
                completed_progress = 15 + 75 * index / len(chunks)
                queue.update(
                    jid, "transcribing", completed_progress,
                    "Transcribed audio part " + str(index) + " of " + str(len(chunks))
                )
        final_text = "\n".join(part for part in text_parts if part).strip()
        if not final_text:
            raise RuntimeError("Groq returned an empty transcript")
        queue.complete(jid, final_text, all_segments, model)
    except Exception as exc:
        message = str(exc) if isinstance(exc, (RuntimeError, RetryableGroq, HTTPException)) else "Transcript processing failed; check service configuration"
        queue.fail(jid, message)
        log.warning("Transcript job %s failed: %s", jid[:8], message)
    finally:
        try:
            if audio.is_symlink():
                audio.unlink()
            elif audio.is_file():
                audio.unlink()
        except OSError:
            log.warning("Could not remove temporary transcript audio for %s", jid[:8])


def run_once(store):
    locks = safe_dir(store.root / "transcript-locks")
    with os.fdopen(os.open(locks / "worker.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        queue = TranscriptQueue(store)
        job = queue.claim()
        if not job:
            return False
        _process_job(store, job)
        return True


def start():
    """Production-only worker; source imports and ASGI tests never start threads."""
    stop = Event()
    from app.modules.admin.security import _valid_username
    owner = os.environ.get("CLIPCUTTER_ADMIN_USERNAME", "")
    if (os.environ.get("CLIPCUTTER_AUTH_MODE") != "local-admin" or
            not _valid_username(owner) or not os.environ.get("CLIPCUTTER_WEB_DATA_ROOT")):
        log.error("Transcript worker requires configured local owner and storage")
        return stop
    store = Store(owner)
    TranscriptQueue(store).recover_interrupted()

    def loop():
        while not stop.is_set():
            try:
                run_once(Store(owner))
            except Exception:
                log.exception("Transcript queue worker failed")
            stop.wait(2)

    Thread(target=loop, name="clipcutter-transcripts", daemon=True).start()
    return stop


def _srt_time(value):
    millis = max(0, int(round(float(value) * 1000)))
    hours, millis = divmod(millis, 3_600_000)
    minutes, millis = divmod(millis, 60_000)
    seconds, millis = divmod(millis, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def format_srt(segments):
    lines = []
    for index, item in enumerate(segments, 1):
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        try:
            start, end = float(item["start"]), float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end < start:
            continue
        phrase = item["text"].strip()
        if phrase:
            lines.extend([str(index), _srt_time(start) + " --> " + _srt_time(end), phrase, ""])
    return "\n".join(lines)


def _store(principal: Principal = Depends(current_principal)):
    return TranscriptQueue(Store(principal.username))


@router.get("")
def listing(queue: TranscriptQueue = Depends(_store)):
    return queue.list()


@router.post("", status_code=201, dependencies=[Depends(require_csrf)])
def create(data: TranscriptCreate, queue: TranscriptQueue = Depends(_store)):
    return queue.create(data)


@router.post("/queue/{action}", dependencies=[Depends(require_csrf)])
def queue_action(action: Literal["pause", "resume"], queue: TranscriptQueue = Depends(_store)):
    return queue.set_paused(action == "pause")


@router.patch("/{jid}/name", dependencies=[Depends(require_csrf)])
def rename(jid: str, data: TranscriptRename, queue: TranscriptQueue = Depends(_store)):
    return queue.rename(jid, data)


@router.delete("/{jid}", dependencies=[Depends(require_csrf)])
def delete(jid: str, queue: TranscriptQueue = Depends(_store)):
    return queue.delete(jid)


@router.post("/{jid}/retry", dependencies=[Depends(require_csrf)])
def retry(jid: str, queue: TranscriptQueue = Depends(_store)):
    return queue.retry(jid)


@router.post("/{jid}/cancel", dependencies=[Depends(require_csrf)])
def cancel(jid: str, queue: TranscriptQueue = Depends(_store)):
    return queue.cancel(jid)


@router.get("/{jid}")
def detail(jid: str, queue: TranscriptQueue = Depends(_store)):
    return queue.get(jid)


@router.get("/{jid}/download")
def download(jid: str, format: Literal["txt", "srt"] = Query(default="txt"),
             queue: TranscriptQueue = Depends(_store)):
    item = queue.get(jid)
    if item["state"] != "completed":
        raise HTTPException(409, "Transcript is not complete")
    if format == "srt":
        content = format_srt(item["segments"])
        if not content:
            raise HTTPException(409, "Groq did not return segment timestamps for this transcript")
        filename = "transcript-" + jid[:8] + ".srt"
    else:
        content = item["transcript"]
        filename = "transcript-" + jid[:8] + ".txt"
    return PlainTextResponse(content, media_type="text/plain; charset=utf-8",
                             headers={"Content-Disposition": 'attachment; filename="' + filename + '"',
                                      "Cache-Control": "private, no-store",
                                      "X-Content-Type-Options": "nosniff"})
