"""The SPC categorical outlook: the point test, reading the files, tracking periods.

Every file is built here from invented polygons in the shape of a live one (seen on
2026-12-04), served through httpx2's MockTransport. No test touches the network.
"""

import json
import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest
from test_delivery import HOOK_ID, TARGET_URL, Sleeps, Target, client_for, drain

from stormhook import config, spc_poller
from stormhook.__main__ import make_service
from stormhook.delivery import plan
from stormhook.geometry import contains
from stormhook.service import Service
from stormhook.sources import spc_outlook
from stormhook.sources.spc_outlook import (
    Category,
    Change,
    FetchError,
    OutlookItem,
    diff,
    newest,
    parse,
)
from stormhook.spc_poller import POINT_FILE, STATE_FILE, OutlookRead, SpcOutlookPoller

LATITUDE, LONGITUDE = 35.2226, -97.4395
CONTACT = "someone@example.com"
# 5 PM CST on Saturday, December 5: today is the 5th, tomorrow the 6th.
NOW = datetime(2026, 12, 5, 23, 0, tzinfo=UTC)


def square(half: float, lon: float = LONGITUDE, lat: float = LATITUDE) -> list[list[float]]:
    """Return a clockwise ring around a point, as SPC winds its outer rings."""
    return [
        [lon - half, lat - half],
        [lon - half, lat + half],
        [lon + half, lat + half],
        [lon + half, lat - half],
        [lon - half, lat - half],
    ]


# Geometry


def test_a_point_inside_a_ring_is_inside_whichever_way_it_winds() -> None:
    ring = square(1)
    assert contains({"type": "Polygon", "coordinates": [ring]}, LONGITUDE, LATITUDE)
    assert contains({"type": "Polygon", "coordinates": [ring[::-1]]}, LONGITUDE, LATITUDE)
    assert not contains({"type": "Polygon", "coordinates": [ring]}, LONGITUDE + 2, LATITUDE)


def test_a_hole_takes_the_point_out_again() -> None:
    donut = {"type": "Polygon", "coordinates": [square(2), square(0.5)]}
    assert not contains(donut, LONGITUDE, LATITUDE)
    assert contains(donut, LONGITUDE + 1, LATITUDE)


def test_any_part_of_a_multipolygon_or_collection_counts() -> None:
    far = square(0.5, lon=LONGITUDE + 10)
    multi = {"type": "MultiPolygon", "coordinates": [[far], [square(0.5)]]}
    assert contains(multi, LONGITUDE, LATITUDE)
    collection = {"type": "GeometryCollection", "geometries": [multi]}
    assert contains(collection, LONGITUDE, LATITUDE)
    assert not contains({"type": "GeometryCollection", "geometries": []}, LONGITUDE, LATITUDE)
    assert not contains(None, LONGITUDE, LATITUDE)


def test_coordinates_that_cannot_be_read_are_an_error() -> None:
    with pytest.raises(ValueError, match="cannot read"):
        contains({"type": "Polygon", "coordinates": [[["a"]]]}, LONGITUDE, LATITUDE)


# Reading


def feature(
    label: str,
    dn: int,
    half: float,
    *,
    issue: str = "202612051730",
    expire: str = "202612071200",
    lon: float = LONGITUDE,
) -> dict[str, Any]:
    """Return one layered feature, as SPC's files hold them."""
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


def outlook(
    *features: dict[str, Any], issue: str = "202612051730", expire: str = "202612071200"
) -> dict[str, Any]:
    """Return a categorical file; with no features, the empty product's one feature."""
    if not features:
        valid = (datetime.strptime(expire, "%Y%m%d%H%M") - timedelta(days=1)).strftime("%Y%m%d%H%M")
        features = (
            {
                "type": "Feature",
                "geometry": {"type": "GeometryCollection", "geometries": []},
                "properties": {
                    "DN": 0,
                    "VALID": valid,
                    "EXPIRE": expire,
                    "ISSUE": issue,
                    "LABEL": "",
                    "LABEL2": "",
                },
            },
        )
    return {"type": "FeatureCollection", "features": list(features)}


def cake(
    top: str = "ENH", *, issue: str = "202612051730", expire: str = "202612071200"
) -> dict[str, Any]:
    """Return a wedding cake up to ``top`` around the point."""
    layers = ["TSTM", "MRGL", "SLGT", "ENH"]
    dn = {"TSTM": 2, "MRGL": 3, "SLGT": 4, "ENH": 5}
    upto = [(lb, dn[lb], 8.0 - 2 * i) for i, lb in enumerate(layers[: layers.index(top) + 1])]
    return outlook(*(feature(lb, dn, h, issue=issue, expire=expire) for lb, dn, h in upto))


def read(body: dict[str, Any], day: spc_outlook.OutlookDay = 2) -> OutlookItem:
    return parse(body, day, latitude=LATITUDE, longitude=LONGITUDE)


def test_the_category_is_the_highest_layer_holding_the_point() -> None:
    item = read(cake("ENH"))
    assert item.category == Category(label="ENH", level=3, name="Enhanced Risk")
    assert item.id == "categorical/2026-12-06T12:00Z"
    assert item.valid_from == datetime(2026, 12, 6, 12, tzinfo=UTC)
    assert item.valid_to == datetime(2026, 12, 7, 12, tzinfo=UTC)
    assert item.local_date == date(2026, 12, 6)
    assert item.issued_at == datetime(2026, 12, 5, 17, 30, tzinfo=UTC)
    assert item.outlook_day == 2
    assert item.url == "https://www.spc.noaa.gov/products/outlook/day2otlk.html"


def test_a_point_outside_every_area_has_no_category() -> None:
    far = outlook(feature("SLGT", 4, 1.0, lon=LONGITUDE + 20))
    assert read(far).category is None
    assert read(outlook()).category is None


def test_the_dn_names_the_category_when_the_label_does_not() -> None:
    body = cake("SLGT")
    for f in body["features"]:
        f["properties"]["LABEL"] = None
    assert read(body).category is not None
    assert read(body).level == 2


def test_features_that_disagree_on_their_times_are_refused() -> None:
    body = outlook(feature("TSTM", 2, 8.0), feature("MRGL", 3, 4.0, issue="202612051930"))
    with pytest.raises(ValueError, match="disagree"):
        read(body)


def test_of_two_copies_of_a_period_the_later_issue_wins() -> None:
    day2 = read(cake("SLGT", issue="202612051730"), 2)
    day1 = read(cake("ENH", issue="202612060600"), 1)
    assert newest([day2, day1]) == {day1.id: day1}


def test_the_payload_is_the_documented_shape() -> None:
    item = read(cake("ENH")).model_copy(update={"previous_category": Category.of("SLGT")})
    assert item.payload() == {
        "source": "spc.outlook",
        "id": "categorical/2026-12-06T12:00Z",
        "product": "categorical",
        "local_date": "2026-12-06",
        "valid_from": "2026-12-06T12:00:00Z",
        "valid_to": "2026-12-07T12:00:00Z",
        "outlook_day": 2,
        "issued_at": "2026-12-05T17:30:00Z",
        "category": {"label": "ENH", "level": 3, "name": "Enhanced Risk"},
        "previous_category": {"label": "SLGT", "level": 2, "name": "Slight Risk"},
        "url": "https://www.spc.noaa.gov/products/outlook/day2otlk.html",
    }


# Tracking


def test_a_new_period_starts_and_a_new_category_updates() -> None:
    slight = read(cake("SLGT"))
    first = diff({}, {slight.id: slight}, now=NOW)
    assert [c.transition for c in first.changes] == ["started"]
    enh = read(cake("ENH", issue="202612051930"))
    second = diff(first.tracked, {enh.id: enh}, now=NOW)
    (change,) = second.changes
    assert change.transition == "updated"
    assert change.item.previous_category == Category.of("SLGT")
    assert change.before == slight
    # A newer issue with the same category changes nothing, and keeps what it was before.
    again = read(cake("ENH", issue="202612052000"))
    third = diff(second.tracked, {again.id: again}, now=NOW)
    assert third.changes == []
    assert third.tracked[again.id].previous_category == Category.of("SLGT")
    assert third.tracked[again.id].issued_at == again.issued_at


def test_an_older_issue_from_a_cache_that_is_behind_is_ignored() -> None:
    enh = read(cake("ENH", issue="202612051930"))
    first = diff({}, {enh.id: enh}, now=NOW)
    old = read(cake("SLGT", issue="202612051730"))
    second = diff(first.tracked, {old.id: old}, now=NOW)
    assert second.changes == []
    assert second.tracked[enh.id] == enh


def test_a_period_ends_at_12z_and_is_not_started_again() -> None:
    item = read(cake("ENH"))
    first = diff({}, {item.id: item}, now=NOW)
    over = datetime(2026, 12, 7, 12, tzinfo=UTC)
    second = diff(first.tracked, {item.id: item}, now=over, ended=first.ended)
    assert [(c.transition, c.end_reason) for c in second.changes] == [("ended", "expired")]
    later = over + timedelta(minutes=5)
    third = diff(second.tracked, {item.id: item}, now=later, ended=second.ended)
    assert third.changes == []


# Planning

CONFIG_TOML = """
[[targets]]
id = "ha-prep"
name = "Home Assistant: prep reminders"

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

SECRETS_TOML = f"""
[location]
latitude = {LATITUDE}
longitude = {LONGITUDE}

[contact]
email = "{CONTACT}"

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
    changes: list[Change],
    tracked: dict[str, OutlookItem],
    sent: Any = None,
    *,
    now: datetime = NOW,
    today: date = date(2026, 12, 5),
) -> tuple[list[tuple[str, str, str | None, str | None]], Any]:
    deliveries, memory = plan(
        changes,
        tracked,
        sent or {},
        settings.config.triggers,
        source=spc_outlook.SOURCE,
        now=now,
        today=today,
    )
    return [
        (
            d.transition,
            d.item.id,
            d.end_reason,
            (d.item.payload()["category"] or {}).get("label"),
        )
        for d in deliveries
    ], memory


def tracked_of(*items: OutlookItem) -> spc_outlook.Diff:
    return diff({}, {i.id: i for i in items}, now=NOW)


def test_tomorrows_enhanced_risk_starts(data_dir: Path) -> None:
    result = tracked_of(read(cake("ENH")))
    out, _ = planned(config.load(data_dir), result.changes, result.tracked)
    assert out == [("started", "categorical/2026-12-06T12:00Z", None, "ENH")]


def test_a_lower_category_or_another_day_does_not_start(data_dir: Path) -> None:
    result = tracked_of(read(cake("SLGT")), read(cake("ENH", expire="202612081200"), 3))
    out, _ = planned(config.load(data_dir), result.changes, result.tracked)
    assert out == []


def test_an_upgrade_updates_and_a_downgrade_ends_with_forecast_changed(data_dir: Path) -> None:
    settings = config.load(data_dir)
    first = tracked_of(read(cake("ENH")))
    _, memory = planned(settings, first.changes, first.tracked)
    mdt = read(cake("ENH", issue="202612051930")).model_copy(
        update={"category": Category.of("MDT")}
    )
    second = diff(first.tracked, {mdt.id: mdt}, now=NOW)
    out, memory = planned(settings, second.changes, second.tracked, memory)
    assert out == [("updated", mdt.id, None, "MDT")]
    slight = read(cake("SLGT", issue="202612052000"))
    third = diff(second.tracked, {slight.id: slight}, now=NOW)
    out, memory = planned(settings, third.changes, third.tracked, memory)
    assert out == [("ended", slight.id, "forecast_changed", "SLGT")]
    assert memory == {}


def test_a_trigger_pointed_elsewhere_after_midnight_starts_its_period_there(
    data_dir: Path,
) -> None:
    settings = config.load(data_dir)
    first = tracked_of(read(cake("ENH")))
    _, memory = planned(settings, first.changes, first.tracked)
    # After local midnight the period is today's, and the trigger still follows it.
    after_midnight = datetime(2026, 12, 6, 7, tzinfo=UTC)
    second = diff(first.tracked, {}, now=after_midnight, ended=first.ended)
    text = CONFIG_TOML.replace('target = "ha-prep"', 'target = "ha-other"')
    text += '\n[[targets]]\nid = "ha-other"\nname = "Home Assistant: another automation"\n'
    (data_dir / config.CONFIG_FILE).write_text(text, encoding="utf-8")
    moved = config.load(data_dir).config.triggers
    deliveries, there = plan(
        second.changes,
        second.tracked,
        memory,
        moved,
        source=spc_outlook.SOURCE,
        now=after_midnight,
        today=date(2026, 12, 6),
    )
    assert [(d.transition, d.target, d.end_reason) for d in deliveries] == [
        ("ended", "ha-prep", "trigger_changed"),
        ("started", "ha-other", None),
    ]
    # It is held there to the day it started under, so the next poll neither ends it
    # for being today's by now nor starts it again.
    (held,) = [opened for memo in there.values() for opened in memo.items.values()]
    assert (held.target, held.day) == ("ha-other", "tomorrow")
    assert deliveries[1].day == "tomorrow"
    quiet, kept = plan(
        [],
        second.tracked,
        there,
        moved,
        source=spc_outlook.SOURCE,
        now=after_midnight,
        today=date(2026, 12, 6),
    )
    assert quiet == [] and kept == there
    # A trigger added then starts nothing: the period is no longer tomorrow's.
    added, _ = plan(
        second.changes,
        second.tracked,
        {},
        moved,
        source=spc_outlook.SOURCE,
        now=after_midnight,
        today=date(2026, 12, 6),
    )
    assert added == []


def test_tomorrows_risk_does_not_end_at_midnight_when_it_becomes_today(data_dir: Path) -> None:
    settings = config.load(data_dir)
    first = tracked_of(read(cake("ENH")))
    _, memory = planned(settings, first.changes, first.tracked)
    after_midnight = datetime(2026, 12, 6, 7, tzinfo=UTC)
    second = diff(first.tracked, {}, now=after_midnight, ended=first.ended)
    out, memory = planned(
        settings,
        second.changes,
        second.tracked,
        memory,
        now=after_midnight,
        today=date(2026, 12, 6),
    )
    assert out == []
    assert "categorical/2026-12-06T12:00Z" in memory["severe-tomorrow"].items
    over = datetime(2026, 12, 7, 12, tzinfo=UTC)
    third = diff(second.tracked, {}, now=over, ended=second.ended)
    out, _ = planned(
        settings, third.changes, third.tracked, memory, now=over, today=date(2026, 12, 7)
    )
    assert out == [("ended", "categorical/2026-12-06T12:00Z", "expired", "ENH")]


def test_a_today_trigger_watches_todays_period(data_dir: Path) -> None:
    settings = edited(data_dir, 'day = "tomorrow"', 'day = "today"')
    today = read(cake("ENH", expire="202612061200"), 1)
    result = tracked_of(today, read(cake("ENH")))
    out, _ = planned(settings, result.changes, result.tracked)
    assert out == [("started", today.id, None, "ENH")]


def test_a_raised_threshold_ends_with_trigger_changed(data_dir: Path) -> None:
    first = tracked_of(read(cake("ENH")))
    _, memory = planned(config.load(data_dir), first.changes, first.tracked)
    settings = edited(data_dir, 'at_least = "ENH"', 'at_least = "MDT"')
    again = diff(first.tracked, {}, now=NOW, ended=first.ended)
    out, _ = planned(settings, again.changes, again.tracked, memory)
    assert out == [("ended", "categorical/2026-12-06T12:00Z", "trigger_changed", "ENH")]


# The poller


def client(handler: Callable[[httpx2.Request], httpx2.Response]) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))


class Spc:
    """A stand-in for www.spc.noaa.gov and the NWS API's /points."""

    def __init__(self, files: dict[int, dict[str, Any]]) -> None:
        """Serve ``files`` by day, with an ETag each, and 304 for a matching one."""
        self.files = files
        self.requests: list[httpx2.Request] = []
        self.fail: set[int] = set()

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
        day = int(request.url.path.split("/day")[1][0])
        if day in self.fail:
            return httpx2.Response(503)
        etag = f'"v{day}-{self.files[day]["features"][0]["properties"]["ISSUE"]}"'
        if request.headers.get("If-None-Match") == etag:
            return httpx2.Response(304)
        return httpx2.Response(200, json=self.files[day], headers={"ETag": etag})


def files(day2: dict[str, Any] | None = None) -> dict[int, dict[str, Any]]:
    return {
        1: cake("MRGL", issue="202612051630", expire="202612061200"),
        2: day2 or cake("ENH"),
        3: cake("TSTM", issue="202612051930", expire="202612081200"),
    }


def poller_for(
    data_dir: Path, spc: Spc, target: Target, now: Callable[[], datetime] = lambda: NOW
) -> SpcOutlookPoller:
    service = Service(config.load(data_dir), data_dir, clock=now, callback_key=b"k" * 32)
    return SpcOutlookPoller(
        config.load(data_dir),
        data_dir,
        service=service,
        client=client(spc),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )


@pytest.mark.anyio
async def test_a_poll_delivers_tomorrows_risk(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    spc = Spc(files())
    poller = poller_for(data_dir, spc, target)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    (sent,) = target.bodies
    assert sent["transition"] == "started"
    assert sent["item"]["category"]["label"] == "ENH"
    assert sent["item"]["local_date"] == "2026-12-06"
    assert len(poller.items) == 3
    # The contact address goes to the NWS API only, never to the SPC.
    for request in spc.requests:
        if request.url.host == "www.spc.noaa.gov":
            assert CONTACT not in request.headers["User-Agent"]
    state = (data_dir / STATE_FILE).read_text(encoding="utf-8")
    for secret in ("35.2226", "-97.4395", CONTACT, HOOK_ID, "ZZZ"):
        assert secret not in state
        assert secret not in caplog.text
    assert (data_dir / POINT_FILE).read_text(encoding="utf-8").strip() == "35.2226,-97.4395"


@pytest.mark.anyio
async def test_unchanged_files_are_asked_for_with_their_etag(
    data_dir: Path, target: Target
) -> None:
    spc = Spc(files())
    poller = poller_for(data_dir, spc, target)
    await poller.poll_once()
    changes = await poller.poll_once()
    await poller.aclose()
    assert changes == []
    second = [r for r in spc.requests[4:] if r.url.host == "www.spc.noaa.gov"]
    assert len(second) == 3
    assert all(r.headers.get("If-None-Match") for r in second)
    # The time zone is looked up once a day, not every poll.
    assert sum(r.url.host == "api.weather.gov" for r in spc.requests) == 1


@pytest.mark.anyio
async def test_the_outlook_poller_keeps_its_last_read(data_dir: Path, target: Target) -> None:
    # Day 1 holds a Moderate area far from the point, above the Marginal one at it.
    issue, expire = "202612051630", "202612061200"
    day1 = outlook(
        feature("MRGL", 3, 8.0, issue=issue, expire=expire),
        feature("MDT", 6, 1.0, issue=issue, expire=expire, lon=LONGITUDE + 20),
    )
    spc = Spc({**files(), 1: day1})
    poller = poller_for(data_dir, spc, target)
    assert poller.last_read is None
    await poller.poll_once()
    first = poller.last_read
    assert first == OutlookRead(
        files=3,
        changed=3,
        highest={1: "MDT", 2: "ENH", 3: "TSTM"},
    )
    await poller.poll_once()
    assert first is not None
    assert poller.last_read == OutlookRead(files=3, changed=0, highest=first.highest)
    kept = poller.last_read
    spc.fail.add(3)
    with pytest.raises(FetchError):
        await poller.poll_once()
    await poller.aclose()
    assert poller.last_read == kept


@pytest.mark.anyio
async def test_the_outlook_poller_keeps_each_file_held(data_dir: Path, target: Target) -> None:
    clock = [NOW]
    spc = Spc(files())
    poller = poller_for(data_dir, spc, target, now=lambda: clock[0])
    assert not poller.last_bodies
    await poller.poll_once()
    parts = poller.last_bodies
    assert [(p.label, p.fetched_at) for p in parts] == [
        ("Day 1 categorical", NOW),
        ("Day 2 categorical", NOW),
        ("Day 3 categorical", NOW),
    ]
    assert json.loads(parts[0].text) == spc.files[1]
    # Every file answers 304: each part keeps the time of its 200.
    clock[0] = NOW + timedelta(minutes=5)
    await poller.poll_once()
    assert poller.last_bodies == parts
    spc.fail.add(3)
    with pytest.raises(FetchError):
        await poller.poll_once()
    await poller.aclose()
    assert poller.last_bodies == parts


@pytest.mark.anyio
async def test_a_file_that_fails_fails_the_poll_and_changes_nothing(
    data_dir: Path, target: Target
) -> None:
    spc = Spc(files())
    poller = poller_for(data_dir, spc, target)
    await poller.poll_once()
    await drain(poller.sender)
    held = dict(poller.items)
    # Tomorrow is lowered while the Day 3 file fails: none of that poll is kept.
    spc.files[2] = cake("SLGT", issue="202612051930")
    spc.fail.add(3)
    with pytest.raises(FetchError, match="HTTP 503"):
        await poller.poll_once()
    await drain(poller.sender)
    assert poller.items == held
    assert [b["transition"] for b in target.bodies] == ["started"]
    # Once the file answers, the downgrade is read.
    spc.fail.clear()
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    assert [(b["transition"], b["item"].get("end_reason")) for b in target.bodies] == [
        ("started", None),
        ("ended", "forecast_changed"),
    ]


@pytest.mark.anyio
async def test_a_restart_remembers_what_was_started(data_dir: Path, target: Target) -> None:
    first = poller_for(data_dir, Spc(files()), target)
    await first.poll_once()
    await drain(first.sender)
    await first.aclose()
    again = poller_for(data_dir, Spc(files()), target)
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    assert [b["transition"] for b in target.bodies] == ["started"]


def test_the_service_reads_the_outlook_only_while_a_trigger_does(data_dir: Path) -> None:
    service = make_service(config.load(data_dir), data_dir)
    assert service is not None
    assert sorted(s.source for s in service.sources) == ["nws.alerts", "spc.outlook"]
    edited(data_dir, 'at_least = "ENH"', 'at_least = "ENH"\nenabled = false')
    service = make_service(config.load(data_dir), data_dir)
    assert service is not None
    assert [s.source for s in service.sources] == ["nws.alerts"]


@pytest.mark.anyio
async def test_a_trigger_disabled_while_stopped_still_ends_what_it_started(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(data_dir, Spc(files()), target)
    await first.poll_once()
    await drain(first.sender)
    await first.aclose()
    edited(data_dir, 'at_least = "ENH"', 'at_least = "ENH"\nenabled = false')
    # No trigger reads the outlook now, but its state file holds a start to end.
    service = make_service(config.load(data_dir), data_dir)
    assert service is not None
    assert sorted(s.source for s in service.sources) == ["nws.alerts", "spc.outlook"]
    again = poller_for(data_dir, Spc(files()), target)
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    assert [(b["transition"], b["item"].get("end_reason")) for b in target.bodies] == [
        ("started", None),
        ("ended", "trigger_changed"),
    ]
    assert not again.needed


def test_the_day_after_tomorrow_starts_at_midnight_when_it_becomes_tomorrow(
    data_dir: Path,
) -> None:
    settings = config.load(data_dir)
    # Enhanced for the period two days out, in the Day 3 file: not tomorrow's yet.
    period = read(cake("ENH", issue="202612051930", expire="202612081200"), 3)
    first = tracked_of(period)
    out, memory = planned(settings, first.changes, first.tracked)
    assert out == []
    # Local midnight passes and no file changes: the period is tomorrow's now.
    after_midnight = datetime(2026, 12, 6, 7, tzinfo=UTC)
    second = diff(first.tracked, {}, now=after_midnight, ended=first.ended)
    out, _ = planned(
        settings,
        second.changes,
        second.tracked,
        memory,
        now=after_midnight,
        today=date(2026, 12, 6),
    )
    assert out == [("started", period.id, None, "ENH")]


# What review found


def test_a_trigger_moved_to_another_day_ends_the_old_day_and_starts_the_new(
    data_dir: Path,
) -> None:
    tomorrow = read(cake("ENH"))
    after = read(cake("ENH", issue="202612051930", expire="202612081200"), 3)
    first = tracked_of(tomorrow, after)
    out, memory = planned(config.load(data_dir), first.changes, first.tracked)
    assert out == [("started", tomorrow.id, None, "ENH")]
    settings = edited(data_dir, 'day = "tomorrow"', 'day = "day_after_tomorrow"')
    again = diff(first.tracked, {}, now=NOW, ended=first.ended)
    out, memory = planned(settings, again.changes, again.tracked, memory)
    assert out == [
        ("ended", tomorrow.id, "trigger_changed", "ENH"),
        ("started", after.id, None, "ENH"),
    ]
    assert set(memory["severe-tomorrow"].items) == {after.id}


@pytest.mark.anyio
async def test_a_saved_start_for_a_day_the_trigger_left_is_dropped(
    data_dir: Path, target: Target
) -> None:
    edited(data_dir, 'report = ["started", "updated", "ended"]', 'report = ["started"]')
    first = poller_for(data_dir, Spc(files()), target)
    await first.poll_once()
    # Saved, not yet sent, when stormhook stops.
    assert [d.transition for d in first.sender.pending] == ["started"]
    await first.aclose()
    text = (data_dir / config.CONFIG_FILE).read_text(encoding="utf-8")
    (data_dir / config.CONFIG_FILE).write_text(
        text.replace('day = "tomorrow"', 'day = "today"'), encoding="utf-8"
    )
    again = poller_for(data_dir, Spc(files()), target)
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    # Today is only Marginal, and tomorrow is no longer watched.
    assert target.bodies == []


@pytest.mark.parametrize(
    "geometry",
    [
        None,
        "absent",
        {"type": "Point", "coordinates": [0, 0]},
        # The right kind, with nothing in it.
        {"type": "Polygon", "coordinates": []},
        {"type": "MultiPolygon", "coordinates": []},
        {"type": "MultiPolygon", "coordinates": [[[]]]},
        {"type": "GeometryCollection", "geometries": []},
        # One polygon kept, away from the point, and one lost.
        {"type": "MultiPolygon", "coordinates": [[square(1.0, lon=LONGITUDE + 30)], []]},
        # A ring too short to hold anything.
        {
            "type": "Polygon",
            "coordinates": [[[LONGITUDE - 1, LATITUDE], [LONGITUDE + 1, LATITUDE]]],
        },
        # Closed, but with only two corners.
        {
            "type": "Polygon",
            "coordinates": [
                [
                    [LONGITUDE - 1, LATITUDE - 1],
                    [LONGITUDE + 1, LATITUDE + 1],
                    [LONGITUDE - 1, LATITUDE - 1],
                ]
            ],
        },
        # A longer ring cut short: four positions, but it no longer ends where it began.
        {
            "type": "Polygon",
            "coordinates": [
                [
                    [LONGITUDE - 1, LATITUDE - 1],
                    [LONGITUDE + 1, LATITUDE - 1],
                    [LONGITUDE + 1, LATITUDE + 1],
                    [LONGITUDE, LATITUDE + 2],
                ]
            ],
        },
    ],
)
def test_a_known_category_without_an_area_is_refused(geometry: Any) -> None:
    body = cake("ENH")
    top = body["features"][-1]
    if geometry == "absent":
        del top["geometry"]
    else:
        top["geometry"] = geometry
    with pytest.raises(ValueError, match="risk has no area"):
        read(body)


# A LABEL and a DN that between them name no category at all.
UNREADABLE = [(None, "5"), ("", None), ("absent", "absent"), (5, 5.0), (None, True)]


def unnamed(body: dict[str, Any], label: Any, dn: Any) -> dict[str, Any]:
    """Return ``body`` with its top layer's LABEL and DN replaced, or taken away."""
    properties = body["features"][-1]["properties"]
    for name, value in (("LABEL", label), ("DN", dn)):
        if value == "absent":
            del properties[name]
        else:
            properties[name] = value
    return body


@pytest.mark.parametrize(("label", "dn"), UNREADABLE)
def test_an_area_whose_category_cannot_be_read_is_refused(label: Any, dn: Any) -> None:
    with pytest.raises(ValueError, match="category could not be read"):
        read(unnamed(cake("ENH"), label, dn))


@pytest.mark.parametrize(("label", "dn"), [("NEW", "x"), (None, 7), ("NEW", 7), ("", 0)])
def test_a_category_that_is_read_but_not_known_is_left_out(label: Any, dn: Any) -> None:
    # As one the SPC adds later would be: the layers stormhook knows still read.
    assert read(unnamed(cake("ENH"), label, dn)).category == Category(
        label="SLGT", level=2, name="Slight Risk"
    )


@pytest.mark.anyio
async def test_an_unreadable_category_keeps_what_was_started(
    data_dir: Path, target: Target
) -> None:
    spc = Spc(files())
    poller = poller_for(data_dir, spc, target)
    await poller.poll_once()
    spc.files[2] = unnamed(cake("ENH", issue="202612051930"), None, "5")
    with pytest.raises(FetchError, match="category could not be read"):
        await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    # Not taken for a downgrade to Slight: the risk stays started, and no end goes.
    assert [b["transition"] for b in target.bodies] == ["started"]
    assert any(i.level == 3 for i in poller.items.values())


@pytest.mark.anyio
@pytest.mark.parametrize("geometry", [None, {"type": "MultiPolygon", "coordinates": []}])
async def test_a_damaged_area_keeps_what_was_started(
    data_dir: Path, target: Target, geometry: Any
) -> None:
    spc = Spc(files())
    poller = poller_for(data_dir, spc, target)
    await poller.poll_once()
    damaged = cake("ENH", issue="202612051930")
    damaged["features"][-1]["geometry"] = geometry
    spc.files[2] = damaged
    with pytest.raises(FetchError, match="Day 2 ENH risk has no area"):
        await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    # Not taken for a downgrade: the risk stays started, and no end goes.
    assert [b["transition"] for b in target.bodies] == ["started"]
    assert any(i.level == 3 for i in poller.items.values())


@pytest.mark.anyio
async def test_a_failed_time_zone_lookup_keeps_the_zone_known(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    spc = Spc(files())
    poller = poller_for(data_dir, spc, target)
    await poller.poll_once()
    down = spc.__call__

    def nws_down(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "api.weather.gov":
            return httpx2.Response(503)
        return down(request)

    poller.client = client(nws_down)
    poller._looked_up -= spc_poller.LOOKUP_SECONDS + 1
    await poller.poll_once()
    await poller.aclose()
    assert poller.today(NOW) == date(2026, 12, 5)
    assert "keeping the one known" in caplog.text


@pytest.mark.anyio
async def test_a_start_for_a_period_that_left_the_files_still_goes(
    data_dir: Path, target: Target
) -> None:
    edited(data_dir, 'day = "tomorrow"', 'day = "today"')
    # Day 1 now holds tomorrow's period; today's has left every file but runs to 12Z.
    today = read(cake("ENH", expire="202612061200"), 1)
    spc = Spc(
        {
            1: cake("SLGT", issue="202612060600"),
            2: cake("TSTM"),
            3: cake("TSTM", expire="202612081200"),
        }
    )
    poller = poller_for(data_dir, spc, target)
    poller.items = {today.id: today}
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    assert [(b["transition"], b["item"]["id"]) for b in target.bodies] == [("started", today.id)]
