import asyncio
import json

import httpx
import pytest

import whisper
from signal_bot import (
    DeleteSchedule,
    _delete_attachments,
    _process_note,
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


@pytest.mark.parametrize(
    ("transcript", "placeholder_response", "edit_timestamp"),
    [
        ("hello", httpx.Response(201, json={"timestamp": str(TIMESTAMP + 1)}), TIMESTAMP + 1),
        ("hello", httpx.Response(201, json=[{"timestamp": str(TIMESTAMP + 1)}]), TIMESTAMP + 1),
        ("a" * 2000 + "b", httpx.Response(201, json={"timestamp": str(TIMESTAMP + 1)}), TIMESTAMP + 1),
        (None, httpx.Response(201, json={"timestamp": str(TIMESTAMP + 1)}), TIMESTAMP + 1),
        ("hello", httpx.Response(500), None),
        ("hello", httpx.Response(201, json={"timestamp": "invalid"}), None),
        (None, httpx.Response(201, json={}), None),
    ],
)
def test_process_note(voice_note, monkeypatch, caplog, transcript, placeholder_response, edit_timestamp):
    timestamp, attachments = extract_note_to_self(voice_note, OWN_NUMBER)
    sent = []
    base_payload = {"number": OWN_NUMBER, "recipients": [OWN_NUMBER]}
    quote_fields = {"quote_timestamp": timestamp, "quote_author": OWN_NUMBER}
    placeholder = {**base_payload, **quote_fields, "message": "Transcribing…"}

    def handle_request(request):
        if request.method == "GET":
            assert request.url.path == "/v1/attachments/voice-note"
            return httpx.Response(200, content=b"audio")
        assert request.method == "POST"
        assert request.url.path == "/v2/send"
        sent.append(json.loads(request.content))
        return placeholder_response if len(sent) == 1 else httpx.Response(201, json={})

    async def transcribe(path):
        assert sent == [placeholder]
        assert path.read_bytes() == b"audio"
        if transcript is None:
            raise RuntimeError("transcription error")
        return transcript

    monkeypatch.setattr(whisper, "transcribe", transcribe)

    async def process():
        transport = httpx.MockTransport(handle_request)
        async with httpx.AsyncClient(transport=transport, base_url="http://signal.test") as client:
            await _process_note(client, OWN_NUMBER, timestamp, attachments, ())

    asyncio.run(process())

    message = transcript if transcript is not None else "Transcription failed, see logs."
    first = {**base_payload, **quote_fields, "message": message[:2000]}
    if edit_timestamp is not None:
        first["edit_timestamp"] = edit_timestamp
    expected = [placeholder, first]
    if message[2000:]:
        expected.append({**base_payload, "message": message[2000:]})
    assert sent == expected
    if placeholder_response.status_code == 500:
        assert "Transcribing placeholder failed (HTTP 500)" in caplog.text


def test_process_note_returns_new_message_timestamps(voice_note, monkeypatch):
    timestamp, attachments = extract_note_to_self(voice_note, OWN_NUMBER)
    responses = iter([
        httpx.Response(201, json=[{"timestamp": str(TIMESTAMP + 1)}]),
        httpx.Response(201, json=[{"timestamp": str(TIMESTAMP + 2)}]),
        httpx.Response(201, json=[{"timestamp": str(TIMESTAMP + 3)}]),
    ])

    def handle_request(request):
        if request.method == "GET":
            return httpx.Response(200, content=b"audio")
        return next(responses)

    async def transcribe(path):
        return "a" * 2000 + "b"

    monkeypatch.setattr(whisper, "transcribe", transcribe)

    async def process():
        transport = httpx.MockTransport(handle_request)
        async with httpx.AsyncClient(transport=transport, base_url="http://signal.test") as client:
            return await _process_note(client, OWN_NUMBER, timestamp, attachments, ())

    # placeholder + overflow part; the edit's own timestamp is not a separate message
    assert asyncio.run(process()) == [TIMESTAMP + 1, TIMESTAMP + 3]


def test_delete_attachments():
    deleted = []

    def handle_request(request):
        deleted.append((request.method, request.url.raw_path.decode()))
        return httpx.Response(204)

    async def run():
        transport = httpx.MockTransport(handle_request)
        async with httpx.AsyncClient(transport=transport, base_url="http://signal.test") as client:
            await _delete_attachments(client, [{"id": "a/b"}, {"id": ".."}], ())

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
            await schedule.run_due(client, OWN_NUMBER, (), now=1500)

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
            await schedule.run_due(client, OWN_NUMBER, (), now=100_010)

    asyncio.run(run())
    assert schedule.pending == [{"timestamp": 2, "due": 100_001}]


def test_delete_schedule_ignores_corrupt_file(tmp_path):
    path = tmp_path / "pending.json"
    path.write_text("{not json")
    assert DeleteSchedule(path).pending == []
