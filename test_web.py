import importlib

import pytest
from starlette.testclient import TestClient

TEST_TOKEN = "test-token-" + "0" * 32
AUTH = {"Authorization": f"Bearer {TEST_TOKEN}"}


@pytest.fixture
def endpoint(monkeypatch):
    monkeypatch.setenv("OVH_API_KEY", "dummy")
    monkeypatch.setenv("HTTP_TOKEN", TEST_TOKEN)
    web = importlib.import_module("web")
    paths = []

    async def fake_transcribe(path):
        paths.append(path)
        return path.read_text(encoding="utf-8")

    monkeypatch.setattr(web.whisper, "transcribe", fake_transcribe)
    with TestClient(web.app) as client:
        yield web, client, paths
    assert all(not path.exists() for path in paths)


def test_requires_token(endpoint):
    _, client, paths = endpoint
    response = client.post("/transcribe", files={"file": ("clip.ogg", b"Audio")})
    assert response.status_code == 401
    assert paths == []


def test_one_file(endpoint):
    _, client, paths = endpoint
    response = client.post(
        "/transcribe", headers=AUTH, files={"file": ("clip.m4a", "Grüße".encode())}
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    assert response.text == "Grüße"
    assert [path.suffix for path in paths] == [".m4a"]


def test_multiple_files(endpoint):
    _, client, paths = endpoint
    response = client.post(
        "/transcribe",
        headers=AUTH,
        files=[("file", ("first", b"First")), ("file", ("silence.ogg", b""))],
    )
    assert response.status_code == 200
    assert response.text == "First\n\n---\n\n(no speech detected)"
    assert [path.suffix for path in paths] == [".ogg", ".ogg"]


def test_rejects_oversize_upload(endpoint, monkeypatch):
    web, client, paths = endpoint
    monkeypatch.setattr(web, "MAX_UPLOAD_SIZE", 5)
    response = client.post(
        "/transcribe",
        headers=AUTH,
        files=[("file", ("first.ogg", b"abc")), ("file", ("second.ogg", b"def"))],
    )
    assert response.status_code == 413
    assert paths == []
