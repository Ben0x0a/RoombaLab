"""Retention: what may be deleted, in which order, and what must survive a failure half-way.

Uses: conftest (Robot, clock, tiny_limit), roombalab.retention, .holds, .integrity, .runs.
"""

import gzip
import hashlib
import os

import pytest

from roombalab import config, holds, integrity, labels, retention, runs
from roombalab.db import db, rows

OLD = "2020-01-01T00:00:00.000Z"
FULL_DISK = {"keep": {"total_bytes": 10**12, "free_bytes": 2 * 10**11, "used_pct": 80.0}}


def _count(where: str = "1") -> int:
    return db.execute(f"SELECT COUNT(*) FROM raw_messages WHERE {where}").fetchone()[0]


def _old_data(roomba, clock, n: int = 5) -> None:
    """n old Wi-Fi, battery and pose messages, then one recent message of each."""
    clock(OLD)
    for i in range(n):
        roomba.signal(i)
        roomba.battery(80 + i)
        roomba.pose(i, i)
    clock(None)
    roomba.signal(9)
    roomba.battery(50)
    roomba.pose(9, 9)


def test_a_disk_filled_by_other_programs_deletes_nothing(roomba, clock, monkeypatch):
    _old_data(roomba, clock)
    monkeypatch.setattr(retention, "disk_usage", lambda: FULL_DISK)
    result = retention.check_and_prune()
    assert result["deleted_rows"] == 0 and _count() == 18
    assert result["within_limit"] and result["disk_warnings"] == ["keep is 80.0 % full"]


def test_wifi_signal_goes_first_and_is_archived_with_the_chain_still_verifiable(roomba, clock, tiny_limit, monkeypatch):
    _old_data(roomba, clock)
    # Under the limit again as soon as the Wi-Fi rows are gone.
    monkeypatch.setattr(retention, "data_bytes", lambda _conn: 0 if _count(f"{retention.SIGNAL_ONLY_SQL}") <= 1 else 10)
    result = retention.check_and_prune()
    assert (result["deleted_rows"], result["within_limit"]) == (5, True)
    # The 960 also sends its pose on the "wifistat" topic: it must not count as Wi-Fi signal.
    assert db.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 6
    assert not rows("SELECT 1 FROM observations o LEFT JOIN raw_messages r ON r.id=o.raw_message_id WHERE r.id IS NULL")
    archive = config.ARCHIVE_DIR / result["archives"][0]
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == (archive.parent / (archive.name + ".sha256")).read_text().split()[0]
    with gzip.open(archive, "rt") as f:
        assert len(f.readlines()) == 5
    v = integrity.verify_chain(archives=True)
    assert v["ok"] and v["recorded_gaps"] == 5


def test_data_younger_than_the_minimum_is_never_deleted(roomba, clock, tiny_limit):
    _old_data(roomba, clock)
    result = retention.check_and_prune()
    assert result["deleted_rows"] == 15 and not result["within_limit"] and "Still" in result["message"]
    assert _count("source='roomba'") == 3 and integrity.verify_chain(archives=True)["ok"]


def test_a_message_stamped_by_a_wrong_clock_among_recent_ones_is_kept(roomba, clock, tiny_limit):
    roomba.battery(90)
    clock(OLD)
    roomba.battery(80)
    clock(None)
    roomba.battery(70)
    assert retention.check_and_prune()["deleted_rows"] == 0


def test_nothing_is_deleted_when_no_recent_message_exists(roomba, clock, tiny_limit):
    clock(OLD)
    roomba.battery(90)
    roomba.battery(80)
    result = retention.check_and_prune()
    assert result["deleted_rows"] == 0 and "clock" in result["message"]


def test_messages_behind_the_values_still_shown_are_kept(roomba, clock, tiny_limit):
    clock(OLD)
    roomba.shadow('{"softwareVer":"v2.4.17"}')  # sent at connection only
    roomba.battery(90)
    clock(None)
    roomba.battery(80)
    assert retention.check_and_prune()["deleted_rows"] == 1
    value = labels.robot_state()["values"]["softwareVer"]
    assert value["value"] == "v2.4.17" and _count(f"id={value['raw_message_id']}") == 1


def _old_run(roomba, clock) -> dict:
    clock(OLD)
    roomba.battery(99)
    roomba.mission("clean", 7)
    roomba.pose(0, 0)
    roomba.pose(30, 40)
    roomba.mission("none", 7, "charge")
    clock(None)
    roomba.shadow('{"batPct":50,"cleanMissionStatus":{"cycle":"none","phase":"charge","nMssn":7}}')
    roomba.pose(0, 0)
    return runs.segment()[-1]


def test_a_held_run_survives_until_it_is_released(roomba, clock, tiny_limit):
    run = _old_run(roomba, clock)
    holds.add_run(run, "exercise 4")
    assert retention.check_and_prune()["deleted_rows"] == 1  # the battery message before the run
    assert runs.find(run["id"])["derived"]["path_length_reported_units"] == 50
    hold = holds.list_active()[0]
    assert (hold["run_id"], hold["reason"], hold["first_seq"], hold["last_seq"]) == (run["id"], "exercise 4", 2, 5)
    holds.release(hold["seq"])
    assert holds.list_active() == [] and retention.check_and_prune()["deleted_rows"] == 4
    assert runs.find(run["id"]) is None and integrity.verify_chain()["ok"]


def test_a_hold_added_while_a_batch_is_being_archived_is_respected(roomba, clock, tiny_limit, monkeypatch):
    run = _old_run(roomba, clock)
    real, calls = retention._archive, []

    def archive_then_hold(batch):
        if not calls:
            holds.add_run(run, "just in time")
        calls.append(len(batch))
        return real(batch)

    monkeypatch.setattr(retention, "_archive", archive_then_hold)
    assert retention.check_and_prune()["deleted_rows"] == 1 and calls == [5, 1]
    assert integrity.verify_chain(archives=True)["ok"]


def test_archive_is_flushed_to_disk_and_rows_stay_when_it_cannot_be_read_back(roomba, clock, tiny_limit, monkeypatch):
    _old_data(roomba, clock)
    flushed, real_fsync, real_archive = [], os.fsync, retention._archive
    monkeypatch.setattr(os, "fsync", lambda fd: (flushed.append(fd), real_fsync(fd))[1])

    def lost(batch):
        path, digest = real_archive(batch)
        assert len(flushed) >= 4  # the archive, its .sha256, and their folder after each rename
        path.write_bytes(b"")
        return path, digest

    monkeypatch.setattr(retention, "_archive", lost)
    with pytest.raises(RuntimeError, match="nothing was deleted"):
        retention.check_and_prune()
    assert _count() == 18


def test_a_crash_while_recording_the_deletion_deletes_nothing(roomba, clock, tiny_limit, monkeypatch):
    _old_data(roomba, clock)

    def killed(*_a, **_k):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(retention, "insert_raw", killed)
        with pytest.raises(KeyboardInterrupt):
            retention.check_and_prune()
    assert _count() == 18 and integrity.verify_chain()["ok"]
    assert retention.check_and_prune()["deleted_rows"] == 15  # the next run is not blocked


def test_two_clean_ups_never_run_together(roomba):
    with retention._LOCK, pytest.raises(retention.RetentionBusy):
        retention.check_and_prune()


def test_history_reports_size_daily_volume_and_a_labelled_growth_estimate(roomba):
    for b in range(20):
        roomba.battery(b)
    retention.check_and_prune()
    retention.check_and_prune()
    h = retention.storage_history()
    assert h["db_bytes"] > 0 and h["raw_rows"] == 20
    assert len(h["samples"]) == 2 and h["daily"][-1]["messages"] > 0
    # Samples span less than a day here, so the growth must say it is an estimate from raw data.
    assert h["growth"]["method"].startswith("estimate") and h["growth"]["bytes_per_day"] > 0
    assert h["days_to_limit"] == round((config.MAX_DB_BYTES - h["db_bytes"]) / h["growth"]["bytes_per_day"])


def test_history_of_an_empty_log(roomba):
    assert retention.storage_history()["growth"] is None
    assert retention.storage_status()["last_prune"] is None
