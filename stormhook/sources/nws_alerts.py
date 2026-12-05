"""Active NWS alerts at one point, from api.weather.gov.

Terms: NWS data is public domain (weather.gov/disclaimer); the NWS name and logo are
trademarks and no endorsement may be implied. The API requires a User-Agent and asks
that it carry a contact address, and recommends polling alerts no more often than every
30 seconds. Both are honoured here: the contact address goes in the User-Agent of this
request only, and the poller waits at least 30 seconds between requests.

An alert's identity is its VTEC event (office, phenomena, significance, event number and
year), which stays the same across the messages that update it, not the message id,
which is new every time. An alert that is no longer in the point's active list has
ended: the active feed drops cancelled and expired messages rather than carrying them.
``docs/research/nws-api.md`` holds the evidence for each of these rules.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal

import httpx2
from pydantic import BaseModel, ConfigDict

from stormhook import __version__

URL = "https://api.weather.gov/alerts/active"

_VTEC = re.compile(
    r"^/O\.(?P<action>[A-Z]{3})\.(?P<office>[A-Z]{4})\.(?P<phenomena>[A-Z]{2})\."
    r"(?P<significance>[A-Z])\.(?P<number>\d{4})\.(?P<begins>\d{6}T\d{4}Z)-\d{6}T\d{4}Z/$"
)
_NO_TIME = "000000T0000Z"
# Messages that end an event. The active feed should not carry them, but a feature
# may still list one beside a live event, as an upgrade does.
_ENDING = {"CAN", "EXP", "UPG"}
_NUMBER = re.compile(r"\d+(?:\.\d+)?")

Significance = Literal["warning", "watch", "advisory", "statement"]
_SIGNIFICANCE: dict[str, Significance] = {
    "W": "warning",
    "A": "watch",
    "Y": "advisory",
    "S": "statement",
}


class FetchError(Exception):
    """The alerts could not be fetched or read. The message never holds the URL.

    The URL carries the location, so neither this message nor anything logged from it
    may quote the request.
    """


class Tags(BaseModel):
    """The NWS ``parameters`` that matter for decisions, as typed values."""

    model_config = ConfigDict(frozen=True)

    tornado_detection: str | None = None
    max_hail_size_in: float | None = None
    max_wind_gust_mph: float | None = None


class AlertItem(BaseModel):
    """One alert as stormhook tracks it and as the payload describes it."""

    model_config = ConfigDict(frozen=True)

    source: Literal["nws.alerts"] = "nws.alerts"
    id: str
    event: str
    significance: Significance | None
    headline: str | None
    severity: str | None
    urgency: str | None
    certainty: str | None
    issued_at: datetime
    expires_at: datetime
    ends_at: datetime | None
    office: str | None
    area: str | None
    description: str | None
    instruction: str | None
    tags: Tags
    vtec_action: str | None
    message_id: str
    url: str | None

    def ends(self) -> datetime:
        """When the alert is due to end: its event end, or its message's expiry."""
        return self.ends_at or self.expires_at


async def fetch(
    client: httpx2.AsyncClient, *, latitude: float, longitude: float, contact: str
) -> Any:
    """Fetch the active alerts for a point and return the decoded GeoJSON.

    Raises :class:`FetchError` for anything but a FeatureCollection in a 200.
    """
    try:
        response = await client.get(
            URL,
            # Four decimal places, about 11 metres; the API asks for no more.
            params={"point": f"{latitude:.4f},{longitude:.4f}", "status": "actual"},
            headers={
                "User-Agent": f"stormhook/{__version__} ({contact})",
                "Accept": "application/geo+json",
            },
        )
    except httpx2.HTTPError as e:
        # The exception's own text can quote the URL.
        raise FetchError(f"request failed: {type(e).__name__}") from None
    if response.status_code != 200:
        raise FetchError(f"HTTP {response.status_code}")
    try:
        body = response.json()
    except ValueError:
        raise FetchError("the response was not JSON") from None
    if not (
        isinstance(body, dict)
        and body.get("type") == "FeatureCollection"
        and isinstance(body.get("features"), list)
    ):
        raise FetchError("the response was not a FeatureCollection")
    return body


def parse(
    body: Mapping[str, Any], *, now: datetime, known: Mapping[str, AlertItem]
) -> dict[str, AlertItem]:
    """Turn a FeatureCollection into the alerts in force at ``now``, keyed by identity.

    ``known`` is what was tracked before; an update that no longer states its event's
    year takes it from there, so an alert running across New Year keeps one identity.
    """
    found: dict[str, AlertItem] = {}
    for feature in body["features"]:
        item = _item(feature, now=now, known=known)
        if item is None:
            continue
        # One event can arrive as several segments. Keep the newest message, and pick
        # the same one every time so a repeat poll is not mistaken for an update.
        current = found.get(item.id)
        if current is None or (item.issued_at, item.message_id) > (
            current.issued_at,
            current.message_id,
        ):
            found[item.id] = item
    return found


def _item(
    feature: Mapping[str, Any], *, now: datetime, known: Mapping[str, AlertItem]
) -> AlertItem | None:
    p = feature["properties"]
    if p.get("status") != "Actual":
        return None
    parameters = p.get("parameters") or {}
    issued_at = _time(p["sent"])
    expires_at = _time(p["expires"])
    ends_at = _time(p["ends"]) if p.get("ends") else None

    vtec = [m for v in parameters.get("VTEC", []) if (m := _VTEC.match(v))]
    live = [m for m in vtec if m["action"] not in _ENDING]
    if vtec and not live:
        return None
    if live:
        v = live[0]
        base = f"{v['office']}.{v['phenomena']}.{v['significance']}.{v['number']}"
        id_ = f"{base}.{_year(v['begins'], base, issued_at, known)}"
        office: str | None = v["office"]
        significance: Significance | None = _SIGNIFICANCE.get(v["significance"])
        action: str | None = v["action"]
    else:
        # No VTEC, as for a Special Weather Statement, or none in a form this reads
        # (an unexpected one is kept rather than lost): each message is its own item.
        id_ = p["id"]
        office = significance = action = None
    if ends_at is not None and ends_at <= now:
        return None
    # An event with no end ("until further notice") is reissued before its message
    # expires; it lasts while the feed lists it, not until that expiry.
    if ends_at is None and not live and expires_at <= now:
        return None

    return AlertItem(
        id=id_,
        event=p["event"],
        significance=significance,
        headline=p.get("headline"),
        severity=p.get("severity"),
        urgency=p.get("urgency"),
        certainty=p.get("certainty"),
        issued_at=issued_at,
        expires_at=expires_at,
        ends_at=ends_at,
        office=office,
        area=p.get("areaDesc"),
        description=p.get("description"),
        instruction=p.get("instruction"),
        tags=Tags(
            tornado_detection=_first(parameters, "tornadoDetection"),
            max_hail_size_in=_number(_first(parameters, "maxHailSize")),
            max_wind_gust_mph=_mph(_first(parameters, "maxWindGust")),
        ),
        vtec_action=action,
        message_id=p["id"],
        url=feature.get("id"),
    )


def _year(begins: str, base: str, issued_at: datetime, known: Mapping[str, AlertItem]) -> str:
    if begins != _NO_TIME:
        return "20" + begins[:2]
    for id_ in known:
        if id_.rsplit(".", 1)[0] == base:
            return id_.rsplit(".", 1)[1]
    return str(issued_at.year)


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def _first(parameters: Mapping[str, Any], name: str) -> str | None:
    values = parameters.get(name) or []
    return str(values[0]) if values else None


def _number(value: str | None) -> float | None:
    match = _NUMBER.search(value or "")
    return float(match[0]) if match else None


def _mph(value: str | None) -> float | None:
    # Marine products give knots; only a value stated in mph is taken as one.
    if value is None or "MPH" not in value.upper():
        return None
    return _number(value)
