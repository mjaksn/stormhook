"""What every source shares, and running them together.

A :class:`Service` holds the parts no one source owns: the time stormhook trusts
(:class:`stormhook.clock.TrustedClock`), the callbacks
(:class:`stormhook.callbacks.Callbacks`), which take any source's deliveries at one
endpoint, and the failure email (:class:`stormhook.mail.Mailer`), if email is set up.
Each source's poller registers with it and keeps its own state file, outbox and sender.
NWS alerts is the only source so far.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from stormhook import mail
from stormhook.callbacks import Callbacks, load_key
from stormhook.clock import TrustedClock
from stormhook.config import Settings
from stormhook.delivery import Sender


def _utcnow() -> datetime:
    return datetime.now(UTC)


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
        """Whether no fetch has succeeded for longer than this source's limit."""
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
    ) -> None:
        """Set up the shared parts, with no source yet.

        ``clock`` is the wall clock, and ``monotonic`` the clock deadlines run on; by
        default the system's. ``mailer`` sends the failure email, if email is set up.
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
        self.callbacks = Callbacks(
            data_dir,
            callback_key if callback_key is not None else load_key(data_dir),
            base_url=settings.config.callbacks.base_url,
            timeout=settings.config.callbacks.timeout_seconds,
            report=mailer.report if mailer is not None else None,
            # Deadlines are stamped and read by the time sources are judged by, since a
            # Pi's clock can be far off until NTP syncs.
            clock=self.clock.now,
            monotonic=monotonic,
        )
        self.callbacks.event_clock = self.clock.now
        self.sources: list[Source] = []
        self._unpolled_started = False

    @property
    def stale(self) -> bool:
        """Whether any source has gone without a successful fetch for too long."""
        return any(source.stale for source in self.sources)

    @property
    def failed_deliveries(self) -> int:
        """The deliveries that have failed since the start, over every source."""
        return sum(source.sender.failed for source in self.sources)

    def start_callbacks(self, source: str, pending: Iterable[str]) -> None:
        """Time what ``source`` waited for before a restart, at its first good poll.

        ``pending`` is the ids in its outbox: see
        :meth:`stormhook.callbacks.Callbacks.start`. The first call also times the
        records kept for a source that has no poller this run, such as one no trigger
        reads any more, even if timing ``source``'s own fails: otherwise their misses
        would never be reported and they would never be dropped. Its outbox is not
        read, so only what was answered or reported is timed. A record still being
        sent, or confirmed, is left as it is for that source's own poller, since its
        delivery may still be in that outbox: dropped now, a confirmation would let a
        later run send the delivery again.
        """
        try:
            self.callbacks.start(pending, source=source)
        finally:
            if not self._unpolled_started:
                self._unpolled_started = True
                self._start_unpolled()

    def _start_unpolled(self) -> None:
        polled = {s.source for s in self.sources}
        records = self.callbacks.records
        for other in sorted({r.source for r in records} - polled):
            # Passed as still in the outbox, which start() leaves untouched.
            held = [
                r.delivery
                for r in records
                if r.source == other and r.state in {"sending", "confirmed"}
            ]
            self.callbacks.start(held, source=other)

    async def run(self) -> None:
        """Run every source, and the failure email if set up, until cancelled.

        Any one ending stops them all, and raises what it ended with.
        """
        # Not a TaskGroup: that would report the end as an ExceptionGroup, and the log
        # line for it names only the exception's type.
        tasks = {asyncio.create_task(source.run(), name="source") for source in self.sources}
        if self.mailer is not None:
            tasks.add(asyncio.create_task(self.mailer.run(), name="email"))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            self.callbacks.stop()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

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
            await self.callbacks.aclose()
        if errors:
            raise errors[0]
