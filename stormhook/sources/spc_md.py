"""SPC mesoscale discussions covering one point, from the NWS API's product text.

Terms: NWS and SPC data is public domain (weather.gov/disclaimer); the NWS name and logo
are trademarks and no endorsement may be implied. The API asks for a contact address in
the User-Agent, which goes only with requests to that API.

The SPC publishes no GeoJSON for discussions. Each is an SPC text product, AWIPS id
``SWOMCD``, which the NWS API lists under product type ``SWO`` and location ``MCD``,
at ``/products/types/SWO/locations/MCD``, and serves whole at ``/products/{id}``. Its
text gives the discussion's number, what it concerns, the window it is valid for,
often a probability that a watch will be issued, and its area as a ``LAT...LON`` block
of points written ``LLLLOOOO``: latitude and longitude in hundredths of a degree, west
longitude, with the leading 1 of 100 degrees or more left off. A discussion is an item
while its area holds the point and its window has not closed. ``docs/research/spc.md``
quotes the lines read here; the exact wording of the watch probability line, the
longitudes west of 100 W and the list's address were not confirmed live there.

A discussion can be corrected: a new product under the same number. The newest product
for a number decides, so a correction can move its area off the point, change its window
or change its watch probability.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

import httpx2
from pydantic import AwareDatetime, BaseModel, ConfigDict

from stormhook import __version__
from stormhook.clock import stamp
from stormhook.geometry import contains
from stormhook.sources.nws_alerts import FetchError, served_time

__all__ = [
    "SOURCE",
    "Change",
    "DiscussionItem",
    "FetchError",
    "fetch_list",
    "fetch_text",
    "parse",
    "read",
]

SOURCE: Final = "spc.md"
API = "https://api.weather.gov/products/"
LIST_URL = f"{API}types/SWO/locations/MCD"
# A product id goes into a URL path, so only these characters are taken from the list,
# and the whole id must be made of them: ``$`` would let a newline at the end through.
_ID = re.compile(r"[A-Za-z0-9-]{1,80}")

_NUMBER = re.compile(r"Mesoscale Discussion\s+(\d{1,4})", re.IGNORECASE)
# It may wrap: it runs to the next blank line.
_CONCERNING = re.compile(r"^\s*Concerning\.\.\.(.*?)(?:\n\s*\n|\Z)", re.MULTILINE | re.DOTALL)
_VALID = re.compile(r"Valid\s+(\d{6})Z\s*-\s*(\d{6})Z")
_PROBABILITY = re.compile(r"Probability of Watch Issuance\.\.\.\s*(\d{1,3})\s*percent", re.I)
_LATLON = re.compile(r"LAT\.\.\.LON((?:\s+\d{8})+)")


class DiscussionItem(BaseModel):
    """One mesoscale discussion whose area holds the point."""

    model_config = ConfigDict(frozen=True)

    source: Literal["spc.md"] = SOURCE
    id: str
    number: int
    concerning: str | None
    valid_from: AwareDatetime
    valid_to: AwareDatetime
    watch_probability_percent: int | None
    url: str

    def is_over(self, now: datetime) -> bool:
        """Whether the discussion's window has closed."""
        return self.valid_to <= now

    def describe(self) -> str:
        """Name the item for the log and the failure email."""
        return f"SPC mesoscale discussion {self.number}"

    def payload(self) -> dict[str, Any]:
        """Return the item as the payload's ``item`` carries it."""
        item = self.model_dump(mode="json")
        item["valid_from"] = stamp(self.valid_from)
        item["valid_to"] = stamp(self.valid_to)
        return item


@dataclass(frozen=True)
class Listed:
    """One discussion in the API's list: its product id and when it was issued."""

    product: str
    issued: datetime


def _headers(contact: str) -> dict[str, str]:
    return {"User-Agent": f"stormhook/{__version__} ({contact})", "Accept": "application/ld+json"}


async def _get(
    client: httpx2.AsyncClient, url: str, contact: str, deadline: float
) -> tuple[Any, datetime | None]:
    try:
        async with asyncio.timeout(deadline):
            response = await client.get(url, headers=_headers(contact))
    except TimeoutError:
        raise FetchError(f"no complete response within {deadline:g} seconds") from None
    except httpx2.HTTPError as e:
        raise FetchError(f"request failed: {type(e).__name__}") from None
    except UnicodeEncodeError:
        raise FetchError("the contact address cannot be sent in a header") from None
    if response.status_code != 200:
        raise FetchError(f"HTTP {response.status_code}")
    try:
        return response.json(), served_time(response.headers)
    except ValueError, RecursionError:
        raise FetchError("the response was not JSON") from None


def _issued(value: object) -> datetime:
    if not isinstance(value, str):
        raise TypeError("not a time")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("a time without a zone")
    return parsed.astimezone(UTC)


async def fetch_list(
    client: httpx2.AsyncClient, *, contact: str, deadline: float = 25.0
) -> tuple[list[Listed], datetime | None, object]:
    """Fetch the list of recent discussions, newest first, the server's time and the body.

    The body is the decoded response, for a poller that shows it.

    An entry whose id or time cannot be read is left out.
    """
    body, served = await _get(client, LIST_URL, contact, deadline)
    graph = body.get("@graph") if isinstance(body, dict) else None
    if not isinstance(graph, list):
        raise FetchError("the discussion list had no @graph")
    out: list[Listed] = []
    for entry in graph:
        try:
            product = entry["id"]
            if not isinstance(product, str) or not _ID.fullmatch(product):
                continue
            out.append(Listed(product, _issued(entry["issuanceTime"])))
        except KeyError, TypeError, ValueError, OverflowError:
            continue
    return out, served, body


async def fetch_text(
    client: httpx2.AsyncClient, product: str, *, contact: str, deadline: float = 25.0
) -> str:
    """Fetch one discussion's product text."""
    if not _ID.fullmatch(product):
        raise FetchError("a product id that cannot go in a URL")
    body, _ = await _get(client, f"{API}{product}", contact, deadline)
    text = body.get("productText") if isinstance(body, dict) else None
    if not isinstance(text, str):
        raise FetchError("the discussion had no text")
    return text


def _when(stamp_text: str, issued: datetime) -> datetime:
    """Turn ``DDHHMM`` into a time, in the month of ``issued`` or the one either side."""
    day, hour, minute = int(stamp_text[:2]), int(stamp_text[2:4]), int(stamp_text[4:])
    candidates = []
    for months in (-1, 0, 1):
        year, month = issued.year, issued.month + months
        if month == 0:
            year, month = year - 1, 12
        elif month == 13:
            year, month = year + 1, 1
        try:
            candidates.append(datetime(year, month, day, hour, minute, tzinfo=UTC))
        except ValueError:
            continue
    if not candidates:
        raise ValueError("a time stormhook cannot read")
    return min(candidates, key=lambda c: abs(c - issued))


def _point(pair: str) -> tuple[float, float]:
    """Return (longitude, latitude) for one ``LLLLOOOO`` point."""
    latitude = int(pair[:4]) / 100
    west = int(pair[4:])
    # The leading 1 of 100 W and beyond is left off; no US discussion is east of 50 W.
    if west < 5000:
        west += 10000
    return -west / 100, latitude


def parse(
    text: str, issued: datetime, *, latitude: float, longitude: float
) -> DiscussionItem | None:
    """Return the discussion if its area holds the point, or None if it does not.

    Raises :class:`ValueError` as :func:`read` does.
    """
    return read(text, issued, latitude=latitude, longitude=longitude)[1]


def read(
    text: str, issued: datetime, *, latitude: float, longitude: float
) -> tuple[str, DiscussionItem | None]:
    """Return the discussion's key, and the discussion if its area holds the point.

    The key is the item's id, ``YYYY-NNNN``, so a correction is known by it whether or
    not its area holds the point. Raises :class:`ValueError` for a text without a
    number, a window or an area, since those decide whether and when it covers the
    point.
    """
    number = _NUMBER.search(text)
    window = _VALID.search(text)
    area = _LATLON.search(text)
    if number is None or window is None or area is None:
        raise ValueError("a discussion without a number, a window or an area")
    ring = [_point(p) for p in area[1].split()]
    if len(ring) < 3:
        raise ValueError("a discussion area of fewer than three points")
    start, end = _when(window[1], issued), _when(window[2], issued)
    if end <= start:
        end += timedelta(days=1)
    value = int(number[1])
    key = f"{start.year}-{value:04d}"
    if not contains({"type": "Polygon", "coordinates": [ring]}, longitude, latitude):
        return key, None
    concerning = _CONCERNING.search(text)
    probability = _PROBABILITY.search(text)
    percent = int(probability[1]) if probability else None
    about = " ".join(concerning[1].split()).strip(". ") if concerning else ""
    return key, DiscussionItem(
        id=key,
        number=value,
        concerning=about or None,
        valid_from=start,
        valid_to=end,
        watch_probability_percent=percent if percent is not None and percent <= 100 else None,
        url=f"https://www.spc.noaa.gov/products/md/md{value:04d}.html",
    )


@dataclass(frozen=True)
class Change:
    """One discussion starting to cover the point, corrected, or ending."""

    transition: Literal["started", "updated", "ended"]
    item: DiscussionItem
    end_reason: Literal["expired", "gone"] | None = None
    before: DiscussionItem | None = None


@dataclass(frozen=True)
class Diff:
    """What changed, the discussions now tracked, and those ended until when."""

    changes: list[Change]
    tracked: dict[str, DiscussionItem]
    ended: dict[str, datetime]


REMEMBER_ENDED = timedelta(days=1)


def diff(
    previous: Mapping[str, DiscussionItem],
    current: Mapping[str, DiscussionItem],
    *,
    now: datetime,
    ended: Mapping[str, datetime] | None = None,
    withdrawn: Collection[str] = (),
    newer: Collection[str] = (),
) -> Diff:
    """Compare the discussions tracked with those now covering the point.

    ``current`` holds, per key, the newest product's discussion where it covers the
    point, ``withdrawn`` the keys whose newest product does not, and ``newer`` the keys
    whose newest product was first read now. A discussion seen covering the point while
    its window is open starts. One tracked updates when a correction changes it, ends as
    ``gone`` when a correction moves its area off the point, and ends as expired once
    its window closes, as the newest version gives it, whether or not it is still
    listed. An ended one starts again only from a product newer than any read when it
    ended, whose window is still open: an extension whose text could not be fetched
    until the window first given had closed.
    """
    changes: list[Change] = []
    tracked: dict[str, DiscussionItem] = {}
    memory = {k: until for k, until in (ended or {}).items() if until > now}
    for key in sorted(previous):
        held = previous[key]
        if key in withdrawn and key not in current:
            # A later issue can cover the point again, so nothing is remembered.
            changes.append(Change("ended", held, "gone"))
        elif (latest := current.get(key, held)).is_over(now):
            # The newest version decides: a correction can close the window early, or
            # keep it open past the end first given. The end carries that version, so
            # the window it reports is the one that closed.
            changes.append(Change("ended", latest, "expired"))
            memory[key] = max(held.valid_to, latest.valid_to) + REMEMBER_ENDED
        else:
            tracked[key] = held
    for key in sorted(current):
        item = current[key]
        if key in tracked:
            if item != tracked[key]:
                changes.append(Change("updated", item, before=tracked[key]))
                tracked[key] = item
            continue
        if key in previous or item.is_over(now):
            continue
        if key in memory:
            if key not in newer:
                continue
            del memory[key]
        changes.append(Change("started", item))
        tracked[key] = item
    return Diff(changes, tracked, memory)
