# Deploying with Docker

The image holds the server only, not the recorder's firmware. GitHub
Actions builds it (`.github/workflows/build.yml`) and, from `main`, pushes
`ghcr.io/s1monp/afterword:latest` and `:<commit sha>` (linux/amd64).

## First start on the server

1. Put `compose.yaml` in `/opt/stacks/afterword/`, and `.env.example`
   there as `.env`. Fill it in (next section).
2. Create the data folder, owned by the container's user (UID/GID 10001):

   ```sh
   cd /opt/stacks/afterword
   sudo install -d -o 10001 -g 10001 -m 750 data
   chmod 600 .env
   ```

3. GHCR packages start private. Either make the package public (GitHub →
   your profile → Packages → afterword → Package settings → Change
   visibility), or run `docker login ghcr.io` on the server, as the user
   that runs the nightly pull, with a token that has `read:packages`.
4. The `web` network and Caddy must exist. Then:

   ```sh
   docker compose up -d
   docker compose ps        # "healthy" after a few seconds
   ```

Caddy:

```
notes.example.com {
    reverse_proxy afterword:8080
}
```

## Settings (`.env`)

`.env.example` lists them all. You must set:

| Variable | What |
|---|---|
| `AFTERWORD_WEB_PASSWORD` | Login password |
| `AFTERWORD_DEVICE_TOKEN` | Random string (`openssl rand -hex 32`); required even with no recorder |
| `AFTERWORD_ALLOWED_HOSTS` | The site's name; other names get HTTP 400 |

And for transcription: `AFTERWORD_TRANSCRIPTION_API_KEY` and
`AFTERWORD_TEXT_API_KEY`.

### Setting or changing the web password

Edit `.env` in the stack folder (in single quotes, so `$` and `#` are
taken literally):

```
AFTERWORD_WEB_PASSWORD='a long password of your own'
```

then recreate the container (`restart` does not reread `.env`):

```sh
docker compose up -d
```

A new password logs out every browser. Five wrong tries from one address
block logins from it for 15 minutes.

## Port, health, volume

- Port **8080**, plain HTTP, on the `web` network only.
- Health: `GET /healthz` → `{"status": "ok"}`, no login.
- One volume: `./data` → `/data`, owned by 10001. Database
  (`db/metadata.db`, SQLite in WAL mode), login key (`db/secret_key`),
  audio (`sessions/`; transcripts are in the database), daily copies
  (`backups/`), and temporary upload files (`inbox/`, emptied at start).
- `/tmp` is a 64 MB tmpfs; the rest of the filesystem is read-only.

## Backup

Schedule this before restic runs at 00:30; it writes a consistent copy of
the database to `data/backups/restic.db`:

```sh
docker exec afterword python -c "import os, sqlite3; os.makedirs('/data/backups', exist_ok=True); s = sqlite3.connect('/data/db/metadata.db'); d = sqlite3.connect('/data/backups/restic.db'); s.backup(d); d.close()"
```

The app also keeps 7 daily copies of its own there. `data/inbox` can be
excluded from restic.

To restore: `docker compose stop`, copy the wanted copy over
`data/db/metadata.db`, delete `metadata.db-wal` and `metadata.db-shm`,
`sudo chown -R 10001:10001 data`, `docker compose up -d`.

## Limits and resources

| | |
|---|---|
| Largest upload | 500 MB (`AFTERWORD_MAX_UPLOAD_BYTES`), plus 1 MB for the form |
| Idle connection timeout | 120 s without traffic (waitress) |
| Converting an upload (ffmpeg) | up to 10 minutes; the request waits for it |
| Request threads / connections | 8 / 100 |
| Memory limit | 512 MB |

Transcription and summaries run on OpenRouter, not on the server: there
are no models to store and no GPU is needed. The memory is for Python
(about 100 MB) and ffmpeg. An upload needs up to about three times its
size in free disk space while it is taken in. Caddy sets no body size
limit or response timeout by default; keep it that way for this site.

## Content-Security-Policy

The app sends its own. If Caddy adds one too, both apply, so Caddy's must
allow at least:

```
default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:
```

No inline scripts, `blob:`, workers, WebSockets or third-party hosts.

## Moving an existing database here later

The server starts empty. To bring over the data of an install without
Docker (by default `server/data`): stop that server and this container,
then copy its `db/` and `sessions/` folders into `./data`, replacing what
is there (keep a copy of both sides first), and run
`sudo chown -R 10001:10001 data`.

## The recorder

It is not connected to this deployment: it cannot join Tailscale, and no
port is published. Recordings are added with the Upload page.

## Updates

The nightly pull of `:latest` is enough. The weekly workflow rebuilds with
current base-image and Debian fixes. GitHub pauses scheduled workflows in
a repository with no activity for 60 days; re-enable it on the Actions tab.

## Running it locally with Docker

From the repository folder. This uses a separate Docker volume, not the
data of a local install:

```sh
docker build -t afterword .
docker run --rm -p 127.0.0.1:8080:8080 -e AFTERWORD_ALLOW_OPEN=1 -v afterword-local:/data afterword
```

Then open http://localhost:8080.
