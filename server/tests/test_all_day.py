"""All-day calendar entries: flagged when read from a feed, never
matched to recordings, and kept off the hour grids."""

from __future__ import annotations

import datetime as dt
import uuid

from services import calendar_feeds, processing
from services.llm import Classification, LLMProvider, Summary
from tests.conftest import LRTestCase

_ICS = b"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//t//t//EN
BEGIN:VEVENT
UID:allday@x
DTSTART;VALUE=DATE:20260115
DTEND;VALUE=DATE:20260116
SUMMARY:Reading week
END:VEVENT
BEGIN:VEVENT
UID:week@x
DTSTART;VALUE=DATE:20260119
DTEND;VALUE=DATE:20260124
SUMMARY:Exam week
END:VEVENT
BEGIN:VEVENT
UID:lab@x
DTSTART:20260115T120000Z
DTEND:20260115T150000Z
SUMMARY:Lab block
END:VEVENT
BEGIN:VEVENT
UID:lec@x
DTSTART:20260115T130000Z
DTEND:20260115T140000Z
SUMMARY:Algorithms lecture
END:VEVENT
END:VCALENDAR
"""


class _Provider(LLMProvider):
    name = "stub"

    def __init__(self):
        self.classified = 0

    def transcribe(self, audio_path):
        return "[00:05] Speaker 1: hello"

    def classify(self, transcript):
        self.classified += 1
        return Classification(kind="voice_memo", confidence=0.9)

    def summarize(self, transcript, kind=None):
        return Summary(text="", key_points=[])

    def extract(self, transcript, kind, recorded_at=None):
        return []


class AllDayTests(LRTestCase):
    def setUp(self):
        super().setUp()
        self.store = self.app.config["AFTERWORD_STORAGE"]
        self.events = self.app.config["AFTERWORD_EVENTS_SERVICE"]

    def _feed(self):
        feed = calendar_feeds.parse(_ICS, dt.date(2026, 1, 1), dt.date(2026, 2, 1))
        return {fe.title: fe for fe in feed.events}

    def _import(self):
        for fe in self._feed().values():
            self.store.create_event(
                uuid.uuid4().hex,
                title=fe.title,
                kind="lecture",
                starts_at=fe.starts_at,
                ends_at=fe.ends_at,
                source="ical_import",
                all_day=fe.all_day,
            )

    def _session(self, hhmm):
        sid = uuid.uuid4().hex
        self.store.upsert_session(
            sid,
            title="rec_2026-01-15T1000",
            expected_count=1,
            sample_rate=22050,
            channels=1,
            bits_per_sample=32,
            started_at=f"2026-01-15T{hhmm}:00Z",
        )
        return sid

    def test_the_parser_flags_dates_and_spans_multi_day_entries(self):
        feed = self._feed()
        self.assertTrue(feed["Reading week"].all_day)
        self.assertFalse(feed["Algorithms lecture"].all_day)
        # Mon 19 to Fri 23 (DTEND is the day after): ends on the Friday.
        self.assertEqual(feed["Exam week"].starts_at, "2026-01-19T12:00:00Z")
        self.assertEqual(feed["Exam week"].ends_at, "2026-01-23T23:59:59Z")

    def test_all_day_entries_never_match_and_the_shortest_event_wins(self):
        self._import()
        got = {}
        for hhmm in ("11:55", "12:30", "13:02", "13:10", "13:30", "14:30", "19:00"):
            m = self.events.suggest_match(self._session(hhmm))
            got[hhmm] = m.title if m else None
        self.assertEqual(
            got,
            {
                "11:55": "Lab block",  # 5 min early for the lab
                "12:30": "Lab block",
                "13:02": "Algorithms lecture",  # the lecture inside the lab block
                "13:10": "Algorithms lecture",
                "13:30": "Algorithms lecture",
                "14:30": "Lab block",
                "19:00": None,  # only "Reading week" covers it
            },
        )

    def test_the_pipeline_classifies_a_recording_on_an_all_day_day(self):
        self._import()
        sid = self._session("19:00")
        self.store.full_audio_path(sid).write_bytes(self.make_wav(b"\0" * 64))
        self.store.update_status(sid, "stitching")
        self.store.update_status(sid, "ready")
        provider = _Provider()
        processing.run_post_finish_pipeline(
            self.store,
            sid,
            transcript_provider=provider,
            classifier=provider,
            llm_provider=provider,
        )
        self.assertEqual(provider.classified, 1)
        self.assertEqual(self.store.get_session(sid).kind, "voice_memo")

    def test_a_match_keeps_its_real_score(self):
        self._import()
        sid = self._session("13:30")
        processing._time_match_session(self.store, sid)
        ev = self.store.event_for_session(sid)
        self.assertEqual(ev.title, "Algorithms lecture")
        self.assertLess(ev.match_confidence, 1.0)
        self.assertGreaterEqual(ev.match_confidence, 0.5)

    def test_old_imports_are_flagged_at_start(self):
        self.store.create_event(
            "old1",
            title="Bank holiday",
            kind="other",
            starts_at="2026-07-10T11:00:00Z",  # local noon in summer
            ends_at="2026-07-10T22:59:59Z",
            source="subscription",
        )
        with self.store._tx() as conn:
            conn.execute("DELETE FROM settings WHERE key = 'migrated_all_day'")
        self.store.initialise()
        self.assertTrue(self.store.get_event("old1").all_day)

    def test_the_calendar_lists_all_day_entries_without_a_time_block(self):
        self._import()
        body = self.client.get("/calendar?view=week&date=2026-01-15&day=2026-01-15").get_data(
            as_text=True
        )
        self.assertIn("Reading week", body)
        self.assertNotIn('12:00</span><span class="blk__title">Reading week', body)
        panel = body[body.index('id="cday-title"') :]
        self.assertIn("all day", panel)
        self.assertNotIn("12:00–23:59", panel)
