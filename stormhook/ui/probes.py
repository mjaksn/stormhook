"""Testing a trigger's target from the settings UI.

A test sends the trigger's payload, made up and flagged with ``delivery.test``, to its
target once, with no retries. A 2xx says only that the receiver answered: Home
Assistant answers 200 whether or not an automation exists or ran. For a trigger that
expects a callback, the test carries a callback of its own, a URL or an MQTT topic or
both, and waits for it, so one that comes says the automation ran and confirmed it.

A test's callback token is random, held in memory only, and good for one call until
the test's wait ends. It is not a delivery's token, so a test never touches
``callbacks.json``, the outbox or the failure email.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Literal

import httpx2

from stormhook.callbacks import new_token, ways
from stormhook.clock import stamp
from stormhook.config import Settings, Trigger
from stormhook.delivery import DEADLINE_SECONDS, TIMEOUT_SECONDS
from stormhook.history import Entry, History
from stormhook.samples import sample_payload

log = logging.getLogger("stormhook.ui")

# Tests remembered at once, and how long a finished one is shown.
KEEP = 20
SHOWN_SECONDS = 600.0
# The longest a test waits for its callback, whatever the configured timeout.
LONGEST_WAIT_SECONDS = 300
# With a broker and no callback address, while nothing is polled.
NO_WAY_BACK = (
    "The test was not sent. This trigger expects a callback, which would come over the MQTT"
    " broker, and stormhook listens there only while it polls. Set the location and the"
    " contact address on the settings page first, or an address receivers call back to."
)

State = Literal["sending", "waiting", "succeeded", "failed"]


@dataclass
class Probe:
    """One test: where it stands and what to tell the person who started it."""

    id: str
    trigger: str
    trigger_name: str
    target: str
    state: State = "sending"
    message: str = "Sending the test…"
    # What the history keeps, where the message quotes the receiver's own words.
    recorded: str | None = None
    token: str | None = None
    deadline: float = 0.0
    ended: float | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def finished(self) -> bool:
        """Whether the test has its answer."""
        return self.state in ("succeeded", "failed")


class Probes:
    """The tests under way and just finished, and their callback tokens."""

    def __init__(
        self,
        *,
        client: httpx2.AsyncClient | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Set up with no test. ``client`` is for tests of this module."""
        self._client = client
        self._monotonic = monotonic
        self._clock = clock or (lambda: datetime.now(UTC))
        self._probes: dict[str, Probe] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    def get(self, probe_id: str) -> Probe | None:
        """Return a test by its id, if it is still remembered."""
        return self._probes.get(probe_id)

    def start(
        self,
        trigger: Trigger,
        settings: Settings,
        history: History | None,
        *,
        zone: tzinfo | None = None,
        listening: bool = False,
    ) -> Probe | None:
        """Start a test of ``trigger``'s target and return it, or None if too many run.

        ``listening`` says that the test may name the MQTT topic to call back on, if a
        broker is set: nothing takes callbacks there while no source is polled, and see
        :attr:`stormhook.callbacks.Callbacks.over_mqtt`.
        ``zone`` is the point's time zone, for the made-up item's dates, if known.
        """
        self._prune()
        if len(self._probes) >= KEEP:
            return None
        probe = Probe(
            id=secrets.token_urlsafe(12),
            trigger=trigger.id,
            trigger_name=trigger.name,
            target=trigger.target,
        )
        self._probes[probe.id] = probe
        task = asyncio.create_task(self._run(probe, trigger, settings, history, zone, listening))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return probe

    def takes(self, token: str) -> bool:
        """Say whether ``token`` is a test's callback still awaited."""
        return self._waiting(token) is not None

    def receive(self, token: str, status: str, reason: str | None) -> bool:
        """Take a test's callback. Return False if no test awaits ``token``."""
        probe = self._waiting(token)
        if probe is None:
            return False
        probe.token = None
        if status == "succeeded":
            self._finish(probe, "succeeded", "The automation ran and called back.")
        else:
            # The reason is the receiver's own words, shown to the person who asked.
            said = f": {reason[:300]}" if reason else "."
            self._finish(probe, "failed", f"The automation called back to say it failed{said}")
            # The reason could quote anything, a URL or a token included, so the
            # history, kept on disk, gets the outcome without it.
            probe.recorded = "The automation called back to say it failed."
        return True

    async def aclose(self) -> None:
        """Stop every test under way and release the client."""
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def _waiting(self, token: str) -> Probe | None:
        if not token.isascii():
            # Never one of ours, and compare_digest refuses to compare it.
            return None
        now = self._monotonic()
        for probe in self._probes.values():
            if (
                probe.token is not None
                and probe.state == "waiting"
                and secrets.compare_digest(probe.token, token)
                and now < probe.deadline
            ):
                return probe
        return None

    def _prune(self) -> None:
        """Forget finished tests: those shown long enough, then the oldest, to make room.

        A test still under way is never forgotten, since its callback would then be
        turned away.
        """
        now = self._monotonic()
        for probe_id, probe in list(self._probes.items()):
            if probe.ended is not None and now - probe.ended > SHOWN_SECONDS:
                del self._probes[probe_id]
        finished = [i for i, p in self._probes.items() if p.finished]
        while len(self._probes) >= KEEP and finished:
            del self._probes[finished.pop(0)]

    def _finish(self, probe: Probe, state: State, message: str) -> None:
        if probe.finished:
            # The first answer stands: a callback can come before the response does.
            return
        probe.state = state
        probe.message = message
        probe.token = None
        probe.ended = self._monotonic()
        probe.done.set()

    async def _run(
        self,
        probe: Probe,
        trigger: Trigger,
        settings: Settings,
        history: History | None,
        zone: tzinfo | None,
        listening: bool,
    ) -> None:
        try:
            await self._send(probe, trigger, settings, zone, listening)
        except asyncio.CancelledError:
            self._finish(probe, "failed", "The test was stopped: stormhook started again.")
            raise
        except Exception as e:
            log.error("The test of trigger %s failed (%s)", trigger.id, type(e).__name__)
            self._finish(probe, "failed", f"An error in stormhook ({type(e).__name__}).")
        finally:
            if history is not None:
                history.add(
                    Entry(
                        at=self._clock(),
                        trigger=trigger.id,
                        trigger_name=trigger.name,
                        target=trigger.target,
                        transition="started",
                        about="A test from the settings UI",
                        outcome=probe.recorded or probe.message,
                        result="sent" if probe.state == "succeeded" else "failed",
                        test=True,
                    )
                )

    async def _send(
        self,
        probe: Probe,
        trigger: Trigger,
        settings: Settings,
        zone: tzinfo | None,
        listening: bool,
    ) -> None:
        url = settings.target_url(trigger.target)
        if url is None:
            self._finish(probe, "failed", "The target has no URL.")
            return
        now = self._clock()
        broker = settings.config.mqtt if listening else None
        wait = min(settings.config.callbacks.timeout_seconds, LONGEST_WAIT_SECONDS)
        callback = None
        if trigger.expect_callback:
            token = new_token()
            callback = ways(
                token,
                stamp(now + timedelta(seconds=wait)),
                base_url=settings.config.callbacks.base_url,
                mqtt_topic=broker.callbacks if broker is not None else None,
            )
            if callback is None:
                # Sent without one, the receiver's answer alone would pass for a
                # callback, which this trigger is there to tell apart.
                self._finish(probe, "failed", NO_WAY_BACK)
                return
            probe.token = token
        payload = sample_payload(trigger, settings, now, callback, zone=zone)
        client = self._client or httpx2.AsyncClient(timeout=TIMEOUT_SECONDS)
        try:
            # Waiting before the request, so a fast automation's callback is taken.
            if probe.token is not None:
                probe.state = "waiting"
                probe.deadline = self._monotonic() + wait
            async with asyncio.timeout(DEADLINE_SECONDS):
                response = await client.post(url, json=payload)
        except TimeoutError:
            self._finish(probe, "failed", "The receiver did not answer in time.")
            return
        except httpx2.HTTPError as e:
            # The type only: the text can quote the URL, which is the target's key.
            self._finish(
                probe, "failed", f"The receiver could not be reached ({type(e).__name__})."
            )
            return
        finally:
            if self._client is None:
                await client.aclose()
        status = response.status_code
        if not 200 <= status < 300:
            hint = (
                " Check the target's URL and the automation's allowed methods."
                if status in (400, 404, 405)
                else ""
            )
            self._finish(probe, "failed", f"The receiver answered HTTP {status}.{hint}")
            return
        if probe.token is None:
            self._finish(
                probe,
                "succeeded",
                f"The receiver answered HTTP {status}. That shows it got the test, "
                "not that an automation ran.",
            )
            return
        if probe.finished:
            # The callback came before the answer did.
            return
        probe.message = (
            f"The receiver answered HTTP {status}. Waiting up to {wait} seconds for "
            "the automation to call back…"
        )
        try:
            # What is left of the wait the payload's expires_at announced.
            left = max(0.0, probe.deadline - self._monotonic())
            await asyncio.wait_for(probe.done.wait(), timeout=left)
        except TimeoutError:
            self._finish(
                probe,
                "failed",
                f"No callback within {wait} seconds. Check that the automation's last "
                "action calls back, by MQTT or to the callback URL.",
            )
