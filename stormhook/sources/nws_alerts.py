"""Active NWS alerts at one point, from api.weather.gov.

Terms: NWS data is public domain (weather.gov/disclaimer); the NWS name and logo are
trademarks and no endorsement may be implied. The API requires a User-Agent and asks
that it carry a contact address, and recommends polling alerts no more often than every
30 seconds. Both are honoured here: the contact address goes in the User-Agent, as on
every request to the NWS API and on no other, and the poller waits at least 30 seconds
between requests.

An alert's identity is its VTEC event (office, phenomena, significance, event number and
year), which stays the same across the messages that update it, not the message id,
which is new every time. The active feed drops cancelled and expired messages rather
than carrying them, as a rule, so an alert ends by leaving the point's active list;
when that counts as ending is :func:`stormhook.tracking.diff`'s rule. The year in the
identity is the year the event was first issued, which is the year its number belongs
to (NWS Instruction 10-1703, section 2.1.6), not the year it begins.
``docs/research/nws-api.md`` holds the evidence for each of these rules.
"""

from __future__ import annotations

import asyncio
import contextlib
import email.utils
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

import httpx2
from pydantic import AwareDatetime, BaseModel, ConfigDict

from stormhook import __version__
from stormhook.clock import stamp

# The name this source goes by in payloads, trigger settings and saved records.
SOURCE: Final = "nws.alerts"
URL = "https://api.weather.gov/alerts/active"

_VTEC = re.compile(
    r"^/[OEX]\.(?P<action>[A-Z]{3})\.(?P<office>[A-Z]{4})\.(?P<phenomena>[A-Z]{2})\."
    r"(?P<significance>[A-Z])\.(?P<number>\d{4})\."
    r"(?P<begins>\d{6}T\d{4}Z)-(?P<ends>\d{6}T\d{4}Z)/$"
)
# The product class is the first letter (NWS Instruction 10-1703, section 2.1.1). A
# test product's content "does not reflect real-time environmental conditions or
# events", so T is left out. An experimental one (E, or X in an operational product)
# does, and one list of event numbers serves every class (section 2.1.6), so E and X
# are read exactly as O is.
_TEST_CLASS = "/T."
_NO_TIME = "000000T0000Z"
# Messages that end an event. The active feed drops most of them but was seen
# listing some on 2026-12-06, and a feature may list one beside a live event, as an
# upgrade does.
_ENDING = {"CAN", "EXP", "UPG"}
# Hail can be written without a leading zero (".75", "<.75").
_NUMBER = re.compile(r"\d*\.?\d+")

Significance = Literal["warning", "watch", "advisory", "statement"]
_SIGNIFICANCE: dict[str, Significance] = {
    "W": "warning",
    "A": "watch",
    "Y": "advisory",
    "S": "statement",
}


class FetchError(Exception):
    """A source could not be fetched or read. The message never holds the URL.

    Some of the URLs carry the location, so neither this message nor anything logged from
    it may quote the request.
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

    source: Literal["nws.alerts"] = SOURCE
    id: str
    event: str
    significance: Significance | None
    headline: str | None
    severity: str | None
    urgency: str | None
    certainty: str | None
    # Aware, so a time without a zone in a saved state file is refused when it is
    # loaded, not when it is first compared with the clock.
    issued_at: AwareDatetime
    expires_at: AwareDatetime
    ends_at: AwareDatetime | None
    office: str | None
    area: str | None
    description: str | None
    instruction: str | None
    tags: Tags
    vtec_action: str | None
    message_id: str
    url: str | None

    def is_over(self, now: datetime) -> bool:
        """Whether the alert's own end time has passed.

        That is the event's end, or for a product without VTEC its message's expiry,
        whatever ``ends`` it gives. An event with no end ("until further notice") is
        reissued before its message expires, so the clock never ends it; it lasts
        while the feed lists it.
        """
        if self.vtec_action is None:
            return self.expires_at <= now
        return self.ends_at is not None and self.ends_at <= now

    def describe(self) -> str:
        """Name the alert for the log and the failure email: its event and id."""
        return f"{self.event} {self.id}"

    def payload(self) -> dict[str, Any]:
        """Return the alert as the payload's ``item`` carries it.

        Every time is UTC with a ``Z``, converted from the offsets the NWS gives.
        """
        item = self.model_dump(mode="json")
        for name in ("issued_at", "expires_at", "ends_at"):
            value = getattr(self, name)
            item[name] = None if value is None else stamp(value)
        return item


_NO_END = datetime.max.replace(tzinfo=UTC)


def newer(a: AlertItem, b: AlertItem) -> bool:
    """Whether ``a`` is the version of an item to keep in place of ``b``.

    The one sent later. Segments of one product are sent together; of those, the one
    that ends later, since the event is in force at the point until then, and no end
    is later than any. Then the message id, so the same one is picked every time
    and a repeat poll is not mistaken for an update.

    This chooses between versions. Whether a message outranks another's end time is
    a different question, answered by sent time alone.
    """

    def order(item: AlertItem) -> tuple[datetime, datetime, str]:
        return (item.issued_at, item.ends_at or _NO_END, item.message_id)

    return order(a) > order(b)


async def fetch(
    client: httpx2.AsyncClient,
    *,
    latitude: float,
    longitude: float,
    contact: str,
    deadline: float = 25.0,
    served: list[datetime] | None = None,
) -> Any:
    """Fetch the active alerts for a point and return the decoded GeoJSON.

    Raises :class:`FetchError` for anything but a FeatureCollection in a 200, and
    for a request that takes longer than ``deadline`` seconds in all. The client's
    own timeouts apply to each read, so a server sending a byte at a time would
    otherwise hold a poll, and the staleness check after it, for ever.

    ``served`` collects the server's time as the response gives it (see
    :func:`served_time`), when it gives one with a zone, so the caller can check its
    own clock against it.
    """
    try:
        async with asyncio.timeout(deadline):
            response = await client.get(
                URL,
                # Four decimal places, about 11 metres; the API asks for no more.
                params={"point": f"{latitude:.4f},{longitude:.4f}", "status": "actual"},
                headers={
                    "User-Agent": f"stormhook/{__version__} ({contact})",
                    "Accept": "application/geo+json",
                },
            )
    except TimeoutError:
        raise FetchError(f"no complete response within {deadline:g} seconds") from None
    except httpx2.HTTPError as e:
        # The exception's own text can quote the URL.
        raise FetchError(f"request failed: {type(e).__name__}") from None
    except UnicodeEncodeError:
        # The configuration refuses such an address; this is the backstop.
        raise FetchError("the contact address cannot be sent in a header") from None
    if response.status_code != 200:
        raise FetchError(f"HTTP {response.status_code}")
    try:
        body = response.json()
    except ValueError, RecursionError:
        # RecursionError for JSON nested deeper than the decoder will go.
        raise FetchError("the response was not JSON") from None
    if not (
        isinstance(body, dict)
        and body.get("type") == "FeatureCollection"
        and isinstance(body.get("features"), list)
    ):
        raise FetchError("the response was not a FeatureCollection")
    if served is not None and (when := served_time(response.headers)):
        served.append(when)
    return body


def served_time(headers: Mapping[str, str]) -> datetime | None:
    """Return the server's time as a response gives it, or None if it gives none.

    That is its ``Date`` plus any ``Age``. A cache that serves a stored response may
    keep the origin's ``Date`` and say how long it has held it in ``Age``; then
    ``Date`` alone is behind by up to the response's whole lifetime, an hour for the
    forecast, which would make a right clock look wrong. The NWS API's own edge was
    seen (2026-12-20) to write ``Date`` afresh on each cached response and send no
    ``Age``, so this only matters for a cache between stormhook and the API.
    """
    when = _http_date(headers.get("Date"))
    age = headers.get("Age", "").strip()
    if when is None or not age.isdigit() or not age.isascii():
        return when
    try:
        return when + timedelta(seconds=int(age))
    except OverflowError:
        return None


def _http_date(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except TypeError, ValueError, IndexError, OverflowError:
        # OverflowError for a field too large for the C library.
        return None
    # "-0000" says the zone is unknown, which is no use for checking a clock. A time in
    # the last year a datetime can hold is refused too: times a day after the clock's
    # are worked out from it.
    if parsed.tzinfo is None or parsed.year >= datetime.max.year:
        return None
    return parsed


def parse(
    body: Mapping[str, Any],
    *,
    now: datetime,
    known: Mapping[str, AlertItem],
    skipped: list[str] | None = None,
    extra: list[str] | None = None,
    over: dict[str, AlertItem] | None = None,
    listing: list[str] | None = None,
) -> dict[str, AlertItem]:
    """Turn a FeatureCollection into the alerts in force at ``now``, keyed by identity.

    ``known`` is what was tracked before. An update that no longer states its event's
    year takes a tracked event's year when the messages it names show it belongs
    there; see ``_year``.

    ``over`` collects, by identity, the newest message for each event the feed still
    lists but whose own end time has already passed, so a tracked event can end as
    expired with its latest version rather than being missed. An event with such a
    message is not in force when that message was sent after every message still
    listing it as live: the later one is the event's own word that it is over. Unless
    ``known`` holds a version sent at the same time or later: then the live message
    is kept for tracking to judge against that version. A later one means the
    response is behind; one sent at the same time may be another segment of the
    product, and one segment ending says nothing about another.

    A feature that cannot be read is left out rather than failing the rest, so one
    malformed alert cannot hide a tornado warning beside it. ``skipped`` collects the
    exception type for each (its text could quote the feed). A feature naming more
    than one live VTEC event stands for one of them, chosen the same way every time;
    ``extra`` collects the identities of the others, which are left out, if the end
    the feature gives them is still to come. ``listing`` collects the same, but also
    those that came as an alert of their own as well, which are not left out: another
    alert's word that an event is in force stands beside its own messages.
    """
    unread: list[str] = []
    others: list[str] = []
    found: dict[str, AlertItem] = {}
    past: dict[str, AlertItem] = {} if over is None else over
    for feature in body["features"]:
        mine: list[str] = []
        try:
            item = _item(feature, now=now, known=known, extra=mine)
        except Exception as e:
            unread.append(type(e).__name__)
            continue
        if item is None:
            continue
        # The other events it lists count whether or not its own event is over.
        others.extend(mine)
        # One event can arrive as several segments. Keep one, by :func:`newer`.
        chosen = past if item.is_over(now) else found
        current = chosen.get(item.id)
        if current is None or newer(item, current):
            chosen[item.id] = item
    # A later message that is over outranks an older one the feed has not dropped.
    # By sent time alone: segments of one product share theirs, and one segment
    # ending says nothing about another. Not when a version sent at the same time or
    # later is known: a later one means both are behind, and the response is too; one
    # sent with it may be another segment, which this one ending says nothing about.
    for key, last in past.items():
        live = found.get(key)
        latest = known.get(key)
        if (
            live is not None
            and last.issued_at > live.issued_at
            and (latest is None or latest.issued_at < last.issued_at)
        ):
            del found[key]
    if skipped is not None:
        skipped.extend(unread)
    if extra is not None:
        # An event that also came as an alert of its own was not left out.
        extra.extend(dict.fromkeys(e for e in others if e not in found))
    if listing is not None:
        listing.extend(dict.fromkeys(others))
    return found


def _item(
    feature: Mapping[str, Any],
    *,
    now: datetime,
    known: Mapping[str, AlertItem],
    extra: list[str],
) -> AlertItem | None:
    p = feature["properties"]
    if p.get("status") != "Actual":
        return None
    parameters = p.get("parameters") or {}
    issued_at = _time(p["sent"])
    expires_at = _time(p["expires"])
    ends_at = _time(p["ends"]) if p.get("ends") else None

    raw = parameters.get("VTEC") or []
    # A list, as the API sends it; a bare string is one VTEC string, not characters.
    strings = [raw] if isinstance(raw, str) else raw
    vtec = [m for v in strings if (m := _VTEC.match(str(v)))]
    live = [m for m in vtec if m["action"] not in _ENDING]
    if vtec and not live:
        return None
    if not vtec and any(str(v).startswith(_TEST_CLASS) for v in strings):
        # A drill, even one sent with status Actual. Test strings are not mixed
        # with others; if one were, the event of the string that can be read is kept.
        return None
    if live:
        v = _choose(live, p["event"])
        named = _references(p.get("references"), parameters.get("expiredReferences"))
        # The messages named are this message's, whichever of its events they were
        # about, so they date an event only when it is the message's one event.
        sole = len(vtec) == 1
        if len(live) > 1:
            # The message's own ends may be another of its events'. The item is this
            # event, so it ends when this event does, or never for no end; a string
            # whose end cannot be read leaves the message's.
            own = _vtec_time(v["ends"])
            if own is not None or v["ends"] == _NO_TIME:
                ends_at = own
        elif ends_at is None:
            # The API has given ``ends`` whenever the VTEC string states an end;
            # this is the backstop for a message where it does not.
            ends_at = _vtec_time(v["ends"])

        def key(m: re.Match[str]) -> str:
            base = _base(m)
            year = _year(m["action"], m["begins"], base, issued_at, known, named, sole)
            return f"{base}.{year}"

        # Full identities, year included: event numbers restart every January. Only
        # those still in force by the end this message gives them; one whose end has
        # passed is over by its word, whatever this message's own event is doing.
        extra.extend(key(m) for m in live if m is not v and not _ended(m, now))
        id_ = key(v)
        office: str | None = v["office"]
        significance: Significance | None = _SIGNIFICANCE.get(v["significance"])
        action: str | None = v["action"]
    else:
        # No VTEC, as for a Special Weather Statement, or none in a form this reads
        # (an unexpected one is kept rather than lost): each message is its own item.
        # A cancellation is not one to start; the active feed has not been seen to
        # list one without VTEC, but nothing promises it will not.
        if p.get("messageType") == "Cancel":
            return None
        id_ = p["id"]
        office = significance = action = None

    item = AlertItem(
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
    return item


def _ended(m: re.Match[str], now: datetime) -> bool:
    end = _vtec_time(m["ends"])
    return end is not None and end <= now


def _base(m: re.Match[str]) -> str:
    return f"{m['office']}.{m['phenomena']}.{m['significance']}.{m['number']}"


def _choose(live: list[re.Match[str]], event: str) -> re.Match[str]:
    """Pick the one VTEC event a feature stands for, the same one every time.

    The feature's event name says which. Its last word names the significance
    ("Winter Storm Warning" is a W) and the rest the phenomena (:data:`_PHENOMENA`,
    "Winter Storm" is WS). Ties, and names that say nothing, fall back to the VTEC
    string's own order-free key, so a reordered list cannot flip identity.
    """
    stem, _, last = event.casefold().rpartition(" ")
    letter = {"warning": "W", "watch": "A", "advisory": "Y", "statement": "S"}.get(last)
    codes = _PHENOMENA.get(event.casefold(), _PHENOMENA.get(stem, ()))
    return min(
        live,
        key=lambda m: (
            m["significance"] != letter,
            m["phenomena"] not in codes,
            m["phenomena"],
            m["significance"],
            m["number"],
            m["office"],
        ),
    )


# VTEC phenomena codes by event name, or by the name less its last word. Only for
# choosing among several events in one message; a name missing here falls back to
# the significance and a fixed order. Old and renamed products are both listed.
_PHENOMENA: dict[str, tuple[str, ...]] = {
    "tornado": ("TO",),
    "severe thunderstorm": ("SV",),
    "flash flood": ("FF",),
    "flood": ("FA", "FL"),
    "areal flood": ("FA",),
    "hydrologic": ("HY",),
    "winter storm": ("WS",),
    "winter weather": ("WW",),
    "blizzard": ("BZ",),
    "ice storm": ("IS",),
    "lake effect snow": ("LE",),
    "wind chill": ("WC",),
    "extreme cold": ("EC",),
    "cold weather": ("CW",),
    "freeze": ("FZ",),
    "hard freeze": ("HZ",),
    "frost": ("FR",),
    "freezing fog": ("ZF",),
    "freezing rain": ("ZR",),
    "high wind": ("HW",),
    "wind": ("WI",),
    "extreme wind": ("EW",),
    "lake wind": ("LW",),
    "excessive heat": ("EH",),
    "extreme heat": ("XH",),
    "heat": ("HT",),
    "dense fog": ("FG",),
    "dense smoke": ("SM",),
    "blowing dust": ("DU",),
    "dust storm": ("DS",),
    "air stagnation": ("AS",),
    "ashfall": ("AF",),
    "red flag warning": ("FW",),
    "fire weather": ("FW",),
    "hurricane": ("HU",),
    "tropical storm": ("TR",),
    "typhoon": ("TY",),
    "storm surge": ("SS",),
    "coastal flood": ("CF",),
    "lakeshore flood": ("LS",),
    "high surf": ("SU",),
    "rip current": ("RP",),
    "special marine warning": ("MA",),
    "small craft": ("SC",),
    "gale": ("GL",),
    "storm": ("SR",),
    "hurricane force wind": ("HF",),
    "hazardous seas": ("SE",),
    "heavy freezing spray": ("UP",),
    "low water": ("LO",),
    "tsunami": ("TS",),
}


def _year(
    action: str,
    begins: str,
    base: str,
    issued_at: datetime,
    known: Mapping[str, AlertItem],
    named: Mapping[str, str | None],
    sole: bool,
) -> str:
    """Work out the year an event was first issued, which its number belongs to.

    A NEW message is the first issue, so it is the year that message was sent, or
    the year the event begins if that is earlier; never a later begin year, since
    an event issued on 31 December to begin in January keeps December's number.

    A later message does not say. In order: the tracked event whose message it
    names (``named``, from :func:`_references`); else the one tracked event with
    that number from a year in which a message it names was sent, which covers a
    chain whose latest message stormhook missed; else, with nothing tracked to
    go by, the earliest year in which a message it names was sent, if that is
    earlier than the year a NEW would get. A NEW message names nothing (none of 320
    did on 2026-12-06), so the earliest message in a chain is the first issue or
    later, never before it. That last step is only for a message with one event
    (``sole``): the messages it names are the message's, not one event's. The step
    before it is taken all the same, because it can only pick an event already
    tracked, and missing that one would let an event listed inside another alert
    end as gone while in force.

    A tracked event from another year is never assumed without such a reference:
    if stormhook missed this year's NEW, that would hide a new event as an update.
    An update across New Year naming nothing from the old year is seen as a new
    event, which is louder, not quieter.
    """
    year = issued_at.year
    if begins != _NO_TIME:
        year = min(year, 2000 + int(begins[:2]))
    if action == "NEW":
        return str(year)
    matches = {
        id_.rsplit(".", 1)[1]: item for id_, item in known.items() if id_.rsplit(".", 1)[0] == base
    }
    for tracked, item in matches.items():
        if item.message_id in named:
            return tracked
    years = {sent for sent in named.values() if sent is not None}.intersection(matches)
    if len(years) == 1:
        return years.pop()
    if sole:
        year = min([year, *(int(sent) for sent in named.values() if sent is not None)])
    return str(year)


def _references(references: Any, expired: Any) -> dict[str, str | None]:
    """Collect the earlier messages a message names, each with its sent year if given.

    ``references`` is a list of {"identifier": <message id>, "sent": ...}. Messages
    past their own expiry move out of it into the ``expiredReferences`` parameter,
    strings of "sender,identifier,sent" triples with spaces between; on 2026-12-06,
    13 of 223 CON and EXT messages named their earlier messages only there. Anything
    in another shape is passed over.
    """
    named: dict[str, str | None] = {}

    def add(identifier: object, sent: object) -> None:
        if not isinstance(identifier, str) or not identifier:
            return
        year = named.get(identifier)
        if isinstance(sent, str):
            with contextlib.suppress(ValueError):
                year = str(_time(sent).year)
        named[identifier] = year

    for ref in references if isinstance(references, list) else []:
        if isinstance(ref, Mapping):
            add(ref.get("identifier"), ref.get("sent"))
    strings = [expired] if isinstance(expired, str) else expired
    for string in strings if isinstance(strings, list) else []:
        for triple in str(string).split():
            parts = triple.split(",")
            if len(parts) == 3:
                add(parts[1], parts[2])
    return named


def _vtec_time(value: str) -> datetime | None:
    if value == _NO_TIME:
        return None
    try:
        return datetime.strptime(value, "%y%m%dT%H%MZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def _time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    # A time without a zone would be read as the host's own; refuse it, so the alert
    # is left out and logged rather than mistimed.
    if parsed.tzinfo is None:
        raise ValueError("a time without a zone")
    try:
        return parsed.astimezone(UTC)
    except OverflowError:
        # A time at the edge of the range, whose UTC value falls outside it.
        raise ValueError("a time out of range") from None


def _first(parameters: Mapping[str, Any], name: str) -> str | None:
    # Parameters come as lists; a bare value is taken whole, never by its first
    # character.
    values = parameters.get(name)
    if isinstance(values, list | tuple):
        return str(values[0]) if values else None
    return None if values is None or values == "" else str(values)


def _number(value: str | None) -> float | None:
    match = _NUMBER.search(value or "")
    return float(match[0]) if match else None


def _mph(value: str | None) -> float | None:
    # Marine products give knots; only a value stated in mph is taken as one.
    if value is None or "MPH" not in value.upper():
        return None
    return _number(value)
