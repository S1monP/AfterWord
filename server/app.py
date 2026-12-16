"""AfterWord server: Flask app factory and development entry point.

Receives recordings from the device (announce, chunk uploads, finish),
stitches the AAC chunks, runs the AI pipeline (transcribe, classify,
summarise, extract) in the background, and serves the web UI.

Development:  python app.py      (Flask's server)
Production:   python serve.py    (waitress; see serve.py)

Configuration is via env vars / .env (see :mod:`config`). Routes live in
the :mod:`web` package as blueprints.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from flask import Flask, jsonify

import auth
import backup
import config as config_mod
import logsetup
import security
import services
import services.courses
import services.events
import services.llm
import services.notes
import services.processing
import services.tasks
import storage
import web
from services import transcode

# Re-exported: tests and scripts import these from ``app``.
from web.common import _default_title_from_iso, _normalise_title, nav_context, register_filters  # noqa: F401
from web.pipeline import (  # noqa: F401
    _PIPELINE_LOCK,
    _PIPELINES_IN_FLIGHT,
    _enqueue_pipeline,
    _start_duration_backfill,
    _start_pipeline_worker,
    _start_retry_ticker,
    sweep_stranded_sessions,
)

# Named, not __name__: ``python app.py`` would log as "__main__".
log = logging.getLogger("app")


def create_app(config: config_mod.Config | None = None) -> Flask:
    """Build and configure a Flask app. ``config`` is injectable for tests."""
    cfg = config or config_mod.load()
    app = Flask(__name__, template_folder="templates", static_folder="static")
    app.config["AFTERWORD_CONFIG"] = cfg
    app.config["AFTERWORD_STORAGE"] = storage.Storage(cfg)
    app.config["AFTERWORD_STORAGE"].initialise()
    # NotesService is constructed once per app and cached. It holds a
    # reference to the storage layer, which itself is per-app.
    app.config["AFTERWORD_NOTES_SERVICE"] = services.notes.NotesService(
        app.config["AFTERWORD_STORAGE"]
    )
    # Voice memos keep their text in a note (Notes page); give any
    # finished memo without one its note.
    try:
        services.notes.sync_memo_notes(app.config["AFTERWORD_STORAGE"])
    except Exception:  # pragma: no cover  (a page still loads)
        log.exception("could not give finished voice memos their notes")
    app.config["AFTERWORD_TASKS_SERVICE"] = services.tasks.TasksService(
        app.config["AFTERWORD_STORAGE"]
    )
    app.config["AFTERWORD_EVENTS_SERVICE"] = services.events.EventsService(
        app.config["AFTERWORD_STORAGE"]
    )
    # Calendar subscriptions (synced hourly by start_scheduler below).
    from services import calendar_feeds

    app.config["AFTERWORD_SUBSCRIPTIONS_SERVICE"] = calendar_feeds.SubscriptionsService(
        app.config["AFTERWORD_STORAGE"]
    )
    app.config["AFTERWORD_COURSES_SERVICE"] = services.courses.CoursesService(
        app.config["AFTERWORD_STORAGE"]
    )
    # LLM providers. The factory reads ``AFTERWORD_TRANSCRIPTION_API_KEY``
    # / ``AFTERWORD_TEXT_API_KEY`` from the process env (a `.env` file in
    # the server directory is loaded by ``config.load()``, which also
    # accepts the old ``LR_*`` names). Absent keys yield no-op
    # providers so the server can boot and the API surface still
    # works (it just returns no-op stub data).
    app.config["AFTERWORD_LLM_PROVIDERS"] = services.llm.default_providers(
        transcription_key=cfg.transcription_api_key,
        text_key=cfg.text_api_key,
    )
    # Boot diagnostic: say loudly whether the API keys from .env /
    # env vars were actually picked up, so "the AI didn't work" is
    # diagnosable from the log alone. Logs provider names only —
    # never key material.
    _t = app.config["AFTERWORD_LLM_PROVIDERS"]["transcript"]
    _x = app.config["AFTERWORD_LLM_PROVIDERS"]["text"]
    log.info("LLM providers: transcript=%s, text=%s", _t.name, _x.name)
    if _t.name == "noop":
        log.warning(
            "AFTERWORD_TRANSCRIPTION_API_KEY is not set; recordings will not be transcribed"
        )
    if _x.name == "noop":
        log.warning("AFTERWORD_TEXT_API_KEY is not set; recordings will not be summarised")
    security.init_app(app)
    auth.init_app(app)
    # Refuse oversized bodies before reading them (the upload handlers
    # used to buffer the whole body, then check). The margin covers
    # multipart overhead on top of the file itself.
    app.config["MAX_CONTENT_LENGTH"] = cfg.max_upload_bytes + 1024 * 1024

    @app.errorhandler(413)
    def _too_large(_exc: Exception) -> Any:
        return jsonify(
            {
                "error": "file_too_large",
                "detail": f"request is over {app.config['MAX_CONTENT_LENGTH']} bytes",
            }
        ), 413

    if not transcode.ffmpeg_available(cfg.ffmpeg_path):
        log.warning(
            "ffmpeg not found at %r; non-AAC uploads (iPhone M4A, etc.) "
            "will be rejected. Install ffmpeg or set AFTERWORD_FFMPEG_PATH.",
            cfg.ffmpeg_path,
        )
    else:
        v = transcode.ffmpeg_version(cfg.ffmpeg_path)
        log.info("ffmpeg: %s", v)

    # Background pipeline worker + boot sweep. Always started: in
    # tests the queue stays empty (sync mode runs pipelines inline
    # inside the request), and the sweep is a no-op on a fresh data
    # directory. In production this is what survives a restart: any
    # session stranded mid-pipeline is requeued automatically.
    # The flag is env-wired here so operators can run fully
    # synchronous pipelines with AFTERWORD_PIPELINE_BACKGROUND=0; tests
    # override app.config directly, which still wins.
    app.config.setdefault(
        "AFTERWORD_PIPELINE_BACKGROUND",
        os.environ.get("AFTERWORD_PIPELINE_BACKGROUND", "").strip().lower()
        not in ("0", "false", "no", "off"),
    )
    _start_pipeline_worker(app)
    _start_retry_ticker(app)
    _start_duration_backfill(app)
    backup.start(app)
    calendar_feeds.start_scheduler(app)
    try:
        # Recordings once "processed" without a key wait again, so the
        # sweep below picks them up when the key is set.
        reset = services.processing.reset_placeholder_sessions(app.config["AFTERWORD_STORAGE"])
        if reset:
            log.info("%d recording(s) processed without an API key are waiting again", len(reset))
        sweep_stranded_sessions(app)
    except Exception:  # pragma: no cover
        log.exception("boot sweep failed")

    @app.context_processor
    def _inject_globals():
        # Helpers for task date rendering. Available in every template.
        from services.tasks import is_due_today as _is_due_today
        from services.tasks import is_overdue as _is_overdue
        from web.api_settings import ui_settings

        try:
            nav = nav_context()
        except Exception:  # pragma: no cover  (a page still renders)
            nav = None
        return {
            "ui_settings": ui_settings(),
            "nav": nav,
            "now_iso": storage.now_iso(),
            "is_overdue": _is_overdue,
            "is_due_today": _is_due_today,
        }

    @app.get("/healthz")
    def healthz() -> Any:
        """For health checks: the server answers and the database reads."""
        app.config["AFTERWORD_STORAGE"].get_settings()
        return jsonify({"status": "ok"})

    register_filters(app)
    for bp in web.BLUEPRINTS:
        app.register_blueprint(bp)
    return app


def main() -> None:
    cfg = config_mod.load()
    logsetup.setup()
    problem = config_mod.startup_problem(cfg)
    if problem:
        log.error("not starting: %s", problem)
        raise SystemExit(2)
    app = create_app(cfg)
    log.info("development server on http://%s:%s", cfg.host, cfg.port)
    app.run(host=cfg.host, port=cfg.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
