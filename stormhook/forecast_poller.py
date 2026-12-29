"""Polling the NWS forecast for the configured point and delivering what triggers report.

The point is looked up in ``/points`` at the first poll, again once a day, and again
whenever its gridpoint answers that it has moved; the gridpoint forecast is then fetched
every 15 minutes, asking only for a version newer than the last one seen. The lows and
highs in it are tracked as items (:mod:`stormhook.sources.nws_forecast`), and what the
triggers report is delivered as :class:`stormhook.polled.PolledSource` does for every
source besides the alerts. Neither the ``/points`` URL nor the gridpoint's is ever
logged: the one holds the coordinates, the other names the home's grid cell. The
gridpoint's is written to one place, the point file, which is owner-only and already
holds the coordinates, so that a restart can tell a forecast held for another cell.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx2
from pydantic import AwareDatetime, TypeAdapter

from stormhook import polled
from stormhook.config import NwsForecastTrigger, Settings, Trigger
from stormhook.masked import Part, as_text, guarded, mask
from stormhook.polled import DEADLINE_SECONDS, Compared, PolledSource
from stormhook.service import Service
from stormhook.sources import nws_forecast
from stormhook.sources.nws_forecast import FetchError, ForecastItem, Grid, GridMoved

STATE_FILE = "nws-forecast.json"
# The point the state was kept for, beside it, owner-only like nws-alerts.point. Its
# second line names the grid cell whose forecast the state holds.
POINT_FILE = "nws-forecast.point"
# The gridpoint is cached for an hour and updated a few times a day; asking every 15
# minutes, with If-Modified-Since, sees an update soon after it is served.
POLL_SECONDS = 15 * 60.0
# The NWS moves a point to another grid cell now and then, so it is looked up again
# once a day.
LOOKUP_SECONDS = 24 * 60 * 60.0
# What the staleness email and the log call this source.
NAME = "NWS forecasts"


def has_unfinished(data_dir: Path, settings: Settings) -> bool:
    """Whether the forecast's saved state holds something to finish: see polled."""
    return polled.has_unfinished(data_dir, settings, STATE_FILE, POINT_FILE)


_NEWEST: TypeAdapter[AwareDatetime | None] = TypeAdapter(AwareDatetime | None)


@dataclass(frozen=True)
class ForecastRead:
    """What the last good poll of the forecast brought.

    ``new`` is False for a 304 or a copy older than the one held.
    """

    new: bool


class ForecastPoller(PolledSource):
    """Keeps the forecast's lows and highs, and the triggers' view of them, up to date."""

    source = nws_forecast.SOURCE
    name = NAME
    state_file = STATE_FILE
    point_file = POINT_FILE
    item_type = ForecastItem
    log = logging.getLogger("stormhook.nws_forecast")
    # Set by restore, which runs while the state is loaded, where the state file names it.
    _newest: datetime | None = None
    _newest_kept = False
    # Whether the state file's newest time is the new cell's, saved before the point
    # file could name that cell: see extra_state.
    _newest_ahead = False
    _state_mark: str | None = None
    # Set at each good poll, and kept through a failed one; None until the first.
    last_read: ForecastRead | None = None
    # The body of the newest forecast taken, masked as it was taken; empty until the first.
    last_bodies: tuple[Part, ...] = ()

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
        self._lookup_warned = False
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
        # The newest forecast taken, so an older copy a cache serves is not taken for a
        # newer one: see fetch. It is kept in the state file and not worked out from
        # the items, since one kept from before the cell moved carries the other cell's
        # time, which may be the later. A state file from before it was kept there
        # names none, and the newest of its items stands in. One that names it as null
        # is believed: no forecast has been taken from the cell the point file names.
        if not self._newest_kept:
            self._newest = max(
                (i.forecast_updated_at for i in self.items.values() if i.forecast_updated_at),
                default=None,
            )

    def extra_state(self) -> dict[str, Any]:
        """Return when the newest forecast taken was updated, for the state file.

        A new cell is named in the point file only after the state that holds its
        forecast is saved. So the state also carries the point file's mark for the
        cell its time is from: a restart that finds another mark in the point file
        knows the state was saved for a cell the point file does not name yet, and
        does not take that time for the old cell's and accept an older copy of the new
        cell's forecast. It then takes the cell it looks up for the state's, and names
        it in the point file under the state's mark. The mark is random and says nothing
        about the point.
        """
        state: dict[str, Any] = {
            "newest": None if self._newest is None else self._newest.isoformat()
        }
        if self.point_mark is not None:
            state["mark"] = self.point_mark
        return state

    def restore(self, data: Mapping[str, Any]) -> None:
        """Take back when the newest forecast taken was updated, where the file says."""
        self._newest_kept = "newest" in data
        self._newest = _NEWEST.validate_python(data.get("newest"))
        # Restored after the point file is read, so its mark is known.
        mark = data.get("mark")
        self._state_mark = mark if isinstance(mark, str) else None
        self._newest_ahead = self._state_mark is not None and self._state_mark != self.point_mark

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

    async def _look_up(self, known: Grid | None) -> Grid:
        """Look the point up, and start afresh on its forecast if the cell is another.

        A lookup that fails while a gridpoint is ``known`` returns that one, since the
        daily lookup only checks for a move that happens now and then, and is
        tried again at the next poll. With none known, the failure is the poll's.
        """
        try:
            grid = await nws_forecast.fetch_point(
                self.client,
                latitude=self.latitude,
                longitude=self.longitude,
                contact=self.contact,
                deadline=DEADLINE_SECONDS,
            )
        except FetchError as e:
            if known is None:
                raise
            if not self._lookup_warned:
                # The text of a FetchError is built here and quotes no URL.
                self.log.warning(
                    "Could not look the point up again (%s); reading the gridpoint already known",
                    e,
                )
            self._lookup_warned = True
            return known
        self._lookup_warned = False
        self._looked_up = self._monotonic()
        # A new cell's forecast is a new document.
        self._last_modified = None
        # The cell whose forecast is held is the point file's second line, to tell
        # another cell's forecast from an older copy of the same one's.
        if self._newest_ahead:
            # The state was saved for a new cell before the point file could name it.
            if grid.url == self.point_note:
                # Back on the cell the point file names, which the time is not from.
                self._newest = None
            else:
                # Taken for this cell, and named in the point file under the state's
                # own mark, so the two files agree from the next write on, even if an
                # older copy of this cell's forecast is all that comes before it.
                self.point_note = grid.url
                self.point_mark = self._state_mark
                self._point_recorded = False
            self._newest_ahead = False
        elif self.point_note is not None and grid.url != self.point_note:
            # Another cell's forecast may be older than the one held, which is another
            # office's: it is not a copy from a cache that is behind. The cell held is
            # the point file's, so this holds for one that moved while stormhook was
            # stopped.
            self._newest = None
        self._grid = grid
        return grid

    def _refuse_empty(self, current: Mapping[str, ForecastItem]) -> None:
        """Raise for a forecast with no low or high that an enabled trigger reads.

        The gridpoint always carries a week of each. One with none is damage, and
        taken as a good fetch it would look exactly like mild weather.
        """
        read = {
            condition.metric
            for t in self._settings.config.triggers
            if isinstance(t, NwsForecastTrigger) and t.enabled
            for condition in t.conditions
        }
        missing = sorted(read - {i.metric for i in current.values()})
        if missing:
            raise FetchError(f"no {' or '.join(missing)} could be read from the forecast")

    async def fetch(self) -> datetime | None:
        """Look the point up if due, then fetch the gridpoint if it has changed.

        A copy older than the forecast held, from a cache that is behind, is taken as
        no news, so values do not flip back and then forward again. A forecast with no
        low or high that an enabled trigger reads raises :class:`FetchError`.
        """
        self._current = None
        grid = self._grid
        if grid is None or self._monotonic() - self._looked_up > LOOKUP_SECONDS:
            grid = await self._look_up(grid)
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
            self.last_read = ForecastRead(new=False)
            return fetched.served
        skipped: list[str] = []
        current = nws_forecast.parse(fetched.body, zone=grid.zone, skipped=skipped)
        self._refuse_empty(current)
        updated = max(
            (i.forecast_updated_at for i in current.values() if i.forecast_updated_at),
            default=None,
        )
        if self._newest is not None and updated is not None and updated < self._newest:
            self.log.info("Ignored a copy of the NWS forecast older than the one held")
            self.last_read = ForecastRead(new=False)
            return fetched.served
        if updated is not None:
            if updated != self._newest:
                self._unsaved = True
            self._newest = updated
        skipped.sort()
        if skipped and skipped != self._skipped:
            self.log.warning(
                "Left out %d forecast value(s) that could not be read or cannot be right (%s)",
                len(skipped),
                ", ".join(sorted(set(skipped))),
            )
        self._skipped = skipped
        self._last_modified = fetched.last_modified
        self._current = current
        # Recorded only now, with the state that holds its forecast.
        self.keep_with_point(grid.url)
        self.last_read = ForecastRead(new=True)
        kept = guarded(
            self.log,
            lambda: (
                Part(
                    "Gridpoint forecast",
                    self.trusted_now(),
                    as_text(
                        mask(
                            fetched.body,
                            latitude=self.latitude,
                            longitude=self.longitude,
                            grid_path=urlsplit(grid.url).path,
                        )
                    ),
                ),
            ),
        )
        if kept is not None:
            self.last_bodies = kept
        return fetched.served

    def doubtful(self, trigger: Trigger, today: date | None) -> bool:
        """Whether a value of a metric ``trigger`` reads was left out: it may be the one."""
        return isinstance(trigger, NwsForecastTrigger) and any(
            condition.metric in self._skipped for condition in trigger.conditions
        )

    def compare(self, now: datetime) -> Compared:
        """Compare the forecast just fetched, or none for no news, with what is held."""
        result = nws_forecast.diff(self.items, self._current, now=now, ended=self.ended)
        listed = set(self.items) if self._current is None else set(self._current)
        return Compared(result.changes, result.tracked, result.ended, listed)
