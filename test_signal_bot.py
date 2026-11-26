import pytest

from signal_bot import extract_note_to_self, split_message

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
