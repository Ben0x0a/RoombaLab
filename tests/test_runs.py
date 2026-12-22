"""Segmentation of runs, their positions, outcome and CSV.

Uses: conftest (Robot, api, clock), roombalab.runs, .robot.
"""

import csv
import io

from roombalab import robot, runs
from roombalab.db import db


def _outage() -> None:
    robot.record_event("connection", {"event": "disconnected", "error": "simulated"})
    robot.record_event("connection", {"event": "connected", "ip": "192.0.2.1"})


def test_a_run_goes_from_ongoing_to_completed_and_exports_its_path(roomba, api):
    roomba.counters(40, 96, 16)
    roomba.mission("none", 152, "charge")
    roomba.shadow('{"cleanMissionStatus":{"cycle":"clean","phase":"run","nMssn":0,"initiator":"localApp","mssnStrtTm":1793380609}}')
    roomba.mission("clean", 153)
    for x, y, theta in ((0, 0, 0), (30, 40, 10), (30, 100, 90)):
        roomba.pose(x, y, theta)
    run = runs.segment()[-1]
    assert (run["derived"]["outcome"], run["derived"]["positions"], run["derived"]["path_length_reported_units"]) == ("ongoing", 3, 110)
    assert (run["measured"]["nMssn"], run["measured"]["initiator"]) == (153, "localApp")

    roomba.mission("none", 153, "charge")
    roomba.counters(41, 96, 16)
    run = runs.segment()[-1]
    assert run["end_observed"] and run["derived"]["outcome"] == "completed" and run["phases"] == ["run", "charge"]
    assert run["derived"]["interruptions"] == []

    resp = api.get(f"/api/runs/{run['id']}/export.csv")
    assert resp.status_code == 200 and "attachment" in resp.headers["content-disposition"]
    lines = list(csv.DictReader(io.StringIO(resp.text)))
    assert len(lines) == 3 and (lines[-1]["x_reported"], lines[-1]["theta_reported_deg"], lines[-1]["step_reported_units_derived"]) == ("30", "90", "60.0")
    assert api.get("/api/runs/run-0/positions").status_code == 404


def test_stop_then_dock_with_the_same_number_is_one_run_with_a_return_leg(roomba):
    """Sequence observed on the real 960."""
    roomba.counters(41, 96, 16)
    roomba.mission("clean", 154)
    roomba.pose(0, 0)
    roomba.mission("none", 154, "stop")
    roomba.counters(41, 97, 16)
    roomba.mission("dock", 154, "hmUsrDock")
    roomba.pose(-50, 0, 180)
    run = runs.segment()[-1]
    assert run["derived"]["outcome"] == "cancelled" and run["return_to_dock"]["end"] is None  # still driving home
    assert (run["derived"]["positions"], run["derived"]["return_leg_positions"]) == (2, 1)
    roomba.mission("none", 154, "charge")
    all_runs = runs.segment()
    assert len(all_runs) == 1 and all_runs[0]["return_to_dock"]["phases"] == ["hmUsrDock", "charge"]


def test_two_missions_around_an_outage_stay_two_runs(roomba):
    roomba.mission("clean", 8)
    roomba.pose(0, 0)
    roomba.pose(100, 0)  # after the last status: still part of run 8
    _outage()
    roomba.mission("clean", 9)
    roomba.pose(740, 0)
    roomba.mission("none", 9, "charge")
    first, second = runs.segment()
    assert (first["measured"]["nMssn"], second["measured"]["nMssn"]) == (8, 9)
    assert (first["end_observed"], second["end_observed"]) == (False, True)
    assert first["derived"]["path_length_reported_units"] == 100 and second["derived"]["positions"] == 1


def test_a_mission_that_ended_during_an_outage_is_closed_without_taking_the_next_number(roomba):
    roomba.mission("clean", 8)
    _outage()
    roomba.mission("none", 9, "charge")
    run, = runs.segment()
    assert run["measured"]["nMssn"] == 8 and run["end"] is not None and not run["end_observed"]


def test_a_changed_number_without_an_interruption_does_not_split_a_run(roomba):
    roomba.mission("clean", 152)  # an old number repeated at the start
    roomba.mission("clean", 153)
    assert [r["measured"]["nMssn"] for r in runs.segment()] == [153]


def test_an_outage_or_a_long_silence_inside_a_run_is_listed(roomba, clock):
    clock("2026-01-01T10:00:00.000Z")
    roomba.mission("clean", 8)
    _outage()
    clock("2026-01-01T10:20:00.000Z")
    roomba.mission("none", 8, "charge")
    run, = runs.segment()
    found = run["derived"]["interruptions"]
    assert run["end_observed"] and [i["operation"] for i in found[:2]] == ["connection", "connection"]
    assert found[2]["silence_seconds"] == 1200


def test_positions_follow_the_log_not_the_clock(roomba, clock):
    clock("2026-01-01T10:00:00.000Z")
    roomba.mission("clean", 8)
    roomba.pose(0, 0)
    clock("2026-01-01T09:00:00.000Z")  # the clock is corrected backwards during the run
    roomba.pose(30, 40)
    roomba.mission("none", 8, "charge")
    roomba.pose(999, 999)
    assert runs.segment()[0]["derived"]["positions"] == 2


def test_accumulated_state_is_not_a_position_even_in_an_older_database(roomba, api):
    roomba.mission("clean", 3)
    roomba.pose(100, 0)
    robot.snapshot()
    # As 0.2 stored it.
    cache_id = db.execute("SELECT MAX(id) FROM raw_messages").fetchone()[0]
    db.execute("INSERT INTO positions(raw_message_id,observed_at,x,y) VALUES(?,'x',100,0)", (cache_id,))
    run = runs.segment()[-1]
    assert run["derived"]["positions"] == 1 and runs.to_csv(run).count("\n") == 2
    assert len(api.get("/api/positions").json()) == 1


def test_an_outcome_is_not_taken_from_a_later_run(roomba):
    roomba.counters(10, 5, 1)
    roomba.mission("clean", 8)
    roomba.mission("none", 8, "charge")
    roomba.mission("clean", 9)
    roomba.mission("none", 9, "stop")
    roomba.counters(10, 6, 1)
    first, second = runs.segment()
    assert first["derived"]["outcome"].startswith("unknown") and second["derived"]["outcome"] == "cancelled"


def test_counters_received_before_or_with_the_end_count(roomba):
    roomba.counters(10, 5, 1)
    roomba.mission("clean", 8)
    roomba.counters(11, 5, 1)
    roomba.mission("none", 8, "charge")
    roomba.mission("clean", 9)
    roomba.shadow('{"cleanMissionStatus":{"cycle":"none","nMssn":9},"bbmssn":{"nMssnOk":11,"nMssnC":6,"nMssnF":1}}')
    assert [r["derived"]["outcome"] for r in runs.segment()] == ["completed", "cancelled"]


def test_a_rise_of_two_is_inconclusive(roomba):
    roomba.counters(10, 5, 1)
    roomba.mission("clean", 8)
    roomba.mission("none", 8, "charge")
    roomba.counters(12, 5, 1)
    assert runs.segment()[0]["derived"]["outcome"] == "unknown (counters inconclusive)"
