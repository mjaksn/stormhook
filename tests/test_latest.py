"""The status page's Latest line: one sentence or two for each source."""

from datetime import UTC, date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from stormhook.forecast_poller import ForecastRead
from stormhook.md_poller import MdRead
from stormhook.poller import AlertsRead
from stormhook.sources.nws_alerts import AlertItem, Tags
from stormhook.sources.nws_forecast import ForecastItem
from stormhook.sources.spc_md import DiscussionItem
from stormhook.sources.spc_outlook import Category, OutlookItem, Probability
from stormhook.spc_poller import OutlookRead
from stormhook.ui.latest import latest_line

# Invented: a Wednesday, and a zone of a made-up name.
NOW = datetime(2026, 5, 6, 18, 0, tzinfo=UTC)
CDT = timezone(timedelta(hours=-5), "CDT")


def line(source: object, zone: Any = CDT, unit: Any = "F") -> str:
    return latest_line(source, zone=zone, unit=unit, now=NOW)


def alert(
    name: str, ends: datetime | None, expires: datetime | None = None, event: str | None = None
) -> AlertItem:
    return AlertItem(
        id=name,
        event=event or name,
        significance="warning",
        headline=None,
        severity=None,
        urgency=None,
        certainty=None,
        issued_at=NOW,
        expires_at=expires or NOW + timedelta(hours=9),
        ends_at=ends,
        office=None,
        area=None,
        description=None,
        instruction=None,
        tags=Tags(),
        vtec_action=None,
        message_id=name,
        url=None,
    )


def forecast_item(
    metric: Any, celsius: float, day: int, updated: datetime | None = NOW
) -> ForecastItem:
    start = datetime(2026, 5, day, 12, tzinfo=UTC)
    return ForecastItem(
        id=f"{metric}{day}",
        metric=metric,
        celsius=celsius,
        valid_from=start,
        valid_to=start + timedelta(hours=12),
        local_date=date(2026, 5, day),
        forecast_updated_at=updated,
    )


def outlook_item(
    day: Any,
    product: Any = "categorical",
    label: Any = None,
    percent: int | None = None,
    group: Any = None,
    issued: datetime = NOW,
    start: datetime = NOW,
) -> OutlookItem:
    return OutlookItem(
        id=f"{product}{day}{start:%d%H}",
        product=product,
        local_date=date(2026, 5, 6),
        valid_from=start,
        valid_to=start + timedelta(days=1),
        outlook_day=day,
        issued_at=issued,
        category=Category.of(label) if label else None,
        probability=None
        if percent is None
        else Probability(percent=percent, conditional_intensity=group),
        url="https://example.com/outlook",
    )


def discussion(number: int, probability: int | None, hours: int = 2) -> DiscussionItem:
    return DiscussionItem(
        id=f"md{number}",
        number=number,
        concerning=None,
        valid_from=NOW,
        valid_to=NOW + timedelta(hours=hours),
        watch_probability_percent=probability,
        url="https://example.com/md",
    )


def source(name: str, items: list[Any], last_read: object) -> SimpleNamespace:
    return SimpleNamespace(source=name, items={i.id: i for i in items}, last_read=last_read)


def test_the_alerts_line_names_what_is_in_force() -> None:
    items = [
        alert("Flood Watch", None, expires=NOW + timedelta(hours=8)),
        alert("Tornado Warning", NOW + timedelta(hours=1)),
    ]
    assert line(source("nws.alerts", items, AlertsRead(listed=2))) == (
        "The feed listed 2 alerts for the point. "
        "In force: Tornado Warning until Wed 14:00 CDT, Flood Watch until Wed 21:00 CDT."
    )


def test_the_forecast_line_gives_the_next_low_and_high() -> None:
    items = [
        forecast_item("min_temperature", -2.0, 5),
        forecast_item("min_temperature", -1.0, 7),
        forecast_item("min_temperature", 3.0, 8),
        forecast_item("max_temperature", 10.0, 7),
    ]
    held = source("nws.forecast", items, ForecastRead(new=True))
    assert line(held) == (
        "The last read brought a new forecast. "
        "Updated Wed 13:00 CDT. Next: low 30°F Thu, high 50°F Thu."
    )
    held.last_read = ForecastRead(new=False)
    assert line(held, unit="C") == (
        "The last read found no newer forecast. "
        "Updated Wed 13:00 CDT. Next: low -1°C Thu, high 10°C Thu."
    )


def test_the_outlook_line_gives_each_day_here_and_at_most() -> None:
    items = [
        outlook_item(1, label="SLGT"),
        outlook_item(2),
        outlook_item(1, "tornado", percent=2),
        outlook_item(1, "wind", percent=5, group="CIG1"),
        outlook_item(1, "hail", percent=0),
    ]
    read = OutlookRead(
        files=9,
        changed=3,
        highest={1: "ENH", 2: None, 3: None},
    )
    assert line(source("spc.outlook", items, read)) == (
        "3 of 9 files changed at the last read. "
        "Day 1, issued Wed 13:00 CDT: Slight Risk here, Enhanced Risk at most. "
        "Day 1 here: tornado 2%, wind 5% (CIG1), hail 0%. "
        "Day 2, issued Wed 13:00 CDT: no risk here, no risk at most."
    )


def test_an_old_day_1_still_tracked_beside_the_new_one_is_not_worded() -> None:
    # Between the new Day 1 issue and 12Z the old period is still tracked.
    old = NOW - timedelta(days=1)
    items = [
        outlook_item(1, label="SLGT", start=old, issued=old),
        outlook_item(1, "tornado", percent=5, start=old, issued=old),
        outlook_item(1, "wind", percent=15, start=old, issued=old),
        outlook_item(1),
        outlook_item(1, "tornado", percent=2),
        outlook_item(1, "wind", percent=5),
    ]
    read = OutlookRead(files=9, changed=1, highest={1: None})
    assert line(source("spc.outlook", items, read)) == (
        "1 of 9 files changed at the last read. "
        "Day 1, issued Wed 13:00 CDT: no risk here, no risk at most. "
        "Day 1 here: tornado 2%, wind 5%."
    )


def test_the_md_line_names_what_covers_the_point() -> None:
    items = [discussion(1234, 40), discussion(1235, None, hours=3)]
    assert line(source("spc.md", items, MdRead(listed=6, recent=4, read=4))) == (
        "The list held 6; 4 recent, 4 read. "
        "MD 1234 covers the point until Wed 15:00 CDT, watch probability 40%. "
        "MD 1235 covers the point until Wed 16:00 CDT."
    )


def test_calm_lines_still_say_what_was_read() -> None:
    assert line(source("nws.alerts", [], AlertsRead(listed=0))) == (
        "The feed listed no alerts for the point."
    )
    assert line(source("nws.forecast", [], ForecastRead(new=False))) == (
        "The last read found no newer forecast. No lows or highs held."
    )
    empty = OutlookRead(files=3, changed=0, highest={})
    assert line(source("spc.outlook", [], empty)) == "0 of 3 files changed at the last read."
    assert line(source("spc.md", [], MdRead(listed=5, recent=0, read=0))) == (
        "The list held 5; 0 recent, 0 read. None cover the point."
    )


def test_a_line_before_the_first_read_says_what_was_kept() -> None:
    kept = [alert("Tornado Warning", NOW + timedelta(hours=1))]
    assert line(source("nws.alerts", kept, None)) == (
        "No read since the start. Kept: In force: Tornado Warning until Wed 14:00 CDT."
    )
    assert line(source("nws.alerts", [], None)) == "No read since the start. Nothing kept."
    for name in ("nws.forecast", "spc.outlook", "spc.md"):
        assert line(source(name, [], None)) == "No read since the start. Nothing kept."
    held = source("nws.forecast", [forecast_item("min_temperature", -1.0, 7)], None)
    assert line(held) == (
        "No read since the start. Kept: Updated Wed 13:00 CDT. Next: low 30°F Thu."
    )
    days = source("spc.outlook", [outlook_item(1, label="MRGL")], None)
    assert line(days) == (
        "No read since the start. Kept: Day 1, issued Wed 13:00 CDT: Marginal Risk here."
    )


def test_times_fall_back_to_utc() -> None:
    kept = [alert("Tornado Warning", NOW + timedelta(hours=1))]
    assert line(source("nws.alerts", kept, AlertsRead(listed=1)), zone=None) == (
        "The feed listed 1 alert for the point. In force: Tornado Warning until Wed 19:00 UTC."
    )


def test_only_three_are_named() -> None:
    items = [alert(f"Alert {n}", NOW + timedelta(hours=n)) for n in range(1, 6)]
    assert line(source("nws.alerts", items, AlertsRead(listed=5))) == (
        "The feed listed 5 alerts for the point. In force: Alert 1 until Wed 14:00 CDT, "
        "Alert 2 until Wed 15:00 CDT, Alert 3 until Wed 16:00 CDT, and 2 more."
    )


def test_an_unknown_source_has_no_line() -> None:
    assert line(SimpleNamespace(source="other", items={}, last_read=None)) == ""
