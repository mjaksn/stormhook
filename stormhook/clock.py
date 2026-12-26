"""The time stormhook judges weather data by, which a Raspberry Pi's clock may not be.

A Pi has no clock of its own to start from, so until NTP first syncs its wall clock
can be far off. :class:`TrustedClock` checks the wall clock against the time a source's
server gives with each answer, the NWS API's or the SPC's, and uses the server's while
the two disagree. :func:`stamp` writes a time as every payload carries it.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

# How far the wall clock may be from a server's before the server's is used instead.
# The server's time counts any Age a cache adds, so a cached copy does not make it this
# far behind.
CLOCK_TOLERANCE = timedelta(minutes=5)
# How close the two must come before the system clock is trusted again.
CLOCK_AGREES = timedelta(minutes=1)

log = logging.getLogger("stormhook.nws_alerts")


def _utcnow() -> datetime:
    return datetime.now(UTC)


def stamp(value: datetime) -> str:
    """Write ``value`` as a payload's time: UTC, to the second, with a ``Z``."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class TrustedClock:
    """The wall clock, or the time a source's server gave while the wall clock is off.

    Shared by everything that reads a source, stamps a delivery or times a callback,
    so they all tell the same time. Kept only while stormhook runs.
    """

    def __init__(
        self,
        clock: Callable[[], datetime] = _utcnow,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Start trusting ``clock``; ``monotonic`` carries a server's time forward."""
        self._clock = clock
        self._monotonic = monotonic
        # While the system clock is off: the server's time at the last answer, and the
        # monotonic clock then. Kept so the failure email, sent when no answer is
        # coming, still tells the time by the clock the sources are judged by; carried
        # forward on the monotonic clock, since NTP may put the system clock right
        # before another answer says so.
        self._anchor: tuple[datetime, float] | None = None
        self._clock_off = False
        # The time a source was last judged by: it does not step back by a little.
        self._judged: datetime | None = None

    def now(self) -> datetime:
        """Return the time now by the clock the sources are judged by.

        The system clock, or while it is off the server's time as of the last answer,
        carried forward on the monotonic clock.
        """
        if self._anchor is None:
            return self._clock()
        api, then = self._anchor
        return api + timedelta(seconds=self._monotonic() - then)

    def judge(self, api: datetime | None) -> datetime:
        """Return the time to judge one answer by, given its server's time, ``api``.

        The wall clock, unless it is more than :data:`CLOCK_TOLERANCE` from ``api``;
        then the server's, until the two agree within :data:`CLOCK_AGREES`. With no
        ``api``, :meth:`now`. The time judged by never steps back by
        :data:`CLOCK_TOLERANCE` or less.
        """
        wall = self._clock()
        off = abs(api - wall) if api is not None else None
        # Trusted again only once the two agree well within the tolerance, so a clock
        # near it is not trusted and distrusted by turns as latency varies.
        if off is not None and off > CLOCK_TOLERANCE and not self._clock_off:
            log.warning(
                "The system clock is %d minutes off the time a source's server gave;"
                " judging by the server's time",
                round(off.total_seconds() / 60),
            )
            self._clock_off = True
        elif off is not None and off <= CLOCK_AGREES and self._clock_off:
            log.info("The system clock agrees with the sources' servers again")
            self._clock_off = False
        if api is not None:
            self._anchor = (api, self._monotonic()) if self._clock_off else None
            now = api if self._clock_off else wall
        else:
            # No Date to check by: while the system clock is known to be off, the last
            # server's time carried forward, not the clock it was found to be off from.
            now = self.now()
        # Nor does the time step back by a little when one clock is traded for the
        # other: an alert ended a minute ago would be in force again, and start again.
        # A larger step back is a clock put right, and is followed.
        last = self._judged
        if last is not None and timedelta(0) < last - now <= CLOCK_TOLERANCE:
            now = last
        self._judged = now
        return now
