"""Turning two snapshots of a source into the transitions triggers act on."""

from __future__ import annotations

from collections.abc import Mapping, Set
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from stormhook.config import Transition
from stormhook.sources.nws_alerts import AlertItem, newer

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
    waiting: dict[str, AlertItem] = field(default_factory=dict)


def _remember(item: AlertItem, now: datetime) -> Ended:
    return Ended(item, max(item.expires_at, now + REMEMBER_ENDED))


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
    waiting: Mapping[str, AlertItem] | None = None,
) -> Diff:
    """Compare two snapshots taken from good responses, never from a failed fetch.

    An item present only now has started; one present in both under a newer message
    (:func:`stormhook.sources.nws_alerts.newer`, which also prefers, of two segments
    sent together, the one that ends later) has been updated. One that has dropped
    out has ended once its own end time has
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
      come back and starts again, as the version it ended with if that is newer.
      ``returning`` names the items held back on the previous response.

    A message sent before the last version of its item does not outrank that
    version's end time once it has passed, however long the feed lists it. It does
    not start an ended item again: the memory of the ended item is renewed for as
    long as such a message is listed. And a tracked item ends, as "expired", when a
    response lists only such a message. "Sent before" is by sent time alone;
    segments of one product share theirs, and one segment ending says nothing about
    another.

    ``missing`` counts, for each tracked item, how many good responses in a row have
    lacked it, or have listed only a message sent before the tracked one whose end
    has passed. The item reported on ``ended`` is the last version seen.

    ``complete`` is false when the response held alerts that could not be read. One
    of them may be an item's latest update, which may have extended it, so on such a
    response nothing ends as "gone", and no event ends as "expired", whether on the
    end time of the copy tracked or on a later message of its own that is over,
    until :data:`GIVE_UP_MISSES` responses in a row have been counted against it;
    it stays tracked, and the miss is counted. A product keyed by its own message has
    no later message, and expires regardless.

    ``waiting`` holds, for each tracked item, the later message of its own that is
    over on which its end is waiting. It counts as listed again in every response
    until the item ends, or until a live message of its own sent at the same time or
    later is listed, which updates it. So a response that is behind cannot roll the
    item forward to an older message, nor another alert listing it keep it in force:
    such an older message counts as a miss. The copy tracked stays as it was.

    ``listed`` names tracked items the response lists inside another alert's message,
    with an end still to come, whether or not it also lists an older message of their
    own. They are in force, so they count as present: they do not end, not even by
    the end time on the tracked copy, which that message may have extended, and their
    count of misses starts again. Only a newer message of their own that is over, in
    ``over`` or ``waiting``, ends them.

    ``over`` holds messages the response listed whose own end time had already
    passed. A tracked item with one there that was sent later has expired, and ends
    with it. For an event not tracked, one there is remembered as if the event had
    ended with it, and renewed for as long as it or an older message of the event is
    listed, so an older message the feed goes on listing does not start the event.
    """
    changes = []
    tracked: dict[str, AlertItem] = {}
    misses = missing or {}
    still_missing: dict[str, int] = {}
    held = set()
    recent = {k: v for k, v in (ended or {}).items() if v.until > now}
    still_waiting: dict[str, AlertItem] = {}
    overs = dict(over or {})
    current = dict(current)
    for key, pending in (waiting or {}).items():
        if key not in previous:
            continue
        listed_over = overs.get(key)
        if listed_over is None or pending.issued_at > listed_over.issued_at:
            overs[key] = pending
        # As parse treats it when it is listed: a live message of the event sent before
        # it is outranked, and leaves the response.
        live = current.get(key)
        if live is not None and live.issued_at < overs[key].issued_at:
            del current[key]

    def sure(count: int) -> bool:
        # An unread alert may be the item's latest message, which may have extended
        # it; but one that stays in the feed must not hold an ending back for ever.
        return complete or count >= GIVE_UP_MISSES

    for key, item in current.items():
        before = previous.get(key)
        if before is None:
            gone = recent.get(key)
            if gone is not None:
                last = gone.item
                if last.issued_at > item.issued_at and last.is_over(now):
                    # Its later message put the end in the past. Held back for as
                    # long as this one is listed, so the memory is renewed; by
                    # halves, so the state is not rewritten on every response.
                    if gone.until - now <= REMEMBER_ENDED / 2:
                        recent[key] = Ended(last, now + REMEMBER_ENDED)
                    held.add(key)
                    continue
                if not newer(item, last) and key not in returning:
                    held.add(key)
                    continue
                if newer(last, item):
                    # Back on an older message, while the version it ended with is
                    # still in force: that version is still the latest word on it.
                    item = last
            recent.pop(key, None)
            changes.append(Change("started", item))
            tracked[key] = item
        elif newer(item, before):
            changes.append(Change("updated", item))
            tracked[key] = item
        elif before.issued_at > item.issued_at and before.is_over(now) and key not in listed:
            # Only an older message is still listed, and the tracked one's end has
            # passed. Not when another alert lists it as in force: that may be a later
            # word, and the older message says nothing against it.
            count = misses.get(key, 0) + 1
            if sure(count):
                changes.append(Change("ended", before, "expired"))
                recent[key] = _remember(before, now)
            else:
                tracked[key] = before
                still_missing[key] = count
        else:
            tracked[key] = before
    for key, item in previous.items():
        if key in current:
            continue
        count = misses.get(key, 0) + 1
        latest = overs.get(key)
        if latest is not None and latest.issued_at > item.issued_at:
            # Its own later message says it is over, which outranks another alert
            # still listing it.
            if sure(count):
                changes.append(Change("ended", latest, "expired"))
                recent[key] = _remember(latest, now)
            else:
                # Remembered while the end waits: it is the latest word, and a response
                # that is behind must not roll it forward to an older one.
                tracked[key] = item
                still_missing[key] = count
                still_waiting[key] = latest
        elif key in listed:
            # Another alert's message lists it as in force, with an end still to come,
            # which outranks the end time on the copy tracked here: that message may
            # have extended it.
            tracked[key] = item
        else:
            over_now = item.is_over(now)
            if over_now and (sure(count) or item.vtec_action is None):
                changes.append(Change("ended", item, "expired"))
                recent[key] = _remember(item, now)
            elif not over_now and count >= 2 and sure(count):
                changes.append(Change("ended", item, "gone"))
                recent[key] = _remember(item, now)
            else:
                tracked[key] = item
                still_missing[key] = count
    for key, latest in (over or {}).items():
        # An event not tracked whose own message says it is over: remembered, so an
        # older message is held back. Not a product keyed by its own message, which
        # has no other.
        if key in tracked or key in current or latest.vtec_action is None:
            continue
        gone = recent.get(key)
        if gone is None or latest.issued_at > gone.item.issued_at:
            recent[key] = _remember(latest, now)
        elif latest.issued_at <= gone.item.issued_at and gone.until - now <= REMEMBER_ENDED / 2:
            # It or an older message still listed: renewed, by halves, so the state is
            # not rewritten on every response.
            recent[key] = Ended(gone.item, now + REMEMBER_ENDED)
    return Diff(changes, tracked, still_missing, recent, held, still_waiting)
