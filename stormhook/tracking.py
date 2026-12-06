"""Turning two snapshots of a source into the transitions triggers act on."""

from __future__ import annotations

from collections.abc import Mapping, Set
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from stormhook.config import Transition
from stormhook.sources.nws_alerts import AlertItem

EndReason = Literal["expired", "gone"]


@dataclass(frozen=True)
class Change:
    """One item starting, changing or ending between two snapshots."""

    transition: Transition
    item: AlertItem
    end_reason: EndReason | None = None


@dataclass(frozen=True)
class Diff:
    """What changed, and what to track until the next good response."""

    changes: list[Change]
    tracked: dict[str, AlertItem]
    missing: set[str] = field(default_factory=set)


def diff(
    previous: Mapping[str, AlertItem],
    current: Mapping[str, AlertItem],
    *,
    now: datetime,
    missing: Set[str] = frozenset(),
    complete: bool = True,
) -> Diff:
    """Compare two snapshots taken from good responses, never from a failed fetch.

    An item present only now has started; one present in both under a new message
    has been updated. One that has dropped out has ended once its own end time has
    passed ("expired"), or once it has been missing from two good responses in a
    row ("gone"). The second response guards against one that is briefly behind,
    such as an older cached copy, which would otherwise end a live warning and
    start it again a poll later. ``missing`` names the items the previous response
    lacked; the item reported on ``ended`` is the last version seen.

    ``complete`` is false when the response held alerts that could not be read. One
    of them may be the missing item's latest update, so nothing ends as "gone" on
    such a response; it stays tracked, and still counts as missed once.
    """
    changes = []
    tracked = dict(current)
    still_missing = set()
    for key, item in current.items():
        before = previous.get(key)
        if before is None:
            changes.append(Change("started", item))
        elif before.message_id != item.message_id:
            changes.append(Change("updated", item))
    for key, item in previous.items():
        if key in current:
            continue
        if item.is_over(now):
            changes.append(Change("ended", item, "expired"))
        elif key in missing and complete:
            changes.append(Change("ended", item, "gone"))
        else:
            tracked[key] = item
            still_missing.add(key)
    return Diff(changes, tracked, still_missing)
