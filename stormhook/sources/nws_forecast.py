"""The NWS forecast's daily lows and highs at one point, from api.weather.gov.

Terms: NWS data is public domain (weather.gov/disclaimer); the NWS name and logo are
trademarks and no endorsement may be implied. The API requires a User-Agent and asks
that it carry a contact address, which goes only in the User-Agent of requests to that
API.

The point is looked up in ``/points``, which names the forecast office's grid cell
holding it and the time zone there; the poller does so at its first poll, again once a
day, and again whenever the gridpoint answers that the point has moved. The raw
gridpoint forecast for that cell gives ``minTemperature`` and ``maxTemperature`` as
series of Celsius values, each over a time range: a night's low from evening to
morning, a day's high from morning to evening. Each value in the series is one item,
named by its metric and the local date of the middle of its range, so a night's low
takes the date of the morning it ends on. ``docs/research/nws-api.md`` holds what the
endpoints were seen to return.

Both URLs place the home: the ``/points`` one holds its coordinates, and the gridpoint
one names a cell about 2.5 km across. Neither is logged, quoted from an exception or put
in a payload. Nothing in this module writes either to disk; the poller writes the
gridpoint's to one place, the owner-only point file, which already holds the coordinates.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx2
from pydantic import AwareDatetime, BaseModel, ConfigDict

from stormhook import __version__
from stormhook.clock import stamp
from stormhook.sources.nws_alerts import FetchError, served_time

__all__ = [
    "SOURCE",
    "FetchError",
    "ForecastItem",
    "Grid",
    "Metric",
    "convert",
    "fetch_grid",
    "fetch_point",
    "parse",
    "plausible",
]

# The name this source goes by in payloads, trigger settings and saved records.
SOURCE: Final = "nws.forecast"
POINTS_URL = "https://api.weather.gov/points/"
# The only place a gridpoint URL may lead, since the contact address goes with it.
API = "https://api.weather.gov/"

Metric = Literal["min_temperature", "max_temperature"]
Unit = Literal["F", "C"]
# The gridpoint's name for each metric's series.
_SERIES: dict[Metric, str] = {
    "min_temperature": "minTemperature",
    "max_temperature": "maxTemperature",
}
# In Celsius, about -90 and 140 °F. No place the NWS forecasts for has been below -80 °F
# or above 134 °F, so a value past these is no forecast, however extreme the weather.
_COLDEST, _HOTTEST = -68.0, 60.0
_DURATION = re.compile(r"^P(?:(?P<d>\d+)D)?(?:T(?:(?P<h>\d+)H)?(?:(?P<m>\d+)M)?)?$")


def convert(celsius: float, unit: Unit) -> int:
    """Return ``celsius`` in ``unit``, rounded to a whole degree as the NWS shows it.

    Halves round up, not to even: the gridpoint's values are mostly whole Fahrenheit
    degrees stored in Celsius, and must come back as the degree they were.
    """
    value = celsius * 9 / 5 + 32 if unit == "F" else celsius
    # Rounded first to drop the float error in a value like 29.000000000000004.
    return math.floor(round(value, 6) + 0.5)


def plausible(celsius: float) -> bool:
    """Whether ``celsius`` can be a temperature where the NWS forecasts.

    The gridpoint has given a night's low as -100 °F beside a mild high, which looks like
    what stands there for no value. Taken for a low, it is the hardest freeze there is.
    """
    return _COLDEST <= celsius <= _HOTTEST


class ForecastItem(BaseModel):
    """One low or high in the forecast, as stormhook tracks it.

    ``celsius`` is the value as the gridpoint gives it. ``unit`` is set only on the copy
    a delivery carries, for the trigger it is for; the payload's ``value`` is in it.
    """

    model_config = ConfigDict(frozen=True)

    source: Literal["nws.forecast"] = SOURCE
    id: str
    metric: Metric
    celsius: float
    valid_from: AwareDatetime
    valid_to: AwareDatetime
    local_date: date
    forecast_updated_at: AwareDatetime | None
    unit: Unit | None = None

    def is_over(self, now: datetime) -> bool:
        """Whether the item's time range has passed."""
        return self.valid_to <= now

    def value(self, unit: Unit) -> int:
        """Return the value in ``unit``, as a whole degree."""
        return convert(self.celsius, unit)

    def describe(self) -> str:
        """Name the item for the log and the failure email: its metric and date."""
        return f"{self.metric} {self.local_date.isoformat()}"

    def payload(self) -> dict[str, Any]:
        """Return the item as the payload's ``item`` carries it.

        No URL: the gridpoint's places the home within one grid cell.
        """
        unit = self.unit or "F"
        return {
            "source": self.source,
            "id": self.id,
            "metric": self.metric,
            "value": self.value(unit),
            "unit": unit,
            "valid_from": stamp(self.valid_from),
            "valid_to": stamp(self.valid_to),
            "local_date": self.local_date.isoformat(),
            "forecast_updated_at": (
                None if self.forecast_updated_at is None else stamp(self.forecast_updated_at)
            ),
        }


@dataclass(frozen=True)
class Grid:
    """What ``/points`` says about the point: its gridpoint forecast and time zone."""

    url: str
    zone: ZoneInfo


@dataclass(frozen=True)
class Fetched:
    """A gridpoint response: its body, or None for 304, and its times."""

    body: Mapping[str, Any] | None
    last_modified: str | None
    served: datetime | None


def _headers(contact: str, last_modified: str | None = None) -> dict[str, str]:
    headers = {
        "User-Agent": f"stormhook/{__version__} ({contact})",
        "Accept": "application/geo+json",
    }
    if last_modified is not None:
        headers["If-Modified-Since"] = last_modified
    return headers


async def _get(
    client: httpx2.AsyncClient, url: str, headers: dict[str, str], deadline: float
) -> httpx2.Response:
    try:
        async with asyncio.timeout(deadline):
            return await client.get(url, headers=headers)
    except TimeoutError:
        raise FetchError(f"no complete response within {deadline:g} seconds") from None
    except httpx2.HTTPError as e:
        # The exception's own text can quote the URL.
        raise FetchError(f"request failed: {type(e).__name__}") from None
    except UnicodeEncodeError:
        # The configuration refuses such an address; this is the backstop.
        raise FetchError("the contact address cannot be sent in a header") from None


def _json(response: httpx2.Response) -> Any:
    try:
        return response.json()
    except ValueError, RecursionError:
        # RecursionError for JSON nested deeper than the decoder will go.
        raise FetchError("the response was not JSON") from None


class GridMoved(FetchError):
    """The gridpoint answered 301 or 404: the point's grid cell must be looked up again."""


async def fetch_point(
    client: httpx2.AsyncClient,
    *,
    latitude: float,
    longitude: float,
    contact: str,
    deadline: float = 25.0,
) -> Grid:
    """Look the point up in ``/points``: its gridpoint forecast's URL and time zone.

    Raises :class:`FetchError` for anything but a usable answer: a gridpoint URL
    outside api.weather.gov is refused, since the contact address would go with it,
    and so is a time zone this host does not know.
    """
    # Four decimal places, about 11 metres; the API redirects anything finer.
    url = f"{POINTS_URL}{latitude:.4f},{longitude:.4f}"
    response = await _get(client, url, _headers(contact), deadline)
    if response.status_code != 200:
        raise FetchError(f"HTTP {response.status_code} from the point lookup")
    body = _json(response)
    properties = body.get("properties") if isinstance(body, dict) else None
    if not isinstance(properties, dict):
        raise FetchError("the point lookup had no properties")
    grid, zone = properties.get("forecastGridData"), properties.get("timeZone")
    if not isinstance(grid, str) or not grid.startswith(API):
        raise FetchError("the point lookup named no gridpoint forecast on the NWS API")
    if not isinstance(zone, str):
        raise FetchError("the point lookup named no time zone")
    try:
        return Grid(grid, ZoneInfo(zone))
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise FetchError(f"the point's time zone is not known here ({type(e).__name__})") from None


async def fetch_grid(
    client: httpx2.AsyncClient,
    url: str,
    *,
    contact: str,
    last_modified: str | None = None,
    deadline: float = 25.0,
) -> Fetched:
    """Fetch the gridpoint forecast, asking only for a version newer than ``last_modified``.

    A 304 comes back with no body. A 301 or 404 raises :class:`GridMoved`, since the
    NWS moves a point to another cell now and then; anything else that is not a 200
    with a Feature raises :class:`FetchError`.
    """
    response = await _get(client, url, _headers(contact, last_modified), deadline)
    served = served_time(response.headers)
    if response.status_code == 304:
        return Fetched(None, last_modified, served)
    if response.status_code in (301, 404):
        raise GridMoved(f"HTTP {response.status_code} from the gridpoint")
    if response.status_code != 200:
        raise FetchError(f"HTTP {response.status_code} from the gridpoint")
    body = _json(response)
    if not (isinstance(body, dict) and isinstance(body.get("properties"), dict)):
        raise FetchError("the gridpoint response had no properties")
    return Fetched(body, response.headers.get("Last-Modified"), served)


def _duration(value: str) -> timedelta:
    match = _DURATION.match(value)
    if match is None or not any(match.groups()):
        raise ValueError("a duration stormhook does not read")
    days, hours, minutes = (int(match[n] or 0) for n in ("d", "h", "m"))
    return timedelta(days=days, hours=hours, minutes=minutes)


def _range(value: str) -> tuple[datetime, datetime]:
    start_text, _, length = value.partition("/")
    start = datetime.fromisoformat(start_text)
    if start.tzinfo is None:
        raise ValueError("a time without a zone")
    start = start.astimezone(UTC)
    end = start + _duration(length)
    if end <= start:
        raise ValueError("an empty time range")
    return start, end


def _celsius(value: float, uom: object) -> float:
    if uom in ("wmoUnit:degC", None):
        return value
    if uom == "wmoUnit:degF":
        return (value - 32) * 5 / 9
    raise ValueError("a unit stormhook does not read")


def parse(
    body: Mapping[str, Any],
    *,
    zone: ZoneInfo,
    skipped: list[str] | None = None,
) -> dict[str, ForecastItem]:
    """Return the lows and highs in a gridpoint response, by id.

    A value that cannot be read, or that no place can have (:func:`plausible`), is left
    out, and its metric added to ``skipped``. Two values of one metric whose ranges
    centre on the same local date are one item, the more extreme of the two: a low is
    the lowest, a high the highest.
    """
    properties = body["properties"]
    updated: datetime | None = None
    with contextlib.suppress(TypeError, ValueError, OverflowError):
        text = properties.get("updateTime")
        if isinstance(text, str):
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is not None:
                updated = parsed.astimezone(UTC)
    items: dict[str, ForecastItem] = {}
    for metric, name in _SERIES.items():
        series = properties.get(name)
        if not isinstance(series, dict) or not isinstance(series.get("values"), list):
            if skipped is not None:
                skipped.append(metric)
            continue
        uom = series.get("uom")
        for entry in series["values"]:
            try:
                value = entry["value"]
                if value is None:
                    continue
                if isinstance(value, bool) or not isinstance(value, int | float):
                    raise TypeError("not a number")
                celsius = _celsius(float(value), uom)
                # Not true of a NaN either.
                if not plausible(celsius):
                    raise ValueError("not a temperature")
                start, end = _range(entry["validTime"])
                middle = start + (end - start) / 2
                local = middle.astimezone(zone).date()
            except KeyError, TypeError, ValueError, OverflowError, AttributeError:
                if skipped is not None:
                    skipped.append(metric)
                continue
            item = ForecastItem(
                id=f"{metric}/{local.isoformat()}",
                metric=metric,
                celsius=celsius,
                valid_from=start,
                valid_to=end,
                local_date=local,
                forecast_updated_at=updated,
            )
            held = items.get(item.id)
            if held is None or _beyond(item, held):
                items[item.id] = item
    return items


def _beyond(a: ForecastItem, b: ForecastItem) -> bool:
    return a.celsius < b.celsius if a.metric == "min_temperature" else a.celsius > b.celsius


EndReason = Literal["expired", "forecast_changed"]


@dataclass(frozen=True)
class Change:
    """One item starting, changing or ending between two polls.

    ``before`` is the version held before an ``updated``, so a trigger can tell
    whether the value it would report has changed.
    """

    transition: Literal["started", "updated", "ended"]
    item: ForecastItem
    end_reason: EndReason | None = None
    before: ForecastItem | None = None


@dataclass(frozen=True)
class Diff:
    """What changed, the items now tracked, and those ended and until when remembered."""

    changes: list[Change]
    tracked: dict[str, ForecastItem]
    ended: dict[str, datetime]


# How long an ended item is remembered after its range, so a forecast that moves the
# range of a night already over cannot start it again.
REMEMBER_ENDED = timedelta(days=1)


def diff(
    previous: Mapping[str, ForecastItem],
    current: Mapping[str, ForecastItem] | None,
    *,
    now: datetime,
    ended: Mapping[str, datetime] | None = None,
) -> Diff:
    """Compare what was tracked with a good response, or with none for a 304.

    An item in the response whose range has not passed starts if it is new, and is
    updated if its value or its range changed; a newer forecast that changes neither
    replaces the version held without a change. An item the response leaves out is
    kept until its range has passed, since the series starts at the current period
    and can drop a value early. A tracked item ends as expired once the range of the
    latest version of it has passed: a forecast that moves the range later keeps it
    going rather than ending it and starting it again. An item that has ended is not
    started again while it is remembered, in ``ended``, until a day after its range.

    A version before 0.3.0 could hold a value that no place can have (:func:`plausible`),
    and start a trigger for it. Unless the response has the real one, that item ends as
    ``forecast_changed``, and is not remembered: its real value may still come.
    """
    changes: list[Change] = []
    tracked: dict[str, ForecastItem] = {}
    memory = {k: until for k, until in (ended or {}).items() if until > now}
    latest = dict(previous)
    if current is not None:
        latest.update({k: v for k, v in current.items() if k in previous})
    for key in sorted(latest):
        item, held = latest[key], previous[key]
        if item.is_over(now):
            changes.append(Change("ended", held, "expired"))
            memory[key] = max(held.valid_to, item.valid_to) + REMEMBER_ENDED
            continue
        if not plausible(item.celsius):
            changes.append(Change("ended", held, "forecast_changed"))
            continue
        if item is not held and (
            item.celsius != held.celsius
            or item.valid_from != held.valid_from
            or item.valid_to != held.valid_to
        ):
            changes.append(Change("updated", item, before=held))
        tracked[key] = item
    for key in sorted(current or {}):
        if key in previous or key in memory:
            continue
        item = (current or {})[key]
        if not item.is_over(now):
            changes.append(Change("started", item))
            tracked[key] = item
    return Diff(changes, tracked, memory)
