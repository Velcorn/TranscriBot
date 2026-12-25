import logging
import os
from pathlib import Path

import httpx

LOG = logging.getLogger(__name__)
WHISPER_URL = os.environ.get("WHISPER_URL", "").strip()
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "").strip() or "whisper-large-v3"
LANGUAGE = os.environ.get("LANGUAGE", "").strip()


class RetryableError(Exception):
    pass


class PermanentError(Exception):
    pass


def validate_url() -> None:
    try:
        url = httpx.URL(WHISPER_URL)
        if url.scheme in ("http", "https") and url.host:
            return
    except httpx.InvalidURL:
        pass
    raise SystemExit("WHISPER_URL is required and must be an HTTP or HTTPS URL.")


async def transcribe(path: Path) -> str:
    data = {"model": WHISPER_MODEL}
    if LANGUAGE:
        data["language"] = LANGUAGE
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=5)) as client:
            with path.open("rb") as audio:
                response = await client.post(
                    WHISPER_URL, auth=None, data=data, files={"file": (path.name, audio)}
                )
        response.raise_for_status()
    except httpx.TransportError as error:
        raise RetryableError from error
    except httpx.HTTPStatusError as error:
        if response.status_code == 400:
            raise PermanentError from error
        if response.is_client_error:
            LOG.error("Whisper configuration error (HTTP %d)", response.status_code)
        raise RetryableError from error

    try:
        result = response.json()
    except (ValueError, RecursionError) as error:
        raise RetryableError from error
    if not isinstance(result, dict) or not isinstance(result.get("text"), str):
        raise RetryableError
    return " ".join(result["text"].split())
