"""Hash chain, anchors and recorded deletions: what each kind of tampering must trigger.

Uses: conftest (Robot, clock, tiny_limit), roombalab.integrity, .retention, .snapshot, .anchors, .db.
"""

import hashlib
import json
import sqlite3

import pytest

from roombalab import anchors, config, integrity, retention, snapshot
from roombalab import db as database
from roombalab.db import chain_value, db, rows

OLD = "2020-01-01T00:00:00.000Z"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _recompute_from(seq: int) -> None:
    """What somebody with write access would do after a change: redo every later hash with the published formula."""
    prev = db.execute("SELECT chain_sha256 FROM raw_messages WHERE seq < ? ORDER BY seq DESC LIMIT 1", (seq,)).fetchone()
    prev = prev[0] if prev else None
    for r in rows("SELECT * FROM raw_messages WHERE seq >= ? ORDER BY seq", (seq,)):
        chain = chain_value(r["chain_version"], prev, r["seq"], r["received_at"], r["source"], r["operation"], r["transport"], r["raw_payload"])
        db.execute("UPDATE raw_messages SET raw_sha256=?, previous_chain_sha256=?, chain_sha256=? WHERE seq=?",
                   (_sha(r["raw_payload"]), prev, chain, r["seq"]))
        prev = chain


def _interleaved_and_pruned(roomba, clock) -> dict:
    """Old Wi-Fi and battery rows alternate, then only the Wi-Fi rows are deleted: lone rows between gaps."""
    clock(OLD)
    for i in range(4):
        roomba.signal(i)
        roomba.battery(90 + i)
    clock(None)
    roomba.signal(9)
    roomba.battery(50)
    return retention.check_and_prune()


@pytest.fixture
def wifi_only(monkeypatch, tiny_limit):
    monkeypatch.setattr(retention, "TIERS", retention.TIERS[:1])


def test_chain_formula_is_the_documented_one(roomba):
    """Recomputed here independently of the production code, from the README's description."""
    roomba.battery(80)
    roomba.battery(79)
    prev = None
    for r in rows("SELECT * FROM raw_messages ORDER BY seq"):
        fields = [2, prev, r["seq"], r["received_at"], r["source"], r["operation"], r["transport"], r["raw_payload"]]
        assert (r["previous_chain_sha256"], r["chain_sha256"]) == (prev, _sha(json.dumps(fields, separators=(",", ":"), ensure_ascii=False)))
        prev = r["chain_sha256"]


@pytest.mark.parametrize(("column", "value"), [
    ("raw_payload", "tampered"), ("received_at", "2015-01-01T00:00:00.000Z"), ("transport", "roombapy-cache"),
    ("source", "other"), ("operation", "mqtt:other")])
def test_a_changed_row_is_reported_whatever_the_column(roomba, column, value):
    for b in (90, 80, 70):
        roomba.battery(b)
    assert integrity.verify_chain()["ok"]
    db.execute(f"UPDATE raw_messages SET {column}=? WHERE seq=2", (value,))
    r = integrity.verify_chain()
    assert (r["ok"], r["break_at_seq"], r["checked"], r["break_count"]) == (False, 2, 1, 1)


def _write_with_formula_1(count: int) -> None:
    prev = None
    for seq in range(1, count + 1):
        raw = '{"state":{"reported":{"batPct":%d}}}' % seq
        chain = _sha(f"{prev or ''}|{seq}|roomba|mqtt:x|{raw}")
        db.execute("""INSERT INTO raw_messages(seq,received_at,source,operation,transport,raw_payload,raw_sha256,
                      previous_chain_sha256,chain_sha256) VALUES(?,?,'roomba','mqtt:x','mqtt/tls',?,?,?,?)""",
                   (seq, OLD, raw, _sha(raw), prev, chain))
        prev = chain


def test_a_log_started_with_the_old_formula_still_verifies_and_records_the_change(roomba):
    _write_with_formula_1(3)
    assert integrity.verify_chain()["ok"]
    integrity.record_formula_change()
    integrity.record_formula_change()  # at the next start: nothing more to record
    roomba.battery(80)
    events = rows("SELECT seq, raw_payload FROM raw_messages WHERE operation=?", (integrity.UPGRADE_OPERATION_NAME,))
    assert [e["seq"] for e in events] == [4] and json.loads(events[0]["raw_payload"])["last_seq"] == 3
    assert integrity.verify_chain()["ok"]


def test_a_new_row_cannot_be_passed_off_as_an_old_one(roomba):
    for b in (90, 80, 70):
        roomba.battery(b)
    db.execute("UPDATE raw_messages SET chain_version=1, received_at=? WHERE seq >= 2", (OLD,))
    _recompute_from(2)
    r = integrity.verify_chain()
    assert not r["ok"] and r["break_at_seq"] == 2 and "older chain formula" in r["reason"]


def test_deleted_last_rows_are_reported_and_their_numbers_are_not_used_again(roomba):
    for b in (90, 80, 70, 60, 50):
        roomba.battery(b)
    snapshot.take_snapshot()
    db.execute("DELETE FROM raw_messages WHERE seq >= 4")
    r = integrity.verify_chain()
    assert (r["ok"], r["break_at_seq"]) == (False, 4) and "last rows are missing" in r["reason"]
    anchors._newest_seq = None  # as after a restart
    roomba.battery(10)
    assert db.execute("SELECT MAX(seq) FROM raw_messages").fetchone()[0] == 6
    r = integrity.verify_chain()
    assert not r["ok"] and "4–5 are missing" in r["reason"]


def test_a_chain_recomputed_after_a_change_no_longer_matches_its_anchor(roomba):
    for b in (90, 80, 70):
        roomba.battery(b)
    snapshot.take_snapshot()
    assert integrity.verify_chain()["anchors"] == {"matched": 1, "deleted_rows": 0, "unreadable": 0, "newest_seq": 3}
    db.execute("UPDATE raw_messages SET raw_payload='{}' WHERE seq=2")
    _recompute_from(2)
    r = integrity.verify_chain()
    assert not r["ok"] and r["break_at_seq"] == 3 and "anchor" in r["reason"]


def test_an_anchor_line_cut_by_a_power_cut_does_not_spoil_the_next_one(roomba):
    roomba.battery(90)
    snapshot.take_snapshot()
    with config.ANCHOR_FILE.open("a") as f:
        f.write('{"app": "roombalab", "se')
    roomba.battery(80)
    snapshot.take_snapshot()
    r = integrity.verify_chain()
    assert r["ok"] and (r["anchors"]["matched"], r["anchors"]["unreadable"]) == (2, 1)


def test_a_row_between_two_deletions_cannot_be_rewritten_alone(roomba, clock, wifi_only):
    assert _interleaved_and_pruned(roomba, clock)["deleted_rows"] == 4
    r = integrity.verify_chain()
    assert r["ok"] and r["recorded_gaps"] == 4 and r["unchecked_edges"] == 0
    victim = rows("SELECT * FROM raw_messages WHERE seq=4")[0]
    raw = '{"state":{"reported":{"batPct":5}}}'
    chain = chain_value(2, victim["previous_chain_sha256"], 4, victim["received_at"], "roomba", victim["operation"], victim["transport"], raw)
    db.execute("UPDATE raw_messages SET raw_payload=?, raw_sha256=?, chain_sha256=? WHERE seq=4", (raw, _sha(raw), chain))
    r = integrity.verify_chain()
    assert (r["ok"], r["break_at_seq"]) == (False, 4) and "row rewritten" in r["reason"]


def test_archives_give_what_an_older_deletion_record_does_not_hold(roomba, clock, wifi_only):
    _interleaved_and_pruned(roomba, clock)
    record = rows("SELECT * FROM raw_messages WHERE operation=?", (retention.RETENTION_OPERATION_NAME,))[0]
    body = json.loads(record["raw_payload"])
    del body["range_previous_chain_sha256"]  # as written before 0.3
    config.ANCHOR_FILE.unlink()
    db.execute("UPDATE raw_messages SET raw_payload=? WHERE seq=?", (json.dumps(body), record["seq"]))
    _recompute_from(record["seq"])
    assert integrity.verify_chain()["unchecked_edges"] == 3  # the gap at seq 1 has no row before it
    r = integrity.verify_chain(archives=True)
    assert r["ok"] and r["unchecked_edges"] == 0 and r["archives"] == {"checked": 1, "expected": 1}


@pytest.mark.parametrize("damage", ["missing", "modified"])
def test_a_damaged_archive_is_reported_when_archives_are_read(roomba, clock, wifi_only, damage):
    name = _interleaved_and_pruned(roomba, clock)["archives"][0]
    path = config.ARCHIVE_DIR / name
    if damage == "missing":
        path.unlink()
    else:
        path.write_bytes(path.read_bytes() + b"x")
    assert integrity.verify_chain()["ok"]
    r = integrity.verify_chain(archives=True)
    assert not r["ok"] and damage in r["reason"]


def test_a_row_deleted_without_a_record_is_reported_and_later_rows_are_still_checked(roomba):
    for b in (90, 80, 70, 60):
        roomba.battery(b)
    db.execute("DELETE FROM raw_messages WHERE seq=2")
    db.execute("UPDATE raw_messages SET raw_payload='x' WHERE seq=4")
    r = integrity.verify_chain()
    assert "not recorded" in r["reason"] and [b["seq"] for b in r["breaks"]] == [3, 4]


def test_the_command_prints_the_result_and_fails_on_a_break(roomba, monkeypatch, capsys):
    roomba.battery(90)
    monkeypatch.setattr("sys.argv", ["integrity"])
    with pytest.raises(SystemExit) as e:
        integrity.main()
    assert e.value.code == 0 and json.loads(capsys.readouterr().out)["last_seq"] == 1
    db.execute("UPDATE raw_messages SET raw_payload='x'")
    with pytest.raises(SystemExit) as e:
        integrity.main()
    assert e.value.code == 1


# ---- creation of the database

def _connect_in(folder, monkeypatch, required=False):
    monkeypatch.setattr(config, "DB_PATH", folder / "db" / "roombalab.sqlite")
    monkeypatch.setattr(config, "SNAPSHOT_DIR", folder / "data" / "snapshots")
    monkeypatch.setattr(config, "ARCHIVE_DIR", folder / "data" / "archive")
    monkeypatch.setattr(config, "ANCHOR_FILE", folder / "data" / "anchors.jsonl")
    monkeypatch.setattr(config, "REQUIRE_EXISTING_DATABASE", required)
    conn = database.connect()
    conn.close()


def test_a_first_start_creates_the_database(tmp_path, monkeypatch, caplog):
    (tmp_path / "db").mkdir()
    _connect_in(tmp_path, monkeypatch)
    assert (tmp_path / "db" / "roombalab.sqlite").exists() and "New, empty database" in caplog.text
    _connect_in(tmp_path, monkeypatch, required=True)  # it exists now


def test_no_database_is_created_when_one_is_expected(tmp_path, monkeypatch):
    (tmp_path / "db").mkdir()
    with pytest.raises(RuntimeError, match="is its disk mounted"):
        _connect_in(tmp_path, monkeypatch, required=True)
    (tmp_path / "data" / "snapshots").mkdir(parents=True)
    (tmp_path / "data" / "snapshots" / "roombalab-latest.sqlite").touch()
    with pytest.raises(RuntimeError, match="earlier data exists"):
        _connect_in(tmp_path, monkeypatch)
    assert not list((tmp_path / "db").iterdir())


def test_a_missing_or_read_only_folder_gives_a_clear_error(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="must exist and be writable"):
        _connect_in(tmp_path, monkeypatch)


def test_a_database_from_0_2_gets_the_new_column_with_formula_1(tmp_path, monkeypatch):
    (tmp_path / "db").mkdir()
    old = sqlite3.connect(tmp_path / "db" / "roombalab.sqlite")
    old.executescript(database.SCHEMA.replace(",\n chain_version INTEGER NOT NULL DEFAULT 1", ""))
    old.execute("INSERT INTO raw_messages(seq,received_at,source,raw_payload,raw_sha256,chain_sha256) VALUES(1,'x','roomba','{}','h','c')")
    old.commit()
    old.close()
    _connect_in(tmp_path, monkeypatch)
    check = sqlite3.connect(tmp_path / "db" / "roombalab.sqlite")
    assert check.execute("SELECT chain_version FROM raw_messages").fetchall() == [(1,)]
    check.close()
