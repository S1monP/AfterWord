"""Daily backups of the database, and of the audio when the backup
folder is on another disk.

Every day a consistent copy of ``metadata.db`` (SQLite's online backup,
safe while the server runs) goes to ``AFTERWORD_BACKUP_DIR``
(``data/backups`` by default); the newest ``AFTERWORD_BACKUP_KEEP`` (7)
are kept. A copy inside the data folder protects against a bad upgrade
or a damaged database, not against losing the disk, so when the backup
folder is elsewhere (another drive, a synced folder) each recording's
``full.aac`` is mirrored there too, and a deleted recording's copy goes.

``AFTERWORD_BACKUP_KEEP=0`` turns backups off.
"""

from __future__ import annotations

import datetime as _dt
import logging
import shutil
import threading
from pathlib import Path

import storage
from config import Config

log = logging.getLogger(__name__)

#: How often a backup is made, and how often the thread checks.
EVERY = _dt.timedelta(hours=24)
_CHECK_S = 3600
#: settings key: when the last backup finished (UTC ISO).
LAST_KEY = "last_backup_at"


def _inside(path: Path, folder: Path) -> bool:
    try:
        path.resolve().relative_to(folder.resolve())
        return True
    except ValueError:
        return False


def backup_now(store: storage.Storage, cfg: Config) -> Path:
    """Make a backup now; returns the database copy's path."""
    target_dir = cfg.backup_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%dT%H%M%SZ")
    db_copy = target_dir / f"metadata-{stamp}.db"
    store.backup_database(db_copy)
    copies = sorted(target_dir.glob("metadata-*.db"))
    for old in copies[: max(0, len(copies) - cfg.backup_keep)]:
        old.unlink(missing_ok=True)
    if not _inside(target_dir, cfg.data_dir):
        _mirror_audio(cfg.sessions_dir, target_dir / "sessions")
    store.set_setting(LAST_KEY, storage.now_iso())
    log.info("backup made: %s", db_copy)
    return db_copy


def _mirror_audio(source: Path, mirror: Path) -> None:
    """Copy each recording's ``full.aac`` that is new or changed; drop
    the copies of recordings that are gone."""
    mirror.mkdir(parents=True, exist_ok=True)
    present = set()
    for audio in source.glob("*/full.aac"):
        name = audio.parent.name
        present.add(name)
        copy = mirror / name / "full.aac"
        if copy.exists() and copy.stat().st_size == audio.stat().st_size:
            continue
        copy.parent.mkdir(parents=True, exist_ok=True)
        tmp = copy.with_suffix(".aac.tmp")
        shutil.copy2(audio, tmp)
        tmp.replace(copy)
    for folder in mirror.iterdir():
        if folder.is_dir() and folder.name not in present:
            shutil.rmtree(folder, ignore_errors=True)


def due(store: storage.Storage) -> bool:
    last = store.get_settings().get(LAST_KEY)
    if not last:
        return True
    try:
        when = _dt.datetime.fromisoformat(last.replace("Z", "+00:00"))
    except ValueError:
        return True
    return _dt.datetime.now(_dt.UTC) - when >= EVERY


def start(app) -> threading.Thread | None:
    """Back up once a day in the background (daemon). Off when
    ``AFTERWORD_BACKUP_KEEP`` is 0 or ``app.config["AFTERWORD_BACKUPS"]``
    is False (tests)."""
    cfg: Config = app.config["AFTERWORD_CONFIG"]
    if cfg.backup_keep <= 0:
        return None

    from web.pipeline import stop_event

    stop = stop_event(app)

    def run() -> None:
        if stop.wait(120):  # let the server start first
            return
        while True:
            if app.config.get("AFTERWORD_BACKUPS", True):
                try:
                    store = app.config["AFTERWORD_STORAGE"]
                    if due(store):
                        backup_now(store, cfg)
                except Exception:  # pragma: no cover  (keep the loop alive)
                    log.exception("backup failed")
            if stop.wait(_CHECK_S):
                return

    t = threading.Thread(target=run, name="afterword-backup", daemon=True)
    t.start()
    return t
