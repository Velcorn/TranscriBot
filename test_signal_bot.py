import asyncio
import json

import httpx
import pytest

import whisper
from signal_bot import _process_note, extract_note_to_self, split_message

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
