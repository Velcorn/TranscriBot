import os
from pathlib import Path

import httpx

OVH_API_KEY = os.environ["OVH_API_KEY"]
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "whisper-large-v3-turbo")
# Empty = let Whisper auto-detect the language per message (handles German and English).
LANGUAGE = os.environ.get("LANGUAGE", "").strip()
OVH_URL = "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1/audio/transcriptions"


async def transcribe(path: Path) -> str:
    """Sends the audio file to the OVHcloud Whisper endpoint and returns the text."""
    data = {"model": WHISPER_MODEL}
    if LANGUAGE:
        data["language"] = LANGUAGE
    async with httpx.AsyncClient(timeout=300) as client:
        with path.open("rb") as f:
            r = await client.post(
                OVH_URL,
                headers={"Authorization": f"Bearer {OVH_API_KEY}"},
                data=data,
                files={"file": (path.name, f)},
            )
    r.raise_for_status()
    return r.json()["text"].strip()
