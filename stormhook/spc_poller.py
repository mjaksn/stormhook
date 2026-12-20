"""Polling the SPC convective outlooks for the configured point.

Every five minutes the Day 1, 2 and 3 categorical files are fetched, each asking only
for a copy newer than the last one seen (:mod:`stormhook.sources.spc_outlook`), and
each forecast period is tracked as an item with the category at the point. Which
period is today's, tomorrow's or the day after's depends on the local date at the
point, so its time zone is looked up in the NWS API's ``/points`` once a day. What the
triggers report is delivered as :class:`stormhook.polled.PolledSource` does.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx2

from stormhook import polled
from stormhook.config import Settings
from stormhook.polled import DEADLINE_SECONDS, Compared, PolledSource
from stormhook.service import Service
from stormhook.sources import nws_forecast, spc_outlook
from stormhook.sources.spc_outlook import DAYS, OutlookDay, OutlookItem

STATE_FILE = "spc-outlook.json"
POINT_FILE = "spc-outlook.point"
# The files are cached for two minutes and issued a few times a day, at times that
# drift; the research round advises polling every five to ten minutes.
POLL_SECONDS = 5 * 60.0
LOOKUP_SECONDS = 24 * 60 * 60.0
NAME = "SPC outlooks"


def has_unfinished(data_dir: Path, settings: Settings) -> bool:
    """Whether the outlook's saved state holds something to finish: see polled."""
    return polled.has_unfinished(data_dir, settings, STATE_FILE, POINT_FILE)


class SpcOutlookPoller(PolledSource):
    """Keeps the SPC outlook at the point, and the triggers' view of it, up to date."""

    source = spc_outlook.SOURCE
    name = NAME
    state_file = STATE_FILE
    point_file = POINT_FILE
    item_type = OutlookItem
    log = logging.getLogger("stormhook.spc_outlook")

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
        self._zone: ZoneInfo | None = None
        self._looked_up = 0.0
        # Per file: what to ask with next, and the period it last held.
        self._asked: dict[OutlookDay, tuple[str | None, str | None]] = {}
        self._latest: dict[OutlookDay, OutlookItem] = {}
        super().__init__(
            settings,
            data_dir,
            service=service,
            interval=interval,
            client=client,
            delivery_client=delivery_client,
            sleep=sleep,
        )

    @property
    def staleness_minutes(self) -> int:
        """The configured limit for SPC outlooks."""
        return self._settings.config.staleness.spc_outlook_minutes

    def today(self, now: datetime) -> date | None:
        """Return the local date at the point, once its time zone is known."""
        return None if self._zone is None else now.astimezone(self._zone).date()

    async def fetch(self) -> datetime | None:
        """Look the time zone up if due, then fetch each day's file if it has changed.

        A file that fails fails the poll, and nothing is changed: a period read from
        only some of the files could look as if it had left them.
        """
        if self._zone is None or self._monotonic() - self._looked_up > LOOKUP_SECONDS:
            grid = await nws_forecast.fetch_point(
                self.client,
                latitude=self.latitude,
                longitude=self.longitude,
                contact=self.contact,
                deadline=DEADLINE_SECONDS,
            )
            self._zone = grid.zone
            self._looked_up = self._monotonic()
        served: datetime | None = None
        asked = dict(self._asked)
        latest = dict(self._latest)
        for day in DAYS:
            etag, modified = asked.get(day, (None, None))
            fetched = await spc_outlook.fetch(
                self.client, day, etag=etag, last_modified=modified, deadline=DEADLINE_SECONDS
            )
            served = served or fetched.served
            if fetched.body is None and day in latest:
                continue
            if fetched.body is None:
                # A 304 for a file never read this run: ask again in full next time.
                asked.pop(day, None)
                continue
            try:
                latest[day] = spc_outlook.parse(
                    fetched.body, day, latitude=self.latitude, longitude=self.longitude
                )
            except ValueError as e:
                raise spc_outlook.FetchError(str(e)) from None
            asked[day] = (fetched.etag, fetched.last_modified)
        self._asked, self._latest = asked, latest
        return served

    def compare(self, now: datetime) -> Compared:
        """Compare the latest copy of each file with the periods held."""
        current = spc_outlook.newest(list(self._latest.values()))
        result = spc_outlook.diff(self.items, current, now=now, ended=self.ended)
        return Compared(result.changes, result.tracked, result.ended, set(current))
