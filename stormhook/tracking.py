"""Turning two snapshots of a source into the transitions triggers act on."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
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


def diff(
    previous: Mapping[str, AlertItem], current: Mapping[str, AlertItem], *, now: datetime
) -> list[Change]:
    """Compare two snapshots taken from good responses, never from a failed fetch.

    An item present only now has started; one present in both under a new message has
    been updated; one present only before has ended, and the item reported is the
    last version seen. It ended by expiring if its end time has passed, and is simply
    gone otherwise, since the feed says no more than that.
    """
    changes = []
    for key, item in current.items():
        before = previous.get(key)
        if before is None:
            changes.append(Change("started", item))
        elif before.message_id != item.message_id:
            changes.append(Change("updated", item))
    for key, item in previous.items():
        if key not in current:
            reason: EndReason = "expired" if item.ends() <= now else "gone"
            changes.append(Change("ended", item, reason))
    return changes
