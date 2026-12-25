"""Data size, and retention of old raw data: archive, check the archive, delete, record the deletion.

Used by: roombalab.server (periodic task, GET /api/storage, /api/storage/history, POST /api/retention), roombalab.integrity
(RETENTION_OPERATION_NAME, archive reading).
Uses: roombalab.config, roombalab.db, roombalab.files, roombalab.anchors, roombalab.holds.

Rules:
- trigger when the DATABASE is larger than MAX_DB_GB, and delete until it is back under TARGET_SHARE of it. The disk is
  only a warning: when other programs fill it, deleting this lab's data would destroy it without solving anything;
- delete the oldest Wi-Fi signal messages first (most of the rows, least value), then the oldest of the rest;
- never touch data younger than RETENTION_MIN_DAYS, held ranges (roombalab.holds), RoombaLab's own records, or the
  messages behind the values the dashboard shows as current;
- archive every deleted raw row to a compressed JSONL file (with SHA-256), flushed to disk and read back, before
  deleting it;
- delete the rows and record the deletion in the raw log (operation "retention:prune") in ONE transaction. The record
  lists the exact seq ranges and the chain value each one followed, so integrity.verify_chain can tell a recorded
  deletion from a missing row, and still check the rows left between two deletions.

No VACUUM: it locks the database for its whole duration, and messages would be lost meanwhile. Freed pages are reused
for new messages, so the file stops growing near the limit instead of shrinking.
"""

import gzip
import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

from roombalab import anchors, config, holds
from roombalab.db import (
    OWN_SOURCE_NAME,
    insert_raw,
    now_iso,
    read_connection,
    to_iso,
    write_connection,
    write_transaction,
)
from roombalab.files import publish_with_sha256, sha256_file

_LOG = logging.getLogger(__name__)
_LOCK = threading.Lock()  # the periodic check and the button must not archive the same rows twice
RETENTION_OPERATION_NAME = "retention:prune"
# Deletion tiers, tried in order: (name, SQL condition on raw_messages).
# The 960 publishes BOTH Wi-Fi signal and, during a run, its pose (1 per second) on the topic named "wifistat",
# so the first tier selects by content: messages whose only reported field is "signal". Matching the topic alone
# would delete the trajectories first.
SIGNAL_ONLY_SQL = (
    "operation = 'mqtt:wifistat' AND json_valid(raw_payload)"
    " AND json_extract(raw_payload, '$.state.reported.signal') IS NOT NULL"
    " AND (SELECT COUNT(*) FROM json_each(raw_payload, '$.state.reported')) = 1"
)
TIERS = (("wifi-signal", SIGNAL_ONLY_SQL), ("all", "1"))
# Rows per archive file and per transaction. The collector waits while a batch is being deleted, so it stays small.
BATCH_ROWS = 5000
PAUSE_BETWEEN_BATCHES_SECONDS = 0.2  # lets the collector store what arrived meanwhile
# Going a little below the limit avoids a small clean-up at every check.
TARGET_SHARE = 0.9


class RetentionBusy(RuntimeError):
    """A clean-up is already running."""


def disk_usage() -> dict[str, dict]:
    out = {}
    for label, path in config.WATCHED_DISKS.items():
        s = os.statvfs(path)
        total, free = s.f_blocks * s.f_frsize, s.f_bavail * s.f_frsize
        out[label] = {"total_bytes": total, "free_bytes": free, "used_pct": round(100 * (1 - free / total), 1)}
    return out


def disk_warnings(usage: dict) -> list[str]:
    return [f"{label} is {d['used_pct']} % full" for label, d in usage.items() if d["used_pct"] >= config.DISK_THRESHOLD_PCT]


def data_bytes(conn: sqlite3.Connection) -> int:
    """Bytes of the database holding data: free pages, left by deletions, are not counted."""
    pages, free, size = (conn.execute(f"PRAGMA {name}").fetchone()[0] for name in ("page_count", "freelist_count", "page_size"))
    return (pages - free) * size


def seq_ranges(seqs: list[int]) -> list[list[int]]:
    """[1,2,3,7,8] -> [[1,3],[7,8]]: compact, exact list of deleted seqs."""
    out: list[list[int]] = []
    for s in sorted(seqs):
        if out and s == out[-1][1] + 1:
            out[-1][1] = s
        else:
            out.append([s, s])
    return out


def read_archive(path: Path) -> Iterator[dict]:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            yield json.loads(line)


def _archive(batch: list[dict]) -> tuple[Path, str]:
    """Write the full raw rows to a gzip JSONL file and its .sha256, both flushed to disk; return (path, sha)."""
    config.ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    stamp = now_iso().replace(":", "").replace("-", "").split(".")[0]
    name = f"roombalab-archive-seq{batch[0]['seq']}-{batch[-1]['seq']}-{stamp}Z.jsonl.gz"
    dest = config.ARCHIVE_DIR / name
    tmp = dest.with_name(name + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        for r in batch:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return dest, publish_with_sha256(tmp, dest)


def _check_archive(path: Path, digest: str, batch: list[dict]) -> None:
    """Raise unless the file on disk holds exactly these rows: it is about to become their only copy."""
    if sha256_file(path) != digest or list(read_archive(path)) != batch:
        raise RuntimeError(f"Archive {path.name} does not match the rows it should hold; nothing was deleted")


def _outside(held: list[dict]) -> tuple[str, list[int]]:
    """SQL condition and its values leaving out the held ranges."""
    return "".join(" AND seq NOT BETWEEN ? AND ?" for _ in held), [v for h in held for v in (h["first_seq"], h["last_seq"])]


def _next_batch(conn: sqlite3.Connection, condition: str, after_seq: int, before_seq: int) -> list[dict]:
    outside, bounds = _outside(holds.active(conn))
    return [dict(r) for r in conn.execute(
        f"""SELECT * FROM raw_messages WHERE seq > ? AND seq < ? AND source != ?
            AND id NOT IN (SELECT raw_message_id FROM latest_observations) AND {condition}{outside} ORDER BY seq LIMIT ?""",
        (after_seq, before_seq, OWN_SOURCE_NAME, *bounds, BATCH_ROWS),
    )]


def _delete_and_record(conn: sqlite3.Connection, batch: list[dict], record: dict) -> bool:
    """Delete the rows, everything derived from them, and append the record, all or nothing.

    Returns False, without deleting anything, when one of the rows was put on hold since the batch was read.
    """
    first_seqs = {a for a, _ in record["deleted_seq_ranges"]}
    record = {**record, "range_previous_chain_sha256": [r["previous_chain_sha256"] for r in batch if r["seq"] in first_seqs]}
    with write_transaction(conn):
        held = holds.active(conn)
        if any(h["first_seq"] <= r["seq"] <= h["last_seq"] for r in batch for h in held):
            return False
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS prune_ids(id INTEGER PRIMARY KEY)")
        conn.execute("DELETE FROM prune_ids")
        conn.executemany("INSERT INTO prune_ids(id) VALUES(?)", [(r["id"],) for r in batch])
        for table in ("observations", "positions", "parsed_messages"):
            conn.execute(f"DELETE FROM {table} WHERE raw_message_id IN (SELECT id FROM prune_ids)")
        conn.execute("UPDATE commands SET result_raw_message_id=NULL WHERE result_raw_message_id IN (SELECT id FROM prune_ids)")
        conn.execute("DELETE FROM raw_messages WHERE id IN (SELECT id FROM prune_ids)")
        # Not parsed: its long range lists would be stored three times.
        insert_raw(conn, OWN_SOURCE_NAME, RETENTION_OPERATION_NAME, record, "local", parse_status="internal")
    return True


def _first_recent_seq(conn: sqlite3.Connection, cutoff: str) -> int | None:
    """Everything from the first message received after `cutoff` is kept, whatever its own date.

    WHY by position: a message stamped while the clock was wrong looks old, but it was received among recent ones.
    """
    return conn.execute("SELECT MIN(seq) FROM raw_messages WHERE received_at >= ? AND source != ?", (cutoff, OWN_SOURCE_NAME)).fetchone()[0]


def check_and_prune() -> dict:
    """Check the size; when the database is over its limit, archive and delete old raw data until it is under it."""
    if not _LOCK.acquire(blocking=False):
        raise RetentionBusy("A clean-up is already running")
    try:
        with write_connection() as conn:
            return _check_and_prune(conn)
    finally:
        _LOCK.release()


def _check_and_prune(conn: sqlite3.Connection) -> dict:
    usage = disk_usage()
    _sample(conn, usage)
    size = data_bytes(conn)
    result = {"checked_at": now_iso(), "max_db_bytes": config.MAX_DB_BYTES, "db_bytes_before": size, "deleted_rows": 0,
              "archives": [], "disk_warnings": disk_warnings(usage), "within_limit": size <= config.MAX_DB_BYTES}
    limit = f"{config.MAX_DB_BYTES / 1e9:g} GB"
    if result["within_limit"]:
        return {**result, "message": f"The database is within its limit of {limit}; nothing deleted."}
    cutoff = to_iso(datetime.now(timezone.utc) - timedelta(days=config.RETENTION_MIN_DAYS))
    before_seq = _first_recent_seq(conn, cutoff)
    if before_seq is None:
        # Either nothing was received for that long, or the clock is far ahead: in both cases "old" means nothing.
        return {**result, "message": f"The newest message is older than {config.RETENTION_MIN_DAYS:g} days: is the clock "
                                     "right, and the robot connected? Nothing deleted."}
    for tier, condition in TIERS:
        after_seq = 0
        while data_bytes(conn) > config.MAX_DB_BYTES * TARGET_SHARE:
            batch = _next_batch(conn, condition, after_seq, before_seq)
            if not batch:
                break
            path, digest = _archive(batch)
            _check_archive(path, digest, batch)
            record = {
                "tier": tier, "rows": len(batch), "older_than": cutoff, "deleted_seq_ranges": seq_ranges([r["seq"] for r in batch]),
                "archive_file": path.name, "archive_sha256": digest, "db_bytes_before": size, "max_db_bytes": config.MAX_DB_BYTES,
            }
            if not _delete_and_record(conn, batch, record):
                continue  # read again without the rows now on hold; the unused archive is harmless
            head = conn.execute("SELECT seq, chain_sha256 FROM raw_messages ORDER BY seq DESC LIMIT 1").fetchone()
            anchors.append(head["seq"], head["chain_sha256"], now_iso(), "retention")
            after_seq = batch[-1]["seq"]
            result["deleted_rows"] += len(batch)
            result["archives"].append(path.name)
            _LOG.warning(f"Retention: archived and deleted {len(batch)} rows ({tier}) to {path.name}")
            time.sleep(PAUSE_BETWEEN_BATCHES_SECONDS)
    after = data_bytes(conn)
    result |= {"db_bytes_after": after, "within_limit": after <= config.MAX_DB_BYTES}
    if result["within_limit"]:
        result["message"] = f"Deleted {result['deleted_rows']} rows; the database is back within its limit of {limit}."
    else:
        result["message"] = (
            f"Still {after / 1e9:.2f} GB for a limit of {limit} after deleting {result['deleted_rows']} rows: what is left is "
            f"younger than {config.RETENTION_MIN_DAYS:g} days, on hold, or needed. Raise MAX_DB_GB or release holds."
        )
        _LOG.warning(f"Retention: {result['message']}")
    return result


def storage_status() -> dict:
    usage = disk_usage()
    with read_connection() as conn:
        last = conn.execute(
            "SELECT received_at, raw_payload FROM raw_messages WHERE source=? AND operation=? ORDER BY seq DESC LIMIT 1",
            (OWN_SOURCE_NAME, RETENTION_OPERATION_NAME),
        ).fetchone()
        db_bytes, held = data_bytes(conn), len(holds.active(conn))
    last_prune = None
    if last:
        record = json.loads(last["raw_payload"])
        last_prune = {"at": last["received_at"], **{k: record.get(k) for k in ("tier", "rows", "archive_file")}}
    archives = config.ARCHIVE_DIR.glob("*.jsonl.gz") if config.ARCHIVE_DIR.is_dir() else ()
    return {
        "usage": usage, "threshold_pct": config.DISK_THRESHOLD_PCT, "min_days": config.RETENTION_MIN_DAYS,
        "db_bytes": db_bytes, "max_db_bytes": config.MAX_DB_BYTES, "archive_bytes": sum(p.stat().st_size for p in archives),
        "holds": held, "last_prune": last_prune,
    }


def _sample(conn: sqlite3.Connection, usage: dict) -> None:
    """Record the database size now (one row per retention check: at start-up, then every RETENTION_CHECK_HOURS)."""
    conn.execute(
        "INSERT INTO storage_samples(sampled_at, db_bytes, raw_rows, usage_json) VALUES(?,?,?,?)",
        (now_iso(), data_bytes(conn), conn.execute("SELECT COUNT(*) FROM raw_messages").fetchone()[0], json.dumps(usage)),
    )


def _parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def storage_history() -> dict:
    """Size samples, raw data received per day, and a DERIVED growth rate with the method that produced it.

    Growth is taken from the size samples of the last 7 days when they span at least a day; before that it is
    estimated from the raw data received per day, scaled by the database's bytes per raw-payload byte.
    """
    with read_connection() as conn:
        samples = [dict(r) for r in conn.execute("SELECT sampled_at, db_bytes, raw_rows FROM storage_samples ORDER BY id DESC LIMIT 400")][::-1]
        daily = [dict(r) for r in conn.execute(
            "SELECT substr(received_at,1,10) AS day, COUNT(*) AS messages, SUM(length(raw_payload)) AS payload_bytes "
            "FROM raw_messages GROUP BY day ORDER BY day DESC LIMIT 90"
        )][::-1]
        raw_rows, total_payload = conn.execute("SELECT COUNT(*), SUM(length(raw_payload)) FROM raw_messages").fetchone()
        now_bytes = data_bytes(conn)
    growth = _measured_growth(samples)
    if growth is None and total_payload:
        full_days = daily[1:-1] or daily  # first and last day are usually partial
        per_day = sum(d["payload_bytes"] for d in full_days) / len(full_days)
        ratio = now_bytes / total_payload
        growth = {"bytes_per_day": round(per_day * ratio),
                  "method": f"estimate: raw data per day × {ratio:.1f} (database bytes per raw-payload byte); size samples need a day of history"}
    days_to_limit = None
    if growth and growth["bytes_per_day"] > 0:
        days_to_limit = max(0, round((config.MAX_DB_BYTES - now_bytes) / growth["bytes_per_day"]))
    return {"db_bytes": now_bytes, "max_db_bytes": config.MAX_DB_BYTES, "raw_rows": raw_rows, "samples": samples, "daily": daily,
            "growth": growth, "days_to_limit": days_to_limit}


def _measured_growth(samples: list[dict]) -> dict | None:
    recent = [s for s in samples if _parse_iso(s["sampled_at"]) >= datetime.now(timezone.utc) - timedelta(days=7)]
    if len(recent) < 2:
        return None
    span = (_parse_iso(recent[-1]["sampled_at"]) - _parse_iso(recent[0]["sampled_at"])).total_seconds() / 86400
    if span < 1:
        return None
    return {"bytes_per_day": round((recent[-1]["db_bytes"] - recent[0]["db_bytes"]) / span),
            "method": f"database size samples over the last {span:.1f} days"}
