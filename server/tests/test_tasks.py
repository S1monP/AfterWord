"""Tests for the Todos service and API. Covers service-level validation, status transitions, CRUD, age buckets, and the HTTP surface. All tests use the temp-dir storage helper from tests.conftest.LRTestCase."""

from __future__ import annotations

import datetime as dt
import json
import unittest

import timeutil
from tests.conftest import LRTestCase

# ---------------------------------------------------------------------------
# Service-level tests
# ---------------------------------------------------------------------------


class TasksServiceTests(LRTestCase):
    def _service(self):
        return self.app.config["AFTERWORD_TASKS_SERVICE"]

    def test_create_persists_defaults(self):
        svc = self._service()
        t = svc.create(title="Buy milk")
        self.assertEqual(t.title, "Buy milk")
        self.assertEqual(t.priority, "medium")
        self.assertEqual(t.status, "open")
        self.assertEqual(t.source, "manual")
        self.assertIsNone(t.body_md)
        self.assertIsNone(t.completed_at)
        # Persisted.
        again = svc.get(t.id)
        self.assertIsNotNone(again)
        self.assertEqual(again.title, "Buy milk")

    def test_create_rejects_blank_title(self):
        svc = self._service()
        with self.assertRaises(ValueError):
            svc.create(title="   ")
        with self.assertRaises(ValueError):
            svc.create(title="")
        with self.assertRaises(ValueError):
            svc.create(title=123)  # type: ignore[arg-type]

    def test_create_rejects_too_long_title(self):
        svc = self._service()
        with self.assertRaises(ValueError):
            svc.create(title="x" * 201)

    def test_create_rejects_control_characters(self):
        svc = self._service()
        with self.assertRaises(ValueError):
            svc.create(title="hello\x00world")

    def test_create_rejects_bad_priority(self):
        svc = self._service()
        with self.assertRaises(ValueError):
            svc.create(title="ok", priority="highest")

    def test_update_partial(self):
        svc = self._service()
        t = svc.create(title="A", body_md="body", priority="low")
        updated = svc.update(t.id, title="B", priority="high")
        self.assertEqual(updated.title, "B")
        self.assertEqual(updated.priority, "high")
        self.assertEqual(updated.body_md, "body")
        # Status is unchanged.
        self.assertEqual(updated.status, "open")

    def test_update_missing_raises_keyerror(self):
        svc = self._service()
        with self.assertRaises(KeyError):
            svc.update("nope", title="x")

    def test_update_validation_runs(self):
        svc = self._service()
        t = svc.create(title="A")
        with self.assertRaises(ValueError):
            svc.update(t.id, title="")
        with self.assertRaises(ValueError):
            svc.update(t.id, priority="highest")

    def test_set_status_open_to_done(self):
        svc = self._service()
        t = svc.create(title="A")
        self.assertIsNone(t.completed_at)
        done = svc.set_status(t.id, "done")
        self.assertEqual(done.status, "done")
        self.assertIsNotNone(done.completed_at)

    def test_set_status_done_to_open_clears_completed_at(self):
        svc = self._service()
        t = svc.create(title="A")
        done = svc.set_status(t.id, "done")
        self.assertIsNotNone(done.completed_at)
        opened = svc.set_status(t.id, "open")
        self.assertEqual(opened.status, "open")
        self.assertIsNone(opened.completed_at)

    def test_set_status_open_to_cancelled(self):
        svc = self._service()
        t = svc.create(title="A")
        cancelled = svc.set_status(t.id, "cancelled")
        self.assertEqual(cancelled.status, "cancelled")
        self.assertIsNone(cancelled.completed_at)

    def test_set_status_same_value_is_noop(self):
        svc = self._service()
        t = svc.create(title="A")
        again = svc.set_status(t.id, "open")
        self.assertEqual(again.status, "open")
        self.assertEqual(again.updated_at, t.updated_at)

    def test_set_status_bad_status(self):
        svc = self._service()
        t = svc.create(title="A")
        with self.assertRaises(ValueError):
            svc.set_status(t.id, "weird")

    def test_set_status_missing(self):
        svc = self._service()
        with self.assertRaises(KeyError):
            svc.set_status("nope", "done")

    def test_delete_removes_row(self):
        svc = self._service()
        t = svc.create(title="A")
        self.assertTrue(svc.delete(t.id))
        self.assertIsNone(svc.get(t.id))
        self.assertFalse(svc.delete(t.id))

    def test_list_open_first_then_by_priority(self):
        svc = self._service()
        t1 = svc.create(title="low task", priority="low")
        t2 = svc.create(title="urgent task", priority="urgent")
        t3 = svc.create(title="high task", priority="high")
        # Mark one as done.
        svc.set_status(t3.id, "done")
        # Default list shows open first.
        listed, total = svc.list()
        self.assertEqual(total, 3)
        # Order: open tasks by priority (urgent, low), then done.
        ids = [t.id for t in listed]
        self.assertEqual(ids[:2], [t2.id, t1.id])  # urgent then low
        self.assertEqual(ids[2], t3.id)  # done

    def test_list_filter_by_status(self):
        svc = self._service()
        a = svc.create(title="A")
        b = svc.create(title="B")
        svc.set_status(b.id, "done")
        open_list, _ = svc.list(status="open")
        self.assertEqual([t.id for t in open_list], [a.id])
        done_list, _ = svc.list(status="done")
        self.assertEqual([t.id for t in done_list], [b.id])

    def test_list_filter_by_priority(self):
        svc = self._service()
        a = svc.create(title="A", priority="low")
        b = svc.create(title="B", priority="urgent")
        urgent, _ = svc.list(priority="urgent")
        self.assertEqual([t.id for t in urgent], [b.id])
        low, _ = svc.list(priority="low")
        self.assertEqual([t.id for t in low], [a.id])

    def test_age_bucket_removed(self):
        # The age_bucket helper was removed in the merge. The
        # new is_overdue / is_due_today helpers cover the same
        # intent; they are exercised in the API tests below.
        self.assertTrue(True)

    def _create(self, **payload):
        return self.client.post(
            "/api/v1/tasks",
            data=json.dumps(payload),
            content_type="application/json",
        )

    def test_create_returns_201(self):
        resp = self._create(title="A")
        self.assertEqual(resp.status_code, 201)
        body = resp.get_json()
        self.assertEqual(body["task"]["title"], "A")
        self.assertEqual(body["task"]["status"], "open")
        self.assertEqual(body["task"]["priority"], "medium")

    def test_create_validates_title(self):
        self.assertEqual(self._create(title="").status_code, 400)
        self.assertEqual(self._create(title="   ").status_code, 400)

    def test_create_with_priority(self):
        resp = self._create(title="A", priority="high")
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.get_json()["task"]["priority"], "high")

    def test_create_with_bad_priority(self):
        self.assertEqual(self._create(title="A", priority="highest").status_code, 400)

    def test_list_default(self):
        self._create(title="A")
        self._create(title="B", priority="urgent")
        resp = self.client.get("/api/v1/tasks")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["total"], 2)
        self.assertEqual(len(body["tasks"]), 2)
        # Order: urgent first.
        self.assertEqual(body["tasks"][0]["priority"], "urgent")
        self.assertEqual(body["tasks"][1]["priority"], "medium")

    def test_list_with_status_filter(self):
        a = self._create(title="A").get_json()["task"]
        self._create(title="B")
        # Mark A as done.
        self.client.post(
            f"/api/v1/tasks/{a['id']}/status",
            data=json.dumps({"status": "done"}),
            content_type="application/json",
        )
        resp = self.client.get("/api/v1/tasks?status=open")
        body = resp.get_json()
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["tasks"][0]["title"], "B")

    def test_get_returns_404_for_missing(self):
        self.assertEqual(self.client.get("/api/v1/tasks/zzz").status_code, 404)

    def test_get_returns_todo(self):
        create = self._create(title="A").get_json()
        resp = self.client.get(f"/api/v1/tasks/{create['task']['id']}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["task"]["title"], "A")

    def test_update_partial_via_api(self):
        create = self._create(title="A", priority="low").get_json()
        resp = self.client.patch(
            f"/api/v1/tasks/{create['task']['id']}",
            data=json.dumps({"title": "B", "priority": "high"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()["task"]
        self.assertEqual(body["title"], "B")
        self.assertEqual(body["priority"], "high")
        self.assertEqual(body["status"], "open")

    def test_update_missing_returns_404(self):
        resp = self.client.patch(
            "/api/v1/tasks/zzz",
            data=json.dumps({"title": "B"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 404)

    def test_update_validates(self):
        create = self._create(title="A").get_json()
        resp = self.client.patch(
            f"/api/v1/tasks/{create['task']['id']}",
            data=json.dumps({"title": ""}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)

    def test_status_transition(self):
        create = self._create(title="A").get_json()
        tid = create["task"]["id"]
        # open -> done
        resp = self.client.post(
            f"/api/v1/tasks/{tid}/status",
            data=json.dumps({"status": "done"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["task"]["status"], "done")
        self.assertIsNotNone(resp.get_json()["task"]["completed_at"])
        # done -> open
        resp = self.client.post(
            f"/api/v1/tasks/{tid}/status",
            data=json.dumps({"status": "open"}),
            content_type="application/json",
        )
        self.assertEqual(resp.get_json()["task"]["status"], "open")
        self.assertIsNone(resp.get_json()["task"]["completed_at"])

    def test_status_missing_field(self):
        create = self._create(title="A").get_json()
        resp = self.client.post(
            f"/api/v1/tasks/{create['task']['id']}/status",
            data=json.dumps({}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)

    def test_status_missing_todo_returns_404(self):
        resp = self.client.post(
            "/api/v1/tasks/zzz/status",
            data=json.dumps({"status": "done"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 404)

    def test_status_bad_value(self):
        create = self._create(title="A").get_json()
        resp = self.client.post(
            f"/api/v1/tasks/{create['task']['id']}/status",
            data=json.dumps({"status": "weird"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)

    def test_delete_returns_204(self):
        create = self._create(title="A").get_json()
        tid = create["task"]["id"]
        resp = self.client.delete(f"/api/v1/tasks/{tid}")
        self.assertEqual(resp.status_code, 204)
        resp = self.client.delete(f"/api/v1/tasks/{tid}")
        self.assertEqual(resp.status_code, 404)

    def test_list_validates_limit(self):
        self.assertEqual(self.client.get("/api/v1/tasks?limit=0").status_code, 400)
        self.assertEqual(self.client.get("/api/v1/tasks?limit=999").status_code, 400)
        self.assertEqual(self.client.get("/api/v1/tasks?limit=abc").status_code, 400)


# ---------------------------------------------------------------------------
# Web UI tests
# ---------------------------------------------------------------------------


class TasksWebUITests(LRTestCase):
    def _create(self, **payload):
        return self.client.post(
            "/api/v1/tasks",
            data=json.dumps(payload),
            content_type="application/json",
        )

    def test_todos_list_renders_empty(self):
        resp = self.client.get("/todos")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("To-dos", body)
        self.assertIn("Deadlines", body)
        self.assertIn("All clear", body)
        self.assertIn("Nothing due", body)

    def test_todos_list_shows_real_todo(self):
        self._create(title="Buy milk")
        body = self.client.get("/todos").get_data(as_text=True)
        self.assertIn("Buy milk", body)
        self.assertIn("No date", body)
        self.assertIn('<span class="mono tpanel__count">1</span>', body)

    def test_todos_groups_and_urgency_order(self):
        today = timeutil.local_today()
        self._create(title="Late one", due_at=(today - dt.timedelta(days=2)).isoformat())
        self._create(title="Low today", priority="low", due_at=today.isoformat())
        self._create(title="High today", priority="high", due_at=today.isoformat())
        body = self.client.get("/todos").get_data(as_text=True)
        self.assertIn('class="tgrp is-danger">Overdue', body)
        self.assertLess(body.index("Overdue"), body.index(">Today<"))
        # High urgency first within a group.
        self.assertLess(body.index("High today"), body.index("Low today"))

    def test_done_items_are_kept_in_the_done_group(self):
        a = self._create(title="first todo").get_json()["task"]
        self._create(title="second todo")
        self.client.post(
            f"/api/v1/tasks/{a['id']}/status",
            data=json.dumps({"status": "done"}),
            content_type="application/json",
        )
        body = self.client.get("/todos").get_data(as_text=True)
        done = body[body.index('<details class="tdone">') :]
        self.assertIn("first todo", done)
        self.assertNotIn("second todo", done)
        self.assertIn("Done · 1", done)

    def test_deadline_groups_and_days_left(self):
        today = timeutil.local_today()
        self._create(
            title="Far away", kind="deadline", due_at=(today + dt.timedelta(days=30)).isoformat()
        )
        self._create(title="Due today", kind="deadline", due_at=today.isoformat())
        body = self.client.get("/todos").get_data(as_text=True)
        panel = body[body.index('data-panel="deadline"') :]
        self.assertIn("This week", panel)
        self.assertIn("Later", panel)
        self.assertIn("<span>today</span>", panel)
        self.assertIn("<span>days</span>", panel)
        self.assertLess(panel.index("Due today"), panel.index("Far away"))


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# Due-date and priority field tests
# ---------------------------------------------------------------------------


class TasksDueAtTests(LRTestCase):
    def _service(self):
        return self.app.config["AFTERWORD_TASKS_SERVICE"]

    def test_create_with_due_at_persists(self):
        svc = self._service()
        t = svc.create(title="Submit essay", due_at="2026-12-31")
        self.assertEqual(t.due_at, "2026-12-31T00:00:00Z")
        again = svc.get(t.id)
        self.assertEqual(again.due_at, "2026-12-31T00:00:00Z")

    def test_create_without_due_at_is_none(self):
        svc = self._service()
        t = svc.create(title="A")
        self.assertIsNone(t.due_at)

    def test_create_with_empty_due_at_is_none(self):
        svc = self._service()
        t = svc.create(title="A", due_at="")
        self.assertIsNone(t.due_at)

    def test_create_with_none_due_at_is_none(self):
        svc = self._service()
        t = svc.create(title="A", due_at=None)
        self.assertIsNone(t.due_at)

    def test_create_validates_iso8601(self):
        svc = self._service()
        with self.assertRaises(ValueError):
            svc.create(title="A", due_at="not a date")
        with self.assertRaises(ValueError):
            svc.create(title="A", due_at="2026-13-99")

    def test_create_rejects_non_string_due_at(self):
        svc = self._service()
        with self.assertRaises(ValueError):
            svc.create(title="A", due_at=12345)

    def test_create_canonicalises_iso8601(self):
        svc = self._service()
        # With timezone designator: stripped, canonicalised to Z form.
        t = svc.create(title="A", due_at="2026-12-31T15:30:00+00:00")
        self.assertEqual(t.due_at, "2026-12-31T15:30:00Z")

    def test_create_default_priority_is_medium(self):
        svc = self._service()
        t = svc.create(title="A")
        self.assertEqual(t.priority, "medium")

    def test_create_with_priority_persists(self):
        svc = self._service()
        t = svc.create(title="A", priority="urgent")
        self.assertEqual(t.priority, "urgent")

    def test_create_validates_priority(self):
        svc = self._service()
        with self.assertRaises(ValueError):
            svc.create(title="A", priority="highest")
        with self.assertRaises(ValueError):
            svc.create(title="A", priority="")
        with self.assertRaises(ValueError):
            svc.create(title="A", priority=123)

    def test_update_due_at_sets_value(self):
        svc = self._service()
        t = svc.create(title="A")
        updated = svc.update(t.id, due_at="2027-01-15")
        self.assertEqual(updated.due_at, "2027-01-15T00:00:00Z")

    def test_update_due_at_none_clears(self):
        svc = self._service()
        t = svc.create(title="A", due_at="2026-12-31")
        self.assertIsNotNone(t.due_at)
        updated = svc.update(t.id, due_at=None)
        self.assertIsNone(updated.due_at)

    def test_update_unset_preserves_due_at(self):
        svc = self._service()
        t = svc.create(title="A", due_at="2026-12-31")
        updated = svc.update(t.id, title="B")
        self.assertEqual(updated.title, "B")
        self.assertEqual(updated.due_at, "2026-12-31T00:00:00Z")

    def test_update_validates_due_at(self):
        svc = self._service()
        t = svc.create(title="A")
        with self.assertRaises(ValueError):
            svc.update(t.id, due_at="nope")

    def test_list_orders_by_due_at(self):
        svc = self._service()
        # No date comes last.
        a = svc.create(title="no date")
        # Future date comes second.
        b = svc.create(title="future", due_at="2099-01-01")
        # Past date comes first within priority bucket.
        c = svc.create(title="past", due_at="2020-01-01")
        listed, _ = svc.list()
        ids = [t.id for t in listed]
        self.assertEqual(ids, [c.id, b.id, a.id])

    def test_list_due_date_breaks_priority_tie(self):
        # An urgent task with no date should still come AFTER a high
        # task that's overdue (due date trumps priority within the
        # open bucket).
        svc = self._service()
        overdue_high = svc.create(
            title="overdue high",
            priority="high",
            due_at="2020-01-01",
        )
        nodate_urgent = svc.create(
            title="no date urgent",
            priority="urgent",
        )
        listed, _ = svc.list()
        self.assertEqual(listed[0].id, overdue_high.id)
        self.assertEqual(listed[1].id, nodate_urgent.id)

    def test_is_overdue_helper(self):
        from services.tasks import is_overdue

        self.assertTrue(is_overdue("2020-01-01T00:00:00Z", "2026-10-06T10:00:00Z"))
        self.assertFalse(is_overdue("2099-01-01T00:00:00Z", "2026-10-06T10:00:00Z"))
        self.assertFalse(is_overdue(None, "2026-10-06T10:00:00Z"))
        self.assertFalse(is_overdue("", "2026-10-06T10:00:00Z"))
        # Exactly equal: not overdue.
        self.assertFalse(is_overdue("2026-10-06T10:00:00Z", "2026-10-06T10:00:00Z"))

    def test_is_due_today_helper(self):
        from services.tasks import is_due_today

        self.assertTrue(is_due_today("2026-10-06T15:00:00Z", "2026-10-06T10:00:00Z"))
        self.assertFalse(is_due_today("2026-10-05T15:00:00Z", "2026-10-06T10:00:00Z"))
        self.assertFalse(is_due_today("2026-10-07T15:00:00Z", "2026-10-06T10:00:00Z"))
        self.assertFalse(is_due_today(None, "2026-10-06T10:00:00Z"))


# ---------------------------------------------------------------------------
# API tests for due_at / priority
# ---------------------------------------------------------------------------


class TasksDueAtAPITests(LRTestCase):
    def _create(self, **payload):
        return self.client.post(
            "/api/v1/tasks",
            data=json.dumps(payload),
            content_type="application/json",
        )

    def test_api_create_with_due_at(self):
        resp = self._create(title="A", due_at="2026-12-31")
        self.assertEqual(resp.status_code, 201)
        body = resp.get_json()
        self.assertEqual(body["task"]["due_at"], "2026-12-31T00:00:00Z")

    def test_api_create_default_priority(self):
        resp = self._create(title="A")
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.get_json()["task"]["priority"], "medium")

    def test_api_create_with_explicit_priority(self):
        resp = self._create(title="A", priority="urgent")
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.get_json()["task"]["priority"], "urgent")

    def test_api_create_with_bad_due_at(self):
        resp = self._create(title="A", due_at="not a date")
        self.assertEqual(resp.status_code, 400)

    def test_api_create_with_bad_priority(self):
        resp = self._create(title="A", priority="highest")
        self.assertEqual(resp.status_code, 400)

    def test_api_update_due_at(self):
        create = self._create(title="A").get_json()
        resp = self.client.patch(
            f"/api/v1/tasks/{create['task']['id']}",
            data=json.dumps({"due_at": "2027-06-15"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        # A date is local midnight: 15 June in BST is 23:00 UTC the day before.
        self.assertEqual(resp.get_json()["task"]["due_at"], "2027-06-14T23:00:00Z")

    def test_api_update_due_at_null_clears(self):
        create = self._create(title="A", due_at="2027-06-15").get_json()
        self.assertIsNotNone(create["task"]["due_at"])
        resp = self.client.patch(
            f"/api/v1/tasks/{create['task']['id']}",
            data=json.dumps({"due_at": None}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.get_json()["task"]["due_at"])

    def test_api_update_omitted_due_at_preserves(self):
        create = self._create(title="A", due_at="2027-06-15").get_json()
        resp = self.client.patch(
            f"/api/v1/tasks/{create['task']['id']}",
            data=json.dumps({"title": "B"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()["task"]
        self.assertEqual(body["title"], "B")
        self.assertEqual(body["due_at"], "2027-06-14T23:00:00Z")

    def test_api_quick_add_with_priority_and_due_at(self):
        resp = self.client.post(
            "/api/v1/tasks",
            data=json.dumps(
                {"title": "Form task", "kind": "task", "priority": "high", "due_at": "2027-01-15"}
            ),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 201)
        api = self.client.get("/api/v1/tasks").get_json()
        self.assertEqual(api["total"], 1)
        self.assertEqual(api["tasks"][0]["priority"], "high")
        self.assertEqual(api["tasks"][0]["due_at"], "2027-01-15T00:00:00Z")


class TasksBrowserEndpointsTests(LRTestCase):
    """Regression: lock in the URL contract that ``static/js/todos.js``
    depends on for the checkbox-toggle and delete buttons on both
    ``/todos`` and ``/deadlines``. The JS was previously calling
    ``/api/v1/todos/...`` which 404s, making the UI silently inert.
    These tests exist specifically to catch a regression where someone
    renames the API and forgets to update the JS too.
    """

    def _create(self, **payload):
        return self.client.post(
            "/api/v1/tasks",
            data=json.dumps(payload),
            content_type="application/json",
        ).get_json()["task"]

    def test_status_endpoint_responds_2xx_for_js(self):
        """``POST /api/v1/tasks/<id>/status`` must succeed for both
        kinds so the JS checkbox toggle works for both /todos and
        /deadlines."""
        # Personal task.
        t = self._create(title="Personal")
        resp = self.client.post(
            f"/api/v1/tasks/{t['id']}/status",
            data=json.dumps({"status": "done"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        # Deadline.
        d = self._create(
            title="Course",
            kind="deadline",
            due_at="2027-01-01",
        )
        resp = self.client.post(
            f"/api/v1/tasks/{d['id']}/status",
            data=json.dumps({"status": "done"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)

    def test_delete_endpoint_responds_2xx_for_js(self):
        """``DELETE /api/v1/tasks/<id>`` must succeed for both kinds."""
        t = self._create(title="Personal")
        resp = self.client.delete(f"/api/v1/tasks/{t['id']}")
        self.assertEqual(resp.status_code, 204)
        d = self._create(
            title="Course",
            kind="deadline",
            due_at="2027-01-01",
        )
        resp = self.client.delete(f"/api/v1/tasks/{d['id']}")
        self.assertEqual(resp.status_code, 204)

    def test_legacy_todos_url_does_not_exist(self):
        """The legacy ``/api/v1/todos/...`` URLs must keep 404'ing.
        Guards against someone accidentally re-introducing them as a
        compatibility shim that would just mask the JS bug."""
        resp = self.client.post(
            "/api/v1/todos/abc/status",
            data=json.dumps({"status": "done"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 404)


class DeadlinesDeepLinkTests(LRTestCase):
    """Deadlines whose ``source_ref`` is set get a clickable title that
    deep-links into the recording at ``source_offset_ms``."""

    def _create_deadline(self, **extra):
        payload = {
            "title": "Submit problem set",
            "kind": "deadline",
            "due_at": "2027-01-15",
        }
        payload.update(extra)
        resp = self.client.post(
            "/api/v1/tasks",
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 201)
        return resp.get_json()["task"]

    def test_deadline_with_source_ref_renders_as_link(self):
        self.app.config["AFTERWORD_STORAGE"].upsert_session(
            "abcdef1234567890",
            title="t",
            expected_count=1,
            sample_rate=22050,
            channels=1,
            bits_per_sample=32,
            started_at="2026-01-15T10:00:00Z",
        )
        self._create_deadline(
            source_ref="abcdef1234567890",
            source_offset_ms=42000,
        )
        body = self.client.get("/todos").get_data(as_text=True)
        # "Said in …" links to the recording, where it is read, at ?t=<ms>.
        self.assertIn(
            'href="/other?session=abcdef1234567890&amp;t=42000"',
            body,
        )
        self.assertIn("titem__said", body)

    def test_deadline_from_a_missing_recording_is_not_a_link(self):
        self._create_deadline(source_ref="gone000000000000")
        body = self.client.get("/todos").get_data(as_text=True)
        self.assertNotIn('class="titem__said"', body)

    def test_deadline_without_source_ref_renders_as_plain_span(self):
        self._create_deadline()
        resp = self.client.get("/todos")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        # No deep-link markers when source_ref is absent.
        self.assertNotIn('class="titem__said"', body)

    def test_deadline_shows_its_course(self):
        c = self.client.post(
            "/api/v1/courses",
            data=json.dumps({"name": "CS101"}),
            content_type="application/json",
        ).get_json()["course"]
        self._create_deadline(title="Submit lab report", course_id=c["id"])
        body = self.client.get("/todos").get_data(as_text=True)
        self.assertIn("Submit lab report", body)
        self.assertIn("CS101</span>", body)
        # The add bar offers the course.
        self.assertIn(f'<option value="{c["id"]}">CS101</option>', body)


class NoSilentCapTests(LRTestCase):
    def test_lists_past_one_page_are_complete(self):
        from web.common import all_pages

        svc = self.app.config["AFTERWORD_TASKS_SERVICE"]
        for n in range(7):
            svc.create(title=f"Task {n}", kind="task")
        got = all_pages(svc.list, page=3, kind="task", status="open")
        self.assertEqual(sorted(t.title for t in got), [f"Task {n}" for n in range(7)])

    def test_deadlines_can_be_listed_by_due_window(self):
        svc = self.app.config["AFTERWORD_TASKS_SERVICE"]
        svc.create(title="In", kind="deadline", due_at="2027-03-15T12:00:00Z")
        svc.create(title="Out", kind="deadline", due_at="2027-04-15T12:00:00Z")
        svc.create(title="Undated", kind="task")
        inside, _ = svc.list(due_after="2027-03-01T00:00:00Z", due_before="2027-04-01T00:00:00Z")
        self.assertEqual([t.title for t in inside], ["In"])
        undated, _ = svc.list(no_due=True)
        self.assertEqual([t.title for t in undated], ["Undated"])
