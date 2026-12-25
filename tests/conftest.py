"""Test set-up: scratch folders, an empty log for every test, and helpers that feed messages like the robot does.

Used by: every test module. Uses: roombalab (production code only), with no robot and no network.
"""

import os
import shutil
import tempfile
from pathlib import Path

# Configuration is read at import time, so the environment is set before importing roombalab.
TMP = Path(tempfile.mkdtemp(prefix="roombalab-tests-"))
os.environ.update(DB_PATH=str(TMP / "test.sqlite"), ROOMBA_IP="192.0.2.1", ROOMBA_BLID="blid-secret",
                  ROOMBA_PASSWORD="pw-secret", CALL_TIMEOUT_SECONDS="1", PUBLIC_DIR=str(TMP), WEB_PASSWORD="", ALLOWED_HOSTS="",
                  SNAPSHOT_DIR=str(TMP / "snapshots"), ARCHIVE_DIR=str(TMP / "archive"), REQUIRE_EXISTING_DATABASE="")
os.environ.pop("ANCHOR_FILE", None)
os.environ["RUN_NOTIFIER_MODE"] = "off"  # never a message from a test, whatever the environment of the developer

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from roombalab import anchors, config, health, retention, robot, runs  # noqa: E402
from roombalab import db as database  # noqa: E402
from roombalab.server import app  # noqa: E402

SHADOW_TOPIC_NAME = "$aws/things/blid-secret/shadow/update"
TABLES = ("raw_messages", "parsed_messages", "observations", "positions", "commands", "parser_errors", "storage_samples",
          "latest_observations")


class Robot:
    """Feeds messages through the production capture hook."""

    def __init__(self, client: robot.RawCaptureClient):
        self.client = client

    def send(self, topic: str, payload: bytes) -> None:
        self.client._handle_message(topic, payload)

    def shadow(self, reported_json: str) -> None:
        self.send(SHADOW_TOPIC_NAME, ('{"state":{"reported":%s}}' % reported_json).encode())

    def battery(self, pct: int) -> None:
        self.shadow('{"batPct":%d}' % pct)

    def mission(self, cycle: str, number: int, phase: str = "run") -> None:
        self.shadow('{"cleanMissionStatus":{"cycle":"%s","phase":"%s","nMssn":%d}}' % (cycle, phase, number))

    def counters(self, ok: int, cancelled: int, failed: int) -> None:
        self.shadow('{"bbmssn":{"nMssnOk":%d,"nMssnC":%d,"nMssnF":%d}}' % (ok, cancelled, failed))

    def pose(self, x: int, y: int, theta: int = 0) -> None:
        self.send("wifistat", ('{"state":{"reported":{"pose":{"theta":%d,"point":{"x":%d,"y":%d}}}}}' % (theta, x, y)).encode())

    def signal(self, snr: int) -> None:
        self.send("wifistat", ('{"state":{"reported":{"signal":{"rssi":-40,"snr":%d}}}}' % snr).encode())


@pytest.fixture(autouse=True)
def empty_lab():
    """An empty log, no snapshot, archive or anchor, and counters at zero."""
    for table in TABLES:
        database.db.execute(f"DELETE FROM {table}")
    for folder in (config.SNAPSHOT_DIR, config.ARCHIVE_DIR):
        shutil.rmtree(folder, ignore_errors=True)
    config.ANCHOR_FILE.unlink(missing_ok=True)
    anchors._newest_seq = None
    runs._path_cache.clear()
    robot.robot, robot._rejected = None, False
    health.reset()


@pytest.fixture
def roomba() -> Robot:
    robot.robot = robot.RawCaptureClient("192.0.2.1", "blid-secret", "pw-secret")
    return Robot(robot.robot)


@pytest.fixture
def api() -> TestClient:
    # Not used as a context manager: the lifespan (the real connection loop) is not started.
    return TestClient(app, base_url="http://localhost")


@pytest.fixture
def clock(monkeypatch):
    """clock("2020-01-01T00:00:00.000Z") stamps the next rows with that time; clock(None) goes back to the real one."""
    real = database.now_iso

    def set_clock(moment: str | None) -> None:
        monkeypatch.setattr(database, "now_iso", real if moment is None else lambda: moment)

    return set_clock


@pytest.fixture
def tiny_limit(monkeypatch) -> None:
    """A database limit so low that retention wants to delete everything it may."""
    monkeypatch.setattr(config, "MAX_DB_BYTES", 1)
    monkeypatch.setattr(retention, "PAUSE_BETWEEN_BATCHES_SECONDS", 0)
