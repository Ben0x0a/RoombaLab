"""Tells when the lab stops recording: the verdict of roombalab.health, given to run-notifier every few minutes.

Used by: roombalab.server (watch, tell_end); by hand (python -m roombalab.notify: says how it is set up, sends a test).
Uses: run_notifier (vendor/), roombalab.config (NOTIFY_*, ROOMBA_BLID), roombalab.health.

The environment chooses who sends (.env): RUN_NOTIFIER_MODE = own (RoombaLab itself), shared (the notifier of the
machine) or off (default). Only changes are sent: a problem that appears, lasts (once a day) or is over.

WHY health's verdict and nothing else: the page, the health check and the messages then always agree.
"""

import asyncio
import sys
from collections.abc import Callable

from run_notifier import Alert, ChannelError, Notifier, hide

from roombalab import config, health
from roombalab.health import CollectorState

APP_NAME = "roombalab"
JOB_NAME = "recording"


def _notifier() -> Notifier:
    hide(config.ROOMBA_BLID)  # a secret whose name does not say so
    return Notifier.from_environment(APP_NAME, config.NOTIFY_HOME)


def tell(collector: CollectorState) -> None:
    """Reports the health of now. Never raises: a message that cannot be sent is logged and waits for the next call."""
    verdict = health.report(collector)
    # Alert.of: the same sentence with another number of minutes or messages is the same problem, told once.
    alerts = [Alert.of(problem) for problem in verdict["problems"]]
    if collector is CollectorState.ENDED:
        status = "failed"
    else:
        status = "issues" if alerts else "ok"
    digest = f"{collector}, last robot message {verdict['last_message_at'] or 'none since the start'}"
    _notifier().report(JOB_NAME, status, alerts=alerts, digest=digest)


async def watch(collector_state: Callable[[], CollectorState]) -> None:
    """Calls tell() every NOTIFY_MINUTES, in a worker thread: sending can take seconds, the robot does not wait.

    WHY the first call comes after a full interval: a program that ends and is started again and again never gets that
    far, so tell_end() is told once, instead of "over" and "new" at every start.
    """
    while True:
        await asyncio.sleep(config.NOTIFY_MINUTES * 60)
        await asyncio.to_thread(tell, collector_state())


async def tell_end() -> None:
    """The recording ended on an unexpected error; the process is about to stop."""
    await asyncio.to_thread(tell, CollectorState.ENDED)


def main() -> int:
    notifier = _notifier()
    try:
        print(notifier.check())
    except ChannelError as e:
        print(e, file=sys.stderr)
        return 1
    return 0 if notifier.report("test", "ok", events=["test message: RoombaLab can reach you"]) else 1


if __name__ == "__main__":
    sys.exit(main())
