"""Background AI pipeline: FIFO worker, in-flight guard, boot sweep."""

from __future__ import annotations

import logging
import queue
import threading
import weakref

from flask import Flask

import storage
from services import processing

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Pipeline bookkeeping (shared by the upload + retry routes)
# ---------------------------------------------------------------------------

# Post-finish statuses the manual retry endpoint accepts. This
# includes the intermediate pipeline states so sessions stranded by
# a server restart mid-pipeline (e.g. killed while 'transcribing')
# can be reset to 'ready' and re-run — the recovery path for that
# situation. Every transition to 'ready' here is legal per
# storage.ALLOWED_STATUS_TRANSITIONS.
_RETRYABLE_STATUSES = frozenset(
    {
        storage.STATUS_READY,
        storage.STATUS_TRANSCRIBING,
        storage.STATUS_TRANSCRIBED,
        storage.STATUS_CLASSIFYING,
        storage.STATUS_SUMMARISING,
        storage.STATUS_EXTRACTING,
        storage.STATUS_DONE,
        storage.STATUS_FAILED,
    }
)

# Statuses a server restart can strand mid-pipeline. The boot sweep
# resets these to 'ready' and requeues them. 'failed' is deliberately
# excluded — the failure may be a missing API key, which would loop
# forever; failed sessions are retried manually via the /transcribe
# endpoint. 'ready' sessions are swept too: a crash can strike in the
# gap between stitch and pipeline start, after a "Move to" reset, or
# while a recording waits for an API key.
_STRANDED_STATUSES = frozenset(
    {
        storage.STATUS_READY,
        storage.STATUS_TRANSCRIBING,
        storage.STATUS_TRANSCRIBED,
        storage.STATUS_CLASSIFYING,
        storage.STATUS_SUMMARISING,
        storage.STATUS_EXTRACTING,
    }
)


def _enqueue_pipeline(app: Flask, session_id: str) -> bool:
    """Queue a session for the background pipeline worker.

    The worker processes sessions strictly one at a time (FIFO), so
    three lectures recorded in a day are transcribed sequentially
    instead of hammering the transcription API in parallel.

    Returns ``False`` when a pipeline for this session is already
    queued or running (the in-flight guard), ``True`` otherwise.
    """
    with _PIPELINE_LOCK:
        if session_id in _PIPELINES_IN_FLIGHT:
            return False
        _PIPELINES_IN_FLIGHT.add(session_id)
    app.config["AFTERWORD_PIPELINE_QUEUE"].put(session_id)
    return True


def set_kind_by_hand(
    app: Flask,
    session_id: str,
    kind,
    *,
    confidence=None,
) -> storage.Session:
    """Set a session's kind by hand (``confidence`` defaults to 1.0).

    When a finished session with a transcript changes kind, its
    summary and extraction are dropped and the pipeline runs again
    with ``resume=True``: the transcript is reused and the kind is
    kept, so only the text steps run, now written for the new kind
    (a voice memo just loses them). Raises ``ValueError`` for a bad
    kind, like :meth:`storage.Storage.set_kind`.
    """
    store = app.config["AFTERWORD_STORAGE"]
    before = store.get_session(session_id)
    if confidence is None and kind is not None:
        confidence = 1.0
    sess = store.set_kind(session_id, kind, confidence=confidence, source="user")
    if before is not None and before.kind == "voice_memo" and kind != "voice_memo":
        # Moved away from Notes: the memo's note goes (it was the memo),
        # unless the user wrote in it; then it stays, as their own note.
        note = store.note_for_recording(session_id)
        if note is not None:
            if _note_was_edited(store, session_id, note):
                store.detach_note(note.id)
            else:
                store.delete_note(note.id)
    if (
        kind is not None
        and before is not None
        and before.kind != kind
        and before.status == storage.STATUS_DONE
        and store.get_artifact(session_id, "transcript") is not None
    ):
        store.delete_artifacts(session_id, "summary", "extraction")
        store.set_status(session_id, storage.STATUS_READY, status_detail=None)
        if app.config.get("AFTERWORD_PIPELINE_BACKGROUND", True):
            _enqueue_pipeline(app, session_id)
        else:
            providers = app.config["AFTERWORD_LLM_PROVIDERS"]
            processing.run_post_finish_pipeline(
                store,
                session_id,
                transcript_provider=providers.get("transcript"),
                classifier=providers.get("text"),
                llm_provider=providers.get("text"),
                resume=True,
            )
        sess = store.get_session(session_id)
    return sess


def _note_was_edited(store: storage.Storage, session_id: str, note) -> bool:
    """Does a memo's note say anything other than its transcript?"""
    from services.notes import memo_text

    transcript = store.get_artifact(session_id, "transcript") or {}
    return note.body_md.strip() != memo_text(transcript.get("content") or "").strip()


def _kind_was_guessed(sess: storage.Session) -> bool:
    """Set by the AI (or, on rows from before the source was kept, by
    anything less sure than a person or the calendar)."""
    if sess.kind is None:
        return False
    if sess.kind_source is not None:
        return sess.kind_source == "ai"
    return (sess.kind_confidence or 0.0) < 1.0


def reprocess(app: Flask, session_id: str, *, from_scratch: bool = False) -> dict | None:
    """Run the AI pipeline for a recording again.

    By default it resumes: what is stored (the transcript, a summary)
    is kept, so a failure after an hour-long transcription does not
    pay for it twice. ``from_scratch`` drops the transcript, summary
    and suggestions, and a kind the AI guessed, first.

    In production the run is queued on the worker and this returns
    ``{"queued": True}`` at once (the page polls); with
    ``AFTERWORD_PIPELINE_BACKGROUND`` off it runs here and returns the
    pipeline's result. Returns ``None`` when a run for the session is
    already queued or running. Raises ``ValueError`` for a status that
    cannot go back to ``ready``.
    """
    store = app.config["AFTERWORD_STORAGE"]
    with _PIPELINE_LOCK:
        if session_id in _PIPELINES_IN_FLIGHT:
            return None
        _PIPELINES_IN_FLIGHT.add(session_id)
    queued = False
    try:
        sess = store.get_session(session_id)
        if sess is None:
            raise KeyError(session_id)
        if sess.retry_at is not None:  # this run replaces the planned one
            store.set_retry(session_id, count=sess.retry_count, at=None)
        if sess.status != storage.STATUS_READY:
            store.set_status(session_id, storage.STATUS_READY, status_detail=None)
        else:
            store.update_status(session_id, storage.STATUS_READY, status_detail=None)
        if from_scratch:
            store.delete_artifacts(session_id, "transcript", "summary", "extraction")
            if _kind_was_guessed(sess):
                store.set_kind(session_id, None)
        if app.config.get("AFTERWORD_PIPELINE_BACKGROUND", True):
            app.config["AFTERWORD_PIPELINE_QUEUE"].put(session_id)
            queued = True  # the worker releases the in-flight guard
            return {"queued": True}
        providers = app.config["AFTERWORD_LLM_PROVIDERS"]
        return processing.run_post_finish_pipeline(
            store,
            session_id,
            transcript_provider=providers.get("transcript"),
            classifier=providers.get("text"),
            llm_provider=providers.get("text"),
            resume=True,
        ) or {"ok": False, "reason": "not_ready"}
    finally:
        if not queued:
            with _PIPELINE_LOCK:
                _PIPELINES_IN_FLIGHT.discard(session_id)


def run_due_retries(app: Flask) -> list[str]:
    """Queue the failed recordings whose automatic retry is due
    (``processing.AUTO_RETRY_DELAYS``); returns their ids."""
    store = app.config["AFTERWORD_STORAGE"]
    started = []
    for session_id in store.due_retries(storage.now_iso()):
        try:
            if reprocess(app, session_id) is not None:
                started.append(session_id)
        except (KeyError, ValueError):
            log.warning("automatic retry of %s could not start", session_id)
    if started:
        log.info("automatic retry of %d failed recording(s)", len(started))
    return started


def _start_retry_ticker(app: Flask) -> threading.Thread:
    """Check for due automatic retries every minute (daemon)."""

    stop = stop_event(app)

    def _tick() -> None:
        while not stop.wait(60):
            try:
                run_due_retries(app)
            except Exception:  # pragma: no cover
                log.exception("automatic retries failed")

    t = threading.Thread(target=_tick, name="afterword-retry-ticker", daemon=True)
    t.start()
    return t


#: Apps whose background threads run (so tests can stop them all).
_RUNNING = weakref.WeakSet()


def stop_event(app: Flask) -> threading.Event:
    """Set when the app's background threads are to stop (tests stop
    them after each test; the server runs until the process ends)."""
    _RUNNING.add(app)
    return app.config.setdefault("AFTERWORD_STOP", threading.Event())


def stop_all_background() -> None:
    """Stop the background threads of every app (tests)."""
    for app in list(_RUNNING):
        stop_background(app)
    _RUNNING.clear()


def stop_background(app: Flask) -> None:
    """Stop the worker, the retry ticker and the other loops of ``app``."""
    stop_event(app).set()
    q = app.config.get("AFTERWORD_PIPELINE_QUEUE")
    if q is not None:
        q.put(None)


def measure_missing_durations(app: Flask, *, pause_s: float = 1.0) -> int:
    """Measure the length of recordings made before it was stored (one
    at a time, gently: a decode each). Returns how many were measured."""
    store = app.config["AFTERWORD_STORAGE"]
    done = 0
    for sess in store.list_sessions():
        if sess.duration_s is None and sess.full_audio_size > 0:
            if processing.recording_seconds(store, sess.id) is not None:
                done += 1
            if stop_event(app).wait(pause_s):
                break
    if done:
        log.info("measured the length of %d older recording(s)", done)
    return done


def _start_duration_backfill(app: Flask) -> threading.Thread | None:
    """Run :func:`measure_missing_durations` once, in the background,
    after start. Off with ``app.config["AFTERWORD_BACKFILL"] = False``."""

    def _run() -> None:
        if stop_event(app).wait(90):
            return
        if app.config.get("AFTERWORD_BACKFILL", True):
            try:
                measure_missing_durations(app)
            except Exception:  # pragma: no cover
                log.exception("measuring recording lengths failed")

    t = threading.Thread(target=_run, name="afterword-durations", daemon=True)
    t.start()
    return t


def _start_pipeline_worker(app: Flask) -> threading.Thread:
    """Start the FIFO pipeline worker for ``app`` (one per app, daemon).

    The worker resolves providers from ``app.config`` on every
    iteration (cheap), so tests can swap ``AFTERWORD_LLM_PROVIDERS`` and
    the next queued run picks up the stubs. Runs the pipeline with
    ``resume=True``: artifacts persisted before a crash are reused.
    """
    q = app.config["AFTERWORD_PIPELINE_QUEUE"] = queue.Queue()

    def _worker() -> None:
        while True:
            session_id = q.get()
            if session_id is None:  # stop_background()
                q.task_done()
                return
            try:
                store = app.config["AFTERWORD_STORAGE"]
                providers = app.config["AFTERWORD_LLM_PROVIDERS"]
                processing.run_post_finish_pipeline(
                    store,
                    session_id,
                    transcript_provider=providers.get("transcript"),
                    classifier=providers.get("text"),
                    llm_provider=providers.get("text"),
                    resume=True,
                )
            except Exception:  # pragma: no cover
                log.exception("pipeline failed for %s", session_id)
            finally:
                with _PIPELINE_LOCK:
                    _PIPELINES_IN_FLIGHT.discard(session_id)
                q.task_done()

    t = threading.Thread(
        target=_worker,
        name="afterword-pipeline-worker",
        daemon=True,
    )
    t.start()
    return t


def sweep_stranded_sessions(app: Flask) -> list[str]:
    """Reset and requeue sessions stranded by a server restart.

    A crash mid-pipeline leaves the session in an intermediate
    status with no thread driving it — and because stitching
    deleted the chunk files, the device can't help either. On boot
    (and callable from tests), every such session is reset to
    ``ready`` — a legal transition — and requeued on the FIFO
    worker with ``resume=True`` so already-persisted artifacts
    (transcript, summary) are not recomputed.

    Sessions in ``failed`` are not swept; they get their automatic
    retries (:func:`run_due_retries`) and the Retry button. Returns
    the requeued session ids.
    """
    store = app.config["AFTERWORD_STORAGE"]
    requeued: list[str] = []
    for sess in reversed(store.list_sessions()):
        # list_sessions is newest-first; reversed → oldest first so
        # the queue drains in recording order.
        if sess.status not in _STRANDED_STATUSES:
            continue
        # A ready one is requeued too, with or without a transcript:
        # it was stitched, re-sorted ("Move to") or waiting for a key
        # when the server stopped. The worker resumes, so a stored
        # transcript is not made again.
        try:
            if sess.status != storage.STATUS_READY:
                store.set_status(
                    sess.id,
                    storage.STATUS_READY,
                    status_detail=None,
                )
        except ValueError:
            continue  # unresolvable transition; leave for manual retry
        if _enqueue_pipeline(app, sess.id):
            requeued.append(sess.id)
    if requeued:
        log.info("boot sweep: requeued %d stranded session(s)", len(requeued))
    return requeued


# Sessions with a pipeline running in this process right now, so a
# background upload run and a manual retry cannot both drive the
# same session concurrently.
_PIPELINE_LOCK = threading.Lock()
_PIPELINES_IN_FLIGHT: set[str] = set()
