import asyncio
import json
import logging
import mimetypes
import os
import re
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote

import httpx
from websockets import connect
from websockets.exceptions import InvalidStatus, WebSocketException

import whisper

LOG = logging.getLogger(__name__)
# A slow /v2/send can deliver before its response arrives, so short timeouts risk duplicates.
SIGNAL_TIMEOUT = httpx.Timeout(120, connect=5)
MESSAGE_LIMIT = 2000
DEDUPE_LIMIT = 200
REMOTE_DELETE_WINDOW = 24 * 60 * 60
DELETE_POLL = 60
DESTINATION_FIELDS = ("destination", "destinationNumber", "destinationUuid", "destinationServiceId")
RECIPIENT_FIELDS = (*DESTINATION_FIELDS, "recipient", "recipientNumber", "recipientUuid", "recipientServiceId")
RETRY_DELAY = 60
WAITING_NOTE_AFTER = 300
LATE_DELETE_AGE = 23 * 60 * 60


def _has_other_recipient(message: dict, own_ids: tuple[str, ...]) -> bool:
    if any(message.get(field) and message[field] not in own_ids for field in RECIPIENT_FIELDS):
        return True
    recipients = message.get("recipients")
    return bool(recipients) and (
        not isinstance(recipients, list) or any(recipient not in own_ids for recipient in recipients)
    )


def extract_note_to_self(
    msg: dict, own_number: str, own_uuid: str | None = None
) -> tuple[int, list[dict]] | None:
    if not isinstance(msg, dict):
        return None
    envelope = msg.get("envelope")
    if not isinstance(envelope, dict):
        return None
    if envelope.get("receiptMessage") is not None or envelope.get("typingMessage") is not None:
        return None

    own_ids = (own_number, own_uuid) if own_uuid else (own_number,)
    source_is_number = own_number in (envelope.get("source"), envelope.get("sourceNumber"))
    sync = envelope.get("syncMessage")
    if sync is not None:
        sent = sync.get("sentMessage") if isinstance(sync, dict) else None
        if not isinstance(sent, dict):
            return None
        source_is_uuid = own_uuid and own_uuid in (
            envelope.get("source"), envelope.get("sourceUuid"), envelope.get("sourceServiceId")
        )
        destination_is_self = (
            own_number in (sent.get("destinationNumber"), sent.get("destination"))
            or own_uuid
            and own_uuid in (sent.get("destinationUuid"), sent.get("destinationServiceId"))
        )
        if not (source_is_number or source_is_uuid) or not destination_is_self:
            return None
        message = sent
    else:
        data = envelope.get("dataMessage")
        if not source_is_number or not isinstance(data, dict):
            return None
        if _has_other_recipient(envelope, own_ids) or _has_other_recipient(data, own_ids):
            return None
        message = data

    if message.get("groupInfo") is not None or envelope.get("groupInfo") is not None:
        return None
    timestamp = message.get("timestamp", envelope.get("timestamp"))
    attachments = message.get("attachments")
    if type(timestamp) is not int or not isinstance(attachments, list):
        return None
    audio = [
        attachment for attachment in attachments
        if isinstance(attachment, dict)
        and isinstance(attachment.get("contentType"), str)
        and attachment["contentType"].startswith("audio/")
    ]
    return (timestamp, audio) if audio else None


def split_message(text: str) -> list[str]:
    return [text[start:start + MESSAGE_LIMIT] for start in range(0, len(text), MESSAGE_LIMIT)]


async def _own_uuid(client: httpx.AsyncClient, own_number: str) -> str | None:
    for endpoint in ("/v1/accounts", f"/v1/identities/{own_number}"):
        try:
            response = await client.get(endpoint)
            response.raise_for_status()
            entries = response.json()
        except (httpx.HTTPError, ValueError):
            continue
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict) and entry.get("number") == own_number:
                    uuid = entry.get("aci") or entry.get("uuid")
                    if isinstance(uuid, str) and uuid:
                        return uuid
    LOG.warning("Signal account UUID unavailable. Matching by phone number.")
    return None


def _log_error(operation: str, error: Exception) -> None:
    # Even error bodies and request URLs may contain private message or attachment data.
    if isinstance(error, (httpx.HTTPStatusError, InvalidStatus)):
        LOG.error("%s failed (HTTP %s)", operation, error.response.status_code)
    else:
        LOG.error("%s failed (%s)", operation, type(error).__name__)


def _load(path: Path | None):
    if path is None or not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError, RecursionError):
        LOG.warning("State file unreadable, starting empty")
        return None


@contextmanager
def _atomic_file(path: Path):
    # NamedTemporaryFile creates a private (0600) file on the same filesystem.
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            yield tmp
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _save(path: Path, data: object) -> None:
    with _atomic_file(path) as tmp:
        tmp.write(json.dumps(data).encode())


def _attachment_suffix(attachment: dict) -> str:
    filename = attachment.get("filename")
    if isinstance(filename, str):
        suffix = Path(filename).suffix
        if re.fullmatch(r"\.[A-Za-z0-9]{1,16}", suffix):
            return suffix
    content_type = attachment["contentType"].split(";", 1)[0].strip()
    return mimetypes.guess_extension(content_type) or ".aac"


def _attachment_url(attachment: dict) -> str | None:
    key = attachment.get("id")
    if not isinstance(key, str) or key in {"", ".", ".."}:
        return None
    return f"/v1/attachments/{quote(key, safe='')}"


async def _download(client: httpx.AsyncClient, url: str, path: Path) -> None:
    with _atomic_file(path) as tmp:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                tmp.write(chunk)


async def _send_reply(
    client: httpx.AsyncClient, own_number: str, message: str, timestamp: int | None
) -> int | None:
    payload = {"number": own_number, "recipients": [own_number], "message": message}
    if timestamp is not None:
        payload.update(quote_timestamp=timestamp, quote_author=own_number)
    response = await client.post("/v2/send", json=payload)
    response.raise_for_status()
    try:
        result = response.json()
        if isinstance(result, list):
            result = result[0] if result else None
        sent_timestamp = result.get("timestamp") if isinstance(result, dict) else None
        if type(sent_timestamp) in (int, str):
            return int(sent_timestamp)
    except (ValueError, RecursionError):
        pass
    return None


async def _delete_attachments(client: httpx.AsyncClient, attachments: list[dict]) -> None:
    for attachment in attachments:
        url = _attachment_url(attachment)
        if not url or attachment.get("deleted"):
            continue
        try:
            response = await client.delete(url)
            response.raise_for_status()
            attachment["deleted"] = True
        except Exception as error:
            _log_error("Attachment delete", error)


class DeleteSchedule:
    """Remote deletes of Note to Self messages, persisted so restarts don't lose them."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.pending: list[dict] = self._load()
        self.wake = asyncio.Event()

    def _load(self) -> list[dict]:
        entries = _load(self.path)
        if not isinstance(entries, list):
            return []
        return [
            {"timestamp": entry["timestamp"], "due": float(entry["due"])}
            for entry in entries
            if isinstance(entry, dict)
            and type(entry.get("timestamp")) is int
            and type(entry.get("due")) in (int, float)
        ]

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            _save(self.path, self.pending)
        except OSError as error:
            LOG.error("saving pending deletes failed (%s)", type(error).__name__)

    def add(self, timestamps: list[int], delay: int, now: float | None = None) -> None:
        if delay <= 0 or not timestamps:
            return
        due = (time.time() if now is None else now) + delay
        for timestamp in timestamps:
            entry = self.find(timestamp)
            if entry is None:
                self.pending.append({"timestamp": timestamp, "due": due})
            else:
                entry["due"] = min(entry["due"], due)
        self._save()
        self.wake.set()

    def find(self, timestamp: int) -> dict | None:
        return next((e for e in self.pending if e["timestamp"] == timestamp), None)

    def cancel(self, timestamps: set[int]) -> None:
        keep = [e for e in self.pending if e["timestamp"] not in timestamps]
        if len(keep) != len(self.pending):
            self.pending = keep
            self._save()

    async def run_due(
        self,
        client: httpx.AsyncClient,
        own_number: str,
        now: float | None = None,
    ) -> None:
        now = time.time() if now is None else now
        deleted = dropped = 0
        for entry in self.pending.copy():
            if entry["due"] > now:
                continue
            if now - entry["due"] > REMOTE_DELETE_WINDOW:
                dropped += 1
            else:
                try:
                    response = await client.request(
                        "DELETE",
                        f"/v1/remote-delete/{own_number}",
                        json={"recipient": own_number, "timestamp": entry["timestamp"]},
                    )
                    response.raise_for_status()
                    deleted += 1
                except httpx.HTTPStatusError as error:
                    _log_error("Remote delete", error)
                    if error.response.status_code >= 500:
                        continue
                    dropped += 1
                except Exception as error:
                    _log_error("Remote delete", error)
                    continue
            self.pending.remove(entry)
            self._save()
        if deleted or dropped:
            LOG.info("deleted %d messages, dropped %d", deleted, dropped)

    async def run(self, client: httpx.AsyncClient, own_number: str) -> None:
        while True:
            await self.run_due(client, own_number)
            next_due = min((entry["due"] for entry in self.pending), default=None)
            timeout = DELETE_POLL if next_due is None else min(DELETE_POLL, next_due - time.time())
            self.wake.clear()
            try:
                await asyncio.wait_for(self.wake.wait(), timeout if timeout > 0 else DELETE_POLL)
            except TimeoutError:
                pass


@dataclass
class Job:
    timestamp: int
    attachments: list[dict]
    first_seen: float
    transcripts: list[str | None]
    waiting_sent: bool = False
    next_try: float = 0
    copying: bool = True
    finished: bool = False
    delete_scheduled: bool = False
    parts: list[str] = field(default_factory=list)
    sent: int = 0
    timestamps: list[int] = field(default_factory=list)

    def audio_name(self, index: int) -> str:
        return f"{self.timestamp}-{index}{_attachment_suffix(self.attachments[index])}"

    def valid(self) -> bool:
        return (
            type(self.timestamp) is int
            and type(self.first_seen) in (int, float)
            and type(self.next_try) in (int, float)
            and all(type(flag) is bool for flag in (
                self.copying, self.finished, self.delete_scheduled, self.waiting_sent
            ))
            and isinstance(self.attachments, list) and bool(self.attachments)
            and all(isinstance(a, dict) and isinstance(a.get("contentType"), str)
                    and ("audio" not in a or a["audio"] == self.audio_name(i))
                    and (self.copying or "audio" in a)
                    for i, a in enumerate(self.attachments))
            and isinstance(self.transcripts, list) and len(self.transcripts) == len(self.attachments)
            and all(t is None or isinstance(t, str) for t in self.transcripts)
            and isinstance(self.parts, list) and all(isinstance(p, str) for p in self.parts)
            and type(self.sent) is int and 0 <= self.sent <= len(self.parts)
            and isinstance(self.timestamps, list) and all(type(t) is int for t in self.timestamps)
        )


class JobQueue:
    """One copy worker and one transcription worker share state on the event loop."""

    def __init__(self, state: Path, client: httpx.AsyncClient, number: str,
                 audio_delay: int, transcript_delay: int, max_age: int) -> None:
        self.client = client
        self.number = number
        self.audio_delay = audio_delay
        self.transcript_delay = transcript_delay
        self.max_age = max_age
        self.deletes = DeleteSchedule(state / "pending_deletes.json")
        self.path = state / "pending_jobs.json"
        self.audio = state / "audio"
        self.audio.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.jobs: dict[int, Job] = {}
        self.recent: list[int] = []
        self.wake = {True: asyncio.Event(), False: asyncio.Event()}
        self._restore()

    def _restore(self) -> None:
        data = _load(self.path)
        if isinstance(data, dict):
            recent = data.get("recent")
            if isinstance(recent, list):
                self.recent = [t for t in recent if type(t) is int][-DEDUPE_LIMIT:]
            entries = data.get("jobs")
            for entry in entries if isinstance(entries, list) else []:
                try:
                    job = Job(**entry)
                    if job.valid():
                        self.jobs[job.timestamp] = job
                except (TypeError, ValueError):
                    LOG.warning("Ignoring invalid job")
        if self.audio_delay <= 0:
            for job in self.jobs.values():
                if self.deletes.find(job.timestamp) is not None:
                    job.delete_scheduled = False
            self.deletes.cancel(set(self.jobs) | set(self.recent))
            if self.jobs:
                self.save()
        else:
            for job in self.jobs.values():
                if not job.copying and not job.finished and not job.delete_scheduled:
                    self._schedule_audio(job)
                    self.save()
        owned = {a.get("audio") for job in self.jobs.values() for a in job.attachments}
        for path in self.audio.iterdir():
            if path.name not in owned and (path.is_file() or path.is_symlink()):
                path.unlink()

    def save(self) -> None:
        _save(self.path, {"jobs": [asdict(j) for j in self.jobs.values()], "recent": self.recent})

    def add(self, timestamp: int, attachments: list[dict]) -> None:
        if timestamp in self.jobs or timestamp in self.recent:
            return
        attachments = [{k: a.get(k) for k in ("id", "contentType", "filename")} for a in attachments]
        self.jobs[timestamp] = Job(timestamp, attachments, time.time(), [None] * len(attachments))
        self.save()
        self.wake[True].set()

    async def _copy(self, job: Job) -> None:
        for i, attachment in enumerate(job.attachments):
            url = _attachment_url(attachment)
            if not url:
                LOG.error("Invalid attachment ID")
                await self._finish(job, failed=True)
                return
            if "audio" not in attachment:
                name = job.audio_name(i)
                await _download(self.client, url, self.audio / name)
                attachment["audio"] = name
            if not attachment.get("deleted"):
                self.save()
            await _delete_attachments(self.client, [attachment])
        self._schedule_audio(job)
        job.copying = False
        job.next_try = 0
        self.save()
        self.wake[False].set()

    def _schedule_audio(self, job: Job) -> None:
        if self.audio_delay > 0:
            self.deletes.add([job.timestamp], LATE_DELETE_AGE, now=job.timestamp / 1000)
            job.delete_scheduled = True

    def _quote(self, job: Job) -> int | None:
        if job.delete_scheduled and self.deletes.find(job.timestamp) is None:
            return None
        return job.timestamp

    async def _notify(self, job: Job, message: str) -> None:
        try:
            timestamp = await _send_reply(self.client, self.number, message, self._quote(job))
        except Exception as error:
            _log_error("Notification", error)
            return
        if timestamp is not None:
            self.deletes.add([timestamp], self.transcript_delay)

    async def _reply(self, job: Job) -> None:
        for i, attachment in enumerate(job.attachments):
            if job.transcripts[i] is None:
                job.transcripts[i] = await whisper.transcribe(self.audio / attachment["audio"])
                self.save()
        if not job.parts:
            reply = "\n\n---\n\n".join(t for t in job.transcripts if t) or "(no speech detected)"
            job.parts = split_message(reply)
            self.save()
        while job.sent < len(job.parts):
            quote_timestamp = self._quote(job) if job.sent == 0 else None
            try:
                timestamp = await _send_reply(
                    self.client, self.number, job.parts[job.sent], quote_timestamp
                )
            except httpx.ReadTimeout:
                LOG.warning("Reply read timed out, assuming delivery to avoid duplicates")
                timestamp = None
            job.sent += 1
            if timestamp is not None:
                job.timestamps.append(timestamp)
            self.save()
        await self._finish(job)

    async def _finish(self, job: Job, failed: bool = False) -> None:
        # Persist the terminal state before any cleanup that could be interrupted.
        if not job.finished:
            job.finished = True
            self.save()
            if failed:
                await self._notify(job, "Transcription failed, see logs.")
        for attachment in job.attachments:
            if "audio" in attachment:
                (self.audio / attachment["audio"]).unlink(missing_ok=True)
        await _delete_attachments(self.client, job.attachments)
        # A missing entry after scheduling means the delete already ran.
        if not job.delete_scheduled or self.deletes.find(job.timestamp) is not None:
            self.deletes.add([job.timestamp], self.audio_delay)
        self.deletes.add(job.timestamps, self.transcript_delay)
        del self.jobs[job.timestamp]
        self.recent = (self.recent + [job.timestamp])[-DEDUPE_LIMIT:]
        self.save()

    async def _attempt(self, job: Job) -> None:
        if job.finished or time.time() >= job.first_seen + self.max_age:
            # A crash after the last send can leave only cleanup outstanding.
            complete = bool(job.parts) and job.sent == len(job.parts)
            await self._finish(job, failed=not complete)
            return
        try:
            if not job.copying:
                await self._reply(job)
            else:
                await self._copy(job)
            return
        except whisper.PermanentError as error:
            _log_error("Whisper", error.__cause__ or error)
            await self._finish(job, failed=True)
            return
        except whisper.RetryableError as error:
            _log_error("Whisper", error.__cause__ or error)
            if not job.waiting_sent and time.time() - job.first_seen >= WAITING_NOTE_AFTER:
                job.waiting_sent = True
                self.save()
                await self._notify(job, "Waiting for the PC, will transcribe when it is back.")
        except httpx.TransportError as error:
            _log_error("Download" if job.copying else "Send", error)
        except httpx.HTTPStatusError as error:
            _log_error("Download" if job.copying else "Send", error)
            permanent = error.response.status_code == 404 if job.copying else error.response.is_client_error
            if permanent:
                await self._finish(job, failed=True)
                return
        job.next_try = time.time() + RETRY_DELAY
        self.save()

    def _due(self, job: Job) -> float:
        if job.finished:
            return job.next_try
        return min(job.next_try, job.first_seen + self.max_age)

    async def process_due(self, copying: bool) -> None:
        for job in sorted(self.jobs.values(), key=lambda j: j.first_seen):
            if job.copying != copying or self._due(job) > time.time():
                continue
            try:
                await self._attempt(job)
            except Exception as error:
                _log_error("Job", error)
                job.next_try = time.time() + RETRY_DELAY
                try:
                    self.save()
                except OSError as save_error:
                    _log_error("Saving jobs", save_error)

    async def run(self, copying: bool) -> None:
        wake = self.wake[copying]
        while True:
            wake.clear()
            await self.process_due(copying)
            due = min((self._due(j) for j in self.jobs.values() if j.copying == copying), default=None)
            try:
                await asyncio.wait_for(wake.wait(), None if due is None else due - time.time())
            except TimeoutError:
                pass


async def _receive(
    ws_url: str,
    queue: JobQueue,
    own_number: str,
    own_uuid: str | None,
) -> None:
    backoff = 1
    while True:
        try:
            async with connect(ws_url) as socket:
                LOG.info("connected to Signal")
                backoff = 1
                async for frame in socket:
                    try:
                        message = json.loads(frame)
                    except (ValueError, RecursionError):
                        continue
                    note = extract_note_to_self(message, own_number, own_uuid)
                    if note is not None:
                        queue.add(*note)
        except (OSError, TimeoutError, WebSocketException) as error:
            _log_error("Signal websocket", error)
        LOG.info("disconnected from Signal, reconnecting in %d seconds", backoff)
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 60)


async def main() -> None:
    whisper.validate_url()
    own_number = os.environ.get("SIGNAL_NUMBER", "")
    if not re.fullmatch(r"\+[1-9][0-9]{1,14}", own_number):
        raise SystemExit("SIGNAL_NUMBER must be your phone number in E.164 format.")
    try:
        api_url = httpx.URL(os.environ.get("SIGNAL_API_URL") or "http://signal-cli:8080")
    except httpx.InvalidURL:
        raise SystemExit("SIGNAL_API_URL must be an HTTP or HTTPS URL.") from None
    if api_url.scheme not in ("http", "https") or not api_url.host:
        raise SystemExit("SIGNAL_API_URL must be an HTTP or HTTPS URL.")
    ws_url = str(api_url.copy_with(
        scheme="wss" if api_url.scheme == "https" else "ws",
        path=f"{api_url.path.rstrip('/')}/v1/receive/{own_number}",
    ))

    delays = {}
    for name, default in (("AUDIO_DELETE_AFTER", 300), ("TRANSCRIPT_DELETE_AFTER", 1800), ("JOB_MAX_AGE", 86400)):
        value = os.environ.get(name, "").strip()
        try:
            delays[name] = int(value) if value else default
        except ValueError:
            raise SystemExit(f"{name} must be a whole number of seconds.") from None
    if delays["JOB_MAX_AGE"] <= 0:
        raise SystemExit("JOB_MAX_AGE must be greater than zero.")
    state = Path(os.environ.get("STATE_DIR") or "/app/data")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    async with httpx.AsyncClient(base_url=api_url, timeout=SIGNAL_TIMEOUT) as client:
        queue = JobQueue(state, client, own_number, delays["AUDIO_DELETE_AFTER"],
                         delays["TRANSCRIPT_DELETE_AFTER"], delays["JOB_MAX_AGE"])
        own_uuid = await _own_uuid(client, own_number)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(queue.deletes.run(client, own_number))
            tasks.create_task(queue.run(copying=True))
            tasks.create_task(queue.run(copying=False))
            await _receive(ws_url, queue, own_number, own_uuid)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
