# TranscriBot

A small private Telegram bot that transcribes voice messages and audio files using the
[OVHcloud AI Endpoints](https://endpoints.ai.cloud.ovh.net/) Whisper API
(`whisper-large-v3-turbo` by default, ≈ €0.046 per hour of audio).

## Features

- Transcribes Telegram voice notes (`.ogg`) and forwarded audio files (`.mp3`, `.m4a`, …).
- Private: only the configured Telegram user ID gets a reply (every transcription costs money).
- Long transcripts are split across several messages (Telegram's 4096-char limit).
- Downloaded audio is deleted after processing.
- No local model: the image is tiny and runs fine on low-power hardware.

Note: Telegram's Bot API only lets bots download files up to 20 MB.

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy the token.
2. In the OVH control panel → Public Cloud → AI & Machine Learning → AI Endpoints → API keys,
   create a dedicated key for this bot.
3. Get your numeric Telegram user ID from [@userinfobot](https://t.me/userinfobot).
4. Configure:
   ```bash
   cp .env.example .env && chmod 600 .env
   # fill in BOT_TOKEN, OVH_API_KEY, ALLOWED_USER_ID
   ```

| Variable          | Required | Default                  |
|-------------------|----------|--------------------------|
| `BOT_TOKEN`       | yes      |                          |
| `OVH_API_KEY`     | yes      |                          |
| `ALLOWED_USER_ID` | yes      |                          |
| `WHISPER_MODEL`   | no       | `whisper-large-v3-turbo` |
| `LANGUAGE`        | no       | empty = auto-detect      |

By default the language is auto-detected per message (e.g. German and English both work).
Set `LANGUAGE=de` (or `en`, …) to force one language. If accuracy is poor, try `WHISPER_MODEL=whisper-large-v3`.

## Run

With Docker Compose (recommended):
```bash
docker compose up -d --build
docker logs -f transcribot   # expect "Bot is starting..."
```

Locally:
```bash
uv sync
set -a; . ./.env; set +a
uv run main.py
```

## Usage

Send `/start`, then send or forward any voice message or audio file. The bot replies with the transcript.

Any OpenAI-compatible `/audio/transcriptions` endpoint can be used by changing `OVH_URL` in
`whisper.py` and `WHISPER_MODEL`.

## HTTP endpoint

Set `HTTP_TOKEN` in the Compose environment file to a value of at least 32 characters
(`openssl rand -hex 32` generates one). The HTTP service listens on
`192.168.188.8:8790` and is reachable over the LAN or WireGuard.

```bash
curl -H "Authorization: Bearer ${HTTP_TOKEN}" \
  -F 'file=@recording.ogg' http://192.168.188.8:8790/transcribe
```

Repeat `-F 'file=@...'` to send multiple recordings in one request. The service
accepts up to 50 MB total per request and returns plain text in upload order.

In HTTP Shortcuts, create a shortcut with method POST and URL
`http://192.168.188.8:8790/transcribe`. In **Request Body / Parameters**, choose
**Parameters (form-data)** and add a **Single File** or **Multiple Files**
parameter named `file`. Choose the shared files when the shortcut runs from
the share sheet. To show the shortcut directly in the share sheet on Android
11 or later, enable **Direct Share** in **Trigger & Execution Settings**.
Set the `Authorization` header to `Bearer <HTTP_TOKEN>`. Under **Response
Handling**, choose to show the response in a dialog. To copy the transcript
to the clipboard instead, add `copyToClipboard(response.body)` to the
**Run on Success** script.
