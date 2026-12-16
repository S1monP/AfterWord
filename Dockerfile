# The AfterWord server only (server/). The recorder's firmware (hardware/)
# is not part of the image; .dockerignore keeps it out of the build context.

FROM python:3.14-slim-trixie AS build
COPY server/requirements.txt /tmp/requirements.txt
RUN python -m venv /venv \
    && /venv/bin/pip install --no-cache-dir --disable-pip-version-check -r /tmp/requirements.txt

FROM python:3.14-slim-trixie
RUN apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /venv /venv
WORKDIR /app
COPY server/*.py ./
COPY server/services services/
COPY server/web web/
COPY server/templates templates/
COPY server/static static/
# Compiled now: the container's filesystem is read-only.
RUN /venv/bin/python -m compileall -q /app && install -d -o 10001 -g 10001 /data

# TMPDIR: uploads are buffered in temporary files (up to the upload limit,
# twice over), so they go to the data volume, not to a tmpfs in RAM. The
# folder is emptied at every start.
ENV PATH="/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    AFTERWORD_HOST=0.0.0.0 \
    AFTERWORD_PORT=8080 \
    AFTERWORD_DATA_DIR=/data \
    TMPDIR=/data/inbox

USER 10001:10001
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('AFTERWORD_PORT', '8080'), timeout=4)"]
# SIGINT: waitress shuts down on it; as PID 1, Python would ignore SIGTERM.
STOPSIGNAL SIGINT
CMD ["python", "serve.py"]
