"""SQLite data store: schema, connections, append-only raw journal and its SHA-256 hash chain.

Used by: every module that reads or writes data.
Uses: roombalab.config (DB_PATH, DB_LOCK_WAIT_SECONDS, REQUIRE_EXISTING_DATABASE), roombalab.anchors (newest_seq).

Connections:
- `db`: the collector's connection, used from the event loop only;
- read_connection() / rows(): one short-lived read-only connection per query or job, usable from any thread;
- write_connection(): for a job that writes from a worker thread (roombalab.retention).
WHY several: a long query on the collector's own connection would hold up the reading of the robot's messages. In WAL
mode a reader never blocks a writer.

Chain formula versions (raw_messages.chain_version), all computed by chain_value():
1. RoombaLab 0.1 and 0.2: sha256(previous|seq|source|operation|payload). Rows written then keep verifying.
2. Since 0.3: also covers received_at and transport, so a changed time or origin is detected.
"""

import contextlib
import hashlib
import json
import logging
import sqlite3
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from roombalab import anchors, config

_LOG = logging.getLogger(__name__)
CHAIN_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_messages(
 id INTEGER PRIMARY KEY, seq INTEGER UNIQUE NOT NULL, received_at TEXT NOT NULL,
 source TEXT NOT NULL, operation TEXT, transport TEXT, raw_payload TEXT NOT NULL,
 raw_sha256 TEXT NOT NULL, previous_chain_sha256 TEXT, chain_sha256 TEXT NOT NULL,
 parse_status TEXT NOT NULL DEFAULT 'pending', parse_error TEXT,
 chain_version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS parsed_messages(
 id INTEGER PRIMARY KEY, raw_message_id INTEGER NOT NULL, parser_version TEXT NOT NULL,
 parsed_at TEXT NOT NULL, parsed_json TEXT NOT NULL,
 FOREIGN KEY(raw_message_id) REFERENCES raw_messages(id)
);
CREATE TABLE IF NOT EXISTS observations(
 id INTEGER PRIMARY KEY, raw_message_id INTEGER NOT NULL, observed_at TEXT NOT NULL,
 path TEXT NOT NULL, value_json TEXT, value_type TEXT, interpretation TEXT,
 FOREIGN KEY(raw_message_id) REFERENCES raw_messages(id)
);
CREATE TABLE IF NOT EXISTS positions(
 id INTEGER PRIMARY KEY, raw_message_id INTEGER NOT NULL, observed_at TEXT NOT NULL,
 x REAL, y REAL, theta REAL, x_path TEXT, y_path TEXT, theta_path TEXT,
 FOREIGN KEY(raw_message_id) REFERENCES raw_messages(id)
);
CREATE TABLE IF NOT EXISTS commands(
 id INTEGER PRIMARY KEY, issued_at TEXT NOT NULL, command TEXT NOT NULL,
 request_json TEXT, result_raw_message_id INTEGER, ok INTEGER, error TEXT
);
CREATE TABLE IF NOT EXISTS parser_errors(
 id INTEGER PRIMARY KEY, raw_message_id INTEGER, occurred_at TEXT NOT NULL,
 stage TEXT NOT NULL, error TEXT NOT NULL
);
-- Operational, not robot data: database size sampled by roombalab.retention, for the growth chart.
CREATE TABLE IF NOT EXISTS storage_samples(
 id INTEGER PRIMARY KEY, sampled_at TEXT NOT NULL, db_bytes INTEGER NOT NULL,
 raw_rows INTEGER NOT NULL, usage_json TEXT
);
-- Derived (rebuildable): latest robot-reported value per path, so the UI does not scan all observations.
CREATE TABLE IF NOT EXISTS latest_observations(
 path TEXT PRIMARY KEY, raw_message_id INTEGER NOT NULL, observed_at TEXT NOT NULL,
 value_json TEXT, value_type TEXT, interpretation TEXT,
 FOREIGN KEY(raw_message_id) REFERENCES raw_messages(id)
);
CREATE INDEX IF NOT EXISTS idx_raw_time ON raw_messages(received_at);
CREATE INDEX IF NOT EXISTS idx_obs_path ON observations(path);
CREATE INDEX IF NOT EXISTS idx_pos_time ON positions(observed_at);
-- Lookups and deletions by source message (transformation view, retention).
CREATE INDEX IF NOT EXISTS idx_obs_raw ON observations(raw_message_id);
CREATE INDEX IF NOT EXISTS idx_parsed_raw ON parsed_messages(raw_message_id);
CREATE INDEX IF NOT EXISTS idx_pos_raw ON positions(raw_message_id);
"""
# Only values the robot itself reported are "latest state"; connection events and roombapy cache
# copies (cache:*) are journalled too but use other paths. Used by roombalab.parser.
ROBOT_STATE_PREFIX = "state.reported."
# Transport of rows copied from roombapy's accumulated state: not messages the robot sent at that time.
# Used by roombalab.robot (writes them), .parser, .runs and .server (leave their pose out).
CACHE_TRANSPORT_NAME = "roombapy-cache"
# Source of the rows RoombaLab writes about itself (deletions, holds, start and stop). Retention never deletes them.
OWN_SOURCE_NAME = "roombalab"

BACKFILL_LATEST = f"""
INSERT INTO latest_observations(path,raw_message_id,observed_at,value_json,value_type,interpretation)
SELECT path,raw_message_id,observed_at,value_json,value_type,interpretation FROM observations
WHERE id IN (SELECT MAX(id) FROM observations WHERE path LIKE '{ROBOT_STATE_PREFIX}%' GROUP BY path)
"""


def _open(path: Path) -> sqlite3.Connection:
    """Open an EXISTING database (mode=rw never creates one).

    check_same_thread=False: a connection may be opened on one thread and used on another (test client, streamed
    export). Each one is still used by a single task at a time.
    """
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=rw", uri=True, isolation_level=None,
                           check_same_thread=False, timeout=config.DB_LOCK_WAIT_SECONDS)
    conn.row_factory = sqlite3.Row
    # FULL: a committed row survives a power cut, which retention relies on when it deletes archived rows.
    conn.execute("PRAGMA synchronous = FULL")
    return conn


def _traces_of_earlier_data() -> list[str]:
    """Files that only exist when a database was already in use here."""
    archives = config.ARCHIVE_DIR.glob("*.jsonl.gz") if config.ARCHIVE_DIR.is_dir() else ()
    candidates = [config.ANCHOR_FILE, *config.SNAPSHOT_DIR.glob("*.sqlite"), *archives]
    return [p.name for p in candidates if p.exists()]


def _create(path: Path) -> None:
    """Create an empty database file, or refuse when data is expected.

    WHY refuse: with a disk that is not mounted, or a wrong path, an empty database would silently start a second log
    at seq 1, and the real one would stop growing with nothing to show it.
    """
    if config.REQUIRE_EXISTING_DATABASE:
        raise RuntimeError(f"No database at {path}, and REQUIRE_EXISTING_DATABASE is set: is its disk mounted?")
    if traces := _traces_of_earlier_data():
        raise RuntimeError(
            f"No database at {path}, but earlier data exists ({', '.join(traces[:3])}). Restore the database, or move "
            "the data folder away to start a new log."
        )
    try:
        sqlite3.connect(path).close()
        path.touch()  # sqlite3 creates the file at the first write only
    except (sqlite3.OperationalError, OSError) as e:
        raise RuntimeError(f"Cannot create {path} ({e}): the folder must exist and be writable by this user.") from e
    _LOG.warning(f"New, empty database created: {path}")


def connect() -> sqlite3.Connection:
    """Open the live database, create it if allowed, and bring its schema up to date."""
    path = config.DB_PATH
    if not path.exists() or path.stat().st_size == 0:
        _create(path)
    conn = _open(path)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    # Databases written by 0.1 and 0.2: every existing row uses formula 1, which is the column's default.
    if "chain_version" not in {r["name"] for r in conn.execute("PRAGMA table_info(raw_messages)")}:
        conn.execute("ALTER TABLE raw_messages ADD COLUMN chain_version INTEGER NOT NULL DEFAULT 1")
    # Databases created before latest_observations existed: rebuild it once from observations.
    if conn.execute("SELECT NOT EXISTS(SELECT 1 FROM latest_observations)").fetchone()[0]:
        conn.execute(BACKFILL_LATEST)
    return conn


db = connect()


@contextlib.contextmanager
def read_connection() -> Iterator[sqlite3.Connection]:
    """A read-only connection holding one consistent view of the database for the whole block."""
    conn = _open(config.DB_PATH)
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        yield conn
    finally:
        conn.close()


@contextlib.contextmanager
def write_connection() -> Iterator[sqlite3.Connection]:
    conn = _open(config.DB_PATH)
    try:
        yield conn
    finally:
        conn.close()


@contextlib.contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """All or nothing. BEGIN IMMEDIATE takes the write lock before the first read inside the block."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def to_iso(moment: datetime) -> str:
    """UTC timestamp in the same form as JavaScript's toISOString(), used across the schema."""
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def now_iso() -> str:
    return to_iso(datetime.now(timezone.utc))


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def to_raw_text(payload: Any) -> str:
    """Text stored as raw_payload: strings verbatim, anything else as compact JSON (as JSON.stringify did)."""
    if isinstance(payload, str):
        return payload
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def chain_value(version: int, previous: str | None, seq: int, received_at: str, source: str, operation: str | None,
                transport: str | None, raw: str) -> str:
    """Chain value of one row under the given formula version (see the module header)."""
    if version == 1:
        return sha(f"{previous or ''}|{seq}|{source}|{operation or ''}|{raw}")
    if version == 2:
        # A JSON array, not text joined with "|": a separator inside a field cannot move data to its neighbour.
        fields = [2, previous, seq, received_at, source, operation, transport, raw]
        return sha(json.dumps(fields, separators=(",", ":"), ensure_ascii=False))
    raise ValueError(f"unknown chain formula version {version}")


def insert_raw(conn: sqlite3.Connection, source: str, operation: str | None, payload: Any, transport: str,
               parse_status: str = "pending") -> int:
    """Add one raw row at the end of the chain, inside the caller's write_transaction; returns the row id.

    HOW: read the last (seq, chain) pair, then hash the previous chain value together with the new row. WHY the
    caller's transaction: two writers reading the same "last row" would fork the chain, and retention must delete rows
    and record the deletion together.
    """
    assert conn.in_transaction, "Invariant violated: insert_raw outside a transaction could fork the chain"
    raw = to_raw_text(payload)
    prev = conn.execute("SELECT seq, chain_sha256 FROM raw_messages ORDER BY seq DESC LIMIT 1").fetchone()
    prev_chain = prev["chain_sha256"] if prev else None
    last_seq = prev["seq"] if prev else 0
    anchored = anchors.newest_seq()
    if anchored > last_seq:
        # Reusing the numbers would hide that rows are missing: the gap stays, and verification reports it.
        _LOG.error(f"The log ends at seq {last_seq} but seq {anchored} was anchored: rows were lost or deleted")
    seq = max(last_seq, anchored) + 1
    received_at = now_iso()
    chain = chain_value(CHAIN_VERSION, prev_chain, seq, received_at, source, operation, transport, raw)
    cur = conn.execute(
        """INSERT INTO raw_messages(seq,received_at,source,operation,transport,raw_payload,raw_sha256,
           previous_chain_sha256,chain_sha256,parse_status,chain_version) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (seq, received_at, source, operation, transport, raw, sha(raw), prev_chain, chain, parse_status, CHAIN_VERSION),
    )
    return int(cur.lastrowid)


def append_raw(source: str, operation: str | None, payload: Any, transport: str = "mqtt/tls") -> int:
    """Append one raw row through the collector's connection; returns the row id."""
    with write_transaction(db):
        return insert_raw(db, source, operation, payload, transport)


def rows(sql: str, args: tuple = ()) -> list[dict]:
    """Result of one read query, through its own connection."""
    with read_connection() as conn:
        return [dict(r) for r in conn.execute(sql, args)]
