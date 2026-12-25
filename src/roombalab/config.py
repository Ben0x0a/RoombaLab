"""Operator settings, read once from the environment (.env via docker compose).

Used by: roombalab.db (DB_PATH, DB_LOCK_WAIT_SECONDS, REQUIRE_EXISTING_DATABASE, SNAPSHOT_DIR, ARCHIVE_DIR),
roombalab.anchors (ANCHOR_FILE), roombalab.robot (ROOMBA_*, CALL_TIMEOUT_SECONDS, RECONNECT_SECONDS),
roombalab.server (PORT, PUBLIC_DIR, WEB_PASSWORD, *_HOURS), roombalab.security (WEB_*, ALLOWED_HOSTS),
roombalab.health (HEALTH_*), roombalab.notify (NOTIFY_*, ROOMBA_BLID), roombalab.snapshot (SNAPSHOT_DIR), roombalab.runs (RUN_SILENCE_SECONDS),
roombalab.retention (MAX_DB_BYTES, DISK_THRESHOLD_PCT, RETENTION_MIN_DAYS, ARCHIVE_DIR, WATCHED_DISKS).
Uses: nothing inside the package.
"""

import os
from pathlib import Path


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "yes", "true", "on")


ROOMBA_IP = os.environ.get("ROOMBA_IP", "")
ROOMBA_BLID = os.environ.get("ROOMBA_BLID", "")
ROOMBA_PASSWORD = os.environ.get("ROOMBA_PASSWORD", "")
PLACEHOLDER_VALUE = "CHANGE_ME"

PORT = int(os.environ.get("PORT", "8080"))
# Login of the web interface (HTTP Basic). An empty password means no login.
WEB_USER = os.environ.get("WEB_USER", "") or "roombalab"
WEB_PASSWORD = os.environ.get("WEB_PASSWORD", "")
# Host names, comma-separated, under which the interface may be opened, besides localhost and plain IP addresses.
ALLOWED_HOSTS = frozenset(h.strip().lower() for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip())

# Live database: on a Docker volume, opened by this container only (see docker-compose.yml).
DB_PATH = Path(os.environ.get("DB_PATH", "/db/roombalab.sqlite"))
# Refuse to start without a database instead of creating an empty one: set it once the lab holds data, so that a
# disk that is not mounted stops the start.
REQUIRE_EXISTING_DATABASE = _flag("REQUIRE_EXISTING_DATABASE")
# Longest wait for another connection's write lock. Longer than one retention batch, so no message is lost to it.
DB_LOCK_WAIT_SECONDS = 30.0
# Readable copies, in the shared folder. Used by roombalab.snapshot.
SNAPSHOT_DIR = Path(os.environ.get("SNAPSHOT_DIR", "/data/snapshots"))
SNAPSHOT_HOURS = max(1.0, float(os.environ.get("SNAPSHOT_HOURS", "24")))
# Static front end shipped next to the package in the image (/app/public).
PUBLIC_DIR = Path(os.environ.get("PUBLIC_DIR", Path(__file__).resolve().parents[2] / "public"))

# Upper bound for one outbound call (command, schedule write).
CALL_TIMEOUT_SECONDS = max(1.0, float(os.environ.get("CALL_TIMEOUT_SECONDS", "15")))
# Wait between attempts while the FIRST connection cannot be established.
# roombapy only supervises reconnection once a first session exists.
RECONNECT_SECONDS = max(5.0, float(os.environ.get("RECONNECT_SECONDS", "30")))

# Retention (roombalab.retention): when the DATABASE is larger than MAX_DB_GB, the oldest raw data is archived to
# ARCHIVE_DIR then deleted, but never data younger than RETENTION_MIN_DAYS.
MAX_DB_BYTES = int(max(0.1, float(os.environ.get("MAX_DB_GB", "10"))) * 1e9)
RETENTION_MIN_DAYS = max(1.0, float(os.environ.get("RETENTION_MIN_DAYS", "90")))
RETENTION_CHECK_HOURS = max(0.25, float(os.environ.get("RETENTION_CHECK_HOURS", "6")))
ARCHIVE_DIR = Path(os.environ.get("ARCHIVE_DIR", "/data/archive"))
# A disk at or above this % is shown as a warning. It never deletes data: other programs may be filling the disk.
DISK_THRESHOLD_PCT = min(99.0, max(10.0, float(os.environ.get("DISK_THRESHOLD_PCT", "75"))))
# Label -> a path on each disk to watch (both paths can be on the same disk).
WATCHED_DISKS = {"Database disk": DB_PATH.parent, "Snapshot and archive disk": SNAPSHOT_DIR.parent}

# Chain anchors (roombalab.anchors): outside the database, next to the snapshots and archives they protect.
ANCHOR_FILE = Path(os.environ.get("ANCHOR_FILE", ARCHIVE_DIR.parent / "roombalab-chain-anchors.jsonl"))

# Health (roombalab.health): the check fails when the robot has been silent this long, or when a message could not be
# stored within the last HEALTH_FAILURE_HOURS.
HEALTH_SILENCE_MINUTES = max(1.0, float(os.environ.get("HEALTH_SILENCE_MINUTES", "30")))
HEALTH_FAILURE_HOURS = max(0.1, float(os.environ.get("HEALTH_FAILURE_HOURS", "6")))

# Messages when the lab stops recording (roombalab.notify): how often its health is reported, and the folder of the
# reports, unless RUN_NOTIFIER_HOME gives the folder of the machine's notifier.
NOTIFY_MINUTES = max(1.0, float(os.environ.get("NOTIFY_MINUTES", "10")))
NOTIFY_HOME = SNAPSHOT_DIR.parent / "notify"

# A silence longer than this inside a run marks the run as interrupted (roombalab.runs). During a run the 960 sends
# its pose about once per second, and its Wi-Fi signal every few seconds even when it is paused.
RUN_SILENCE_SECONDS = 300


def robot_configured() -> bool:
    """True when every credential is set and none is still the .env.example placeholder."""
    values = (ROOMBA_IP, ROOMBA_BLID, ROOMBA_PASSWORD)
    return all(values) and PLACEHOLDER_VALUE not in values
