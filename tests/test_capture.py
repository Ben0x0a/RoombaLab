"""Raw capture, parsing and robot commands, driven through the production RawCaptureClient with no robot.

Uses: conftest (Robot, api), roombalab.robot, .db, .labels.
"""

import asyncio
import hashlib
import sqlite3

import pytest
from conftest import SHADOW_TOPIC_NAME
from roombapy import RoombaConnectionError

from roombalab import health, labels, robot
from roombalab.db import db, rows

POSE_PAYLOAD = b'{"state":{"reported":{"pose":{"theta":12,"point":{"x":3,"y":-4}},"batPct":87,"cleanSchedule":{"cycle":["none"]}}}}'


def _last_raw():
    return rows("SELECT * FROM raw_messages ORDER BY seq DESC LIMIT 1")[0]


def test_valid_payload_is_journalled_parsed_and_still_reaches_roombapy(roomba):
    roomba.send(SHADOW_TOPIC_NAME, POSE_PAYLOAD)
    raw = _last_raw()
    assert raw["operation"] == f"mqtt:{SHADOW_TOPIC_NAME}"
    assert raw["raw_payload"].encode() == POSE_PAYLOAD
    assert raw["raw_sha256"] == hashlib.sha256(POSE_PAYLOAD).hexdigest()
    assert raw["parse_status"] == "ok"
    pos = rows("SELECT * FROM positions WHERE raw_message_id=?", (raw["id"],))[0]
    assert (pos["x"], pos["y"], pos["theta"], pos["x_path"]) == (3, -4, 12, "state.reported.pose.point.x")
    # super()._handle_message ran: roombapy's own state was updated from the same message.
    assert roomba.client.master_state["state"]["reported"]["batPct"] == 87


@pytest.mark.parametrize(("payload", "stored"), [(b"not json {", "not json {"), (b"\xff{", "\\xff{")])
def test_unreadable_payload_is_kept_as_a_parse_error(roomba, payload, stored):
    roomba.send("wifistat", payload)
    raw = _last_raw()
    assert (raw["raw_payload"], raw["parse_status"]) == (stored, "error")
    assert rows("SELECT stage FROM parser_errors WHERE raw_message_id=?", (raw["id"],)) == [{"stage": "parse"}]


def test_json_of_an_unexpected_shape_does_not_end_the_session(roomba):
    roomba.send(SHADOW_TOPIC_NAME, b'{"state":5}')  # roombapy raises AttributeError on this one
    raw = _last_raw()
    error = rows("SELECT * FROM parser_errors")[0]
    assert (error["raw_message_id"], error["stage"]) == (raw["id"], "roombapy")
    roomba.battery(61)
    assert labels.robot_state()["values"]["batPct"]["value"] == 61


def test_a_message_that_cannot_be_stored_is_counted_and_still_reaches_roombapy(roomba, monkeypatch):
    def disk_full(*_a, **_k):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(robot, "append_raw", disk_full)
    roomba.battery(79)
    assert roomba.client.master_state["state"]["reported"]["batPct"] == 79
    report = health.report(health.CollectorState.CONNECTED)
    assert not report["ok"] and report["write_failures"] == 1 and "could not be stored" in report["problems"][0]


def test_status_never_exposes_credentials(roomba):
    assert robot.status() == {"connected": False, "ip": "192.0.2.1"}


def test_command_while_disconnected_is_logged_as_failed(roomba):
    with pytest.raises(RoombaConnectionError):
        asyncio.run(robot.send_command("dock"))
    cmd = rows("SELECT * FROM commands")[0]
    assert (cmd["command"], cmd["ok"]) == ("dock", 0)
    assert "Not connected" in cmd["error"]


def test_schedule_is_read_from_reported_state_and_journalled_as_cache(roomba):
    roomba.send(SHADOW_TOPIC_NAME, POSE_PAYLOAD)
    assert robot.get_schedule() == {"cycle": ["none"]}
    raw = _last_raw()
    assert (raw["operation"], raw["transport"]) == ("cache:cleanSchedule", robot.CACHE_TRANSPORT_NAME)


def test_robot_state_keeps_latest_robot_values_with_their_raw_message(roomba):
    roomba.shadow('{"batPct":42,"cleanMissionStatus":{"phase":"stuck","error":5}}')
    raw_id = _last_raw()["id"]
    robot.record_event("connection", {"event": "connected", "ip": "192.0.2.1"})
    st = labels.robot_state()
    assert (st["values"]["batPct"]["value"], st["values"]["batPct"]["raw_message_id"]) == (42, raw_id)
    assert st["phase"]["label"] == "Stuck" and "ROOMBA_STATES" in st["phase"]["source"]
    assert st["error"]["label"] == "Right wheel stuck"
    # Connection events are journalled but are not robot state.
    assert not any(k in st["values"] for k in ("event", "ip"))


def test_accumulated_state_is_journalled_without_adding_a_position(roomba):
    roomba.pose(100, 0)
    robot.snapshot()
    assert _last_raw()["transport"] == robot.CACHE_TRANSPORT_NAME
    assert db.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 1
