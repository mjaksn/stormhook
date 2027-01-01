"""Sending what triggers report to their targets.

A transition a trigger reports becomes a :class:`Delivery`. Its source's poller saves it
in that source's state file before it is first sent, so a restart sends it again with
the same ``delivery.id`` rather than forgetting it: delivery is at least once, and the
id is the receiver's way to recognise a repeat. The sender keeps the deliveries for one
trigger, item and target in order and lets each go at its own pace, so one target that
does not answer holds up nothing else.

A delivery from a trigger that expects a callback carries a callback URL, and
:class:`stormhook.callbacks.Callbacks` waits for the call; a delivery to such a trigger's
target that fails raises the failure email.

A target URL is a secret, and a Home Assistant webhook id is the whole of its key. It
is looked up when a request is made and is never stored with a delivery, logged, or
quoted from an exception.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any, Literal

import httpx2
from pydantic import BaseModel, ConfigDict, Field

from stormhook import mail
from stormhook.clock import stamp
from stormhook.config import (
    NwsAlertsTrigger,
    NwsForecastTrigger,
    Settings,
    SpcCategoricalCondition,
    SpcCategoricalTrigger,
    SpcMdTrigger,
    SpcProbabilityCondition,
    SpcProbabilityTrigger,
    Transition,
    Trigger,
)
from stormhook.sources import nws_alerts, nws_forecast, spc_md, spc_outlook
from stormhook.sources.nws_alerts import AlertItem
from stormhook.sources.nws_forecast import ForecastItem, Unit
from stormhook.sources.spc_md import DiscussionItem
from stormhook.sources.spc_outlook import LEVELS, OutlookItem
from stormhook.tracking import Change, EndReason

if TYPE_CHECKING:
    from stormhook.callbacks import Callbacks
    from stormhook.history import History, Result

SCHEMA = "stormhook.delivery/1"
# Three attempts over about two minutes: at once, then after each of these waits.
BACKOFF_SECONDS = (30.0, 90.0)
ATTEMPTS = len(BACKOFF_SECONDS) + 1
TIMEOUT_SECONDS = 10.0
# The whole request, beyond any one read, so a receiver that answers a byte at a time
# cannot hold an item's later deliveries back for ever.
DEADLINE_SECONDS = 20.0
# Statuses worth asking again. Any other 4xx is a configuration error that a retry
# will not fix: a 404 or 405 from Home Assistant is a wrong URL or method.
RETRY_STATUSES = frozenset({408, 429})

log = logging.getLogger("stormhook.delivery")

# httpx2 logs every request's URL at INFO, and a target's URL is its key.
for _name in ("httpx2", "httpcore2"):
    logging.getLogger(_name).setLevel(logging.WARNING)

# What a delivery is about: an item from one source, which its ``source`` names.
Item = Annotated[
    AlertItem | ForecastItem | OutlookItem | DiscussionItem, Field(discriminator="source")
]
# One poll's change, from whichever source.
AnyChange = Change | nws_forecast.Change | spc_outlook.Change | spc_md.Change
# Why an item ended for a trigger: the item's own end; a change to the trigger
# (pointed elsewhere, disabled, removed or no longer watching the event); or, for a
# forecast, an outlook or a corrected discussion, a later issue no longer past the
# trigger's threshold.
DeliveryEndReason = EndReason | Literal["trigger_changed", "forecast_changed"]
# Requests that failed before any of the request could reach the receiver. Any other
# failure, a timeout after the request was written say, may hide one that arrived.
_UNSENT = (
    httpx2.ConnectError,
    httpx2.ConnectTimeout,
    httpx2.PoolTimeout,
    httpx2.ProxyError,
    httpx2.UnsupportedProtocol,
    httpx2.LocalProtocolError,
)


class Opened(BaseModel):
    """One item a trigger has started, and where."""

    target: str
    # Whether the trigger reported both ``started`` and ``ended`` when it started the
    # item: its target heard the start and waits for the end. Only then does it get
    # the trigger's own early end, which to a receiver that hears only ends would be
    # an all-clear for a live warning.
    expects_end: bool
    # For a forecast, the unit the trigger reported in when it started the item, so
    # its end is in the same unit even if the trigger is removed. Left out of the
    # state file for an alert, whose memory is saved as it was before forecasts.
    unit: Unit | None = Field(default=None, exclude_if=lambda value: value is None)
    # For an outlook, the day whose conditions the period is held to: the day of the
    # condition it started under, or the day it has become, once it met none of those
    # but met one for that day. A trigger left with no condition for the day ends it.
    # Left out for other sources, likewise.
    day: str | None = Field(default=None, exclude_if=lambda value: value is None)
    # The days it was held to before that one, as it went on under another. A period a
    # trigger left and took up again has none: it is another start. Left out if empty.
    days_before: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)


class Started(BaseModel):
    """What one trigger has started, kept so it can be ended even after it is removed."""

    name: str
    report: list[Transition]
    # By item id.
    items: dict[str, Opened] = Field(default_factory=dict)


Sent = dict[str, Started]


def _utcnow() -> datetime:
    return datetime.now(UTC)


def new_id() -> str:
    """Return a fresh delivery id: random, so it says nothing about the alert."""
    return "dlv_" + secrets.token_urlsafe(15)


class Delivery(BaseModel):
    """One transition for one trigger, kept until its target has answered or refused.

    ``target`` is the target's id. ``attempts`` counts the requests made so far,
    across restarts as far as the state file was saved. ``in_flight`` is saved before
    each request and cleared only while every request so far is known not to have
    arrived, so a delivery that has it may have reached its receiver.
    """

    model_config = ConfigDict(frozen=True)

    id: str
    trigger: str
    target: str
    transition: Transition
    item: Item
    end_reason: DeliveryEndReason | None = None
    # As it was when planned, for a trigger removed before the delivery is made.
    trigger_name: str = ""
    # For an outlook, the day of the condition the period started under, so a start
    # saved before the trigger lost its last condition for that day is not sent. The
    # sender goes by the day the period is held under now, where it has gone on under
    # another. Left out for other sources, and absent from deliveries saved before it
    # was kept.
    day: str | None = Field(default=None, exclude_if=lambda value: value is None)
    attempts: int = Field(default=0, ge=0)
    in_flight: bool = False

    @property
    def lane(self) -> tuple[str, str, str]:
        """What this delivery keeps its order within: its trigger, item and target."""
        return self.trigger, self.item.id, self.target

    @property
    def unannounced(self) -> bool:
        """Whether this is a ``started`` known not to have reached its receiver."""
        return self.transition == "started" and not self.in_flight


def dropped_why(lane: Iterable[Delivery]) -> str:
    """Say why one lane's deliveries were dropped, for the log and the history.

    A start is dropped with its ``ended`` either because the item itself ended or
    because the trigger stopped reporting it to that target while it was in force.
    """
    if any(d.end_reason == "trigger_changed" for d in lane):
        return "the trigger stopped reporting it there"
    return "it ended"


def body(
    delivery: Delivery,
    trigger_name: str,
    sent_at: datetime,
    callback: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """Return the JSON payload for one attempt at ``delivery``.

    Every time is UTC with a ``Z``; the item gives its own fields, its times converted
    the same way. The configured location is not in it. ``callback`` is the callback's
    URL and deadline, for a trigger that expects one.
    """
    item = delivery.item.payload()
    if delivery.transition == "ended":
        item["end_reason"] = delivery.end_reason
    return {
        "schema": SCHEMA,
        "delivery": {
            "id": delivery.id,
            "attempt": delivery.attempts,
            "sent_at": stamp(sent_at),
            "test": False,
            "callback": callback,
        },
        "trigger": {"id": delivery.trigger, "name": trigger_name},
        "transition": delivery.transition,
        "item": item,
    }


def _unit(trigger: Trigger, default: Unit) -> Unit:
    """Return the unit a forecast trigger reports in: its own, or the default."""
    return getattr(trigger, "unit", None) or default


# How many local days ahead each outlook trigger's ``day`` looks.
DAYS_AHEAD = {"today": 0, "tomorrow": 1, "day_after_tomorrow": 2}
# Each ``day`` as a sentence names it.
_DAY_WORDS = {
    "today": "today",
    "tomorrow": "tomorrow",
    "day_after_tomorrow": "the day after tomorrow",
}

OutlookTrigger = SpcCategoricalTrigger | SpcProbabilityTrigger
OutlookCondition = (
    SpcCategoricalTrigger
    | SpcCategoricalCondition
    | SpcProbabilityTrigger
    | SpcProbabilityCondition
)


def _on(trigger: OutlookTrigger, item: OutlookItem) -> list[OutlookCondition]:
    """Return the trigger's conditions on ``item``'s product, whatever their day."""
    if isinstance(trigger, SpcCategoricalTrigger):
        return list(trigger.conditions) if item.product == "categorical" else []
    return [c for c in trigger.conditions if c.product == item.product]


def _reaches(item: OutlookItem, condition: OutlookCondition) -> bool:
    """Whether ``item``, of the condition's product, is at or past the condition's level."""
    if isinstance(condition, SpcCategoricalTrigger | SpcCategoricalCondition):
        return item.level >= LEVELS[condition.at_least][0]
    return item.percent >= condition.at_least_percent and (
        item.intensified or not condition.require_conditional_intensity
    )


def watches_day(trigger: Trigger | None, item: Item, day: str | None) -> bool:
    """Whether an outlook trigger has a condition on ``item``'s product for ``day``."""
    return (
        isinstance(trigger, OutlookTrigger)
        and isinstance(item, OutlookItem)
        and any(c.day == day for c in _on(trigger, item))
    )


def _outlook_day(
    trigger: Trigger,
    item: Item,
    today: date | None,
    *,
    opened: bool = False,
    day: str | None = None,
) -> str | None:
    """Return the ``day`` of the condition an outlook trigger watches ``item`` under.

    None if it watches it under none, or is not an outlook trigger and item. To start,
    it is a condition whose day, counted from ``today``, is the item's. For an item the
    trigger has started (``opened``) under ``day``, it is one of that day's conditions,
    whichever day the period is by now. If the trigger has none left for that day, any
    condition on the product says whether it could go on elsewhere: see ``plan``. With
    no ``today`` the day is not checked.
    """
    if not isinstance(trigger, OutlookTrigger) or not isinstance(item, OutlookItem):
        return None
    conditions = _on(trigger, item)
    if opened or today is None:
        conditions = [c for c in conditions if c.day == day] or conditions
    else:
        conditions = [
            c for c in conditions if item.local_date == today + timedelta(days=DAYS_AHEAD[c.day])
        ]
    return next((c.day for c in conditions if _reaches(item, c)), None)


def _matches(
    trigger: Trigger,
    item: Item,
    now: datetime | None,
    default_unit: Unit,
    today: date | None = None,
    *,
    opened: bool = False,
    day: str | None = None,
) -> bool:
    """Whether ``trigger`` watches ``item`` now. A trigger on another source never does.

    A forecast or outlook trigger can have several conditions, its own and those under
    ``or``. It watches an item that meets any one of them, each judged alone.

    A forecast condition is met by a low or high of its metric whose value, in the
    trigger's unit and as a whole degree, is past its threshold (strictly: ``below = 32``
    is 31 or lower), and whose range overlaps the next ``within_hours`` from ``now``.

    An outlook condition is met by the period of its ``day``, counted from ``today``,
    the local date at the point, while the category at the point is at least
    ``at_least``. The day is checked only to start: an item the trigger has already
    started (``opened``) is judged by the conditions of ``day``, the day it started
    under, so tomorrow's Enhanced risk does not end at midnight when it becomes
    today's, and is not kept by a lower level asked of another day. With no ``today``
    the day is not checked. A probability condition is the same, for its hazard's
    percent at the point reaching ``at_least_percent`` and, with
    ``require_conditional_intensity``, the point lying in a conditional intensity group.

    A discussion trigger watches a discussion covering the point, stating a watch
    probability of at least ``min_watch_probability_percent`` if that is set.
    """
    if isinstance(trigger, SpcMdTrigger) and isinstance(item, DiscussionItem):
        least = trigger.min_watch_probability_percent
        return least is None or (
            item.watch_probability_percent is not None and item.watch_probability_percent >= least
        )
    if isinstance(trigger, OutlookTrigger) and isinstance(item, OutlookItem):
        return _outlook_day(trigger, item, today, opened=opened, day=day) is not None
    if isinstance(trigger, NwsAlertsTrigger) and isinstance(item, AlertItem):
        return item.event.casefold() in {e.casefold() for e in trigger.events}
    if isinstance(trigger, NwsForecastTrigger) and isinstance(item, ForecastItem):
        if now is None or item.valid_to <= now:
            return False
        value = item.value(_unit(trigger, default_unit))
        return any(
            condition.metric == item.metric
            and (
                value < condition.below
                if condition.below is not None
                else condition.above is not None and value > condition.above
            )
            and item.valid_from < now + timedelta(hours=condition.within_hours)
            for condition in trigger.conditions
        )
    return False


# The smallest step a datetime takes.
_INSTANT = timedelta(microseconds=1)


def _moment(item: Item, now: datetime | None) -> datetime | None:
    """Return the time to judge ``item`` at: ``now``, or its last moment once it is over.

    A forecast's range passing is the item ending, which a poll reports as ``expired``.
    It is not the trigger ceasing to watch it, so a range that has passed is judged as
    it last stood.
    """
    if now is not None and isinstance(item, ForecastItem) and item.valid_to <= now:
        return item.valid_to - _INSTANT
    return now


def in_unit(item: Item, unit: Unit | None) -> Item:
    """Return the copy of ``item`` a delivery carries, a forecast in the given unit."""
    if isinstance(item, ForecastItem) and unit is not None:
        return item.model_copy(update={"unit": unit})
    return item


def plan(
    changes: Iterable[AnyChange],
    tracked: Mapping[str, Item],
    sent: Sent,
    triggers: Iterable[Trigger],
    *,
    source: str = nws_alerts.SOURCE,
    now: datetime | None = None,
    temperature_unit: Unit = "F",
    today: date | None = None,
) -> tuple[list[Delivery], Sent]:
    """Turn one poll's changes into deliveries, and update each trigger's memory.

    ``changes``, ``tracked`` and ``sent`` are one source's, which ``source`` names;
    only the triggers that read it take part, and a trigger that now reads another
    source counts as gone from this one.

    A trigger starts for an item when the item first matches it while it delivers,
    and that includes an item already in force when the trigger is added, enabled or
    pointed at another target: it catches up with ``started`` rather than staying
    silent until the next alert. It ends for an item, at the target it started it
    at, when the item ends, and with ``trigger_changed`` when the trigger stops
    reporting the item while it is in force: pointed at another target, disabled,
    removed, no longer watching the event, or the alert updated into an event it does
    not watch. That early end goes only to a target that heard the start and was set
    to hear the end when it did. So no ``ended`` goes out with no ``started`` before
    it, and no target is left with a ``started`` that never ends. Only the transitions
    a trigger reports are delivered; its memory follows the others too.

    A forecast trigger also depends on ``now``, the time the poll was judged by, since
    an item enters its window as time passes, and on ``temperature_unit``, the default
    for a trigger that names none. Its ``updated`` goes only when the whole-degree value
    in its unit has changed, and a later forecast that takes an item it started back
    past its threshold ends it with ``forecast_changed``, as an item's own end does.
    An outlook trigger depends on ``today``, the local date at the point, and ends
    with ``forecast_changed`` too when a later issue lowers the category below its
    threshold, as a discussion trigger does when a correction lowers the watch
    probability below its minimum.

    A forecast or outlook trigger with several conditions starts for an item that
    meets any one of them, each item on its own. An outlook period remembers the day
    of the condition it started under, and that day's conditions keep it: a lower
    level asked of another day does not. Once it meets none of them, a condition for
    the day the period is by now keeps it, and that becomes the day it is held to. A
    trigger left with no condition for the day ends the period, and starts it again
    only under a day it has now.
    """
    changes = list(changes)
    ended = {c.item.id: c for c in changes if c.transition == "ended"}
    configured = {t.id: t for t in triggers if t.source == source}
    active = [t for t in configured.values() if t.enabled]
    memory: Sent = {}
    out: list[Delivery] = []

    def add(
        trigger: str,
        name: str,
        reports: bool,
        target: str,
        transition: Transition,
        item: Item,
        reason: DeliveryEndReason | None = None,
        unit: Unit | None = None,
        day: str | None = None,
    ) -> None:
        if reports:
            out.append(
                Delivery(
                    id=new_id(),
                    trigger=trigger,
                    target=target,
                    transition=transition,
                    item=in_unit(item, unit),
                    end_reason=reason,
                    trigger_name=name,
                    day=day,
                )
            )

    def matches(trigger: Trigger, item: Item, opened: Opened | None = None) -> bool:
        # To start, or for an item the trigger has started, by the day it is held under.
        return _matches(
            trigger,
            item,
            now,
            temperature_unit,
            today,
            opened=opened is not None,
            day=None if opened is None else opened.day,
        )

    def day_of(trigger: Trigger, item: Item) -> str | None:
        # The day of the condition an outlook period starts under.
        return _outlook_day(trigger, item, today)

    def matched(
        trigger: Trigger, prior: ForecastItem | OutlookItem | DiscussionItem, opened: Opened
    ) -> bool:
        # Whether the trigger as it is now watched the version a newer forecast
        # replaced, which it had started. One whose range has passed is judged at its
        # last moment, as a later forecast can extend a range that the poll comes
        # after: it still tells a changed forecast from an edited trigger.
        return _matches(
            trigger,
            prior,
            _moment(prior, now),
            temperature_unit,
            today,
            opened=True,
            day=opened.day,
        )

    # A trigger that no longer delivers ends what it started, so its targets can
    # stand down. What it reports is as configured, or as remembered if it is gone.
    for key, memo in sent.items():
        if any(t.id == key for t in active):
            continue
        gone = configured.get(key)
        name = memo.name if gone is None else gone.name
        report = memo.report if gone is None else gone.report
        for item_id, was in memo.items.items():
            if item_id in ended:
                change = ended[item_id]
                add(
                    key,
                    name,
                    "ended" in report,
                    was.target,
                    "ended",
                    change.item,
                    change.end_reason,
                    was.unit,
                )
            elif item_id in tracked:
                add(
                    key,
                    name,
                    was.expects_end,
                    was.target,
                    "ended",
                    tracked[item_id],
                    "trigger_changed",
                    was.unit,
                )

    def say(
        trigger: Trigger,
        transition: Transition,
        item: Item,
        target: str,
        reason: DeliveryEndReason | None = None,
        unit: Unit | None = None,
        day: str | None = None,
    ) -> None:
        add(
            trigger.id,
            trigger.name,
            transition in trigger.report,
            target,
            transition,
            item,
            reason,
            unit,
            day,
        )

    def start(trigger: Trigger, item: Item, mine: dict[str, Opened], day: str | None) -> None:
        # ``day`` is that of the condition an outlook period starts under.
        unit = _unit(trigger, temperature_unit) if isinstance(item, ForecastItem) else None
        mine[item.id] = Opened(
            target=trigger.target,
            expects_end={"started", "ended"} <= set(trigger.report),
            unit=unit,
            day=day,
        )
        say(trigger, "started", item, trigger.target, unit=unit, day=day)

    def stop(trigger: Trigger, item: Item, opened: Opened) -> None:
        # The trigger's own end, while the item is still in force.
        add(
            trigger.id,
            trigger.name,
            opened.expects_end,
            opened.target,
            "ended",
            item,
            "trigger_changed",
            opened.unit,
        )

    def new_day(trigger: Trigger, item: Item, opened: Opened) -> bool:
        # Whether an outlook trigger no longer has a condition, on the period's product,
        # for the day it started the period under.
        return isinstance(item, OutlookItem) and not watches_day(trigger, item, opened.day)

    def moved(trigger: Trigger, item: Item, opened: Opened) -> bool:
        # Pointed at another target, for a forecast now reporting in another unit, or
        # for an outlook no longer watching that day: the trigger stops where it was.
        if opened.target != trigger.target or new_day(trigger, item, opened):
            return True
        return isinstance(item, ForecastItem) and opened.unit != _unit(trigger, temperature_unit)

    def carried(
        trigger: Trigger, item: Item, opened: Opened, mine: dict[str, Opened], *, changed: bool
    ) -> bool:
        # A period that no longer meets the conditions of the day it started under, but
        # meets one for the day it is by now: the trigger watches it still, from here on
        # under that day. Ending it would be a false all-clear, since the next poll
        # would start it again. ``changed`` says the item itself is news, for an update.
        day = day_of(trigger, item)
        if day is None:
            return False
        if opened.target != trigger.target:
            # Pointed elsewhere as well: it ends where it was and starts anew there, in
            # this poll, as any period does whose trigger is pointed at another target.
            stop(trigger, item, opened)
            start(trigger, item, mine, day)
            return True
        before = [*opened.days_before, *([opened.day] if opened.day is not None else [])]
        mine[item.id] = opened.model_copy(update={"day": day, "days_before": before})
        if changed:
            say(trigger, "updated", item, opened.target, day=day)
        return True

    def restart(trigger: Trigger, item: Item, opened: Opened, mine: dict[str, Opened]) -> None:
        # It starts again where it is pointed now, if it still watches the item there:
        # a period of the day an outlook trigger has left must meet a day it has now.
        stop(trigger, item, opened)
        del mine[item.id]
        if new_day(trigger, item, opened):
            if matches(trigger, item):
                start(trigger, item, mine, day_of(trigger, item))
        elif matches(trigger, item, opened):
            start(trigger, item, mine, opened.day)

    touched = {c.item.id for c in changes}
    for trigger in active:
        before = sent.get(trigger.id)
        mine = dict(before.items) if before else {}
        for change in changes:
            item = change.item
            opened = mine.get(item.id)
            if change.transition == "ended":
                if opened is not None:
                    del mine[item.id]
                    say(trigger, "ended", item, opened.target, change.end_reason, opened.unit)
            elif opened is None:
                if matches(trigger, item):
                    start(trigger, item, mine, day_of(trigger, item))
            elif not matches(trigger, item, opened):
                if carried(trigger, item, opened, mine, changed=True):
                    continue
                del mine[item.id]
                prior = getattr(change, "before", None)
                if (
                    isinstance(item, ForecastItem | OutlookItem | DiscussionItem)
                    and isinstance(prior, ForecastItem | OutlookItem | DiscussionItem)
                    and not moved(trigger, item, opened)
                    and matched(trigger, prior, opened)
                ):
                    # A later forecast is back past the threshold, or moved the range
                    # out of the window, or a corrected discussion's watch probability
                    # fell below it, while the trigger is as it was: the item's own
                    # end for this trigger, which hears it as it hears any end.
                    say(trigger, "ended", item, opened.target, "forecast_changed", opened.unit)
                else:
                    # No longer watched: its events or conditions were edited, or the
                    # alert was updated into another event. Either way its target hears
                    # it stand down.
                    stop(trigger, item, opened)
            elif not moved(trigger, item, opened):
                if not _same_value(change, opened.unit):
                    say(trigger, "updated", item, opened.target, unit=opened.unit, day=opened.day)
            else:
                restart(trigger, item, opened, mine)
        # Items in force with no change this poll: one this trigger has not started
        # (a new, re-enabled or retargeted trigger, or one whose events or conditions
        # now include it), or one it started that it no longer watches or sends
        # elsewhere.
        for item in tracked.values():
            if item.id in touched:
                continue
            opened = mine.get(item.id)
            if opened is None:
                if matches(trigger, item):
                    start(trigger, item, mine, day_of(trigger, item))
            elif not matches(trigger, item, opened):
                if not carried(trigger, item, opened, mine, changed=False):
                    del mine[item.id]
                    stop(trigger, item, opened)
            elif moved(trigger, item, opened):
                restart(trigger, item, opened, mine)
        # Anything it remembers that is no longer tracked has ended without an
        # ``ended`` it could send, as when the state was emptied.
        for key in [k for k in mine if k not in tracked]:
            del mine[key]
        if mine:
            memory[trigger.id] = Started(name=trigger.name, report=list(trigger.report), items=mine)
    return out, memory


def _same_value(change: AnyChange, unit: Unit | None) -> bool:
    """Whether a forecast's update leaves the whole-degree value in ``unit`` as it was."""
    before = getattr(change, "before", None)
    if not isinstance(before, ForecastItem) or not isinstance(change.item, ForecastItem):
        return False
    shown = unit or "F"
    return before.value(shown) == change.item.value(shown)


class Sender:
    """Sends deliveries to their targets, in order within a trigger, item and target."""

    def __init__(
        self,
        settings: Settings,
        *,
        save: Callable[[], Awaitable[None]],
        client: httpx2.AsyncClient | None = None,
        clock: Callable[[], datetime] = _utcnow,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        deadline: float = DEADLINE_SECONDS,
        callbacks: Callbacks | None = None,
        history: History | None = None,
    ) -> None:
        """Set up with nothing pending. ``save`` writes the pending list to disk.

        ``clock`` stamps each try's ``sent_at``, and with it a callback's deadline; the
        poller gives the service's, the time it trusts. ``callbacks`` hands out callback
        URLs and is told how each try went, for the triggers that expect a callback.
        ``history`` is told how each delivery ended, for the settings UI.
        """
        self._settings = settings
        self._callbacks = callbacks
        self._history = history
        self._save = save
        # Its own client, never the one that carries the contact address to the NWS.
        self._client = client or httpx2.AsyncClient(timeout=TIMEOUT_SECONDS)
        self._clock = clock
        self._sleep = sleep
        self._deadline = deadline
        # Released to be sent, oldest first. Added deliveries wait in _staged until
        # wake() releases them, which the poller does only after saving them, so no
        # stray wake can send one before it is on disk. Lanes in _held stay staged
        # through a wake: see settle.
        self._pending: list[Delivery] = []
        self._staged: list[Delivery] = []
        self._held: set[tuple[str, str, str]] = set()
        # The items in force as of the last good poll, by id, or None before the
        # first: see settle.
        self._tracked: dict[str, Item] | None = None
        # The day each outlook period that went on under another is held under now, by
        # trigger, item and each day before: see settle.
        self._days: dict[tuple[str, str, str], str] = {}
        self._busy: set[tuple[str, str, str]] = set()
        self._lanes: set[asyncio.Task[None]] = set()
        self._wake = asyncio.Event()
        self.failed = 0

    @property
    def pending(self) -> list[Delivery]:
        """The deliveries not yet answered or refused, oldest first."""
        return self._pending + self._staged

    @property
    def idle(self) -> bool:
        """Whether nothing is due to be sent and no request or save is under way.

        Deliveries held by :meth:`settle` do not count: they wait on the feed.
        """
        return (
            not self._pending and not self._busy and all(d.lane in self._held for d in self._staged)
        )

    def add(self, deliveries: Iterable[Delivery]) -> None:
        """Queue deliveries. They go out only after the next :meth:`wake`."""
        self._staged.extend(deliveries)

    def settle(
        self,
        tracked: Mapping[str, Item],
        listed: Iterable[str],
        days: Mapping[tuple[str, str, str], str] | None = None,
    ) -> list[Delivery]:
        """Decide what is queued for an item the feed has not just shown in force.

        Called at each good poll, before :meth:`wake`. ``tracked`` holds the items in
        force, as they stand now, and ``listed`` the ids of those this response itself
        shows in force. A queued ``started`` known not to have reached its receiver,
        saved before a restart or planned by a trigger catching up, is for an alert
        that may already be over: cancelled while stormhook was down, say, and so still
        tracked until two responses have left it out. So its lane is held while the
        item is neither listed nor over. Once its ``ended`` is queued too, or the item
        is no longer tracked, it is dropped with everything queued after it in the
        lane, rather than sent late, followed at once by its end: an alarm for weather
        that is over. Return what was dropped.

        ``days`` is for the outlook periods that have gone on under the condition for the
        day they have become. By trigger id, item id and a day one was held to before, it
        says which day's conditions it is held to now. A delivery queued under the day
        before is judged by that one.
        """
        self._tracked = now = dict(tracked)
        self._days = dict(days or {})
        listed = set(listed)
        lanes: dict[tuple[str, str, str], list[Delivery]] = {}
        for d in self._staged:
            lanes.setdefault(d.lane, []).append(d)
        drop: set[str] = set()
        self._held = set()
        for lane, queue in lanes.items():
            group: list[str] = []
            for d in queue:
                if group:
                    group.append(d.id)
                    if d.transition == "ended":
                        drop.update(group)
                        group = []
                elif d.unannounced:
                    group = [d.id]
            if group and lane[1] not in now:
                drop.update(group)
            elif group and lane[1] not in listed:
                self._held.add(lane)
        dropped = [d for d in self._staged if d.id in drop]
        self._staged = [d for d in self._staged if d.id not in drop]
        self._forget(d.id for d in dropped)
        why = {
            lane: dropped_why(d for d in dropped if d.lane == lane)
            for lane in {d.lane for d in dropped}
        }
        for d in dropped:
            self._record(d, f"Not sent: {why[d.lane]} before its start could be sent", "skipped")
        return dropped

    def wake(self) -> None:
        """Release whatever is queued and not held, and start sending it."""
        self._pending.extend(d for d in self._staged if d.lane not in self._held)
        self._staged = [d for d in self._staged if d.lane in self._held]
        self._wake.set()

    async def run(self) -> None:
        """Send until cancelled, starting a lane for each trigger, item and target queued."""
        try:
            while True:
                await self._wake.wait()
                self._wake.clear()
                for delivery in self._pending:
                    lane = delivery.lane
                    if lane not in self._busy:
                        self._busy.add(lane)
                        task = asyncio.create_task(self._lane(lane))
                        self._lanes.add(task)
                        task.add_done_callback(self._lanes.discard)
        finally:
            for task in list(self._lanes):
                task.cancel()
            await asyncio.gather(*self._lanes, return_exceptions=True)

    async def aclose(self) -> None:
        """Release the HTTP client."""
        await self._client.aclose()

    async def _lane(self, lane: tuple[str, str, str]) -> None:
        try:
            while True:
                head = next((d for d in self._pending if d.lane == lane), None)
                if head is None:
                    return
                try:
                    await self._deliver(head)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    # A bug must not leave the lane stuck behind one delivery. The
                    # type only: the text could quote the URL.
                    log.error("Delivery %s failed (%s); not retried", head.id, type(e).__name__)
                    self.failed += 1
                    self._record(
                        head, f"Failed: an error in stormhook ({type(e).__name__})", "failed"
                    )
                    trigger = self._trigger(head)
                    if self._expects(trigger, head):
                        await self._gave_up(
                            head, trigger, f"an error in stormhook ({type(e).__name__})"
                        )
                    await self._done(head)
        finally:
            self._busy.discard(lane)

    def _trigger(self, delivery: Delivery) -> Trigger | None:
        return next((t for t in self._settings.config.triggers if t.id == delivery.trigger), None)

    def _expects(self, trigger: Trigger | None, delivery: Delivery) -> bool:
        """Whether ``delivery`` carries a callback, by ``trigger`` as it is now.

        Only while the trigger is enabled and still reports to the delivery's target:
        the ``ended`` a trigger sends when it is disabled or pointed elsewhere goes to a
        receiver it no longer uses, whose automation may be off too.
        """
        return (
            self._callbacks is not None
            and trigger is not None
            and trigger.source == delivery.item.source
            and trigger.expect_callback
            and trigger.enabled
            and trigger.target == delivery.target
        )

    def _about(self, delivery: Delivery, trigger: Trigger | None) -> mail.About:
        name = getattr(trigger, "name", None) or delivery.trigger_name or delivery.trigger
        item = delivery.item
        targets = {t.id: t.name for t in self._settings.config.targets}
        return mail.About(
            delivery.trigger,
            name,
            delivery.transition,
            # An outlook's description holds its risk, which no email reports.
            item.name() if isinstance(item, OutlookItem) else item.describe(),
            targets.get(delivery.target, delivery.target),
        )

    async def _gave_up(self, delivery: Delivery, trigger: Trigger | None, outcome: str) -> None:
        if self._callbacks is not None:
            await self._callbacks.gave_up(delivery.id, self._about(delivery, trigger), outcome)

    def _record(self, delivery: Delivery, outcome: str, result: Result) -> None:
        if self._history is not None:
            self._history.delivery(delivery, outcome, result)

    def _forget(self, ids: Iterable[str]) -> None:
        if self._callbacks is not None:
            self._callbacks.dropped(ids)

    async def _confirmed(self, delivery: Delivery) -> bool:
        """Stop a delivery whose automation called back while it was being tried."""
        if self._callbacks is None or not self._callbacks.confirmed(delivery.id):
            return False
        log.info(
            "Delivery %s: trigger %s's automation called back, so it is not sent again",
            delivery.id,
            delivery.trigger,
        )
        self._record(delivery, "Not sent again: its automation had called back", "skipped")
        # The confirmation stays until the outbox is saved without the delivery.
        await self._done(delivery)
        return True

    async def _deliver(self, delivery: Delivery) -> None:
        trigger = self._trigger(delivery)
        # Whether any try so far, in this run or before a restart, may have arrived.
        # A later try that was refused does not undo that.
        reached = delivery.in_flight
        if await self._stale(delivery, trigger, reached) or await self._confirmed(delivery):
            return
        expects = self._expects(trigger, delivery)
        if not expects:
            # Saved expecting one before the trigger was changed: nothing to wait for.
            self._forget([delivery.id])
        name = getattr(trigger, "name", "")
        name = name or delivery.trigger_name or delivery.trigger
        url = self._settings.target_url(delivery.target)
        current = getattr(trigger, "target", None) == delivery.target
        if url is None and delivery.transition == "ended" and not current:
            # An end for a target the trigger has left, which has since been removed
            # itself: there is nobody to tell.
            log.info(
                "Dropped delivery %s: target %s has no URL to tell that trigger %s is done with %s",
                delivery.id,
                delivery.target,
                delivery.trigger,
                delivery.item.id,
            )
            self._forget([delivery.id])
            self._record(delivery, "Not sent: its target has been removed", "skipped")
            await self._done(delivery)
            return
        if url is None:
            log.warning(
                "Delivery %s for trigger %s failed: target %s has no URL",
                delivery.id,
                delivery.trigger,
                delivery.target,
            )
            self.failed += 1
            self._record(delivery, "Failed: the target has no URL", "failed")
            if expects:
                await self._gave_up(delivery, trigger, "the target has no URL")
            await self._done(delivery)
            return
        # The limit is checked after each try, so a delivery a restart interrupted
        # gets one more however many were counted before it.
        waits = iter(BACKOFF_SECONDS)
        while True:
            # On disk before the request, so a restart knows it may have arrived.
            delivery = self._replace(delivery, attempts=delivery.attempts + 1, in_flight=True)
            await self._save()
            # One time for this try: the payload's and the callback's deadline agree.
            sent_at = self._clock()
            callback = None
            if expects and self._callbacks is not None:
                # Its record is on disk before the request too, so a restart still
                # takes the callback for it.
                await self._callbacks.sending(
                    delivery.id,
                    self._about(delivery, trigger),
                    sent_at,
                    source=delivery.item.source,
                )
                callback = self._callbacks.payload(delivery.id, sent_at)
            # Again just before the request: a poll may have planned the alert's end,
            # or seen it change, and the automation may have called back, during the
            # saves.
            if await self._stale(delivery, trigger, reached) or await self._confirmed(delivery):
                return
            outcome, retry, unsent = await self._attempt(url, delivery, name, sent_at, callback)
            reached = reached or not unsent
            if outcome is None:
                if expects and self._callbacks is not None:
                    # Before the delivery leaves the outbox: a restart between the two
                    # then sends it again, rather than forgetting to wait.
                    await self._callbacks.answered(delivery.id)
                log.info(
                    "Delivered %s: trigger %s reported %s to target %s, %s",
                    delivery.id,
                    delivery.trigger,
                    delivery.transition,
                    delivery.target,
                    delivery.item.id,
                )
                self._record(
                    delivery,
                    "Sent; waiting for the automation to call back"
                    if expects
                    else "Sent, and the receiver answered",
                    "sent",
                )
                await self._done(delivery)
                return
            if not retry or delivery.attempts >= ATTEMPTS:
                log.warning(
                    "Delivery %s for trigger %s to target %s failed (%s)%s",
                    delivery.id,
                    delivery.trigger,
                    delivery.target,
                    outcome,
                    f" after {delivery.attempts} attempts" if retry else "; not retried",
                )
                self.failed += 1
                self._record(
                    delivery,
                    f"Failed: {outcome}"
                    + (f" after {delivery.attempts} attempts" if retry else "; not retried"),
                    "failed",
                )
                if expects:
                    await self._gave_up(delivery, trigger, outcome)
                await self._done(delivery)
                return
            if not reached:
                delivery = self._replace(delivery, in_flight=False)
                await self._save()
            await self._sleep(next(waits, BACKOFF_SECONDS[-1]))
            # The alert may have ended or changed during the wait, and the automation
            # may have called back.
            if await self._stale(delivery, trigger, reached) or await self._confirmed(delivery):
                return

    async def _stale(self, delivery: Delivery, trigger: Trigger | None, reached: bool) -> bool:
        """Drop ``delivery`` if it is overtaken or obsolete, and say so.

        Overtaken first: a start dropped alone as obsolete would leave its end to go
        to a target that never heard the start.
        """
        return await self._overtaken(delivery, reached) or await self._obsolete(delivery, trigger)

    async def _obsolete(self, delivery: Delivery, trigger: Trigger | None) -> bool:
        """Drop a start or update the trigger no longer reports there, and say so.

        Saved before a restart, perhaps under another configuration, or waiting to be
        tried again while the alert changed: what the trigger and the alert are now
        decides. So a trigger disabled, removed, no longer reporting the transition,
        pointed elsewhere, left with no condition for an outlook's day or not watching
        the alert's event now starts and updates nothing; the payload is still the one
        planned. An ``ended`` always goes, so the target it started at can stand down.

        Time passing is not such a change where the trigger reports ``ended``. A
        forecast start tried again after its range has passed still goes, since the
        next poll sends its ``ended``, which would otherwise reach a target that never
        heard the start. Where the trigger reports no ``ended``, nothing would follow
        it, and a start for a range that is over is dropped, as for an alert.

        Nor does one go that the trigger has started again since, with no ``ended``
        queued between the two: a trigger that reports none and was moved to the day the
        period has become, say. The later start is the one to send. Each has an id of
        its own, so with both the automation would run twice.
        """
        # The alert as tracked now, or as planned once it is no longer tracked.
        item = (self._tracked or {}).get(delivery.item.id, delivery.item)
        day = delivery.day
        # What is queued behind it. It is the first of its lane, or it would not be sent.
        behind = [
            d.transition
            for d in self._pending + self._staged
            if d.lane == delivery.lane and d.id != delivery.id
        ]
        turns = [t for t in behind if t != "updated"]
        again = bool(turns) and turns[0] == "started"
        if day is not None:
            # A period kept on under the day it has become is judged by that day. One the
            # trigger left and took up again is another start's, and this delivery is of
            # the day it was planned under.
            day = self._days.get((delivery.trigger, item.id, day), day)
        now: datetime | None = self._clock()
        if trigger is not None and "ended" in trigger.report:
            now = _moment(item, now)
        why = (
            None
            if delivery.transition == "ended"
            else "is no longer configured"
            if trigger is None
            else "now reads another source"
            if trigger.source != delivery.item.source
            else "is disabled"
            if not trigger.enabled
            else f"no longer reports {delivery.transition}"
            if delivery.transition not in trigger.report
            else f"now sends to target {trigger.target}"
            if trigger.target != delivery.target
            else "has started it again since"
            if again
            else f"no longer watches the {getattr(item, 'product', '')} outlook for "
            f"{_DAY_WORDS.get(day, day)}"
            if day is not None and not watches_day(trigger, item, day)
            else f"does not watch {getattr(item, 'event', None) or item.describe()}"
            if not _matches(
                trigger,
                item,
                now,
                self._settings.config.units.temperature,
                opened=True,
                day=day,
            )
            else None
        )
        if why is None:
            return False
        log.warning("Dropped delivery %s: trigger %s %s", delivery.id, delivery.trigger, why)
        self._record(delivery, f"Not sent: the trigger {why}", "skipped")
        self._forget([delivery.id])
        await self._done(delivery)
        return True

    async def _attempt(
        self,
        url: str,
        delivery: Delivery,
        trigger_name: str,
        sent_at: datetime,
        callback: dict[str, str | None] | None,
    ) -> tuple[str | None, bool, bool]:
        """Make one request.

        Return what went wrong, if anything, whether to retry, and whether the
        request is known not to have reached the receiver.
        """
        try:
            async with asyncio.timeout(self._deadline):
                response = await self._client.post(
                    url, json=body(delivery, trigger_name, sent_at, callback)
                )
        except TimeoutError:
            return "no answer in time", True, False
        except httpx2.TransportError as e:
            # Refused, timed out, reset: the request itself failed.
            return type(e).__name__, True, isinstance(e, _UNSENT)
        except httpx2.HTTPError as e:
            # A URL httpx2 will not use, say. Asking again changes nothing.
            return type(e).__name__, False, True
        status = response.status_code
        if 200 <= status < 300:
            return None, False, False
        # An error status is no proof the receiver missed it: a proxy in front of it
        # can answer 502 or 504 after passing the request on.
        return f"HTTP {status}", status >= 500 or status in RETRY_STATUSES, False

    async def _overtaken(self, delivery: Delivery, reached: bool) -> bool:
        """Drop a start known not to have arrived once its alert is over.

        Say its target was down when it was first tried, and the alert was cancelled
        during the wait. Sent now, the start would be an alarm for weather that is
        over. So it goes, with what is queued for it up to its end, as :meth:`settle`
        does for what has not been released. Over means its ``ended`` is queued,
        released or not, or, for a trigger that reports none, that the alert is no
        longer tracked. ``reached`` says whether any try may have arrived, which the
        saved mark cannot once it is set for the next.
        """
        if delivery.transition != "started" or reached:
            return False
        # Released ones first: whatever is still staged was queued after them.
        lane = [d for d in self._pending + self._staged if d.lane == delivery.lane]
        end = next((i for i, d in enumerate(lane) if d.transition == "ended"), None)
        if end is None:
            if self._tracked is None or delivery.item.id in self._tracked:
                return False
            end = len(lane) - 1
        dropped = {d.id for d in lane[: end + 1]}
        why = dropped_why(lane[: end + 1])
        for d in lane[: end + 1]:
            self._record(d, f"Not sent: {why} before its start could be sent", "skipped")
        self._pending = [d for d in self._pending if d.id not in dropped]
        self._staged = [d for d in self._staged if d.id not in dropped]
        self._forget(dropped)
        log.warning(
            "Dropped %d delivery(ies) for trigger %s, %s to target %s: %s before its"
            " start could be sent",
            len(dropped),
            delivery.trigger,
            delivery.item.id,
            delivery.target,
            why,
        )
        await self._save()
        return True

    def _replace(self, delivery: Delivery, **update: Any) -> Delivery:
        updated = delivery.model_copy(update=update)
        self._pending = [updated if d.id == delivery.id else d for d in self._pending]
        return updated

    async def _done(self, delivery: Delivery) -> None:
        self._pending = [d for d in self._pending if d.id != delivery.id]
        await self._save()
