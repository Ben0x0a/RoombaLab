"""Messages when the lab stops recording: only changes are told, a restart loop is told once, nothing blocks or leaks.

Uses: roombalab.notify, roombalab.health, roombalab.server; a fake channel in the place of Telegram (no network).
"""

import asyncio
import json

import pytest
from run_notifier.app import notifier
from run_notifier.channels.base import Delivery, Outcome

from roombalab import config, health, notify, robot, server
from roombalab.health import CollectorState


class Channel:
    """Keeps what it is given."""

    SECRETS, OPTIONAL, sent = {"bot_token": "TELEGRAM_BOT_TOKEN"}, frozenset(), []

    def __init__(self, secrets):
        pass

    def send(self, route, notices):
        self.sent.extend((n.kind.value, n.text) for n in notices)
        return Delivery(Outcome.SENT, len(notices))

    def probe(self):
        return "a chat"


@pytest.fixture
def sent(monkeypatch, tmp_path):
    monkeypatch.setattr(Channel, "sent", [])
    monkeypatch.setitem(notifier.CHANNELS, "telegram", Channel)
    monkeypatch.setattr(config, "NOTIFY_HOME", tmp_path)
    for name in ("RUN_NOTIFIER_HOME", "RUN_NOTIFIER_CONFIG", "HEARTBEAT_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RUN_NOTIFIER_MODE", "own")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:test")
    return Channel.sent


def test_a_problem_is_told_when_it_starts_and_when_it_is_over(sent):
    health.note_robot_message()
    notify.tell(CollectorState.CONNECTED)
    assert sent == []
    for failures in range(3):  # "1 message(s)…", then 2, then 3: one problem
        health.note_write_failure()
        notify.tell(CollectorState.CONNECTED)
    assert sent == [("new", "1 message(s) could not be stored since the start")]
    health.reset()
    notify.tell(CollectorState.CONNECTED)
    assert [kind for kind, _ in sent] == ["new", "resolved"]


def test_a_recording_that_ends_at_every_start_is_told_once(sent, monkeypatch):
    async def ends():
        raise RuntimeError("boom")

    async def starts_and_stops():
        async with server.lifespan(server.app):
            await asyncio.sleep(0.05)

    monkeypatch.setattr(robot, "run", ends)
    for _ in range(3):
        monkeypatch.setattr(server, "_collector_ended", False)
        asyncio.run(starts_and_stops())
    assert sent == [("new", "collector: ended unexpectedly")]


def test_an_ordinary_stop_says_nothing(sent, monkeypatch):
    async def runs():
        await asyncio.sleep(60)

    async def starts_and_stops():
        async with server.lifespan(server.app):
            await asyncio.sleep(0.05)

    monkeypatch.setattr(robot, "run", runs)
    asyncio.run(starts_and_stops())
    assert sent == []


def test_the_health_is_reported_again_and_again_without_blocking(sent, monkeypatch):
    told = []
    monkeypatch.setattr(config, "NOTIFY_MINUTES", 0.0002)
    monkeypatch.setattr(notify, "tell", told.append)

    async def for_a_moment():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(notify.watch(lambda: CollectorState.CONNECTED), 0.3)

    asyncio.run(for_a_moment())
    assert len(told) > 1 and set(told) == {CollectorState.CONNECTED}


def test_shared_leaves_a_report_without_the_robots_secrets(sent, monkeypatch, tmp_path):
    monkeypatch.setenv("RUN_NOTIFIER_MODE", "shared")
    monkeypatch.setattr(config, "ROOMBA_BLID", "blid-secret")
    health.note_job("Database snapshot", "OSError: blid-secret pw-secret")  # pw-secret: ROOMBA_PASSWORD (conftest)
    notify.tell(CollectorState.CONNECTED)
    (path,) = (tmp_path / "reports/roombalab").glob("*_recording.json")
    content = json.loads(path.read_text())
    assert content["status"] == "issues" and sent == []
    assert content["alerts"][0]["text"] == "Database snapshot failed: OSError: <secret> <secret>"


def test_off_is_the_default(sent, monkeypatch, tmp_path):
    monkeypatch.delenv("RUN_NOTIFIER_MODE")
    notify.tell(CollectorState.REJECTED)
    assert sent == [] and list(tmp_path.iterdir()) == []


def test_the_command_says_how_it_is_set_up_and_sends_a_test(sent, monkeypatch, capsys):
    assert notify.main() == 0 and capsys.readouterr().out == "own: a chat\n"
    assert sent == [("event", "test message: RoombaLab can reach you")]
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    assert notify.main() == 1 and "TELEGRAM_BOT_TOKEN" in capsys.readouterr().err
