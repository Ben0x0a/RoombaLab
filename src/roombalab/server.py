"""HTTP API and static web UI (public/). Keeps the 0.1 routes and adds state, verify, health, holds and counts.

Used by: Dockerfile (python -m roombalab.server; health check on /api/health).
Uses: fastapi, uvicorn, roombalab.config, .db, .health, .holds, .integrity, .labels, .notify, .retention, .robot, .runs, .security, .snapshot.

Two kinds of endpoints, on purpose:
- `async def`: talks to the robot or writes to the log. Runs on the event loop, which owns the collector's database
  connection, so writes never overlap;
- plain `def`: only reads, or runs a long job. FastAPI runs it in a worker thread, with its own database connection
  (roombalab.db), so the reading of the robot's messages is never held up.
"""

import asyncio
import contextlib
import json
import logging
import os
import sys
import tempfile
from collections.abc import Iterator
from importlib.metadata import version
from pathlib import Path

import uvicorn
from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from roombalab import (
    config,
    health,
    holds,
    integrity,
    labels,
    notify,
    retention,
    robot,
    runs,
)
from roombalab.db import (
    CACHE_TRANSPORT_NAME,
    OWN_SOURCE_NAME,
    now_iso,
    read_connection,
    rows,
)
from roombalab.health import CollectorState
from roombalab.parser import PARSER_VERSION
from roombalab.security import HEALTH_PATH, AccessControl
from roombalab.snapshot import copy_database, take_snapshot

_LOG = logging.getLogger(__name__)
_server: uvicorn.Server | None = None  # set by main(); None under a test client
_collector_ended = False


async def every(hours: float, job, name: str) -> None:
    """Run `job` in a worker thread at startup, then every `hours`; a failure is reported and retried next time."""
    while True:
        try:
            result = await asyncio.to_thread(job)
            health.note_job(name, None, result.get("message"))
        except Exception as e:
            _LOG.exception(f"{name} failed")
            health.note_job(name, f"{type(e).__name__}: {e}")
        await asyncio.sleep(hours * 3600)


def _on_collector_done(task: asyncio.Task) -> None:
    """Stop the whole process when the collector ends on an unexpected error.

    WHY: the web page would go on answering while nothing is recorded. Ending with an error lets Docker or systemd
    start the process again.
    """
    global _collector_ended
    if task.cancelled() or task.exception() is None:
        return
    _LOG.critical("The collector ended unexpectedly; stopping so that it is started again", exc_info=task.exception())
    _collector_ended = True
    if _server is not None:
        _server.should_exit = True


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    health.reset()
    integrity.record_formula_change()
    robot.record_event("collector:start", {"version": version("roombalab"), "parser_version": PARSER_VERSION}, OWN_SOURCE_NAME)
    collector = asyncio.create_task(robot.run())
    collector.add_done_callback(_on_collector_done)
    tasks = [
        collector,
        asyncio.create_task(every(config.RETENTION_CHECK_HOURS, retention.check_and_prune, "Retention check")),
        asyncio.create_task(every(config.SNAPSHOT_HOURS, take_snapshot, "Database snapshot")),
        asyncio.create_task(notify.watch(_collector_state)),
    ]
    yield
    for task in tasks:
        task.cancel()
    await robot.stop()
    # Tells "the robot was silent" from "nobody was listening" when the log is read later.
    robot.record_event("collector:stop", {}, OWN_SOURCE_NAME)
    if _collector_ended:
        await notify.tell_end()


# No /docs, /redoc or /openapi.json: they would describe the API to anyone who can open the page.
app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(AccessControl)


def _collector_state() -> CollectorState:
    return CollectorState.ENDED if _collector_ended else robot.collector_state()


def _clamp(limit: int, maximum: int) -> int:
    """SQLite reads a negative LIMIT as "no limit", which would load the whole log into memory."""
    return max(1, min(maximum, limit))


def _error(e: Exception, status: int = 500) -> HTTPException:
    # app.js reads `error` from the body; FastAPI's default key is `detail`, so errors are re-shaped below.
    return HTTPException(status_code=status, detail=f"{type(e).__name__}: {e}")


@app.exception_handler(HTTPException)
async def http_error(_request: Request, exc: HTTPException):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def invalid_request(_request: Request, exc: RequestValidationError):
    return JSONResponse({"error": "; ".join(f"{e['loc'][-1]}: {e['msg']}" for e in exc.errors())}, status_code=422)


@app.exception_handler(Exception)
async def unexpected_error(_request: Request, exc: Exception):
    return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)


@app.get(HEALTH_PATH)
async def get_health():
    """200 when the lab is recording, 503 otherwise, so a monitor only has to look at the status code."""
    report = health.report(_collector_state())
    return JSONResponse(report, status_code=200 if report["ok"] else 503)


@app.get("/api/status")
async def status():
    return {**robot.status(), "version": version("roombalab"), "problems": health.report(_collector_state())["problems"]}


@app.get("/api/state")
def state():
    return labels.robot_state()


@app.get("/api/verify")
def verify(archives: bool = False):
    return integrity.verify_chain(archives=archives)


@app.get("/api/storage")
def storage():
    return retention.storage_status()


@app.get("/api/storage/history")
def storage_history():
    return retention.storage_history()


@app.post("/api/retention")
def run_retention(confirm: bool = Body(embed=True)):
    if not confirm:
        raise HTTPException(400, "retention deletes data: confirm must be true")
    try:
        return retention.check_and_prune()
    except retention.RetentionBusy as e:
        raise HTTPException(409, str(e)) from e
    except Exception as e:
        raise _error(e) from e


@app.get("/api/raw")
def raw(limit: int = 200, errors_only: bool = False, operation: str = ""):
    where, args = [], []
    if errors_only:
        where.append("parse_status='error'")
    if operation:
        where.append("operation LIKE ?")
        args.append(f"%{operation}%")
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    return rows(
        "SELECT id,seq,received_at,source,operation,transport,raw_payload,raw_sha256,chain_sha256,parse_status,parse_error "
        f"FROM raw_messages {clause} ORDER BY id DESC LIMIT ?",
        (*args, _clamp(limit, 1000)),
    )


@app.get("/api/counts")
def counts():
    return rows(
        "SELECT (SELECT MAX(seq) FROM raw_messages) raw, (SELECT COUNT(*) FROM raw_messages WHERE parse_status='error') parse_errors,"
        " (SELECT COUNT(*) FROM positions) positions, (SELECT COUNT(*) FROM commands) commands"
    )[0]


@app.get("/api/observations")
def observations(limit: int = 500, skip_signal: bool = False):
    # skip_signal: the robot publishes Wi-Fi RSSI/SNR every few seconds, which buries everything else.
    clause = "WHERE path NOT LIKE 'state.reported.signal.%'" if skip_signal else ""
    return rows(f"SELECT * FROM observations {clause} ORDER BY id DESC LIMIT ?", (_clamp(limit, 3000),))


@app.get("/api/positions")
def positions(limit: int = 20000):
    # The most recent points, returned oldest-first for drawing.
    return rows(
        """SELECT * FROM (SELECT p.* FROM positions p JOIN raw_messages r ON r.id = p.raw_message_id
           WHERE r.transport IS NOT ? ORDER BY p.id DESC LIMIT ?) ORDER BY id ASC""",
        (CACHE_TRANSPORT_NAME, _clamp(limit, 20000)),
    )


@app.get("/api/commands")
def commands():
    return rows("SELECT * FROM commands ORDER BY id DESC LIMIT 500")


@app.get("/api/transform/{raw_id}")
def transform(raw_id: int):
    raw_rows = rows("SELECT * FROM raw_messages WHERE id=?", (raw_id,))
    return {
        "raw": raw_rows[0] if raw_rows else None,
        "parsed": rows("SELECT * FROM parsed_messages WHERE raw_message_id=?", (raw_id,)),
        "observations": rows("SELECT * FROM observations WHERE raw_message_id=?", (raw_id,)),
        "positions": rows("SELECT * FROM positions WHERE raw_message_id=?", (raw_id,)),
    }


@app.post("/api/snapshot")
async def snapshot():
    try:
        return robot.snapshot()
    except Exception as e:
        raise _error(e) from e


@app.post("/api/control/{cmd}")
async def control(cmd: str):
    if cmd not in robot.COMMANDS:
        raise HTTPException(400, "unknown command")
    try:
        return await robot.send_command(cmd)
    except Exception as e:
        raise _error(e) from e


@app.get("/api/schedule")
async def get_schedule():
    try:
        return robot.get_schedule()
    except LookupError as e:
        raise _error(e, 404) from e
    except Exception as e:
        raise _error(e) from e


@app.post("/api/schedule")
async def set_schedule(request: Request):
    # The robot's native cleanSchedule object, edited as raw JSON in the UI on purpose (teaching).
    try:
        return await robot.set_schedule(await request.json())
    except Exception as e:
        raise _error(e) from e


@app.get("/api/runs")
def list_runs():
    return list(reversed(runs.segment()))


def _run_or_404(run_id: str) -> dict:
    run = runs.find(run_id)
    if run is None:
        raise HTTPException(404, f"no run {run_id}")
    return run


@app.get("/api/runs/{run_id}/positions")
def run_positions(run_id: str):
    return runs.positions(_run_or_404(run_id))


@app.get("/api/runs/{run_id}/export.csv")
def run_csv(run_id: str):
    run = _run_or_404(run_id)
    name = f"roombalab-{run_id}-{run['start']['received_at'][:10]}.csv"
    return Response(runs.to_csv(run), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/holds")
def list_holds():
    return holds.list_active()


@app.post("/api/holds")
async def add_hold(run_id: str = Body(), reason: str = Body(min_length=1, max_length=500)):
    """Protect a finished run from retention."""
    run = await asyncio.to_thread(_run_or_404, run_id)
    if (run["return_to_dock"] or run)["end"] is None:
        raise HTTPException(409, "the run is not finished yet")
    holds.add_run(run, reason)
    return {"held": run_id}


@app.post("/api/holds/{seq}/release")
async def release_hold(seq: int):
    if seq not in {h["seq"] for h in await asyncio.to_thread(holds.list_active)}:
        raise HTTPException(404, f"no active hold {seq}")
    holds.release(seq)
    return {"released": seq}


@app.get("/api/export/db.sqlite")
def download_db():
    """A consistent copy of the live database, written to a temporary file and deleted once sent."""
    fd, tmp = tempfile.mkstemp(suffix=".sqlite")
    os.close(fd)
    try:
        copy_database(Path(tmp))
    except BaseException:
        os.unlink(tmp)
        raise
    name = f"roombalab-{now_iso().replace(':', '').replace('-', '').split('.')[0]}Z.sqlite"
    return FileResponse(tmp, media_type="application/vnd.sqlite3", filename=name, background=BackgroundTask(os.unlink, tmp))


@app.post("/api/db-snapshot")
def db_snapshot():
    try:
        return take_snapshot()
    except Exception as e:
        raise _error(e) from e


@app.get("/api/export/raw.jsonl")
def export_raw():
    def lines() -> Iterator[str]:
        with read_connection() as conn:
            for r in conn.execute("SELECT * FROM raw_messages ORDER BY seq"):
                yield json.dumps(dict(r), ensure_ascii=False) + "\n"

    return StreamingResponse(lines(), media_type="application/x-ndjson")


# Mounted last so /api/* routes take precedence over static files.
app.mount("/", StaticFiles(directory=config.PUBLIC_DIR, html=True), name="public")


def main() -> None:
    global _server
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not config.WEB_PASSWORD:
        _LOG.warning("WEB_PASSWORD is empty: anyone who can reach this address can drive the robot and read the data")
    _server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=config.PORT))
    _server.run()
    if _collector_ended:
        sys.exit(1)


if __name__ == "__main__":
    main()
