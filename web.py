import hmac
import logging
import os
import tempfile
from collections.abc import AsyncGenerator
from pathlib import Path
from shutil import copyfileobj

import httpx
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

import whisper

HTTP_TOKEN = os.environ.get("HTTP_TOKEN", "")
if len(HTTP_TOKEN) < 32:
    raise RuntimeError("HTTP_TOKEN must be at least 32 characters.")

MAX_UPLOAD_SIZE = 50 * 1024 * 1024
logger = logging.getLogger("uvicorn.error").getChild(__name__)


class UploadTooLarge(MultiPartException):
    pass


class LimitedMultipartParser(MultiPartParser):
    _upload_size = 0
    _complete = False

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        self._upload_size += end - start
        if self._upload_size > MAX_UPLOAD_SIZE:
            raise UploadTooLarge("Upload exceeds 50 MB.")
        super().on_part_data(data, start, end)

    def on_end(self) -> None:
        self._complete = True

    async def _checked_stream(
        self, stream: AsyncGenerator[bytes, None]
    ) -> AsyncGenerator[bytes, None]:
        async for chunk in stream:
            yield chunk
        if not self._complete:
            # Raise inside the parser so it closes the partially uploaded files.
            raise MultiPartException("Incomplete multipart data.")

    async def parse(self) -> FormData:
        self.stream = self._checked_stream(self.stream)
        return await super().parse()


def ovh_error_preview(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    message = response.text
    if isinstance(payload, dict) and "text" in payload:
        payload["text"] = "<redacted>"
        message = str(payload)
    for secret in (HTTP_TOKEN, whisper.OVH_API_KEY):
        if secret:
            message = message.replace(secret, "<redacted>")
    return message[:300]


async def transcribe_upload(request: Request) -> PlainTextResponse:
    authorization = request.headers.get("Authorization", "")
    if not hmac.compare_digest(
        authorization.encode("latin-1"), f"Bearer {HTTP_TOKEN}".encode("utf-8")
    ):
        return PlainTextResponse(
            "Unauthorized", status_code=401, headers={"WWW-Authenticate": "Bearer"}
        )

    media_type = request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if media_type != "multipart/form-data":
        return PlainTextResponse("Expected multipart form data.", status_code=400)

    try:
        form = await LimitedMultipartParser(request.headers, request.stream()).parse()
    except UploadTooLarge as error:
        return PlainTextResponse(error.message, status_code=413)
    except MultiPartException as error:
        return PlainTextResponse(error.message, status_code=400)

    transcripts = []
    try:
        uploads = [item for item in form.getlist("file") if isinstance(item, UploadFile)]
        if not uploads:
            return PlainTextResponse("No files supplied.", status_code=400)

        for upload in uploads:
            suffix = Path(upload.filename or "").suffix or ".ogg"
            with tempfile.NamedTemporaryFile(suffix=suffix, delete_on_close=False) as audio:
                path = Path(audio.name)
                await run_in_threadpool(copyfileobj, upload.file, audio)
                audio.close()
                try:
                    transcript = await whisper.transcribe(path)
                except httpx.HTTPStatusError as error:
                    logger.error(
                        "OVH API error: HTTP %s - %s",
                        error.response.status_code,
                        ovh_error_preview(error.response),
                    )
                    return PlainTextResponse("Transcription failed, see logs.", status_code=502)
                except Exception as error:
                    logger.error("OVH transcription error (%s).", type(error).__name__)
                    return PlainTextResponse("Transcription failed, see logs.", status_code=502)
            logger.info("Transcription successful (%d chars).", len(transcript))
            transcripts.append(transcript or "(no speech detected)")
    finally:
        await form.close()

    return PlainTextResponse("\n\n---\n\n".join(transcripts))


async def health(request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


app = Starlette(
    routes=[
        Route("/transcribe", transcribe_upload, methods=["POST"]),
        Route("/health", health, methods=["GET"]),
    ],
)
