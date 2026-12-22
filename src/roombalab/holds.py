"""Holds: ranges of the raw log that retention must keep, for example a run used as evidence.

Used by: roombalab.server (GET/POST /api/holds, POST /api/holds/{seq}/release), roombalab.retention (ranges).
Uses: roombalab.db.

A hold is itself a chained row of the raw log ("hold:add", then "hold:release"), not a separate table: who reads the
log sees when a range was protected, why, and when that ended.
"""

import json
import sqlite3

from roombalab.db import OWN_SOURCE_NAME, append_raw, read_connection
from roombalab.parser import parse_and_store

ADD_OPERATION_NAME = "hold:add"
RELEASE_OPERATION_NAME = "hold:release"


def active(conn: sqlite3.Connection) -> list[dict]:
    """Holds not released yet, oldest first. `seq` identifies the hold."""
    held: dict[int, dict] = {}
    for r in conn.execute(
        "SELECT seq, received_at, operation, raw_payload FROM raw_messages WHERE source=? AND operation IN (?,?) ORDER BY seq",
        (OWN_SOURCE_NAME, ADD_OPERATION_NAME, RELEASE_OPERATION_NAME),
    ):
        body = json.loads(r["raw_payload"])
        if r["operation"] == ADD_OPERATION_NAME:
            held[r["seq"]] = {"seq": r["seq"], "at": r["received_at"], **body}
        else:
            held.pop(body["hold_seq"], None)
    return list(held.values())


def list_active() -> list[dict]:
    with read_connection() as conn:
        return active(conn)


def _record(operation: str, body: dict) -> int:
    raw_id = append_raw(OWN_SOURCE_NAME, operation, body, "local")
    parse_and_store(raw_id, body)
    return raw_id


def add_run(run: dict, reason: str) -> None:
    """Protect every message of a finished run. Its results are copied into the hold: the outcome also depends on
    counters received outside the run, which stay subject to retention."""
    leg = run["return_to_dock"]
    last = (leg or run)["end"]
    _record(ADD_OPERATION_NAME, {
        "first_seq": run["start"]["seq"], "last_seq": last["seq"], "reason": reason, "run_id": run["id"],
        "measured": run["measured"], "derived": run["derived"],
    })


def release(hold_seq: int) -> None:
    _record(RELEASE_OPERATION_NAME, {"hold_seq": hold_seq})
