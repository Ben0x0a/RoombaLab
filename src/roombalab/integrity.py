"""Verification of the raw log: payload hashes, hash chain, recorded deletions, outside anchors, archives.

Used by: roombalab.server (GET /api/verify, start-up), and by hand: python -m roombalab.integrity [--archives].
Uses: roombalab.db, roombalab.anchors, roombalab.files, roombalab.retention (deletion records, archive reading).
"""

import argparse
import bisect
import json
import logging
import sqlite3
import sys

from roombalab import anchors, config
from roombalab.db import (
    CHAIN_VERSION,
    OWN_SOURCE_NAME,
    chain_value,
    db,
    insert_raw,
    read_connection,
    sha,
    write_transaction,
)
from roombalab.files import sha256_file
from roombalab.retention import RETENTION_OPERATION_NAME, read_archive

UPGRADE_OPERATION_NAME = "chain:upgrade"
MAX_LISTED_BREAKS = 50


def record_formula_change() -> None:
    """Chain one event when a database written with an older formula gets its first row with the current one.

    From that event on, received_at and transport are covered; for the rows before it they are not.
    """
    last = db.execute("SELECT seq, chain_sha256, chain_version FROM raw_messages ORDER BY seq DESC LIMIT 1").fetchone()
    if last is None or last["chain_version"] == CHAIN_VERSION:
        return
    event = {"from_version": last["chain_version"], "to_version": CHAIN_VERSION, "last_seq": last["seq"],
             "last_chain_sha256": last["chain_sha256"]}
    with write_transaction(db):
        insert_raw(db, OWN_SOURCE_NAME, UPGRADE_OPERATION_NAME, event, "local", parse_status="internal")


def _deletion_records(conn: sqlite3.Connection) -> list[dict]:
    out = []
    for (payload,) in conn.execute(
        "SELECT raw_payload FROM raw_messages WHERE source=? AND operation=? ORDER BY seq", (OWN_SOURCE_NAME, RETENTION_OPERATION_NAME)
    ):
        try:
            record = json.loads(payload)
            record["deleted_seq_ranges"] = [(int(a), int(b)) for a, b in record["deleted_seq_ranges"]]
        except (ValueError, KeyError, TypeError):
            continue  # a malformed record covers nothing, so any gap it claims is still reported
        out.append(record)
    return out


def _merged(ranges: list[tuple[int, int]]) -> list[list[int]]:
    merged: list[list[int]] = []
    for a, b in sorted(ranges):
        if merged and a <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


def _covered(merged: list[list[int]], a: int, b: int) -> bool:
    i = bisect.bisect_right(merged, [a, float("inf")]) - 1
    return i >= 0 and merged[i][0] <= a and b <= merged[i][1]


def _check_archives(records: list[dict], anchored: list[dict]) -> tuple[dict, dict[int, str | None], list[dict]]:
    """Re-read every archive: (summary, chain value each deleted range followed, breaks).

    The records are chained, so an archive whose SHA-256 matches its record is the one written at the time.
    """
    breaks, followed, wanted = [], {}, {}
    for a in anchored:
        wanted.setdefault(a["seq"], []).append(a)
    checked = 0
    for record in records:
        path = config.ARCHIVE_DIR / str(record.get("archive_file"))
        first_seq = record["deleted_seq_ranges"][0][0]
        if not path.is_file():
            breaks.append({"seq": first_seq, "reason": f"archive {path.name} is missing"})
            continue
        if sha256_file(path) != record.get("archive_sha256"):
            breaks.append({"seq": first_seq, "reason": f"archive {path.name} was modified (SHA-256 differs from its record)"})
            continue
        firsts = {a for a, _ in record["deleted_seq_ranges"]}
        for row in read_archive(path):
            if row["seq"] in firsts:
                followed[row["seq"]] = row["previous_chain_sha256"]
            for a in wanted.get(row["seq"], ()):
                if a["chain_sha256"] != row["chain_sha256"]:
                    breaks.append({"seq": row["seq"], "reason": f"archived row differs from the anchor of {a['at']}"})
        checked += 1
    return {"checked": checked, "expected": len(records)}, followed, breaks


def _row_problem(r: sqlite3.Row, prev: sqlite3.Row | None, consecutive: bool) -> str | None:
    if consecutive and r["previous_chain_sha256"] != (prev["chain_sha256"] if prev else None):
        return "previous_chain_sha256 does not match the previous row"
    if r["raw_sha256"] != sha(r["raw_payload"]):
        return "raw_sha256 does not match the payload (payload modified)"
    if prev and r["chain_version"] < prev["chain_version"]:
        # Without this, a row could be passed off as an old one, whose time and transport are not covered.
        return "older chain formula after a newer one"
    if r["chain_version"] not in range(1, CHAIN_VERSION + 1):
        return f"unknown chain formula version {r['chain_version']} (written by a newer RoombaLab?)"
    if r["chain_sha256"] != chain_value(r["chain_version"], r["previous_chain_sha256"], r["seq"], r["received_at"], r["source"],
                                        r["operation"], r["transport"], r["raw_payload"]):
        return "chain_sha256 does not match (seq, source, operation, payload, time or transport modified)"
    return None


def verify_chain(archives: bool = False) -> dict:
    """Recompute every hash in seq order, and compare the log with what is recorded outside its own chain.

    - Each row is checked against its own stored previous_chain_sha256, and consecutive rows must link.
    - A gap in seq is accepted only when a retention record lists exactly those seqs as deleted. The row before a
      deleted range must still have the chain value that range followed: without that, a row left alone between two
      deletions could be rewritten.
    - Every anchor (roombalab.anchors) must still match: this is what reveals deleted last rows, or a chain recomputed
      after a change.
    - With `archives`, the archive files are read too. Records written before 0.3 do not hold the chain values around
      their ranges; the archives provide them.
    `break_at_seq` and `checked` describe the FIRST break; `breaks` lists the others.
    """
    # Before the database: an anchor written in between would point past the end of the rows being read.
    anchored, unreadable = anchors.load()
    with read_connection() as conn:
        records = _deletion_records(conn)
        ranges = [r for record in records for r in record["deleted_seq_ranges"]]
        merged = _merged(ranges)
        followed: dict[int, str | None] = {}
        for record in records:
            values = record.get("range_previous_chain_sha256", [])
            followed.update({a: value for (a, _), value in zip(record["deleted_seq_ranges"], values, strict=False)})
        breaks: list[dict] = []
        archive_summary = None
        if archives:
            archive_summary, from_archives, breaks = _check_archives(records, anchored)
            followed = {**from_archives, **followed}
        by_seq: dict[int, list[dict]] = {}
        for a in anchored:
            by_seq.setdefault(a["seq"], []).append(a)
        starts = {a for a, _ in ranges}
        prev, checked, total, gaps, unchecked_edges, anchors_matched = None, None, 0, 0, 0, 0

        def report(seq: int, reason: str) -> None:
            nonlocal checked
            if checked is None:
                checked = total
            breaks.append({"seq": seq, "reason": reason})

        for r in conn.execute(
            """SELECT seq,received_at,source,operation,transport,raw_payload,raw_sha256,previous_chain_sha256,chain_sha256,
               chain_version FROM raw_messages ORDER BY seq"""
        ):
            expected = prev["seq"] + 1 if prev else 1
            consecutive = r["seq"] == expected
            if not consecutive:
                if _covered(merged, expected, r["seq"] - 1):
                    gaps += 1
                else:
                    report(r["seq"], f"rows seq {expected}–{r['seq'] - 1} are missing and not recorded as deleted by retention")
            if prev and expected in starts and not consecutive:
                if expected not in followed:
                    unchecked_edges += 1
                elif followed[expected] != prev["chain_sha256"]:
                    report(prev["seq"], "chain value differs from the one recorded when the next rows were deleted (row rewritten)")
            if problem := _row_problem(r, prev, consecutive):
                report(r["seq"], problem)
            for a in by_seq.pop(r["seq"], ()):
                if a["chain_sha256"] == r["chain_sha256"]:
                    anchors_matched += 1
                else:
                    report(r["seq"], f"chain value differs from the anchor of {a['at']} (log rewritten since)")
            prev = r
            total += 1
    last_seq = prev["seq"] if prev else 0
    lost = sorted(seq for seq in by_seq if seq > last_seq)
    if lost:
        report(last_seq + 1, f"the log ends at seq {last_seq}, but seq {lost[-1]} was anchored: the last rows are missing")
    result = {
        "ok": not breaks, "checked": total if checked is None else checked, "recorded_gaps": gaps,
        "unchecked_edges": unchecked_edges, "last_seq": last_seq, "last_chain_sha256": prev["chain_sha256"] if prev else None,
        "anchors": {"matched": anchors_matched, "deleted_rows": sum(len(v) for seq, v in by_seq.items() if seq <= last_seq),
                    "unreadable": unreadable, "newest_seq": max((a["seq"] for a in anchored), default=None)},
        "archives": archive_summary,
    }
    if breaks:
        breaks.sort(key=lambda b: b["seq"])
        result |= {"break_at_seq": breaks[0]["seq"], "reason": breaks[0]["reason"], "break_count": len(breaks), "breaks": breaks[:MAX_LISTED_BREAKS]}
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify the raw log and print the result as JSON (exit code 1 on a break).")
    parser.add_argument("--archives", action="store_true", help="also read every archive file")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    result = verify_chain(archives=args.archives)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    sys.exit(0 if result["ok"] else 1)


if __name__ == "__main__":
    main()
