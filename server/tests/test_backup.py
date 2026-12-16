"""Backups (backup.py) and the clean-up of deleted recordings' folders."""

from __future__ import annotations

import dataclasses
import sqlite3
import tempfile
from pathlib import Path
from unittest import mock

import backup
from tests.conftest import LRTestCase


class BackupTests(LRTestCase):
    def setUp(self):
        super().setUp()
        self.store = self.app.config["AFTERWORD_STORAGE"]
        self.store.upsert_session(
            "ab12_keep",
            title="kept",
            expected_count=1,
            sample_rate=22050,
            channels=1,
            bits_per_sample=16,
            started_at="2026-01-15T10:00:00Z",
        )
        self.store.full_audio_path("ab12_keep").write_bytes(b"audio-bytes")

    def test_a_backup_is_a_working_copy_of_the_database(self):
        path = backup.backup_now(self.store, self._cfg)
        self.assertTrue(path.is_relative_to(self._cfg.data_dir / "backups"))
        with sqlite3.connect(path) as conn:
            titles = [r[0] for r in conn.execute("SELECT title FROM sessions")]
        self.assertEqual(titles, ["kept"])
        self.assertFalse(backup.due(self.store))
        # Inside the data folder only the database is copied.
        self.assertFalse((self._cfg.data_dir / "backups" / "sessions").exists())

    def test_only_the_newest_copies_are_kept(self):
        cfg = dataclasses.replace(self._cfg, backup_keep=2)
        stamps = iter(f"2026-01-0{d}T000000Z" for d in range(1, 6))
        with mock.patch.object(backup, "_dt") as fake_dt:
            fake_dt.UTC = backup._dt.UTC
            fake_dt.datetime.now.return_value.strftime.side_effect = lambda _fmt: next(stamps)
            for _ in range(4):
                backup.backup_now(self.store, cfg)
        names = sorted(p.name for p in cfg.backup_dir.glob("metadata-*.db"))
        self.assertEqual(
            names, ["metadata-2026-01-03T000000Z.db", "metadata-2026-01-04T000000Z.db"]
        )

    def test_elsewhere_the_audio_is_mirrored_and_deleted_recordings_go(self):
        with tempfile.TemporaryDirectory() as other:
            cfg = dataclasses.replace(self._cfg, backup_dir_setting=Path(other))
            backup.backup_now(self.store, cfg)
            copy = Path(other) / "sessions" / "ab12_keep" / "full.aac"
            self.assertEqual(copy.read_bytes(), b"audio-bytes")
            self.store.delete_session("ab12_keep")
            backup.backup_now(self.store, cfg)
            self.assertFalse(copy.parent.exists())


class FolderRemovalTests(LRTestCase):
    def test_a_folder_that_could_not_be_removed_is_removed_at_the_next_start(self):
        store = self.app.config["AFTERWORD_STORAGE"]
        store.upsert_session(
            "ab12_locked",
            title="x",
            expected_count=1,
            sample_rate=22050,
            channels=1,
            bits_per_sample=16,
            started_at="2026-01-15T10:00:00Z",
        )
        store.full_audio_path("ab12_locked").write_bytes(b"audio")
        with mock.patch("storage.shutil.rmtree"):  # e.g. the file is being played
            store.delete_session("ab12_locked")
        self.assertTrue(store.session_dir("ab12_locked").exists())
        store.initialise()  # the next start
        self.assertFalse(store.session_dir("ab12_locked").exists())

    def test_a_folder_without_a_recording_is_reported_not_removed(self):
        store = self.app.config["AFTERWORD_STORAGE"]
        stray = self._cfg.sessions_dir / "ab12_unknown"
        stray.mkdir(parents=True)
        with self.assertLogs("storage", level="WARNING") as logs:
            store.retry_folder_removals()
        self.assertTrue(stray.exists())
        self.assertIn("ab12_unknown", "\n".join(logs.output))
