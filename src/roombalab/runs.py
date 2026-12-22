"""Cleaning runs (missions): segmentation from raw observations, per-run positions and CSV export.

Used by: roombalab.server (GET /api/runs, /api/runs/{id}/positions, /api/runs/{id}/export.csv, POST /api/holds).
Uses: roombalab.db, roombalab.config (RUN_SILENCE_SECONDS).

Nothing here is stored: runs are DERIVED on demand from the observations, so changing the rules and
RUN_RULES_VERSION re-segments all past data. Rules (calibrated on a real Roomba 960 run, firmware 2.4.17):
- a segment starts when cleanMissionStatus.cycle leaves "none" and ends when it returns to "none"
  (no end yet = ongoing); a segment whose cycle is "dock" is a docking, any other cycle is a cleaning;
- v2: a docking that follows a cleaning and carries the same run number (nMssn) is that run's return to the
  dock — observed: Stop → cycle "none" (phase "stop"), then Dock → cycle "dock" (phase "hmUsrDock"), nMssn unchanged;
- v3: a run during which the recording was interrupted (collector stopped, connection lost, long silence) lists the
  interruptions. If another run number appears after an interruption, the first run ended unseen during it: the run
  is closed at the last message before the interruption, with end_observed = false, and a new one starts;
- positions are the pose messages received from the start to the end of the return leg, by position in the log, not by
  time, which moves when the clock is corrected (the 960 sends them ~1/s on the topic named "wifistat", separately from
  the mission status). v3: a pose copied from roombapy's accumulated state is not one of them;
- outcome: which bbmssn lifetime counter (nMssnOk / nMssnC / nMssnF) rose between the last value seen before the
  cleaning and the first value seen after it ended (observed: nMssnC 96 -> 97 after a Stop). v3: it must have risen by
  exactly one, and before the next cleaning starts, or the change could belong to another run.
"""

import csv
import io
import itertools
import json
import math
import sqlite3

from roombalab import config
from roombalab.db import CACHE_TRANSPORT_NAME, read_connection

RUN_RULES_VERSION = "3"
MISSION_PREFIX = "state.reported.cleanMissionStatus."
COUNTERS_PREFIX = "state.reported.bbmssn."
OUTCOME_COUNTERS = {"nMssnOk": "completed", "nMssnC": "cancelled", "nMssnF": "failed"}
DOCK_CYCLE_NAME = "dock"
# Path figures of finished runs, by (first seq, last seq, rows still present). The page asks for all runs every few
# seconds, and a finished run only changes when retention deletes some of its rows.
_path_cache: dict[tuple[int, int, int], dict] = {}


def _after_prefix(prefix: str) -> str:
    """First string after every string starting with `prefix`: a range the index on `path` can serve, unlike LIKE."""
    return prefix[:-1] + chr(ord(prefix[-1]) + 1)


def _messages(conn: sqlite3.Connection) -> list[dict]:
    """Mission-status and mission-counter values grouped per raw message, in seq order."""
    out: list[dict] = []
    for o in conn.execute(
        """SELECT o.path, o.value_json, r.id AS raw_id, r.seq, r.received_at
           FROM observations o JOIN raw_messages r ON r.id = o.raw_message_id
           WHERE (o.path >= ? AND o.path < ?) OR (o.path >= ? AND o.path < ?) ORDER BY r.seq, o.id""",
        (MISSION_PREFIX, _after_prefix(MISSION_PREFIX), COUNTERS_PREFIX, _after_prefix(COUNTERS_PREFIX)),
    ):
        if not out or out[-1]["seq"] != o["seq"]:
            out.append({"raw_id": o["raw_id"], "seq": o["seq"], "received_at": o["received_at"], "status": {}, "counters": {}})
        value = json.loads(o["value_json"]) if o["value_json"] is not None else None
        if o["path"].startswith(COUNTERS_PREFIX):
            out[-1]["counters"][o["path"].removeprefix(COUNTERS_PREFIX)] = value
        else:
            out[-1]["status"][o["path"].removeprefix(MISSION_PREFIX)] = value
    return out


def _interruptions(conn: sqlite3.Connection, first_seq: int, last_seq: int) -> list[dict]:
    """Moments between two messages when the lab was not, or perhaps not, recording the robot.

    A silence is only measured between neighbouring seqs: a gap left by retention is not a silence.
    """
    out = []
    for r in conn.execute(
        """SELECT * FROM (
             SELECT id, seq, received_at, operation, LAG(seq) OVER w AS prev_seq,
                    (julianday(received_at) - julianday(LAG(received_at) OVER w)) * 86400 AS silence
             FROM raw_messages WHERE seq BETWEEN ? AND ? WINDOW w AS (ORDER BY seq))
           WHERE operation IN ('connection', 'connection_error', 'collector:start', 'collector:stop')
              OR (prev_seq = seq - 1 AND silence > ?) ORDER BY seq""",
        (first_seq, last_seq, config.RUN_SILENCE_SECONDS),
    ):
        long_silence = r["silence"] is not None and r["prev_seq"] == r["seq"] - 1 and r["silence"] > config.RUN_SILENCE_SECONDS
        out.append({"raw_id": r["id"], "seq": r["seq"], "received_at": r["received_at"], "operation": r["operation"],
                    "silence_seconds": round(r["silence"]) if long_silence else None})
    return out


def _unseen_end(conn: sqlite3.Connection, seg: dict, st: dict, seq: int) -> dict | None:
    """The last message of `seg` when this status belongs to ANOTHER run and the recording was interrupted since the
    last status; None while the run goes on.

    WHY both conditions: the robot reports number 0 at the start of a run, then the real one, so a change alone proves
    nothing. WHY not simply the last status: the poses received after it, until the interruption, are this run's.
    """
    known, number = seg["measured"].get("nMssn"), st.get("nMssn")
    if not known or not number or number == known:
        return None
    interruptions = _interruptions(conn, seg["_last"]["seq"], seq)
    if not interruptions:
        return None
    return dict(conn.execute("SELECT id AS raw_id, seq, received_at FROM raw_messages WHERE seq < ? ORDER BY seq DESC LIMIT 1",
                             (interruptions[0]["seq"],)).fetchone())


def _new_segment(point: dict, cycle: str, counters: dict) -> dict:
    return {"id": f"run-{point['seq']}", "kind": "docking" if cycle == DOCK_CYCLE_NAME else "cleaning",
            "start": point, "end": None, "end_observed": False, "return_to_dock": None, "measured": {"cycle": cycle},
            "phases": [], "errors": [], "_last": point, "_counters_before": counters, "_counters_after": None}


def _segments(conn: sqlite3.Connection) -> list[dict]:
    segments: list[dict] = []
    current = None
    waiting: list[dict] = []  # ended segments whose outcome counters have not arrived yet
    counters: dict = {}
    for msg in _messages(conn):
        point = {"raw_id": msg["raw_id"], "seq": msg["seq"], "received_at": msg["received_at"]}
        counters = {**counters, **msg["counters"]}
        st = msg["status"]
        cycle = st.get("cycle")
        if current is not None and (end := _unseen_end(conn, current, st, msg["seq"])):
            current["end"] = end
            waiting.append(current)
            current = None
        if current is None and cycle not in (None, "none"):
            current = _new_segment(point, cycle, counters)
            segments.append(current)
            if current["kind"] == "cleaning":
                waiting = []  # from now on, a counter that rises may be this run's
        if current is not None and st:
            _update_measured(current, st)
            current["_last"] = point
            if cycle == "none":
                current["end"], current["end_observed"] = point, True
                if _outcomes(current["_counters_before"], counters):
                    current["_counters_after"] = counters  # already counted before the end was reported
                else:
                    waiting.append(current)
                current = None
        if msg["counters"]:
            for seg in waiting:  # first counters after a segment ended decide its outcome
                seg["_counters_after"] = counters
            waiting = []
    return segments


def _update_measured(seg: dict, st: dict) -> None:
    m = seg["measured"]
    phase = st.get("phase")
    if phase and (not seg["phases"] or seg["phases"][-1] != phase):
        seg["phases"].append(phase)
    if st.get("nMssn"):
        m["nMssn"] = st["nMssn"]
    if st.get("mssnStrtTm") and "mssnStrtTm" not in m:
        m["mssnStrtTm"] = st["mssnStrtTm"]
    if st.get("initiator") and "initiator" not in m:
        m["initiator"] = st["initiator"]
    for field in ("mssnM", "sqft"):
        if isinstance(st.get(field), (int, float)):
            m[field] = max(m.get(field, 0), st[field])
    if st.get("error") and st["error"] not in seg["errors"]:
        seg["errors"].append(st["error"])


def _segment(conn: sqlite3.Connection) -> list[dict]:
    runs: list[dict] = []
    for seg in _segments(conn):
        prev = runs[-1] if runs else None
        if (seg["kind"] == "docking" and prev and prev["kind"] == "cleaning" and prev["end"] and prev["return_to_dock"] is None
                and seg["measured"].get("nMssn") and seg["measured"].get("nMssn") == prev["measured"].get("nMssn")):
            prev["return_to_dock"] = {"start": seg["start"], "end": seg["end"], "phases": seg["phases"]}
            continue
        runs.append(seg)
    for run in runs:
        run["derived"] = _derive(conn, run)
        for key in ("_last", "_counters_before", "_counters_after"):
            del run[key]
    return runs


def segment() -> list[dict]:
    """All runs, oldest first. `measured` comes from the robot; `derived` holds RoombaLab's computations."""
    with read_connection() as conn:
        return _segment(conn)


def _outcomes(before: dict, after: dict) -> list[str]:
    """Outcomes whose counter rose by exactly one; empty when any rose by more, since several runs then ended."""
    rises = {label: after[key] - before[key] for key, label in OUTCOME_COUNTERS.items()
             if isinstance(after.get(key), int) and isinstance(before.get(key), int)}
    return [label for label, rise in rises.items() if rise == 1] if all(rise in (0, 1) for rise in rises.values()) else []


def _outcome(run: dict) -> str:
    if run["end"] is None:
        return "ongoing"
    if run["kind"] == "docking":
        return "docking only"
    if not run["_counters_after"]:
        return "unknown (no mission counters received between its end and the next run)"
    rose = _outcomes(run["_counters_before"], run["_counters_after"])
    return rose[0] if len(rose) == 1 else "unknown (counters inconclusive)"


def _bounds(run: dict) -> tuple[int, int | None]:
    """First and last seq of a run, return leg included; last is None while it is ongoing."""
    last = (run["return_to_dock"] or run)["end"]
    return run["start"]["seq"], last["seq"] if last else None


def _derive(conn: sqlite3.Connection, run: dict) -> dict:
    first, last = _bounds(run)
    leg = run["return_to_dock"]
    figures = _path_figures(conn, first, last, leg["start"]["seq"] if leg else None)
    return {"rules_version": RUN_RULES_VERSION, "outcome": _outcome(run), **figures}


def _path_figures(conn: sqlite3.Connection, first: int, last: int | None, leg_start: int | None) -> dict:
    key = None
    if last is not None:
        key = (first, last, conn.execute("SELECT COUNT(*) FROM raw_messages WHERE seq BETWEEN ? AND ?", (first, last)).fetchone()[0])
        if key in _path_cache:
            return _path_cache[key]
    pts = _positions(conn, first, last)
    steps = [math.hypot(b["x"] - a["x"], b["y"] - a["y"]) for a, b in itertools.pairwise(pts)]
    end = last if last is not None else conn.execute("SELECT MAX(seq) FROM raw_messages").fetchone()[0]
    figures = {
        "positions": len(pts),
        # Observed on the 960: no pose at all is sent while it drives back to the dock, so this is often 0.
        "return_leg_positions": None if leg_start is None else sum(1 for q in pts if q["seq"] >= leg_start),
        "path_length_reported_units": round(sum(steps)), "first_pose_at": pts[0]["received_at"] if pts else None,
        "last_pose_at": pts[-1]["received_at"] if pts else None, "interruptions": _interruptions(conn, first, end),
    }
    if key:
        _path_cache[key] = figures
    return figures


def _positions(conn: sqlite3.Connection, first: int, last: int | None) -> list[dict]:
    # CROSS JOIN keeps this order: from the run's rows (index on seq) to their positions, never the whole table.
    return [dict(r) for r in conn.execute(
        """SELECT p.x, p.y, p.theta, p.x_path, p.raw_message_id, r.seq, r.received_at, r.raw_sha256
           FROM raw_messages r CROSS JOIN positions p ON p.raw_message_id = r.id
           WHERE r.seq >= ? AND r.seq <= ? AND r.transport IS NOT ? ORDER BY r.seq""",
        (first, last if last is not None else 2**62, CACHE_TRANSPORT_NAME),
    )]


def positions(run: dict) -> list[dict]:
    """Pose messages received from the start to the end of the return leg (until now when ongoing), oldest first."""
    with read_connection() as conn:
        return _positions(conn, *_bounds(run))


def find(run_id: str) -> dict | None:
    return next((r for r in segment() if r["id"] == run_id), None)


def to_csv(run: dict) -> str:
    """One line per position. Coordinates are written exactly as reported: their unit is not confirmed."""
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["run_id", "rules_version", "seq", "raw_message_id", "raw_sha256", "received_at_utc",
                "x_reported", "y_reported", "theta_reported_deg", "step_reported_units_derived"])
    prev = None
    for p in positions(run):
        step = "" if prev is None else round(math.hypot(p["x"] - prev["x"], p["y"] - prev["y"]), 3)
        w.writerow([run["id"], RUN_RULES_VERSION, p["seq"], p["raw_message_id"], p["raw_sha256"], p["received_at"],
                    _num(p["x"]), _num(p["y"]), _num(p["theta"]), step])
        prev = p
    return out.getvalue()


def _num(v):
    """Write integral floats as integers (the robot reports integers; SQLite REAL returns 12.0)."""
    return int(v) if isinstance(v, float) and v.is_integer() else v
