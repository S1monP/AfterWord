#!/usr/bin/env bash
# Starts the built image with the repo's compose.yaml, as on the server,
# and checks it from a second container on the `web` network, sending the
# headers Caddy sends. Usage: run.sh IMAGE
set -euo pipefail
image="$1"
repo="$PWD"
stack="$(mktemp -d)"
password="smoke-$(openssl rand -hex 8)"
token="$(openssl rand -hex 32)"

cp compose.yaml "$stack/"
sed -e "s/^AFTERWORD_WEB_PASSWORD=.*/AFTERWORD_WEB_PASSWORD='$password'/" \
    -e "s/^AFTERWORD_DEVICE_TOKEN=.*/AFTERWORD_DEVICE_TOKEN=$token/" \
    .env.example > "$stack/.env"
sudo install -d -o 10001 -g 10001 "$stack/data"
docker network create web >/dev/null
cd "$stack"
trap 'docker compose logs --tail 100; docker compose down' EXIT
docker compose up -d --pull never

echo "== healthy"
for _ in $(seq 60); do
    state="$(docker inspect -f '{{.State.Health.Status}}' afterword)"
    [ "$state" = healthy ] && break
    sleep 2
done
[ "$state" = healthy ]

echo "== non-root, nothing published, no firmware, tests or local data inside"
[ "$(docker exec afterword id -u)" = 10001 ]
[ -z "$(docker port afterword)" ]
docker exec afterword sh -c 'ls -A /app'
[ -z "$(docker exec afterword find /app \( -name hardware -o -name firmware -o -name tests -o -name scripts \
    -o -name '*.c' -o -name '*.h' -o -name '.env*' -o -name '*.db' \) -print)" ]

echo "== the app through the proxy's headers"
docker run --rm -i --network web -e PASSWORD="$password" --entrypoint python "$image" - \
    < "$repo/.github/smoke/client.py"

echo "== the backup command from DEPLOY.md"
command="$(grep -m1 '^docker exec afterword python -c' "$repo/DEPLOY.md")"
eval "$command"
[ -s data/backups/restic.db ]
docker exec afterword python -c "import sqlite3; c = sqlite3.connect('/data/backups/restic.db'); \
assert c.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'; \
assert c.execute('SELECT count(*) FROM sessions').fetchone()[0] == 1"

echo "== memory and logs"
docker exec afterword sh -c 'echo "peak memory: $(($(cat /sys/fs/cgroup/memory.peak) / 1048576)) MiB"'
[ "$(docker inspect -f '{{.State.OOMKilled}}' afterword)" = false ]
[ "$(docker inspect -f '{{.RestartCount}}' afterword)" = 0 ]
if docker compose logs | grep -qF -e "$password" -e "$token"; then
    echo "a secret is in the logs" >&2
    exit 1
fi

echo "== stops cleanly"
before=$(date +%s)
docker compose stop
[ $(($(date +%s) - before)) -lt 8 ]
[ "$(docker inspect -f '{{.State.ExitCode}}' afterword)" = 0 ]
