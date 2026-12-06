"""Turning two snapshots of a source into the transitions triggers act on."""

from __future__ import annotations

from collections.abc import Mapping, Set
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from stormhook.config import Transition
from stormhook.sources.nws_alerts import AlertItem

EndReason = Literal["expired", "gone"]

# After this many good responses in a row without an item, it ends as gone even if
# some of them held an alert that could not be read. One malformed alert that stays
# in the feed must not keep every other alert in force for ever; at 30 seconds a
# poll this is about five minutes.
GIVE_UP_MISSES = 10

# How long an ended item is remembered at least. Its message's expiry alone is not
# enough: an event with no end time usually ends after that has passed.
REMEMBER_ENDED = timedelta(days=1)


@dataclass(frozen=True)
class Ended:
    """An item that has ended, and until when a sighting of it is suspect."""

    item: AlertItem
    until: datetime


@dataclass(frozen=True)
class Change:
    """One item starting, changing or ending between two snapshots."""

    transition: Transition
    item: AlertItem
    end_reason: EndReason | None = None


@dataclass(frozen=True)
class Diff:
    """What changed, and what to remember until the next good response."""

    changes: list[Change]
    tracked: dict[str, AlertItem]
    missing: dict[str, int] = field(default_factory=dict)
    ended: dict[str, Ended] = field(default_factory=dict)
    returning: set[str] = field(default_factory=set)


def _remember(item: AlertItem, now: datetime) -> Ended:
    return Ended(item, max(item.expires_at, now + REMEMBER_ENDED))


def _newer(a: AlertItem, b: AlertItem) -> bool:
    return (a.issued_at, a.message_id) > (b.issued_at, b.message_id)


def diff(
    previous: Mapping[str, AlertItem],
    current: Mapping[str, AlertItem],
    *,
    now: datetime,
    missing: Mapping[str, int] | None = None,
    complete: bool = True,
    ended: Mapping[str, Ended] | None = None,
    returning: Set[str] = frozenset(),
    over: Mapping[str, AlertItem] | None = None,
    listed: Set[str] = frozenset(),
) -> Diff:
    """Compare two snapshots taken from good responses, never from a failed fetch.

    An item present only now has started; one present in both under a newer message
    has been updated. One that has dropped out has ended once its own end time has
    passed ("expired"), or once it has been missing from two good responses in a
    row ("gone").

    Several rules guard against a response that is briefly behind, such as an older
    cached copy:

    - the second missing response, before "gone", so a live warning is not ended and
      started again a poll later;
    - an older message than the one tracked is ignored, not reported as an update
      that rolls the alert back;
    - ``ended`` remembers what has ended for a day, or until its message expires if
      that is later (:data:`REMEMBER_ENDED`). The same or an older message listed
      again once is held back; listed in two good responses in a row, it has really
      come back and starts again. ``returning`` names the items held back on the
      previous response.

    A message sent before the last version of its item does not outrank that
    version's end time once it has passed, however long the feed lists it: it does
    not start an ended item again, and a tracked one ends, as "expired", on the first
    ``complete`` response that lists only such a message. "Sent before" is by sent
    time alone; segments of one product share theirs, and one segment ending says
    nothing about another.

    ``missing`` counts, for each item the previous response lacked, how many good
    responses in a row have lacked it. The item reported on ``ended`` is the last
    version seen.

    ``complete`` is false when the response held alerts that could not be read. One
    of them may be the missing item's latest update, which may have extended it, so
    on such a response nothing ends as "gone", and no event ends as "expired" on the
    end time of the copy tracked, until :data:`GIVE_UP_MISSES` responses in a row
    have lacked it; it stays tracked, and the miss is counted. A product keyed by
    its own message has no later message, and expires regardless.

    ``listed`` names tracked items the response still lists, but only inside
    another alert's message. They are in force, so they count as present: they do
    not end, not even by the end time on the tracked copy, which that message may
    have extended, and their count of misses starts again. Only a newer message of
    their own in ``over`` ends them.

    ``over`` holds messages the response listed whose own end time had already
    passed. A tracked item with a newer one there has expired, and ends with it.
    """
    changes = []
    tracked: dict[str, AlertItem] = {}
    misses = missing or {}
    still_missing: dict[str, int] = {}
    held = set()
    recent = {k: v for k, v in (ended or {}).items() if v.until > now}
    for key, item in current.items():
        before = previous.get(key)
        if before is None:
            gone = recent.get(key)
            if gone is not None:
                last = gone.item
                if last.issued_at > item.issued_at and last.is_over(now):
                    # Its later message put the end in the past. Held back for as
                    # long as it is remembered, not only for one response.
                    held.add(key)
                    continue
                if not _newer(item, last) and key not in returning:
                    held.add(key)
                    continue
            recent.pop(key, None)
            changes.append(Change("started", item))
            tracked[key] = item
        elif _newer(item, before):
            changes.append(Change("updated", item))
            tracked[key] = item
        elif complete and before.issued_at > item.issued_at and before.is_over(now):
            # Only an older message is still listed, and the tracked one's end has
            # passed. Not on a response with an unread alert, which may extend it.
            changes.append(Change("ended", before, "expired"))
            recent[key] = _remember(before, now)
        else:
            tracked[key] = before
    for key, item in previous.items():
        if key in current:
            continue
        latest = (over or {}).get(key)
        if latest is not None and _newer(latest, item):
            # Its own newer message says it is over, which outranks another alert
            # still listing it.
            changes.append(Change("ended", latest, "expired"))
            recent[key] = _remember(latest, now)
        elif key in listed:
            # Another alert's message lists it as in force, which outranks the end
            # time on the copy tracked here: that message may have extended it.
            tracked[key] = item
        else:
            count = misses.get(key, 0) + 1
            # An unread alert may be this event's latest message.
            sure = complete or count >= GIVE_UP_MISSES
            over_now = item.is_over(now)
            if over_now and (sure or item.vtec_action is None):
                changes.append(Change("ended", item, "expired"))
                recent[key] = _remember(item, now)
            elif not over_now and count >= 2 and sure:
                changes.append(Change("ended", item, "gone"))
                recent[key] = _remember(item, now)
            else:
                tracked[key] = item
                still_missing[key] = count
    return Diff(changes, tracked, still_missing, recent, held)
