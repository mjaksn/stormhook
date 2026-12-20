"""The SPC convective outlooks at one point, from www.spc.noaa.gov.

Terms: NOAA data is public domain (weather.gov/disclaimer); the NWS name and logo are
trademarks and no endorsement may be implied. The SPC asks that a client whose service
is not answering retry no more often than once a minute, and states no User-Agent rule,
so the contact address is not sent here: it goes only to sources that ask for it.

Each day's categorical outlook is a small layered GeoJSON file, ``day{1,2,3}otlk_cat``,
whose polygons nest like a wedding cake, so the point's category is the highest of the
polygons that hold it. A forecast period is the SPC's own day, 12Z to 12Z, and keeps one
identity, the product and the period's start, as it moves from the Day 3 file through
Day 2 to Day 1's updates; each issuance is a new version of it. ``docs/research/spc.md``
holds what the files were seen to hold.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final, Literal

import httpx2
from pydantic import AwareDatetime, BaseModel, ConfigDict

from stormhook import __version__
from stormhook.clock import stamp
from stormhook.geometry import contains, is_area
from stormhook.sources.nws_alerts import FetchError, served_time

__all__ = ["SOURCE", "Category", "Change", "FetchError", "OutlookItem", "fetch", "parse"]

SOURCE: Final = "spc.outlook"
BASE = "https://www.spc.noaa.gov/products/outlook/"
OutlookDay = Literal[1, 2, 3]
DAYS: tuple[OutlookDay, ...] = (1, 2, 3)
Label = Literal["TSTM", "MRGL", "SLGT", "ENH", "MDT", "HIGH"]

# The familiar ladder, not SPC's internal DN values, which a receiver should never need.
LEVELS: dict[Label, tuple[int, str]] = {
    "TSTM": (0, "General Thunderstorms"),
    "MRGL": (1, "Marginal Risk"),
    "SLGT": (2, "Slight Risk"),
    "ENH": (3, "Enhanced Risk"),
    "MDT": (4, "Moderate Risk"),
    "HIGH": (5, "High Risk"),
}
# SPC's DN for each category, used only when a feature's LABEL cannot be read. MDT and
# HIGH are from the GIS page's shapefile table, not yet seen live.
_DN: dict[int, Label] = {2: "TSTM", 3: "MRGL", 4: "SLGT", 5: "ENH", 6: "MDT", 8: "HIGH"}


def file_url(day: OutlookDay) -> str:
    """Return the URL of one day's layered categorical outlook."""
    return f"{BASE}day{day}otlk_cat.lyr.geojson"


def page_url(day: OutlookDay) -> str:
    """Return the SPC's own page for one day's outlook, for people to read."""
    return f"{BASE}day{day}otlk.html"


class Category(BaseModel):
    """A categorical risk as the payload names it."""

    model_config = ConfigDict(frozen=True)

    label: Label
    level: int
    name: str

    @classmethod
    def of(cls, label: Label) -> Category:
        """Return the category for ``label``."""
        level, name = LEVELS[label]
        return cls(label=label, level=level, name=name)


class OutlookItem(BaseModel):
    """One forecast period's categorical outlook at the point, as last issued.

    ``category`` is ``None`` where the point is in no risk area, not even general
    thunderstorms. ``previous_category`` is the category before the last change, or
    ``None`` until it has changed.
    """

    model_config = ConfigDict(frozen=True)

    source: Literal["spc.outlook"] = SOURCE
    id: str
    product: Literal["categorical"] = "categorical"
    local_date: date
    valid_from: AwareDatetime
    valid_to: AwareDatetime
    outlook_day: OutlookDay
    issued_at: AwareDatetime
    category: Category | None
    previous_category: Category | None = None
    url: str

    @property
    def level(self) -> int:
        """The category's level, or -1 outside every risk area."""
        return -1 if self.category is None else self.category.level

    def is_over(self, now: datetime) -> bool:
        """Whether the period has ended."""
        return self.valid_to <= now

    def describe(self) -> str:
        """Name the item for the log and the failure email."""
        label = self.category.label if self.category else "no risk"
        return f"SPC {self.product} outlook {self.local_date.isoformat()} ({label})"

    def payload(self) -> dict[str, Any]:
        """Return the item as the payload's ``item`` carries it."""
        item = self.model_dump(mode="json")
        for name in ("valid_from", "valid_to", "issued_at"):
            item[name] = stamp(getattr(self, name))
        return item


@dataclass(frozen=True)
class Fetched:
    """One file's response: its body, or None for 304, and what to ask with next."""

    body: Mapping[str, Any] | None
    etag: str | None
    last_modified: str | None
    served: datetime | None


async def fetch(
    client: httpx2.AsyncClient,
    day: OutlookDay,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    deadline: float = 25.0,
) -> Fetched:
    """Fetch one day's categorical outlook, asking only for a newer copy.

    A 304 comes back with no body; anything else but a 200 with a FeatureCollection
    raises :class:`FetchError`.
    """
    headers = {"User-Agent": f"stormhook/{__version__}", "Accept": "application/geo+json"}
    if etag is not None:
        headers["If-None-Match"] = etag
    if last_modified is not None:
        headers["If-Modified-Since"] = last_modified
    try:
        async with asyncio.timeout(deadline):
            response = await client.get(file_url(day), headers=headers)
    except TimeoutError:
        raise FetchError(f"no complete response within {deadline:g} seconds") from None
    except httpx2.HTTPError as e:
        raise FetchError(f"request failed: {type(e).__name__}") from None
    served = served_time(response.headers)
    if response.status_code == 304:
        return Fetched(None, etag, last_modified, served)
    if response.status_code != 200:
        raise FetchError(f"HTTP {response.status_code} for the Day {day} outlook")
    try:
        body = response.json()
    except ValueError, RecursionError:
        raise FetchError(f"the Day {day} outlook was not JSON") from None
    if not (
        isinstance(body, dict)
        and body.get("type") == "FeatureCollection"
        and isinstance(body.get("features"), list)
        and body["features"]
    ):
        raise FetchError(f"the Day {day} outlook was not a FeatureCollection")
    return Fetched(
        body, response.headers.get("ETag"), response.headers.get("Last-Modified"), served
    )


def _time(properties: Mapping[str, Any], name: str) -> datetime:
    iso = properties.get(f"{name}_ISO")
    if isinstance(iso, str):
        parsed = datetime.fromisoformat(iso)
        if parsed.tzinfo is None:
            raise ValueError("a time without a zone")
        return parsed.astimezone(UTC)
    plain = properties[name]
    if not isinstance(plain, str):
        raise TypeError("not a time")
    return datetime.strptime(plain, "%Y%m%d%H%M").replace(tzinfo=UTC)


def _label(properties: Mapping[str, Any]) -> Label | None:
    label = properties.get("LABEL")
    if label in LEVELS:
        return label  # type: ignore[no-any-return]
    dn = properties.get("DN")
    if isinstance(dn, int) and not isinstance(dn, bool):
        return _DN.get(dn)
    return None


def _named(properties: Mapping[str, Any]) -> bool:
    """Whether a feature names a category at all, known to stormhook or not.

    One with neither a label nor a number for it has lost its category, which is
    damage: left out, its area would read as the next category down.
    """
    label, dn = properties.get("LABEL"), properties.get("DN")
    return (isinstance(label, str) and label != "") or (
        isinstance(dn, int) and not isinstance(dn, bool)
    )


def parse(
    body: Mapping[str, Any], day: OutlookDay, *, latitude: float, longitude: float
) -> OutlookItem:
    """Return the period one day's file covers, with the category at the point.

    Raises :class:`ValueError` for a file that cannot be read whole, since a category
    read from part of one could be lower than the truth: its features must agree on
    the issue and expiry times, every feature must name a category, and every
    category it knows must have a readable area.
    """
    features = body["features"]
    times: set[tuple[datetime, datetime]] = set()
    best: Label | None = None
    try:
        for feature in features:
            properties = feature["properties"]
            times.add((_time(properties, "ISSUE"), _time(properties, "EXPIRE")))
            label = _label(properties)
            if label is None:
                if not _named(properties):
                    raise ValueError(
                        f"the Day {day} outlook has a risk whose category could not be read"
                    )
                # The empty product's one feature, or a category stormhook does not
                # know; the latter is never higher than the ones it does.
                continue
            geometry = feature.get("geometry")
            if not is_area(geometry):
                # A risk area that has lost its shape is damage, not a downgrade.
                raise ValueError(f"the Day {day} outlook's {label} risk has no area")
            if contains(geometry, longitude, latitude) and (
                best is None or LEVELS[label][0] > LEVELS[best][0]
            ):
                best = label
    except (KeyError, TypeError, AttributeError, OverflowError) as e:
        raise ValueError(f"the Day {day} outlook could not be read ({type(e).__name__})") from None
    if len(times) != 1:
        raise ValueError(f"the Day {day} outlook's features disagree on its times")
    ((issued, expires),) = times
    start = expires - timedelta(days=1)
    return OutlookItem(
        id=f"categorical/{start.strftime('%Y-%m-%dT%H:%MZ')}",
        local_date=start.date(),
        valid_from=start,
        valid_to=expires,
        outlook_day=day,
        issued_at=issued,
        category=None if best is None else Category.of(best),
        url=page_url(day),
    )


def newest(items: list[OutlookItem]) -> dict[str, OutlookItem]:
    """Return one item per period: of copies from two files, the one issued later."""
    out: dict[str, OutlookItem] = {}
    for item in items:
        held = out.get(item.id)
        if held is None or (item.issued_at, -item.outlook_day) > (
            held.issued_at,
            -held.outlook_day,
        ):
            out[item.id] = item
    return out


@dataclass(frozen=True)
class Change:
    """One period starting, changing category or ending between two polls."""

    transition: Literal["started", "updated", "ended"]
    item: OutlookItem
    end_reason: Literal["expired"] | None = None
    before: OutlookItem | None = None


@dataclass(frozen=True)
class Diff:
    """What changed, the periods now tracked, and those ended and until when remembered."""

    changes: list[Change]
    tracked: dict[str, OutlookItem]
    ended: dict[str, datetime]


REMEMBER_ENDED = timedelta(days=1)


def diff(
    previous: Mapping[str, OutlookItem],
    current: Mapping[str, OutlookItem],
    *,
    now: datetime,
    ended: Mapping[str, datetime] | None = None,
) -> Diff:
    """Compare the periods tracked with the latest copy of each file.

    A period seen for the first time starts; one whose category at the point changed
    is updated, carrying the category it had as ``previous_category``; a newer issue
    with the same category replaces the version held without a change, and an older
    one, from a cache that is behind, is ignored. A period stays tracked after it
    leaves the files, until it has ended, which it does as expired at 12Z; one that has
    ended is not started again while it is remembered.
    """
    changes: list[Change] = []
    tracked: dict[str, OutlookItem] = {}
    memory = {k: until for k, until in (ended or {}).items() if until > now}
    for key in sorted(previous):
        held = previous[key]
        if held.is_over(now):
            changes.append(Change("ended", held, "expired"))
            memory[key] = held.valid_to + REMEMBER_ENDED
            continue
        item = current.get(key)
        if item is None or item.issued_at < held.issued_at:
            tracked[key] = held
        elif item.level != held.level:
            item = item.model_copy(update={"previous_category": held.category})
            changes.append(Change("updated", item, before=held))
            tracked[key] = item
        else:
            tracked[key] = item.model_copy(update={"previous_category": held.previous_category})
    for key in sorted(current):
        item = current[key]
        if key in previous or key in memory or item.is_over(now):
            continue
        changes.append(Change("started", item))
        tracked[key] = item
    return Diff(changes, tracked, memory)
