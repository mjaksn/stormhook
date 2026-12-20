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
        # Per product id: the discussion if it covers the point, or None if it does
        # not, so each text is read once in a run.
        self._read: dict[str, DiscussionItem | None] = {}
        self._unreadable: set[str] = set()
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
    def staleness_minutes(self) -> int:
        """The configured limit for discussions."""
        return self._settings.config.staleness.spc_md_minutes

    async def fetch(self) -> datetime | None:
        """Fetch the list, then the text of each recent discussion not yet read.

        A list that fails fails the poll. A text that fails is tried again at the next
        poll; one that cannot be read is logged once and not fetched again this run.
        """
        listed, served = await spc_md.fetch_list(
            self.client, contact=self.contact, deadline=DEADLINE_SECONDS
        )
        newest = max((entry.issued for entry in listed), default=None)
        for entry in listed:
            if entry.product in self._read or entry.product in self._unreadable:
                continue
            if newest is not None and entry.issued < newest - LOOK_BACK:
                continue
            text = await spc_md.fetch_text(
                self.client, entry.product, contact=self.contact, deadline=DEADLINE_SECONDS
            )
            try:
                self._read[entry.product] = spc_md.parse(
                    text, entry.issued, latitude=self.latitude, longitude=self.longitude
                )
            except ValueError as e:
                self.log.warning("Could not read an SPC mesoscale discussion (%s)", e)
                self._unreadable.add(entry.product)
        # Forget what has left the list, so the cache does not grow for ever.
        keep = {entry.product for entry in listed}
        self._read = {k: v for k, v in self._read.items() if k in keep}
        self._unreadable &= keep
        return served

    def compare(self, now: datetime) -> Compared:
        """Compare the discussions covering the point with those held."""
        current = {item.id: item for item in self._read.values() if item is not None}
        result = spc_md.diff(self.items, current, now=now, ended=self.ended)
        return Compared(result.changes, result.tracked, result.ended, set(result.tracked))


__all__ = ["NAME", "POINT_FILE", "STATE_FILE", "FetchError", "SpcMdPoller", "has_unfinished"]
