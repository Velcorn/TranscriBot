# TranscriBot

Transcribes voice notes you forward to your own Signal **Note to Self**, using Whisper
on your PC. The first reply quotes the original voice note if it is still available.

`signal-cli` runs as a linked device of your own Signal account. It receives all your
messages; the bot ignores everything except audio attachments sent to Note to Self and
never logs message contents.

## Setup

1. `cp .env.example .env` and set `SIGNAL_NUMBER` to your own number (`+49…`).
   Set `WHISPER_URL` to the full HTTP(S) transcription endpoint on your PC, including
   `/v1/audio/transcriptions`. The bot sends audio only to this endpoint, without authentication.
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
| `WHISPER_URL`    | yes      |                          |
| `SIGNAL_NUMBER`  | yes      |                          |
| `SIGNAL_API_URL` | no       | `http://signal-cli:8080` |
| `WHISPER_MODEL`  | no       | `whisper-large-v3`       |
| `LANGUAGE`       | no       | auto-detect              |
| `AUDIO_DELETE_AFTER` | no   | `300` (seconds)          |
| `TRANSCRIPT_DELETE_AFTER` | no | `1800` (seconds)     |
| `JOB_MAX_AGE`    | no       | `86400` (seconds)        |
| `STATE_DIR`      | no       | `/app/data`              |

## Waiting and cleanup

Keep `STATE_DIR` private and persistent. The bot saves jobs and partial transcripts in
`pending_jobs.json`, copies audio to `audio/` as soon as possible and removes each saved
attachment from signal-cli. After a restart it resumes at the first unfinished attachment
or unsent reply part.

If the PC is asleep or busy, the bot retries about once a minute. After five minutes of
waiting for Whisper it sends one waiting notice. Temporary download and delivery failures
also retry. If reading the response to a transcript send times out, the bot assumes
that part arrived and skips retrying it to avoid duplicates. Without a timestamp,
the bot cannot schedule that part for deletion.

Once `JOB_MAX_AGE` seconds have passed since receipt (default 24 hours, must be
positive), the bot gives up, tries to send a failure notice and discards any unsent text.
It removes local audio when the job succeeds, fails permanently or expires.

Signal allows remote deletion for about 24 hours. Once all audio is copied, the bot
schedules deletion of the original voice note for 23 hours after it was sent, even if
the PC is still offline. When processing finishes, it moves deletion earlier if
`AUDIO_DELETE_AFTER` seconds from then is sooner. Replies and notices are deleted after
`TRANSCRIPT_DELETE_AFTER` seconds. Set either delay to `0` to disable that remote deletion.
Pending deletes survive restarts in `pending_deletes.json`.

## Tests

`uv run --group dev pytest -q`
