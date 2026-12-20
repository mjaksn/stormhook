"""Polling SPC mesoscale discussions for the configured point.

Every two minutes the NWS API's list of recent discussions is fetched, and the text of
each one not yet read, issued in the last twelve hours, is fetched once and checked
against the point (:mod:`stormhook.sources.spc_md`). A discussion that covers the point
is an item until its window closes; what the triggers report is delivered as
:class:`stormhook.polled.PolledSource` does.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path

import httpx2

from stormhook import polled
from stormhook.config import Settings, SpcMdTrigger, Trigger
from stormhook.polled import DEADLINE_SECONDS, Compared, PolledSource
from stormhook.service import Service
from stormhook.sources import spc_md
from stormhook.sources.nws_alerts import FetchError
from stormhook.sources.spc_md import DiscussionItem

STATE_FILE = "spc-md.json"
POINT_FILE = "spc-md.point"
# Discussions are short-lived, often an hour or two, and the default staleness limit
# is 30 minutes.
POLL_SECONDS = 2 * 60.0
# Older ones have closed: a discussion's window is a few hours at most.
LOOK_BACK = timedelta(hours=12)
# Texts fetched at once: enough that a slow one holds up little, few enough to stay a
# polite client of the NWS API.
TEXT_FETCHES = 4
NAME = "SPC mesoscale discussions"


def has_unfinished(data_dir: Path, settings: Settings) -> bool:
    """Whether the discussions' saved state holds something to finish: see polled."""
    return polled.has_unfinished(data_dir, settings, STATE_FILE, POINT_FILE)


class SpcMdPoller(PolledSource):
    """Keeps the discussions covering the point, and the triggers' view, up to date."""

    source = spc_md.SOURCE
    name = NAME
    state_file = STATE_FILE
    point_file = POINT_FILE
    item_type = DiscussionItem
    log = logging.getLogger("stormhook.spc_md")

    def __init__(
        self,
        settings: Settings,
        data_dir: Path,
        *,
        service: Service,
        client: httpx2.AsyncClient | None = None,
        delivery_client: httpx2.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        interval: float = POLL_SECONDS,
    ) -> None:
        """Set up as :class:`stormhook.polled.PolledSource` does."""
        # Per product id: when it was issued, its discussion's key, and the discussion
        # if it covers the point or None if it does not, so each text is read once in
        # a run.
        self._read: dict[str, tuple[datetime, str, DiscussionItem | None]] = {}
        self._unreadable: set[str] = set()
        # Products whose text could not be fetched, logged once until it can be: since
        # when (monotonic), and the last good poll then, for the staleness email.
        self._failing: dict[str, tuple[float, datetime | None]] = {}
        # When each listed product whose text is still unread was issued: see compare.
        self._unread: list[datetime] = []
        super().__init__(
            settings,
            data_dir,
            service=service,
            interval=interval,
            client=client,
            delivery_client=delivery_client,
            sleep=sleep,
        )

    def reads(self, trigger: Trigger) -> bool:
        """Whether ``trigger`` is a mesoscale discussion trigger."""
        return isinstance(trigger, SpcMdTrigger)

    @property
    def stale(self) -> bool:
        """Whether the list, or a text listed in it, has gone unread too long.

        A text that keeps failing while the list answers would otherwise leave every
        poll looking good, with a discussion missed.
        """
        if super().stale:
            return True
        return not self.retired and bool(self._long_failing())

    def last_good(self) -> datetime | None:
        """Return the last good poll before what is now stale began failing."""
        last = self.last_success
        for _, then in self._long_failing():
            if then is None or last is None:
                return None
            last = min(last, then)
        return last

    def _long_failing(self) -> list[tuple[float, datetime | None]]:
        limit = 60.0 * self.staleness_minutes
        now = self._monotonic()
        return [f for f in self._failing.values() if now - f[0] > limit]

    @property
    def staleness_minutes(self) -> int:
        """The configured limit for discussions."""
        return self._settings.config.staleness.spc_md_minutes

    async def fetch(self) -> datetime | None:
        """Fetch the list, then the text of each recent discussion not yet read.

        A list that fails fails the poll. Texts are fetched a few at a time, so a slow
        one holds up only its own slot and not every request queued behind it. A text
        that fails to fetch is logged once and tried again at the next poll, without
        holding up the rest, until it has failed for longer than the staleness limit;
        one that cannot be read is logged once and not fetched again this run.
        """
        listed, served = await spc_md.fetch_list(
            self.client, contact=self.contact, deadline=DEADLINE_SECONDS
        )
        newest = max((entry.issued for entry in listed), default=None)
        # By product, so one listed twice is fetched once.
        wanted = {
            entry.product: entry
            for entry in listed
            if entry.product not in self._read
            and entry.product not in self._unreadable
            and (newest is None or entry.issued >= newest - LOOK_BACK)
        }
        slots = asyncio.Semaphore(TEXT_FETCHES)
        # Every fetch finishes before the first unexpected error is raised, so none is
        # left running to change what compare reads.
        outcomes = await asyncio.gather(
            *(self._fetch_text(entry, slots) for entry in wanted.values()),
            return_exceptions=True,
        )
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
        # Forget what has left the list, so the cache does not grow for ever.
        keep = {entry.product for entry in listed}
        self._read = {k: v for k, v in self._read.items() if k in keep}
        self._unreadable &= keep
        self._failing = {k: v for k, v in self._failing.items() if k in keep}
        self._unread = [e.issued for e in listed if e.product in self._failing]
        return served

    async def _fetch_text(self, entry: spc_md.Listed, slots: asyncio.Semaphore) -> None:
        """Fetch and read one discussion's text, once a slot is free."""
        async with slots:
            try:
                text = await spc_md.fetch_text(
                    self.client, entry.product, contact=self.contact, deadline=DEADLINE_SECONDS
                )
            except FetchError as e:
                if entry.product not in self._failing:
                    self.log.warning("Could not fetch an SPC mesoscale discussion (%s)", e)
                    self._failing[entry.product] = (self._monotonic(), self.last_success)
                return
        self._failing.pop(entry.product, None)
        try:
            key, item = spc_md.read(
                text, entry.issued, latitude=self.latitude, longitude=self.longitude
            )
            self._read[entry.product] = (entry.issued, key, item)
        except ValueError as e:
            self.log.warning("Could not read an SPC mesoscale discussion (%s)", e)
            self._unreadable.add(entry.product)

    def compare(self, now: datetime) -> Compared:
        """Compare the discussions covering the point with those held.

        Where a discussion was corrected, the newest product under its key decides. A
        product's discussion is known only once its text is read, so while a text
        issued after a discussion's newest product read is still unread, that may be
        its correction: the discussion is left as it is, still ending when its window
        closes, rather than set back to an older version after a restart, or started
        again from one a correction since moved off the point.
        """
        newest: dict[str, tuple[datetime, DiscussionItem | None]] = {}
        for issued, key, item in sorted(self._read.values(), key=lambda read: read[0]):
            newest[key] = (issued, item)
        latest_unread = max(self._unread, default=None)
        current: dict[str, DiscussionItem] = {}
        withdrawn: set[str] = set()
        for key, (issued, item) in newest.items():
            if latest_unread is not None and latest_unread > issued:
                if key in self.items:
                    current[key] = self.items[key]
            elif item is None:
                withdrawn.add(key)
            else:
                current[key] = item
        result = spc_md.diff(self.items, current, now=now, ended=self.ended, withdrawn=withdrawn)
        return Compared(result.changes, result.tracked, result.ended, set(result.tracked))


__all__ = ["NAME", "POINT_FILE", "STATE_FILE", "FetchError", "SpcMdPoller", "has_unfinished"]
