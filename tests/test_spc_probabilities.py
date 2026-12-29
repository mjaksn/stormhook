"""The SPC tornado, wind and hail probabilities and their conditional intensity groups.

Built from invented polygons in the shape of live files (seen on 2026-12-04 and
2026-12-05); no test touches the network.
"""

import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest
from test_delivery import TARGET_URL, Sleeps, Target, client_for, drain
from test_mail import Recorder
from test_spc_outlook import LATITUDE, LONGITUDE, NOW, cake, outlook, square

from stormhook import config
from stormhook.__main__ import make_service
from stormhook.delivery import plan
from stormhook.service import Service
from stormhook.sources import spc_outlook
from stormhook.sources.spc_outlook import (
    FetchError,
    NotTogether,
    OutlookItem,
    Probability,
    diff,
    parse_probability,
)
from stormhook.spc_poller import SpcOutlookPoller


def layer(
    label: str,
    dn: int,
    half: float,
    *,
    issue: str = "202612051730",
    expire: str = "202612071200",
    lon: float = LONGITUDE,
) -> dict[str, Any]:
    """Return one layered feature of a probability or intensity file."""
    valid = (datetime.strptime(expire, "%Y%m%d%H%M") - timedelta(days=1)).strftime("%Y%m%d%H%M")
    return {
        "type": "Feature",
        "geometry": {"type": "MultiPolygon", "coordinates": [[square(half, lon=lon)]]},
        "properties": {
            "DN": dn,
            "VALID": valid,
            "EXPIRE": expire,
            "ISSUE": issue,
            "LABEL": label,
            "LABEL2": label,
        },
    }


def chances(
    *percents: int, issue: str = "202612051730", expire: str = "202612071200"
) -> dict[str, Any]:
    """Return a probability file whose nested areas around the point are ``percents``."""
    if not percents:
        return outlook(issue=issue, expire=expire)
    return outlook(
        *(
            layer(f"0.{p:02d}", p, 6.0 - i, issue=issue, expire=expire)
            for i, p in enumerate(percents)
        )
    )


def hatched(
    group: str | None = "CIG1", *, issue: str = "202612051730", expire: str = "202612071200"
) -> dict[str, Any]:
    """Return an intensity file, with ``group`` around the point or none at all."""
    if group is None:
        return outlook(issue=issue, expire=expire)
    return outlook(layer(group, 2, 1.0, issue=issue, expire=expire))


def read(
    probability: dict[str, Any],
    intensity: dict[str, Any],
    hazard: spc_outlook.Hazard = "tornado",
    day: spc_outlook.OutlookDay = 2,
) -> OutlookItem:
    return parse_probability(
        probability, intensity, hazard, day, latitude=LATITUDE, longitude=LONGITUDE
    )


# Reading


def test_the_percent_is_the_highest_area_holding_the_point() -> None:
    item = read(chances(2, 5, 10), hatched())
    assert item.id == "tornado/2026-12-06T12:00Z"
    assert item.product == "tornado"
    assert item.probability == Probability(percent=10, conditional_intensity="CIG1")
    assert item.local_date == date(2026, 12, 6)
    assert item.category is None


def test_outside_every_area_the_percent_is_zero_and_there_is_no_group() -> None:
    item = read(chances(), hatched(None))
    assert item.probability == Probability(percent=0, conditional_intensity=None)
    far = outlook(layer("0.15", 15, 1.0, lon=LONGITUDE + 20))
    assert read(far, hatched(None)).percent == 0


def test_the_label_gives_the_percent_when_the_dn_does_not() -> None:
    body = chances(5, 15)
    for f in body["features"]:
        f["properties"]["DN"] = None
    assert read(body, hatched(None)).percent == 15


@pytest.mark.parametrize("which", ["probability", "intensity"])
@pytest.mark.parametrize("geometry", [None, "absent", {"type": "Point", "coordinates": [0, 0]}])
def test_a_risk_without_an_area_is_refused(which: str, geometry: Any) -> None:
    # A lost area is damage, not a lower risk: reading it as one could end a trigger.
    probability, intensity = chances(2, 5, 10), hatched()
    feature = (probability if which == "probability" else intensity)["features"][-1]
    if geometry == "absent":
        del feature["geometry"]
    else:
        feature["geometry"] = geometry
    with pytest.raises(ValueError, match="risk has no area"):
        read(probability, intensity)


def test_files_from_different_issues_are_not_read_together() -> None:
    with pytest.raises(NotTogether):
        read(chances(5), hatched(issue="202612051930"))


def test_a_hazards_payload_has_a_probability_and_no_category() -> None:
    payload = read(chances(2, 5, 10), hatched()).payload()
    assert payload["probability"] == {"percent": 10, "conditional_intensity": "CIG1"}
    assert "category" not in payload
    assert "previous_category" not in payload
    assert payload["product"] == "tornado"


def test_a_new_percent_or_group_is_an_update() -> None:
    first = read(chances(2, 5), hatched(None))
    held = diff({}, {first.id: first}, now=NOW).tracked
    hatched_now = read(chances(2, 5, issue="202612051930"), hatched(issue="202612051930"))
    second = diff(held, {hatched_now.id: hatched_now}, now=NOW)
    assert [c.transition for c in second.changes] == ["updated"]
    same = read(chances(2, 5, issue="202612052000"), hatched(issue="202612052000"))
    third = diff(second.tracked, {same.id: same}, now=NOW)
    assert third.changes == []


# Planning

CONFIG_TOML = """
[[targets]]
id = "ha-prep"
name = "Home Assistant: prep reminders"

[[triggers]]
id = "tornado-tomorrow"
name = "Ten percent tornado risk tomorrow"
target = "ha-prep"
report = ["started", "updated", "ended"]
source = "spc.outlook"
product = "tornado"
day = "tomorrow"
at_least_percent = 10
require_conditional_intensity = false
"""

SECRETS_TOML = f"""
[location]
latitude = {LATITUDE}
longitude = {LONGITUDE}

[contact]
email = "someone@example.com"

[targets.ha-prep]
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


def edited(data_dir: Path, old: str, new: str) -> config.Settings:
    text = CONFIG_TOML.replace(old, new)
    assert text != CONFIG_TOML
    (data_dir / config.CONFIG_FILE).write_text(text, encoding="utf-8")
    return config.load(data_dir)


def planned(
    settings: config.Settings,
    result: spc_outlook.Diff,
    sent: Any = None,
    *,
    now: datetime = NOW,
    today: date = date(2026, 12, 5),
) -> tuple[list[tuple[str, str, str | None, int]], Any]:
    deliveries, memory = plan(
        result.changes,
        result.tracked,
        sent or {},
        settings.config.triggers,
        source=spc_outlook.SOURCE,
        now=now,
        today=today,
    )
    return [
        (d.transition, d.item.id, d.end_reason, d.item.payload()["probability"]["percent"])
        for d in deliveries
    ], memory


def first(*items: OutlookItem) -> spc_outlook.Diff:
    return diff({}, {i.id: i for i in items}, now=NOW)


def test_a_ten_percent_tornado_risk_tomorrow_starts(data_dir: Path) -> None:
    out, _ = planned(config.load(data_dir), first(read(chances(2, 5, 10), hatched(None))))
    assert out == [("started", "tornado/2026-12-06T12:00Z", None, 10)]


def test_a_lower_percent_does_not_start(data_dir: Path) -> None:
    out, _ = planned(config.load(data_dir), first(read(chances(2, 5), hatched())))
    assert out == []


def test_requiring_a_group_needs_the_point_hatched(data_dir: Path) -> None:
    settings = edited(
        data_dir, "require_conditional_intensity = false", "require_conditional_intensity = true"
    )
    out, _ = planned(settings, first(read(chances(2, 5, 10), hatched(None))))
    assert out == []
    out, _ = planned(settings, first(read(chances(2, 5, 10), hatched())))
    assert out == [("started", "tornado/2026-12-06T12:00Z", None, 10)]


def test_a_lowered_percent_ends_with_forecast_changed(data_dir: Path) -> None:
    settings = config.load(data_dir)
    one = first(read(chances(2, 5, 10), hatched(None)))
    _, memory = planned(settings, one)
    lower = read(chances(2, 5, issue="202612051930"), hatched(None, issue="202612051930"))
    out, memory = planned(settings, diff(one.tracked, {lower.id: lower}, now=NOW), memory)
    assert out == [("ended", lower.id, "forecast_changed", 5)]
    assert memory == {}


def test_other_hazards_and_the_categorical_outlook_are_not_this_triggers(data_dir: Path) -> None:
    wind = read(chances(30), hatched(None), "wind")
    categorical = spc_outlook.parse(cake("ENH"), 2, latitude=LATITUDE, longitude=LONGITUDE)
    out, _ = planned(config.load(data_dir), first(wind, categorical))
    assert out == []


def test_tomorrow_in_the_day_3_file_alone_starts_and_ends_nothing(data_dir: Path) -> None:
    settings = config.load(data_dir)
    started = first(read(chances(2, 5, 10), hatched(None)))
    _, memory = planned(settings, started)
    # 12:30 AM local on the 6th: tomorrow is the 7th, which only the Day 3 file has, and
    # Day 3 has no tornado probability. Nothing starts for the 7th, and the 6th, now
    # today, holds what it had.
    after_midnight = datetime(2026, 12, 6, 6, 30, tzinfo=UTC)
    held = diff(started.tracked, {}, now=after_midnight, ended=started.ended)
    out, memory = planned(settings, held, memory, now=after_midnight, today=date(2026, 12, 6))
    assert out == []
    assert list(memory["tornado-tomorrow"].items) == ["tornado/2026-12-06T12:00Z"]
    # The Day 2 outlook then covers the 7th, at 10 percent: it starts.
    seventh = read(
        chances(2, 5, 10, issue="202612060700", expire="202612081200"),
        hatched(None, issue="202612060700", expire="202612081200"),
    )
    later = datetime(2026, 12, 6, 7, 30, tzinfo=UTC)
    out, _ = planned(
        settings,
        diff(held.tracked, {seventh.id: seventh}, now=later, ended=held.ended),
        memory,
        now=later,
        today=date(2026, 12, 6),
    )
    assert out == [("started", seventh.id, None, 10)]


# The poller


class Spc:
    """A stand-in www.spc.noaa.gov serving every file by name, and /points."""

    def __init__(self, files: dict[str, dict[str, Any]]) -> None:
        """Serve ``files`` by their name in the URL, such as ``day2otlk_torn``."""
        self.files = files
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if request.url.host == "api.weather.gov":
            return httpx2.Response(
                200,
                json={
                    "properties": {
                        "forecastGridData": "https://api.weather.gov/gridpoints/ZZZ/1,2",
                        "timeZone": "America/Chicago",
                    }
                },
            )
        name = request.url.path.rsplit("/", 1)[1].split(".")[0]
        body = self.files[name]
        etag = f'"{name}-{body["features"][0]["properties"]["ISSUE"]}"'
        if request.headers.get("If-None-Match") == etag:
            return httpx2.Response(304)
        return httpx2.Response(200, json=body, headers={"ETag": etag})

    @property
    def names(self) -> list[str]:
        return [
            r.url.path.rsplit("/", 1)[1].split(".")[0]
            for r in self.requests
            if r.url.host == "www.spc.noaa.gov"
        ]


def every_file(**override: dict[str, Any]) -> dict[str, dict[str, Any]]:
    files = {
        "day1otlk_cat": cake("MRGL", issue="202612051630", expire="202612061200"),
        "day2otlk_cat": cake("ENH"),
        "day3otlk_cat": cake("TSTM", issue="202612051930", expire="202612081200"),
    }
    for name in ("torn", "wind", "hail"):
        files[f"day1otlk_{name}"] = chances(2, issue="202612051630", expire="202612061200")
        files[f"day1otlk_cig{name}"] = hatched(None, issue="202612051630", expire="202612061200")
        files[f"day2otlk_{name}"] = chances(2, 5, 10)
        files[f"day2otlk_cig{name}"] = hatched(None)
    files.update(override)
    return files


def poller_for(
    data_dir: Path, spc: Callable[[httpx2.Request], httpx2.Response], target: Target
) -> SpcOutlookPoller:
    service = Service(config.load(data_dir), data_dir, clock=lambda: NOW, callback_key=b"k" * 32)
    return SpcOutlookPoller(
        config.load(data_dir),
        data_dir,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(spc)),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )


@pytest.mark.anyio
async def test_only_the_hazards_a_trigger_reads_are_fetched(data_dir: Path, target: Target) -> None:
    spc = Spc(every_file())
    poller = poller_for(data_dir, spc, target)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    fetched = set(spc.names)
    assert fetched == {
        "day1otlk_cat",
        "day2otlk_cat",
        "day3otlk_cat",
        "day1otlk_torn",
        "day1otlk_cigtorn",
        "day2otlk_torn",
        "day2otlk_cigtorn",
    }
    (sent,) = target.bodies
    assert sent["item"]["id"] == "tornado/2026-12-06T12:00Z"
    assert sent["item"]["probability"] == {"percent": 10, "conditional_intensity": None}
    assert [p.label for p in poller.last_bodies] == [
        "Day 1 categorical",
        "Day 1 tornado",
        "Day 1 tornado intensity",
        "Day 2 categorical",
        "Day 2 tornado",
        "Day 2 tornado intensity",
        "Day 3 categorical",
    ]


@pytest.mark.anyio
async def test_a_hazard_caught_between_writes_keeps_what_it_had(
    data_dir: Path, target: Target
) -> None:
    files = every_file()
    spc = Spc(files)
    poller = poller_for(data_dir, spc, target)
    await poller.poll_once()
    # The probability file is rewritten with a new issue, its intensity file not yet.
    files["day2otlk_torn"] = chances(2, 5, 15, issue="202612051930")
    await poller.poll_once()
    assert poller.items["tornado/2026-12-06T12:00Z"].percent == 10
    # Once both are written, the new issue is read.
    files["day2otlk_cigtorn"] = hatched(None, issue="202612051930")
    await poller.poll_once()
    await poller.aclose()
    assert poller.items["tornado/2026-12-06T12:00Z"].percent == 15


@pytest.mark.anyio
@pytest.mark.parametrize(("percents", "sent"), [((2, 5, 10), ["started"]), ((2, 5), [])])
async def test_a_saved_start_waits_for_its_hazard_to_be_read_again(
    data_dir: Path, target: Target, percents: tuple[int, ...], sent: list[str]
) -> None:
    files = every_file()
    first = poller_for(data_dir, Spc(files), target)
    await first.poll_once()
    # Saved, not yet sent, when stormhook stops.
    assert [d.transition for d in first.sender.pending] == ["started"]
    await first.aclose()
    spc = Spc(files)
    down = {"torn": True}

    def tornado_down(request: httpx2.Request) -> httpx2.Response:
        if down["torn"] and "torn" in request.url.path:
            return httpx2.Response(503)
        return spc(request)

    again = poller_for(data_dir, tornado_down, target)
    await again.poll_once()
    await drain(again.sender)
    # The tornado files could not be read: the saved figures are not news.
    assert target.bodies == []
    down["torn"] = False
    files["day2otlk_torn"] = chances(*percents, issue="202612051930")
    files["day2otlk_cigtorn"] = hatched(None, issue="202612051930")
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    assert [b["transition"] for b in target.bodies] == sent


# What review found


def test_a_label_that_is_no_number_gives_no_percent() -> None:
    body = chances(5)
    body["features"].append(layer("SIGN", 0, 2.0))
    body["features"].append(layer("nan", 0, 2.0))
    assert read(body, hatched(None)).percent == 5


def test_the_log_names_the_group_as_well_as_the_percent() -> None:
    assert read(chances(10), hatched()).describe() == ("SPC tornado outlook 2026-12-06 (10%, CIG1)")


class Failing(Spc):
    """The stand-in, with some files answering 500."""

    def __init__(self, files: dict[str, dict[str, Any]], failing: set[str]) -> None:
        """Answer 500 for the files named in ``failing``."""
        super().__init__(files)
        self.failing = failing

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        name = request.url.path.rsplit("/", 1)[1].split(".")[0]
        if name in self.failing:
            self.requests.append(request)
            return httpx2.Response(500)
        return super().__call__(request)


@pytest.mark.anyio
async def test_a_hazard_that_fails_holds_up_nothing_else(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    files = every_file()
    spc = Failing(files, {"day2otlk_cigtorn"})
    poller = poller_for(data_dir, spc, target)
    await poller.poll_once()
    await poller.aclose()
    # The categorical outlook is read; the tornado hazard is not, and it says so.
    assert "categorical/2026-12-06T12:00Z" in poller.items
    assert "tornado/2026-12-06T12:00Z" not in poller.items
    assert "Could not read the SPC tornado outlook: HTTP 500" in caplog.text
    assert not poller.stale


@pytest.mark.anyio
async def test_a_hazard_that_never_reads_whole_makes_the_source_stale(
    data_dir: Path, target: Target
) -> None:
    ticks = [0.0]
    files = every_file(day2otlk_torn=chances(2, 5, 10, issue="202612051930"))
    service = Service(
        config.load(data_dir),
        data_dir,
        clock=lambda: NOW,
        monotonic=lambda: ticks[0],
        callback_key=b"k" * 32,
    )
    poller = SpcOutlookPoller(
        config.load(data_dir),
        data_dir,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(Spc(files))),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )
    await poller.poll_once()
    assert not poller.stale
    ticks[0] = 121 * 60.0
    await poller.poll_once()
    # Every poll succeeds, but the tornado files never agree: that is stale.
    assert poller.stale
    await poller.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("read_first", [True, False])
async def test_a_stale_hazard_says_when_it_was_last_read(
    data_dir: Path, target: Target, read_first: bool
) -> None:
    # The categorical files read at every poll; the all-clear still says how long the
    # tornado figures went unread, not when the last poll was.
    ticks = [0.0]
    files = every_file()
    spc = Failing(files, set() if read_first else {"day2otlk_cigtorn"})
    service = Service(
        config.load(data_dir),
        data_dir,
        clock=lambda: NOW + timedelta(seconds=ticks[0]),
        monotonic=lambda: ticks[0],
        callback_key=b"k" * 32,
    )
    poller = SpcOutlookPoller(
        config.load(data_dir),
        data_dir,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(spc)),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )
    await poller.poll_once()
    spc.failing.add("day2otlk_cigtorn")
    ticks[0] = 60 * 60.0
    await poller.poll_once()
    ticks[0] = 121 * 60.0
    await poller.poll_once()
    await poller.aclose()
    assert poller.stale
    assert poller.last_success == NOW + timedelta(minutes=121)
    expected = NOW if read_first else None
    assert poller.last_good() == expected
    poller._check_staleness()
    assert poller._stale_after == expected


@pytest.mark.anyio
@pytest.mark.parametrize("read_first", [True, False])
async def test_a_stale_hazard_is_named_in_the_log_and_the_emails(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture, read_first: bool
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    ticks = [0.0]
    recorder = Recorder()
    spc = Failing(every_file(), set() if read_first else {"day2otlk_cigtorn"})
    service = Service(
        config.load(data_dir),
        data_dir,
        clock=lambda: NOW + timedelta(seconds=ticks[0]),
        monotonic=lambda: ticks[0],
        callback_key=b"k" * 32,
        mailer=recorder,
    )
    poller = SpcOutlookPoller(
        config.load(data_dir),
        data_dir,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(spc)),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )
    await poller.poll_once()
    spc.failing.add("day2otlk_cigtorn")
    ticks[0] = 121 * 60.0
    await poller.poll_once()
    poller._check_staleness()
    spc.failing.clear()
    ticks[0] = 126 * 60.0
    await poller.poll_once()
    poller._check_staleness()
    await poller.aclose()
    stale, current = recorder.reported
    # Every poll was a good fetch: what went unread is the one hazard, and it is named.
    assert stale.title == "SPC outlooks are stale"
    assert stale.detail.startswith(
        "The tornado probabilities have not been read for over 120 minutes."
    )
    assert "tornado probabilities have not been read for over 120 minutes" in caplog.text
    assert current.title == "SPC outlooks are current again"
    # The all-clear claims no read: a hazard also stops being overdue when no trigger
    # reads it any more.
    assert current.detail.startswith("No hazard's probabilities are overdue any more.")
    if read_first:
        assert "Everything was last read at 2026-12-05 23:00 UTC" in current.detail
    else:
        assert "Not everything had been read since stormhook started." in current.detail
    for text in (stale.detail, current.detail, caplog.text):
        assert "successful fetch" not in text and "No fetch had succeeded" not in text


WIND_TRIGGER = """
[[triggers]]
id = "wind-tomorrow"
name = "Fifteen percent wind risk tomorrow"
target = "ha-prep"
report = ["started", "updated", "ended"]
source = "spc.outlook"
product = "wind"
day = "tomorrow"
at_least_percent = 15
require_conditional_intensity = false
"""

CATEGORICAL_TRIGGER = """
[[triggers]]
id = "severe-tomorrow"
name = "Enhanced risk or higher tomorrow"
target = "ha-prep"
report = ["started", "updated", "ended"]
source = "spc.outlook"
product = "categorical"
day = "tomorrow"
at_least = "ENH"
"""


def ticking_poller(
    data_dir: Path,
    spc: Spc,
    target: Target,
    ticks: list[float],
    recorder: Recorder,
    more_triggers: str = "",
) -> SpcOutlookPoller:
    """Make a poller whose clocks read ``ticks[0]`` seconds after NOW, mailing ``recorder``."""
    if more_triggers:
        text = CONFIG_TOML + more_triggers
        (data_dir / config.CONFIG_FILE).write_text(text, encoding="utf-8")
    service = Service(
        config.load(data_dir),
        data_dir,
        clock=lambda: NOW + timedelta(seconds=ticks[0]),
        monotonic=lambda: ticks[0],
        callback_key=b"k" * 32,
        mailer=recorder,
    )
    return SpcOutlookPoller(
        config.load(data_dir),
        data_dir,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(spc)),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )


async def at(
    poller: SpcOutlookPoller, ticks: list[float], minute: int, *, fails: bool = False
) -> None:
    """Poll once at ``minute`` after the start, and check staleness as the loop does."""
    ticks[0] = minute * 60.0
    if fails:
        with pytest.raises(FetchError):
            await poller.poll_once()
    else:
        await poller.poll_once()
    poller._check_staleness()


NEUTRAL = "No hazard's probabilities are overdue any more."


@pytest.mark.anyio
async def test_a_second_hazard_gone_stale_while_the_first_still_is_gets_an_email_of_its_own(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    ticks = [0.0]
    recorder = Recorder()
    spc = Failing(every_file(), set())
    poller = ticking_poller(data_dir, spc, target, ticks, recorder, WIND_TRIGGER)
    await at(poller, ticks, 0)
    spc.failing.add("day2otlk_torn")
    await at(poller, ticks, 61)
    spc.failing.add("day2otlk_wind")
    await at(poller, ticks, 121)
    assert len(recorder.reported) == 1
    await at(poller, ticks, 182)
    # Nothing more is unread a minute later, so nothing more is said.
    await at(poller, ticks, 183)
    spc.failing.clear()
    await at(poller, ticks, 190)
    await poller.aclose()
    first, second, current = recorder.reported
    assert first.detail.startswith(
        "The tornado probabilities have not been read for over 120 minutes."
    )
    assert second.title == "SPC outlooks are stale"
    assert second.detail.startswith(
        "The tornado and wind probabilities have not been read for over 120 minutes."
    )
    assert "tornado and wind probabilities have not been read for over 120 minutes" in caplog.text
    # When everything was last read is what it was when the first of them went stale.
    assert current.detail.startswith(f"{NEUTRAL} Everything was last read at 2026-12-05 23:00 UTC")


@pytest.mark.anyio
async def test_what_the_source_says_is_wrong_names_what_is_unread_now(
    data_dir: Path, target: Target
) -> None:
    # Home Assistant's notification is worded from this, and shows what is wrong now.
    ticks = [0.0]
    spc = Failing(every_file(), set())
    poller = ticking_poller(data_dir, spc, target, ticks, Recorder(), WIND_TRIGGER)
    await at(poller, ticks, 0)
    assert poller.trouble is None and poller.sound
    spc.failing.add("day2otlk_torn")
    await at(poller, ticks, 61)
    spc.failing.add("day2otlk_wind")
    await at(poller, ticks, 121)
    assert poller.trouble is not None
    assert poller.trouble.startswith("The tornado probabilities have not been read")
    await at(poller, ticks, 182)
    assert poller.trouble.startswith("The tornado and wind probabilities have not been read")
    spc.failing.discard("day2otlk_torn")
    await at(poller, ticks, 190)
    # One of them is read again. That is no news for an email, but the wording follows.
    assert poller.trouble.startswith("The wind probabilities have not been read")
    assert not poller.sound
    spc.failing.clear()
    await at(poller, ticks, 195)
    assert poller.trouble is None and poller.sound
    await poller.aclose()


@pytest.mark.anyio
async def test_a_hazard_not_read_since_the_start_is_not_known_to_be_fine(
    data_dir: Path, target: Target
) -> None:
    # A notification from before a restart may still be true of it, so it is left alone.
    ticks = [0.0]
    spc = Failing(every_file(), {"day2otlk_torn"})
    poller = ticking_poller(data_dir, spc, target, ticks, Recorder(), WIND_TRIGGER)
    await at(poller, ticks, 0)
    assert poller.last_success is not None
    assert poller.trouble is None and not poller.sound
    spc.failing.clear()
    await at(poller, ticks, 1)
    assert poller.sound
    await poller.aclose()


@pytest.mark.anyio
async def test_the_all_clear_counts_from_the_last_read_before_the_first_hazard_went_stale(
    data_dir: Path, target: Target
) -> None:
    ticks = [0.0]
    recorder = Recorder()
    spc = Failing(every_file(), set())
    hail = WIND_TRIGGER.replace("wind", "hail").replace("Wind", "Hail")
    poller = ticking_poller(data_dir, spc, target, ticks, recorder, WIND_TRIGGER + hail)
    await at(poller, ticks, 0)
    spc.failing.add("day2otlk_torn")
    await at(poller, ticks, 61)
    spc.failing.add("day2otlk_wind")
    await at(poller, ticks, 69)
    spc.failing.add("day2otlk_hail")
    await at(poller, ticks, 121)
    await at(poller, ticks, 182)
    # Tornado is read again before hail goes stale; wind keeps the source stale.
    spc.failing.discard("day2otlk_torn")
    await at(poller, ticks, 185)
    await at(poller, ticks, 190)
    spc.failing.clear()
    await at(poller, ticks, 195)
    await poller.aclose()
    _, second, third, current = recorder.reported
    assert second.detail.startswith(
        "The tornado and wind probabilities have not been read for over 120 minutes."
    )
    assert third.detail.startswith(
        "The wind and hail probabilities have not been read for over 120 minutes."
    )
    # Everything was last read together before tornado first failed, not when what was
    # unread at the third email was last read.
    assert current.detail == (
        f"{NEUTRAL} Everything was last read at 2026-12-05 23:00 UTC, 195 minutes earlier."
    )


@pytest.mark.anyio
async def test_an_outlook_not_fetched_at_all_after_a_hazard_went_stale_is_emailed_too(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    ticks = [0.0]
    recorder = Recorder()
    spc = Failing(every_file(), set())
    poller = ticking_poller(data_dir, spc, target, ticks, recorder)
    await at(poller, ticks, 0)
    spc.failing.add("day2otlk_torn")
    await at(poller, ticks, 121)
    spc.failing.add("day1otlk_cat")
    await at(poller, ticks, 125, fails=True)
    assert len(recorder.reported) == 1
    await at(poller, ticks, 242, fails=True)
    spc.failing.clear()
    await at(poller, ticks, 250)
    await poller.aclose()
    first, second, current = recorder.reported
    assert first.detail.startswith(
        "The tornado probabilities have not been read for over 120 minutes."
    )
    # The wider failure is not left under the narrower one's name.
    assert second.detail.startswith("No successful fetch of SPC outlooks for over 120 minutes.")
    assert "SPC outlooks are stale: no successful fetch for over 120 minutes" in caplog.text
    assert current.detail.startswith(f"{NEUTRAL} Everything was last read at 2026-12-05 23:00 UTC")


@pytest.mark.anyio
async def test_a_hazard_still_unread_once_the_outlook_is_fetched_again_is_named(
    data_dir: Path, target: Target
) -> None:
    ticks = [0.0]
    recorder = Recorder()
    spc = Failing(every_file(), set())
    poller = ticking_poller(data_dir, spc, target, ticks, recorder)
    await at(poller, ticks, 0)
    spc.failing.update({"day1otlk_cat", "day2otlk_torn"})
    await at(poller, ticks, 121, fails=True)
    spc.failing.discard("day1otlk_cat")
    await at(poller, ticks, 130)
    spc.failing.clear()
    await at(poller, ticks, 140)
    await poller.aclose()
    first, second, current = recorder.reported
    assert first.detail.startswith("No successful fetch of SPC outlooks for over 120 minutes.")
    assert second.detail.startswith(
        "The tornado probabilities have not been read for over 120 minutes."
    )
    # A fetch succeeded at minute 130, so the all-clear does not say one succeeded "again".
    assert current.detail.startswith(
        f"{NEUTRAL} Everything was last read at 2026-12-05 23:00 UTC, 140 minutes earlier."
    )


@pytest.mark.anyio
async def test_the_all_clear_claims_no_read_when_the_stale_hazard_is_no_longer_read(
    data_dir: Path, target: Target
) -> None:
    ticks = [0.0]
    recorder = Recorder()
    spc = Failing(every_file(), {"day2otlk_torn"})
    poller = ticking_poller(data_dir, spc, target, ticks, recorder, CATEGORICAL_TRIGGER)
    await at(poller, ticks, 121)
    # The tornado trigger is turned off while its file still fails.
    text = (CONFIG_TOML + CATEGORICAL_TRIGGER).replace(
        "require_conditional_intensity = false", "enabled = false"
    )
    (data_dir / config.CONFIG_FILE).write_text(text, encoding="utf-8")
    poller._settings = config.load(data_dir)
    poller.sender._settings = poller._settings
    await at(poller, ticks, 126)
    await poller.aclose()
    stale, current = recorder.reported
    assert stale.detail.startswith(
        "The tornado probabilities have not been read for over 120 minutes."
    )
    assert current.detail == f"{NEUTRAL} Not everything had been read since stormhook started."
    assert "read again" not in current.detail


@pytest.mark.anyio
async def test_a_hazard_read_again_and_then_unread_again_is_emailed_again(
    data_dir: Path, target: Target
) -> None:
    ticks = [0.0]
    recorder = Recorder()
    spc = Failing(every_file(), set())
    poller = ticking_poller(data_dir, spc, target, ticks, recorder, WIND_TRIGGER)
    await at(poller, ticks, 0)
    spc.failing.update({"day2otlk_torn", "day2otlk_wind"})
    await at(poller, ticks, 121)
    # Wind is read again, which is not news while tornado keeps the source stale.
    spc.failing.discard("day2otlk_wind")
    await at(poller, ticks, 125)
    spc.failing.add("day2otlk_wind")
    await at(poller, ticks, 200)
    assert len(recorder.reported) == 1
    # Then it has gone unread for longer than the limit a second time.
    await at(poller, ticks, 247)
    await at(poller, ticks, 248)
    await poller.aclose()
    first, second = recorder.reported
    for stale in (first, second):
        assert stale.detail.startswith(
            "The tornado and wind probabilities have not been read for over 120 minutes."
        )


@pytest.mark.anyio
async def test_an_outlook_not_fetched_a_second_time_in_one_stale_period_is_emailed_again(
    data_dir: Path, target: Target
) -> None:
    ticks = [0.0]
    recorder = Recorder()
    spc = Failing(every_file(), set())
    poller = ticking_poller(data_dir, spc, target, ticks, recorder)
    await at(poller, ticks, 0)
    spc.failing.update({"day1otlk_cat", "day2otlk_torn"})
    await at(poller, ticks, 121, fails=True)
    # The outlook is fetched again, and only tornado is named as unread.
    spc.failing.discard("day1otlk_cat")
    await at(poller, ticks, 130)
    assert len(recorder.reported) == 2
    # Then nothing is fetched for longer than the limit again: left unsaid, the last
    # email would name the tornado probabilities alone while nothing at all is read.
    spc.failing.add("day1otlk_cat")
    await at(poller, ticks, 135, fails=True)
    await at(poller, ticks, 251, fails=True)
    spc.failing.clear()
    await at(poller, ticks, 255)
    await poller.aclose()
    first, second, third, current = recorder.reported
    assert second.detail.startswith(
        "The tornado probabilities have not been read for over 120 minutes."
    )
    for whole in (first, third):
        assert whole.detail.startswith("No successful fetch of SPC outlooks for over 120 minutes.")
    assert current.detail.startswith(NEUTRAL)


@pytest.mark.anyio
async def test_an_outlook_not_fetched_at_all_names_no_hazard(
    data_dir: Path, target: Target
) -> None:
    ticks = [0.0]
    recorder = Recorder()
    service = Service(
        config.load(data_dir),
        data_dir,
        clock=lambda: NOW,
        monotonic=lambda: ticks[0],
        callback_key=b"k" * 32,
        mailer=recorder,
    )
    spc = Failing(every_file(), {"day1otlk_cat"})
    poller = SpcOutlookPoller(
        config.load(data_dir),
        data_dir,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(spc)),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )
    ticks[0] = 121 * 60.0
    with pytest.raises(FetchError):
        await poller.poll_once()
    poller._check_staleness()
    await poller.aclose()
    # The hazard went unread too, but it is the whole source that was not fetched.
    (stale,) = recorder.reported
    assert stale.detail.startswith("No successful fetch of SPC outlooks for over 120 minutes.")


@pytest.mark.anyio
async def test_a_hazard_no_trigger_reads_any_more_is_forgotten(
    data_dir: Path, target: Target
) -> None:
    spc = Spc(every_file())
    poller = poller_for(data_dir, spc, target)
    await poller.poll_once()
    await drain(poller.sender)
    assert "tornado/2026-12-06T12:00Z" in poller.items
    # The trigger is turned off and its target told; then tornado is no longer fetched.
    poller._settings = edited(data_dir, "require_conditional_intensity = false", "enabled = false")
    poller.sender._settings = poller._settings
    await poller.poll_once()
    await drain(poller.sender)
    assert [(b["transition"], b["item"].get("end_reason")) for b in target.bodies] == [
        ("started", None),
        ("ended", "trigger_changed"),
    ]
    asked = len(spc.names)
    await poller.poll_once()
    await poller.aclose()
    assert all("torn" not in name for name in spc.names[asked:])
    assert all(product == "categorical" for _, product in poller._latest)
    # Its period is still tracked: no file lists it, and it ends at 12Z like any other.
    assert "tornado/2026-12-06T12:00Z" in poller.items


def test_the_service_reads_the_outlook_for_a_probability_trigger_alone(data_dir: Path) -> None:
    service = make_service(config.load(data_dir), data_dir)
    assert service is not None
    assert sorted(s.source for s in service.sources) == ["nws.alerts", "spc.outlook"]
    (poller,) = [s for s in service.sources if isinstance(s, SpcOutlookPoller)]
    assert poller.needed
    edited(data_dir, "require_conditional_intensity = false", "enabled = false")
    service = make_service(config.load(data_dir), data_dir)
    assert service is not None
    assert [s.source for s in service.sources] == ["nws.alerts"]


@pytest.mark.anyio
async def test_a_hazard_is_current_on_its_own_reads_and_not_the_outlooks(
    data_dir: Path, target: Target
) -> None:
    ticks = [0.0]
    settings = edited(
        data_dir,
        "require_conditional_intensity = false\n",
        """require_conditional_intensity = false

[[triggers]]
id = "enhanced"
name = "Enhanced tomorrow"
target = "ha-prep"
report = ["started"]
source = "spc.outlook"
product = "categorical"
day = "tomorrow"
at_least = "ENH"
""",
    )
    tornado, categorical = settings.config.triggers
    service = Service(
        settings, data_dir, clock=lambda: NOW, monotonic=lambda: ticks[0], callback_key=b"k" * 32
    )
    spc = Failing(every_file(), {"day2otlk_cigtorn"})
    poller = SpcOutlookPoller(
        settings,
        data_dir,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(spc)),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )
    seen = []

    def now_current() -> tuple[bool, bool]:
        return poller.current(categorical), poller.current(tornado)

    seen.append(now_current())
    await poller.poll_once()
    # The outlook is read; the tornado files are not, so nothing is known of them yet.
    seen.append(now_current())
    spc.failing.clear()
    await poller.poll_once()
    seen.append(now_current())
    spc.failing.add("day2otlk_cigtorn")
    ticks[0] = 121 * 60.0
    await poller.poll_once()
    # The tornado figures have gone stale; the outlook was read just now.
    seen.append(now_current())
    ticks[0] = 300 * 60.0
    seen.append(now_current())
    await poller.aclose()
    assert seen == [(False, False), (True, False), (True, True), (True, False), (False, False)]


WIND = """require_conditional_intensity = false

[[triggers]]
id = "wind-tomorrow"
name = "Wind tomorrow"
target = "ha-prep"
report = ["started"]
source = "spc.outlook"
product = "wind"
day = "tomorrow"
at_least_percent = 60
"""


@pytest.mark.anyio
async def test_a_hazard_read_halfway_through_a_poll_is_not_current_before_it_is_judged(
    data_dir: Path, target: Target
) -> None:
    # The sensors look between polls and during them. The tornado files, failed at the
    # first poll, are read at the second and put the point at 10%, and the wind files are
    # still to come: until the poll is judged, the trigger has not started.
    settings = edited(data_dir, "require_conditional_intensity = false\n", WIND)
    tornado = settings.config.triggers[0]
    files = Failing(every_file(), {"day2otlk_cigtorn"})
    seen: list[tuple[bool, bool]] = []

    def serve(request: httpx2.Request) -> httpx2.Response:
        if "wind" in request.url.path:
            seen.append((poller.current(tornado), tornado.id in poller.sent))
        return files(request)

    poller = poller_for(data_dir, serve, target)
    await poller.poll_once()
    files.failing.clear()
    await poller.poll_once()
    after = (poller.current(tornado), tornado.id in poller.sent)
    await poller.aclose()
    assert set(seen) == {(False, False)}
    assert after == (True, True)


@pytest.mark.anyio
async def test_a_trigger_on_a_day_no_file_covers_yet_is_not_current(
    data_dir: Path, target: Target
) -> None:
    (trigger,) = config.load(data_dir).config.triggers
    clock = [NOW]
    # Half past midnight at the point, before Day 2 moves on to the new tomorrow.
    midnight = datetime(2026, 12, 6, 6, 30, tzinfo=UTC)
    calm = every_file(day2otlk_torn=chances(), day2otlk_cigtorn=hatched(None))
    seen = []
    for clock[0] in (NOW, midnight):
        service = Service(
            config.load(data_dir), data_dir, clock=lambda: clock[0], callback_key=b"k" * 32
        )
        poller = SpcOutlookPoller(
            config.load(data_dir),
            data_dir,
            service=service,
            client=httpx2.AsyncClient(transport=httpx2.MockTransport(Spc(calm))),
            delivery_client=client_for(target),
            sleep=Sleeps(),
        )
        await poller.poll_once()
        seen.append(poller.current(trigger))
        await poller.aclose()
    assert seen == [True, False]


@pytest.mark.anyio
async def test_a_stale_hazard_read_again_is_not_current_before_it_is_judged(
    data_dir: Path, target: Target
) -> None:
    # Quiet when last judged, then unread for too long. The poll that reads the tornado
    # files again, now at 10%, has the wind files still to come: what the trigger had
    # when it went stale is not what it has now.
    settings = edited(data_dir, "require_conditional_intensity = false\n", WIND)
    tornado = settings.config.triggers[0]
    quiet = every_file(day2otlk_torn=chances(2), day2otlk_cigtorn=hatched(None))
    files = Failing(quiet, set())
    ticks = [0.0]
    seen: list[bool] = []

    def serve(request: httpx2.Request) -> httpx2.Response:
        if "wind" in request.url.path:
            seen.append(poller.current(tornado))
        return files(request)

    service = Service(
        settings,
        data_dir,
        clock=lambda: NOW,
        monotonic=lambda: ticks[0],
        callback_key=b"k" * 32,
    )
    poller = SpcOutlookPoller(
        settings,
        data_dir,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(serve)),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )
    await poller.poll_once()
    before = poller.current(tornado)
    # The outlook itself is read just before the hazard passes the limit, so that the
    # trigger is still among those last shown when it does.
    files.failing.add("day2otlk_torn")
    ticks[0] = 119 * 60.0
    await poller.poll_once()
    ticks[0] = 121 * 60.0
    stale = poller.current(tornado)
    seen.clear()
    files = Failing(every_file(), set())
    await poller.poll_once()
    after = (poller.current(tornado), tornado.id in poller.sent)
    await poller.aclose()
    assert (before, stale) == (True, False)
    assert set(seen) == {False}
    assert after == (True, True)
