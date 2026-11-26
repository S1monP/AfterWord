"""Recordings API: device upload protocol, session list/detail/audio,
pipeline retry, classification and web audio upload.
"""

from __future__ import annotations

import datetime as _dt
import logging
import shutil
from pathlib import Path
from typing import Any

from flask import Blueprint, abort, current_app, jsonify, request, send_file

import services
import services.classification
import storage
import timeutil
from services import processing, transcode
from web.common import (
    _default_title_from_iso,
    _normalise_title,
    current_app_classification_service,
    current_app_storage,
    current_app_text_provider,
    current_app_transcript_provider,
    json_object,
    recording_url,
)
from web.pipeline import (
    _PIPELINE_LOCK,
    _PIPELINES_IN_FLIGHT,
    _RETRYABLE_STATUSES,
    _enqueue_pipeline,
    reprocess,
    set_kind_by_hand,
)

log = logging.getLogger(__name__)

bp = Blueprint("sessions_api", __name__)


def _upload_started_at(given: str | None, path: Path, cfg) -> str:
    """When an uploaded recording was made: the date on the form (the
    page fills it from the file's own date), else the file's
    ``creation_time`` tag, else now. A date in the future is ignored."""
    now = timeutil.local_now()
    for candidate in (
        given,
        transcode.probe_creation_time(path, ffmpeg_path=cfg.ffmpeg_path),
    ):
        if not candidate or not str(candidate).strip():
            continue
        try:
            when = timeutil.parse(str(candidate))
        except ValueError:
            continue
        if when <= now + _dt.timedelta(minutes=5) and when.year >= 2000:
            return timeutil.fmt(when)
    return storage.now_iso()


# --- API: sessions (create / list / get) ----------------------------
@bp.post("/api/v1/sessions")
def api_create_session() -> Any:
    payload = json_object()
    session_id = payload.get("id") or storage.new_session_id()
    if not storage.is_valid_session_id(session_id):
        return jsonify(
            {
                "error": "invalid_session_id",
                "detail": "id must be 4-64 chars of [A-Za-z0-9_-]",
            }
        ), 400
    if "expected_count" not in payload:
        return jsonify(
            {
                "error": "invalid_payload",
                "detail": "expected_count is required",
            }
        ), 400
    try:
        expected_count = int(payload.get("expected_count"))
        sample_rate = int(payload.get("sample_rate", 22050))
        channels = int(payload.get("channels", 1))
        bits_per_sample = int(payload.get("bits_per_sample", 32))
    except (TypeError, ValueError):
        return jsonify({"error": "invalid_audio_format"}), 400
    # The device sends local wall-clock time without an offset.
    started_at = payload.get("started_at") or storage.now_iso()
    try:
        started_at = timeutil.to_utc_iso(str(started_at))
    except ValueError:
        return jsonify(
            {
                "error": "invalid_payload",
                "detail": "started_at must be ISO-8601",
            }
        ), 400
    dropped = payload.get("dropped_frames", 0)
    if isinstance(dropped, bool) or not isinstance(dropped, int) or dropped < 0:
        return jsonify(
            {"error": "invalid_payload", "detail": "dropped_frames must be a count"}
        ), 400
    title = payload.get("title")
    if title is not None and not isinstance(title, str):
        return jsonify({"error": "invalid_payload", "detail": "title must be a string"}), 400

    store = current_app_storage()
    try:
        sess, created = store.upsert_session(
            session_id,
            title=title,
            expected_count=expected_count,
            sample_rate=sample_rate,
            channels=channels,
            bits_per_sample=bits_per_sample,
            started_at=started_at,
        )
    except ValueError as exc:
        return jsonify({"error": "invalid_payload", "detail": str(exc)}), 400

    if dropped and dropped != sess.dropped_frames:
        store.set_dropped_frames(session_id, dropped)
        sess = store.get_session(session_id)
    # What the server has, so a device resuming an upload sends only
    # the rest (it skips a chunk whose size matches). Only while the
    # audio is not stitched: a stitched session is a finished upload, or
    # a different recording that reused the id, and must get every
    # chunk again to tell which (already_stored).
    have = {}
    if store.open_full_audio(session_id) is None:
        have = {str(k): v for k, v in store.received_chunk_sizes(session_id).items()}
    return jsonify(
        {
            "created": created,
            "chunks": have,
            "session": sess.to_api_dict(),
        }
    ), (201 if created else 200)


@bp.get("/api/v1/sessions")
def api_list_sessions() -> Any:
    sessions = current_app_storage().list_sessions()
    return jsonify({"sessions": [s.to_api_dict() for s in sessions]})


@bp.get("/api/v1/sessions/<session_id>")
def api_get_session(session_id: str) -> Any:
    sess = current_app_storage().get_session(session_id)
    if sess is None:
        return jsonify({"error": "not_found"}), 404
    return jsonify({"session": sess.to_api_dict()})


# --- API: chunk upload ----------------------------------------------
@bp.put("/api/v1/sessions/<session_id>/chunks/<int:chunk_index>")
def api_put_chunk(session_id: str, chunk_index: int) -> Any:
    store = current_app_storage()
    if store.get_session(session_id) is None:
        return jsonify({"error": "not_found"}), 404
    cap = storage.MAX_CHUNK_BYTES
    if request.content_length is not None and request.content_length > cap:
        return jsonify({"error": "chunk_too_large", "detail": f"max {cap} bytes"}), 413
    body = request.stream.read(cap + 1)
    if len(body) > cap:
        return jsonify({"error": "chunk_too_large", "detail": f"max {cap} bytes"}), 413
    if not body:
        return jsonify({"error": "empty_body"}), 400
    try:
        size = store.write_chunk(session_id, chunk_index, body)
    except storage.AlreadyStored as exc:
        # The device treats this as a name clash: it renames the
        # folder and uploads it as a new recording.
        return jsonify({"error": "already_stored", "detail": str(exc)}), 409
    except (ValueError, RuntimeError) as exc:
        return jsonify({"error": "rejected", "detail": str(exc)}), 409
    return jsonify(
        {
            "session_id": session_id,
            "chunk_index": chunk_index,
            "byte_size": size,
            "received_at": storage.now_iso(),
        }
    )


# --- API: finish ----------------------------------------------------
@bp.post("/api/v1/sessions/<session_id>/finish")
def api_finish_session(session_id: str) -> Any:
    """Validate + stitch chunks; return fast.

    The stitch is synchronous and quick (<1 s even for hours of
    AAC — it's a binary concat), so the device gets a definitive
    answer and can safely delete its SD files. The AI pipeline
    (transcribe → classify → summarise → extract) then runs on
    the FIFO background worker and can take many minutes.

    Idempotent across restarts: if the session has already been
    stitched (any post-finish status) and ``full.aac`` is on
    disk, a re-sent finish — after a timeout, a server restart,
    or a missed response — returns ``200 already_ready``
    immediately without re-stitching. (A stranded pipeline is
    recovered by the boot sweep, not by device retries.)
    """
    store = current_app_storage()
    sess = store.get_session(session_id)
    if sess is None:
        return jsonify({"error": "not_found"}), 404
    if sess.status in _RETRYABLE_STATUSES and store.open_full_audio(session_id) is not None:
        fresh = store.get_session(session_id)
        return jsonify(
            {
                "ok": True,
                "reason": "already_ready",
                "session": fresh.to_api_dict() if fresh else None,
            }
        )
    result = store.finish_session(session_id)
    if not result.ok:
        if result.reason == "missing_chunks":
            present = sorted(store.list_received_chunks(session_id))
            return jsonify(
                {
                    "error": "missing_chunks",
                    "missing": result.missing,
                    "present": present,
                }
            ), 409
        return jsonify(
            {
                "error": result.reason,
                "detail": sess.status_detail,
            }
        ), 500
    if current_app.config.get("AFTERWORD_PIPELINE_BACKGROUND", True):
        _enqueue_pipeline(current_app._get_current_object(), session_id)
    else:
        # Deterministic mode (used by tests): run inline so the
        # response reflects the final status.
        try:
            processing.run_post_finish_pipeline(
                store,
                session_id,
                transcript_provider=current_app_transcript_provider(),
                classifier=current_app_text_provider(),
                llm_provider=current_app_text_provider(),
            )
        except Exception:  # pragma: no cover
            log.exception("post-finish pipeline failed for %s", session_id)
    sess = store.get_session(session_id)
    return jsonify(
        {
            "ok": True,
            "reason": result.reason,
            "session": sess.to_api_dict() if sess else None,
        }
    )


# --- API: re-run transcription pipeline (manual retry) -------------
@bp.post("/api/v1/sessions/<session_id>/transcribe")
def api_transcribe_session(session_id: str) -> Any:
    """Process a recording again (the Retry button, and "Process again
    from scratch" in the actions menu).

    Body (optional): ``{"from_scratch": true}``. By default the run
    resumes from what is stored, so a stored transcript is not paid
    for twice; from scratch it is made again, and a kind the AI
    guessed is guessed again (one set by hand or by the calendar
    stays). See :func:`web.pipeline.reprocess`.

    * ``202 {"ok": true, "reason": "queued"}``: queued on the worker;
      the page polls the session's status.
    * ``200`` with the pipeline's result when pipelines run inline
      (``AFTERWORD_PIPELINE_BACKGROUND`` off, as in tests).
    * ``409`` while the audio is still arriving, or when a run for
      this recording is already queued or running.
    * ``404`` if the session is unknown.
    """
    store = current_app_storage()
    sess = store.get_session(session_id)
    if sess is None:
        return jsonify({"error": "not_found"}), 404
    if sess.status not in _RETRYABLE_STATUSES:
        return jsonify(
            {
                "ok": False,
                "reason": "not_ready",
                "status": sess.status,
                "detail": (
                    "session is still receiving/stitching audio; "
                    "retry is only possible after finish"
                ),
                "session": sess.to_api_dict(),
            }
        ), 409
    from_scratch = json_object().get("from_scratch") is True
    try:
        result = reprocess(current_app._get_current_object(), session_id, from_scratch=from_scratch)
    except ValueError as exc:
        return jsonify(
            {
                "ok": False,
                "reason": "illegal_transition",
                "detail": str(exc),
                "session": store.get_session(session_id).to_api_dict(),
            }
        ), 409
    sess = store.get_session(session_id)
    if result is None:
        return jsonify(
            {
                "ok": False,
                "reason": "pipeline_running",
                "detail": (
                    "an AI pipeline is already running for this "
                    "session; reload the page in a few seconds"
                ),
                "session": sess.to_api_dict() if sess else None,
            }
        ), 409
    if result.get("queued"):
        return jsonify(
            {"ok": True, "reason": "queued", "session": sess.to_api_dict() if sess else None}
        ), 202
    return jsonify(
        {
            "ok": bool(result.get("ok")),
            "reason": result.get("reason"),
            "detail": result.get("detail"),
            "session": sess.to_api_dict() if sess else None,
        }
    )


@bp.get("/api/v1/sessions/<session_id>/audio")
def api_get_audio(session_id: str) -> Any:
    store = current_app_storage()
    sess = store.get_session(session_id)
    if sess is None:
        abort(404)
    full = store.open_full_audio(session_id)
    if full is None:
        return jsonify(
            {
                "error": "not_ready",
                "detail": "session has no full.aac yet",
                "status": sess.status,
            }
        ), 409
    return send_file(
        str(full),
        mimetype="audio/aac",
        conditional=True,
        as_attachment=False,
        download_name=f"{sess.title or sess.id}.aac",
    )


@bp.delete("/api/v1/sessions/<session_id>")
def api_delete_session(session_id: str) -> Any:
    """Delete a recording (audio, transcript, summary). Items it filed
    into the to-do list, deadlines and calendar stay, unlinked.
    ``409`` while the AI pipeline is working on it."""
    with _PIPELINE_LOCK:
        if session_id in _PIPELINES_IN_FLIGHT:
            return jsonify(
                {
                    "error": "pipeline_running",
                    "detail": "the recording is being processed; try again in a minute",
                }
            ), 409
        deleted = current_app_storage().delete_session(session_id)
    if not deleted:
        return jsonify({"error": "not_found"}), 404
    return jsonify({"ok": True})


# --- API: confirm a suggested deadline / to-do / event ---------------
@bp.post("/api/v1/sessions/<session_id>/proposals/<int:index>")
def api_decide_proposal(session_id: str, index: int) -> Any:
    """Add or dismiss one item suggested from a recording.

    Body: ``{"action": "add" | "dismiss"}``. ``404`` when there is no
    such open suggestion (already decided, or the recording was
    re-processed)."""
    from services import filing

    action = json_object().get("action")
    if action not in ("add", "dismiss"):
        return jsonify({"error": "invalid_payload", "detail": "action: add or dismiss"}), 400
    try:
        result = filing.decide(current_app_storage(), session_id, index, action)
    except KeyError:
        return jsonify({"error": "not_found"}), 404
    except ValueError as exc:  # the item's date or text is not usable
        return jsonify({"error": "invalid_item", "detail": str(exc)}), 400
    return jsonify({"ok": True, "result": result})


# --- API: recording-kind classification (manual override) ----------
@bp.post("/api/v1/sessions/<session_id>/kind")
def api_set_kind(session_id: str) -> Any:
    """Manually set or clear a session's recording kind.

    Body: ``{"kind": "lecture" | "voice_memo" | "meeting" | "other" | null}``

    Returns the updated session. A finished session that changes
    kind gets its summary rewritten for the new kind (see
    :func:`web.pipeline.set_kind_by_hand`).
    """
    store = current_app_storage()
    if store.get_session(session_id) is None:
        return jsonify({"error": "not_found"}), 404
    payload = json_object()
    if "kind" not in payload:
        return jsonify(
            {
                "error": "invalid_payload",
                "detail": "field 'kind' is required (string or null)",
            }
        ), 400
    kind = payload["kind"]
    confidence = payload.get("confidence")
    if confidence is not None and (
        isinstance(confidence, bool) or not isinstance(confidence, (int, float))
    ):
        return jsonify(
            {"error": "invalid_payload", "detail": "confidence must be a number from 0 to 1"}
        ), 400
    if kind is not None and (
        not isinstance(kind, str) or kind not in storage.Storage.RECORDING_KINDS
    ):
        return jsonify(
            {
                "error": "invalid_kind",
                "detail": (
                    f"kind must be one of {sorted(storage.Storage.RECORDING_KINDS)} or null"
                ),
            }
        ), 400
    try:
        sess = set_kind_by_hand(
            current_app._get_current_object(),
            session_id,
            kind,
            confidence=confidence,
        )
    except ValueError as exc:
        return jsonify({"error": "invalid_payload", "detail": str(exc)}), 400
    return jsonify({"session": sess.to_api_dict()})


@bp.post("/api/v1/sessions/<session_id>/classify")
def api_classify_session(session_id: str) -> Any:
    """LLM classify a single session.

    Looks up the session's most recent ``transcript`` artifact
    and asks the configured text model (via OpenRouter when
    ``AFTERWORD_TEXT_API_KEY`` is set, no-op otherwise) for a
    kind + confidence. On success the kind is persisted on
    the session.

    Returns one of:

    * ``200`` ``{"kind": "lecture", "confidence": 0.9,
      "reason": "classified"}`` on success.
    * ``200`` ``{"kind": null, "confidence": null,
      "reason": "llm_not_implemented"}`` if the session has
      no transcript yet (so the LLM can't classify) or the
      provider is the no-op.
    * ``404`` if the session is unknown.
    """
    if current_app_storage().get_session(session_id) is None:
        return jsonify({"error": "not_found"}), 404
    outcome = current_app_classification_service().classify_session(
        session_id,
        classifier=current_app_text_provider(),
    )
    if outcome is None:
        return jsonify(
            {
                "kind": None,
                "confidence": None,
                "reason": services.classification.LLM_NOT_IMPLEMENTED,
            }
        )
    kind, confidence = outcome
    sess = current_app_storage().set_kind(
        session_id,
        kind,
        confidence=confidence,
        source="ai",
    )
    return jsonify(
        {
            "kind": sess.kind,
            "confidence": sess.kind_confidence,
            "reason": "classified",
        }
    )


@bp.post("/api/v1/sessions/<session_id>/title")
def api_set_title(session_id: str) -> Any:
    """Rename a recording. Body: ``{"title": "..."}``. A name given by
    hand is never replaced by the AI or the calendar."""
    store = current_app_storage()
    if store.get_session(session_id) is None:
        return jsonify({"error": "not_found"}), 404
    payload = json_object()
    try:
        sess = store.set_session_title(
            session_id,
            str(payload.get("title") or ""),
            source="user",
        )
    except ValueError as exc:
        return jsonify({"error": "invalid_payload", "detail": str(exc)}), 400
    return jsonify({"session": sess.to_api_dict()})


@bp.post("/api/v1/sessions/<session_id>/course")
def api_assign_course(session_id: str) -> Any:
    """Assign or unassign a course on a session.

    Body: ``{"course_id": "<id>" | null}``.
    """
    store = current_app_storage()
    if store.get_session(session_id) is None:
        return jsonify({"error": "not_found"}), 404
    payload = json_object()
    if "course_id" not in payload:
        return jsonify(
            {
                "error": "invalid_payload",
                "detail": "field 'course_id' is required (string or null)",
            }
        ), 400
    course_id = payload["course_id"]
    if course_id is not None and not isinstance(course_id, str):
        return jsonify(
            {"error": "invalid_payload", "detail": "course_id must be a string or null"}
        ), 400
    try:
        sess = store.set_session_course(session_id, course_id)
    except ValueError as exc:
        return jsonify(
            {
                "error": "invalid_payload",
                "detail": str(exc),
            }
        ), 400
    return jsonify({"session": sess.to_api_dict()})


# --- API: web audio upload ------------------------------------------
@bp.post("/api/v1/uploads/audio")
def api_upload_audio() -> Any:
    """Accept one audio file from the browser, transcode to canonical
    AAC if needed, create a one-chunk session, and run the AI
    pipeline (transcribe → classify → summarise → extract).

    Multipart form fields:
      - file: the audio bytes (any format the browser or ffmpeg can read)
      - title: optional string; defaults to rec_YYYY-MM-DDTHHMM
    """
    cfg = current_app.config["AFTERWORD_CONFIG"]
    store = current_app_storage()

    if "file" not in request.files:
        return jsonify(
            {
                "error": "missing_file",
                "detail": "multipart field 'file' is required",
            }
        ), 400

    upload = request.files["file"]
    # Title: empty/whitespace -> default; explicit bad -> 400.
    title_input = request.form.get("title")
    if title_input is not None and title_input.strip() != "":
        title_clean = _normalise_title(title_input)
        if title_clean is None:
            return jsonify(
                {
                    "error": "invalid_title",
                    "detail": (
                        "title must be 1..200 chars of printable text "
                        "(letters, digits, spaces, basic punctuation)"
                    ),
                }
            ), 400
        title = title_clean
    else:
        title = None  # substituted with default after we know mtime

    # Save the upload to the inbox, preserving the original extension
    # so ffmpeg can sniff it correctly.
    original = upload.filename or "upload"
    suffix = Path(original).suffix or ".bin"
    inbox_token = storage.new_session_id()
    inbox_path = cfg.inbox_dir / f"{inbox_token}{suffix}"
    try:
        # Streamed to disk: a long recording is never held in memory.
        upload.save(inbox_path)
        size = inbox_path.stat().st_size
    except OSError as exc:
        inbox_path.unlink(missing_ok=True)
        return jsonify({"error": "io_error", "detail": str(exc)}), 500
    if not size or size > cfg.max_upload_bytes:
        inbox_path.unlink(missing_ok=True)
        if not size:
            return jsonify({"error": "empty_file"}), 400
        return jsonify(
            {
                "error": "file_too_large",
                "detail": f"file is {size} bytes; max is {cfg.max_upload_bytes}",
            }
        ), 413

    started_at = _upload_started_at(request.form.get("started_at"), inbox_path, cfg)
    if title is None:
        title = _default_title_from_iso(started_at)

    work_dir: Path | None = None
    try:
        fmt = transcode.sniff_format(inbox_path)
        if transcode.is_canonical_aac(fmt):
            aac_path = inbox_path
        else:
            if not transcode.ffmpeg_available(cfg.ffmpeg_path):
                return jsonify(
                    {
                        "error": "ffmpeg_missing",
                        "detail": (
                            f"this file is {fmt.kind} and needs to be "
                            f"transcoded, but ffmpeg was not found at "
                            f"{cfg.ffmpeg_path!r}. Install ffmpeg or set "
                            "AFTERWORD_FFMPEG_PATH."
                        ),
                    }
                ), 503
            work_dir = cfg.inbox_dir / f"work-{inbox_token}"
            work_dir.mkdir(parents=True, exist_ok=True)
            aac_path = work_dir / "out.aac"
            transcode.transcode_to_aac(
                inbox_path,
                aac_path,
                ffmpeg_path=cfg.ffmpeg_path,
            )

        if transcode.sniff_format(aac_path).kind != "aac":
            return jsonify(
                {
                    "error": "transcode_failed",
                    "detail": "output is not valid AAC",
                }
            ), 500

        sess = store.ingest_single_audio(
            session_id=inbox_token,
            title=title,
            audio_bytes=aac_path,
            started_at=started_at,
        )
        if title_input is not None and title_input.strip():
            # A name typed on the upload page is kept, like a rename.
            sess = store.set_session_title(sess.id, title, source="user")
    except transcode.TranscodeError as exc:
        return jsonify(
            {
                "error": exc.reason,
                "detail": exc.detail,
            }
        ), 503
    except Exception as exc:
        return jsonify(
            {
                "error": "ingest_failed",
                "detail": str(exc),
            }
        ), 500
    finally:
        try:
            if inbox_path.exists():
                inbox_path.unlink()
        except OSError:
            pass
        if work_dir is not None and work_dir.exists():
            shutil.rmtree(work_dir, ignore_errors=True)

    # The AI pipeline runs on the FIFO background worker so the
    # upload returns immediately and the browser lands on the
    # session page (which polls the live status) instead of
    # babysitting a request that can take many minutes for long
    # lectures. Tests pin AFTERWORD_PIPELINE_BACKGROUND=False and get
    # the deterministic inline run.
    transcript_provider = current_app_transcript_provider()
    text_provider = current_app_text_provider()
    run_in_background = current_app.config.get(
        "AFTERWORD_PIPELINE_BACKGROUND",
        True,
    )
    if run_in_background:
        _enqueue_pipeline(current_app._get_current_object(), sess.id)
    else:
        # Deterministic mode (used by tests): run synchronously
        # so the response reflects the final status.
        try:
            processing.run_post_finish_pipeline(
                store,
                sess.id,
                transcript_provider=transcript_provider,
                classifier=text_provider,
                llm_provider=text_provider,
            )
        except Exception:  # pragma: no cover
            log.exception("post-upload pipeline failed for %s", sess.id)
    sess = store.get_session(sess.id) or sess

    return jsonify(
        {
            "created": True,
            "session": sess.to_api_dict(),
            # Where it opens (sorted later; Other until then).
            "redirect_url": recording_url(sess),
        }
    ), 201
