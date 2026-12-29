"""The NWS forecast source: reading lows and highs, tracking them and delivering them.

Every response is built here from invented values in the shape of a live one (seen on
2026-12-19), served through httpx2's MockTransport. No test touches the network.
"""

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx2
import pytest
from test_delivery import HOOK_ID, TARGET_URL, Sleeps, Target, client_for, drain
from test_mail import Recorder

from stormhook import config
from stormhook.__main__ import make_service
from stormhook.config import NwsForecastTrigger
from stormhook.delivery import Opened, Started, plan
from stormhook.forecast_poller import (
    LOOKUP_SECONDS,
    POINT_FILE,
    STATE_FILE,
    ForecastPoller,
    ForecastRead,
    has_unfinished,
)
from stormhook.service import Service
from stormhook.sources import nws_forecast
from stormhook.sources.nws_forecast import (
    Change,
    FetchError,
    ForecastItem,
    GridMoved,
    convert,
    diff,
    fetch_grid,
    fetch_point,
    parse,
)

# Invented, like every place here: a public spot, an office and grid cell that do not
# exist, and a contact at example.com.
LATITUDE, LONGITUDE = 35.2226, -97.4395
CONTACT = "someone@example.com"
GRID_URL = "https://api.weather.gov/gridpoints/ZZZ/12,34"
CHICAGO = ZoneInfo("America/Chicago")
# 5 PM CST on December 5.
NOW = datetime(2026, 12, 5, 23, 0, tzinfo=UTC)
LAST_MODIFIED = "Sat, 05 Dec 2026 18:26:56 GMT"


def fahrenheit(value: float) -> float:
    """Return the Celsius value the gridpoint stores for a whole Fahrenheit degree."""
    return (value - 32) * 5 / 9


def grid_body(
    lows: list[tuple[str, float]] | None = None,
    highs: list[tuple[str, float]] | None = None,
    *,
    updated: str = "2026-12-05T18:26:56+00:00",
) -> dict[str, Any]:
    """Return a gridpoint forecast, each value given as (validTime, Fahrenheit)."""
    if lows is None:
        lows = [("2026-12-06T01:00:00+00:00/PT14H", 29), ("2026-12-07T01:00:00+00:00/PT14H", 37)]
    if highs is None:
        highs = [("2026-12-05T13:00:00+00:00/PT13H", 52), ("2026-12-06T13:00:00+00:00/PT13H", 57)]

    def series(values: list[tuple[str, float]]) -> dict[str, Any]:
        return {
            "uom": "wmoUnit:degC",
            "values": [{"validTime": t, "value": fahrenheit(v)} for t, v in values],
        }

    return {
        "type": "Feature",
        "properties": {
            "updateTime": updated,
            "validTimes": "2026-12-05T12:00:00+00:00/P8DT1H",
            "minTemperature": series(lows),
            "maxTemperature": series(highs),
        },
    }


POINT_BODY = {
    "properties": {
        "forecastGridData": GRID_URL,
        "timeZone": "America/Chicago",
    }
}


class Api:
    """A stand-in api.weather.gov: /points, then the gridpoint's queued answers."""

    def __init__(self, *answers: Callable[[httpx2.Request], httpx2.Response]) -> None:
        """Answer the gridpoint with ``answers`` in turn, then 304."""
        self.answers = list(answers)
        self.requests: list[httpx2.Request] = []
        self.point_answer: Callable[[httpx2.Request], httpx2.Response] = lambda r: httpx2.Response(
            200, json=POINT_BODY
        )

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if request.url.path.startswith("/points/"):
            return self.point_answer(request)
        if self.answers:
            return self.answers.pop(0)(request)
        return httpx2.Response(304)

    @property
    def lookups(self) -> int:
        return sum(r.url.path.startswith("/points/") for r in self.requests)


def ok(body: dict[str, Any], last_modified: str = LAST_MODIFIED) -> Callable[..., httpx2.Response]:
    return lambda request: httpx2.Response(200, json=body, headers={"Last-Modified": last_modified})


CONFIG_TOML = """
[[targets]]
id = "ha-freeze"
name = "Home Assistant: freeze"

[[triggers]]
id = "freeze-24h"
name = "Freeze in the next 24 hours"
target = "ha-freeze"
report = ["started", "updated", "ended"]
source = "nws.forecast"
metric = "min_temperature"
below = 32
within_hours = 24
"""

SECRETS_TOML = f"""
[location]
latitude = {LATITUDE}
longitude = {LONGITUDE}

[contact]
email = "{CONTACT}"

[targets.ha-freeze]
url = "{TARGET_URL}"
"""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def target() -> Target:
    return Target()


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    (tmp_path / config.CONFIG_FILE).write_text(CONFIG_TOML, encoding="utf-8")
    (tmp_path / config.SECRETS_FILE).write_text(SECRETS_TOML, encoding="utf-8")
    return tmp_path


def settings_with(data_dir: Path, extra: str = "") -> config.Settings:
    text = CONFIG_TOML + extra
    (data_dir / config.CONFIG_FILE).write_text(text, encoding="utf-8")
    return config.load(data_dir)


def edited(data_dir: Path, old: str, new: str) -> config.Settings:
    text = CONFIG_TOML.replace(old, new)
    assert text != CONFIG_TOML
    (data_dir / config.CONFIG_FILE).write_text(text, encoding="utf-8")
    return config.load(data_dir)


def items(body: dict[str, Any] | None = None) -> dict[str, ForecastItem]:
    return parse(body or grid_body(), zone=CHICAGO)


def low(fahrenheit_value: float, day: str = "2026-12-06") -> ForecastItem:
    start = datetime.fromisoformat(f"{day}T01:00:00+00:00")
    return ForecastItem(
        id=f"min_temperature/{day}",
        metric="min_temperature",
        celsius=fahrenheit(fahrenheit_value),
        valid_from=start,
        valid_to=start + timedelta(hours=14),
        local_date=date.fromisoformat(day),
        forecast_updated_at=NOW,
    )


# Reading


@pytest.mark.parametrize(
    ("fahrenheit_value", "unit", "expected"),
    [(29, "F", 29), (32, "F", 32), (-5, "F", -5), (0, "C", -18), (33, "C", 1), (31, "C", -1)],
)
def test_a_value_comes_back_as_the_whole_degree_it_was(
    fahrenheit_value: float, unit: nws_forecast.Unit, expected: int
) -> None:
    assert convert(fahrenheit(fahrenheit_value), unit) == expected


def test_halves_round_up() -> None:
    assert convert(0.5, "C") == 1
    assert convert(-0.5, "C") == 0


def test_each_low_and_high_is_an_item_named_by_the_local_date_of_its_middle() -> None:
    found = items()
    assert sorted(found) == [
        "max_temperature/2026-12-05",
        "max_temperature/2026-12-06",
        "min_temperature/2026-12-06",
        "min_temperature/2026-12-07",
    ]
    night = found["min_temperature/2026-12-06"]
    # 7 PM on the 5th to 9 AM on the 6th, local: the morning it ends on.
    assert night.valid_from == datetime(2026, 12, 6, 1, tzinfo=UTC)
    assert night.valid_to == datetime(2026, 12, 6, 15, tzinfo=UTC)
    assert night.local_date == date(2026, 12, 6)
    assert night.value("F") == 29
    assert night.forecast_updated_at == datetime(2026, 12, 5, 18, 26, 56, tzinfo=UTC)


def test_two_values_on_one_local_date_are_the_more_extreme_one() -> None:
    body = grid_body(
        lows=[("2026-12-06T01:00:00+00:00/PT14H", 30), ("2026-12-06T10:00:00+00:00/PT2H", 25)],
        highs=[("2026-12-05T13:00:00+00:00/PT13H", 52), ("2026-12-06T00:00:00+00:00/PT2H", 60)],
    )
    found = items(body)
    assert found["min_temperature/2026-12-06"].value("F") == 25
    assert found["max_temperature/2026-12-05"].value("F") == 60


def test_a_value_that_cannot_be_read_is_left_out_and_named() -> None:
    body = grid_body()
    values = body["properties"]["minTemperature"]["values"]
    values.append({"validTime": "2026-12-08T01:00:00/PT14H", "value": 1.0})  # no zone
    values.append({"validTime": "2026-12-09T01:00:00+00:00/PT14H", "value": "cold"})
    values.append({"validTime": "2026-12-10T01:00:00+00:00/P1W", "value": 1.0})
    values.append({"validTime": "2026-12-11T01:00:00+00:00/PT14H", "value": None})
    del body["properties"]["maxTemperature"]
    skipped: list[str] = []
    found = parse(body, zone=CHICAGO, skipped=skipped)
    assert sorted(found) == ["min_temperature/2026-12-06", "min_temperature/2026-12-07"]
    # A null is a gap in the series, not an error.
    assert sorted(skipped) == ["max_temperature"] + ["min_temperature"] * 3


@pytest.mark.parametrize(
    ("value", "kept"), [(-100, False), (-91, False), (-80, True), (134, True), (141, False)]
)
def test_a_value_no_place_can_have_is_left_out_but_a_record_is_not(value: int, kept: bool) -> None:
    # The gridpoint has given -100 °F as a night's low beside a high of 62.
    night = ("2026-12-08T01:00:00+00:00/PT14H", value)
    day = ("2026-12-08T13:00:00+00:00/PT13H", value)
    skipped: list[str] = []
    found = parse(grid_body(lows=[night], highs=[day]), zone=CHICAGO, skipped=skipped)
    assert sorted(found) == (
        ["max_temperature/2026-12-08", "min_temperature/2026-12-08"] if kept else []
    )
    assert skipped == ([] if kept else ["min_temperature", "max_temperature"])


@pytest.mark.parametrize("real_first", [True, False])
def test_a_value_no_place_can_have_does_not_take_a_real_ones_place(real_first: bool) -> None:
    real, bad = ("2026-12-06T01:00:00+00:00/PT14H", 29), ("2026-12-06T10:00:00+00:00/PT2H", -100)
    found = items(grid_body(lows=[real, bad] if real_first else [bad, real]))
    assert found["min_temperature/2026-12-06"].value("F") == 29


def test_a_series_in_fahrenheit_is_read_as_well() -> None:
    body = grid_body()
    series = body["properties"]["minTemperature"]
    series["uom"] = "wmoUnit:degF"
    for entry in series["values"]:
        entry["value"] = convert(entry["value"], "F")
    assert items(body)["min_temperature/2026-12-06"].value("F") == 29


def test_the_payload_has_the_value_in_the_unit_and_no_url() -> None:
    item = low(29).model_copy(update={"unit": "C"})
    assert item.payload() == {
        "source": "nws.forecast",
        "id": "min_temperature/2026-12-06",
        "metric": "min_temperature",
        "value": -2,
        "unit": "C",
        "valid_from": "2026-12-06T01:00:00Z",
        "valid_to": "2026-12-06T15:00:00Z",
        "local_date": "2026-12-06",
        "forecast_updated_at": "2026-12-05T23:00:00Z",
    }
    # Fahrenheit unless a trigger says otherwise.
    assert low(29).payload()["value"] == 29


# Tracking


def test_a_new_item_starts_and_a_changed_value_updates() -> None:
    first = diff({}, items(), now=NOW)
    assert [(c.transition, c.item.id) for c in first.changes] == [
        ("started", "max_temperature/2026-12-05"),
        ("started", "max_temperature/2026-12-06"),
        ("started", "min_temperature/2026-12-06"),
        ("started", "min_temperature/2026-12-07"),
    ]
    warmer = grid_body(
        lows=[("2026-12-06T01:00:00+00:00/PT14H", 28), ("2026-12-07T01:00:00+00:00/PT14H", 37)],
        updated="2026-12-05T21:00:00+00:00",
    )
    second = diff(first.tracked, items(warmer), now=NOW)
    (change,) = second.changes
    assert (change.transition, change.item.id) == ("updated", "min_temperature/2026-12-06")
    assert change.before is not None and change.before.value("F") == 29
    # The rest take the newer forecast's time without a change.
    assert second.tracked["min_temperature/2026-12-07"].forecast_updated_at == datetime(
        2026, 12, 5, 21, tzinfo=UTC
    )


def test_an_item_left_out_early_is_kept_until_its_range_passes() -> None:
    first = diff({}, items(), now=NOW)
    later = grid_body(lows=[("2026-12-07T01:00:00+00:00/PT14H", 37)])
    second = diff(first.tracked, items(later), now=NOW)
    assert second.changes == []
    assert "min_temperature/2026-12-06" in second.tracked


def test_an_item_ends_as_expired_once_its_range_passes_even_on_a_304() -> None:
    first = diff({}, items(), now=NOW)
    morning = datetime(2026, 12, 6, 15, tzinfo=UTC)
    second = diff(first.tracked, None, now=morning)
    assert [(c.transition, c.item.id, c.end_reason) for c in second.changes] == [
        ("ended", "max_temperature/2026-12-05", "expired"),
        ("ended", "min_temperature/2026-12-06", "expired"),
    ]
    assert "min_temperature/2026-12-06" not in second.tracked


@pytest.mark.parametrize("unread", [None, {}])
def test_an_impossible_value_held_from_an_earlier_version_ends_and_may_start_again(
    unread: dict[str, ForecastItem] | None,
) -> None:
    bad = low(-100)
    result = diff({bad.id: bad}, unread, now=NOW)
    assert result.changes == [Change("ended", bad, "forecast_changed")]
    assert result.tracked == {}
    # The night is not over: its real low is news.
    real = low(29)
    after = diff(result.tracked, {real.id: real}, now=NOW, ended=result.ended)
    assert after.changes == [Change("started", real)]


def test_a_value_whose_range_has_passed_is_not_started() -> None:
    late = datetime(2026, 12, 6, 16, tzinfo=UTC)
    started = {c.item.id for c in diff({}, items(), now=late).changes}
    assert "min_temperature/2026-12-06" not in started


# Planning


def planned(
    settings: config.Settings,
    changes: list[Change],
    tracked: dict[str, ForecastItem],
    sent: dict[str, Started] | None = None,
    now: datetime = NOW,
) -> tuple[list[tuple[str, str, str, str | None, int]], dict[str, Started]]:
    deliveries, memory = plan(
        changes,
        tracked,
        sent or {},
        settings.config.triggers,
        source=nws_forecast.SOURCE,
        now=now,
        temperature_unit=settings.config.units.temperature,
    )
    return [
        (d.trigger, d.transition, d.item.id, d.end_reason, d.item.payload()["value"])
        for d in deliveries
    ], memory


def test_a_low_below_the_threshold_within_the_window_starts(data_dir: Path) -> None:
    tracked = diff({}, items(), now=NOW)
    out, memory = planned(config.load(data_dir), tracked.changes, tracked.tracked)
    assert out == [("freeze-24h", "started", "min_temperature/2026-12-06", None, 29)]
    assert memory["freeze-24h"].items == {
        "min_temperature/2026-12-06": Opened(target="ha-freeze", expects_end=True, unit="F")
    }


def test_the_threshold_is_strict(data_dir: Path) -> None:
    body = grid_body(lows=[("2026-12-06T01:00:00+00:00/PT14H", 32)])
    tracked = diff({}, items(body), now=NOW)
    out, _ = planned(config.load(data_dir), tracked.changes, tracked.tracked)
    assert out == []


def test_an_above_trigger_watches_highs(data_dir: Path) -> None:
    settings = settings_with(
        data_dir,
        """
[[triggers]]
id = "warm"
name = "Warm tomorrow"
target = "ha-freeze"
report = ["started"]
source = "nws.forecast"
metric = "max_temperature"
above = 55
within_hours = 48
""",
    )
    tracked = diff({}, items(), now=NOW)
    out, _ = planned(settings, tracked.changes, tracked.tracked)
    assert ("warm", "started", "max_temperature/2026-12-06", None, 57) in out
    assert not any(o[0] == "warm" and o[2] == "max_temperature/2026-12-05" for o in out)


def test_a_low_starts_once_the_window_reaches_it(data_dir: Path) -> None:
    settings = edited(data_dir, "within_hours = 24", "within_hours = 6")
    body = grid_body(lows=[("2026-12-07T01:00:00+00:00/PT14H", 20)])
    tracked = diff({}, items(body), now=NOW)
    out, memory = planned(settings, tracked.changes, tracked.tracked)
    assert out == []
    # A day later nothing changed in the forecast, but the window now covers the night.
    later = datetime(2026, 12, 6, 21, tzinfo=UTC)
    again = diff(tracked.tracked, None, now=later)
    out, _ = planned(settings, again.changes, again.tracked, memory, now=later)
    assert out == [("freeze-24h", "started", "min_temperature/2026-12-07", None, 20)]


def test_a_trigger_in_celsius_reports_and_compares_in_celsius(data_dir: Path) -> None:
    settings = edited(data_dir, "below = 32", 'below = 0\nunit = "C"')
    tracked = diff({}, items(), now=NOW)
    out, memory = planned(settings, tracked.changes, tracked.tracked)
    assert out == [("freeze-24h", "started", "min_temperature/2026-12-06", None, -2)]
    assert memory["freeze-24h"].items["min_temperature/2026-12-06"].unit == "C"


def test_the_default_unit_applies_to_a_trigger_that_names_none(data_dir: Path) -> None:
    text = '[units]\ntemperature = "C"\n' + CONFIG_TOML.replace("below = 32", "below = 0")
    (data_dir / config.CONFIG_FILE).write_text(text, encoding="utf-8")
    settings = config.load(data_dir)
    tracked = diff({}, items(), now=NOW)
    out, _ = planned(settings, tracked.changes, tracked.tracked)
    assert out == [("freeze-24h", "started", "min_temperature/2026-12-06", None, -2)]


def test_an_update_goes_only_when_the_reported_degree_changes(data_dir: Path) -> None:
    settings = config.load(data_dir)
    first = diff({}, items(), now=NOW)
    _, memory = planned(settings, first.changes, first.tracked)
    nudged = first.tracked["min_temperature/2026-12-06"].model_copy(
        update={"celsius": fahrenheit(29.2)}
    )
    same = diff(first.tracked, {**first.tracked, nudged.id: nudged}, now=NOW)
    assert [c.transition for c in same.changes] == ["updated"]
    out, memory = planned(settings, same.changes, same.tracked, memory)
    assert out == []
    colder = nudged.model_copy(update={"celsius": fahrenheit(25)})
    moved = diff(same.tracked, {**same.tracked, colder.id: colder}, now=NOW)
    out, _ = planned(settings, moved.changes, moved.tracked, memory)
    assert out == [("freeze-24h", "updated", "min_temperature/2026-12-06", None, 25)]


def test_a_forecast_back_above_the_threshold_ends_with_forecast_changed(data_dir: Path) -> None:
    settings = config.load(data_dir)
    first = diff({}, items(), now=NOW)
    _, memory = planned(settings, first.changes, first.tracked)
    warmer = first.tracked["min_temperature/2026-12-06"].model_copy(
        update={"celsius": fahrenheit(34)}
    )
    second = diff(first.tracked, {**first.tracked, warmer.id: warmer}, now=NOW)
    out, memory = planned(settings, second.changes, second.tracked, memory)
    assert out == [("freeze-24h", "ended", "min_temperature/2026-12-06", "forecast_changed", 34)]
    assert memory == {}
    # Colder again is a new start.
    third = diff(second.tracked, first.tracked, now=NOW)
    out, _ = planned(settings, third.changes, third.tracked, memory)
    assert out == [("freeze-24h", "started", "min_temperature/2026-12-06", None, 29)]


def test_a_forecast_end_goes_to_a_trigger_that_reports_ends_only(data_dir: Path) -> None:
    settings = edited(data_dir, 'report = ["started", "updated", "ended"]', 'report = ["ended"]')
    first = diff({}, items(), now=NOW)
    _, memory = planned(settings, first.changes, first.tracked)
    warmer = first.tracked["min_temperature/2026-12-06"].model_copy(
        update={"celsius": fahrenheit(40)}
    )
    second = diff(first.tracked, {**first.tracked, warmer.id: warmer}, now=NOW)
    out, _ = planned(settings, second.changes, second.tracked, memory)
    assert [o[1:4] for o in out] == [("ended", "min_temperature/2026-12-06", "forecast_changed")]


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        ('report = ["ended"]', ["ended"]),
        ('report = ["started", "updated", "ended"]', ["ended"]),
    ],
)
def test_a_range_extended_past_its_old_end_and_warmer_ends_with_forecast_changed(
    data_dir: Path, report: str, expected: list[str]
) -> None:
    # Polled just after the held range ended, a newer forecast both extends the range
    # and warms the low: the forecast changed, not the trigger, so even a trigger that
    # reports only ends hears it.
    full = 'report = ["started", "updated", "ended"]'
    settings = config.load(data_dir) if report == full else edited(data_dir, full, report)
    first = diff({}, items(), now=NOW)
    _, memory = planned(settings, first.changes, first.tracked)
    low_id = "min_temperature/2026-12-06"
    after = datetime(2026, 12, 6, 15, 30, tzinfo=UTC)
    later = grid_body(lows=[("2026-12-06T01:00:00+00:00/PT16H", 40)])
    second = diff(first.tracked, items(later), now=after)
    assert [c.transition for c in second.changes if c.item.id == low_id] == ["updated"]
    out, memory = planned(settings, second.changes, second.tracked, memory, now=after)
    mine = [o for o in out if o[2] == low_id]
    assert [o[1] for o in mine] == expected
    assert [o[3] for o in mine] == ["forecast_changed"] * len(expected)
    assert "freeze-24h" not in memory or low_id not in memory["freeze-24h"].items


def test_an_edited_threshold_ends_with_trigger_changed(data_dir: Path) -> None:
    first = diff({}, items(), now=NOW)
    _, memory = planned(config.load(data_dir), first.changes, first.tracked)
    settings = edited(data_dir, "below = 32", "below = 20")
    again = diff(first.tracked, None, now=NOW)
    out, _ = planned(settings, again.changes, again.tracked, memory)
    assert out == [("freeze-24h", "ended", "min_temperature/2026-12-06", "trigger_changed", 29)]


def test_the_night_ending_ends_as_expired(data_dir: Path) -> None:
    settings = config.load(data_dir)
    first = diff({}, items(), now=NOW)
    _, memory = planned(settings, first.changes, first.tracked)
    morning = datetime(2026, 12, 6, 15, tzinfo=UTC)
    second = diff(first.tracked, None, now=morning)
    out, memory = planned(settings, second.changes, second.tracked, memory, now=morning)
    assert out == [("freeze-24h", "ended", "min_temperature/2026-12-06", "expired", 29)]
    assert memory == {}


def test_a_removed_trigger_ends_in_the_unit_it_started_in(data_dir: Path) -> None:
    settings = edited(data_dir, "below = 32", 'below = 0\nunit = "C"')
    first = diff({}, items(), now=NOW)
    _, memory = planned(settings, first.changes, first.tracked)
    (data_dir / config.CONFIG_FILE).write_text(CONFIG_TOML.split("[[triggers]]")[0], "utf-8")
    again = diff(first.tracked, None, now=NOW)
    out, _ = planned(config.load(data_dir), again.changes, again.tracked, memory)
    assert out == [("freeze-24h", "ended", "min_temperature/2026-12-06", "trigger_changed", -2)]


def test_an_alert_trigger_takes_no_part_in_forecasts(data_dir: Path) -> None:
    settings = settings_with(
        data_dir,
        """
[[triggers]]
id = "tornado"
name = "Tornado"
target = "ha-freeze"
report = ["started"]
source = "nws.alerts"
events = ["Tornado Warning"]
""",
    )
    tracked = diff({}, items(), now=NOW)
    out, memory = planned(settings, tracked.changes, tracked.tracked)
    assert [o[0] for o in out] == ["freeze-24h"]
    assert set(memory) == {"freeze-24h"}


# Fetching


def client(api: Api) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.MockTransport(api))


@pytest.mark.anyio
async def test_the_point_lookup_gives_the_gridpoint_and_time_zone() -> None:
    api = Api()
    async with client(api) as c:
        grid = await fetch_point(c, latitude=LATITUDE, longitude=LONGITUDE, contact=CONTACT)
    assert grid.url == GRID_URL
    assert grid.zone == CHICAGO
    (request,) = api.requests
    assert request.url.path == "/points/35.2226,-97.4395"
    assert CONTACT in request.headers["User-Agent"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "properties",
    [
        {"forecastGridData": "https://elsewhere.example.invalid/grid", "timeZone": "UTC"},
        {"forecastGridData": GRID_URL, "timeZone": "Not/AZone"},
        {"forecastGridData": GRID_URL},
        {},
    ],
)
async def test_a_point_lookup_that_cannot_be_used_is_refused(properties: dict[str, Any]) -> None:
    api = Api()
    api.point_answer = lambda request: httpx2.Response(200, json={"properties": properties})
    async with client(api) as c:
        with pytest.raises(FetchError) as caught:
            await fetch_point(c, latitude=LATITUDE, longitude=LONGITUDE, contact=CONTACT)
    assert "elsewhere" not in str(caught.value)


@pytest.mark.anyio
async def test_the_gridpoint_is_asked_only_for_a_newer_version() -> None:
    api = Api(lambda request: httpx2.Response(304))
    async with client(api) as c:
        fetched = await fetch_grid(c, GRID_URL, contact=CONTACT, last_modified=LAST_MODIFIED)
    assert fetched.body is None
    assert fetched.last_modified == LAST_MODIFIED
    assert api.requests[0].headers["If-Modified-Since"] == LAST_MODIFIED


@pytest.mark.anyio
async def test_a_cached_copy_counts_its_age_in_the_server_time() -> None:
    # A cache that keeps the origin's Date says how long it has held the copy; the time
    # the clock is checked against is then that much later, not an hour behind.
    headers = {"Date": "Sat, 19 Dec 2026 18:00:00 GMT", "Age": "600"}
    api = Api(lambda request: httpx2.Response(304, headers=headers))
    async with client(api) as c:
        fetched = await fetch_grid(c, GRID_URL, contact=CONTACT, last_modified=LAST_MODIFIED)
    assert fetched.served == datetime(2026, 12, 19, 18, 10, tzinfo=UTC)


@pytest.mark.anyio
@pytest.mark.parametrize("status", [301, 404])
async def test_a_moved_gridpoint_says_so(status: int) -> None:
    api = Api(lambda request: httpx2.Response(status))
    async with client(api) as c:
        with pytest.raises(GridMoved):
            await fetch_grid(c, GRID_URL, contact=CONTACT)


@pytest.mark.anyio
async def test_a_failed_request_never_quotes_the_url() -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError(f"refused: {request.url}", request=request)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(refuse)) as c:
        with pytest.raises(FetchError) as caught:
            await fetch_grid(c, GRID_URL, contact=CONTACT)
        with pytest.raises(FetchError) as point:
            await fetch_point(c, latitude=LATITUDE, longitude=LONGITUDE, contact=CONTACT)
    for error in (caught.value, point.value):
        assert "ZZZ" not in str(error) and "35.2226" not in str(error)


# The poller


def service_for(data_dir: Path, now: Callable[[], datetime] = lambda: NOW) -> Service:
    return Service(config.load(data_dir), data_dir, clock=now, callback_key=b"k" * 32)


def poller_for(
    data_dir: Path,
    api: Api,
    target: Target,
    *,
    now: Callable[[], datetime] = lambda: NOW,
    service: Service | None = None,
) -> ForecastPoller:
    return ForecastPoller(
        config.load(data_dir),
        data_dir,
        service=service or service_for(data_dir, now),
        client=client(api),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )


@pytest.mark.anyio
async def test_a_poll_delivers_the_documented_payload(data_dir: Path, target: Target) -> None:
    api = Api(ok(grid_body()))
    poller = poller_for(data_dir, api, target)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    (sent,) = target.bodies
    assert sent["schema"] == "stormhook.delivery/1"
    assert sent["transition"] == "started"
    assert sent["trigger"] == {"id": "freeze-24h", "name": "Freeze in the next 24 hours"}
    assert sent["delivery"]["callback"] is None
    assert sent["item"]["value"] == 29 and sent["item"]["unit"] == "F"
    assert sent["item"]["id"] == "min_temperature/2026-12-06"
    assert str(target.requests[0].url) == TARGET_URL
    # The contact address goes to the NWS only.
    assert CONTACT not in target.requests[0].headers.get("User-Agent", "")


@pytest.mark.anyio
async def test_neither_url_nor_the_location_reaches_the_state_file_or_log(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    api = Api(ok(grid_body()))
    poller = poller_for(data_dir, api, target)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    state = (data_dir / STATE_FILE).read_text(encoding="utf-8")
    for secret in ("ZZZ", "12,34", "35.2226", "-97.4395", CONTACT, HOOK_ID):
        assert secret not in state
        assert secret not in caplog.text
    # Only the point file, owner-only, names the point and its cell.
    recorded = (data_dir / POINT_FILE).read_text(encoding="utf-8").splitlines()
    assert recorded[:2] == ["35.2226,-97.4395", GRID_URL]


@pytest.mark.anyio
async def test_a_304_keeps_the_items_and_asks_with_the_last_modified_time(
    data_dir: Path, target: Target
) -> None:
    api = Api(ok(grid_body()), lambda request: httpx2.Response(304))
    poller = poller_for(data_dir, api, target)
    await poller.poll_once()
    changes = await poller.poll_once()
    await poller.aclose()
    assert changes == []
    assert len(poller.items) == 4
    assert api.requests[-1].headers["If-Modified-Since"] == LAST_MODIFIED
    # Looked up once, not at every poll.
    assert api.lookups == 1


@pytest.mark.anyio
async def test_the_forecast_poller_keeps_its_last_read(data_dir: Path, target: Target) -> None:
    api = Api(ok(grid_body()), lambda request: httpx2.Response(304), lambda r: httpx2.Response(404))
    poller = poller_for(data_dir, api, target)
    assert poller.last_read is None
    await poller.poll_once()
    assert poller.last_read == ForecastRead(new=True)
    await poller.poll_once()
    assert poller.last_read == ForecastRead(new=False)
    with pytest.raises(GridMoved):
        await poller.poll_once()
    await poller.aclose()
    assert poller.last_read == ForecastRead(new=False)


@pytest.mark.anyio
async def test_the_forecast_poller_keeps_its_last_body(data_dir: Path, target: Target) -> None:
    body = grid_body()
    body["id"] = GRID_URL
    body["geometry"] = {
        "type": "Polygon",
        "coordinates": [
            [[-97.4395, 35.2226], [-97.4, 35.2226], [-97.4, 35.25], [-97.4395, 35.2226]]
        ],
    }
    body["properties"].update(
        {
            "@id": GRID_URL,
            "elevation": {"unitCode": "wmoUnit:m", "value": 357.0888},
            "forecastOffice": "https://api.weather.gov/offices/ZZZ",
            "gridId": "ZZZ",
            "gridX": 12,
            "gridY": 34,
        }
    )
    clock = [NOW]
    api = Api(ok(body), lambda request: httpx2.Response(304), lambda r: httpx2.Response(404))
    poller = poller_for(data_dir, api, target, now=lambda: clock[0])
    assert not poller.last_bodies
    await poller.poll_once()
    (part,) = poller.last_bodies
    assert (part.label, part.fetched_at) == ("Gridpoint forecast", NOW)
    assert "minTemperature" in part.text
    for private in ("35.2226", "97.4395", "ZZZ", "12,34", GRID_URL, "357.0888"):
        assert private not in part.text
    # A 304 keeps the part, with the time of the 200 that brought it.
    clock[0] = NOW + timedelta(minutes=15)
    await poller.poll_once()
    assert poller.last_bodies == (part,)
    with pytest.raises(GridMoved):
        await poller.poll_once()
    await poller.aclose()
    assert poller.last_bodies == (part,)


@pytest.mark.anyio
async def test_a_body_that_cannot_be_shown_still_takes_the_forecast(
    data_dir: Path,
    target: Target,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    api = Api(ok(grid_body()), ok(grid_body(updated="2026-12-05T20:00:00+00:00")))
    poller = poller_for(data_dir, api, target)
    await poller.poll_once()
    (part,) = poller.last_bodies
    first = poller._newest

    def refuse(*args: object, **kwargs: object) -> object:
        raise RecursionError("35.2226 and 97.4395")

    monkeypatch.setattr("stormhook.forecast_poller.mask", refuse)
    await poller.poll_once()
    await poller.aclose()
    assert poller.last_bodies == (part,)
    assert poller.last_read == ForecastRead(new=True)
    assert poller._last_modified is not None
    assert first is not None
    assert poller._newest is not None
    assert poller._newest > first
    assert "RecursionError" in caplog.text
    for private in ("35.2226", "97.4395"):
        assert private not in caplog.text


@pytest.mark.anyio
async def test_a_moved_gridpoint_is_looked_up_again(data_dir: Path, target: Target) -> None:
    api = Api(ok(grid_body()), lambda request: httpx2.Response(404), ok(grid_body()))
    poller = poller_for(data_dir, api, target)
    await poller.poll_once()
    with pytest.raises(GridMoved):
        await poller.poll_once()
    await poller.poll_once()
    await poller.aclose()
    assert api.lookups == 2
    # A new cell's forecast is asked for in full.
    assert "If-Modified-Since" not in api.requests[-1].headers


# Another cell that does not exist, whose office last issued earlier than the first's.
OTHER_GRID_URL = "https://api.weather.gov/gridpoints/YYY/1,2"
OTHER_POINT_BODY = {
    "properties": {"forecastGridData": OTHER_GRID_URL, "timeZone": "America/Chicago"}
}
NIGHT = "2026-12-06T01:00:00+00:00/PT14H"
A_DAY = 24 * 60 * 60.0


def one_night(value: float, updated: str) -> dict[str, Any]:
    return grid_body(lows=[(NIGHT, value)], highs=[], updated=updated)


def ticking(data_dir: Path, ticks: list[float]) -> Service:
    return Service(
        config.load(data_dir),
        data_dir,
        clock=lambda: NOW,
        monotonic=lambda: ticks[0],
        callback_key=b"k" * 32,
    )


@pytest.mark.anyio
async def test_a_new_cell_is_read_though_its_forecast_is_the_older(
    data_dir: Path, target: Target
) -> None:
    old = one_night(29, "2026-12-05T21:00:00+00:00")
    new = one_night(20, "2026-12-05T18:00:00+00:00")
    api = Api(ok(old), lambda request: httpx2.Response(301), ok(new))
    poller = poller_for(data_dir, api, target)
    await poller.poll_once()
    api.point_answer = lambda request: httpx2.Response(200, json=OTHER_POINT_BODY)
    with pytest.raises(GridMoved):
        await poller.poll_once()
    await poller.poll_once()
    await poller.aclose()
    assert poller.items["min_temperature/2026-12-06"].value("F") == 20


@pytest.mark.anyio
async def test_a_daily_lookup_that_names_another_cell_reads_its_forecast(
    data_dir: Path, target: Target
) -> None:
    ticks = [0.0]
    api = Api(
        ok(one_night(29, "2026-12-05T21:00:00+00:00")),
        ok(one_night(20, "2026-12-05T18:00:00+00:00")),
    )
    poller = poller_for(data_dir, api, target, service=ticking(data_dir, ticks))
    await poller.poll_once()
    ticks[0] = A_DAY + 60
    api.point_answer = lambda request: httpx2.Response(200, json=OTHER_POINT_BODY)
    await poller.poll_once()
    await poller.aclose()
    assert api.lookups == 2
    assert api.requests[-1].url == OTHER_GRID_URL
    assert poller.items["min_temperature/2026-12-06"].value("F") == 20


@pytest.mark.anyio
async def test_a_daily_lookup_that_fails_keeps_the_gridpoint_already_known(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    ticks = [0.0]
    api = Api(ok(grid_body()))
    poller = poller_for(data_dir, api, target, service=ticking(data_dir, ticks))
    await poller.poll_once()
    ticks[0] = A_DAY + 60
    api.point_answer = lambda request: httpx2.Response(500)
    await poller.poll_once()
    await poller.poll_once()
    # Each poll tried the lookup again and still asked the gridpoint.
    assert api.lookups == 3
    assert [r.url for r in api.requests[-2:]] == [
        httpx2.URL(f"https://api.weather.gov/points/{LATITUDE},{LONGITUDE}"),
        httpx2.URL(GRID_URL),
    ]
    # Said once, with nothing that places the home.
    said = [r.getMessage() for r in caplog.records if "look the point up" in r.getMessage()]
    assert len(said) == 1 and "HTTP 500" in said[0]
    for secret in ("ZZZ", "12,34", "35.2226", "-97.4395", "/points", CONTACT):
        assert secret not in caplog.text
    api.point_answer = lambda request: httpx2.Response(200, json=POINT_BODY)
    await poller.poll_once()
    ticks[0] += 60
    await poller.poll_once()
    await poller.aclose()
    # Found again, so not asked for at the poll after.
    assert api.lookups == 4


@pytest.mark.anyio
async def test_a_first_lookup_that_fails_fails_the_poll(data_dir: Path, target: Target) -> None:
    api = Api(ok(grid_body()))
    api.point_answer = lambda request: httpx2.Response(500)
    poller = poller_for(data_dir, api, target)
    with pytest.raises(FetchError):
        await poller.poll_once()
    await poller.aclose()
    assert api.lookups == len(api.requests) == 1


@pytest.mark.anyio
async def test_a_restart_remembers_what_was_started(data_dir: Path, target: Target) -> None:
    first = poller_for(data_dir, Api(ok(grid_body())), target)
    await first.poll_once()
    await drain(first.sender)
    await first.aclose()
    again = poller_for(data_dir, Api(ok(grid_body())), target)
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    # One start only, not a second at the restart.
    assert [b["transition"] for b in target.bodies] == ["started"]


def later_body(lows: list[tuple[str, float]]) -> dict[str, Any]:
    """Return a newer forecast than :func:`grid_body` gives, with these lows."""
    return grid_body(lows, updated="2026-12-05T20:26:56+00:00")


TONIGHT, TOMORROW = "2026-12-06T01:00:00+00:00/PT14H", "2026-12-07T01:00:00+00:00/PT14H"


@pytest.mark.anyio
async def test_an_impossible_low_starts_no_cold_trigger(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    poller = poller_for(data_dir, Api(ok(grid_body([(TONIGHT, -100), (TOMORROW, 40)]))), target)
    (trigger,) = config.load(data_dir).config.triggers
    await poller.poll_once()
    await drain(poller.sender)
    # The low is not known, so neither is whether the trigger has something.
    known = poller.current(trigger)
    await poller.aclose()
    assert target.bodies == []
    assert not known
    assert "Left out 1 forecast value(s)" in caplog.text


@pytest.mark.anyio
async def test_an_impossible_low_neither_changes_nor_ends_a_real_one(
    data_dir: Path, target: Target
) -> None:
    bad = later_body([(TONIGHT, -100), (TOMORROW, 40)])
    warmer = grid_body([(TONIGHT, 40), (TOMORROW, 40)], updated="2026-12-05T21:26:56+00:00")
    poller = poller_for(data_dir, Api(ok(grid_body()), ok(bad), ok(warmer)), target)
    seen = []
    for _ in range(3):
        await poller.poll_once()
        await drain(poller.sender)
        seen.append([(b["transition"], b["item"]["value"]) for b in target.bodies])
    await poller.aclose()
    assert seen == [
        [("started", 29)],
        [("started", 29)],
        [("started", 29), ("ended", 40)],
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("next_low", [-100, None, 29, 40])
async def test_an_alert_started_by_an_impossible_low_ends_after_an_upgrade(
    data_dir: Path, target: Target, monkeypatch: pytest.MonkeyPatch, next_low: int | None
) -> None:
    lows: list[tuple[str, float]] = [(TONIGHT, -100), (TOMORROW, 40)]
    with monkeypatch.context() as before:
        before.setattr(nws_forecast, "plausible", lambda celsius: True)
        old = poller_for(data_dir, Api(ok(grid_body(lows))), target)
        await old.poll_once()
        await drain(old.sender)
        await old.aclose()
    assert [(b["transition"], b["item"]["value"]) for b in target.bodies] == [("started", -100)]
    lows = [(TOMORROW, 40)] if next_low is None else [(TONIGHT, next_low), (TOMORROW, 40)]
    new = poller_for(data_dir, Api(ok(later_body(lows))), target)
    await new.poll_once()
    await drain(new.sender)
    await new.aclose()
    # A real low that is a freeze too corrects the alert, and anything else ends it.
    said = [
        (b["transition"], b["item"].get("end_reason"), b["item"]["value"])
        for b in target.bodies[1:]
    ]
    expected = {29: ("updated", None, 29), 40: ("ended", "forecast_changed", 40)}
    assert said == [expected.get(next_low or 0, ("ended", "forecast_changed", -100))]


@pytest.mark.anyio
@pytest.mark.parametrize("damage", ["empty", "missing", "nulls"])
async def test_a_forecast_with_no_low_a_trigger_reads_fails_the_poll(
    data_dir: Path, target: Target, damage: str
) -> None:
    ticks = [0.0]
    damaged = grid_body(lows=[])
    if damage == "missing":
        del damaged["properties"]["minTemperature"]
    elif damage == "nulls":
        damaged["properties"]["minTemperature"]["values"] = [{"validTime": NIGHT, "value": None}]
    api = Api(ok(grid_body()), ok(damaged))
    poller = poller_for(data_dir, api, target, service=ticking(data_dir, ticks))
    await poller.poll_once()
    held = dict(poller.items)
    ticks[0] = 181 * 60.0
    with pytest.raises(FetchError, match="min_temperature"):
        await poller.poll_once()
    await poller.aclose()
    assert poller.items == held
    # It is no good fetch: the staleness that built up stays.
    assert poller.stale


@pytest.mark.anyio
async def test_a_forecast_with_no_high_is_good_while_no_trigger_reads_highs(
    data_dir: Path, target: Target
) -> None:
    poller = poller_for(data_dir, Api(ok(grid_body(highs=[]))), target)
    await poller.poll_once()
    await poller.aclose()
    assert "min_temperature/2026-12-06" in poller.items


HEAT_TRIGGER = """
[[triggers]]
id = "heat"
name = "Heat in the next 24 hours"
target = "ha-freeze"
report = ["started"]
source = "nws.forecast"
metric = "max_temperature"
above = 95
within_hours = 24
"""


@pytest.mark.anyio
@pytest.mark.parametrize("enabled", [True, False])
async def test_only_an_enabled_trigger_makes_a_forecast_with_no_high_fail(
    data_dir: Path, target: Target, enabled: bool
) -> None:
    settings_with(data_dir, HEAT_TRIGGER + f"enabled = {str(enabled).lower()}\n")
    poller = poller_for(data_dir, Api(ok(grid_body(highs=[]))), target)
    if enabled:
        with pytest.raises(FetchError, match="max_temperature"):
            await poller.poll_once()
    else:
        await poller.poll_once()
        assert "min_temperature/2026-12-06" in poller.items
    await poller.aclose()


@pytest.mark.anyio
async def test_the_cell_is_recorded_beside_the_point_once_its_forecast_is_held(
    data_dir: Path, target: Target
) -> None:
    poller = poller_for(data_dir, Api(ok(grid_body())), target)
    await poller.poll_once()
    await poller.aclose()
    recorded = (data_dir / POINT_FILE).read_text(encoding="utf-8").splitlines()
    # Then a random mark, which the state carries too.
    assert recorded[:2] == ["35.2226,-97.4395", GRID_URL]
    assert len(recorded) == 3
    assert json.loads((data_dir / STATE_FILE).read_text(encoding="utf-8"))["mark"] == recorded[2]
    assert has_unfinished(data_dir, config.load(data_dir))


@pytest.mark.anyio
async def test_a_cell_that_moved_while_stopped_is_read_though_its_forecast_is_the_older(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(data_dir, Api(ok(one_night(29, "2026-12-05T21:00:00+00:00"))), target)
    await first.poll_once()
    await first.aclose()
    api = Api(ok(one_night(20, "2026-12-05T18:00:00+00:00")))
    api.point_answer = lambda request: httpx2.Response(200, json=OTHER_POINT_BODY)
    again = poller_for(data_dir, api, target)
    await again.poll_once()
    await again.aclose()
    assert again.items["min_temperature/2026-12-06"].value("F") == 20
    assert (data_dir / POINT_FILE).read_text(encoding="utf-8").splitlines()[1] == OTHER_GRID_URL


@pytest.mark.anyio
async def test_a_new_cells_next_forecast_is_read_after_a_restart_beside_an_item_the_old_cell_left(
    data_dir: Path, target: Target
) -> None:
    next_night = "2026-12-07T01:00:00+00:00/PT14H"
    old_cell = grid_body(
        lows=[(NIGHT, 29), (next_night, 37)], highs=[], updated="2026-12-05T21:00:00+00:00"
    )
    first = poller_for(data_dir, Api(ok(old_cell)), target)
    await first.poll_once()
    await first.aclose()
    # The new cell's forecast is the older and reaches one night less far, so the
    # second night is kept as the old cell gave it, with the old cell's later time.
    api = Api(ok(one_night(20, "2026-12-05T18:00:00+00:00")))
    api.point_answer = lambda request: httpx2.Response(200, json=OTHER_POINT_BODY)
    moved = poller_for(data_dir, api, target)
    await moved.poll_once()
    await moved.aclose()
    assert moved.items["min_temperature/2026-12-07"].value("F") == 37
    # After a restart the new cell's next forecast is still older than that item's.
    api = Api(ok(one_night(10, "2026-12-05T19:00:00+00:00")))
    api.point_answer = lambda request: httpx2.Response(200, json=OTHER_POINT_BODY)
    again = poller_for(data_dir, api, target)
    await again.poll_once()
    await again.aclose()
    assert again.items["min_temperature/2026-12-06"].value("F") == 10


@pytest.mark.anyio
async def test_a_restart_between_saving_a_new_cell_and_naming_it_keeps_its_time(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(data_dir, Api(ok(one_night(29, "2026-12-05T21:00:00+00:00"))), target)
    await first.poll_once()
    await first.aclose()
    api = Api(ok(one_night(20, "2026-12-05T22:00:00+00:00")))
    api.point_answer = lambda request: httpx2.Response(200, json=OTHER_POINT_BODY)
    moved = poller_for(data_dir, api, target)

    def stopped() -> None:
        # As if stormhook stopped after the state was saved, before the point file
        # could name the new cell.
        raise OSError("stopped")

    moved._record_point = stopped  # type: ignore[method-assign]
    await moved.poll_once()
    await moved.aclose()
    assert (data_dir / POINT_FILE).read_text(encoding="utf-8").splitlines()[1] == GRID_URL
    # An older copy of the new cell's forecast, from a cache that is behind.
    stale = Api(ok(one_night(25, "2026-12-05T20:00:00+00:00")))
    stale.point_answer = lambda request: httpx2.Response(200, json=OTHER_POINT_BODY)
    again = poller_for(data_dir, stale, target)
    await again.poll_once()
    await again.aclose()
    assert again.items["min_temperature/2026-12-06"].value("F") == 20


@pytest.mark.anyio
async def test_a_cell_moved_while_stopped_after_both_files_caught_up_is_read(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(data_dir, Api(ok(one_night(29, "2026-12-05T21:00:00+00:00"))), target)
    await first.poll_once()
    await first.aclose()
    api = Api(
        ok(one_night(20, "2026-12-05T22:00:00+00:00")),
        ok(one_night(20, "2026-12-05T22:00:00+00:00")),
    )
    api.point_answer = lambda request: httpx2.Response(200, json=OTHER_POINT_BODY)
    moved = poller_for(data_dir, api, target)
    real = moved._record_point

    def once() -> None:
        moved._record_point = real  # type: ignore[method-assign]
        raise OSError("stopped")

    moved._record_point = once  # type: ignore[method-assign]
    await moved.poll_once()
    # The point file catches up at the next poll, as it does after a failed write.
    await moved.poll_once()
    await moved.aclose()
    assert (data_dir / POINT_FILE).read_text(encoding="utf-8").splitlines()[1] == OTHER_GRID_URL
    # Then the cell moves back while stopped: its forecast is read though it is older.
    again = poller_for(data_dir, Api(ok(one_night(10, "2026-12-05T19:00:00+00:00"))), target)
    await again.poll_once()
    await again.aclose()
    assert again.items["min_temperature/2026-12-06"].value("F") == 10


def point_and_state_marks(data_dir: Path) -> tuple[str, str]:
    point = (data_dir / POINT_FILE).read_text(encoding="utf-8").splitlines()
    state = json.loads((data_dir / STATE_FILE).read_text(encoding="utf-8"))
    return point[2], state["mark"]


async def saved_for_a_new_cell_only(data_dir: Path, target: Target) -> None:
    """Leave a state saved for the other cell beside a point file that names the first."""
    first = poller_for(data_dir, Api(ok(one_night(29, "2026-12-05T21:00:00+00:00"))), target)
    await first.poll_once()
    await first.aclose()
    api = Api(ok(one_night(20, "2026-12-05T22:00:00+00:00")))
    api.point_answer = lambda request: httpx2.Response(200, json=OTHER_POINT_BODY)
    moved = poller_for(data_dir, api, target)

    def stopped() -> None:
        raise OSError("stopped")

    moved._record_point = stopped  # type: ignore[method-assign]
    await moved.poll_once()
    await moved.aclose()
    assert (data_dir / POINT_FILE).read_text(encoding="utf-8").splitlines()[1] == GRID_URL


@pytest.mark.anyio
async def test_an_older_copy_after_such_a_restart_stays_ignored_at_later_saves_and_lookups(
    data_dir: Path, target: Target
) -> None:
    await saved_for_a_new_cell_only(data_dir, target)
    stale = Api(
        ok(one_night(25, "2026-12-05T20:00:00+00:00")),
        ok(one_night(25, "2026-12-05T20:00:00+00:00")),
    )
    stale.point_answer = lambda request: httpx2.Response(200, json=OTHER_POINT_BODY)
    again = poller_for(data_dir, stale, target)
    await again.poll_once()
    # The point file now names the new cell under the state's own mark.
    lines = (data_dir / POINT_FILE).read_text(encoding="utf-8").splitlines()
    assert lines[1] == OTHER_GRID_URL
    mark, state_mark = point_and_state_marks(data_dir)
    assert mark == state_mark
    # The daily lookup finds the same cell, and the older copy is still no news.
    again._looked_up = again._monotonic() - LOOKUP_SECONDS - 1
    await again.poll_once()
    await again.aclose()
    assert again.items["min_temperature/2026-12-06"].value("F") == 20
    # And so after another restart.
    later = Api(ok(one_night(25, "2026-12-05T20:00:00+00:00")))
    later.point_answer = lambda request: httpx2.Response(200, json=OTHER_POINT_BODY)
    last = poller_for(data_dir, later, target)
    await last.poll_once()
    await last.aclose()
    assert last.items["min_temperature/2026-12-06"].value("F") == 20


@pytest.mark.anyio
async def test_an_unchanged_refetch_after_such_a_restart_leaves_the_marks_agreeing(
    data_dir: Path, target: Target
) -> None:
    await saved_for_a_new_cell_only(data_dir, target)
    same = Api(ok(one_night(20, "2026-12-05T22:00:00+00:00")))
    same.point_answer = lambda request: httpx2.Response(200, json=OTHER_POINT_BODY)
    again = poller_for(data_dir, same, target)
    await again.poll_once()
    await again.aclose()
    mark, state_mark = point_and_state_marks(data_dir)
    assert mark == state_mark
    # So a move back while stopped is read, though its forecast is older.
    back = poller_for(data_dir, Api(ok(one_night(10, "2026-12-05T19:00:00+00:00"))), target)
    await back.poll_once()
    await back.aclose()
    assert back.items["min_temperature/2026-12-06"].value("F") == 10


@pytest.mark.anyio
async def test_a_restart_back_on_the_named_cell_reads_its_older_forecast(
    data_dir: Path, target: Target
) -> None:
    await saved_for_a_new_cell_only(data_dir, target)
    # The time held is the other cell's, so the first cell's older forecast is read.
    back = poller_for(data_dir, Api(ok(one_night(10, "2026-12-05T19:00:00+00:00"))), target)
    await back.poll_once()
    await back.aclose()
    assert back.items["min_temperature/2026-12-06"].value("F") == 10


@pytest.mark.anyio
async def test_a_new_cell_with_nothing_new_still_saves_the_state_under_its_mark(
    data_dir: Path, target: Target
) -> None:
    # Forecasts that give no update time, so taking one changes no time held.
    body = one_night(29, "2026-12-05T21:00:00+00:00")
    del body["properties"]["updateTime"]
    first = poller_for(data_dir, Api(ok(body)), target)
    await first.poll_once()
    await first.aclose()
    # The other cell's forecast matches the one held exactly.
    api = Api(ok(body))
    api.point_answer = lambda request: httpx2.Response(200, json=OTHER_POINT_BODY)
    moved = poller_for(data_dir, api, target)
    await moved.poll_once()
    await moved.aclose()
    mark, state_mark = point_and_state_marks(data_dir)
    assert mark == state_mark


@pytest.mark.anyio
async def test_a_state_file_that_names_no_newest_forecast_takes_the_newest_item(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(data_dir, Api(ok(one_night(29, "2026-12-05T21:00:00+00:00"))), target)
    await first.poll_once()
    await first.aclose()
    # A state file written before the time was kept in it.
    path = data_dir / STATE_FILE
    state = json.loads(path.read_text(encoding="utf-8"))
    assert state.pop("newest") == "2026-12-05T21:00:00+00:00"
    path.write_text(json.dumps(state), encoding="utf-8")
    again = poller_for(data_dir, Api(ok(one_night(20, "2026-12-05T18:00:00+00:00"))), target)
    await again.poll_once()
    await again.aclose()
    assert again.items["min_temperature/2026-12-06"].value("F") == 29


@pytest.mark.anyio
async def test_a_state_file_that_says_no_forecast_was_taken_is_believed(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(data_dir, Api(ok(one_night(29, "2026-12-05T21:00:00+00:00"))), target)
    await first.poll_once()
    await first.aclose()
    # Saved with no time, as after a cell move whose forecast gave none: the items'
    # times are then another cell's, and are not taken in its place.
    path = data_dir / STATE_FILE
    state = json.loads(path.read_text(encoding="utf-8"))
    state["newest"] = None
    path.write_text(json.dumps(state), encoding="utf-8")
    again = poller_for(data_dir, Api(ok(one_night(20, "2026-12-05T18:00:00+00:00"))), target)
    await again.poll_once()
    await again.aclose()
    assert again.items["min_temperature/2026-12-06"].value("F") == 20


@pytest.mark.anyio
async def test_an_older_copy_from_the_same_cell_is_still_ignored_after_a_restart(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(data_dir, Api(ok(one_night(29, "2026-12-05T21:00:00+00:00"))), target)
    await first.poll_once()
    await first.aclose()
    again = poller_for(data_dir, Api(ok(one_night(20, "2026-12-05T18:00:00+00:00"))), target)
    await again.poll_once()
    await again.aclose()
    assert again.items["min_temperature/2026-12-06"].value("F") == 29


@pytest.mark.anyio
async def test_a_new_cell_is_not_recorded_before_its_forecast_is_held(
    data_dir: Path, target: Target
) -> None:
    api = Api(
        ok(one_night(29, "2026-12-05T21:00:00+00:00")),
        lambda request: httpx2.Response(301),
        lambda request: httpx2.Response(500),
    )
    first = poller_for(data_dir, api, target)
    await first.poll_once()
    api.point_answer = lambda request: httpx2.Response(200, json=OTHER_POINT_BODY)
    with pytest.raises(GridMoved):
        await first.poll_once()
    # The new cell is looked up, but its forecast cannot be fetched.
    with pytest.raises(FetchError):
        await first.poll_once()
    await first.aclose()
    assert first.items["min_temperature/2026-12-06"].value("F") == 29
    assert (data_dir / POINT_FILE).read_text(encoding="utf-8").splitlines()[1] == GRID_URL
    # So a restart still knows the forecast held is another cell's.
    later = Api(ok(one_night(20, "2026-12-05T18:00:00+00:00")))
    later.point_answer = lambda request: httpx2.Response(200, json=OTHER_POINT_BODY)
    again = poller_for(data_dir, later, target)
    await again.poll_once()
    await again.aclose()
    assert again.items["min_temperature/2026-12-06"].value("F") == 20


@pytest.mark.anyio
async def test_a_point_file_that_names_no_cell_still_keeps_the_state(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(data_dir, Api(ok(grid_body())), target)
    await first.poll_once()
    await first.aclose()
    # As a version before the cell was recorded left it.
    (data_dir / POINT_FILE).write_text("35.2226,-97.4395\n", encoding="utf-8")
    again = poller_for(data_dir, Api(), target)
    assert again.items == first.items
    await again.aclose()


# The night of the 6th in grid_body() runs from 01:00Z to 15:00Z. These are just before
# its end, and after it.
NIGHT_ENDING = datetime(2026, 12, 6, 14, 58, 30, tzinfo=UTC)
NIGHT_OVER = datetime(2026, 12, 6, 15, 30, tzinfo=UTC)


@pytest.mark.anyio
async def test_a_start_tried_again_after_its_range_still_goes_before_its_end(
    data_dir: Path, target: Target
) -> None:
    clock = [NIGHT_ENDING]

    async def past_the_range(seconds: float) -> None:
        clock[0] = NIGHT_OVER

    target.refuse()
    poller = ForecastPoller(
        config.load(data_dir),
        data_dir,
        service=service_for(data_dir, lambda: clock[0]),
        client=client(Api(ok(grid_body()))),
        delivery_client=client_for(target),
        sleep=past_the_range,
    )
    await poller.poll_once()
    await drain(poller.sender)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    # The refused try, then the start again and the end: never an end alone.
    sent = [(b["transition"], b["item"].get("end_reason")) for b in target.bodies]
    assert sent == [("started", None), ("started", None), ("ended", "expired")]


@pytest.mark.anyio
async def test_a_start_refused_until_a_poll_ends_its_item_is_dropped_with_its_end(
    data_dir: Path, target: Target
) -> None:
    clock = [NIGHT_ENDING]
    polled: list[float] = []

    async def poll_during_the_wait(seconds: float) -> None:
        # The range ends, and a poll lands before the start is tried again.
        clock[0] = NIGHT_OVER
        if not polled:
            polled.append(seconds)
            await poller.poll_once()

    target.refuse()
    poller = ForecastPoller(
        config.load(data_dir),
        data_dir,
        service=service_for(data_dir, lambda: clock[0]),
        client=client(Api(ok(grid_body()))),
        delivery_client=client_for(target),
        sleep=poll_during_the_wait,
    )
    await poller.poll_once()
    await drain(poller.sender)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    # Only the refused try: no alarm for a night that is over, and no end alone.
    sent = [(b["transition"], b["item"].get("end_reason")) for b in target.bodies]
    assert sent == [("started", None)]
    assert poller.sender.pending == []


@pytest.mark.anyio
async def test_a_start_refused_until_its_range_ended_is_not_tried_again_where_no_end_follows(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="stormhook")
    edited(data_dir, 'report = ["started", "updated", "ended"]', 'report = ["started"]')
    clock = [NIGHT_ENDING]

    async def past_the_range(seconds: float) -> None:
        clock[0] = NIGHT_OVER

    target.refuse()
    poller = ForecastPoller(
        config.load(data_dir),
        data_dir,
        service=service_for(data_dir, lambda: clock[0]),
        client=client(Api(ok(grid_body()))),
        delivery_client=client_for(target),
        sleep=past_the_range,
    )
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    # The trigger reports no end, so no end would follow a late start: sent now it
    # would be an alarm, alone, for a night that is over.
    # Only the first try, which was refused, ever went.
    sent = [b["transition"] for b in target.bodies]
    assert sent == ["started"]
    assert poller.sender.pending == []
    assert "Dropped delivery" in caplog.text


@pytest.mark.anyio
async def test_the_newest_forecasts_time_is_saved_though_it_changed_no_item(
    data_dir: Path, target: Target
) -> None:
    clock = [NIGHT_ENDING]
    api = Api(ok(one_night(29, "2026-12-05T21:00:00+00:00")))
    poller = ForecastPoller(
        config.load(data_dir),
        data_dir,
        service=service_for(data_dir, lambda: clock[0]),
        client=client(api),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )
    await poller.poll_once()
    await drain(poller.sender)
    clock[0] = NIGHT_OVER
    await poller.poll_once()
    await drain(poller.sender)
    assert poller.items == {}
    # A newer forecast that lists only the night that is over starts nothing again.
    api.answers.append(ok(one_night(29, "2026-12-06T15:10:00+00:00")))
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    state = json.loads((data_dir / STATE_FILE).read_text(encoding="utf-8"))
    assert state["items"] == {}
    assert state["newest"] == "2026-12-06T15:10:00+00:00"


@pytest.mark.anyio
async def test_a_start_that_may_have_arrived_goes_again_after_its_range(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(data_dir, Api(ok(grid_body())), target)
    await first.poll_once()
    await first.aclose()
    # As a try that timed out before the restart leaves it: it may have arrived.
    state = json.loads((data_dir / STATE_FILE).read_text(encoding="utf-8"))
    (saved,) = state["outbox"]
    saved.update(in_flight=True, attempts=1)
    (data_dir / STATE_FILE).write_text(json.dumps(state), encoding="utf-8")
    again = poller_for(data_dir, Api(), target, now=lambda: NIGHT_OVER)
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    sent = [(b["transition"], b["item"].get("end_reason")) for b in target.bodies]
    assert sent == [("started", None), ("ended", "expired")]


@pytest.mark.anyio
async def test_a_restart_remembers_what_has_ended(data_dir: Path, target: Target) -> None:
    at = [NOW]
    first = poller_for(data_dir, Api(ok(grid_body())), target, now=lambda: at[0])
    await first.poll_once()
    await drain(first.sender)
    # A 304 after the night: it has passed, and ends.
    at[0] = NIGHT_OVER
    await first.poll_once()
    await drain(first.sender)
    await first.aclose()
    # The forecast now gives the same night a later range, which has not passed.
    later = grid_body(lows=[("2026-12-06T03:00:00+00:00/PT14H", 29)], highs=[])
    again = poller_for(data_dir, Api(ok(later)), target, now=lambda: NIGHT_OVER)
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    night = "min_temperature/2026-12-06"
    # Not started a second time: what ended is in the state file.
    assert [(b["transition"], b["item"]["id"]) for b in target.bodies] == [
        ("started", night),
        ("ended", night),
    ]


async def until(done: Callable[[], bool]) -> None:
    """Wait, in real time but briefly, for a running poller to get somewhere."""
    for _ in range(500):
        if done():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the poller never got there")


def running(data_dir: Path, api: Api, target: Target, service: Service) -> ForecastPoller:
    """Return a poller whose run() polls again almost at once."""
    return ForecastPoller(
        config.load(data_dir),
        data_dir,
        service=service,
        client=client(api),
        delivery_client=client_for(target),
        sleep=Sleeps(),
        interval=0.01,
    )


@pytest.mark.anyio
async def test_a_stale_forecast_is_emailed_and_then_the_all_clear(
    data_dir: Path, target: Target
) -> None:
    ticks = [0.0]
    recorder = Recorder()
    service = Service(
        config.load(data_dir),
        data_dir,
        clock=lambda: NOW + timedelta(seconds=ticks[0]),
        monotonic=lambda: ticks[0],
        callback_key=b"k" * 32,
        mailer=recorder,
    )
    api = Api(ok(grid_body()))
    poller = running(data_dir, api, target, service)
    polling = asyncio.create_task(poller.run())
    await until(lambda: poller.last_success is not None)
    # The gridpoint fails from here on. Once a poll has failed, the limit passes.
    api.answers = [lambda request: httpx2.Response(500)] * 100_000
    asked = len(api.requests)
    await until(lambda: len(api.requests) >= asked + 2)
    ticks[0] = 181 * 60.0
    await until(lambda: len(recorder.reported) == 1)
    api.answers = []
    await until(lambda: len(recorder.reported) == 2)
    polling.cancel()
    await asyncio.gather(polling, return_exceptions=True)
    await poller.aclose()
    stale, current = recorder.reported
    assert stale.title == "NWS forecasts are stale"
    assert "180 minutes" in stale.detail
    assert current.title == "NWS forecasts are current again"
    # Saying when the last good fetch was, and nothing that places the home.
    assert "2026-12-05 23:00" in current.detail
    for event in recorder.reported:
        for secret in ("ZZZ", "12,34", "35.2226", "-97.4395", "/points", CONTACT, HOOK_ID):
            assert secret not in event.title + event.detail


@pytest.mark.anyio
async def test_a_failed_poll_logs_nothing_that_places_the_home(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    def broken(request: httpx2.Request) -> httpx2.Response:
        # Text that quotes the URL, as an unexpected exception may.
        raise RuntimeError(f"broken at {request.url}")

    api = Api(ok(grid_body()), lambda request: httpx2.Response(500), broken)
    poller = running(data_dir, api, target, service_for(data_dir))
    polling = asyncio.create_task(poller.run())
    # The lookup, a good fetch, the two failures, and a good one after them.
    await until(lambda: len(api.requests) >= 5 and poller.last_success is not None)
    polling.cancel()
    await asyncio.gather(polling, return_exceptions=True)
    await poller.aclose()
    assert "HTTP 500 from the gridpoint" in caplog.text
    assert "RuntimeError" in caplog.text
    for secret in ("ZZZ", "12,34", "35.2226", "-97.4395", "/points", "broken at", CONTACT):
        assert secret not in caplog.text


@pytest.mark.anyio
async def test_a_restart_at_another_location_starts_from_nothing(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(data_dir, Api(ok(grid_body())), Target())
    await first.poll_once()
    await first.aclose()
    moved = SECRETS_TOML.replace("35.2226", "36.1000")
    (data_dir / config.SECRETS_FILE).write_text(moved, encoding="utf-8")
    again = poller_for(data_dir, Api(ok(grid_body())), Target())
    assert again.items == {}
    assert again.sent == {}
    await again.aclose()


@pytest.mark.anyio
async def test_an_unreadable_state_file_starts_from_nothing(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    first = poller_for(data_dir, Api(ok(grid_body())), Target())
    await first.poll_once()
    await first.aclose()
    (data_dir / STATE_FILE).write_text("{not json", encoding="utf-8")
    again = poller_for(data_dir, Api(), Target())
    await again.aclose()
    assert again.items == {}
    assert "Could not read nws-forecast.json (JSONDecodeError)" in caplog.text


@pytest.mark.anyio
async def test_the_forecast_goes_stale_and_current_again(data_dir: Path, target: Target) -> None:
    ticks = [0.0]
    service = Service(
        config.load(data_dir),
        data_dir,
        clock=lambda: NOW,
        monotonic=lambda: ticks[0],
        callback_key=b"k" * 32,
    )
    poller = poller_for(data_dir, Api(ok(grid_body())), target, service=service)
    assert not service.stale
    ticks[0] = 181 * 60.0
    assert poller.stale and service.stale
    await poller.poll_once()
    assert not service.stale
    await poller.aclose()


@pytest.mark.anyio
async def test_a_trigger_that_expects_a_callback_gets_one(data_dir: Path, target: Target) -> None:
    text = CONFIG_TOML.replace(
        'target = "ha-freeze"\n', 'target = "ha-freeze"\nexpect_callback = true\n'
    )
    text = '[callbacks]\nbase_url = "http://192.0.2.10:5002"\n' + text
    (data_dir / config.CONFIG_FILE).write_text(text, encoding="utf-8")
    poller = poller_for(data_dir, Api(ok(grid_body())), target)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    callback = target.bodies[0]["delivery"]["callback"]
    assert callback["url"].startswith("http://192.0.2.10:5002/callbacks/")
    (record,) = poller.callbacks.records
    assert record.source == "nws.forecast"


def test_the_service_reads_the_forecast_only_while_a_trigger_does(data_dir: Path) -> None:
    service = make_service(config.load(data_dir), data_dir)
    assert service is not None
    assert sorted(s.source for s in service.sources) == ["nws.alerts", "nws.forecast"]
    edited(data_dir, "within_hours = 24", "within_hours = 24\nenabled = false")
    service = make_service(config.load(data_dir), data_dir)
    assert service is not None
    assert [s.source for s in service.sources] == ["nws.alerts"]


# What review found


def test_a_range_moved_later_keeps_the_item_going(data_dir: Path) -> None:
    settings = config.load(data_dir)
    first = diff({}, items(), now=NOW)
    _, memory = planned(settings, first.changes, first.tracked)
    # Past the first version's end, but the forecast now runs the night an hour longer.
    late = datetime(2026, 12, 6, 15, 30, tzinfo=UTC)
    longer = grid_body(lows=[("2026-12-06T02:00:00+00:00/PT14H", 29)])
    second = diff(first.tracked, items(longer), now=late, ended=first.ended)
    assert [(c.transition, c.item.id) for c in second.changes] == [
        ("ended", "max_temperature/2026-12-05"),
        ("updated", "min_temperature/2026-12-06"),
    ]
    out, memory = planned(settings, second.changes, second.tracked, memory, now=late)
    assert out == []
    # It ends once, when the later range passes, and does not start again after.
    done = datetime(2026, 12, 6, 16, tzinfo=UTC)
    third = diff(second.tracked, items(longer), now=done, ended=second.ended)
    out, memory = planned(settings, third.changes, third.tracked, memory, now=done)
    assert out == [("freeze-24h", "ended", "min_temperature/2026-12-06", "expired", 29)]
    again = grid_body(lows=[("2026-12-06T03:00:00+00:00/PT14H", 29)])
    fourth = diff(third.tracked, items(again), now=done, ended=third.ended)
    assert fourth.changes == []


def test_a_range_moved_out_of_the_window_ends_with_forecast_changed(data_dir: Path) -> None:
    settings = edited(data_dir, "within_hours = 24", "within_hours = 6")
    first = diff({}, items(), now=NOW)
    _, memory = planned(settings, first.changes, first.tracked)
    assert "min_temperature/2026-12-06" in memory["freeze-24h"].items
    later = grid_body(lows=[("2026-12-06T08:00:00+00:00/PT10H", 29)])
    second = diff(first.tracked, items(later), now=NOW)
    out, _ = planned(settings, second.changes, second.tracked, memory)
    assert out == [("freeze-24h", "ended", "min_temperature/2026-12-06", "forecast_changed", 29)]


def test_a_trigger_edited_as_the_forecast_changes_ends_as_trigger_changed(
    data_dir: Path,
) -> None:
    ends_only = 'report = ["ended"]'
    settings = edited(data_dir, 'report = ["started", "updated", "ended"]', ends_only)
    first = diff({}, items(), now=NOW)
    _, memory = planned(settings, first.changes, first.tracked)
    text = CONFIG_TOML.replace('report = ["started", "updated", "ended"]', ends_only)
    (data_dir / config.CONFIG_FILE).write_text(text.replace("below = 32", "below = 20"), "utf-8")
    warmer = first.tracked["min_temperature/2026-12-06"].model_copy(
        update={"celsius": fahrenheit(26)}
    )
    second = diff(first.tracked, {**first.tracked, warmer.id: warmer}, now=NOW)
    out, memory = planned(config.load(data_dir), second.changes, second.tracked, memory)
    # A target that heard only ends never heard the start, so it gets no all-clear.
    assert out == []
    assert memory == {}


def test_a_trigger_given_another_unit_starts_again_in_it(data_dir: Path) -> None:
    first = diff({}, items(), now=NOW)
    _, memory = planned(config.load(data_dir), first.changes, first.tracked)
    settings = edited(data_dir, "below = 32", 'below = 0\nunit = "C"')
    again = diff(first.tracked, None, now=NOW)
    out, memory = planned(settings, again.changes, again.tracked, memory)
    assert out == [
        ("freeze-24h", "ended", "min_temperature/2026-12-06", "trigger_changed", 29),
        ("freeze-24h", "started", "min_temperature/2026-12-06", None, -2),
    ]
    assert memory["freeze-24h"].items["min_temperature/2026-12-06"].unit == "C"


@pytest.mark.anyio
async def test_a_trigger_disabled_while_stopped_still_ends_what_it_started(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(data_dir, Api(ok(grid_body())), target)
    await first.poll_once()
    await drain(first.sender)
    await first.aclose()
    edited(data_dir, "within_hours = 24", "within_hours = 24\nenabled = false")
    service = make_service(config.load(data_dir), data_dir)
    assert service is not None
    assert sum(isinstance(s, ForecastPoller) for s in service.sources) == 1
    await service.aclose()
    again = poller_for(data_dir, Api(ok(grid_body())), target)
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    assert [(b["transition"], b["item"].get("end_reason")) for b in target.bodies] == [
        ("started", None),
        ("ended", "trigger_changed"),
    ]
    # Nothing left to finish: the next start polls no forecast.
    service = make_service(config.load(data_dir), data_dir)
    assert service is not None
    assert [s.source for s in service.sources] == ["nws.alerts"]
    await service.aclose()


@pytest.mark.anyio
async def test_an_older_copy_of_the_forecast_is_ignored(data_dir: Path, target: Target) -> None:
    colder = grid_body(
        lows=[("2026-12-06T01:00:00+00:00/PT14H", 25)], updated="2026-12-05T21:00:00+00:00"
    )
    older = grid_body(updated="2026-12-05T18:00:00+00:00")
    api = Api(
        ok(colder, "Sat, 05 Dec 2026 21:00:00 GMT"), ok(older, "Sat, 05 Dec 2026 18:00:00 GMT")
    )
    poller = poller_for(data_dir, api, target)
    await poller.poll_once()
    changes = await poller.poll_once()
    await poller.poll_once()
    await poller.aclose()
    assert changes == []
    assert poller.items["min_temperature/2026-12-06"].value("F") == 25
    # Still asking for news since the newer copy, not the older one.
    assert api.requests[-1].headers["If-Modified-Since"] == "Sat, 05 Dec 2026 21:00:00 GMT"


@pytest.mark.anyio
async def test_a_poller_with_nothing_left_to_do_retires(data_dir: Path, target: Target) -> None:
    first = poller_for(data_dir, Api(ok(grid_body())), target)
    await first.poll_once()
    await drain(first.sender)
    await first.aclose()
    edited(data_dir, "within_hours = 24", "within_hours = 24\nenabled = false")
    poller = ForecastPoller(
        config.load(data_dir),
        data_dir,
        service=service_for(data_dir),
        client=client(Api(ok(grid_body()))),
        delivery_client=client_for(target),
        sleep=Sleeps(),
        interval=0.01,
    )
    assert poller.needed
    running = asyncio.create_task(poller.run())
    for _ in range(500):
        await asyncio.sleep(0.01)
        if poller.retired:
            break
    assert poller.retired
    assert not running.done()
    assert not poller.stale
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    await poller.aclose()
    assert [b["transition"] for b in target.bodies] == ["started", "ended"]


def test_state_kept_for_another_location_is_nothing_to_finish(data_dir: Path) -> None:
    (data_dir / STATE_FILE).write_text('{"version": 1, "items": {}, "sent": {"x": {}}}', "utf-8")
    (data_dir / POINT_FILE).write_text("36.1000,-97.4395\n", encoding="utf-8")
    assert not has_unfinished(data_dir, config.load(data_dir))
    (data_dir / POINT_FILE).write_text("35.2226,-97.4395\n", encoding="utf-8")
    assert has_unfinished(data_dir, config.load(data_dir))


@pytest.mark.parametrize("unreadable", ["bytes", "directory"])
def test_an_unreadable_point_still_finishes_saved_work(data_dir: Path, unreadable: str) -> None:
    # As at load: a point that cannot be read is not a move, so the state is kept and
    # what it holds is finished.
    (data_dir / STATE_FILE).write_text('{"version": 1, "items": {}, "sent": {"x": {}}}', "utf-8")
    if unreadable == "bytes":
        (data_dir / POINT_FILE).write_bytes(b"\xff\xfe\x00")
    else:
        (data_dir / POINT_FILE).mkdir()
    assert has_unfinished(data_dir, config.load(data_dir))


def test_no_recorded_point_is_nothing_to_finish(data_dir: Path) -> None:
    (data_dir / STATE_FILE).write_text('{"version": 1, "items": {}, "sent": {"x": {}}}', "utf-8")
    assert not has_unfinished(data_dir, config.load(data_dir))


@pytest.mark.anyio
async def test_a_poller_retires_only_once_its_state_is_saved(
    data_dir: Path, target: Target, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = poller_for(data_dir, Api(ok(grid_body())), target)
    await first.poll_once()
    await drain(first.sender)
    await first.aclose()
    edited(data_dir, "within_hours = 24", "within_hours = 24\nenabled = false")
    poller = ForecastPoller(
        config.load(data_dir),
        data_dir,
        service=service_for(data_dir),
        client=client(Api(ok(grid_body()))),
        delivery_client=client_for(target),
        sleep=Sleeps(),
        interval=0.01,
    )
    write = poller._write
    disk = {"broken": True}

    def flaky(text: str) -> None:
        if disk["broken"]:
            raise OSError("disk full")
        write(text)

    monkeypatch.setattr(poller, "_write", flaky)
    running = asyncio.create_task(poller.run())
    for _ in range(500):
        await asyncio.sleep(0.01)
        if len(target.bodies) == 2:
            break
    # A few polls more, each failing to save.
    for _ in range(10):
        await asyncio.sleep(0.01)
    # Its ends are sent, but the file still holds them: it keeps trying to save.
    assert [b["transition"] for b in target.bodies] == ["started", "ended"]
    assert not poller.retired
    disk["broken"] = False
    for _ in range(500):
        await asyncio.sleep(0.01)
        if poller.retired:
            break
    assert poller.retired
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    await poller.aclose()
    state = json.loads((data_dir / STATE_FILE).read_text(encoding="utf-8"))
    assert state["outbox"] == [] and state["sent"] == {}


@pytest.mark.anyio
async def test_a_trigger_is_current_only_while_the_forecast_it_reads_is(
    data_dir: Path, target: Target
) -> None:
    (trigger,) = config.load(data_dir).config.triggers
    ticks = [0.0]
    service = Service(
        config.load(data_dir),
        data_dir,
        clock=lambda: NOW,
        monotonic=lambda: ticks[0],
        callback_key=b"k" * 32,
    )
    mild = grid_body([("2026-12-06T01:00:00+00:00/PT14H", 40)])
    poller = poller_for(data_dir, Api(ok(mild)), target, service=service)
    seen = [poller.current(trigger)]
    await poller.poll_once()
    seen.append(poller.current(trigger))
    ticks[0] = 181 * 60.0
    seen.append(poller.current(trigger))
    await poller.aclose()
    assert seen == [False, True, False]


@pytest.mark.anyio
async def test_a_trigger_is_not_current_while_one_of_its_values_cannot_be_read(
    data_dir: Path, target: Target
) -> None:
    (low,) = config.load(data_dir).config.triggers
    assert isinstance(low, NwsForecastTrigger)
    high = low.model_copy(update={"id": "heat", "metric": "max_temperature"})
    settings = config.load(data_dir)
    settings.config.triggers.append(high)
    damaged = grid_body([("2026-12-06T01:00:00+00:00/PT14H", 40), ("not a time", 20)])
    poller = ForecastPoller(
        settings,
        data_dir,
        service=service_for(data_dir),
        client=client(Api(ok(damaged))),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )
    await poller.poll_once()
    # The low that could not be read may be the freeze. The highs were all read.
    seen = (poller.current(low), poller.current(high))
    await poller.aclose()
    assert seen == (False, True)


@pytest.mark.anyio
async def test_the_first_poll_waits_for_the_callbacks_the_broker_kept(
    data_dir: Path, target: Target
) -> None:
    api = Api(ok(grid_body()))
    poller = poller_for(data_dir, api, target)
    asked: list[tuple[str, int]] = []

    async def kept(source: str) -> None:
        asked.append((source, len(api.requests)))
        raise asyncio.CancelledError

    poller.service.kept_callbacks = kept  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        await poller._poll()
    assert asked == [("nws.forecast", 0)]
    await poller.aclose()


@pytest.mark.anyio
async def test_a_stale_forecast_says_what_is_wrong_until_it_is_read_again(
    data_dir: Path, target: Target
) -> None:
    ticks = [0.0]
    service = Service(
        config.load(data_dir),
        data_dir,
        clock=lambda: NOW,
        monotonic=lambda: ticks[0],
        callback_key=b"k" * 32,
    )
    poller = poller_for(data_dir, Api(ok(grid_body())), target, service=service)
    assert poller.trouble is None and not poller.sound
    ticks[0] = 181 * 60.0
    poller._check_staleness()
    assert poller.trouble == (
        "No successful fetch of NWS forecasts for over 180 minutes. Until they are current"
        " again, weather they cover may go unreported."
    )
    assert not poller.sound
    await poller.poll_once()
    poller._check_staleness()
    assert poller.trouble is None and poller.sound
    # A source nothing reads any more has nothing wrong with it either.
    ticks[0] += 181 * 60.0
    poller.retired = True
    poller._check_staleness()
    assert poller.trouble is None and poller.sound
    await poller.aclose()
