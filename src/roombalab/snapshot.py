"""Consistent copies of the live database: the readable snapshot, and the copy behind "Download database".

Used by: roombalab.server (startup, periodic task, POST /api/db-snapshot, GET /api/export/db.sqlite).
Uses: roombalab.config (SNAPSHOT_*), roombalab.db, roombalab.files, roombalab.anchors.

WHY copies: the live database stays on a Docker volume that only this container opens. Opening it
from macOS through Docker Desktop's shared folder while the container writes can corrupt it (SQLite's
WAL locking does not cross the VM boundary). A copy is written once, then never touched again by the
container, so any tool can read it safely.
"""

import logging
import sqlite3
import threading
from pathlib import Path

from roombalab import anchors, config
from roombalab.db import now_iso, read_connection
from roombalab.files import publish_with_sha256

_LOG = logging.getLogger(__name__)
_LOCK = threading.Lock()  # the periodic snapshot and the button write the same temporary file
LATEST_NAME = "roombalab-latest.sqlite"


def copy_database(dest: Path) -> sqlite3.Row | None:
    """Write a consistent copy at `dest`; returns its last (seq, chain_sha256), None when the log is empty.

    HOW: SQLite's online backup API copies a single consistent state while the collector keeps writing. The copy is
    switched to rollback-journal mode: a plain single file, no -wal/-shm needed to read it.
    """
    target = sqlite3.connect(dest)
    target.row_factory = sqlite3.Row
    try:
        with read_connection() as source:
            source.backup(target)
        target.execute("PRAGMA journal_mode = DELETE")
        return target.execute("SELECT seq, chain_sha256 FROM raw_messages ORDER BY seq DESC LIMIT 1").fetchone()
    finally:
        target.close()


def take_snapshot() -> dict:
    """Replace roombalab-latest.sqlite with a fresh copy (only one is kept) and anchor its chain; return a summary."""
    with _LOCK:
        config.SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        taken_at = now_iso()
        dest = config.SNAPSHOT_DIR / LATEST_NAME
        tmp = dest.with_name(dest.name + ".tmp")
        tmp.unlink(missing_ok=True)
        head = copy_database(tmp)
        digest = publish_with_sha256(tmp, dest)
        if head:
            anchors.append(head["seq"], head["chain_sha256"], taken_at, "snapshot")
    _LOG.info(f"Database snapshot written: {LATEST_NAME} ({digest[:16]}…)")
    return {"file": LATEST_NAME, "taken_at": taken_at, "sha256": digest, "last_seq": head["seq"] if head else None}
