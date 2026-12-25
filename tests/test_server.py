"""HTTP API: access control, health, exports, and jobs that must not hold up the collector.

Uses: conftest (Robot, api), roombalab.server, .robot, .health, .snapshot.
"""

import asyncio
import hashlib
import json
import re
import sqlite3
import threading
import time
from datetime import timedelta
from pathlib import Path

import aiomqtt
import pytest
import roombapy.roomba
from aiomqtt.exceptions import MqttConnectError
from conftest import TMP
from fastapi.testclient import TestClient

from roombalab import config, health, integrity, retention, robot, server, snapshot
from roombalab import db as database
from roombalab.db import db, rows
from roombalab.health import CollectorState

JSON = {"Content-Type": "application/json"}


# ---- access control

def test_a_request_from_another_site_changes_nothing(roomba, api, monkeypatch):
    reached = []
    monkeypatch.setattr(robot, "send_command", lambda name: reached.append(name))
    evil = {"Origin": "http://evil.example"}
    assert api.post("/api/control/dock", headers={**evil, **JSON}).status_code == 403
    assert api.post("/api/control/dock", headers={"Origin": "null", **JSON}).status_code == 403
    assert api.post("/api/control/dock", headers={"Content-Type": "text/plain"}).status_code == 415
    assert api.post("/api/control/dock").status_code == 415
    assert reached == []


def test_the_page_itself_can_send_commands(roomba, api):
    r = api.post("/api/control/dock", headers={"Origin": "http://localhost", **JSON})
    assert r.status_code == 500 and "Not connected" in r.json()["error"]  # it reached the robot client


@pytest.mark.parametrize(("host", "status"), [
    ("localhost:8080", 200), ("192.168.1.10:8080", 200), ("[::1]:8080", 200), ("lab-server", 200),
    ("evil.example", 400), ("localhost.evil.example", 400), ("", 400)])
def test_only_known_host_names_are_answered(api, monkeypatch, host, status):
    monkeypatch.setattr(config, "ALLOWED_HOSTS", frozenset({"lab-server"}))
    assert api.get("/api/status", headers={"Host": host}).status_code == status


def test_the_password_protects_everything_but_the_health_check(roomba, api, monkeypatch):
    monkeypatch.setattr(config, "WEB_PASSWORD", "test-only-pässword")
    for path in ("/", "/api/status", "/api/export/db.sqlite"):
        r = api.get(path)
        assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Basic")
    assert api.get("/api/health").status_code != 401
    assert api.get("/api/status", auth=(config.WEB_USER, "wrong")).status_code == 401
    assert api.get("/api/status", headers={"Authorization": "Basic %%%"}).status_code == 401
    # Browsers encode the login as UTF-8, as the server asks.
    assert api.get("/api/status", auth=(config.WEB_USER.encode(), "test-only-pässword".encode())).status_code == 200


def test_a_refused_login_is_explained_without_showing_what_was_typed(api, monkeypatch, caplog):
    monkeypatch.setattr(config, "WEB_PASSWORD", "test-only-password")
    assert api.get("/").json() == {"error": "login required"} and not caplog.records  # nothing typed yet: not a refusal
    r = api.get("/", auth=("typed-user", "typed-password"))
    assert (r.status_code, r.json()) == (401, {"error": "wrong user or password"})
    assert "Login refused" in caplog.text and "typed" not in caplog.text


def test_the_api_is_not_described_and_scripts_from_elsewhere_are_blocked(api):
    assert [api.get(p).status_code for p in ("/docs", "/redoc", "/openapi.json")] == [404, 404, 404]
    headers = api.get("/api/status").headers
    assert "default-src 'self'" in headers["content-security-policy"] and "frame-ancestors 'none'" in headers["content-security-policy"]


# ---- API

def test_routes_answer(roomba, api):
    roomba.battery(80)
    roomba.battery(79)
    assert api.get("/api/status").json() == {"connected": False, "ip": "192.0.2.1", "problems": [],
                                             "version": server.version("roombalab")}
    assert api.post("/api/control/explode", headers=JSON).json() == {"error": "unknown command"}
    assert api.get("/api/counts").json() == {"raw": 2, "parse_errors": 0, "positions": 0, "commands": 0}
    assert api.get("/api/state").json()["values"]["batPct"]["value"] == 79
    assert api.get("/api/verify").json()["ok"] and api.get("/api/verify?archives=true").json()["archives"]["expected"] == 0
    assert "usage" in api.get("/api/storage").json() and "daily" in api.get("/api/storage/history").json()
    assert api.get("/api/transform/9999").json()["raw"] is None
    assert [json.loads(line)["seq"] for line in api.get("/api/export/raw.jsonl").text.splitlines()] == [1, 2]


@pytest.mark.parametrize("path", ["raw", "observations", "positions"])
def test_a_negative_limit_does_not_return_everything(roomba, api, path):
    roomba.pose(1, 1)
    roomba.pose(2, 2)
    assert len(api.get(f"/api/{path}?limit=-1").json()) == 1


def test_every_error_has_the_same_shape(api):
    assert "limit" in api.get("/api/raw?limit=many").json()["error"]


def test_retention_asks_for_an_explicit_confirmation(roomba, api):
    assert api.post("/api/retention", headers=JSON).status_code == 422
    assert api.post("/api/retention", json={"confirm": False}).status_code == 400
    assert api.post("/api/retention", json={"confirm": True}).json()["within_limit"]
    with retention._LOCK:
        assert api.post("/api/retention", json={"confirm": True}).status_code == 409


def test_holds_through_the_api(roomba, api):
    roomba.mission("clean", 5)
    run_id = api.get("/api/runs").json()[0]["id"]
    assert api.post("/api/holds", json={"run_id": run_id, "reason": "report"}).status_code == 409  # not finished
    roomba.mission("none", 5, "charge")
    assert api.post("/api/holds", json={"run_id": "run-99", "reason": "report"}).status_code == 404
    assert api.post("/api/holds", json={"run_id": run_id, "reason": ""}).status_code == 422
    assert api.post("/api/holds", json={"run_id": run_id, "reason": "report"}).json() == {"held": run_id}
    hold, = api.get("/api/holds").json()
    assert api.post(f"/api/holds/{hold['seq']}/release", headers=JSON).status_code == 200
    assert api.post(f"/api/holds/{hold['seq']}/release", headers=JSON).status_code == 404


# ---- copies

def test_snapshot_is_a_single_readable_copy_with_matching_hash(roomba, api):
    roomba.battery(80)
    snapshot.take_snapshot()
    summary = api.post("/api/db-snapshot", headers=JSON).json()  # the second one replaces the first
    assert sorted(p.name for p in config.SNAPSHOT_DIR.iterdir()) == ["roombalab-latest.sqlite", "roombalab-latest.sqlite.sha256"]
    copy = config.SNAPSHOT_DIR / summary["file"]
    assert hashlib.sha256(copy.read_bytes()).hexdigest() == summary["sha256"] and summary["last_seq"] == 1
    ro = sqlite3.connect(f"file:{copy}?mode=ro", uri=True)
    assert ro.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    assert ro.execute("SELECT COUNT(*) FROM raw_messages").fetchone()[0] == 1
    ro.close()


def test_downloaded_database_is_a_consistent_standalone_copy(roomba, api):
    roomba.battery(80)
    resp = api.get("/api/export/db.sqlite")
    assert resp.status_code == 200 and resp.content[:16] == b"SQLite format 3\x00"
    copy = TMP / "downloaded.sqlite"
    copy.write_bytes(resp.content)
    ro = sqlite3.connect(copy)
    assert ro.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert ro.execute("SELECT COUNT(*) FROM raw_messages").fetchone()[0] == 1
    ro.close()


# ---- the collector keeps recording

def test_messages_are_stored_while_a_job_reads_the_database(roomba, api, monkeypatch):
    """A verification is stopped half-way; the event loop's side must go on storing."""
    roomba.battery(80)
    reading, go_on = threading.Event(), threading.Event()
    real = integrity._row_problem

    def slow(*args):
        reading.set()
        assert go_on.wait(10)
        return real(*args)

    monkeypatch.setattr(integrity, "_row_problem", slow)
    answers = []
    job = threading.Thread(target=lambda: answers.append(api.get("/api/verify").json()))
    job.start()
    assert reading.wait(10)
    start = time.perf_counter()
    roomba.battery(79)
    took = time.perf_counter() - start
    go_on.set()
    job.join(10)
    assert took < 1 and db.execute("SELECT COUNT(*) FROM raw_messages").fetchone()[0] == 2
    assert answers[0]["ok"] and answers[0]["checked"] == 1  # one consistent view: the row stored meanwhile is not in it


def test_long_jobs_never_run_on_the_event_loop():
    """`async def` runs on the loop that reads the robot's messages; every read-only or long route must be plain."""
    on_loop = {r.path for r in server.app.routes if getattr(r, "endpoint", None) and asyncio.iscoroutinefunction(r.endpoint)}
    assert on_loop == {"/api/status", "/api/health", "/api/snapshot", "/api/control/{cmd}", "/api/schedule", "/api/holds",
                       "/api/holds/{seq}/release"}


def test_periodic_jobs_leave_the_event_loop_free_and_report_failures(monkeypatch):
    async def scenario():
        ticks = 0

        def job():
            time.sleep(0.3)
            raise OSError("disk unplugged")

        task = asyncio.create_task(server.every(1, job, "Database snapshot"))
        for _ in range(40):
            await asyncio.sleep(0.01)
            ticks += 1
            if ticks == 10:
                assert health.report(CollectorState.CONNECTED)["jobs"] == {}  # the job is still running
        task.cancel()

    asyncio.run(scenario())
    assert health.report(CollectorState.CONNECTED)["problems"] == ["Database snapshot failed: OSError: disk unplugged"]


def test_a_locked_database_during_the_first_connection_does_not_end_the_collector(monkeypatch):
    attempts = []

    async def unreachable(_self):
        attempts.append(1)
        raise OSError("robot unreachable")

    monkeypatch.setattr(robot.RawCaptureClient, "connect", unreachable)
    monkeypatch.setattr(config, "RECONNECT_SECONDS", 0.05)
    monkeypatch.setattr(robot, "append_raw", lambda *_a, **_k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))

    async def scenario():
        task = asyncio.create_task(robot.run())
        await asyncio.sleep(0.3)
        assert not task.done()
        task.cancel()

    asyncio.run(scenario())
    assert len(attempts) > 2 and not health.report(robot.collector_state())["ok"]


def test_an_unexpected_end_of_the_collector_stops_the_process(monkeypatch):
    class FakeServer:
        should_exit = False

    fake = FakeServer()
    monkeypatch.setattr(server, "_server", fake)
    monkeypatch.setattr(server, "_collector_ended", False)

    async def scenario():
        async def broken():
            raise RuntimeError("bug")

        task = asyncio.create_task(broken())
        task.add_done_callback(server._on_collector_done)
        await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert fake.should_exit and server._collector_state() == CollectorState.ENDED


# ---- health

def test_health_is_green_only_while_the_robot_is_heard(roomba, api, monkeypatch):
    roomba.client._connected = True
    roomba.battery(80)
    r = api.get("/api/health")
    assert r.status_code == 200 and r.json()["collector"] == "connected" and r.json()["last_message_at"]
    later = health._now() + timedelta(minutes=config.HEALTH_SILENCE_MINUTES + 1)
    monkeypatch.setattr(health, "_now", lambda: later)
    r = api.get("/api/health")
    assert r.status_code == 503 and "no robot message" in r.json()["problems"][0]
    assert api.get("/api/status").json()["problems"] == r.json()["problems"]


def test_health_reports_a_lab_without_credentials(api, monkeypatch):
    monkeypatch.setattr(config, "ROOMBA_IP", "")
    assert api.get("/api/health").json()["problems"] == ["collector: not configured"]


class _Message:
    topic, payload = "wifistat", b'{"state":{"reported":{"batPct":77}}}'


def _fake_mqtt(monkeypatch) -> list:
    """First session: one message, then the connection drops; the next login is refused (CONNACK 5)."""
    sessions = []

    class FakeClient:
        def __init__(self, **_kw):
            sessions.append(1)

        async def __aenter__(self):
            if len(sessions) > 1:
                raise MqttConnectError(5)
            return self

        async def __aexit__(self, *_a):
            return False

        async def subscribe(self, _topic):
            return None

        @property
        def messages(self):
            async def gen():
                yield _Message
                await asyncio.sleep(0.05)
                raise aiomqtt.MqttError("connection lost")
            return gen()

    monkeypatch.setattr(roombapy.roomba.aiomqtt, "Client", FakeClient)
    monkeypatch.setattr(roombapy.roomba, "RECONNECT_BACKOFF_MIN", 0.05)
    return sessions


def test_credentials_rejected_after_a_first_session_fail_the_health_check(monkeypatch):
    sessions = _fake_mqtt(monkeypatch)

    async def scenario():
        await robot.run()
        await asyncio.sleep(0.5)
        return robot.collector_state()

    assert asyncio.run(scenario()) == CollectorState.REJECTED
    assert len(sessions) == 2 and health.report(CollectorState.REJECTED)["problems"] == ["collector: credentials rejected"]


def test_start_and_stop_are_recorded_in_the_log(monkeypatch):
    async def idle():
        return None

    monkeypatch.setattr(robot, "run", idle)
    with TestClient(server.app, base_url="http://localhost") as started:
        assert started.get("/api/status").status_code == 200
    operations = [r["operation"] for r in rows("SELECT operation FROM raw_messages WHERE source=?", (database.OWN_SOURCE_NAME,))]
    assert operations[0] == "collector:start" and operations[-1] == "collector:stop"
    assert "version" in db.execute("SELECT raw_payload FROM raw_messages ORDER BY seq LIMIT 1").fetchone()[0]
    assert integrity.verify_chain()["ok"]


# ---- the page

PAGE = Path(__file__).resolve().parents[1] / "public/index.html"  # the tests serve an empty folder in its place


def test_the_page_can_be_used_with_a_screen_reader():
    page = PAGE.read_text(encoding="utf-8")
    for place in ("status", "cmdmsg", "verifyres", "snapres", "schedmsg"):  # what appears there is read aloud
        assert re.search(rf'id="{place}"[^>]* role="status"', page), place
    for name in ("map", "rawop", "week"):
        assert re.search(rf'id="{name}"[^>]* aria-label="', page), name
    script = (PAGE.parent / "app.js").read_text(encoding="utf-8")
    assert 'setAttribute("aria-current", "page")' in script and 'role="img">' not in script


def test_white_text_on_the_buttons_is_readable():
    """WCAG 2.2 AA, 1.4.3: 4.5 to 1."""
    colours = re.findall(r"--btn:#([0-9a-f]{6})", PAGE.read_text(encoding="utf-8"))
    assert colours
    for colour in colours:
        parts = [int(colour[i:i + 2], 16) / 255 for i in (0, 2, 4)]
        r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in parts)
        assert 1.05 / (0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05) >= 4.5, colour


def test_the_page_shows_the_installed_version(roomba, api):
    assert api.get("/api/status").json()["version"] == server.version("roombalab")
