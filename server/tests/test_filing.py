"""Auto-filing of deadlines, to-dos and events from recordings."""

from __future__ import annotations

import uuid

import storage
from services import filing, processing
from services.llm import Classification, LLMProvider, Summary
from services.tasks import TasksService
from tests.conftest import LRTestCase


class _Provider(LLMProvider):
    """Transcribes, classifies as ``kind`` and extracts ``items``."""

    name = "stub"

    def __init__(self, kind, items, *, confidence=0.9, transcript=None):
        self.kind, self.items, self.recorded_at = kind, items, None
        self.confidence = confidence
        self.transcript = transcript or "[00:10] Speaker 1: the essay is due next Friday"

    def transcribe(self, audio_path):
        return self.transcript

    def classify(self, transcript):
        return Classification(kind=self.kind, confidence=self.confidence)

    def summarize(self, transcript, kind=None):
        return Summary(text="overview", key_points=[], title="Essays")

    def extract(self, transcript, kind, recorded_at=None):
        self.recorded_at = recorded_at
        return list(self.items)


class FilingTests(LRTestCase):
    def setUp(self):
        super().setUp()
        self.store = self.app.config["AFTERWORD_STORAGE"]
        self.tasks = TasksService(self.store)

    def _session(self, kind="lecture"):
        """A ready recording made Thu 15 Jan 2026, 10:00 (London)."""
        sid = uuid.uuid4().hex
        self.store.upsert_session(
            sid,
            title="rec_2026-01-15T1000",
            expected_count=1,
            sample_rate=22050,
            channels=1,
            bits_per_sample=16,
            started_at="2026-01-15T10:00:00Z",
        )
        self.store.full_audio_path(sid).write_bytes(self.make_wav(b"\0" * 64))
        self.store.update_status(sid, storage.STATUS_STITCHING)
        self.store.update_status(sid, storage.STATUS_READY)
        with self.store._tx() as conn:
            conn.execute("UPDATE sessions SET kind = ? WHERE id = ?", (kind, sid))
        return sid

    def _all_tasks(self):
        return self.tasks.list(limit=100)[0]

    def test_lecture_items_go_to_each_list_with_a_link(self):
        sid = self._session("lecture")
        counts = filing.refile(
            self.store,
            sid,
            [
                {"type": "deadline", "text": "Submit essay", "due": "2026-01-23", "at": "00:10"},
                {"type": "action_item", "text": "Read chapter 4"},
                {
                    "type": "event",
                    "text": "Midterm exam",
                    "start": "2026-02-02T09:00",
                    "event_kind": "other",
                    "at": "1:02:03",
                },
                {"type": "event", "text": "Field trip", "start": "2026-02-10"},
                {"type": "topic", "text": "Entropy"},  # not filed
                {"type": "deadline", "text": "Old quiz", "due": "2026-01-01"},
                {"type": "deadline", "text": "No date given"},  # -> a to-do
            ],
        )
        self.assertEqual(counts, {"task": 2, "deadline": 2, "event": 1})
        by_title = {t.title: t for t in self._all_tasks()}
        essay = by_title["Submit essay"]
        self.assertEqual(essay.kind, "deadline")
        self.assertEqual(essay.source, "extracted")
        self.assertEqual(essay.source_ref, sid)
        self.assertEqual(essay.source_offset_ms, 10_000)
        self.assertEqual(essay.description, "From a recording at 0:10.")
        self.assertIn("Field trip", by_title)  # date only
        self.assertEqual(by_title["Field trip"].kind, "deadline")
        self.assertEqual(by_title["No date given"].kind, "task")
        self.assertNotIn("Old quiz", by_title)  # in the past
        events, _ = self.app.config["AFTERWORD_EVENTS_SERVICE"].list()
        exam = next(e for e in events if e.title == "Midterm exam")
        self.assertEqual(exam.source, "extracted")
        self.assertEqual(exam.source_ref, sid)
        self.assertEqual(
            (exam.starts_at, exam.ends_at), ("2026-02-02T09:00:00Z", "2026-02-02T10:00:00Z")
        )
        self.assertIn("at 1:02:03", exam.description)

    def test_command_items_have_no_link(self):
        sid = self._session("command")
        filing.refile(
            self.store,
            sid,
            [
                {
                    "type": "action_item",
                    "text": "Call the dentist",
                    "due": "2026-01-16",
                    "at": "00:01",
                },
            ],
        )
        (task,) = self._all_tasks()
        self.assertEqual(task.title, "Call the dentist")
        self.assertIsNone(task.source_ref)
        self.assertIsNone(task.source_offset_ms)
        self.assertIsNone(task.description)

    def test_duplicates_are_skipped(self):
        sid = self._session("lecture")
        self.tasks.create(title="Submit the essay", kind="deadline", due_at="2026-01-23")
        counts = filing.refile(
            self.store,
            sid,
            [
                {"type": "deadline", "text": "Submit essay", "due": "2026-01-23"},
                {"type": "deadline", "text": "Submit essay", "due": "2026-01-30"},
            ],
        )
        self.assertEqual(counts["deadline"], 1)  # other day kept

    def test_refiling_replaces_only_untouched_items(self):
        sid = self._session("lecture")
        filing.refile(
            self.store,
            sid,
            [
                {"type": "action_item", "text": "Read chapter 4"},
                {"type": "action_item", "text": "Email the tutor"},
            ],
        )
        done = next(t for t in self._all_tasks() if t.title == "Email the tutor")
        self.tasks.set_status(done.id, "done")
        filing.refile(
            self.store,
            sid,
            [
                {"type": "action_item", "text": "Read chapter 5"},
            ],
        )
        titles = sorted(t.title for t in self._all_tasks())
        self.assertEqual(titles, ["Email the tutor", "Read chapter 5"])

    def test_pipeline_files_commands_only(self):
        items = [{"type": "action_item", "text": "Buy a lab coat"}]
        for kind, expect in (
            ("lecture", 0),
            ("meeting", 0),
            ("voice_memo", 0),
            ("other", 0),
            ("command", 1),
        ):
            with self.subTest(kind=kind):
                with self.store._tx() as conn:
                    conn.execute("DELETE FROM tasks")
                sid = self._session(None)
                provider = _Provider(kind, items)
                processing.run_post_finish_pipeline(
                    self.store,
                    sid,
                    transcript_provider=provider,
                    classifier=provider,
                    llm_provider=provider,
                )
                self.assertEqual(len(self._all_tasks()), expect)
                if kind in ("lecture", "command"):
                    self.assertEqual(provider.recorded_at, "Thursday 15 January 2026, 10:00")
                if kind == "command":
                    # The to-do stays, unlinked; the recording is not kept.
                    self.assertEqual(self._all_tasks()[0].source_ref, None)
                    self.assertIsNone(self.store.get_session(sid))
                    self.assertFalse(self.store.session_dir(sid).exists())
                else:
                    sess = self.store.get_session(sid)
                    self.assertEqual(sess.status, storage.STATUS_DONE)

    def test_a_request_that_files_nothing_moves_to_other(self):
        sid = self._session(None)
        provider = _Provider("command", [])
        processing.run_post_finish_pipeline(
            self.store,
            sid,
            transcript_provider=provider,
            classifier=provider,
            llm_provider=provider,
        )
        sess = self.store.get_session(sid)
        self.assertEqual((sess.kind, sess.status), ("other", storage.STATUS_DONE))

    def _run_command(self, **provider_kw):
        sid = self._session(None)
        provider = _Provider(
            "command", [{"type": "action_item", "text": "Buy a lab coat"}], **provider_kw
        )
        result = processing.run_post_finish_pipeline(
            self.store,
            sid,
            transcript_provider=provider,
            classifier=provider,
            llm_provider=provider,
        )
        return sid, result

    def test_a_long_request_recording_is_kept_in_other(self):
        # A lecture the model mislabels as a request: 59 minutes of
        # transcript. Its to-do is filed, but the recording stays.
        lines = "\n".join(f"[{m:02d}:00] Speaker 1: line {m}" for m in range(59))
        sid, result = self._run_command(transcript=lines)
        self.assertFalse(result["deleted"])
        sess = self.store.get_session(sid)
        self.assertEqual((sess.kind, sess.status), ("other", storage.STATUS_DONE))
        self.assertTrue(self.store.full_audio_path(sid).exists())

    def test_a_long_audio_request_is_kept_even_with_a_short_transcript(self):
        sid = self._session(None)
        self.store.set_duration(sid, 45 * 60.0)  # e.g. a mostly silent lecture
        provider = _Provider("command", [{"type": "action_item", "text": "Buy a lab coat"}])
        result = processing.run_post_finish_pipeline(
            self.store,
            sid,
            transcript_provider=provider,
            classifier=provider,
            llm_provider=provider,
        )
        self.assertFalse(result["deleted"])
        self.assertEqual(self.store.get_session(sid).kind, "other")

    def test_an_unsure_request_recording_is_kept_in_other(self):
        sid, result = self._run_command(confidence=0.55)
        self.assertFalse(result["deleted"])
        self.assertEqual(self.store.get_session(sid).kind, "other")
        self.assertEqual(len(self._all_tasks()), 1)  # what it asked for is still filed

    def test_a_short_sure_request_recording_is_deleted(self):
        sid, result = self._run_command(confidence=0.9)
        self.assertTrue(result["deleted"])
        self.assertIsNone(self.store.get_session(sid))

    def test_moving_a_lecture_to_memos_drops_its_untouched_items(self):
        sid = self._session("lecture")
        filing.refile(
            self.store,
            sid,
            [
                {"type": "action_item", "text": "Read chapter 4"},
            ],
        )
        with self.store._tx() as conn:
            conn.execute("UPDATE sessions SET kind = 'voice_memo' WHERE id = ?", (sid,))
        provider = _Provider("voice_memo", [])
        processing.run_post_finish_pipeline(
            self.store,
            sid,
            transcript_provider=provider,
            classifier=provider,
            llm_provider=provider,
        )
        self.assertEqual(self._all_tasks(), [])

    def _extracted_lecture(self):
        sid = self._session(None)
        provider = _Provider(
            "lecture",
            [
                {"type": "deadline", "text": "Submit essay", "due": "2026-01-23", "at": "00:10"},
                {"type": "action_item", "text": "Read chapter 4"},
                {"type": "event", "text": "Midterm exam", "start": "2026-02-02T09:00"},
                {"type": "deadline", "text": "Old quiz", "due": "2026-01-01"},
                {"type": "topic", "text": "Entropy"},
            ],
        )
        processing.run_post_finish_pipeline(
            self.store,
            sid,
            transcript_provider=provider,
            classifier=provider,
            llm_provider=provider,
        )
        return sid

    def _propose(self, sid, index, action):
        return self.client.post(
            f"/api/v1/sessions/{sid}/proposals/{index}", json={"action": action}
        )

    def test_lecture_items_wait_for_confirmation_one_by_one(self):
        sid = self._extracted_lecture()
        self.assertEqual(self._all_tasks(), [])  # nothing filed on its own
        shown = filing.proposals(self.store, sid)
        # The past deadline and the topic are not offered.
        self.assertEqual([p["index"] for p in shown], [0, 1, 2])
        body = self.client.get(f"/lectures?session={sid}", headers={"X-Soft-Nav": "1"}).get_data(
            as_text=True
        )
        self.assertIn("Suggested for your lists", body)
        self.assertIn("Submit essay", body)

        self.assertEqual(self._propose(sid, 0, "add").get_json()["result"], "added")
        (task,) = self._all_tasks()
        self.assertEqual((task.title, task.source_ref), ("Submit essay", sid))
        self.assertEqual(task.source_offset_ms, 10_000)
        self.assertEqual(self._propose(sid, 1, "dismiss").get_json()["result"], "dismissed")
        self.assertEqual(len(self._all_tasks()), 1)  # dismissing adds nothing
        self.assertEqual([p["index"] for p in filing.proposals(self.store, sid)], [2])
        # Each can be decided only once.
        self.assertEqual(self._propose(sid, 0, "add").status_code, 404)
        self.assertEqual(self._propose(sid, 1, "add").status_code, 404)
        self.assertEqual(self._propose(sid, 99, "add").status_code, 404)
        self.assertEqual(self._propose(sid, 2, "later").status_code, 400)
        self.assertEqual(self._propose(sid, 2, "add").get_json()["result"], "added")
        events, _ = self.app.config["AFTERWORD_EVENTS_SERVICE"].list()
        self.assertEqual([e.title for e in events], ["Midterm exam"])
        self.assertEqual(filing.proposals(self.store, sid), [])

    def test_reprocessing_offers_the_suggestions_again(self):
        sid = self._extracted_lecture()
        self._propose(sid, 1, "dismiss")
        self.assertEqual(len(filing.proposals(self.store, sid)), 2)
        provider = _Provider("lecture", [{"type": "action_item", "text": "Read chapter 4"}])
        with self.store._tx() as conn:  # as a retry does
            conn.execute("UPDATE sessions SET status = ? WHERE id = ?", (storage.STATUS_READY, sid))
        processing.run_post_finish_pipeline(
            self.store,
            sid,
            transcript_provider=provider,
            classifier=provider,
            llm_provider=provider,
        )
        self.assertEqual([p["index"] for p in filing.proposals(self.store, sid)], [0])

    def test_detail_pane_lists_filed_items(self):
        sid = self._session("lecture")
        filing.refile(
            self.store,
            sid,
            [
                {"type": "deadline", "text": "Submit essay", "due": "2026-01-23"},
                {"type": "event", "text": "Midterm exam", "start": "2026-02-02T09:00"},
            ],
        )
        body = self.client.get(f"/lectures?session={sid}", headers={"X-Soft-Nav": "1"}).get_data(
            as_text=True
        )
        self.assertIn("Added to your lists", body)
        self.assertIn("Submit essay", body)
        self.assertIn("Midterm exam", body)
        todos = self.client.get("/todos").get_data(as_text=True)
        self.assertIn(f"/lectures?session={sid}&amp;t=0", todos)
