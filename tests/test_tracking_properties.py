"""Properties of alert tracking that hold for every short sequence of responses.

The scenario tests each build one feed state by hand. These walk every sequence of a few
responses drawn from a small set of feature shapes, and check after each poll what must
hold whatever the feed did. What is expected comes from each shape's own times, written
down here, not from the code under test, with two exceptions. When each event ended, and
on which message, is taken from what the walk saw, for how long the memory of it may
last, for what is held back after it, and for which later message of it an ending may
since be waiting on. And whether a message listed beside a later one that is over may be
kept depends on what parse knew, which is taken from the tracker's own state.

Where the rules leave a choice open, a property takes the reading that cannot blame
the code for it: a message possibly outranked is not required to start anything, and
one surely outranked must not.

Not covered: identities across New Year; the choice among several events named for the
same significance; the poller's file and network failures; and judging by the API's
clock when the system's is far off, since the driver is given the time directly. Every
message here expires at its own end, so a response listing one whose end has passed
lists it after its expiry.
"""

import json
import random
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property
from itertools import pairwise
from pathlib import Path
from typing import Any

import httpx2
import pytest

from stormhook import config
from stormhook.delivery import Delivery
from stormhook.poller import AlertsPoller
from stormhook.sources.nws_alerts import AlertItem, parse
from stormhook.tracking import GIVE_UP_MISSES, REMEMBER_ENDED, Change, Ended, diff


def at(day: int, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, second, tzinfo=UTC)


TO = "KOUN.TO.W.0042.2026"
SV = "KOUN.SV.W.0100.2026"
FL = "KOUN.FL.W.0012.2026"
PREFIX = "urn:oid:2.49.0.1.840.0.prop."


@dataclass(frozen=True)
class Shape:
    """One feature the feed may list, with the facts the properties are judged by."""

    name: str
    event: str
    sent: datetime
    expires: datetime
    # Its own event's end; None for "until further notice" or no VTEC.
    end: datetime | None
    vtec: tuple[str, ...] = ()
    # Its own event's identity; None for a product keyed by its message.
    key: str | None = None
    ending: bool = False
    # Other events its VTEC lists as live, with the end it gives each.
    lists: tuple[tuple[str, datetime | None], ...] = ()
    readable: bool = True
    # The message's own ends, where it is not its event's end.
    message_end: datetime | None = None

    @property
    def message_id(self) -> str:
        return PREFIX + self.name

    @property
    def identity(self) -> str:
        return self.key or self.message_id

    def over(self, now: datetime) -> bool:
        if not self.vtec:
            return self.expires <= now
        return self.end is not None and self.end <= now

    @cached_property
    def feature(self) -> dict[str, Any]:
        sent = self.sent.isoformat() if self.readable else "not a time"
        parameters: dict[str, Any] = {"VTEC": list(self.vtec)} if self.vtec else {}
        ends = self.message_end or self.end
        return {
            "id": f"https://api.weather.gov/alerts/{self.message_id}",
            "type": "Feature",
            "geometry": None,
            "properties": {
                "id": self.message_id,
                "areaDesc": "Example County, OK",
                "sent": sent,
                "effective": sent,
                "onset": sent,
                "expires": self.expires.isoformat(),
                "ends": ends.isoformat() if ends else None,
                "status": "Actual",
                "messageType": "Cancel" if self.ending else "Alert",
                "severity": "Extreme",
                "certainty": "Observed",
                "urgency": "Immediate",
                "event": self.event,
                "headline": f"{self.event} issued by NWS Example",
                "description": "An invented storm over an invented town.",
                "instruction": "Take shelter.",
                "parameters": parameters,
            },
        }


def _tornado(name: str, action: str, sent: datetime, end: datetime, vtec_end: str) -> Shape:
    begins = "261205T2240Z" if action == "NEW" else "000000T0000Z"
    return Shape(
        name,
        "Tornado Warning",
        sent,
        end,
        end,
        (f"/O.{action}.KOUN.TO.W.0042.{begins}-{vtec_end}/",),
        TO,
        ending=action == "CAN",
    )


# One tornado warning's messages: issued, extended, then cut short by a later one.
FIRST = _tornado("first", "NEW", at(5, 22, 40), at(5, 23, 40), "261205T2340Z")
EXTENDED = _tornado("extended", "CON", at(5, 22, 50), at(6, 0, 10), "261206T0010Z")
CUT = _tornado("cut", "CON", at(5, 22, 55), at(5, 23, 20), "261205T2320Z")
# Segments sent with the extension: one ending later, one ending soon. Their names
# sort on either side of the extension's, so a choice by message id is wrong once.
BROAD = _tornado("broad", "CON", at(5, 22, 50), at(6, 0, 30), "261206T0030Z")
SHORT = _tornado("short", "CON", at(5, 22, 50), at(5, 23, 5), "261205T2305Z")
# And one ending with it, the same in all but its message id.
TWIN = _tornado("twin", "CON", at(5, 22, 50), at(6, 0, 10), "261206T0010Z")
CANCEL = _tornado("cancel", "CAN", at(5, 22, 58), at(6, 0, 10), "261206T0010Z")
# A message sent after the cut that puts the event back in force for days.
RESUMED = _tornado("resumed", "EXT", at(5, 22, 58), at(9, 0, 0), "261209T0000Z")
# A first message whose own end is days away, for sequences that last days.
FAR = _tornado("far", "NEW", at(5, 22, 40), at(9, 0, 0), "261209T0000Z")
# One sent after the cut that ends the warning soon after it, for the long gap.
LATER = _tornado("later", "CON", at(5, 22, 58), at(5, 23, 25), "261205T2325Z")
# Another warning whose message also lists the tornado warning as live.
SEVERE = Shape(
    "severe",
    "Severe Thunderstorm Warning",
    at(5, 22, 45),
    at(5, 23, 50),
    at(5, 23, 50),
    (
        "/O.NEW.KOUN.SV.W.0100.261205T2245Z-261205T2350Z/",
        "/O.CON.KOUN.TO.W.0042.000000T0000Z-261206T0010Z/",
    ),
    SV,
    lists=((TO, at(6, 0, 10)),),
)
# One still in force itself that gives the tornado warning an end which passes first.
LASTING = Shape(
    "lasting",
    "Severe Thunderstorm Warning",
    at(5, 22, 45),
    at(6, 1, 0),
    at(6, 1, 0),
    (
        "/O.NEW.KOUN.SV.W.0101.261205T2245Z-261206T0100Z/",
        "/O.CON.KOUN.TO.W.0042.000000T0000Z-261205T2330Z/",
    ),
    "KOUN.SV.W.0101.2026",
    lists=((TO, at(5, 23, 30)),),
)
# The tornado warning in a message that also lists a severe thunderstorm warning
# ending sooner, and whose own ends follows that one.
PAIR = Shape(
    "pair",
    "Tornado Warning",
    at(5, 22, 52),
    at(6, 0, 10),
    at(6, 0, 10),
    (
        "/O.CON.KOUN.TO.W.0042.000000T0000Z-261206T0010Z/",
        "/O.CON.KOUN.SV.W.0102.000000T0000Z-261205T2330Z/",
    ),
    TO,
    lists=(("KOUN.SV.W.0102.2026", at(5, 23, 30)),),
    message_end=at(5, 23, 30),
)
# One sent after the cut that lists the tornado warning as extended.
LATE = Shape(
    "late",
    "Severe Thunderstorm Warning",
    at(5, 22, 58),
    at(6, 1, 0),
    at(6, 1, 0),
    (
        "/O.NEW.KOUN.SV.W.0103.261205T2258Z-261206T0100Z/",
        "/O.EXT.KOUN.TO.W.0042.000000T0000Z-261206T0100Z/",
    ),
    "KOUN.SV.W.0103.2026",
    lists=((TO, at(6, 1, 0)),),
)
UNREADABLE = Shape(
    "unreadable",
    "Tornado Warning",
    at(5, 22, 59),
    at(6, 1, 0),
    at(6, 1, 0),
    ("/O.EXT.KOUN.TO.W.0042.000000T0000Z-261206T0100Z/",),
    readable=False,
)
FLOOD = Shape(
    "flood",
    "Flood Warning",
    at(5, 22, 30),
    at(5, 23, 30),
    None,
    ("/O.CON.KOUN.FL.W.0012.000000T0000Z-000000T0000Z/",),
    FL,
)
STATEMENT = Shape("statement", "Special Weather Statement", at(5, 22, 35), at(5, 23, 30), None)

SHAPES = {
    s.message_id: s
    for s in (
        FIRST,
        EXTENDED,
        CUT,
        BROAD,
        SHORT,
        TWIN,
        CANCEL,
        RESUMED,
        FAR,
        LATER,
        SEVERE,
        LASTING,
        PAIR,
        LATE,
        UNREADABLE,
        FLOOD,
        STATEMENT,
    )
}

RESPONSES: dict[str, tuple[Shape, ...]] = {
    "nothing": (),
    "first": (FIRST,),
    "extended": (EXTENDED,),
    "first+extended": (FIRST, EXTENDED),
    "cut": (CUT,),
    "extended+cut": (EXTENDED, CUT),
    "first+cut": (FIRST, CUT),
    "short": (SHORT,),
    "extended+short": (EXTENDED, SHORT),
    "first+short": (FIRST, SHORT),
    "extended+broad": (EXTENDED, BROAD),
    "twin": (TWIN,),
    "extended+twin": (EXTENDED, TWIN),
    "cancel": (CANCEL,),
    "resumed": (RESUMED,),
    "cut+resumed": (CUT, RESUMED),
    "severe": (SEVERE,),
    "lasting": (LASTING,),
    "pair": (PAIR,),
    "first+late": (FIRST, LATE),
    "first+unreadable": (FIRST, UNREADABLE),
    "extended+unreadable": (EXTENDED, UNREADABLE),
    "cut+unreadable": (CUT, UNREADABLE),
    "short+unreadable": (SHORT, UNREADABLE),
    "cut+severe": (CUT, SEVERE),
    "cut+severe+unreadable": (CUT, SEVERE, UNREADABLE),
    "unreadable": (UNREADABLE,),
    "flood": (FLOOD,),
    "statement": (STATEMENT,),
}

# Poll times. Between them the short segment ends (23:05), the cut message's end
# passes (23:20), the statement and the flood message expire (23:30), the first
# message's end passes (23:40) and the extension's (00:10), and memory lapses.
SCHEDULES = (
    (at(5, 23, 0), at(5, 23, 0, 30), at(5, 23, 1)),
    (at(5, 23, 0), at(5, 23, 30), at(5, 23, 50)),
    (at(5, 23, 30), at(6, 0, 20), at(6, 0, 40)),
    (at(5, 23, 0), at(5, 23, 50), at(7, 0, 50)),
)

# Days of a message cut short while an older one stays listed, in force or over
# itself, less than half a day between polls, so the cut message is more than a day
# old by the last.
DAYS = (at(5, 23, 0), at(5, 23, 30), at(6, 11, 0), at(6, 22, 0), at(7, 0, 30))
DAYS_RESPONSES: dict[str, tuple[Shape, ...]] = {
    "nothing": (),
    "far": (FAR,),
    "extended": (EXTENDED,),
    "cut": (CUT,),
    "far+cut": (FAR, CUT),
    "far+unreadable": (FAR, UNREADABLE),
    "cut+resumed": (CUT, RESUMED),
}

# Ended on its latest message and held back while older ones are listed, then no
# good response for more than a day, so the memory lapses before the next.
GAP = (at(5, 23, 0), at(5, 23, 10), at(5, 23, 30), at(6, 11, 0), at(7, 17, 0))
GAP_RESPONSES: dict[str, tuple[Shape, ...]] = {
    "nothing": (),
    "far": (FAR,),
    "far+later": (FAR, LATER),
    "far+cut": (FAR, CUT),
}

# Every response by name; a name in more than one plan means the same in each.
BY_NAME = {**RESPONSES, **DAYS_RESPONSES, **GAP_RESPONSES}
assert all(
    BY_NAME[name] == shapes
    for table in (RESPONSES, DAYS_RESPONSES, GAP_RESPONSES)
    for name, shapes in table.items()
)

PLANS: list[tuple[tuple[datetime, ...], dict[str, tuple[Shape, ...]]]] = [
    *((times, RESPONSES) for times in SCHEDULES),
    (DAYS, DAYS_RESPONSES),
    (GAP, GAP_RESPONSES),
]


@dataclass(frozen=True)
class State:
    """What the poller carries from one good response to the next."""

    items: dict[str, AlertItem]
    missing: dict[str, int]
    ended: dict[str, Ended]
    returning: frozenset[str]
    waiting: dict[str, AlertItem]


EMPTY = State({}, {}, {}, frozenset(), {})


@dataclass(frozen=True)
class Poll:
    state: State
    changes: list[Change]
    complete: bool


# Parsing depends only on the response, the time and what is known, and polling only
# on those and the state; most sequences reach the same state by many paths. Nothing
# here changes what either returns.
_parsed: dict[object, Any] = {}
_polled: dict[object, Poll] = {}


def step(state: State, shapes: tuple[Shape, ...], now: datetime, *, flip: bool = False) -> Poll:
    """Poll once, wired as :meth:`AlertsPoller.poll_once` wires parse and diff."""
    memo = (
        tuple(sorted(state.items.items())),
        tuple(sorted(state.missing.items())),
        tuple(sorted((k, e.item, e.until) for k, e in state.ended.items())),
        tuple(sorted(state.returning)),
        tuple(sorted(state.waiting.items())),
        tuple(s.name for s in shapes),
        now,
        flip,
    )
    if memo not in _polled:
        _polled[memo] = _step(state, shapes, now, flip)
    return _polled[memo]


def _step(state: State, shapes: tuple[Shape, ...], now: datetime, flip: bool) -> Poll:
    known = {**{k: e.item for k, e in state.ended.items() if e.until > now}, **state.items}
    seen = (tuple(s.name for s in shapes), flip, now, tuple(sorted(known.items())))
    if seen not in _parsed:
        features = [s.feature for s in shapes]
        if flip:
            features.reverse()
        skipped: list[str] = []
        extra: list[str] = []
        listing: list[str] = []
        over: dict[str, AlertItem] = {}
        current = parse(
            {"type": "FeatureCollection", "features": features},
            now=now,
            known=known,
            skipped=skipped,
            extra=extra,
            over=over,
            listing=listing,
        )
        _parsed[seen] = (current, skipped, listing, over)
    current, skipped, listing, over = _parsed[seen]
    result = diff(
        state.items,
        current,
        now=now,
        missing=state.missing,
        complete=not skipped,
        listed=set(state.items).intersection(listing),
        ended=state.ended,
        returning=state.returning,
        over=over,
        waiting=state.waiting,
    )
    after = State(
        result.tracked,
        result.missing,
        result.ended,
        frozenset(result.returning),
        result.waiting,
    )
    return Poll(after, result.changes, not skipped)


def restart(state: State) -> State:
    """Load the state as a new poller would: items, what has ended and what is waiting."""

    def copy(item: AlertItem) -> AlertItem:
        return AlertItem.model_validate(json.loads(json.dumps(item.model_dump(mode="json"))))

    return State(
        {k: copy(v) for k, v in state.items.items()},
        {},
        {
            k: Ended(copy(e.item), datetime.fromisoformat(e.until.isoformat()))
            for k, e in state.ended.items()
        },
        frozenset(),
        {k: copy(v) for k, v in state.waiting.items()},
    )


def sign(changes: list[Change]) -> list[tuple[str, str, str | None, str]]:
    return sorted((c.transition, c.item.id, c.end_reason, c.item.message_id) for c in changes)


def view(state: State) -> tuple[object, ...]:
    return (
        sorted((k, v.message_id) for k, v in state.items.items()),
        sorted(state.missing.items()),
        sorted((k, e.item.message_id, e.until) for k, e in state.ended.items()),
        sorted(state.returning),
        sorted((k, v.message_id) for k, v in state.waiting.items()),
    )


Seen = list[tuple[datetime, Shape]]
# When each event last ended, as the walk saw it, and on which message.
Ends = dict[str, tuple[datetime, Shape]]
# The response before this one, and when it was listed.
Previous = tuple[tuple[Shape, ...], datetime] | None


def outranked(
    shape: Shape,
    seen: Seen,
    now: datetime,
    *,
    surely: bool = True,
    ends: Ends | None = None,
    known: dict[str, datetime] | None = None,
) -> bool:
    """Whether a later message of the event that is over outranks this one.

    Surely for a day after it was first listed, and after that for as long as it or
    older messages of the event go on being listed less than half a day apart: the
    memory of it is renewed only once half of it is left, so the state is not
    rewritten on every response. Perhaps for as long as it is remembered at all: that
    memory runs from when the event ended (``ends``, as observed), or from a later
    listing of the event that renewed it, for a day, or until the message expires if
    that is later. Never once a message sent after it has been seen: that is the
    event's latest word. Except, perhaps, when it is listed in this response and the
    message sent after it is no longer known (``known``, when each event's latest
    known version was sent): then nothing keeps the older one beside it.
    """
    for when, later in seen:
        if not (
            later.key == shape.key
            and not later.ending
            and later.sent > shape.sent
            and later.over(now)
        ):
            continue
        newest = (known or {}).get(later.identity)
        if (
            not surely
            and any(t == now for t, s in seen if s is later)
            and (newest is None or newest <= later.sent)
        ):
            # Listed in this response, it outranks the older one here and now unless a
            # version sent after it is still known, which keeps the older one listed.
            return True
        if any(s.key == shape.key and not s.ending and s.sent > later.sent for _, s in seen):
            continue
        first = min(t for t, s in seen if s is later)
        if now - first < REMEMBER_ENDED:
            return True
        if not surely:
            # Otherwise only the memory of it can: that starts when the event ends, and
            # only a listing of the event renews it. It lasts a day from the latest of
            # those, or to its message's expiry if that is later.
            mine = [t for t, s in seen if s.key == shape.key and s.sent <= later.sent]
            ended_at = (ends or {}).get(later.identity, (first, later))[0]
            renewed = max([t for t in mine if t < now] + [ended_at])
            expiry = max(s.expires for _, s in seen if s.key == shape.key and s.sent == later.sent)
            if now < max(renewed + REMEMBER_ENDED, expiry):
                return True
            continue
        since = {t for t, s in seen if t > when and s.key == shape.key and s.sent <= later.sent}
        chain = [when, *sorted(since)]
        if chain[-1] == now and all(b - a < REMEMBER_ENDED / 2 for a, b in pairwise(chain)):
            return True
    return False


def waited_on(
    seen: Seen, ends: Ends | None, key: str, sent: datetime, now: datetime
) -> list[Shape]:
    """Messages of an event, over now and sent after ``sent``, seen since it last ended.

    Seen while the event was tracked, such a message is what its end waits on when a
    response that could not be read held it back: remembered, it counts as listed
    again in every response until the event ends, or until a live message of its own
    sent at the same time or later updates it.
    """
    last = (ends or {}).get(key)
    return [
        s
        for t, s in seen
        if (last is None or t > last[0])
        and s.identity == key
        and s.readable
        and not s.ending
        and s.over(now)
        and s.sent > sent
    ]


def present(shapes: tuple[Shape, ...], key: str, when: datetime) -> bool:
    """Whether a response listed an event as in force: its own message, or another's."""
    for s in shapes:
        if not s.readable:
            continue
        if s.identity == key and not s.ending and not s.over(when):
            later_over = any(
                o.readable
                and o.identity == key
                and not o.ending
                and o.over(when)
                and o.sent > s.sent
                for o in shapes
            )
            if not later_over:
                return True
        if any(k == key and (e is None or e > when) for k, e in s.lists):
            return True
    return False


def check(
    before: State,
    poll: Poll,
    now: datetime,
    seen: Seen,
    previous: Previous = None,
    ends: Ends | None = None,
) -> list[str]:
    """Problems with one poll, each named by the property it breaks.

    ``previous`` is the response before this one, if there was one, and ``ends``
    when each event last ended before this poll.
    """
    found = []
    listed_now = [s for t, s in seen if t == now]
    changes = poll.changes
    after = poll.state
    by_key = {c.item.id: c for c in changes}
    for key, n in Counter(c.item.id for c in changes).items():
        if n > 1:
            found.append(f"order: {n} changes for {key} in one poll")
    for c in changes:
        key, shape = c.item.id, SHAPES[c.item.message_id]
        was = key in before.items
        if c.transition == "started" and was:
            found.append(f"order: started {key}, already tracked")
        if c.transition != "started" and not was:
            found.append(f"order: {c.transition} {key}, not tracked")
        if c.transition != "ended" and after.items.get(key) != c.item:
            found.append(f"order: {c.transition} {key} but not tracked as that version")
        if c.transition == "ended" and key in after.items:
            found.append(f"order: ended {key} but still tracked")
        if c.transition == "updated" and was:
            old = before.items[key]
            if c.item.issued_at < old.issued_at:
                found.append(f"rollback: updated {key} from {_name(old)} to {shape.name}")
            if c.item.message_id == old.message_id:
                found.append(f"rollback: updated {key} to the same message {shape.name}")
        if c.transition != "ended" and shape.over(now):
            found.append(f"over: {c.transition} {key} on {shape.name}, whose end has passed")
        if c.transition == "ended":
            if c.end_reason == "expired" and not shape.over(now):
                found.append(f"reason: {key} expired on {shape.name}, whose end has not passed")
            tracked = before.items.get(key)
            if c.end_reason == "expired" and tracked is not None:
                # On the latest word: of its own messages sent after the copy tracked
                # and over, listed now or waited on, the one sent last.
                latest = [
                    s
                    for s in listed_now
                    if s.identity == key
                    and s.readable
                    and not s.ending
                    and s.over(now)
                    and s.sent > tracked.issued_at
                ]
                latest += waited_on(seen, ends, key, tracked.issued_at, now)
                if any(s.sent > shape.sent for s in latest):
                    word = max(latest, key=lambda s: s.sent)
                    found.append(f"reason: {key} expired on {shape.name}, not on {word.name}")
            if (
                c.end_reason == "expired"
                and tracked is not None
                and c.item.message_id != tracked.message_id
                and shape.sent <= tracked.issued_at
            ):
                found.append(
                    f"reason: {key} expired on {shape.name}, not sent after {_name(tracked)}"
                )
            if c.end_reason == "gone" and shape.over(now):
                found.append(f"reason: {key} gone on {shape.name}, whose end has passed")
            if c.end_reason == "gone" and (
                previous is None or present(previous[0], key, previous[1])
            ):
                # Gone takes two good responses in a row without it.
                found.append(f"briefly behind: {key} gone after one response without it")
            if tracked is not None and not SHAPES[tracked.message_id].over(now):
                version = SHAPES[tracked.message_id]
                older = [
                    s
                    for s in listed_now
                    if s.identity == key
                    and not s.ending
                    and not s.over(now)
                    and s.sent < version.sent
                ]
                sent_after = [
                    s
                    for s in listed_now
                    if s.identity == key and not s.ending and s.over(now) and s.sent > version.sent
                ]
                sent_after += waited_on(seen, ends, key, version.sent, now)
                if older and not sent_after and key not in poll.state.items:
                    # Only an older message is listed beside it; a segment sent with it
                    # that is over says nothing about it.
                    found.append(
                        f"segment: {key} ended on {version.name}, in force, beside {older[0].name}"
                    )
            if (
                not poll.complete
                and (shape.vtec or c.end_reason != "expired")
                and before.missing.get(key, 0) + 1 < GIVE_UP_MISSES
            ):
                found.append(f"incomplete: {key} ended {c.end_reason} on an incomplete response")
        if c.transition != "ended" and outranked(shape, seen, now):
            found.append(f"outranked: {c.transition} {key} on {shape.name}, sent before one over")
        if c.transition == "started" and ends and key in ends:
            when, version = ends[key]
            # Remembered for a day, or until the ended message expires if that is later,
            # unless a later message of it has been seen since and taken its place.
            replaced = any(
                t >= when and s.identity == key and s.sent > version.sent for t, s in seen
            )
            until = when + REMEMBER_ENDED
            if not replaced:
                until = max(until, version.expires)
            own = [s for s in listed_now if s.identity == key and not s.ending and not s.over(now)]
            if (
                when < now
                and now < until
                and own
                and all(s is version or s.sent < version.sent for s in own)
                and (previous is None or not any(s.identity == key for s in previous[0]))
            ):
                # Listed again with the same or an older message, it is held back once.
                found.append(f"briefly behind: started {key} on its first listing since it ended")
    for key, item in after.items.items():
        if key not in before.items and key not in by_key:
            found.append(f"order: {key} tracked without a start")
        if not any(s.message_id == item.message_id and not s.over(t) for t, s in seen):
            # Each version tracked was listed in force once; one that never was is not
            # the event's state, only word that it is over.
            found.append(f"never in force: {key} tracked on {_name(item)}")
        if not poll.complete:
            continue
        # Its own later message is over: a complete response ends it, whether that
        # message is listed in it or remembered from one held back. Within half a day
        # of its last sighting, when the memory of it surely holds.
        for o in waited_on(seen, ends, key, item.issued_at, now):
            last_seen = max(t for t, s in seen if s is o)
            if now - last_seen < REMEMBER_ENDED / 2:
                found.append(f"outlived: {key} still tracked on {_name(item)} after {o.name}")
                break
        if key in before.items and before.items[key] != item and key not in by_key:
            found.append(f"order: {key} moved to {_name(item)} without an update")
    for key in before.items:
        if key not in after.items and key not in by_key:
            found.append(f"order: {key} dropped without an end")
    return found


def ended(ends: Ends, poll: Poll, now: datetime) -> Ends:
    """Add the events this poll ended to ``ends``."""
    return {
        **ends,
        **{
            c.item.id: (now, SHAPES[c.item.message_id])
            for c in poll.changes
            if c.transition == "ended"
        },
    }


def _name(item: AlertItem) -> str:
    return item.message_id.removeprefix(PREFIX)


def settle(
    before: State, after: Poll, shapes: tuple[Shape, ...], now: datetime, seen: Seen, ends: Ends
) -> list[str]:
    """Problems that show when the same response is listed again and again.

    Twice more for a complete response; for one with an unreadable alert, until
    stormhook has given up waiting for it. ``before`` is the state the poll started
    from, and ``ends`` when each event last ended, this poll included.
    """
    found = []
    state = after.state
    start = state
    for i in range(2 if after.complete else GIVE_UP_MISSES + 1):
        start = state
        poll = step(state, shapes, now)
        found += check(state, poll, now, seen, (shapes, now), ends)
        if i == 0 and not state.missing and not state.returning and poll.changes:
            found.append(f"repeat: listed again, {sign(poll.changes)}")
        ends = ended(ends, poll, now)
        state = poll.state
    listed = [s for s in shapes if s.readable and not s.ending and not s.over(now)]
    # Each judged the way that cannot blame the code for a choice the rules leave open.
    # What parse knew at the last of those polls: what the response is judged against.
    known: dict[str, datetime] = {
        k: e.item.issued_at for k, e in start.ended.items() if e.until > now
    }
    known.update({k: v.issued_at for k, v in start.items.items()})
    surely = [
        s for s in listed if not outranked(s, seen, now, surely=False, ends=ends, known=known)
    ]
    perhaps = [s for s in listed if not outranked(s, seen, now)]
    listing = {s.identity for s in perhaps}
    listing |= {
        key for s in shapes if s.readable for key, end in s.lists if end is None or end > now
    }
    for key, item in state.items.items():
        # A version still in force is kept while only older messages are listed.
        kept_live = not SHAPES[item.message_id].over(now) and key in {s.identity for s in listed}
        if key not in listing and not kept_live:
            found.append(f"stuck: {key} still tracked with nothing live listing it")
    if not after.complete:
        return found
    for key, item in {**before.items, **after.state.items}.items():
        # Listed by another alert as in force, and not ended by a later message of its
        # own that is over, it stays: whether it was tracked before this poll or only
        # after it.
        kept_by = [
            s
            for s in shapes
            if s.readable and any(k == key and (e is None or e > now) for k, e in s.lists)
        ]
        ended_by = [
            s
            for s in shapes
            if s.identity == key
            and s.readable
            and not s.ending
            and s.over(now)
            and s.sent > item.issued_at
        ]
        # Or one an end held back was waiting on. The ends of this poll are left out:
        # what matters is what was seen since the one before.
        earlier = {k: v for k, v in ends.items() if v[0] < now}
        ended_by += waited_on(seen, earlier, key, item.issued_at, now)
        if kept_by and not ended_by and key not in state.items:
            found.append(f"dropped: {key} not tracked while {kept_by[0].name} lists it in force")
    for shape in surely:
        if shape.identity not in state.items:
            found.append(f"missed: {shape.identity} not tracked while {shape.name} is listed")
    for key, item in state.items.items():
        mine = [s for s in surely if s.identity == key]
        if not mine:
            continue
        kept = SHAPES[item.message_id]
        latest = max(s.sent for s in mine)
        reach = max(s.end or datetime.max.replace(tzinfo=UTC) for s in mine if s.sent == latest)
        if kept.sent < latest:
            found.append(f"kept: {key} kept {kept.name} while a later live message is listed")
        elif kept.sent == latest and (kept.end or datetime.max.replace(tzinfo=UTC)) < reach:
            found.append(f"kept: {key} kept {kept.name}, not a segment sent with it ending later")
    return found


@dataclass(frozen=True)
class Problem:
    rule: str
    path: tuple[str, ...]


def walk() -> Iterator[Problem]:
    """Every sequence of responses on every plan, with at most one restart."""

    def go(
        plan: tuple[tuple[datetime, ...], dict[str, tuple[Shape, ...]]],
        state: State,
        seen: Seen,
        path: tuple[str, ...],
        fresh: bool,
        ends: Ends,
        previous: Previous,
    ) -> Iterator[Problem]:
        times, responses = plan
        depth = sum(1 for p in path if p != "restart")
        if depth == len(times):
            return
        now = times[depth]
        if fresh and depth:
            again = restart(state)
            # The counts of misses and what was held back are not saved, by design.
            if view(again)[::2] != view(state)[::2]:
                yield Problem("restart: state changed by saving and loading", path)
            yield from go(plan, again, seen, (*path, "restart"), False, ends, previous)
        for name, shapes in responses.items():
            here = (*path, f"{now:%d %H:%M:%S} {name}")
            known = seen + [(now, s) for s in shapes if s.readable]
            poll = step(state, shapes, now)
            flipped = step(state, shapes, now, flip=True)
            now_ended = ended(ends, poll, now)
            found = check(state, poll, now, known, previous, ends)
            found += settle(state, poll, shapes, now, known, now_ended)
            for rule in found:
                yield Problem(rule, here)
            if sign(poll.changes) != sign(flipped.changes) or view(poll.state) != view(
                flipped.state
            ):
                yield Problem("order of features changed the result", here)
            yield from go(plan, poll.state, known, here, fresh, now_ended, (shapes, now))

    for plan in PLANS:
        yield from go(plan, EMPTY, [], (), True, {}, None)


def summarise(problems: list[Problem]) -> str:
    shortest: dict[str, Problem] = {}
    count: Counter[str] = Counter()
    for p in problems:
        count[p.rule] += 1
        if p.rule not in shortest or len(p.path) < len(shortest[p.rule].path):
            shortest[p.rule] = p
    lines = []
    for rule, n in count.most_common():
        lines.append(f"{rule} ({n} sequences), shortest: {' / '.join(shortest[rule].path)}")
    return "\n".join(lines)


def test_tracking_keeps_its_promises_over_every_short_sequence() -> None:
    problems = list(walk())
    assert not problems, summarise(problems)


# The driver above against the real poller, so it cannot drift from how polling wires
# parse and diff, or from what the state file keeps across a restart: a random sample,
# the sequences that restart while an end waits on a message the response after does
# not list, where only that message can end the event, one whose memory lapses, one
# that ends as gone and comes back, and one kept in force by another alert.

SECRETS_TOML = """
[location]
latitude = 35.2226
longitude = -97.4395

[contact]
email = "someone@example.com"
"""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _sample(count: int) -> list[tuple[tuple[datetime, ...], list[str], int | None]]:
    chooser = random.Random(20261208)
    sample: list[tuple[tuple[datetime, ...], list[str], int | None]] = []
    for _ in range(count):
        times, responses = chooser.choice(PLANS)
        names = [chooser.choice(list(responses)) for _ in times]
        sample.append((times, names, chooser.choice([None, *range(1, len(times))])))
    return sample


WAITING_ACROSS_A_RESTART = [
    (SCHEDULES[1], ["first", "cut+unreadable", after], 2)
    for after in ("extended", "severe", "twin", "nothing")
]
# And one whose memory has lapsed by the last poll: what parse is told it knows must
# leave it out, or the cut message no longer outranks the first.
MEMORY_LAPSED = [(GAP, ["far+later", "nothing", "nothing", "nothing", "far+cut"], None)]
# And one that ends as gone and is then listed in two responses in a row: held back on
# the first, started on the second only if what was held back reaches diff.
CAME_BACK = [(DAYS, ["far", "nothing", "nothing", "far", "far"], None)]
# And one whose own end has passed while another alert lists it as extended: it stays
# in force only if that listing reaches diff.
LISTED_ELSEWHERE = [(SCHEDULES[2], ["first+extended", "first+late", "resumed"], None)]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("times", "names", "restart_at"),
    [*_sample(40), *WAITING_ACROSS_A_RESTART, *MEMORY_LAPSED, *CAME_BACK, *LISTED_ELSEWHERE],
)
async def test_the_driver_polls_as_the_poller_does(
    tmp_path: Path, times: tuple[datetime, ...], names: list[str], restart_at: int | None
) -> None:
    # One trigger on every event the shapes use, reporting everything, so what it
    # queues follows every change the walk makes. Nothing is sent: the sender never
    # runs, so what is pending is all it ever planned, in the order it was planned.
    events = sorted({shape.event for shapes in BY_NAME.values() for shape in shapes})
    (tmp_path / config.CONFIG_FILE).write_text(
        '[[targets]]\nid = "receiver"\nname = "Receiver"\n\n'
        '[[triggers]]\nid = "every-alert"\nname = "Every alert"\ntarget = "receiver"\n'
        'report = ["started", "updated", "ended"]\nsource = "nws.alerts"\n'
        f"events = {json.dumps(events)}\n",
        encoding="utf-8",
    )
    (tmp_path / config.SECRETS_FILE).write_text(SECRETS_TOML, encoding="utf-8")
    queue: list[dict[str, Any]] = []
    planned: dict[str, Delivery] = {}
    clock = [times[0]]

    def answer(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=queue.pop(0))

    def start() -> AlertsPoller:
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(answer))
        now: Callable[[], datetime] = lambda: clock[0]  # noqa: E731
        return AlertsPoller(config.load(tmp_path), tmp_path, client=client, clock=now)

    poller = start()
    state = EMPTY
    try:
        for i, (now, name) in enumerate(zip(times, names, strict=True)):
            if i == restart_at:
                await poller.aclose()
                poller = start()
                state = restart(state)
            shapes = BY_NAME[name]
            clock[0] = now
            queue.append({"type": "FeatureCollection", "features": [s.feature for s in shapes]})
            real = await poller.poll_once()
            poll = step(state, shapes, now)
            assert sign(real) == sign(poll.changes)
            state = poll.state
            assert view(state) == view(
                State(
                    poller.items,
                    poller.missing,
                    poller.ended,
                    frozenset(poller.returning),
                    poller.waiting,
                )
            )
            # Across restarts too, since the outbox and the trigger's memory are saved:
            # each item's deliveries are whole runs of started, any updates, then
            # ended, and the trigger has started exactly the items being tracked.
            for d in poller.sender.pending:
                planned.setdefault(d.id, d)
            started: set[str] = set()
            for d in planned.values():
                key = d.item.id
                if d.transition == "started":
                    assert key not in started, (i, d.transition, key)
                    started.add(key)
                else:
                    assert key in started, (i, d.transition, key)
                    if d.transition == "ended":
                        started.remove(key)
            assert started == set(poller.items)
            assert set(poller.sent.get("every-alert", {})) == set(poller.items)
    finally:
        await poller.aclose()
