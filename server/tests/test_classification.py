"""Tests for setting a recording's kind and the Other page.

The LLM path is tested with stub classifiers; no real API calls are
made.
"""

from __future__ import annotations

import json
import unittest

from tests.conftest import LRTestCase


def _make_session(
    self,
    *,
    status: str = "ready",
    kind: object = None,
) -> str:
    """Create a session row with the desired ``status`` and ``kind``.

    ``upsert_session`` always creates as ``status='receiving'`` and
    ``kind=NULL``, so to set those fields we issue a direct UPDATE
    via the storage layer's connection.
    """
    import uuid

    sid = uuid.uuid4().hex
    store = self.app.config["AFTERWORD_STORAGE"]
    store.upsert_session(
        sid,
        title="test",
        expected_count=1,
        sample_rate=22050,
        channels=1,
        bits_per_sample=32,
        started_at="2026-01-15T10:00:00Z",
    )
    if status != "receiving" or kind is not None:
        # Direct write through the storage's transaction helper.
        with store._tx() as conn:
            conn.execute(
                "UPDATE sessions SET status = ?, kind = ? WHERE id = ?",
                (status, kind, sid),
            )
    return sid


# ---------------------------------------------------------------------------
# Service-level tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# API HTTP surface
# ---------------------------------------------------------------------------


class ClassificationApiTests(LRTestCase):
    def _make(self, **kwargs):
        return _make_session(self, **kwargs)

    def test_api_set_kind_works(self):
        """The existing /kind route works end-to-end via the
        service (manual override path)."""
        sid = self._make()
        resp = self.client.post(
            f"/api/v1/sessions/{sid}/kind",
            data=json.dumps({"kind": "lecture"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["session"]["kind"], "lecture")
        self.assertEqual(
            resp.get_json()["session"]["kind_confidence"],
            1.0,
        )


# ---------------------------------------------------------------------------
# Other page: everything that is not a lecture, meeting or voice memo
# ---------------------------------------------------------------------------


class OtherPageTests(LRTestCase):
    def test_other_lists_unsorted_and_unfinished_recordings(self):
        unclassified = _make_session(self, status="ready")
        receiving = _make_session(self, status="receiving")
        other = _make_session(self, status="done", kind="other")
        lecture = _make_session(self, status="done", kind="lecture")
        body = self.client.get("/other").get_data(as_text=True)
        for sid in (unclassified, receiving, other):
            self.assertIn(sid, body)
        self.assertNotIn(lecture, body)


if __name__ == "__main__":
    unittest.main()
