"""Where requests may come from (security.py), and response headers."""

from __future__ import annotations

import dataclasses

from app import create_app
from tests.conftest import LRTestCase


class HostTests(LRTestCase):
    def test_ip_addresses_localhost_and_this_pc_are_answered(self):
        import socket

        for host in (
            "localhost",
            "127.0.0.1:8000",
            "192.168.1.20",
            "[::1]:8000",
            socket.gethostname(),
        ):
            with self.subTest(host=host):
                r = self.client.get("/api/v1/sessions", headers={"Host": host})
                self.assertEqual(r.status_code, 200)

    def test_a_foreign_name_is_refused(self):
        # DNS rebinding: evil.example made to point at this server.
        r = self.client.get("/api/v1/sessions", headers={"Host": "evil.example"})
        self.assertEqual((r.status_code, r.get_json()["error"]), (400, "unknown_host"))

    def test_allowed_hosts_names_the_server(self):
        cfg = dataclasses.replace(
            self._cfg, allowed_hosts=("afterword.example.com", ".example.org")
        )
        client = create_app(cfg).test_client()
        for host, code in (
            ("afterword.example.com", 200),
            ("notes.example.org", 200),
            ("example.com", 400),
            ("10.0.0.5", 200),
        ):
            with self.subTest(host=host):
                self.assertEqual(
                    client.get("/api/v1/sessions", headers={"Host": host}).status_code, code
                )

    def test_the_mdns_name_is_answered(self):
        cfg = dataclasses.replace(self._cfg, mdns_name="afterword")
        client = create_app(cfg).test_client()
        r = client.get("/api/v1/sessions", headers={"Host": "afterword.local"})
        self.assertEqual(r.status_code, 200)


class OriginTests(LRTestCase):
    def _post(self, **headers):
        return self.client.post(
            "/api/v1/tasks", json={"title": "t", "kind": "task"}, headers=headers
        )

    def test_a_change_from_another_site_is_refused(self):
        for headers in (
            {"Origin": "https://evil.example"},
            {"Origin": "null"},
            {"Referer": "https://evil.example/page"},
            {"Origin": "http://localhost:9999"},  # another port is another site
        ):
            with self.subTest(headers=headers):
                r = self._post(**headers)
                self.assertEqual((r.status_code, r.get_json()["error"]), (403, "cross_origin"))

    def test_changes_from_its_own_pages_and_from_non_browsers_pass(self):
        self.assertEqual(self._post(Origin="http://localhost").status_code, 201)
        self.assertEqual(self._post(Referer="http://localhost/todos").status_code, 201)
        self.assertEqual(self._post().status_code, 201)  # the recorder, curl

    def test_a_cross_site_upload_is_refused(self):
        import io

        r = self.client.post(
            "/api/v1/uploads/audio",
            data={"file": (io.BytesIO(b"x"), "a.wav")},
            content_type="multipart/form-data",
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(r.status_code, 403)


class HeaderTests(LRTestCase):
    def test_every_page_and_api_answer_has_the_security_headers(self):
        for url in ("/", "/calendar", "/api/v1/sessions", "/static/js/shell.js"):
            with self.subTest(url=url):
                h = self.client.get(url).headers
                self.assertIn("script-src 'self'", h["Content-Security-Policy"])
                self.assertIn("frame-ancestors 'none'", h["Content-Security-Policy"])
                self.assertEqual(h["X-Content-Type-Options"], "nosniff")
                self.assertEqual(h["X-Frame-Options"], "DENY")
                self.assertEqual(h["Referrer-Policy"], "same-origin")
                self.assertNotIn("Strict-Transport-Security", h)

    def test_hsts_behind_https(self):
        cfg = dataclasses.replace(self._cfg, cookie_secure=True)
        h = create_app(cfg).test_client().get("/").headers
        self.assertIn("max-age=", h["Strict-Transport-Security"])

    def test_no_page_has_an_inline_script(self):
        import re

        self.app.config["AFTERWORD_EVENTS_SERVICE"].create(
            title="e", kind="lecture", starts_at="2027-03-15T10:00:00Z"
        )
        ev_id = self.app.config["AFTERWORD_STORAGE"].list_events()[0][0].id
        for url in (
            "/",
            "/lectures",
            "/meetings",
            "/notes",
            "/other",
            "/todos",
            "/calendar",
            "/events/new",
            f"/events/{ev_id}/edit",
            "/upload",
            "/courses",
            "/courses/admin",
            "/login",
            "/calendar/subscriptions",
        ):
            with self.subTest(url=url):
                body = self.client.get(url, follow_redirects=True).get_data(as_text=True)
                for tag in re.findall(r"<script\b[^>]*>", body):
                    self.assertTrue(
                        "src=" in tag or 'type="application/json"' in tag, f"{url}: {tag}"
                    )
