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
