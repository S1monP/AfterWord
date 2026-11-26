# AfterWord server

The Flask server behind the [AfterWord recorder](../hardware).
The device uploads each recording in AAC chunks; the server stitches them,
then transcribes, classifies, summarises and extracts tasks in the
background, and serves a web UI for lectures, meetings, notes (with voice
memos), other recordings, tasks and deadlines, and a calendar, with
one search box across all of it.

- **Storage:** SQLite plus one folder per recording under `data/`. Audio is
  AAC-LC, 22050 Hz mono, 64 kbps (ADTS), the same format the device records.
- **AI:** OpenRouter for both models. Transcription:
  `microsoft/mai-transcribe-2` (with speaker labels). Text: `minimax/minimax-m3`.
  Both can be changed in `.env`, and the text model can be called on any
  OpenAI-compatible API instead (`AFTERWORD_TEXT_BASE_URL`), e.g. with a MiniMax
  subscription.
- **Times:** stored in UTC, shown in local time (`AFTERWORD_TIMEZONE`, default
  Europe/London).

## Setup

Needs Python 3.11 or newer and ffmpeg.

```powershell
cd server
setup.cmd                     # Windows: venv, pip install, ffmpeg via winget
```

`setup.sh` does the same on Linux/macOS. By hand:

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
winget install Gyan.FFmpeg    # or: apt install ffmpeg / brew install ffmpeg
```

Copy `.env.example` to `.env` and add your OpenRouter key
(`AFTERWORD_TRANSCRIPTION_API_KEY` and `AFTERWORD_TEXT_API_KEY`, which can be the same
key). Without keys, recordings are still stored and playable, just not
transcribed.

## Run

```powershell
.venv\Scripts\python.exe app.py      # development (Flask's server)
.venv\Scripts\python.exe serve.py    # production (waitress)
```

Then open `http://localhost:8000`. By default the server only listens on
this machine. For the recorder (or a phone) to reach it, set
`AFTERWORD_HOST=0.0.0.0`, a password (`AFTERWORD_WEB_PASSWORD`) and a
device token (`AFTERWORD_DEVICE_TOKEN`, the same as `DEVICE_TOKEN` in the
firmware's `secrets.h`): the server refuses to listen on the network
without both, unless `AFTERWORD_ALLOW_OPEN=1` says the network is trusted.
`SERVER_URL` in the
firmware's `secrets.h` must point at this machine's LAN address
(`ipconfig`), and on Windows the network must be set to **Private** or the
firewall blocks port 8000.

### On a VPS

Run `serve.py` behind Caddy (HTTPS) with:

```ini
AFTERWORD_HOST=127.0.0.1
AFTERWORD_TRUSTED_PROXY=127.0.0.1
AFTERWORD_COOKIE_SECURE=1
AFTERWORD_WEB_PASSWORD=...        # login for the web UI
AFTERWORD_DEVICE_TOKEN=...        # = DEVICE_TOKEN in the firmware's secrets.h
AFTERWORD_ALLOWED_HOSTS=notes.example.com   # the name the server answers to
AFTERWORD_BACKUP_DIR=/srv/backups/afterword # outside data/: audio is copied too
```

Use one process: the AI pipeline worker runs inside it. In the firmware,
set `SERVER_URL` to the `https://` address and `ALLOW_PLAIN_HTTP 0`.

## Configuration

All settings are environment variables, read from `server/.env` too.
Relative paths are taken from the `server` folder.

| Variable | Default | Purpose |
|---|---|---|
| `AFTERWORD_DATA_DIR` | `./data` | Database and audio |
| `AFTERWORD_HOST` / `AFTERWORD_PORT` | `127.0.0.1` / `8000` | Bind address; anything but loopback needs a password and a device token |
| `AFTERWORD_ALLOWED_HOSTS` | this PC | Names the server answers to (comma separated; `.example.com` covers subdomains). Unset: IP addresses, `localhost`, this PC's name and the mDNS name |
| `AFTERWORD_MDNS_NAME` | off | `serve.py`: announce the server as `<name>.local` on the home network |
| `AFTERWORD_EXTRA_PORTS` | — | `serve.py`: also listen on these ports (e.g. `80`, so the address needs no port) |
| `AFTERWORD_TRANSCRIPTION_API_KEY` | — | OpenRouter key for transcription |
| `AFTERWORD_TEXT_API_KEY` | — | OpenRouter key for the text model |
| `AFTERWORD_TRANSCRIPTION_MODEL` | `microsoft/mai-transcribe-2` | Speaker labels need `verbose_json` support |
| `AFTERWORD_TEXT_MODEL` | `minimax/minimax-m3` | Classification, summaries, extraction |
| `AFTERWORD_SUMMARY_LANGUAGES` | `English, Russian` | Summaries keep these languages; others are written in the first |
| `AFTERWORD_TEXT_BASE_URL` | OpenRouter | Text model API, e.g. `https://api.minimax.io/v1` (then `AFTERWORD_TEXT_MODEL=MiniMax-M3`) |
| `AFTERWORD_TRANSCRIBE_SPEAKERS` | `1` | `0` = plain transcript without speaker lines |
| `AFTERWORD_TRANSCRIBE_CHUNK_SECONDS` | `1500` | Long recordings are sent in pieces this long |
| `AFTERWORD_TRANSCRIBE_PROVIDER_OPTIONS` | Azure diarization on | JSON passed as `provider.options` |
| `AFTERWORD_PIPELINE_BACKGROUND` | `1` | `0` = run the AI pipeline inside the request (debugging) |
| `AFTERWORD_FFMPEG_PATH` | `ffmpeg` | ffmpeg binary |
| `AFTERWORD_MAX_UPLOAD_BYTES` | 500 MB | Largest web upload; bigger requests get 413 |
| `AFTERWORD_TIMEZONE` | `Europe/London` | Zone for times without an offset, and for display |
| `AFTERWORD_DEVICE_TOKEN` | off | Device uploads need `Authorization: Bearer <token>`; required off loopback |
| `AFTERWORD_WEB_PASSWORD` | off | Login for the web UI and the non-device API |
| `AFTERWORD_SECRET` | generated | Login cookie key (else kept in `data/db/secret_key`) |
| `AFTERWORD_COOKIE_SECURE` | off | Login cookie over HTTPS only |
| `AFTERWORD_ALLOW_OPEN` | off | Listen on the network without a password (trusted networks only) |
| `AFTERWORD_TRUSTED_PROXY` | off | `serve.py`: trust X-Forwarded-* from this address |
| `AFTERWORD_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `AFTERWORD_LOG_FILE` | console | Log to this file instead (rotated at 5 MB, 3 old files kept) |
| `AFTERWORD_BACKUP_DIR` | `data/backups` | Daily copy of the database; outside `data/` the audio is mirrored there too |
| `AFTERWORD_BACKUP_KEEP` | `7` | Database copies kept; `0` turns backups off |

A time zone or number setting that cannot be read stops the server at
start with a message, instead of failing on every page.

Settings with the old `LR_` prefix (`LR_TEXT_API_KEY` and so on) are
still read; the `AFTERWORD_` name wins when both are set.

## Tests

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests       # all tests
.venv\Scripts\python.exe -m unittest tests.test_tasks        # one module
.venv\Scripts\python.exe scripts\run_tests.py                # same, output to test.log
.venv\Scripts\python.exe scripts\e2e_check.py [--live]       # device protocol end to end
.venv\Scripts\python.exe scripts\upload_smoke.py             # web upload end to end
```

Tests that need ffmpeg are skipped without it. None of them call the AI
APIs.

To try the web UI with made-up data, without touching real data:

```powershell
.venv\Scripts\python.exe scripts\demo_server.py              # http://127.0.0.1:8010
```

## Code checks and dependencies

```powershell
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt   # ruff, once
.venv\Scripts\ruff.exe check .                                     # lint
.venv\Scripts\ruff.exe format .                                    # format
```

Settings are in `pyproject.toml` (line length 100, Python 3.11+).

`requirements.in` lists what the server needs and why; `requirements.txt`
pins the exact versions, for every platform. To add or upgrade a package,
edit `requirements.in` (or pass `--upgrade-package NAME`), then:

```powershell
uv pip compile requirements.in --universal --python-version 3.11 -o requirements.txt
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m unittest discover -s tests
```

## Running it on the home network

`scripts\run_home.ps1` runs the production server as **http://afterword.local**
(port 80, plus 8000 for the recorder), logging to `data\server.log`. It
listens on the network, so `AFTERWORD_WEB_PASSWORD` must be set in `.env`.
`scripts\autostart.ps1` makes it start at Windows logon (`-Remove` undoes it).

## Layout

```
server/
├── app.py            create_app(): wiring; python app.py = dev server
├── serve.py          production entry point (waitress)
├── config.py         settings from env / .env
├── auth.py           device token, web login, session key
├── logsetup.py       log format, level, rotating log file
├── mdns.py           the afterword.local name on the home network
├── timeutil.py       UTC storage / local display rules
├── storage.py        SQLite + files: sessions, chunks, stitching, artifacts
├── search.py         search index and queries (see Search)
├── services/         processing (AI pipeline), llm (AI providers), transcode
│                     (ffmpeg), filing, notes, tasks, events (+ ICS),
│                     calendar_feeds (subscriptions), courses, palette,
│                     classification
├── web/              routes as blueprints
│   ├── pages.py          HTML pages; home.py, recordings.py, notes_page.py,
│   │                     calendar_page.py and todos_page.py build their data
│   ├── api_sessions.py   device protocol, sessions, audio, pipeline
│   ├── api_search.py     the search box
│   ├── api_notes.py, api_tasks.py, api_events.py, api_courses.py,
│   │   api_settings.py, api_subscriptions.py
│   ├── export.py         Markdown export
│   ├── common.py         accessors, template filters, helpers
│   └── pipeline.py       background worker and boot sweep
├── templates/, static/   Jinja pages, CSS and JavaScript (no build step)
├── tests/
└── scripts/          end-to-end checks, demo server, home-network start
```

## Device protocol

All under `/api/v1/`. With `AFTERWORD_DEVICE_TOKEN` set, every call needs
`Authorization: Bearer <token>`.

1. **Announce**: `POST /sessions`

   ```json
   {"id": "1408_rec_2026-10-30T011105", "title": "rec_2026-10-30T011105",
    "expected_count": 4, "sample_rate": 22050, "channels": 1,
    "bits_per_sample": 16, "started_at": "2026-10-30T01:11:05Z",
    "dropped_frames": 0}
   ```

   `201` on create, `200` if the id exists (the original row is kept).
   `expected_count` is 1 to 500. `started_at` is UTC with a `Z` from
   firmware 0.9; without an offset it is read as local time. The reply's
   `"chunks": {"1": 2400123, ...}` lists the chunks already received (and
   their sizes) while the audio is not stitched, so an interrupted upload
   sends only the rest. `dropped_frames` is audio the recorder lost.
2. **Chunks**: `PUT /sessions/<id>/chunks/<k>` for k = 1..N, body = raw
   ADTS bytes, at most 16 MB. Re-sending a chunk is safe (written to a
   temp file, then renamed). `200` stored, `404` unknown session, `409`
   session no longer receiving, `413` too large. Once the audio is
   stitched, the same chunk again is a `200` (a lost finish reply), and a
   different one is `409 {"error": "already_stored"}`: another recording
   reused the id, and the device renames its folder and uploads it as a
   new one.
3. **Finish**: `POST /sessions/<id>/finish`
   - `200` with `reason: "stitched"` (or `"already_ready"` when repeated):
     the audio is stored, so the device may delete its copy. The AI
     pipeline runs afterwards in the background.
   - `409` with `{"error": "missing_chunks", "missing": [3, 7]}`: send those
     chunks again, then finish again.

The firmware deletes a session from the SD card only after a `200` finish.

## AI pipeline

After finish, a single background worker processes sessions one at a time:
transcribe → classify (lecture, meeting, voice memo, command, other) →
summarise → extract items → file them, and matches the recording to a
calendar event by start time.

- Each piece is sent to the transcription API as 16 kHz mono MP3: the
  Azure-hosted model rejects AAC.
- **Names:** the summary includes a short title in the recording's
  language; a recording matched to a calendar event is "<course or
  event>: <topic>". Pages show the date, time and length under the name.
  A name given by hand (Rename) is never replaced.
- **Filing** (`services/filing.py`): deadlines, to-dos and dated events
  found in lectures and meetings are only *suggested*: the recording's
  page lists them under the summary and each one is added (to
  Deadlines, To-dos or the Calendar, linked to the moment in the
  recording) or dismissed by hand, one by one
  (`POST /api/v1/sessions/<id>/proposals/<n>`, `{"action": "add"|"dismiss"}`).
  Dates before the recording are not offered; adding a duplicate of an
  open item adds nothing; re-processing offers the suggestions again.
  Voice memos and "other" recordings (including videos playing) suggest
  nothing.
- **Command** recordings ("remind me to call the dentist tomorrow") only
  file their request, without a link, and are then deleted, but only
  when they are at most 2 minutes long and the label's confidence is at
  least 0.8. Anything else (a lecture the model mislabelled, say), and
  one that filed nothing (probably misheard), moves to Other instead.
- Items once added are the user's: re-processing or moving a recording
  never removes them.
- Summaries are sized to the transcript (a few sentences for a short memo,
  headed sections for an hour-long lecture) and structured by kind. They
  are written in the recording's language if it is in
  `AFTERWORD_SUMMARY_LANGUAGES`, otherwise in the first of those.
- Voice memos keep only their transcript (no summary or extraction) and
  become notes: a note with the recording attached, whose text starts as
  the transcript and can be edited (the exact words stay under "What was
  said"). Deleting the note deletes the recording; moving the recording
  to another page removes the note, unless it was written in: then it
  stays as an ordinary note (`services/notes.py`).
- A recording with no speech ends done ("no speech detected"), without a
  kind; it is listed on the Other page.
- Changing a finished recording's kind by hand ("Move to" in its
  actions menu) rewrites its summary for the new kind, reusing the
  transcript.
- After a server restart, sessions stranded mid-pipeline (or left
  ready) are requeued; finished steps are not repeated.
- Without API keys a recording waits ("Waiting for an API key"): no
  placeholder transcript, no kind. It is processed at the first start
  with the keys set.
- AI calls retry rate limits, overloads and network errors (after 2, 8
  and 30 s). A recording that still fails is retried by itself after 10
  minutes and again after an hour; the navigation shows how many failed
  per page. **Retry** (`POST /api/v1/sessions/<id>/transcribe`) queues it
  again at once and keeps what is stored (the transcript is not paid for
  twice); **Process again from scratch** in the actions menu
  (`{"from_scratch": true}`) makes everything again, and guesses the kind
  again unless it was set by hand or by the calendar.
- All-day calendar entries never claim a recording; of the events around
  a recording's start the shortest wins.

Every recording is read on one page: Lectures, Meetings, Notes (voice
memos) or Other (everything else). Links to a recording (search results,
"Said in" on to-dos) open it there (`web.common.recording_url`).

Transcript timestamps play the recording from there. Each recording's
actions menu also has **Export as Markdown** (name, summary, items,
transcript), **Download audio** and **Delete**
(`DELETE /api/v1/sessions/<id>`; the items it filed stay, unlinked).

## Search

One search box (on Home, and as a popup on every other page; `/` opens
it) searches recordings (names, summaries, transcripts), notes, to-dos
and deadlines, and calendar events. Matches drop down as you type,
grouped; Enter or a click opens one.

- **Word forms:** words are matched by their stems (snowballstemmer,
  Russian or English rules by alphabet), so "лекция" finds "лекции" and
  "meeting" finds "meetings". The word being typed matches by its
  beginning too. All words must be in one piece (a transcript line, a
  summary paragraph, a line of a note).
- **Recordings** show the first line that mentions the words and the
  times of the other mentions; each opens the recording there, with the
  matched words marked (`?hl=`) and the audio cued (`?t=` in ms).
  "Command" recordings are not searched.
- **Index:** `search_rows` / `search_fts` in the database, kept up to
  date before every search: anything added, changed or deleted since
  the last search is re-indexed then (`search.sync`), so nothing else
  has to remember to update it.
- **API:** `GET /api/v1/search?q=...` returns the groups with links.

## Security

For a server others can reach (see the VPS settings above):

- **Where requests come from:** a request must name the server
  (`AFTERWORD_ALLOWED_HOSTS`), and a browser request that changes
  something must come from one of its own pages (Origin or Referer);
  the recorder and scripts send neither.
- **Login:** 5 wrong passwords from one address in 15 minutes (50 from
  all) and logins wait until the window passes. **Log out everywhere**
  in the menu ends every login; so does changing the password or
  `AFTERWORD_SECRET`.
- **Headers:** a Content-Security-Policy allowing scripts from the
  server only (the pages have no inline scripts), no framing, no
  content sniffing, no referrer to other sites, and HSTS behind HTTPS.
- **Calendar links** are fetched only from public internet addresses
  (also after redirects); **ffmpeg** reads uploads as local files only.

## Data

```
data/
├── db/metadata.db        SQLite (WAL)
├── db/secret_key         login cookie key, when AFTERWORD_SECRET is unset
└── sessions/<id>/
    ├── full.aac          stitched audio
    ├── meta.json         copy of the database row, for debugging
    └── chunks/           only until stitched
```

Deleting `data/` resets the server. Once a day a copy of the database
goes to `data/backups/` (see `AFTERWORD_BACKUP_DIR`), the newest 7 kept;
to restore, stop the server and copy one over `db/metadata.db`.

## Troubleshooting

- **The device cannot connect:** check `SERVER_URL`, the Windows network
  profile (Private), and that the server listens on `0.0.0.0`.
- **`not starting: AFTERWORD_HOST=0.0.0.0 ...` in the log:** the server
  is set to be reachable from other devices but has no password or no
  device token; set `AFTERWORD_WEB_PASSWORD` and `AFTERWORD_DEVICE_TOKEN`
  (or `AFTERWORD_ALLOW_OPEN=1` on a network you trust).
- **`unknown_host` (400):** the server was reached by a name it does not
  know; add it to `AFTERWORD_ALLOWED_HOSTS`.
- **`cross_origin` (403):** a page on another site (or another port)
  tried to change something here; requests must come from the server's
  own pages.
- **`Provider returned 400` on transcription:** the model rejected the
  audio or an option. MP3 is accepted by the default model; check
  `AFTERWORD_TRANSCRIBE_PROVIDER_OPTIONS` when changing models.
- **`404 ... unavailable for free`:** the text model's free tier was
  withdrawn; set `AFTERWORD_TEXT_MODEL`.
- **Port 8000 in use:** set `AFTERWORD_PORT`.
