"""Is the lab really recording? Counters kept in memory by the collector and the periodic jobs, and the verdict.

Used by: roombalab.robot and roombalab.parser (note_*), roombalab.server (jobs, GET /api/health, /api/status).
Uses: roombalab.config (HEALTH_*).

WHY: the web page answering, or MQTT being connected, does not show that messages are stored. A full disk, a rejected
login or a collector that ended leave both looking normal. Nothing here is written to the database, since the
database may be what is failing.
"""

import threading
from datetime import datetime, timedelta, timezone
from enum import StrEnum

from roombalab import config


class CollectorState(StrEnum):
    NOT_CONFIGURED = "not configured"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    REJECTED = "credentials rejected"
    ENDED = "ended unexpectedly"


# States in which nothing will be recorded until somebody acts.
NEEDS_ACTION = (CollectorState.NOT_CONFIGURED, CollectorState.REJECTED, CollectorState.ENDED)

_LOCK = threading.Lock()  # jobs report from worker threads
_started_at = datetime.now(timezone.utc)
_last_message_at: datetime | None = None
_last_write_failure_at: datetime | None = None
_write_failures = 0
_parse_failures = 0
_jobs: dict[str, dict] = {}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def reset() -> None:
    """Start counting from now (process start, tests)."""
    global _started_at, _last_message_at, _last_write_failure_at, _write_failures, _parse_failures
    _started_at, _last_message_at, _last_write_failure_at = _now(), None, None
    _write_failures = _parse_failures = 0
    _jobs.clear()


def note_robot_message() -> None:
    global _last_message_at
    _last_message_at = _now()


def note_write_failure() -> None:
    global _last_write_failure_at, _write_failures
    _write_failures += 1
    _last_write_failure_at = _now()


def note_parse_failure() -> None:
    global _parse_failures
    _parse_failures += 1


def note_job(name: str, error: str | None, detail: str | None = None) -> None:
    with _LOCK:
        _jobs[name] = {"at": _now().isoformat(timespec="seconds"), "ok": error is None, "error": error, "detail": detail}


def report(collector: CollectorState) -> dict:
    """The verdict, with one sentence per problem. `ok` is what an outside monitor should alert on."""
    now = _now()
    problems = []
    if collector in NEEDS_ACTION:
        problems.append(f"collector: {collector}")
    # From the start when nothing has arrived yet: a restart gets the same time to receive its first message.
    silent_since = _last_message_at or _started_at
    if now - silent_since > timedelta(minutes=config.HEALTH_SILENCE_MINUTES):
        problems.append(f"no robot message stored for {(now - silent_since).total_seconds() / 60:.0f} minutes")
    if _last_write_failure_at and now - _last_write_failure_at < timedelta(hours=config.HEALTH_FAILURE_HOURS):
        problems.append(f"{_write_failures} message(s) could not be stored since the start")
    with _LOCK:
        jobs = {name: dict(job) for name, job in _jobs.items()}
    problems += [f"{name} failed: {job['error']}" for name, job in jobs.items() if not job["ok"]]
    return {
        "ok": not problems, "problems": problems, "collector": collector,
        "started_at": _started_at.isoformat(timespec="seconds"),
        "last_message_at": _last_message_at.isoformat(timespec="seconds") if _last_message_at else None,
        "write_failures": _write_failures, "parse_failures": _parse_failures, "jobs": jobs,
    }
