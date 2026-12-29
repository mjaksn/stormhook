"""What every source shares, and running them together.

A :class:`Service` holds the parts no one source owns: the time stormhook trusts
(:class:`stormhook.clock.TrustedClock`), the callbacks
(:class:`stormhook.callbacks.Callbacks`), which take any source's deliveries at one
endpoint or over MQTT, the failure email (:class:`stormhook.mail.Mailer`), if email is set up,
the sensors (:class:`stormhook.mqtt.Publisher`), if an MQTT broker is, and the notifications
in Home Assistant (:class:`stormhook.notifications.Notifier`), in the Home Assistant app.
Each source's poller registers with it and keeps its own state file, outbox and sender.
NWS alerts are always polled, and every other source while an enabled trigger reads it
or its state file holds something left to finish.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from stormhook import mail
from stormhook.callbacks import Callbacks, load_key
from stormhook.clock import TrustedClock
from stormhook.config import Settings, Trigger
from stormhook.delivery import Item, Sender, Sent
from stormhook.history import History

if TYPE_CHECKING:
    from stormhook.mqtt import Publisher
    from stormhook.notifications import Notifier

log = logging.getLogger("stormhook.callbacks")

# The longest a source's first poll waits for the callbacks the MQTT broker kept.
KEPT_SECONDS = 5.0


def _utcnow() -> datetime:
    return datetime.now(UTC)


async def run_together(tasks: set[asyncio.Task[None]], cleanup: Callable[[], None]) -> None:
    """Run ``tasks`` until one ends, then stop the rest and raise what it ended with.

    ``cleanup`` runs first when they stop, however that happens, and the rest are
    cancelled and awaited after it.
    """
    # Not a TaskGroup: that would report the end as an ExceptionGroup, and the log line
    # for it names only the exception's type.
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        cleanup()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class Source(Protocol):
    """One source's poller, as the service runs it."""

    @property
    def source(self) -> str:
        """The source's name, as its items and callback records carry it."""
        ...

    @property
    def sender(self) -> Sender:
        """The sender for this source's deliveries."""
        ...

    @property
    def stale(self) -> bool:
        """Whether the source has gone unfetched, or unread in part, for too long."""
        ...

    @property
    def trouble(self) -> str | None:
        """What to tell the owner while the source is stale, and None while it is not.

        In the failure email's words, as of the last time staleness was checked.
        """
        ...

    @property
    def sound(self) -> bool:
        """Whether the source is known to be fine: read whole since the start, not stale."""
        ...

    @property
    def items(self) -> Mapping[str, Item]:
        """The items in force at the last good poll, by id."""
        ...

    @property
    def sent(self) -> Sent:
        """What each trigger has started and not yet ended, by the trigger's id."""
        ...

    def current(self, trigger: Trigger) -> bool:
        """Whether what ``trigger`` reads has been read since the start and is not stale."""
        ...

    async def run(self) -> None:
        """Poll, and send what the triggers report, until cancelled."""
        ...

    async def aclose(self) -> None:
        """Release what the poller holds."""
        ...


class Service:
    """The shared parts, and the sources' pollers, run together."""

    def __init__(
        self,
        settings: Settings,
        data_dir: Path,
        *,
        clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] | None = None,
        mailer: mail.Mailer | None = None,
        callback_key: bytes | None = None,
        notifier: Notifier | None = None,
    ) -> None:
        """Set up the shared parts, with no source yet.

        ``clock`` is the wall clock, and ``monotonic`` the clock deadlines run on; by
        default the system's. ``mailer`` sends the failure email, if email is set up.
        ``notifier`` makes the notifications in Home Assistant, in its app.
        ``callback_key`` is the key callback tokens are made with; without one it is
        read from ``data_dir``, or made there, and
        :class:`stormhook.callbacks.CallbackKeyError` says it cannot be.
        """
        self.settings = settings
        self.monotonic = monotonic = monotonic or time.monotonic
        self.clock = TrustedClock(clock or _utcnow, monotonic)
        self.mailer = mailer
        if mailer is not None:
            mailer.clock = self.clock.now
        self.notifier = notifier
        if notifier is not None:
            notifier.sources = lambda: self.sources
        self.callbacks = Callbacks(
            data_dir,
            callback_key if callback_key is not None else load_key(data_dir),
            base_url=settings.config.callbacks.base_url,
            mqtt_topic=settings.config.mqtt.callbacks if settings.config.mqtt else None,
            mqtt_heard=self._mqtt_heard,
            timeout=settings.config.callbacks.timeout_seconds,
            report=self._report if mailer is not None or notifier is not None else None,
            # Deadlines are stamped and read by the time sources are judged by, since a
            # Pi's clock can be far off until NTP syncs.
            clock=self.clock.now,
            monotonic=monotonic,
        )
        self.callbacks.event_clock = self.clock.now
        # Every source's outcomes, newest first, for the settings UI.
        self.history = History(data_dir)
        self.callbacks.history = self.history
        self.sources: list[Source] = []
        # Publishes the triggers as Home Assistant sensors, if an MQTT broker is set.
        self.publisher: Publisher | None = None
        self._unpolled_started = False

    def _report(self, event: mail.Event) -> None:
        """Pass ``event`` to the failure email and to Home Assistant's notifications."""
        if self.mailer is not None:
            self.mailer.report(event)
        if self.notifier is not None:
            self.notifier.report(event)

    def _mqtt_heard(self) -> bool:
        """Whether a callback published to the broker would be taken before long."""
        return self.publisher is not None and self.publisher.hears

    async def kept_callbacks(self, source: str) -> None:
        """Wait a moment for the callbacks the MQTT broker kept while stormhook was away.

        For ``source``'s poller to call before its first poll, which is when what it
        waited for before a restart is timed and its saved deliveries are sent again:
        a callback the broker kept says that one of those arrived, and has to be taken
        first. Only where the source has such a callback due, or one that nothing polls
        now has, since the first good poll of any times those too. For
        :data:`KEPT_SECONDS` at most, so a broker that does not answer holds a start up
        by no more, and nothing else ever waits for it.
        """
        publisher = self.publisher
        others = {s.source for s in self.sources} - {source}
        if publisher is None or all(r.source in others for r in self.callbacks.records):
            return
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(KEPT_SECONDS):
                await publisher.caught_up.wait()

    @property
    def owed(self) -> set[str]:
        """The ids of the targets that something is still to be sent to.

        One can be gone from the settings by now: its last delivery then fails, and must
        not go to a new target instead.
        """
        started = {
            was.target
            for source in self.sources
            for memo in source.sent.values()
            for was in memo.items.values()
        }
        return started | {d.target for source in self.sources for d in source.sender.pending}

    @property
    def stale(self) -> bool:
        """Whether any source has gone too long without being fetched and read whole."""
        return any(source.stale for source in self.sources)

    @property
    def stale_sources(self) -> list[str]:
        """The names of the sources that are stale, as items carry them, in order."""
        return sorted(source.source for source in self.sources if source.stale)

    @property
    def failed_deliveries(self) -> int:
        """The deliveries that have failed since the start, over every source."""
        return sum(source.sender.failed for source in self.sources)

    def start_callbacks(self, source: str, pending: Iterable[str]) -> None:
        """Time what ``source`` waited for before a restart, at its first good poll.

        ``pending`` is the ids in its outbox: see
        :meth:`stormhook.callbacks.Callbacks.start`. The first call also times the
        records kept for each source that has no poller this run, such as one no
        trigger reads any more (see
        :meth:`stormhook.callbacks.Callbacks.start_unpolled`), even if timing
        ``source``'s own fails: otherwise their misses would never be reported and
        they would never be dropped. A fault timing one of them is logged, and the rest
        are still timed.
        """
        try:
            self.callbacks.start(pending, source=source)
        finally:
            if not self._unpolled_started:
                self._unpolled_started = True
                self._start_unpolled()

    def _start_unpolled(self) -> None:
        polled = {s.source for s in self.sources}
        for other in sorted({r.source for r in self.callbacks.records} - polled):
            try:
                self.callbacks.start_unpolled(other)
            except Exception as e:
                # Its records wait for the next start. The type only: the text could
                # quote anything.
                log.error(
                    "Could not time the callbacks kept for %s, which nothing polls (%s)",
                    other,
                    type(e).__name__,
                )

    async def run(self) -> None:
        """Run every source, and the email, sensors and notifications set up, until cancelled.

        Any one ending stops them all, and raises what it ended with.
        """
        tasks = {asyncio.create_task(source.run(), name="source") for source in self.sources}
        if self.mailer is not None:
            tasks.add(asyncio.create_task(self.mailer.run(), name="email"))
        if self.publisher is not None:
            tasks.add(asyncio.create_task(self.publisher.run(), name="sensors"))
        if self.notifier is not None:
            tasks.add(asyncio.create_task(self.notifier.run(), name="notifications"))
        await run_together(tasks, self.callbacks.stop)

    async def aclose(self) -> None:
        """Release every source's clients, and finish saving what callbacks are due.

        Every source is closed even if one fails; the first failure is raised after.
        """
        errors: list[Exception] = []
        try:
            for source in self.sources:
                try:
                    await source.aclose()
                except Exception as e:
                    errors.append(e)
        finally:
            try:
                await self.callbacks.aclose()
            finally:
                try:
                    await self.history.aclose()
                finally:
                    if self.notifier is not None:
                        await self.notifier.aclose()
        if errors:
            raise errors[0]
