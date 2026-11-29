import asyncio
import base64
import json
import logging
import mimetypes
import os
import re
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote

import httpx
from websockets import connect
from websockets.exceptions import InvalidStatus, WebSocketException


LOG = logging.getLogger(__name__)
MESSAGE_LIMIT = 2000
DEDUPE_LIMIT = 200
REMOTE_DELETE_WINDOW = 24 * 60 * 60
DELETE_POLL = 60
DESTINATION_FIELDS = ("destination", "destinationNumber", "destinationUuid", "destinationServiceId")
RECIPIENT_FIELDS = (*DESTINATION_FIELDS, "recipient", "recipientNumber", "recipientUuid", "recipientServiceId")
PRIVATE_FIELD = re.compile(
    r'(?i)("(?:[\w.-]*(?:token|password|secret|key|authorization)[\w.-]*|'
    r'message|transcript|text|attachment|content|data)"\s*:\s*)"(?:\\.|[^"\\])*"'
)
BEARER = re.compile(r"(?i)\b(bearer\s+)\S+")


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


def _log_error(
    operation: str, error: Exception, redactions: tuple[str, ...], message: str = ""
) -> None:
    if isinstance(error, httpx.HTTPStatusError):
        response = error.response
        content_type = response.headers.get("content-type", "").lower()
        body = response.text if not content_type.startswith(("audio/", "application/octet-stream")) else ""
        status = response.status_code
    elif isinstance(error, InvalidStatus):
        status = error.response.status_code
        body = (error.response.body or b"").decode("utf-8", errors="replace")
    else:
        LOG.error("%s failed (%s)", operation, type(error).__name__)
        return

    private_values = {
        form
        for value in (*redactions, message) if value
        for form in (value, json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1])
    }
    if private_values:
        pattern = "|".join(re.escape(value) for value in sorted(private_values, key=len, reverse=True))
        body = re.sub(pattern, "<redacted>", body)
    body = PRIVATE_FIELD.sub(r'\1"<redacted>"', body)
    body = BEARER.sub(r"\1<redacted>", body)
    body = " ".join(body.splitlines())
    LOG.error("%s failed (HTTP %s) %.300s", operation, status, body)


def _attachment_suffix(attachment: dict) -> str:
    filename = attachment.get("filename")
    if isinstance(filename, str):
        suffix = Path(filename).suffix
        if re.fullmatch(r"\.[A-Za-z0-9]{1,16}", suffix):
            return suffix
    content_type = attachment["contentType"].split(";", 1)[0].strip()
    return mimetypes.guess_extension(content_type) or ".aac"


async def _transcribe_attachment(client: httpx.AsyncClient, attachment: dict) -> str:
    from whisper import transcribe

    attachment_id = attachment.get("id")
    if not isinstance(attachment_id, str) or attachment_id in {"", ".", ".."}:
        raise ValueError("Missing or invalid attachment ID")
    with NamedTemporaryFile(suffix=_attachment_suffix(attachment)) as audio:
        async with client.stream("GET", f"/v1/attachments/{quote(attachment_id, safe='')}") as response:
            if not response.is_success:
                await response.aread()
                response.raise_for_status()
            async for chunk in response.aiter_bytes():
                audio.write(chunk)
        audio.flush()
        return await transcribe(Path(audio.name))


async def _send_reply(
    client: httpx.AsyncClient,
    own_number: str,
    message: str,
    timestamp: int | None,
    edit_timestamp: int | None = None,
) -> int | None:
    payload = {"number": own_number, "recipients": [own_number], "message": message}
    if timestamp is not None:
        payload.update(quote_timestamp=timestamp, quote_author=own_number)
    if edit_timestamp is not None:
        payload["edit_timestamp"] = edit_timestamp
    response = await client.post("/v2/send", json=payload)
    response.raise_for_status()
    try:
        result = response.json()
        if isinstance(result, list):
            result = result[0] if result else None
        sent_timestamp = result.get("timestamp") if isinstance(result, dict) else None
        if type(sent_timestamp) in (int, str):
            return int(sent_timestamp)
    except ValueError:
        pass
    return None


async def _process_note(
    client: httpx.AsyncClient,
    own_number: str,
    timestamp: int,
    attachments: list[dict],
    redactions: tuple[str, ...],
) -> list[int]:
    """Process one voice note and return the timestamps of the bot messages it created."""
    LOG.info("accepted note-to-self, %d audio attachments", len(attachments))
    placeholder_timestamp = None
    sent: list[int] = []
    try:
        placeholder_timestamp = await _send_reply(client, own_number, "Transcribing…", timestamp)
    except Exception as error:
        _log_error("Transcribing placeholder", error, redactions)
    if placeholder_timestamp is not None:
        sent.append(placeholder_timestamp)

    quote_timestamp = timestamp
    message = ""
    try:
        transcripts = [await _transcribe_attachment(client, attachment) for attachment in attachments]
        reply = "\n\n---\n\n".join(text for text in transcripts if text) or "(no speech detected)"
        LOG.info("reply length: %d characters", len(reply))
        for message in split_message(reply):
            edit_timestamp = placeholder_timestamp if quote_timestamp is not None else None
            sent_timestamp = await _send_reply(client, own_number, message, quote_timestamp, edit_timestamp)
            if edit_timestamp is None and sent_timestamp is not None:
                sent.append(sent_timestamp)
            quote_timestamp = None
    except Exception as error:
        _log_error("Transcription or reply", error, redactions, message)
        try:
            sent_timestamp = await _send_reply(
                client, own_number, "Transcription failed, see logs.", timestamp, placeholder_timestamp
            )
            if placeholder_timestamp is None and sent_timestamp is not None:
                sent.append(sent_timestamp)
        except Exception as reply_error:
            _log_error("Failure notification", reply_error, redactions)
    return sent


async def _delete_attachments(
    client: httpx.AsyncClient, attachments: list[dict], redactions: tuple[str, ...]
) -> None:
    for attachment in attachments:
        attachment_id = attachment.get("id")
        if not isinstance(attachment_id, str) or attachment_id in {"", ".", ".."}:
            continue
        try:
            response = await client.delete(f"/v1/attachments/{quote(attachment_id, safe='')}")
            response.raise_for_status()
        except Exception as error:
            _log_error("Attachment delete", error, redactions)


class DeleteSchedule:
    """Remote deletes of Note to Self messages, persisted so restarts don't lose them."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.pending: list[dict] = self._load()
        self.wake = asyncio.Event()

    def _load(self) -> list[dict]:
        if self.path is None or not self.path.exists():
            return []
        try:
            entries = json.loads(self.path.read_text())
        except (OSError, ValueError):
            LOG.warning("pending deletes unreadable, starting empty")
            return []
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
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.pending))
            os.replace(tmp, self.path)
        except OSError as error:
            LOG.error("saving pending deletes failed (%s)", type(error).__name__)

    def add(self, timestamps: list[int], delay: int, now: float | None = None) -> None:
        if delay <= 0 or not timestamps:
            return
        due = (time.time() if now is None else now) + delay
        self.pending.extend({"timestamp": timestamp, "due": due} for timestamp in timestamps)
        self._save()
        self.wake.set()

    async def run_due(
        self,
        client: httpx.AsyncClient,
        own_number: str,
        redactions: tuple[str, ...],
        now: float | None = None,
    ) -> None:
        now = time.time() if now is None else now
        keep, deleted, dropped = [], 0, 0
        for entry in self.pending:
            if entry["due"] > now:
                keep.append(entry)
                continue
            if now - entry["due"] > REMOTE_DELETE_WINDOW:
                dropped += 1
                continue
            try:
                response = await client.request(
                    "DELETE",
                    f"/v1/remote-delete/{own_number}",
                    json={"recipient": own_number, "timestamp": entry["timestamp"]},
                )
                response.raise_for_status()
                deleted += 1
            except httpx.HTTPStatusError as error:
                _log_error("Remote delete", error, redactions)
                if error.response.status_code >= 500:
                    keep.append(entry)
                else:
                    dropped += 1
            except Exception as error:
                _log_error("Remote delete", error, redactions)
                keep.append(entry)
        if deleted or dropped:
            LOG.info("deleted %d messages, dropped %d", deleted, dropped)
            self.pending = keep
            self._save()

    async def run(self, client: httpx.AsyncClient, own_number: str, redactions: tuple[str, ...]) -> None:
        while True:
            await self.run_due(client, own_number, redactions)
            next_due = min((entry["due"] for entry in self.pending), default=None)
            timeout = DELETE_POLL if next_due is None else min(DELETE_POLL, max(0, next_due - time.time()))
            self.wake.clear()
            try:
                await asyncio.wait_for(self.wake.wait(), timeout)
            except TimeoutError:
                pass


async def _process_queue(
    queue: asyncio.Queue[tuple[int, list[dict]]],
    client: httpx.AsyncClient,
    own_number: str,
    redactions: tuple[str, ...],
    deletes: DeleteSchedule | None = None,
    audio_delay: int = 0,
    transcript_delay: int = 0,
) -> None:
    processed: dict[int, None] = {}
    while True:
        timestamp, attachments = await queue.get()
        try:
            if timestamp not in processed:
                sent = await _process_note(client, own_number, timestamp, attachments, redactions)
                await _delete_attachments(client, attachments, redactions)
                if deletes is not None:
                    deletes.add([timestamp], audio_delay)
                    deletes.add(sent, transcript_delay)
                processed[timestamp] = None
                if len(processed) > DEDUPE_LIMIT:
                    del processed[next(iter(processed))]
        finally:
            queue.task_done()


async def _receive(
    ws_url: str,
    queue: asyncio.Queue[tuple[int, list[dict]]],
    own_number: str,
    own_uuid: str | None,
    redactions: tuple[str, ...],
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
                        queue.put_nowait(note)
        except (OSError, TimeoutError, WebSocketException) as error:
            _log_error("Signal websocket", error, redactions)
        LOG.info("disconnected from Signal, reconnecting in %d seconds", backoff)
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 60)


async def main() -> None:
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
    for name, default in (("AUDIO_DELETE_AFTER", 300), ("TRANSCRIPT_DELETE_AFTER", 1800)):
        value = os.environ.get(name, "").strip()
        try:
            delays[name] = int(value) if value else default
        except ValueError:
            raise SystemExit(f"{name} must be a whole number of seconds.") from None
    deletes = DeleteSchedule(Path(os.environ.get("STATE_DIR") or "/app/data") / "pending_deletes.json")

    basic_auth = ""
    if api_url.username or api_url.password:
        basic_auth = base64.b64encode(f"{api_url.username}:{api_url.password}".encode()).decode()
    redactions = (
        os.environ.get("OVH_API_KEY", ""),
        api_url.username,
        api_url.password,
        basic_auth,
        *(value for _, value in api_url.params.multi_items()),
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    queue: asyncio.Queue[tuple[int, list[dict]]] = asyncio.Queue()
    async with httpx.AsyncClient(base_url=api_url) as client:
        own_uuid = await _own_uuid(client, own_number)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(deletes.run(client, own_number, redactions))
            tasks.create_task(_process_queue(
                queue, client, own_number, redactions,
                deletes, delays["AUDIO_DELETE_AFTER"], delays["TRANSCRIPT_DELETE_AFTER"],
            ))
            await _receive(ws_url, queue, own_number, own_uuid, redactions)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
