"""Chain anchors: the last (seq, chain value) of the raw log, written OUTSIDE the database.

Used by: roombalab.db (newest_seq), roombalab.snapshot and roombalab.retention (append), roombalab.integrity (load).
Uses: roombalab.config (ANCHOR_FILE), roombalab.files.

WHY: the hash chain alone proves only that the rows present link to each other. Whoever can write to the database can
delete the last rows, or change a row and recompute every later hash, and the result still verifies. An anchor says
which chain value a given seq had at a given time. The file is append-only, one JSON object per line, so an older copy
kept on another machine must be the exact beginning of the current file: that copy is what makes the anchors
trustworthy, since this file is as writable as the database.
"""

import json
import logging
import os
import threading

from roombalab import config
from roombalab.files import flush_folder

_LOG = logging.getLogger(__name__)
_LOCK = threading.Lock()
_newest_seq: int | None = None  # highest anchored seq; None until the file has been read


def load() -> tuple[list[dict], int]:
    """(anchors in file order, number of unreadable lines). A power cut can leave one incomplete line."""
    try:
        lines = config.ANCHOR_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return [], 0
    out, unreadable = [], 0
    for line in lines:
        try:
            a = json.loads(line)
            out.append({"seq": int(a["seq"]), "chain_sha256": str(a["chain_sha256"]), "at": a.get("at"), "reason": a.get("reason")})
        except (ValueError, KeyError, TypeError):
            unreadable += 1
    if unreadable:
        _LOG.warning(f"{unreadable} unreadable line(s) in {config.ANCHOR_FILE.name}")
    return out, unreadable


def newest_seq() -> int:
    """Highest anchored seq (0 without anchors). New rows are numbered above it, so a seq is never used twice."""
    global _newest_seq
    if _newest_seq is None:
        _newest_seq = max((a["seq"] for a in load()[0]), default=0)
    return _newest_seq


def append(seq: int, chain_sha256: str, at: str, reason: str) -> None:
    global _newest_seq
    line = json.dumps({"app": "roombalab", "seq": seq, "chain_sha256": chain_sha256, "at": at, "reason": reason})
    with _LOCK:
        path = config.ANCHOR_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        created = not path.exists()
        with path.open("a+b") as f:
            if f.tell():
                # A line cut short by a power cut must not swallow this one.
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    f.write(b"\n")
            f.write(line.encode("utf-8") + b"\n")
            f.flush()
            os.fsync(f.fileno())
        if created:
            flush_folder(path.parent)
        _newest_seq = max(newest_seq(), seq)
