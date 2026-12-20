"""Polling the NWS forecast for the configured point and delivering what triggers report.

The point is looked up in ``/points`` at the first poll, again once a day, and again
whenever its gridpoint answers that it has moved; the gridpoint forecast is then fetched
every 15 minutes, asking only for a version newer than the last one seen. The lows and
highs in it are tracked as items (:mod:`stormhook.sources.nws_forecast`), and what the
triggers report is delivered as :class:`stormhook.polled.PolledSource` does for every
source besides the alerts. Neither the ``/points`` URL nor the gridpoint's is logged
or written to disk: the one holds the coordinates, the other names the home's grid cell.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx2

from stormhook import polled
from stormhook.config import NwsForecastTrigger, Settings, Trigger
from stormhook.polled import DEADLINE_SECONDS, Compared, PolledSource
from stormhook.service import Service
from stormhook.sources import nws_forecast
from stormhook.sources.nws_forecast import ForecastItem, Grid, GridMoved

STATE_FILE = "nws-forecast.json"
# The point the state was kept for, beside it, owner-only like nws-alerts.point.
POINT_FILE = "nws-forecast.point"
# The gridpoint is cached for an hour and updated a few times a day; asking every 15
# minutes, with If-Modified-Since, sees an update soon after it is served.
POLL_SECONDS = 15 * 60.0
# The point's grid cell and time zone change about twice a year.
LOOKUP_SECONDS = 24 * 60 * 60.0
# What the staleness email and the log call this source.
NAME = "NWS forecasts"


def has_unfinished(data_dir: Path, settings: Settings) -> bool:
    """Whether the forecast's saved state holds something to finish: see polled."""
    return polled.has_unfinished(data_dir, settings, STATE_FILE, POINT_FILE)


class ForecastPoller(PolledSource):
    """Keeps the forecast's lows and highs, and the triggers' view of them, up to date."""

    source = nws_forecast.SOURCE
    name = NAME
    state_file = STATE_FILE
    point_file = POINT_FILE
    item_type = ForecastItem
    log = logging.getLogger("stormhook.nws_forecast")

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
        self._grid: Grid | None = None
        self._looked_up = 0.0
        self._last_modified: str | None = None
        self._skipped: list[str] = []
        self._current: Mapping[str, ForecastItem] | None = None
        super().__init__(
            settings,
            data_dir,
            service=service,
            interval=interval,
            client=client,
            delivery_client=delivery_client,
            sleep=sleep,
        )
        # The newest forecast held, so an older copy a cache serves is not taken for a
        # newer one: see fetch.
        self._newest = max(
            (i.forecast_updated_at for i in self.items.values() if i.forecast_updated_at),
            default=None,
        )

    def reads(self, trigger: Trigger) -> bool:
        """Whether ``trigger`` is a forecast trigger."""
        return isinstance(trigger, NwsForecastTrigger)

    @property
    def zone(self) -> ZoneInfo | None:
        """The point's time zone, once the point is looked up."""
        return None if self._grid is None else self._grid.zone

    @property
    def staleness_minutes(self) -> int:
        """The configured limit for forecasts."""
        return self._settings.config.staleness.nws_forecast_minutes

    async def fetch(self) -> datetime | None:
        """Look the point up if due, then fetch the gridpoint if it has changed.

        A copy older than the forecast held, from a cache that is behind, is taken as
        no news, so values do not flip back and then forward again.
        """
        self._current = None
        if self._grid is None or self._monotonic() - self._looked_up > LOOKUP_SECONDS:
            self._grid = await nws_forecast.fetch_point(
                self.client,
                latitude=self.latitude,
                longitude=self.longitude,
                contact=self.contact,
                deadline=DEADLINE_SECONDS,
            )
            self._looked_up = self._monotonic()
            # A new cell's forecast is a new document.
            self._last_modified = None
        grid = self._grid
        try:
            fetched = await nws_forecast.fetch_grid(
                self.client,
                grid.url,
                contact=self.contact,
                last_modified=self._last_modified,
                deadline=DEADLINE_SECONDS,
            )
        except GridMoved:
            # Looked up again at the next poll.
            self._grid = None
            raise
        if fetched.body is None:
            return fetched.served
        skipped: list[str] = []
        current = nws_forecast.parse(fetched.body, zone=grid.zone, skipped=skipped)
        updated = max(
            (i.forecast_updated_at for i in current.values() if i.forecast_updated_at),
            default=None,
        )
        if self._newest is not None and updated is not None and updated < self._newest:
            self.log.info("Ignored a copy of the NWS forecast older than the one held")
            return fetched.served
        if updated is not None:
            self._newest = updated
        skipped.sort()
        if skipped and skipped != self._skipped:
            self.log.warning(
                "Left out %d forecast value(s) that could not be read (%s)",
                len(skipped),
                ", ".join(sorted(set(skipped))),
            )
        self._skipped = skipped
        self._last_modified = fetched.last_modified
        self._current = current
        return fetched.served

    def compare(self, now: datetime) -> Compared:
        """Compare the forecast just fetched, or none for no news, with what is held."""
        result = nws_forecast.diff(self.items, self._current, now=now, ended=self.ended)
        listed = set(self.items) if self._current is None else set(self._current)
        return Compared(result.changes, result.tracked, result.ended, listed)
