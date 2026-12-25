import asyncio
import json

import httpx
import pytest

import signal_bot
import whisper
from signal_bot import (
    DeleteSchedule,
    _delete_attachments,
    JobQueue,
    extract_note_to_self,
    split_message,
)

OWN_NUMBER = "+490000000"
OWN_UUID = "12345678-1234-1234-1234-123456789abc"
OTHER_NUMBER = "+490000001"
TIMESTAMP = 1700000000000


@pytest.fixture
def voice_note():
    return {
        "envelope": {
            "sourceNumber": OWN_NUMBER,
            "timestamp": TIMESTAMP,
            "syncMessage": {
                "sentMessage": {
                    "destinationNumber": OWN_NUMBER,
                    "timestamp": TIMESTAMP,
                    "attachments": [{"id": "voice-note", "contentType": "audio/aac"}],
                },
            },
        },
    }


def test_sync_voice_note_to_self_by_number(voice_note):
    attachments = voice_note["envelope"]["syncMessage"]["sentMessage"]["attachments"]
    assert extract_note_to_self(voice_note, OWN_NUMBER, None) == (TIMESTAMP, attachments)


def test_sync_voice_note_to_self_by_uuid(voice_note):
    envelope = voice_note["envelope"]
    del envelope["sourceNumber"]
    envelope["sourceUuid"] = OWN_UUID
    sent_message = envelope["syncMessage"]["sentMessage"]
    del sent_message["destinationNumber"]
    sent_message["destinationUuid"] = OWN_UUID

    assert extract_note_to_self(voice_note, OWN_NUMBER, OWN_UUID) == (
        TIMESTAMP,
        sent_message["attachments"],
    )


def test_sync_voice_note_to_another_contact_is_ignored(voice_note):
    voice_note["envelope"]["syncMessage"]["sentMessage"]["destinationNumber"] = OTHER_NUMBER
    assert extract_note_to_self(voice_note, OWN_NUMBER, OWN_UUID) is None


def test_group_voice_note_is_ignored(voice_note):
    voice_note["envelope"]["syncMessage"]["sentMessage"]["groupInfo"] = {"groupId": "group"}
    assert extract_note_to_self(voice_note, OWN_NUMBER, OWN_UUID) is None


def test_text_only_note_to_self_is_ignored(voice_note):
    sent_message = voice_note["envelope"]["syncMessage"]["sentMessage"]
    del sent_message["attachments"]
    sent_message["message"] = "a text note"
    assert extract_note_to_self(voice_note, OWN_NUMBER, OWN_UUID) is None


def test_non_audio_attachment_is_ignored(voice_note):
    sent_message = voice_note["envelope"]["syncMessage"]["sentMessage"]
    sent_message["attachments"] = [{"id": "image", "contentType": "image/png"}]
    assert extract_note_to_self(voice_note, OWN_NUMBER, OWN_UUID) is None


def test_data_message_fallback():
    attachments = [{"id": "voice-note", "contentType": "audio/aac"}]
    message = {
        "envelope": {
            "source": OWN_NUMBER,
            "timestamp": TIMESTAMP,
            "dataMessage": {"attachments": attachments},
        },
    }
    assert extract_note_to_self(message, OWN_NUMBER, None) == (TIMESTAMP, attachments)


def test_split_long_message():
    message = "a" * 2000 + "b" * 2000 + "c"
    parts = list(split_message(message))

    assert [len(part) for part in parts] == [2000, 2000, 1]
    assert "".join(parts) == message


@pytest.mark.parametrize("transcript", ["hello", "a" * 2000 + "b", None])
def test_process_note(voice_note, monkeypatch, transcript, tmp_path):
    timestamp, attachments = extract_note_to_self(voice_note, OWN_NUMBER)
    sent = []
    base_payload = {"number": OWN_NUMBER, "recipients": [OWN_NUMBER]}
    quote_fields = {"quote_timestamp": timestamp, "quote_author": OWN_NUMBER}

    def handle_request(request):
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.method == "GET":
            assert request.url.path == "/v1/attachments/voice-note"
            return httpx.Response(200, content=b"audio")
        assert request.method == "POST"
        assert request.url.path == "/v2/send"
        sent.append(json.loads(request.content))
        return httpx.Response(201, json={})

    async def transcribe(path):
        assert sent == []
        assert path.read_bytes() == b"audio"
        if transcript is None:
            raise whisper.PermanentError
        return transcript

    monkeypatch.setattr(whisper, "transcribe", transcribe)

    async def process():
        transport = httpx.MockTransport(handle_request)
        async with httpx.AsyncClient(transport=transport, base_url="http://signal.test") as client:
            queue = JobQueue(tmp_path, client, OWN_NUMBER, 0, 1800, 86400)
            queue.add(timestamp, attachments)
            await queue.process_due(True)
            await queue.process_due(False)
            return [e["timestamp"] for e in queue.deletes.pending]

    asyncio.run(process())

    message = transcript if transcript is not None else "Transcription failed, see logs."
    expected = [{**base_payload, **quote_fields, "message": message[:2000]}]
    if message[2000:]:
        expected.append({**base_payload, "message": message[2000:]})
    assert sent == expected
    assert not any("edit_timestamp" in payload for payload in sent)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(201, json=[{"timestamp": str(TIMESTAMP + 1)}]),
        httpx.Response(201, json={"timestamp": str(TIMESTAMP + 1)}),
    ],
)
def test_process_note_returns_new_message_timestamps(voice_note, monkeypatch, response, tmp_path):
    timestamp, attachments = extract_note_to_self(voice_note, OWN_NUMBER)
    responses = iter([response, httpx.Response(201, json={"timestamp": "invalid"})])

    def handle_request(request):
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.method == "GET":
            return httpx.Response(200, content=b"audio")
        return next(responses)

    async def transcribe(path):
        return "a" * 2000 + "b"

    monkeypatch.setattr(whisper, "transcribe", transcribe)

    async def process():
        transport = httpx.MockTransport(handle_request)
        async with httpx.AsyncClient(transport=transport, base_url="http://signal.test") as client:
            queue = JobQueue(tmp_path, client, OWN_NUMBER, 0, 1800, 86400)
            queue.add(timestamp, attachments)
            await queue.process_due(True)
            await queue.process_due(False)
            return [e["timestamp"] for e in queue.deletes.pending]

    assert asyncio.run(process()) == [TIMESTAMP + 1]


def test_delete_attachments():
    deleted = []

    def handle_request(request):
        deleted.append((request.method, request.url.raw_path.decode()))
        return httpx.Response(204)

    async def run():
        transport = httpx.MockTransport(handle_request)
        async with httpx.AsyncClient(transport=transport, base_url="http://signal.test") as client:
            await _delete_attachments(client, [{"id": "a/b"}, {"id": ".."}])

    asyncio.run(run())
    assert deleted == [("DELETE", "/v1/attachments/a%2Fb")]


def test_delete_schedule_persists_and_runs_due(tmp_path):
    path = tmp_path / "pending.json"
    schedule = DeleteSchedule(path)
    schedule.add([1, 2], 300, now=1000)
    schedule.add([3], 1800, now=1000)
    schedule.add([4], 0, now=1000)
    assert DeleteSchedule(path).pending == [
        {"timestamp": 1, "due": 1300}, {"timestamp": 2, "due": 1300}, {"timestamp": 3, "due": 2800},
    ]

    requests = []

    def handle_request(request):
        body = json.loads(request.content)
        requests.append((request.method, request.url.path, body))
        if body["timestamp"] == 2:
            return httpx.Response(400, json={"error": "nope"})
        return httpx.Response(201, json={})

    async def run():
        transport = httpx.MockTransport(handle_request)
        async with httpx.AsyncClient(transport=transport, base_url="http://signal.test") as client:
            await schedule.run_due(client, OWN_NUMBER, now=1500)

    asyncio.run(run())
    assert requests == [
        ("DELETE", f"/v1/remote-delete/{OWN_NUMBER}", {"recipient": OWN_NUMBER, "timestamp": 1}),
        ("DELETE", f"/v1/remote-delete/{OWN_NUMBER}", {"recipient": OWN_NUMBER, "timestamp": 2}),
    ]
    assert DeleteSchedule(path).pending == [{"timestamp": 3, "due": 2800}]


def test_delete_schedule_retries_server_errors_and_drops_stale(tmp_path):
    schedule = DeleteSchedule(tmp_path / "pending.json")
    schedule.add([1], 1, now=0)
    schedule.add([2], 1, now=100_000)

    async def run():
        transport = httpx.MockTransport(lambda request: httpx.Response(500))
        async with httpx.AsyncClient(transport=transport, base_url="http://signal.test") as client:
            await schedule.run_due(client, OWN_NUMBER, now=100_010)

    asyncio.run(run())
    assert schedule.pending == [{"timestamp": 2, "due": 100_001}]


def test_delete_schedule_ignores_corrupt_file(tmp_path):
    path = tmp_path / "pending.json"
    path.write_text("{not json")
    assert DeleteSchedule(path).pending == []


@pytest.fixture
def bot(tmp_path, monkeypatch, voice_note):
    class Bot:
        now = TIMESTAMP / 1000
        sent = []
        deleted = []
        downloads = []
        sends = []
        results = []
        calls = []
        download_status = 200

        def handle(self, request):
            if request.method == "GET":
                self.downloads.append(request.url.path)
                return httpx.Response(self.download_status, content=b"audio")
            if request.method == "DELETE":
                self.deleted.append(request.url.path)
                return httpx.Response(204)
            self.sent.append(json.loads(request.content))
            status = self.sends.pop(0) if self.sends else 201
            if isinstance(status, Exception):
                raise status
            return httpx.Response(status, json={"timestamp": TIMESTAMP + len(self.sent)})

        async def transcribe(self, path):
            self.calls.append(path)
            assert path.read_bytes() == b"audio"
            result = self.results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        def restart(self, delay=300, age=86400):
            self.queue = JobQueue(tmp_path, self.client, OWN_NUMBER, delay, 1800, age)

        def step(self, seconds=0):
            self.now += seconds
            asyncio.run(self.queue.process_due(True))
            asyncio.run(self.queue.process_due(False))

        def clean(self):
            assert not self.queue.jobs
            assert not list(self.queue.audio.iterdir())

    bot = Bot()
    monkeypatch.setattr(signal_bot.time, "time", lambda: bot.now)
    monkeypatch.setattr(whisper, "transcribe", bot.transcribe)
    bot.client = httpx.AsyncClient(base_url="http://signal.test", transport=httpx.MockTransport(bot.handle))
    bot.restart()
    bot.note = extract_note_to_self(voice_note, OWN_NUMBER)
    yield bot
    asyncio.run(bot.client.aclose())


def test_retry_restart_dedupe_and_delete(bot):
    bot.results = [whisper.RetryableError(), "hello"]
    bot.queue.add(*bot.note)
    bot.queue.add(*bot.note)
    bot.step()
    assert bot.deleted == ["/v1/attachments/voice-note"]
    assert bot.queue.deletes.pending == [{"timestamp": TIMESTAMP, "due": bot.now + 23 * 3600}]
    for path in (bot.queue.path, bot.queue.deletes.path, bot.calls[0]):
        assert path.stat().st_mode & 0o777 == 0o600
    orphan = bot.queue.audio / "orphan"
    orphan.touch()
    bot.restart()
    assert not orphan.exists()
    bot.queue.add(*bot.note)
    bot.step(59)
    assert not bot.sent
    bot.step(1)
    bot.clean()
    bot.restart()
    bot.queue.add(*bot.note)
    assert not bot.queue.jobs
    assert len(bot.downloads) == len(bot.deleted) == len(bot.sent) == 1
    assert bot.sent[0]["message"] == "hello"
    assert bot.queue.deletes.pending == [
        {"timestamp": TIMESTAMP, "due": bot.now + 300},
        {"timestamp": TIMESTAMP + 1, "due": bot.now + 1800},
    ]


def test_waiting_only_once(bot):
    bot.results = [whisper.RetryableError()] * 7
    bot.queue.add(*bot.note)
    bot.step()
    for _ in range(4):
        bot.step(60)
    assert not bot.sent
    bot.step(60)
    bot.restart()
    bot.step(60)
    assert [p["message"] for p in bot.sent] == ["Waiting for the PC, will transcribe when it is back."]
    assert bot.queue.deletes.find(TIMESTAMP + 1)["due"] == bot.now - 60 + 1800


@pytest.mark.parametrize("error", [whisper.RetryableError(), RuntimeError("private")])
def test_failure_does_not_block_next_job(bot, error, caplog):
    bot.results = [error, "second", "first"]
    bot.queue.add(*bot.note)
    bot.queue.add(TIMESTAMP + 20, bot.note[1])
    bot.step()
    assert [p["message"] for p in bot.sent] == ["second"]
    bot.step(60)
    assert [p["message"] for p in bot.sent] == ["second", "first"]
    assert "private" not in caplog.text
    bot.clean()


def test_copy_during_transcription(bot, monkeypatch):
    async def blocked(path):
        started.set()
        await release.wait()
        return "ok"

    async def run():
        bot.queue.add(*bot.note)
        await bot.queue.process_due(True)
        task = asyncio.create_task(bot.queue.process_due(False))
        await started.wait()
        bot.queue.add(TIMESTAMP + 20, bot.note[1])
        await bot.queue.process_due(True)
        assert len(bot.deleted) == 2
        release.set()
        await task

    started, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(whisper, "transcribe", blocked)
    asyncio.run(run())


def test_expired_on_restart(bot):
    bot.results = [whisper.RetryableError()]
    bot.queue.add(*bot.note)
    bot.step()
    bot.now += 30
    bot.restart(age=30)
    bot.step()
    assert len(bot.calls) == 1
    assert [p["message"] for p in bot.sent] == ["Transcription failed, see logs."]
    bot.clean()


@pytest.mark.parametrize("stage", ["download", "whisper", "send"])
def test_permanent_failure(bot, stage):
    bot.download_status = 404 if stage == "download" else 200
    bot.results = [whisper.PermanentError() if stage == "whisper" else "hello"]
    bot.sends = [403] if stage == "send" else []
    bot.queue.add(*bot.note)
    bot.step()
    bot.step(60)
    assert bot.sent[-1]["message"] == "Transcription failed, see logs."
    assert len(bot.sent) == (2 if stage == "send" else 1)
    bot.clean()


def test_reply_read_timeout_skips_retry_and_continues(bot, caplog):
    first = "private " * 250
    bot.results = [first + "next"]
    bot.sends = [httpx.ReadTimeout("private")]
    bot.queue.add(*bot.note)
    bot.step()
    bot.clean()
    assert [p["message"] for p in bot.sent] == [first, "next"]
    assert [e["timestamp"] for e in bot.queue.deletes.pending] == [TIMESTAMP, TIMESTAMP + 2]
    assert "assuming delivery" in caplog.text
    assert "private" not in caplog.text


def test_resume_parts_and_attachments(bot):
    bot.results = ["a" * 2000, whisper.RetryableError(), "b"]
    bot.sends = [201, 500, 201]
    bot.queue.add(TIMESTAMP, bot.note[1] + [{"id": "second", "contentType": "audio/mpeg"}])
    bot.step()
    bot.restart()
    bot.step(60)
    bot.restart()
    bot.step(60)
    assert len(bot.calls) == 3
    assert [p["message"] for p in bot.sent] == ["a" * 2000, "\n\n---\n\nb", "\n\n---\n\nb"]
    assert ["quote_timestamp" in p for p in bot.sent] == [True, False, False]
    assert [e["timestamp"] for e in bot.queue.deletes.pending] == [TIMESTAMP, TIMESTAMP + 1, TIMESTAMP + 3]
    bot.clean()


@pytest.mark.parametrize("delay", [0, 300])
def test_late_reply(bot, delay):
    bot.restart(delay=delay)
    bot.queue.add(*bot.note)
    bot.results = [whisper.RetryableError(), "hello"]
    bot.step()
    bot.now += 23 * 3600
    asyncio.run(bot.queue.deletes.run_due(bot.client, OWN_NUMBER))
    bot.restart(delay=delay)
    bot.step()
    assert ("quote_timestamp" in bot.sent[0]) == (delay == 0)
    assert len(bot.deleted) == (1 if delay == 0 else 2)
    assert bot.queue.deletes.find(TIMESTAMP) is None
    bot.clean()


def test_run_due_keeps_concurrent_add(tmp_path):
    schedule = DeleteSchedule(tmp_path / "deletes.json")
    schedule.add([1], 1, now=0)

    def handle(request):
        schedule.add([2], 1, now=0)
        return httpx.Response(204)

    async def run():
        async with httpx.AsyncClient(base_url="http://signal.test", transport=httpx.MockTransport(handle)) as client:
            await schedule.run_due(client, OWN_NUMBER, now=2)

    asyncio.run(run())
    assert DeleteSchedule(schedule.path).pending == [{"timestamp": 2, "due": 1}]


@pytest.mark.parametrize("status", [0, 500, 403, 400, 200, 201])
def test_whisper(monkeypatch, tmp_path, status, caplog):
    path = tmp_path / "test.aac"
    path.write_bytes(b"audio")
    monkeypatch.setattr(whisper, "WHISPER_URL", "http://whisper.test/v1/audio/transcriptions")
    monkeypatch.setattr(whisper, "LANGUAGE", "")
    attempts = []

    def handle(request):
        assert "authorization" not in request.headers
        assert b'name="language"' not in request.content
        assert request.extensions["timeout"]["connect"] == 5
        assert request.extensions["timeout"]["read"] == 300
        attempts.append(request)
        if len(attempts) > 1:
            return httpx.Response(200, json={"text": "  hello \n world "})
        if not status:
            raise httpx.ConnectError("private")
        if status == 201:
            return httpx.Response(200, json={"text": 1})
        return httpx.Response(status, text="private")

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    with pytest.raises(whisper.PermanentError if status == 400 else whisper.RetryableError) as exc:
        asyncio.run(whisper.transcribe(path))
    if status in (400, 403, 500):
        assert exc.value.__cause__.response.status_code == status
    if status == 403:
        assert "configuration error" in caplog.text
    assert "private" not in caplog.text
    assert asyncio.run(whisper.transcribe(path)) == "hello world"


@pytest.mark.parametrize("url", ["", "ftp://example.org", "http://"])
def test_invalid_whisper_url(monkeypatch, url):
    monkeypatch.setattr(whisper, "WHISPER_URL", url)
    with pytest.raises(SystemExit, match="WHISPER_URL"):
        asyncio.run(signal_bot.main())


def test_download_retry_does_not_send_waiting_notice(bot):
    bot.download_status = 500
    bot.queue.add(*bot.note)
    bot.step(300)
    assert not bot.sent and not bot.deleted and not bot.calls
    bot.download_status = 200
    bot.results = ["ok"]
    bot.step(60)
    assert [p["message"] for p in bot.sent] == ["ok"]
    bot.clean()


def test_expired_after_last_part_only_cleans_up(bot, monkeypatch):
    async def crash(job):
        raise asyncio.CancelledError

    bot.results = ["already sent"]
    monkeypatch.setattr(bot.queue, "_finish", crash)
    bot.queue.add(*bot.note)
    with pytest.raises(asyncio.CancelledError):
        bot.step()
    bot.restart()
    bot.step(86400)
    assert len(bot.sent) == 1
    bot.clean()


def test_corrupt_job_file(bot):
    bot.queue.path.write_text("{bad")
    bot.restart()
    bot.clean()


def test_disable_audio_delete_while_pending(bot):
    bot.results = [whisper.RetryableError(), "hello"]
    bot.queue.add(*bot.note)
    bot.step()
    bot.restart(delay=0)
    assert not bot.queue.deletes.pending
    bot.step(60)
    assert bot.sent[0]["quote_timestamp"] == TIMESTAMP
    assert bot.queue.deletes.find(TIMESTAMP) is None


@pytest.mark.parametrize("value", ["0", "-1", "abc"])
def test_invalid_job_max_age(monkeypatch, value):
    monkeypatch.setattr(whisper, "WHISPER_URL", "http://whisper.test")
    monkeypatch.setenv("SIGNAL_NUMBER", OWN_NUMBER)
    monkeypatch.setenv("JOB_MAX_AGE", value)
    with pytest.raises(SystemExit, match="JOB_MAX_AGE"):
        asyncio.run(signal_bot.main())
