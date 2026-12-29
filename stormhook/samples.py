"""Made-up items for testing a target: each shaped exactly like a trigger's real payload.

A test from the settings UI sends one of these as a ``started`` with
``delivery.test`` set, so a receiver can check the flag and do something visible but
harmless. Every value is invented and says it is a test; none comes from a source.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, tzinfo

from stormhook.config import (
    NwsAlertsTrigger,
    NwsForecastTrigger,
    Settings,
    SpcCategoricalTrigger,
    SpcMdTrigger,
    SpcProbabilityTrigger,
    Trigger,
)
from stormhook.delivery import Delivery, Item, body, new_id
from stormhook.sources.nws_alerts import AlertItem, Significance, Tags
from stormhook.sources.nws_forecast import ForecastItem
from stormhook.sources.spc_md import DiscussionItem
from stormhook.sources.spc_outlook import Category, OutlookItem, Probability

TEST_NOTE = "This is a test from stormhook. No weather is happening."
_DAY_NUMBER = {"today": 1, "tomorrow": 2, "day_after_tomorrow": 3}
_SIGNIFICANCE: dict[str, Significance] = {
    "warning": "warning",
    "watch": "watch",
    "advisory": "advisory",
}


def item_for(
    trigger: Trigger, settings: Settings, now: datetime, zone: tzinfo | None = None
) -> Item:
    """Return a made-up item ``trigger`` would match, as of ``now`` (UTC).

    For a trigger with several conditions it is one its own condition would match, the
    one that is not under ``or``.

    Its dates are the point's, in ``zone``, as the real items' are. Until a poller has
    looked the zone up, UTC stands in, so a test near midnight there may name the day
    next to the one meant.
    """
    match trigger:
        case NwsAlertsTrigger():
            return _alert(trigger, now)
        case NwsForecastTrigger():
            return _forecast(trigger, settings, now, zone or UTC)
        case SpcCategoricalTrigger() | SpcProbabilityTrigger():
            return _outlook(trigger, now, _local_date(now, zone or UTC))
        case SpcMdTrigger():
            return _discussion(trigger, now)
    raise TypeError(f"no sample for {type(trigger).__name__}")


def sample_payload(
    trigger: Trigger,
    settings: Settings,
    now: datetime,
    callback: dict[str, str | None] | None = None,
    *,
    zone: tzinfo | None = None,
) -> dict[str, object]:
    """Return the payload a test of ``trigger`` sends: a ``started``, flagged as a test."""
    delivery = Delivery(
        id=new_id(),
        trigger=trigger.id,
        target=trigger.target,
        transition="started",
        item=item_for(trigger, settings, now, zone),
        trigger_name=trigger.name,
        attempts=1,
    )
    payload = body(delivery, trigger.name, now, callback)
    payload["delivery"]["test"] = True
    return payload


def _alert(trigger: NwsAlertsTrigger, now: datetime) -> AlertItem:
    event = trigger.events[0]
    last = event.rsplit(" ", 1)[-1].lower()
    return AlertItem(
        id="test-alert",
        event=event,
        significance=_SIGNIFICANCE.get(last, "statement"),
        headline=f"Test {event} from stormhook",
        severity="Unknown",
        urgency="Unknown",
        certainty="Unknown",
        issued_at=now,
        expires_at=now + timedelta(hours=1),
        ends_at=None,
        office="TEST",
        area="Test County",
        description=TEST_NOTE,
        instruction=None,
        tags=Tags(),
        vtec_action="NEW",
        message_id="test-message",
        url=None,
    )


def _local_date(now: datetime, zone: tzinfo) -> date:
    return now.astimezone(zone).date()


def _forecast(
    trigger: NwsForecastTrigger, settings: Settings, now: datetime, zone: tzinfo
) -> ForecastItem:
    unit = trigger.unit or settings.config.units.temperature
    # One degree past the threshold, in the trigger's own unit.
    if trigger.below is not None:
        value = trigger.below - 1
    else:
        assert trigger.above is not None  # the config allows exactly one
        value = trigger.above + 1
    celsius = (value - 32) * 5 / 9 if unit == "F" else value
    # Inside the trigger's window, however short it is.
    start = now + timedelta(hours=trigger.within_hours / 2)
    return ForecastItem(
        id=f"{trigger.metric}/test",
        metric=trigger.metric,
        celsius=celsius,
        valid_from=start,
        valid_to=start + timedelta(hours=6),
        # The local date of the range's middle, as for a real value.
        local_date=_local_date(start + timedelta(hours=3), zone),
        forecast_updated_at=now,
        unit=unit,
    )


def _outlook(
    trigger: SpcCategoricalTrigger | SpcProbabilityTrigger, now: datetime, today: date
) -> OutlookItem:
    number = _DAY_NUMBER[trigger.day]
    # Counted from the point's date, as a trigger on a day is; each outlook day still
    # runs from 12Z to 12Z.
    day = today + timedelta(days=number - 1)
    start = datetime.combine(day, time(12), tzinfo=UTC)
    common = {
        "id": f"{trigger.product}/test",
        "product": trigger.product,
        "local_date": day,
        "valid_from": start,
        "valid_to": start + timedelta(days=1),
        "outlook_day": number,
        "issued_at": now,
        "url": "https://www.spc.noaa.gov/products/outlook/",
    }
    if isinstance(trigger, SpcCategoricalTrigger):
        return OutlookItem(**common, category=Category.of(trigger.at_least))  # type: ignore[arg-type]
    probability = Probability(
        percent=trigger.at_least_percent,
        conditional_intensity="CIG1" if trigger.require_conditional_intensity else None,
    )
    return OutlookItem(**common, probability=probability)  # type: ignore[arg-type]


def _discussion(trigger: SpcMdTrigger, now: datetime) -> DiscussionItem:
    return DiscussionItem(
        id="test-discussion",
        number=0,
        concerning="A test from stormhook",
        valid_from=now,
        valid_to=now + timedelta(hours=2),
        watch_probability_percent=trigger.min_watch_probability_percent or 40,
        url="https://www.spc.noaa.gov/products/md/",
    )
