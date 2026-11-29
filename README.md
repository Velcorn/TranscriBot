# TranscriBot

Transcribes voice notes you forward to your own Signal **Note to Self**, using the
OVHcloud Whisper API, and replies with the transcript as a quote.

`signal-cli` runs as a linked device of your own Signal account. It receives all your
messages; the bot ignores everything except audio attachments sent to Note to Self and
never logs message contents.

## Setup

1. `cp .env.example .env` and fill in `OVH_API_KEY` and `SIGNAL_NUMBER` (your own number, `+49…`).
2. Create the data dir as your user (else Docker makes it root-owned and signal-cli fails):
   `mkdir -m 700 signal-cli-config`, then start only signal-cli: `docker compose up -d signal-cli`
3. Fetch the link QR code (no ports are published, so use a throwaway curl container):
   ```
   docker run --rm --network home_network curlimages/curl -s \
     "http://signal-cli:8080/v1/qrcodelink?device_name=transcribot" > qr.png
   ```
   Open it and scan it quickly in Signal → Settings → Linked devices → +. Delete `qr.png` afterwards.
4. Start the bot: `docker compose up -d --build transcribot`

Keys live in `signal-cli-config/` (git- and docker-ignored). If the device stays offline for
weeks, Signal unlinks it; repeat step 3.

## Configuration

| Variable         | Required | Default                  |
| ---------------- | -------- | ------------------------ |
| `OVH_API_KEY`    | yes      |                          |
| `SIGNAL_NUMBER`  | yes      |                          |
| `SIGNAL_API_URL` | no       | `http://signal-cli:8080` |
| `WHISPER_MODEL`  | no       | `whisper-large-v3-turbo` |
| `LANGUAGE`       | no       | auto-detect              |
| `AUDIO_DELETE_AFTER` | no   | `300` (seconds)          |
| `TRANSCRIPT_DELETE_AFTER` | no | `1800` (seconds)     |
| `STATE_DIR`      | no       | `/app/data`              |

After transcription the bot deletes the audio from signal-cli's storage straight away.
It remote-deletes your voice note after `AUDIO_DELETE_AFTER` and its own placeholder/transcript
messages after `TRANSCRIPT_DELETE_AFTER`. Setting either to `0` disables that deletion. Pending deletes are kept in
`STATE_DIR/pending_deletes.json`, so a restart doesn't lose them. Deletes that become more than 24 hours overdue are dropped.

## Tests

`uv run pytest -q`
