"""Bad input to the JSON API is a 4xx, never a 500.

Every POST/PATCH/PUT endpoint under /api/v1 gets broken JSON, JSON
that is not an object, and each known field with a value of the wrong
type. Whatever the endpoint makes of it, it must not crash.
"""

from __future__ import annotations

import re

from tests.conftest import LRTestCase

FIELDS = (
    "id",
    "title",
    "name",
    "code",
    "color",
    "kind",
    "status",
    "priority",
    "action",
    "starts_at",
    "ends_at",
    "started_at",
    "due_at",
    "repeat_until",
    "description",
    "location",
    "source",
    "source_ref",
    "course_id",
    "body_md",
    "pinned",
    "confidence",
    "expected_count",
    "sample_rate",
    "channels",
    "bits_per_sample",
    "url",
    "from_scratch",
    "theme",
    "scheme",
    "sort_order",
    "order",
    "matched_session_id",
)
WRONG = ({"a": 1}, [1, 2], 12345, -1, True, None, "x" * 5000, "")


class BadInputTests(LRTestCase):
    def setUp(self):
        super().setUp()
        self.app.config["AFTERWORD_SUBSCRIPTION_SYNC"] = False
        store = self.app.config["AFTERWORD_STORAGE"]
        store.upsert_session(
            "ab12_fuzz",
            title="x",
            expected_count=1,
            sample_rate=22050,
            channels=1,
            bits_per_sample=16,
            started_at="2026-01-15T10:00:00Z",
        )
        task = self.app.config["AFTERWORD_TASKS_SERVICE"].create(title="t", kind="task")
        event = self.app.config["AFTERWORD_EVENTS_SERVICE"].create(
            title="e", kind="lecture", starts_at="2026-01-15T10:00:00Z"
        )
        note = self.app.config["AFTERWORD_NOTES_SERVICE"].create(title="n", body_md="b")
        course = self.app.config["AFTERWORD_COURSES_SERVICE"].create(name="C")
        self.ids = {
            "session_id": "ab12_fuzz",
            "task_id": task.id,
            "event_id": event.id,
            "note_id": note.id,
            "course_id": course.id,
            "sub_id": "nosuchsub",
            "subscription_id": "nosuchsub",
            "chunk_index": "1",
            "index": "0",
        }

    def _endpoints(self):
        for rule in self.app.url_map.iter_rules():
            if not rule.rule.startswith("/api/v1/"):
                continue
            for method in sorted(rule.methods & {"POST", "PATCH", "PUT"}):
                if "chunks" in rule.rule or "uploads" in rule.rule:
                    continue  # raw bodies, covered elsewhere
                url = re.sub(
                    r"<(?:\w+:)?(\w+)>", lambda m: self.ids.get(m.group(1), "x"), rule.rule
                )
                yield method, url

    def _send(self, method, url, **kw):
        r = self.client.open(url, method=method, **kw)
        self.assertLess(
            r.status_code, 500, f"{method} {url} {kw}: {r.get_data(as_text=True)[:300]}"
        )
        return r

    def test_broken_or_non_object_json_is_refused(self):
        for method, url in self._endpoints():
            for body in ("{not json", "[1, 2]", '"text"', "42"):
                with self.subTest(method=method, url=url, body=body):
                    self._send(method, url, data=body, content_type="application/json")

    def test_wrong_types_in_fields_are_refused(self):
        for method, url in self._endpoints():
            for field in FIELDS:
                for value in WRONG:
                    with self.subTest(method=method, url=url, field=field, value=str(value)[:20]):
                        self._send(method, url, json={field: value})


# A valid body per endpoint; one field at a time is then spoilt, so the
# check reaches past "a required field is missing".
BASES = {
    ("POST", "/api/v1/sessions"): {"id": "ab12_new", "expected_count": 1},
    ("POST", "/api/v1/sessions/ab12_fuzz/kind"): {"kind": "lecture", "confidence": 0.5},
    ("POST", "/api/v1/sessions/ab12_fuzz/title"): {"title": "Name"},
    ("POST", "/api/v1/sessions/ab12_fuzz/course"): {"course_id": None},
    ("POST", "/api/v1/tasks"): {"title": "t", "kind": "task", "due_at": "2026-02-01"},
    ("POST", "/api/v1/events"): {
        "title": "e",
        "kind": "lecture",
        "starts_at": "2026-01-15T10:00",
        "ends_at": "2026-01-15T11:00",
        "repeat_until": "2026-02-15",
    },
    ("POST", "/api/v1/notes"): {"title": "n", "body_md": "b"},
    ("POST", "/api/v1/courses"): {"name": "C2", "code": "X1"},
    ("POST", "/api/v1/subscriptions"): {
        "url": "https://calendar.example/feed.ics",
        "name": "S",
        "kind": "lecture",
    },
    ("PATCH", "/api/v1/settings"): {"theme": "dark"},
}


class BadInputOnValidBodiesTests(BadInputTests):
    def test_broken_or_non_object_json_is_refused(self):
        pass  # covered by the parent class

    def test_wrong_types_in_fields_are_refused(self):
        from unittest import mock

        from services import calendar_feeds

        no_network = mock.patch.object(
            calendar_feeds, "fetch", side_effect=calendar_feeds.FeedError("offline in tests")
        )
        with no_network:
            for method, url in self._endpoints():
                base = BASES.get((method, url))
                if base is None:
                    continue
                for field in sorted(set(FIELDS) | set(base)):
                    for n, value in enumerate(WRONG):
                        body = {**base, field: value}
                        if url == "/api/v1/sessions" and field != "id":
                            body["id"] = f"ab12_new{field}{n}"  # a new one each time
                        with self.subTest(
                            method=method, url=url, field=field, value=str(value)[:20]
                        ):
                            self._send(method, url, json=body)
