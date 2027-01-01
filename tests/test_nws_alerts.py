import asyncio
import email.utils
import errno
import json
import logging
import os
import re
import sys
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient

from stormhook import config, storage
from stormhook.app import create_app
from stormhook.poller import (
    DEADLINE_SECONDS,
    POINT_FILE,
    POLL_SECONDS,
    STATE_FILE,
    AlertsPoller,
    AlertsRead,
)
from stormhook.sources import nws_alerts
from stormhook.sources.nws_alerts import AlertItem, FetchError, parse
from stormhook.tracking import GIVE_UP_MISSES, Change, diff

# Invented throughout. The shape follows a live api.weather.gov response from
# 2026-12-05; every place, polygon and text here is made up.
LATITUDE, LONGITUDE = 35.2226, -97.4395
CONTACT = "someone@example.com"
NOW = datetime(2026, 12, 5, 23, 0, tzinfo=UTC)


def feature(
    vtec: list[str] | None = None,
    *,
    event: str = "Tornado Warning",
    message: str = "001",
    sent: str = "2026-12-05T16:47:00-06:00",
    expires: str = "2026-12-05T17:45:00-06:00",
    ends: str | None = "2026-12-05T17:45:00-06:00",
    status: str = "Actual",
    **parameters: list[str],
) -> dict[str, Any]:
    message_id = f"urn:oid:2.49.0.1.840.0.test{message}.001.1"
    if vtec is not None:
        parameters["VTEC"] = vtec
    return {
        "id": f"https://api.weather.gov/alerts/{message_id}",
        "type": "Feature",
        "geometry": None,
        "properties": {
            "id": message_id,
            "areaDesc": "Example County, OK",
            "sent": sent,
            "effective": sent,
            "onset": sent,
            "expires": expires,
            "ends": ends,
            "status": status,
            "messageType": "Alert",
            "severity": "Extreme",
            "certainty": "Observed",
            "urgency": "Immediate",
            "event": event,
            "headline": f"{event} issued by NWS Example",
            "description": "An invented storm over an invented town.",
            "instruction": "Take shelter.",
            "parameters": parameters,
        },
    }


TOR = "/O.NEW.KOUN.TO.W.0042.261205T2247Z-261205T2345Z/"


def collection(*features: dict[str, Any]) -> dict[str, Any]:
    return {"type": "FeatureCollection", "features": list(features)}


# Parsing


def test_an_alert_is_keyed_by_its_vtec_event_and_year() -> None:
    items = parse(
        collection(feature([TOR], tornadoDetection=["RADAR INDICATED"])), now=NOW, known={}
    )
    item = items["KOUN.TO.W.0042.2026"]
    assert (item.event, item.significance, item.office, item.vtec_action) == (
        "Tornado Warning",
        "warning",
        "KOUN",
        "NEW",
    )
    assert item.tags.tornado_detection == "RADAR INDICATED"
    assert item.issued_at == datetime(2026, 12, 5, 22, 47, tzinfo=UTC)
    assert item.ends_at == datetime(2026, 12, 5, 23, 45, tzinfo=UTC)


def test_an_update_without_a_begin_time_keeps_the_known_year() -> None:
    known = parse(collection(feature([TOR])), now=NOW, known={})
    # Into the next year, an update gives no begin time; the sent year has moved on.
    update = feature(
        ["/O.CON.KOUN.TO.W.0042.000000T0000Z-270101T0030Z/"],
        message="002",
        sent="2027-01-01T00:05:00+00:00",
        expires="2027-01-01T00:30:00+00:00",
        ends="2027-01-01T00:30:00+00:00",
    )
    previous = known["KOUN.TO.W.0042.2026"].message_id
    update["properties"]["references"] = [{"identifier": previous}]
    items = parse(collection(update), now=datetime(2027, 1, 1, tzinfo=UTC), known=known)
    assert list(items) == ["KOUN.TO.W.0042.2026"]


def test_a_tracked_event_from_another_year_is_not_assumed_without_a_reference() -> None:
    # Last year's event with this number is still tracked, and this year's NEW was
    # missed. An update naming nothing it replaces is this year's event, not last's.
    known = parse(collection(feature([TOR])), now=NOW, known={})
    update = feature(
        ["/O.CON.KOUN.TO.W.0042.000000T0000Z-270101T0030Z/"],
        message="002",
        sent="2027-01-01T00:05:00+00:00",
        expires="2027-01-01T00:30:00+00:00",
        ends="2027-01-01T00:30:00+00:00",
    )
    items = parse(collection(update), now=datetime(2027, 1, 1, tzinfo=UTC), known=known)
    assert list(items) == ["KOUN.TO.W.0042.2027"]


def test_without_a_begin_time_or_history_the_sent_year_is_used() -> None:
    update = feature(["/O.CON.KOUN.TO.W.0042.000000T0000Z-261205T2345Z/"])
    assert list(parse(collection(update), now=NOW, known={})) == ["KOUN.TO.W.0042.2026"]


@pytest.mark.parametrize(
    ("gust", "hail", "mph", "inches"),
    [
        (["60 MPH"], ["1.00"], 60.0, 1.0),
        (["Up to 50 MPH"], ["0.88"], 50.0, 0.88),
        (["45 KT"], [], None, None),
    ],
)
def test_tags_are_typed(
    gust: list[str], hail: list[str], mph: float | None, inches: float | None
) -> None:
    item = parse(collection(feature([TOR], maxWindGust=gust, maxHailSize=hail)), now=NOW, known={})
    tags = next(iter(item.values())).tags
    assert (tags.max_wind_gust_mph, tags.max_hail_size_in) == (mph, inches)


def test_ending_messages_tests_and_past_events_are_not_in_force() -> None:
    body = collection(
        feature(["/O.CAN.KOUN.TO.W.0042.000000T0000Z-261205T2345Z/"], message="1"),
        feature(["/O.EXP.KOUN.SV.W.0043.000000T0000Z-261205T2345Z/"], message="2"),
        feature([TOR.replace("0042", "0044")], message="3", status="Test"),
        feature(
            [TOR.replace("0042", "0045")],
            message="4",
            expires="2026-12-05T16:59:00-06:00",
            ends="2026-12-05T16:59:00-06:00",
        ),
    )
    assert parse(body, now=NOW, known={}) == {}


def test_an_upgrade_beside_a_new_event_keeps_the_new_one() -> None:
    body = collection(
        feature(
            [
                "/O.UPG.KOUN.WS.A.0007.261206T0600Z-261207T0000Z/",
                "/O.NEW.KOUN.WS.W.0008.261206T0600Z-261207T0000Z/",
            ],
            event="Winter Storm Warning",
            ends="2026-12-06T18:00:00-06:00",
            expires="2026-12-06T04:00:00-06:00",
        )
    )
    assert list(parse(body, now=NOW, known={})) == ["KOUN.WS.W.0008.2026"]


def test_without_vtec_each_message_is_its_own_item_and_ends_at_expiry() -> None:
    sps = feature(event="Special Weather Statement", ends=None)
    items = parse(collection(sps), now=NOW, known={})
    item = items[sps["properties"]["id"]]
    assert (item.significance, item.office, item.vtec_action) == (None, None, None)
    assert parse(collection(sps), now=NOW + timedelta(hours=1), known={}) == {}


def test_an_unknown_event_name_is_kept() -> None:
    items = parse(collection(feature([TOR], event="Invented Event Warning")), now=NOW, known={})
    assert next(iter(items.values())).event == "Invented Event Warning"


def test_vtec_in_an_unexpected_form_is_kept_by_message_id() -> None:
    odd = feature(["/O.NEW.KOUN.TO.W.42.261205T2247Z-261205T2345Z/"])
    items = parse(collection(odd), now=NOW, known={})
    assert list(items) == [odd["properties"]["id"]]
    assert items[odd["properties"]["id"]].vtec_action is None


def test_an_event_without_an_end_outlasts_its_message_expiry() -> None:
    flood = feature(
        ["/O.CON.KOUN.FL.W.0012.000000T0000Z-000000T0000Z/"],
        event="Flood Warning",
        expires="2026-12-05T16:00:00-06:00",
        ends=None,
    )
    assert list(parse(collection(flood), now=NOW, known={})) == ["KOUN.FL.W.0012.2026"]


def test_of_several_segments_the_newest_message_wins_every_time() -> None:
    older = feature([TOR], message="a")
    newer = feature([TOR.replace("NEW", "CON")], message="b", sent="2026-12-05T16:55:00-06:00")
    for order in ((older, newer), (newer, older)):
        items = parse(collection(*order), now=NOW, known={})
        assert items["KOUN.TO.W.0042.2026"].message_id.endswith("testb.001.1")


# Tracking


def items_from(*features: dict[str, Any]) -> dict[str, AlertItem]:
    return parse(collection(*features), now=NOW, known={})


def summary(changes: list[Change]) -> list[tuple[str, str, str | None]]:
    return [(c.transition, c.item.id, c.end_reason) for c in changes]


def test_diff_gives_started_and_updated() -> None:
    first = items_from(feature([TOR]))
    second = items_from(feature([TOR.replace("NEW", "CON")], message="002"))
    assert summary(diff({}, first, now=NOW).changes) == [("started", "KOUN.TO.W.0042.2026", None)]
    assert summary(diff(first, second, now=NOW).changes) == [
        ("updated", "KOUN.TO.W.0042.2026", None)
    ]
    assert diff(second, second, now=NOW).changes == []


def test_an_item_is_gone_only_after_two_good_responses_lack_it() -> None:
    first = items_from(feature([TOR]))
    once = diff(first, {}, now=NOW)
    assert once.changes == []
    assert once.missing == {"KOUN.TO.W.0042.2026": 1}
    assert list(once.tracked) == ["KOUN.TO.W.0042.2026"]
    twice = diff(once.tracked, {}, now=NOW, missing=once.missing)
    assert summary(twice.changes) == [("ended", "KOUN.TO.W.0042.2026", "gone")]
    assert twice.tracked == {}


def test_an_item_back_after_one_miss_is_not_restarted() -> None:
    first = items_from(feature([TOR]))
    once = diff(first, {}, now=NOW)
    back = diff(once.tracked, first, now=NOW, missing=once.missing)
    assert back.changes == []
    assert back.missing == {}


def test_an_item_past_its_end_time_expires_at_once() -> None:
    first = items_from(feature([TOR]))
    later = NOW + timedelta(hours=1)
    assert summary(diff(first, {}, now=later).changes) == [
        ("ended", "KOUN.TO.W.0042.2026", "expired")
    ]


def test_an_event_with_no_end_that_drops_out_is_gone_not_expired() -> None:
    flood = feature(
        ["/O.CON.KOUN.FL.W.0012.000000T0000Z-000000T0000Z/"],
        event="Flood Warning",
        expires="2026-12-05T16:00:00-06:00",
        ends=None,
    )
    first = items_from(flood)
    once = diff(first, {}, now=NOW)
    twice = diff(once.tracked, {}, now=NOW, missing=once.missing)
    assert summary(twice.changes) == [("ended", "KOUN.FL.W.0012.2026", "gone")]


# Polling


CONFIG_TOML = """
[[targets]]
id = "ha-tornado"
name = "Home Assistant: tornado"

[[triggers]]
id = "tornado-warning"
name = "Tornado warning"
target = "ha-tornado"
report = ["started", "ended"]
source = "nws.alerts"
events = ["Tornado Warning"]

[[triggers]]
id = "off"
name = "Disabled"
enabled = false
target = "ha-tornado"
report = ["started", "updated", "ended"]
source = "nws.alerts"
events = ["Tornado Warning"]
"""

SECRETS_TOML = f"""
[location]
latitude = {LATITUDE}
longitude = {LONGITUDE}

[contact]
email = "{CONTACT}"
"""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    (tmp_path / config.CONFIG_FILE).write_text(CONFIG_TOML, encoding="utf-8")
    (tmp_path / config.SECRETS_FILE).write_text(SECRETS_TOML, encoding="utf-8")
    return tmp_path


class Feed:
    """A stand-in for api.weather.gov: answers with whatever is queued next."""

    def __init__(self) -> None:
        """Start with nothing queued."""
        self.responses: list[Callable[[httpx2.Request], httpx2.Response]] = []
        self.requests: list[httpx2.Request] = []

    def queue(self, body: Any, status: int = 200) -> None:
        self.responses.append(lambda request: httpx2.Response(status, json=body))

    def fail(self) -> None:
        def refuse(request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ConnectError("refused", request=request)

        self.responses.append(refuse)

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.responses.pop(0)(request)


@pytest.fixture
def feed() -> Feed:
    return Feed()


def poller_for(data_dir: Path, feed: Feed, now: datetime = NOW) -> AlertsPoller:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    return AlertsPoller(config.load(data_dir), data_dir, client=client, clock=lambda: now)


@pytest.mark.anyio
async def test_the_request_names_the_point_and_carries_the_contact(
    data_dir: Path, feed: Feed
) -> None:
    feed.queue(collection())
    poller = poller_for(data_dir, feed)
    await poller.poll_once()
    await poller.aclose()
    request = feed.requests[0]
    assert request.url.params["point"] == "35.2226,-97.4395"
    assert request.url.params["status"] == "actual"
    assert CONTACT in request.headers["User-Agent"]
    assert request.headers["Accept"] == "application/geo+json"


@pytest.mark.anyio
async def test_matching_transitions_are_logged_and_nothing_private_is(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    feed.queue(
        collection(
            feature([TOR]),
            feature([TOR.replace("TO", "SV")], event="Severe Thunderstorm Warning", message="sv"),
        )
    )
    feed.queue(collection(feature([TOR.replace("NEW", "CON")], message="002")))
    feed.queue(collection())
    feed.queue(collection())
    poller = poller_for(data_dir, feed)
    for _ in range(4):
        await poller.poll_once()
    await poller.aclose()
    messages = [r.getMessage() for r in caplog.records if r.name == "stormhook.nws_alerts"]
    ids = [re.search(r"\(delivery (dlv_[\w-]{20})\)$", m) for m in messages]
    assert all(ids)
    reports = [re.sub(r" \(delivery dlv_[\w-]{20}\)$", "", m) for m in messages]
    # The update is not in the trigger's report list, the severe thunderstorm warning
    # is not one of its events, the disabled trigger says nothing, and the end comes
    # on the second response without the warning.
    assert reports == [
        "Trigger tornado-warning reports started to target ha-tornado: "
        "Tornado Warning KOUN.TO.W.0042.2026",
        "Trigger tornado-warning reports ended to target ha-tornado: "
        "Tornado Warning KOUN.TO.W.0042.2026 (gone)",
    ]
    for private in ("35.2226", "97.4395", CONTACT, "Example County"):
        assert private not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("respond", "reason"),
    [
        (lambda f: f.queue({"oops": True}, status=503), "HTTP 503"),
        (lambda f: f.fail(), "request failed: ConnectError"),
        (lambda f: f.queue([1, 2]), "the response was not a FeatureCollection"),
        (
            lambda f: f.responses.append(lambda r: httpx2.Response(200, text="<html>")),
            "the response was not JSON",
        ),
    ],
)
async def test_a_failed_fetch_changes_nothing(
    data_dir: Path,
    feed: Feed,
    caplog: pytest.LogCaptureFixture,
    respond: Callable[[Feed], None],
    reason: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    feed.queue(collection(feature([TOR])))
    respond(feed)
    ticks = iter(range(100))
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    poller = AlertsPoller(
        config.load(data_dir),
        data_dir,
        client=client,
        clock=lambda: NOW + timedelta(minutes=next(ticks)),
    )
    await poller.poll_once()
    first = poller.last_success
    with pytest.raises(FetchError) as caught:
        await poller.poll_once()
    await poller.aclose()
    assert str(caught.value) == reason
    assert list(poller.items) == ["KOUN.TO.W.0042.2026"]
    assert first is not None
    assert poller.last_success == first
    for private in ("35.2226", "97.4395", CONTACT, "api.weather.gov"):
        assert private not in caplog.text
        assert private not in reason


@pytest.mark.anyio
async def test_the_alerts_poller_keeps_its_last_read(data_dir: Path, feed: Feed) -> None:
    feed.queue(collection(feature([TOR]), feature([TOR], message="other")))
    feed.fail()
    poller = poller_for(data_dir, feed)
    assert poller.last_read is None
    await poller.poll_once()
    assert poller.last_read == AlertsRead(listed=2)
    with pytest.raises(FetchError):
        await poller.poll_once()
    await poller.aclose()
    assert poller.last_read == AlertsRead(listed=2)


@pytest.mark.anyio
async def test_the_alerts_poller_keeps_its_last_body(data_dir: Path, feed: Feed) -> None:
    body = collection(feature([TOR]))
    body["title"] = "Current watches, warnings, and advisories for 35.2226 N, 97.4395 W"
    feed.queue(body)
    feed.fail()
    poller = poller_for(data_dir, feed)
    assert not poller.last_bodies
    await poller.poll_once()
    (part,) = poller.last_bodies
    assert (part.label, part.fetched_at) == ("Active alerts", NOW)
    assert "Current watches, warnings, and advisories for [point] N, [point] W" in part.text
    assert "Tornado Warning issued by NWS Example" in part.text
    for private in ("35.2226", "97.4395"):
        assert private not in part.text
    with pytest.raises(FetchError):
        await poller.poll_once()
    await poller.aclose()
    assert poller.last_bodies == (part,)


@pytest.mark.anyio
async def test_a_body_that_cannot_be_shown_still_delivers_started(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture
) -> None:
    alert = feature([TOR])
    alert["properties"]["parameters"]["odd"] = float("nan")
    body = json.dumps(collection(alert), allow_nan=True)
    feed.responses.append(lambda request: httpx2.Response(200, content=body))
    poller = poller_for(data_dir, feed)
    changes = await poller.poll_once()
    await poller.aclose()
    assert [c.transition for c in changes] == ["started"]
    assert [d.transition for d in poller.sender.pending] == ["started"]
    assert poller.last_read == AlertsRead(listed=1)
    assert poller.last_success == NOW
    assert "ValueError" not in caplog.text


@pytest.mark.anyio
async def test_a_capture_that_raises_never_costs_a_delivery(
    data_dir: Path,
    feed: Feed,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def refuse(*args: object, **kwargs: object) -> object:
        raise RecursionError("35.2226 and 97.4395")

    monkeypatch.setattr("stormhook.poller.mask", refuse)
    feed.queue(collection(feature([TOR])))
    poller = poller_for(data_dir, feed)
    changes = await poller.poll_once()
    await poller.aclose()
    assert [c.transition for c in changes] == ["started"]
    assert [d.transition for d in poller.sender.pending] == ["started"]
    assert poller.last_bodies == ()
    assert "RecursionError" in caplog.text
    for private in ("35.2226", "97.4395"):
        assert private not in caplog.text


@pytest.mark.anyio
async def test_a_restart_does_not_report_an_alert_again(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    feed.queue(collection(feature([TOR])))
    feed.queue(collection(feature([TOR])))
    first = poller_for(data_dir, feed)
    assert [c.transition for c in await first.poll_once()] == ["started"]
    await first.aclose()
    second = poller_for(data_dir, feed)
    assert await second.poll_once() == []
    await second.aclose()
    state = json.loads((data_dir / STATE_FILE).read_text(encoding="utf-8"))
    assert state["version"] == 1
    assert list(state["items"]) == ["KOUN.TO.W.0042.2026"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
@pytest.mark.anyio
async def test_the_state_file_is_private(data_dir: Path, feed: Feed) -> None:
    feed.queue(collection(feature([TOR])))
    poller = poller_for(data_dir, feed)
    await poller.poll_once()
    await poller.aclose()
    assert (data_dir / STATE_FILE).stat().st_mode & 0o777 == 0o600


def test_an_unreadable_state_file_starts_from_nothing(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture
) -> None:
    (data_dir / POINT_FILE).write_text(f"{LATITUDE:.4f},{LONGITUDE:.4f}", encoding="utf-8")
    (data_dir / STATE_FILE).write_text("{not json", encoding="utf-8")
    poller = poller_for(data_dir, feed)
    assert poller.items == {}
    assert f"Could not read {STATE_FILE}" in caplog.text


@pytest.mark.anyio
async def test_run_survives_failures_and_reports_staleness(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    elapsed = [0.0]

    def slow(request: httpx2.Request) -> httpx2.Response:
        # Six minutes pass with every request; staleness sets in after ten.
        elapsed[0] += 360.0
        return feed(request)

    def stop(request: httpx2.Request) -> httpx2.Response:
        raise asyncio.CancelledError

    feed.fail()
    feed.queue({"oops": True}, status=503)
    feed.queue(collection())
    feed.responses.append(stop)
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(slow))
    poller = AlertsPoller(
        config.load(data_dir), data_dir, client=client, monotonic=lambda: elapsed[0], interval=0
    )
    with pytest.raises(asyncio.CancelledError):
        await poller.service.run()
    await poller.aclose()
    assert [r.getMessage() for r in caplog.records] == [
        "Could not fetch NWS alerts: request failed: ConnectError",
        "Could not fetch NWS alerts: HTTP 503",
        "NWS alerts are stale: no successful fetch for over 10 minutes",
        "Polling NWS alerts works again after 2 failed attempts",
        "NWS alerts are current again",
    ]


def test_the_app_starts_and_stops_the_poller(data_dir: Path, feed: Feed) -> None:
    for _ in range(50):
        feed.queue(collection())
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    poller = AlertsPoller(config.load(data_dir), data_dir, client=client, interval=0.01)
    with TestClient(create_app(poller.service)) as http:
        assert http.get("/health").status_code == 200
    assert feed.requests
    assert client.is_closed


# Fixes from review


@pytest.mark.parametrize(
    ("bad", "expected"),
    [
        ({"type": "Feature", "id": "x"}, ["KeyError"]),
        (
            {
                **feature([TOR], message="nullexp"),
                "properties": {**feature([TOR])["properties"], "expires": None},
            },
            ["TypeError"],
        ),
    ],
)
def test_one_unreadable_alert_does_not_hide_the_others(
    bad: dict[str, Any], expected: list[str]
) -> None:
    skipped: list[str] = []
    items = parse(collection(bad, feature([TOR])), now=NOW, known={}, skipped=skipped)
    assert list(items) == ["KOUN.TO.W.0042.2026"]
    assert skipped == expected


def test_a_null_vtec_list_is_read_as_no_vtec() -> None:
    sps = feature(None, message="nullvtec", event="Special Weather Statement", VTEC=None)  # type: ignore[arg-type]
    skipped: list[str] = []
    items = parse(collection(sps), now=NOW, known={}, skipped=skipped)
    assert list(items) == [sps["properties"]["id"]]
    assert skipped == []


@pytest.mark.parametrize(("hail", "inches"), [([".75"], 0.75), (["<.75"], 0.75), (["2"], 2.0)])
def test_hail_without_a_leading_zero(hail: list[str], inches: float) -> None:
    item = next(
        iter(parse(collection(feature([TOR], maxHailSize=hail)), now=NOW, known={}).values())
    )
    assert item.tags.max_hail_size_in == inches


def test_two_events_sharing_a_number_across_new_year_stay_apart() -> None:
    later = datetime(2027, 1, 2, tzinfo=UTC)
    old = feature(
        ["/O.CON.KOUN.FL.W.0001.000000T0000Z-000000T0000Z/"],
        event="Flood Warning",
        message="old",
        ends=None,
        sent="2026-12-30T10:00:00+00:00",
        expires="2027-01-03T10:00:00+00:00",
    )
    new = feature(
        ["/O.NEW.KOUN.FL.W.0001.270101T1000Z-000000T0000Z/"],
        event="Flood Warning",
        message="new",
        ends=None,
        sent="2027-01-01T10:00:00+00:00",
        expires="2027-01-03T10:00:00+00:00",
    )
    known = parse(collection(old, new), now=later, known={})
    assert sorted(known) == ["KOUN.FL.W.0001.2026", "KOUN.FL.W.0001.2027"]

    def update(of: dict[str, Any], message: str) -> dict[str, Any]:
        f = feature(
            ["/O.CON.KOUN.FL.W.0001.000000T0000Z-000000T0000Z/"],
            event="Flood Warning",
            message=message,
            ends=None,
            sent="2027-01-01T12:00:00+00:00",
            expires="2027-01-03T10:00:00+00:00",
        )
        f["properties"]["references"] = [{"identifier": of["properties"]["id"]}]
        return f

    items = parse(collection(update(old, "old2"), update(new, "new2")), now=later, known=known)
    assert items["KOUN.FL.W.0001.2026"].message_id.endswith("testold2.001.1")
    assert items["KOUN.FL.W.0001.2027"].message_id.endswith("testnew2.001.1")


@pytest.mark.anyio
async def test_unreadable_alerts_are_logged_once_per_pattern(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    for _ in range(3):
        feed.queue(collection({"type": "Feature"}, feature([TOR])))
    poller = poller_for(data_dir, feed)
    for _ in range(3):
        await poller.poll_once()
    await poller.aclose()
    lines = [r.getMessage() for r in caplog.records if "could not be read" in r.getMessage()]
    assert lines == ["Left out 1 alert(s) that could not be read (KeyError)"]


@pytest.mark.anyio
async def test_a_failed_save_is_retried_until_it_works(
    data_dir: Path, feed: Feed, monkeypatch: pytest.MonkeyPatch
) -> None:

    feed.queue(collection(feature([TOR])))
    feed.queue(collection(feature([TOR])))
    poller = poller_for(data_dir, feed)
    real = storage.write_atomic

    def full(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("stormhook.poller.write_atomic", full)
    await poller.poll_once()
    assert not (data_dir / STATE_FILE).exists()
    monkeypatch.setattr("stormhook.poller.write_atomic", real)
    assert await poller.poll_once() == []
    await poller.aclose()
    assert (data_dir / STATE_FILE).exists()


# Fixes from the second review


def test_nothing_is_gone_while_some_alert_cannot_be_read() -> None:
    first = items_from(feature([TOR]))
    once = diff(first, {}, now=NOW, complete=False)
    twice = diff(once.tracked, {}, now=NOW, missing=once.missing, complete=False)
    assert twice.changes == []
    assert list(twice.tracked) == ["KOUN.TO.W.0042.2026"]
    clean = diff(twice.tracked, {}, now=NOW, missing=twice.missing)
    assert summary(clean.changes) == [("ended", "KOUN.TO.W.0042.2026", "gone")]


@pytest.mark.anyio
async def test_an_unreadable_update_does_not_end_its_alert(data_dir: Path, feed: Feed) -> None:
    unreadable = {"type": "Feature", "id": "x"}
    feed.queue(collection(feature([TOR])))
    feed.queue(collection(unreadable))
    feed.queue(collection(unreadable))
    poller = poller_for(data_dir, feed)
    changes = [await poller.poll_once() for _ in range(3)]
    await poller.aclose()
    assert [c.transition for c in changes[0]] == ["started"]
    assert changes[1:] == [[], []]
    assert "KOUN.TO.W.0042.2026" in poller.items


@pytest.mark.anyio
async def test_a_bug_is_not_blamed_on_the_response(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")

    def broken(*args: object, **kwargs: object) -> None:
        raise KeyError("x")

    def stop(request: httpx2.Request) -> httpx2.Response:
        raise asyncio.CancelledError

    monkeypatch.setattr("stormhook.poller.diff", broken)
    feed.queue(collection())
    feed.responses.append(stop)
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    poller = AlertsPoller(config.load(data_dir), data_dir, client=client, interval=0)
    with pytest.raises(asyncio.CancelledError):
        await poller.service.run()
    await poller.aclose()
    assert [r.getMessage() for r in caplog.records] == ["Polling NWS alerts failed (KeyError)"]


def test_polling_that_dies_is_logged_and_the_client_closed(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    feed.queue(collection())
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    poller = AlertsPoller(config.load(data_dir), data_dir, client=client, interval=0)

    def broken() -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(poller, "_check_staleness", broken)
    with TestClient(create_app(poller.service)) as http:
        health = http.get("/health")
    assert health.status_code == 503
    assert health.json()["status"] == "polling stopped"
    assert "Polling stopped (RuntimeError)" in caplog.text
    assert client.is_closed


# Fixes from the third review

LATER = "2026-12-05T16:55:00-06:00"


def test_an_older_message_does_not_roll_an_alert_back() -> None:
    newer = items_from(feature([TOR], message="002", sent=LATER))
    older = items_from(feature([TOR], message="001"))
    result = diff(newer, older, now=NOW)
    assert result.changes == []
    assert result.tracked["KOUN.TO.W.0042.2026"].message_id.endswith("test002.001.1")


def test_an_ended_alert_listed_again_once_is_held_back() -> None:
    tracked = items_from(feature([TOR]))
    once = diff(tracked, {}, now=NOW)
    gone = diff(once.tracked, {}, now=NOW, missing=once.missing)
    assert summary(gone.changes) == [("ended", "KOUN.TO.W.0042.2026", "gone")]
    back = diff(gone.tracked, tracked, now=NOW, ended=gone.ended)
    assert back.changes == []
    assert back.returning == {"KOUN.TO.W.0042.2026"}
    # Gone again on the next response: it was a stale copy, and nothing is reported.
    after = diff(back.tracked, {}, now=NOW, ended=back.ended, returning=back.returning)
    assert after.changes == []
    assert after.returning == set()


def test_an_ended_alert_listed_in_two_responses_in_a_row_starts_again() -> None:
    tracked = items_from(feature([TOR]))
    once = diff(tracked, {}, now=NOW)
    gone = diff(once.tracked, {}, now=NOW, missing=once.missing)
    back = diff(gone.tracked, tracked, now=NOW, ended=gone.ended)
    again = diff(back.tracked, tracked, now=NOW, ended=back.ended, returning=back.returning)
    assert summary(again.changes) == [("started", "KOUN.TO.W.0042.2026", None)]
    assert again.ended == {}


def test_an_ended_alert_with_a_newer_message_starts_at_once() -> None:
    tracked = items_from(feature([TOR]))
    once = diff(tracked, {}, now=NOW)
    gone = diff(once.tracked, {}, now=NOW, missing=once.missing)
    newer = items_from(feature([TOR], message="002", sent=LATER))
    back = diff(gone.tracked, newer, now=NOW, ended=gone.ended)
    assert summary(back.changes) == [("started", "KOUN.TO.W.0042.2026", None)]


def test_the_memory_of_an_ended_alert_lapses_after_a_day() -> None:
    tracked = items_from(feature([TOR]))
    once = diff(tracked, {}, now=NOW)
    gone = diff(once.tracked, {}, now=NOW, missing=once.missing)
    assert diff(gone.tracked, {}, now=NOW + timedelta(hours=23), ended=gone.ended).ended
    later = NOW + timedelta(days=1, minutes=1)
    assert diff(gone.tracked, {}, now=later, ended=gone.ended).ended == {}


def test_an_event_with_no_end_is_remembered_after_its_message_expired() -> None:
    # It ends after its message's expiry has passed, which used to forget it at once.
    flood = feature(
        ["/O.CON.KOUN.FL.W.0012.000000T0000Z-000000T0000Z/"],
        event="Flood Warning",
        expires="2026-12-05T16:00:00-06:00",
        ends=None,
    )
    tracked = items_from(flood)
    once = diff(tracked, {}, now=NOW)
    gone = diff(once.tracked, {}, now=NOW, missing=once.missing)
    assert summary(gone.changes) == [("ended", "KOUN.FL.W.0012.2026", "gone")]
    back = diff(gone.tracked, tracked, now=NOW + timedelta(minutes=1), ended=gone.ended)
    assert back.changes == []


@pytest.mark.anyio
async def test_what_has_ended_survives_a_restart(data_dir: Path, feed: Feed) -> None:
    for body in (collection(feature([TOR])), collection(), collection()):
        feed.queue(body)
    poller = poller_for(data_dir, feed)
    for _ in range(3):
        await poller.poll_once()
    await poller.aclose()
    assert list(poller.ended) == ["KOUN.TO.W.0042.2026"]
    feed.queue(collection(feature([TOR])))
    restarted = poller_for(data_dir, feed)
    assert await restarted.poll_once() == []
    await restarted.aclose()


WS = "/O.EXB.KOUN.WS.W.0008.261205T2200Z-261206T1800Z/"
WW = "/O.CON.KOUN.WW.Y.0012.000000T0000Z-261206T1800Z/"


@pytest.mark.parametrize("order", [[WS, WW], [WW, WS]])
def test_of_two_live_events_in_one_alert_the_one_it_names_is_kept(order: list[str]) -> None:
    extra: list[str] = []
    alert = feature(order, event="Winter Storm Warning", ends="2026-12-06T12:00:00-06:00")
    items = parse(collection(alert), now=NOW, known={}, extra=extra)
    assert list(items) == ["KOUN.WS.W.0008.2026"]
    assert extra == ["KOUN.WW.Y.0012.2026"]


@pytest.mark.anyio
async def test_events_left_out_of_an_alert_are_logged_once(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    for _ in range(2):
        feed.queue(
            collection(
                feature([WS, WW], event="Winter Storm Warning", ends="2026-12-06T12:00:00-06:00")
            )
        )
    poller = poller_for(data_dir, feed)
    await poller.poll_once()
    await poller.poll_once()
    await poller.aclose()
    lines = [r.getMessage() for r in caplog.records if "further VTEC" in r.getMessage()]
    assert lines == [
        "Left out 1 further VTEC event(s) listed inside other alerts (KOUN.WW.Y.0012.2026)"
    ]


@pytest.mark.anyio
async def test_the_same_unreadable_alerts_in_another_order_are_not_logged_again(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    keyless = {"type": "Feature", "id": "x"}
    nulled = {
        **feature([TOR], message="nullexp"),
        "properties": {**feature([TOR])["properties"], "expires": None},
    }
    feed.queue(collection(keyless, nulled))
    feed.queue(collection(nulled, keyless))
    poller = poller_for(data_dir, feed)
    await poller.poll_once()
    await poller.poll_once()
    await poller.aclose()
    assert sum("could not be read" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.anyio
async def test_a_stalled_response_is_cut_off_by_the_deadline() -> None:
    async def slow(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(5)
        return httpx2.Response(200, json=collection())

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(slow)) as client:
        with pytest.raises(FetchError) as caught:
            await nws_alerts.fetch(
                client, latitude=35.2226, longitude=-97.4395, contact=CONTACT, deadline=0.05
            )
    assert str(caught.value) == "no complete response within 0.05 seconds"


@pytest.mark.anyio
async def test_a_trickling_body_is_cut_off_by_the_deadline() -> None:
    # The headers at once, then the body a byte at a time: every read is quick, so only
    # a deadline over the whole response stops it. The body would take seconds.
    body = json.dumps(collection()).encode()
    reading: list[bool] = []

    class Trickle(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            reading.append(True)
            for byte in body:
                await asyncio.sleep(0.05)
                yield bytes([byte])

    async def slow(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, stream=Trickle())

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(slow)) as client:
        with pytest.raises(FetchError) as caught:
            await nws_alerts.fetch(
                client, latitude=35.2226, longitude=-97.4395, contact=CONTACT, deadline=0.2
            )
    assert reading
    assert str(caught.value) == "no complete response within 0.2 seconds"


@pytest.mark.anyio
async def test_one_failed_attempt_is_singular(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")

    def stop(request: httpx2.Request) -> httpx2.Response:
        raise asyncio.CancelledError

    feed.fail()
    feed.queue(collection())
    feed.responses.append(stop)
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    poller = AlertsPoller(config.load(data_dir), data_dir, client=client, interval=0)
    with pytest.raises(asyncio.CancelledError):
        await poller.service.run()
    await poller.aclose()
    assert "Polling NWS alerts works again after 1 failed attempt" in [
        r.getMessage() for r in caplog.records
    ]


@pytest.mark.skipif(os.name != "posix", reason="directories are synced on POSIX only")
def test_the_directory_is_synced_after_the_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[int] = []
    real = os.fsync

    def record(fd: int) -> None:
        synced.append(fd)
        real(fd)

    monkeypatch.setattr(os, "fsync", record)
    storage.write_atomic(tmp_path / "state.json", "{}\n", private=True)
    assert len(synced) == 2


# Fixes from the fourth review


def test_events_are_not_counted_as_left_out_of_an_unreadable_alert() -> None:
    extra: list[str] = []
    unreadable = feature([WS, WW], event="Winter Storm Warning", ends="2026-12-06T12:00:00-06:00")
    unreadable["properties"]["headline"] = ["not", "a", "string"]
    parse(collection(unreadable), now=NOW, known={}, extra=extra)
    assert extra == []


def test_events_listed_inside_an_alert_that_is_over_still_count() -> None:
    # Ninth review: its own event having ended says nothing about the others it lists.
    # The warning's own VTEC end has passed; the advisory it lists is in force.
    extra: list[str] = []
    listing: list[str] = []
    past: dict[str, AlertItem] = {}
    host = feature(
        ["/O.CON.KOUN.WS.W.0008.000000T0000Z-261205T1800Z/", WW],
        event="Winter Storm Warning",
        ends="2026-12-05T12:00:00-06:00",
        message="002",
    )
    found = parse(collection(host), now=NOW, known={}, extra=extra, over=past, listing=listing)
    assert found == {}
    assert list(past) == ["KOUN.WS.W.0008.2026"]
    assert extra == listing == ["KOUN.WW.Y.0012.2026"]


def test_an_event_that_has_an_alert_of_its_own_is_not_left_out() -> None:
    extra: list[str] = []
    both = feature([WS, WW], event="Winter Storm Warning", ends="2026-12-06T12:00:00-06:00")
    advisory = feature(
        [WW], event="Winter Weather Advisory", ends="2026-12-06T12:00:00-06:00", message="002"
    )
    items = parse(collection(both, advisory), now=NOW, known={}, extra=extra)
    assert sorted(items) == ["KOUN.WS.W.0008.2026", "KOUN.WW.Y.0012.2026"]
    assert extra == []


def test_a_stopped_poller_calls_on_stop(
    data_dir: Path, feed: Feed, monkeypatch: pytest.MonkeyPatch
) -> None:
    feed.queue(collection())
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    poller = AlertsPoller(config.load(data_dir), data_dir, client=client, interval=0)

    def broken() -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(poller, "_check_staleness", broken)
    calls: list[None] = []
    with TestClient(create_app(poller.service, on_stop=lambda: calls.append(None))) as http:
        assert http.get("/health").status_code == 503
    assert calls == [None]


def test_a_poller_cancelled_at_shutdown_does_not_call_on_stop(data_dir: Path, feed: Feed) -> None:
    for _ in range(50):
        feed.queue(collection())
    calls: list[None] = []
    with TestClient(
        create_app(poller_for(data_dir, feed).service, on_stop=lambda: calls.append(None))
    ):
        pass
    assert calls == []


@pytest.mark.skipif(os.name != "posix", reason="directories are synced on POSIX only")
def test_a_directory_that_refuses_to_sync_is_not_a_failed_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.fsync
    calls = 0

    def refuse_second(fd: int) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError(errno.EINVAL, "Invalid argument")
        real(fd)

    monkeypatch.setattr(os, "fsync", refuse_second)
    storage.write_atomic(tmp_path / "state.json", "{}", private=True)
    assert (tmp_path / "state.json").read_text() == "{}"


# Fixes from the fifth review


@pytest.mark.anyio
async def test_a_tracked_event_listed_inside_another_alert_is_not_gone(
    data_dir: Path, feed: Feed
) -> None:
    advisory = feature(
        [WW], event="Winter Weather Advisory", ends="2026-12-06T12:00:00-06:00", message="ww"
    )
    inside = feature([WS, WW], event="Winter Storm Warning", ends="2026-12-06T12:00:00-06:00")
    feed.queue(collection(advisory))
    feed.queue(collection(inside))
    feed.queue(collection(inside))
    poller = poller_for(data_dir, feed)
    changes = [await poller.poll_once() for _ in range(3)]
    await poller.aclose()
    assert summary(changes[0]) == [("started", "KOUN.WW.Y.0012.2026", None)]
    assert all(c.transition != "ended" for c in changes[1] + changes[2])
    assert "KOUN.WW.Y.0012.2026" in poller.items


@pytest.mark.anyio
async def test_event_names_match_ignoring_case(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    path = data_dir / "config.toml"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            'events = ["Tornado Warning"]', 'events = ["tornado WARNING"]', 1
        ),
        encoding="utf-8",
    )
    feed.queue(collection(feature([TOR])))
    poller = poller_for(data_dir, feed)
    await poller.poll_once()
    await poller.aclose()
    assert any("Trigger tornado-warning reports started" in r.getMessage() for r in caplog.records)


def test_a_time_without_a_zone_leaves_the_alert_out() -> None:
    skipped: list[str] = []
    naive = feature([TOR], ends="2026-12-05T17:45:00")
    assert parse(collection(naive), now=NOW, known={}, skipped=skipped) == {}
    assert skipped == ["ValueError"]


@pytest.mark.skipif(os.name != "posix", reason="directories are synced on POSIX only")
def test_a_directory_that_cannot_be_opened_is_not_a_failed_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.open

    def refuse_directories(path: Any, flags: int, *args: Any) -> int:
        if Path(path) == tmp_path:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real(path, flags, *args)

    monkeypatch.setattr(os, "open", refuse_directories)
    storage.write_atomic(tmp_path / "state.json", "{}", private=True)
    assert (tmp_path / "state.json").read_text() == "{}"


# Fixes from the sixth review


@pytest.mark.anyio
async def test_state_from_another_location_is_not_used(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    feed.queue(collection(feature([TOR])))
    first = poller_for(data_dir, feed)
    await first.poll_once()
    await first.aclose()
    saved = (data_dir / STATE_FILE).read_text(encoding="utf-8")
    assert str(LATITUDE) not in saved
    assert "35.2226" not in saved
    # The same point keeps what it tracked.
    assert list(poller_for(data_dir, feed).items) == ["KOUN.TO.W.0042.2026"]
    # Another point starts from nothing, so the first point's alerts never end there.
    secrets = data_dir / config.SECRETS_FILE
    secrets.write_text(
        SECRETS_TOML.replace(f"latitude = {LATITUDE}", "latitude = 36.1", 1), encoding="utf-8"
    )
    moved = poller_for(data_dir, feed)
    assert moved.items == {}
    assert moved.ended == {}
    assert "kept for another location" in caplog.text
    # Emptied on disk too, and the new point recorded, so the old alerts cannot come
    # back at a later start.
    assert json.loads((data_dir / STATE_FILE).read_text(encoding="utf-8"))["items"] == {}
    assert (data_dir / POINT_FILE).read_text(encoding="utf-8").strip() == "36.1000,-97.4395"
    assert poller_for(data_dir, feed).items == {}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_the_point_file_is_private(data_dir: Path, feed: Feed) -> None:
    poller_for(data_dir, feed)
    assert (data_dir / POINT_FILE).stat().st_mode & 0o777 == 0o600


def test_only_the_event_listed_inside_another_alert_is_kept_from_ending() -> None:
    tracked = items_from(
        feature([WW], event="Winter Weather Advisory", ends="2026-12-06T12:00:00-06:00"),
        feature([TOR], message="tor"),
    )
    once = diff(tracked, {}, now=NOW, listed={"KOUN.WW.Y.0012.2026"})
    twice = diff(once.tracked, {}, now=NOW, missing=once.missing, listed={"KOUN.WW.Y.0012.2026"})
    assert summary(twice.changes) == [("ended", "KOUN.TO.W.0042.2026", "gone")]
    assert "KOUN.WW.Y.0012.2026" in twice.tracked


@pytest.mark.anyio
async def test_an_update_first_seen_after_its_end_expires_the_alert_with_it(
    data_dir: Path, feed: Feed
) -> None:
    shortened = feature(
        [TOR.replace("NEW", "CON")],
        message="002",
        sent="2026-12-05T17:20:00-06:00",
        ends="2026-12-05T17:30:00-06:00",
    )
    feed.queue(collection(feature([TOR])))
    feed.queue(collection(shortened))
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    clock = [NOW]
    poller = AlertsPoller(config.load(data_dir), data_dir, client=client, clock=lambda: clock[0])
    await poller.poll_once()
    clock[0] = NOW + timedelta(minutes=35)
    changes = await poller.poll_once()
    await poller.aclose()
    assert summary(changes) == [("ended", "KOUN.TO.W.0042.2026", "expired")]
    assert changes[0].item.message_id.endswith("test002.001.1")


def test_a_stray_cancellation_of_polling_is_a_stop(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    poller = poller_for(data_dir, feed)

    async def cancelled() -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(poller, "run", cancelled)
    calls: list[None] = []
    with TestClient(create_app(poller.service, on_stop=lambda: calls.append(None))) as http:
        assert http.get("/health").status_code == 503
    assert calls == [None]
    assert "Polling stopped (cancelled)" in caplog.text


def _late_update(reference_sent: str) -> dict[str, Any]:
    update = feature(
        ["/O.CON.KOUN.TO.W.0042.000000T0000Z-270101T0030Z/"],
        message="004",
        sent="2027-01-01T00:05:00+00:00",
        expires="2027-01-01T00:30:00+00:00",
        ends="2027-01-01T00:30:00+00:00",
    )
    # It names only message 003, which stormhook never saw.
    update["properties"]["references"] = [
        {
            "identifier": "urn:oid:never-seen-003",
            "sender": "w-nws.webmaster@noaa.gov",
            "sent": reference_sent,
        }
    ]
    return update


@pytest.mark.parametrize(
    ("reference_sent", "key"),
    [
        ("2026-12-31T23:58:00+00:00", "KOUN.TO.W.0042.2026"),
        ("2027-01-01T00:01:00+00:00", "KOUN.TO.W.0042.2027"),
    ],
)
def test_a_missed_message_from_the_old_year_still_links_the_chain(
    reference_sent: str, key: str
) -> None:
    known = parse(collection(feature([TOR])), now=NOW, known={})
    items = parse(
        collection(_late_update(reference_sent)), now=datetime(2027, 1, 1, tzinfo=UTC), known=known
    )
    assert list(items) == [key]


# Fixes from the eighth review


def test_an_event_listed_inside_another_alert_counts_as_present() -> None:
    tracked = items_from(
        feature([WW], event="Winter Weather Advisory", ends="2026-12-06T12:00:00-06:00")
    )
    inside = diff(tracked, {}, now=NOW, listed={"KOUN.WW.Y.0012.2026"})
    assert inside.missing == {}
    # One response behind that lacks it is only the first miss.
    behind = diff(inside.tracked, {}, now=NOW, missing=inside.missing)
    assert behind.changes == []
    assert behind.missing == {"KOUN.WW.Y.0012.2026": 1}


def test_gone_is_held_back_by_unreadable_alerts_only_for_so_long() -> None:
    result = diff(items_from(feature([TOR])), {}, now=NOW, complete=False)
    for _ in range(GIVE_UP_MISSES - 2):
        result = diff(result.tracked, {}, now=NOW, missing=result.missing, complete=False)
        assert result.changes == []
    last = diff(result.tracked, {}, now=NOW, missing=result.missing, complete=False)
    assert summary(last.changes) == [("ended", "KOUN.TO.W.0042.2026", "gone")]


@pytest.mark.anyio
async def test_an_unreadable_point_file_keeps_the_state(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    feed.queue(collection(feature([TOR])))
    first = poller_for(data_dir, feed)
    await first.poll_once()
    await first.aclose()
    real = Path.read_text

    def refuse(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.name == POINT_FILE:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", refuse)
    again = poller_for(data_dir, feed)
    assert list(again.items) == ["KOUN.TO.W.0042.2026"]
    assert f"Could not read {POINT_FILE} (PermissionError); keeping" in caplog.text
    assert "another location" not in caplog.text


@pytest.mark.anyio
async def test_a_change_is_saved_even_if_reporting_it_fails(
    data_dir: Path, feed: Feed, monkeypatch: pytest.MonkeyPatch
) -> None:
    feed.queue(collection(feature([TOR])))
    feed.queue(collection(feature([TOR])))
    poller = poller_for(data_dir, feed)

    def broken(*args: object) -> None:
        raise KeyError("x")

    monkeypatch.setattr(poller, "_report", broken)
    with pytest.raises(KeyError):
        await poller.poll_once()
    monkeypatch.undo()
    assert await poller.poll_once() == []
    await poller.aclose()
    saved = json.loads((data_dir / STATE_FILE).read_text(encoding="utf-8"))
    assert list(saved["items"]) == ["KOUN.TO.W.0042.2026"]
    # And the delivery it queued, so it is not lost either.
    assert [(d["trigger"], d["transition"]) for d in saved["outbox"]] == [
        ("tornado-warning", "started")
    ]


def test_a_cancellation_without_vtec_does_not_start() -> None:
    sps = feature(None, event="Special Weather Statement", message="sps")
    sps["properties"]["messageType"] = "Cancel"
    assert parse(collection(sps), now=NOW, known={}) == {}


# Fixes from the ninth review


@pytest.mark.anyio
async def test_an_undecodable_point_file_keeps_the_state_and_starts(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture
) -> None:
    feed.queue(collection(feature([TOR])))
    first = poller_for(data_dir, feed)
    assert summary(await first.poll_once()) == [("started", KEY, None)]
    await first.aclose()
    (data_dir / POINT_FILE).write_bytes(b"\xff\xfe")
    poller = poller_for(data_dir, feed)
    assert list(poller.items) == [KEY]
    assert f"Could not read {POINT_FILE} (UnicodeDecodeError)" in caplog.text
    await poller.aclose()


def test_an_event_listed_inside_another_alert_does_not_expire_on_its_old_end() -> None:
    tracked = items_from(feature([TOR]))
    after_its_end = NOW + timedelta(hours=1)
    result = diff(tracked, {}, now=after_its_end, listed={"KOUN.TO.W.0042.2026"})
    assert result.changes == []
    assert "KOUN.TO.W.0042.2026" in result.tracked


def test_a_missing_point_file_is_not_called_a_move(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture
) -> None:
    (data_dir / STATE_FILE).write_text('{"version": 1, "items": {}}', encoding="utf-8")
    poller_for(data_dir, feed)
    assert f"{STATE_FILE} has no recorded location" in caplog.text
    assert "another location" not in caplog.text


@pytest.mark.anyio
async def test_a_point_file_that_could_not_be_written_is_written_by_a_later_poll(
    data_dir: Path, feed: Feed, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The location changed, and the point file cannot be written at first. That it
    # waits for the state to be saved is checked after a move, further on.
    (data_dir / POINT_FILE).write_text("36.1000,-97.4395", encoding="utf-8")
    real = storage.write_atomic
    refuse = {"on": True}

    def flaky(path: Path, text: str, *, private: bool) -> None:
        if refuse["on"] and path.name == POINT_FILE:
            raise OSError(errno.ENOSPC, "No space left on device")
        real(path, text, private=private)

    monkeypatch.setattr("stormhook.poller.write_atomic", flaky)
    feed.queue(collection(feature([TOR])))
    feed.queue(collection(feature([TOR])))
    poller = poller_for(data_dir, feed)
    await poller.poll_once()
    # The state for the new point is saved; the point file still names the old one,
    # so a restart now would start empty rather than load it for the wrong point.
    assert (data_dir / POINT_FILE).read_text(encoding="utf-8") == "36.1000,-97.4395"
    # Not given up on: the next poll writes it.
    refuse["on"] = False
    await poller.poll_once()
    await poller.aclose()
    assert (data_dir / POINT_FILE).read_text(encoding="utf-8").strip() == "35.2226,-97.4395"
    assert list(poller_for(data_dir, feed).items) == ["KOUN.TO.W.0042.2026"]


@pytest.mark.anyio
async def test_an_update_naming_a_recently_ended_alert_keeps_its_identity(
    data_dir: Path, feed: Feed
) -> None:
    # It ended as gone on New Year's Eve; an update naming it arrives just after.
    flood = feature(
        ["/O.NEW.KOUN.FL.W.0012.261231T2000Z-000000T0000Z/"],
        event="Flood Warning",
        message="fl1",
        sent="2026-12-31T20:00:00+00:00",
        expires="2027-01-01T08:00:00+00:00",
        ends=None,
    )
    update = feature(
        ["/O.CON.KOUN.FL.W.0012.000000T0000Z-000000T0000Z/"],
        event="Flood Warning",
        message="fl2",
        sent="2027-01-01T00:01:00+00:00",
        expires="2027-01-01T08:00:00+00:00",
        ends=None,
    )
    update["properties"]["references"] = [{"identifier": flood["properties"]["id"]}]
    for body in (collection(flood), collection(), collection(), collection(update)):
        feed.queue(body)
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    clock = [datetime(2026, 12, 31, 23, 58, tzinfo=UTC)]
    poller = AlertsPoller(config.load(data_dir), data_dir, client=client, clock=lambda: clock[0])
    for _ in range(3):
        await poller.poll_once()
    assert list(poller.ended) == ["KOUN.FL.W.0012.2026"]
    clock[0] = datetime(2027, 1, 1, 0, 2, tzinfo=UTC)
    changes = await poller.poll_once()
    await poller.aclose()
    assert summary(changes) == [("started", "KOUN.FL.W.0012.2026", None)]


def test_health_is_503_while_the_alerts_are_stale(data_dir: Path, feed: Feed) -> None:
    for _ in range(50):
        feed.fail()
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    elapsed = [0.0]
    poller = AlertsPoller(
        config.load(data_dir), data_dir, client=client, monotonic=lambda: elapsed[0], interval=0.01
    )
    elapsed[0] = 7200.0
    with TestClient(create_app(poller.service)) as http:
        for _ in range(100):
            health = http.get("/health")
            if health.status_code == 503:
                break
    assert health.status_code == 503
    assert health.json()["status"] == "stale"
    assert health.json()["stale_sources"] == ["nws.alerts"]


@pytest.mark.parametrize(
    ("parameters", "hail", "gust"),
    [
        ({"maxHailSize": "1.75", "maxWindGust": "70 MPH"}, 1.75, 70.0),
        ({"maxHailSize": ["1.75"], "maxWindGust": ["70 MPH"]}, 1.75, 70.0),
        ({"maxHailSize": [], "maxWindGust": ""}, None, None),
    ],
)
def test_a_parameter_as_a_bare_value_is_read_whole(
    parameters: dict[str, Any], hail: float | None, gust: float | None
) -> None:
    alert = feature([TOR])
    alert["properties"]["parameters"].update(parameters)
    item = parse(collection(alert), now=NOW, known={})["KOUN.TO.W.0042.2026"]
    assert item.tags.max_hail_size_in == hail
    assert item.tags.max_wind_gust_mph == gust


# Fixes from the tenth review

WC = "/O.NEW.KOUN.WC.W.0001.261205T2200Z-261206T1800Z/"
EC = "/O.NEW.KOUN.EC.W.0002.261205T2200Z-261206T1800Z/"


@pytest.mark.parametrize(
    ("event", "vtec", "key"),
    [
        ("Winter Storm Warning", [WC, WS], "KOUN.WS.W.0008.2026"),
        ("Wind Chill Warning", [WS, WC], "KOUN.WC.W.0001.2026"),
        ("Extreme Cold Warning", [WS, EC], "KOUN.EC.W.0002.2026"),
    ],
)
def test_the_event_name_picks_the_phenomena_too(event: str, vtec: list[str], key: str) -> None:
    alert = feature(vtec, event=event, ends="2026-12-06T12:00:00-06:00")
    assert list(parse(collection(alert), now=NOW, known={})) == [key]


def test_an_events_own_newer_message_outranks_another_alert_listing_it() -> None:
    tracked = items_from(feature([TOR]))
    over: dict[str, AlertItem] = {}
    assert parse(collection(_shortened()), now=NOW, known={}, over=over) == {}
    assert list(over) == ["KOUN.TO.W.0042.2026"]
    result = diff(tracked, {}, now=NOW, over=over, listed={"KOUN.TO.W.0042.2026"})
    assert summary(result.changes) == [("ended", "KOUN.TO.W.0042.2026", "expired")]
    assert result.changes[0].item.message_id.endswith("test002.001.1")


def test_an_event_listed_inside_another_alert_carries_its_year() -> None:
    extra: list[str] = []
    host = feature(
        [WS, "/O.CON.KOUN.FL.W.0001.270102T0000Z-000000T0000Z/"],
        event="Winter Storm Warning",
        sent="2027-01-02T01:00:00+00:00",
        expires="2027-01-02T12:00:00+00:00",
        ends="2027-01-02T18:00:00+00:00",
    )
    parse(collection(host), now=datetime(2027, 1, 2, 2, tzinfo=UTC), known={}, extra=extra)
    assert extra == ["KOUN.FL.W.0001.2027"]


@pytest.mark.anyio
async def test_an_unreadable_point_file_is_rewritten(data_dir: Path, feed: Feed) -> None:
    (data_dir / POINT_FILE).write_bytes(b"\xff\xfe")
    feed.queue(collection())
    poller = poller_for(data_dir, feed)
    await poller.poll_once()
    await poller.aclose()
    assert (data_dir / POINT_FILE).read_text(encoding="utf-8").strip() == "35.2226,-97.4395"


def test_staleness_is_worked_out_when_asked(data_dir: Path, feed: Feed) -> None:
    elapsed = [0.0]
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    poller = AlertsPoller(
        config.load(data_dir), data_dir, client=client, monotonic=lambda: elapsed[0]
    )
    assert not poller.stale
    # No poll has finished, as when one hangs; time passing alone makes it stale.
    elapsed[0] = 3600.0
    assert poller.stale


def test_a_vtec_value_sent_as_a_string_is_one_vtec_string() -> None:
    alert = feature(None, VTEC=TOR)  # type: ignore[arg-type]
    assert list(parse(collection(alert), now=NOW, known={})) == ["KOUN.TO.W.0042.2026"]


def test_a_product_without_vtec_ends_at_its_expiry_whatever_its_ends() -> None:
    sps = feature(
        None,
        event="Special Weather Statement",
        expires="2026-12-05T16:50:00-06:00",
        ends="2026-12-05T18:00:00-06:00",
    )
    assert parse(collection(sps), now=NOW, known={}) == {}


# Fixes from the eleventh review

KEY = "KOUN.TO.W.0042.2026"


def _shortened() -> dict[str, Any]:
    # A later message that moves the end into the past, listed beside the message
    # it should have replaced.
    return feature(
        [TOR.replace("NEW", "CON")],
        message="002",
        sent=LATER,
        ends="2026-12-05T16:58:00-06:00",
    )


def test_a_later_message_that_is_over_outranks_an_older_one_still_listed() -> None:
    body = collection(feature([TOR]), _shortened())
    assert parse(body, now=NOW, known={}) == {}
    over: dict[str, AlertItem] = {}
    current = parse(body, now=NOW, known={}, over=over)
    assert current == {}
    assert diff({}, current, now=NOW, over=over).changes == []
    result = diff(items_from(feature([TOR])), current, now=NOW, over=over)
    assert summary(result.changes) == [("ended", KEY, "expired")]
    assert result.changes[0].item.message_id.endswith("test002.001.1")


def test_a_segment_that_is_over_does_not_end_one_sent_with_it() -> None:
    # Two segments of one product share a sent time; only a later message outranks.
    ended = feature([TOR], message="002", ends="2026-12-05T16:58:00-06:00")
    items = parse(collection(feature([TOR]), ended), now=NOW, known={})
    assert list(items) == [KEY]
    assert items[KEY].message_id.endswith("test001.001.1")


def test_a_test_product_is_not_an_item_whatever_its_status() -> None:
    drill = feature([TOR.replace("/O.", "/T.")])
    assert parse(collection(drill), now=NOW, known={}) == {}


def test_a_test_string_beside_an_operational_one_does_not_hide_it() -> None:
    mixed = feature([TOR.replace("/O.", "/T.").replace("0042", "0099"), TOR])
    assert list(parse(collection(mixed), now=NOW, known={})) == [KEY]


@pytest.mark.parametrize("letter", ["E", "X"])
def test_an_experimental_event_is_tracked_like_an_operational_one(letter: str) -> None:
    # One list of event numbers serves every product class, so the identity is the
    # same; an experimental product's content still reflects real conditions.
    new = feature([TOR.replace("/O.", f"/{letter}.")])
    update = feature([TOR.replace("/O.NEW", f"/{letter}.CON")], message="002", sent=LATER)
    expiry = feature([TOR.replace("/O.NEW", f"/{letter}.EXP")], message="003", sent=LATER)
    assert list(parse(collection(new), now=NOW, known={})) == [KEY]
    assert parse(collection(update), now=NOW, known={})[KEY].vtec_action == "CON"
    assert parse(collection(expiry), now=NOW, known={}) == {}


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["issued_at", "expires_at", "ends_at"])
async def test_a_state_file_with_a_time_without_a_zone_starts_from_nothing(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    feed.queue(collection(feature([TOR])))
    first = poller_for(data_dir, feed)
    await first.poll_once()
    await first.aclose()
    path = data_dir / STATE_FILE
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["items"][KEY][name] = "2026-12-05T22:47:00"
    path.write_text(json.dumps(saved), encoding="utf-8")
    again = poller_for(data_dir, feed)
    assert again.items == {}
    assert f"Could not read {STATE_FILE} (ValidationError)" in caplog.text
    # And polling works from there, where a zoneless time once failed every poll.
    feed.queue(collection(feature([TOR])))
    assert summary(await again.poll_once()) == [("started", KEY, None)]
    await again.aclose()


def test_an_event_with_no_ends_takes_the_end_time_in_its_vtec() -> None:
    alert = feature([TOR], ends=None, expires="2026-12-05T16:50:00-06:00")
    item = parse(collection(alert), now=NOW, known={})[KEY]
    assert item.ends_at == datetime(2026, 12, 5, 23, 45, tzinfo=UTC)
    over: dict[str, AlertItem] = {}
    assert parse(collection(alert), now=NOW + timedelta(hours=1), known={}, over=over) == {}
    assert list(over) == [KEY]


def test_a_vtec_end_time_that_is_no_date_leaves_the_event_without_an_end() -> None:
    alert = feature([TOR.replace("261205T2345Z", "269999T9999Z")], ends=None)
    assert parse(collection(alert), now=NOW, known={})[KEY].ends_at is None


# NWS Instruction 10-1703, section 2.1.6: an event first issued in one year keeps that
# year's number "even if the Event Beginning Time is in the new year". Its example is
# a Winter Storm Watch issued at 2100 UTC on 31 December that begins on 2 January.
WATCH = "KOUN.WS.A.0007"


def _watch(action: str, begins: str, *, message: str, sent: str) -> dict[str, Any]:
    return feature(
        [f"/O.{action}.{WATCH}.{begins}-270103T0000Z/"],
        event="Winter Storm Watch",
        message=message,
        sent=sent,
        expires="2027-01-02T12:00:00+00:00",
        ends="2027-01-03T00:00:00+00:00",
    )


def _issued_in_december() -> dict[str, AlertItem]:
    first = _watch("NEW", "270102T0600Z", message="w1", sent="2026-12-31T21:00:00+00:00")
    return parse(collection(first), now=datetime(2026, 12, 31, 22, tzinfo=UTC), known={})


def test_an_event_is_keyed_by_the_year_it_was_issued_not_the_year_it_begins() -> None:
    assert list(_issued_in_december()) == [f"{WATCH}.2026"]


@pytest.mark.parametrize("begins", ["270102T0600Z", "000000T0000Z"])
@pytest.mark.parametrize("where", ["references", "expiredReferences"])
def test_a_january_update_of_a_december_event_keeps_its_year(begins: str, where: str) -> None:
    known = _issued_in_december()
    named = known[f"{WATCH}.2026"].message_id
    update = _watch("CON", begins, message="w2", sent="2027-01-02T09:00:00+00:00")
    if where == "references":
        update["properties"]["references"] = [{"identifier": named}]
    else:
        # Messages past their expiry move here, as one string of triples.
        update["properties"]["parameters"]["expiredReferences"] = [
            "w-nws.webmaster@noaa.gov,urn:oid:2.49.0.1.840.0.other.001.1,"
            "2026-12-31T09:00:00-06:00 "
            f"w-nws.webmaster@noaa.gov,{named},2026-12-31T15:00:00-06:00"
        ]
    items = parse(collection(update), now=datetime(2027, 1, 2, 10, tzinfo=UTC), known=known)
    assert list(items) == [f"{WATCH}.2026"]


def test_a_january_update_naming_nothing_is_this_years_event() -> None:
    # Louder, not quieter: without a named message it cannot be told from an update
    # of this year's event with the same number, whose NEW stormhook missed.
    update = _watch("CON", "270102T0600Z", message="w2", sent="2027-01-01T09:00:00+00:00")
    items = parse(
        collection(update), now=datetime(2027, 1, 1, 10, tzinfo=UTC), known=_issued_in_december()
    )
    assert list(items) == [f"{WATCH}.2027"]


def test_decembers_event_and_januarys_first_with_its_number_stay_apart() -> None:
    def ice(message: str, sent: str, begins: str) -> dict[str, Any]:
        return feature(
            [f"/O.NEW.KOUN.IS.W.0001.{begins}-270108T0000Z/"],
            event="Ice Storm Warning",
            message=message,
            sent=sent,
            expires="2027-01-07T00:00:00+00:00",
            ends="2027-01-08T00:00:00+00:00",
        )

    body = collection(
        ice("old", "2026-12-31T21:00:00+00:00", "270101T0600Z"),
        ice("new", "2027-01-04T21:00:00+00:00", "270105T0600Z"),
    )
    items = parse(body, now=datetime(2027, 1, 4, 22, tzinfo=UTC), known={})
    assert sorted(items) == ["KOUN.IS.W.0001.2026", "KOUN.IS.W.0001.2027"]


@pytest.mark.anyio
async def test_recovering_from_a_bug_is_not_called_a_fetch(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    real = diff
    calls: list[None] = []

    def broken_once(*args: Any, **kwargs: Any) -> Any:
        calls.append(None)
        if len(calls) == 1:
            raise KeyError("x")
        return real(*args, **kwargs)

    def stop(request: httpx2.Request) -> httpx2.Response:
        raise asyncio.CancelledError

    monkeypatch.setattr("stormhook.poller.diff", broken_once)
    feed.queue(collection())
    feed.queue(collection())
    feed.responses.append(stop)
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    poller = AlertsPoller(config.load(data_dir), data_dir, client=client, interval=0)
    with pytest.raises(asyncio.CancelledError):
        await poller.service.run()
    await poller.aclose()
    assert [r.getMessage() for r in caplog.records] == [
        "Polling NWS alerts failed (KeyError)",
        "Polling NWS alerts works again after 1 failed attempt",
    ]


@pytest.mark.anyio
async def test_a_move_behind_an_unreadable_point_file_ends_the_old_alerts_as_gone(
    data_dir: Path, feed: Feed
) -> None:
    # The state is kept when the point file cannot be read, so a move made at the
    # same time is not seen: the old point's alerts end here, as gone.
    feed.queue(collection(feature([TOR])))
    first = poller_for(data_dir, feed)
    await first.poll_once()
    await first.aclose()
    (data_dir / POINT_FILE).write_bytes(b"\xff\xfe")
    (data_dir / config.SECRETS_FILE).write_text(
        SECRETS_TOML.replace(str(LATITUDE), "36.1540"), encoding="utf-8"
    )
    moved = poller_for(data_dir, feed)
    assert list(moved.items) == [KEY]
    feed.queue(collection())
    feed.queue(collection())
    assert await moved.poll_once() == []
    assert summary(await moved.poll_once()) == [("ended", KEY, "gone")]
    await moved.aclose()
    assert (data_dir / POINT_FILE).read_text(encoding="utf-8").startswith("36.1540,")


# Fixes from the twelfth review

HOUR_LATER = NOW + timedelta(hours=1)


def test_an_event_past_its_end_does_not_expire_while_some_alert_cannot_be_read() -> None:
    # The unread alert may be the message that extended it.
    held = diff(items_from(feature([TOR])), {}, now=HOUR_LATER, complete=False)
    assert held.changes == []
    assert KEY in held.tracked
    after = diff(held.tracked, {}, now=HOUR_LATER, missing=held.missing)
    assert summary(after.changes) == [("ended", KEY, "expired")]


def test_expiry_is_held_back_by_unreadable_alerts_only_for_so_long() -> None:
    result = diff(items_from(feature([TOR])), {}, now=HOUR_LATER, complete=False)
    for _ in range(GIVE_UP_MISSES - 2):
        result = diff(result.tracked, {}, now=HOUR_LATER, missing=result.missing, complete=False)
        assert result.changes == []
    last = diff(result.tracked, {}, now=HOUR_LATER, missing=result.missing, complete=False)
    assert summary(last.changes) == [("ended", KEY, "expired")]


def test_a_product_without_vtec_expires_whatever_cannot_be_read() -> None:
    # Keyed by its message, it has no later message that could have extended it.
    sps = feature(event="Special Weather Statement", ends=None)
    result = diff(items_from(sps), {}, now=HOUR_LATER, complete=False)
    assert summary(result.changes) == [("ended", sps["properties"]["id"], "expired")]


def _cut_short() -> dict[str, AlertItem]:
    # Message 002 as tracked while it was still in force, two minutes before its end.
    return parse(collection(_shortened()), now=datetime(2026, 12, 5, 22, 56, tzinfo=UTC), known={})


def test_an_event_past_its_end_is_not_kept_by_an_older_message_still_listed() -> None:
    older = items_from(feature([TOR]))
    result = diff(_cut_short(), older, now=NOW)
    assert summary(result.changes) == [("ended", KEY, "expired")]
    assert result.changes[0].item.message_id.endswith("test002.001.1")
    # Nor does the older message, listed for as long as it likes, start it again.
    for _ in range(3):
        result = diff(
            result.tracked, older, now=NOW, ended=result.ended, returning=result.returning
        )
        assert result.changes == []
        assert result.tracked == {}


def test_an_older_message_does_not_end_an_event_while_some_alert_cannot_be_read() -> None:
    result = diff(_cut_short(), items_from(feature([TOR])), now=NOW, complete=False)
    assert result.changes == []
    assert result.tracked[KEY].message_id.endswith("test002.001.1")


def test_an_event_over_by_its_later_message_is_not_restarted_by_an_older_one() -> None:
    older = items_from(feature([TOR]))
    over: dict[str, AlertItem] = {}
    assert parse(collection(_shortened()), now=NOW, known={}, over=over) == {}
    result = diff(older, {}, now=NOW, over=over)
    assert summary(result.changes) == [("ended", KEY, "expired")]
    # The feed drops the later message and goes on listing the older one.
    for _ in range(3):
        result = diff(
            result.tracked, older, now=NOW, ended=result.ended, returning=result.returning
        )
        assert result.changes == []


def test_an_alert_gone_within_its_end_time_restarts_from_an_older_message() -> None:
    # Its last version is still within its own end time, so nothing says it is
    # over: an older message listed twice in a row has really come back.
    newer = items_from(feature([TOR.replace("NEW", "CON")], message="002", sent=LATER))
    once = diff(newer, {}, now=NOW)
    gone = diff(once.tracked, {}, now=NOW, missing=once.missing)
    assert summary(gone.changes) == [("ended", KEY, "gone")]
    older = items_from(feature([TOR]))
    held = diff({}, older, now=NOW, ended=gone.ended)
    assert held.changes == []
    back = diff({}, older, now=NOW, ended=held.ended, returning=held.returning)
    assert summary(back.changes) == [("started", KEY, None)]


def test_a_tracked_segment_past_its_end_gives_way_to_one_sent_with_it() -> None:
    # Two segments of one product, one sent time. The tracked one passes its end
    # while its sibling is still in force: that is not a later message's word, and
    # the event goes on under the sibling.
    ended = feature([TOR], message="002", ends="2026-12-05T16:58:00-06:00")
    tracked = parse(collection(ended), now=datetime(2026, 12, 5, 22, 56, tzinfo=UTC), known={})
    over: dict[str, AlertItem] = {}
    current = parse(collection(feature([TOR]), ended), now=NOW, known={}, over=over)
    result = diff(tracked, current, now=NOW, over=over)
    assert summary(result.changes) == [("updated", KEY, None)]
    assert result.tracked[KEY].message_id.endswith("test001.001.1")


# Fixes from the thirteenth review


@pytest.mark.parametrize("where", ["references", "expiredReferences"])
@pytest.mark.parametrize("begins", ["270102T0600Z", "000000T0000Z"])
def test_a_december_event_first_seen_in_january_keeps_its_year(where: str, begins: str) -> None:
    # Nothing is tracked, as at a first start. The messages it names say when its
    # chain began, and a chain begins with the NEW message.
    update = _watch("CON", begins, message="w3", sent="2027-01-02T04:00:00+00:00")
    if where == "references":
        update["properties"]["references"] = [
            {"identifier": "urn:oid:never-seen-w1", "sent": "2026-12-31T21:00:00+00:00"},
            {"identifier": "urn:oid:never-seen-w2", "sent": "2027-01-01T09:00:00+00:00"},
        ]
    else:
        update["properties"]["parameters"]["expiredReferences"] = [
            "w-nws.webmaster@noaa.gov,urn:oid:never-seen-w1,2026-12-31T15:00:00-06:00"
        ]
    items = parse(collection(update), now=datetime(2027, 1, 2, 5, tzinfo=UTC), known={})
    assert list(items) == [f"{WATCH}.2026"]


def test_what_a_message_names_does_not_date_one_of_its_several_events() -> None:
    # The messages named are the message's. With two events in it, an old one
    # among them may belong to the other event.
    extra: list[str] = []
    host = feature(
        [WS, "/O.CON.KOUN.FL.W.0001.270102T0000Z-000000T0000Z/"],
        event="Winter Storm Warning",
        sent="2027-01-02T01:00:00+00:00",
        expires="2027-01-02T12:00:00+00:00",
        ends="2027-01-02T18:00:00+00:00",
    )
    host["properties"]["references"] = [
        {"identifier": "urn:oid:never-seen-w1", "sent": "2026-12-31T21:00:00+00:00"}
    ]
    parse(collection(host), now=datetime(2027, 1, 2, 2, tzinfo=UTC), known={}, extra=extra)
    assert extra == ["KOUN.FL.W.0001.2027"]


def _long(message: str = "001") -> dict[str, Any]:
    # A message whose own end is days away.
    return feature(
        [TOR.replace("261205T2345Z", "261209T0000Z")],
        message=message,
        expires="2026-12-09T00:00:00+00:00",
        ends="2026-12-09T00:00:00+00:00",
    )


def test_an_older_message_listed_for_days_never_restarts_an_event_cut_short() -> None:
    over: dict[str, AlertItem] = {}
    assert parse(collection(_shortened()), now=NOW, known={}, over=over) == {}
    result = diff(items_from(_long()), {}, now=NOW, over=over)
    assert summary(result.changes) == [("ended", KEY, "expired")]
    for hours in range(6, 73, 6):
        now = NOW + timedelta(hours=hours)
        listed = parse(collection(_long()), now=now, known={})
        assert list(listed) == [KEY]
        result = diff(
            result.tracked, listed, now=now, ended=result.ended, returning=result.returning
        )
        assert result.changes == []


@pytest.mark.anyio
async def test_the_renewed_memory_of_an_ended_alert_is_saved(data_dir: Path, feed: Feed) -> None:
    # Or a restart during a long hold would load a memory that has lapsed.
    feed.queue(collection(_long()))
    feed.queue(collection(_long(), _shortened()))
    feed.queue(collection(_long()))
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    clock = [NOW]
    poller = AlertsPoller(config.load(data_dir), data_dir, client=client, clock=lambda: clock[0])
    await poller.poll_once()
    assert summary(await poller.poll_once()) == [("ended", KEY, "expired")]
    clock[0] = NOW + timedelta(hours=13)
    assert await poller.poll_once() == []
    await poller.aclose()
    saved = json.loads((data_dir / STATE_FILE).read_text(encoding="utf-8"))
    until = datetime.fromisoformat(saved["ended"][KEY]["until"])
    assert until == NOW + timedelta(hours=37)


def _sibling(ends: str) -> dict[str, Any]:
    # Another segment of the product that carried message 001: the same sent time,
    # a greater message id, an earlier end.
    return feature([TOR], message="002", ends=ends)


def test_a_tracked_segment_is_not_ended_by_one_sent_with_it_that_is_over() -> None:
    over: dict[str, AlertItem] = {}
    current = parse(collection(_sibling("2026-12-05T16:58:00-06:00")), now=NOW, known={}, over=over)
    assert current == {}
    result = diff(items_from(feature([TOR])), current, now=NOW, over=over)
    assert result.changes == []
    assert KEY in result.tracked


def test_of_segments_sent_together_the_one_that_ends_last_is_the_item() -> None:
    short = _sibling("2026-12-05T17:30:00-06:00")
    for order in ((feature([TOR]), short), (short, feature([TOR]))):
        items = parse(collection(*order), now=NOW, known={})
        assert items[KEY].message_id.endswith("test001.001.1")


def test_a_tracked_segment_gives_way_to_one_sent_with_it_that_ends_later() -> None:
    short = _sibling("2026-12-05T17:30:00-06:00")
    result = diff(items_from(short), items_from(feature([TOR]), short), now=NOW)
    assert summary(result.changes) == [("updated", KEY, None)]
    assert result.tracked[KEY].message_id.endswith("test001.001.1")
    again = diff(result.tracked, items_from(feature([TOR]), short), now=NOW)
    assert again.changes == []


def test_an_older_message_beside_an_unreadable_alert_keeps_an_event_only_so_long() -> None:
    older = items_from(feature([TOR]))
    result = diff(_cut_short(), older, now=NOW, complete=False)
    for _ in range(GIVE_UP_MISSES - 2):
        result = diff(result.tracked, older, now=NOW, missing=result.missing, complete=False)
        assert result.changes == []
    last = diff(result.tracked, older, now=NOW, missing=result.missing, complete=False)
    assert summary(last.changes) == [("ended", KEY, "expired")]


def test_a_later_message_that_is_over_ends_nothing_while_some_alert_cannot_be_read() -> None:
    # The unread alert may be a later message still, one that extended the event.
    over: dict[str, AlertItem] = {}
    assert parse(collection(_shortened()), now=NOW, known={}, over=over) == {}
    held = diff(items_from(feature([TOR])), {}, now=NOW, over=over, complete=False)
    assert held.changes == []
    assert held.tracked[KEY].message_id.endswith("test001.001.1")
    # The later message is remembered while the end waits, and ends it without being
    # listed again.
    assert held.waiting[KEY].message_id.endswith("test002.001.1")
    after = diff(held.tracked, {}, now=NOW, missing=held.missing, waiting=held.waiting)
    assert summary(after.changes) == [("ended", KEY, "expired")]
    assert after.changes[0].item.message_id.endswith("test002.001.1")


def test_staleness_does_not_follow_a_step_of_the_wall_clock(data_dir: Path, feed: Feed) -> None:
    # A Raspberry Pi has no clock of its own; its time jumps when NTP first syncs.
    clock = [NOW]
    elapsed = [100.0]
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    poller = AlertsPoller(
        config.load(data_dir),
        data_dir,
        client=client,
        clock=lambda: clock[0],
        monotonic=lambda: elapsed[0],
    )
    clock[0] = NOW + timedelta(hours=1)
    assert not poller.stale
    elapsed[0] += 11 * 60
    clock[0] = NOW - timedelta(hours=1)
    assert poller.stale


def test_the_shortest_alert_staleness_limit_outlasts_two_failed_fetches(data_dir: Path) -> None:
    # Between two good fetches with two failures in a row: three waits, each
    # followed by a fetch that takes its whole deadline.
    assert config.NWS_ALERTS_MINUTES_MIN * 60 > 3 * (POLL_SECONDS + DEADLINE_SECONDS)
    path = data_dir / config.CONFIG_FILE

    def limit(minutes: int) -> None:
        path.write_text(
            f"{CONFIG_TOML}\n[staleness]\nnws_alerts_minutes = {minutes}\n", encoding="utf-8"
        )

    limit(config.NWS_ALERTS_MINUTES_MIN - 1)
    with pytest.raises(config.ConfigError):
        config.load(data_dir)
    limit(config.NWS_ALERTS_MINUTES_MIN)
    least = config.load(data_dir).config.staleness.nws_alerts_minutes
    assert least == config.NWS_ALERTS_MINUTES_MIN


# Fixes from the property tests

SEVERE_NEW = "/O.NEW.KOUN.SV.W.0100.261205T2245Z-261206T0100Z/"


def _listing(tornado_end: str) -> dict[str, Any]:
    # A severe thunderstorm warning in force until 01:00Z that also lists the tornado
    # warning, with the end it gives it.
    return feature(
        [SEVERE_NEW, f"/O.CON.KOUN.TO.W.0042.000000T0000Z-{tornado_end}/"],
        event="Severe Thunderstorm Warning",
        message="sv",
        sent=LATER,
        expires="2026-12-06T01:00:00+00:00",
        ends="2026-12-06T01:00:00+00:00",
    )


def test_an_event_listed_inside_another_alert_ends_by_the_end_that_alert_gives_it() -> None:
    tracked = items_from(feature([TOR]))
    extra: list[str] = []
    listing: list[str] = []
    current = parse(
        collection(_listing("261205T2255Z")),
        now=NOW,
        known=tracked,
        extra=extra,
        listing=listing,
    )
    assert extra == listing == []
    listed = set(tracked).intersection(listing)
    once = diff(tracked, current, now=NOW, listed=listed)
    assert summary(once.changes) == [("started", "KOUN.SV.W.0100.2026", None)]
    twice = diff(once.tracked, current, now=NOW, missing=once.missing, listed=listed)
    assert summary(twice.changes) == [("ended", KEY, "gone")]


def test_an_event_listed_inside_another_alert_with_no_end_stays() -> None:
    tracked = items_from(feature([TOR]))
    extra: list[str] = []
    listing: list[str] = []
    parse(
        collection(_listing("000000T0000Z")),
        now=NOW,
        known=tracked,
        extra=extra,
        listing=listing,
    )
    assert extra == listing == [KEY]


def _remembered(result: Any, older: dict[str, AlertItem], now: datetime) -> None:
    # The feed goes on listing only an older message; it must not start the event.
    for _ in range(3):
        result = diff(
            result.tracked, older, now=now, ended=result.ended, returning=result.returning
        )
        assert result.changes == []


def test_a_later_message_that_is_over_is_remembered_for_an_event_not_tracked() -> None:
    over: dict[str, AlertItem] = {}
    assert parse(collection(_shortened()), now=NOW, known={}, over=over) == {}
    result = diff({}, {}, now=NOW, over=over)
    assert result.changes == []
    _remembered(result, items_from(feature([TOR])), NOW)


def test_a_later_message_that_is_over_replaces_the_memory_of_an_older_one() -> None:
    once = diff(items_from(feature([TOR])), {}, now=NOW)
    gone = diff(once.tracked, {}, now=NOW, missing=once.missing)
    assert summary(gone.changes) == [("ended", KEY, "gone")]
    over: dict[str, AlertItem] = {}
    parse(collection(_shortened()), now=NOW, known={}, over=over)
    result = diff({}, {}, now=NOW, ended=gone.ended, over=over)
    assert result.changes == []
    _remembered(result, items_from(feature([TOR])), NOW)


def test_the_memory_is_renewed_while_a_later_message_that_is_over_is_listed() -> None:
    over: dict[str, AlertItem] = {}
    parse(collection(_shortened()), now=NOW, known={}, over=over)
    ended = diff(items_from(_long()), {}, now=NOW, over=over)
    assert summary(ended.changes) == [("ended", KEY, "expired")]
    later = NOW + timedelta(hours=22)
    again: dict[str, AlertItem] = {}
    parse(collection(_shortened()), now=later, known={}, over=again)
    result = diff({}, {}, now=later, ended=ended.ended, over=again)
    assert result.changes == []
    last = NOW + timedelta(hours=25)
    _remembered(result, parse(collection(_long()), now=last, known={}), last)


def test_a_product_without_vtec_that_is_over_is_not_remembered() -> None:
    over: dict[str, AlertItem] = {}
    statement = feature(event="Special Weather Statement", expires="2026-12-05T16:50:00-06:00")
    assert parse(collection(statement), now=NOW, known={}, over=over) == {}
    assert diff({}, {}, now=NOW, over=over).ended == {}


@pytest.mark.anyio
async def test_a_later_message_that_is_over_is_saved_once_while_listed(
    data_dir: Path, feed: Feed, monkeypatch: pytest.MonkeyPatch
) -> None:
    writes: list[str] = []

    def counting(path: Path, text: str, *, private: bool) -> None:
        writes.append(path.name)
        storage.write_atomic(path, text, private=private)

    monkeypatch.setattr("stormhook.poller.write_atomic", counting)
    for _ in range(3):
        feed.queue(collection(_shortened()))
    clock = [NOW]
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    poller = AlertsPoller(config.load(data_dir), data_dir, client=client, clock=lambda: clock[0])
    writes.clear()
    for i in range(3):
        # Thirty seconds apart, so a memory renewed on every response is a new one.
        clock[0] = NOW + timedelta(seconds=30 * i)
        assert await poller.poll_once() == []
    await poller.aclose()
    assert writes.count(STATE_FILE) == 1
    assert KEY in poller.ended


def test_a_lagging_response_does_not_end_an_event_tracked_on_a_later_version() -> None:
    # Tracked on a message sent after the one that cut the event short; a response
    # that is behind lists the first message beside the one that cut it short.
    resumed = items_from(
        feature(
            ["/O.EXT.KOUN.TO.W.0042.000000T0000Z-261205T2355Z/"],
            message="003",
            sent="2026-12-05T16:57:00-06:00",
            expires="2026-12-05T17:55:00-06:00",
            ends="2026-12-05T17:55:00-06:00",
        )
    )
    current = parse(collection(feature([TOR]), _shortened()), now=NOW, known=resumed)
    assert list(current) == [KEY]
    result = diff(resumed, current, now=NOW)
    result = diff(result.tracked, current, now=NOW, missing=result.missing)
    assert result.changes == []
    assert result.tracked[KEY].message_id.endswith("test003.001.1")


def test_an_event_back_from_an_older_message_keeps_its_later_version() -> None:
    # Gone while its later version was in force, then listed again, twice, only by a
    # response that is behind. It starts on the version it had, which the next such
    # response cannot end.
    resumed = items_from(
        feature(
            ["/O.EXT.KOUN.TO.W.0042.000000T0000Z-261205T2355Z/"],
            message="003",
            sent="2026-12-05T16:57:00-06:00",
            expires="2026-12-05T17:55:00-06:00",
            ends="2026-12-05T17:55:00-06:00",
        )
    )
    once = diff(resumed, {}, now=NOW)
    gone = diff(once.tracked, {}, now=NOW, missing=once.missing)
    assert summary(gone.changes) == [("ended", KEY, "gone")]
    result = gone
    changes = []
    for _ in range(3):
        known = {k: e.item for k, e in result.ended.items()} | result.tracked
        over: dict[str, AlertItem] = {}
        current = parse(collection(feature([TOR]), _shortened()), now=NOW, known=known, over=over)
        result = diff(
            result.tracked,
            current,
            now=NOW,
            ended=result.ended,
            returning=result.returning,
            over=over,
        )
        changes += result.changes
    assert summary(changes) == [("started", KEY, None)]
    assert changes[0].item.message_id.endswith("test003.001.1")


# Fixes from the fifteenth review


def _storm(ends: str) -> dict[str, Any]:
    # A winter storm warning that also lists a live advisory ending sooner, with the
    # message's own ends following the advisory.
    return feature(
        [
            "/O.CON.KOUN.WS.W.0008.000000T0000Z-261206T1200Z/",
            "/O.CON.KOUN.WW.Y.0012.000000T0000Z-261205T2330Z/",
        ],
        event="Winter Storm Warning",
        ends=ends,
        expires="2026-12-06T12:00:00+00:00",
    )


def test_of_several_live_events_the_item_ends_when_its_own_event_does() -> None:
    storm = _storm("2026-12-05T23:30:00+00:00")
    item = parse(collection(storm), now=NOW, known={})["KOUN.WS.W.0008.2026"]
    assert item.ends_at == datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    # Past the advisory's end, the warning is still in force.
    later = parse(collection(storm), now=NOW + timedelta(hours=1), known={})
    assert list(later) == ["KOUN.WS.W.0008.2026"]


def test_beside_an_ending_event_the_item_keeps_the_messages_own_end() -> None:
    upgrade = feature(
        [
            "/O.UPG.KOUN.WW.Y.0012.000000T0000Z-261206T1200Z/",
            "/O.EXA.KOUN.WS.W.0008.000000T0000Z-261206T1800Z/",
        ],
        event="Winter Storm Warning",
        ends="2026-12-06T15:00:00+00:00",
        expires="2026-12-06T12:00:00+00:00",
    )
    item = parse(collection(upgrade), now=NOW, known={})["KOUN.WS.W.0008.2026"]
    assert item.ends_at == datetime(2026, 12, 6, 15, 0, tzinfo=UTC)


def test_health_is_503_when_a_trigger_needs_polling_and_none_runs() -> None:
    with TestClient(create_app(None, needs_polling=True)) as http:
        health = http.get("/health")
    assert health.status_code == 503
    assert health.json()["status"] == "not polling"
    with TestClient(create_app(None)) as http:
        assert http.get("/health").status_code == 200


def test_a_staleness_limit_below_the_least_is_refused_by_name_and_bound(data_dir: Path) -> None:
    path = data_dir / config.CONFIG_FILE
    path.write_text(f"{CONFIG_TOML}\n[staleness]\nnws_alerts_minutes = 2\n", encoding="utf-8")
    with pytest.raises(config.ConfigError) as caught:
        config.load(data_dir)
    assert str(caught.value) == (
        "config.toml: staleness.nws_alerts_minutes: Input should be greater than or equal to 3"
    )


def _dated(body: Any, date: str) -> Callable[[httpx2.Request], httpx2.Response]:
    return lambda request: httpx2.Response(200, json=body, headers={"Date": date})


ENDED_AT_2200 = feature(
    ["/O.CON.KOUN.TO.W.0042.000000T0000Z-261205T2200Z/"],
    ends="2026-12-05T16:00:00-06:00",
    expires="2026-12-05T16:00:00-06:00",
)


@pytest.mark.anyio
async def test_a_wall_clock_far_off_the_apis_is_not_trusted(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture
) -> None:
    # The Pi's clock is five hours behind before NTP syncs; by the API's clock this
    # warning ended an hour ago.
    caplog.set_level(logging.INFO, logger="stormhook")
    for _ in range(2):
        feed.responses.append(_dated(collection(ENDED_AT_2200), "Sat, 05 Dec 2026 23:00:00 GMT"))
    feed.responses.append(_dated(collection(), "Sat, 05 Dec 2026 18:00:30 GMT"))
    poller = poller_for(data_dir, feed, now=NOW - timedelta(hours=5))
    assert await poller.poll_once() == []
    assert await poller.poll_once() == []
    assert await poller.poll_once() == []
    await poller.aclose()
    messages = [r.getMessage() for r in caplog.records]
    assert (
        messages.count(
            "The system clock is 300 minutes off the time a source's server gave;"
            " judging by the server's time"
        )
        == 1
    )
    assert "The system clock agrees with the sources' servers again" in messages


@pytest.mark.anyio
@pytest.mark.parametrize("date", ["not a date", "Sat, 05 Dec 2026 18:00:00 -0000"])
async def test_a_date_that_cannot_be_trusted_leaves_the_wall_clock(
    data_dir: Path, feed: Feed, date: str, caplog: pytest.LogCaptureFixture
) -> None:
    # Five hours behind the wall clock, if it were believed: the warning, over at
    # 22:00 by the wall clock, would start. The poll must not fail either.
    caplog.set_level(logging.INFO, logger="stormhook")
    feed.responses.append(_dated(collection(ENDED_AT_2200), date))
    poller = poller_for(data_dir, feed)
    assert await poller.poll_once() == []
    await poller.aclose()
    assert "system clock" not in caplog.text


@pytest.mark.anyio
async def test_the_wait_counts_from_the_end_of_the_request(
    data_dir: Path, feed: Feed, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The request takes five seconds and saving the state twenty; the next request
    # is thirty seconds after the last one ended, not after it began or after the save.
    elapsed = [0.0]
    waits: list[float] = []

    def slow_feed(request: httpx2.Request) -> httpx2.Response:
        elapsed[0] += 5.0
        return feed(request)

    def slow_write(path: Path, text: str, *, private: bool) -> None:
        elapsed[0] += 20.0
        storage.write_atomic(path, text, private=private)

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        raise asyncio.CancelledError

    monkeypatch.setattr("stormhook.poller.write_atomic", slow_write)
    monkeypatch.setattr("stormhook.poller.asyncio.sleep", sleep)
    feed.queue(collection(feature([TOR])))
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(slow_feed))
    poller = AlertsPoller(
        config.load(data_dir), data_dir, client=client, monotonic=lambda: elapsed[0]
    )
    with pytest.raises(asyncio.CancelledError):
        await poller.service.run()
    await poller.aclose()
    assert waits == [POLL_SECONDS - 20.0]


def test_an_app_with_a_poller_cannot_start_twice(data_dir: Path, feed: Feed) -> None:
    for _ in range(50):
        feed.fail()
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    poller = AlertsPoller(config.load(data_dir), data_dir, client=client, interval=0.01)
    app = create_app(poller.service)
    with TestClient(app):
        pass
    with pytest.raises(RuntimeError, match="once"), TestClient(app):
        pass


# Fixes from the sixteenth review


@pytest.mark.anyio
async def test_an_older_copy_of_its_own_does_not_hide_a_later_extension(
    data_dir: Path, feed: Feed
) -> None:
    # Tracked on a message that cut it short; then a response lists the first message,
    # sent before that, beside a severe thunderstorm warning sent after it that lists
    # the tornado warning as extended to 01:00Z. The extension keeps it in force.
    cut = feature(
        ["/O.CON.KOUN.TO.W.0042.000000T0000Z-261205T2320Z/"],
        message="002",
        sent="2026-12-05T16:55:00-06:00",
        expires="2026-12-05T17:20:00-06:00",
        ends="2026-12-05T17:20:00-06:00",
    )
    extension = feature(
        [
            "/O.NEW.KOUN.SV.W.0103.261205T2258Z-261206T0100Z/",
            "/O.EXT.KOUN.TO.W.0042.000000T0000Z-261206T0100Z/",
        ],
        event="Severe Thunderstorm Warning",
        message="sv3",
        sent="2026-12-05T16:58:00-06:00",
        expires="2026-12-05T19:00:00-06:00",
        ends="2026-12-05T19:00:00-06:00",
    )
    clock = [datetime(2026, 12, 5, 22, 56, tzinfo=UTC)]
    feed.queue(collection(feature([TOR]), cut))
    for _ in range(3):
        feed.queue(collection(feature([TOR]), extension))
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    poller = AlertsPoller(config.load(data_dir), data_dir, client=client, clock=lambda: clock[0])
    assert summary(await poller.poll_once()) == [("started", KEY, None)]
    clock[0] = datetime(2026, 12, 5, 23, 30, tzinfo=UTC)
    assert summary(await poller.poll_once()) == [("started", "KOUN.SV.W.0103.2026", None)]
    clock[0] = datetime(2026, 12, 5, 23, 50, tzinfo=UTC)
    assert await poller.poll_once() == []
    assert await poller.poll_once() == []
    await poller.aclose()
    assert KEY in poller.items


@pytest.mark.anyio
async def test_a_date_too_large_to_read_leaves_the_wall_clock(data_dir: Path, feed: Feed) -> None:
    feed.responses.append(
        _dated(collection(feature([TOR])), "Tue, 08 Dec 99999999999999999999 12:00:00 GMT")
    )
    poller = poller_for(data_dir, feed)
    assert summary(await poller.poll_once()) == [("started", KEY, None)]
    await poller.aclose()


@pytest.mark.parametrize(
    "name", ["nws_alerts_minutes", "nws_forecast_minutes", "spc_outlook_minutes", "spc_md_minutes"]
)
def test_a_staleness_limit_above_a_week_is_refused(data_dir: Path, name: str) -> None:
    # A limit too large for a float would pass and then fail every staleness check.
    path = data_dir / config.CONFIG_FILE
    path.write_text(f"{CONFIG_TOML}\n[staleness]\n{name} = 1{'0' * 309}\n", encoding="utf-8")
    with pytest.raises(config.ConfigError) as caught:
        config.load(data_dir)
    assert str(caught.value) == (
        f"config.toml: staleness.{name}: Input should be less than or equal to 10080"
    )
    path.write_text(f"{CONFIG_TOML}\n[staleness]\n{name} = 10080\n", encoding="utf-8")
    assert getattr(config.load(data_dir).config.staleness, name) == 10080


# Fixes from the seventeenth review


def _tornado_message(message: str, action: str, sent: str, end: str, ends: str) -> dict[str, Any]:
    begins = "261205T2240Z" if action == "NEW" else "000000T0000Z"
    return feature(
        [f"/O.{action}.KOUN.TO.W.0042.{begins}-{end}/"],
        message=message,
        sent=sent,
        expires=ends,
        ends=ends,
    )


# The first message, in force for days; one sent after it that cuts the warning short
# to 23:20; and one sent later still that ends it at 23:25.
FAR_MESSAGE = _tornado_message(
    "far", "NEW", "2026-12-05T16:40:00-06:00", "261209T0000Z", "2026-12-09T00:00:00+00:00"
)
CUT_MESSAGE = _tornado_message(
    "cut", "CON", "2026-12-05T16:55:00-06:00", "261205T2320Z", "2026-12-05T23:20:00+00:00"
)
LATER_MESSAGE = _tornado_message(
    "later", "CON", "2026-12-05T16:58:00-06:00", "261205T2325Z", "2026-12-05T23:25:00+00:00"
)


@pytest.mark.anyio
async def test_a_memory_that_has_lapsed_does_not_keep_an_outranked_message(
    data_dir: Path, feed: Feed
) -> None:
    # Ended on the latest message, then held back while only older ones are listed;
    # the memory lapses during a long outage. The response after it lists the first
    # message beside the cut, which is over and was sent after it: nothing starts, as
    # from an empty state.
    clock = [datetime(2026, 12, 5, 23, 0, tzinfo=UTC)]
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    poller = AlertsPoller(config.load(data_dir), data_dir, client=client, clock=lambda: clock[0])

    async def poll(when: datetime, *features: dict[str, Any]) -> list[tuple[str, str, str | None]]:
        clock[0] = when
        feed.queue(collection(*features))
        return summary(await poller.poll_once())

    assert await poll(datetime(2026, 12, 5, 23, 0, tzinfo=UTC), FAR_MESSAGE) == [
        ("started", KEY, None)
    ]
    assert await poll(datetime(2026, 12, 5, 23, 10, tzinfo=UTC), FAR_MESSAGE, LATER_MESSAGE) == [
        ("updated", KEY, None)
    ]
    assert await poll(datetime(2026, 12, 5, 23, 30, tzinfo=UTC), FAR_MESSAGE, LATER_MESSAGE) == [
        ("ended", KEY, "expired")
    ]
    for when in (datetime(2026, 12, 5, 23, 31, tzinfo=UTC), datetime(2026, 12, 6, 11, tzinfo=UTC)):
        assert await poll(when, FAR_MESSAGE, CUT_MESSAGE) == []
    for minute in (0, 1):
        when = datetime(2026, 12, 7, 17, minute, tzinfo=UTC)
        assert await poll(when, FAR_MESSAGE, CUT_MESSAGE) == []
    await poller.aclose()


EXTENDED_MESSAGE = _tornado_message(
    "extended", "CON", "2026-12-05T16:50:00-06:00", "261206T0010Z", "2026-12-06T00:10:00+00:00"
)


@pytest.mark.anyio
async def test_an_older_message_that_is_over_renews_the_memory_of_an_ended_event(
    data_dir: Path, feed: Feed
) -> None:
    # Ended on the cut message, then only a message sent before it is listed, over
    # itself, with an hour and a half of the memory left: renewed, so the first
    # message, listed after the day is out, still starts nothing.
    clock = [datetime(2026, 12, 5, 23, 0, tzinfo=UTC)]
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    poller = AlertsPoller(config.load(data_dir), data_dir, client=client, clock=lambda: clock[0])

    async def poll(when: datetime, *features: dict[str, Any]) -> list[tuple[str, str, str | None]]:
        clock[0] = when
        feed.queue(collection(*features))
        return summary(await poller.poll_once())

    assert await poll(datetime(2026, 12, 5, 23, 0, tzinfo=UTC), FAR_MESSAGE) == [
        ("started", KEY, None)
    ]
    assert await poll(datetime(2026, 12, 5, 23, 30, tzinfo=UTC), FAR_MESSAGE, CUT_MESSAGE) == [
        ("ended", KEY, "expired")
    ]
    assert poller.ended[KEY].until == datetime(2026, 12, 6, 23, 30, tzinfo=UTC)
    assert await poll(datetime(2026, 12, 6, 22, 0, tzinfo=UTC), EXTENDED_MESSAGE) == []
    assert poller.ended[KEY].until == datetime(2026, 12, 7, 22, 0, tzinfo=UTC)
    assert poller.ended[KEY].item.message_id.endswith("cut.001.1")
    assert await poll(datetime(2026, 12, 7, 0, 30, tzinfo=UTC), FAR_MESSAGE) == []
    await poller.aclose()


@pytest.mark.anyio
async def test_the_point_waits_for_the_state_to_be_emptied_after_a_move(
    data_dir: Path, feed: Feed, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The old point's alert is on disk; after a move, the emptied state cannot be
    # written at first. The point file must go on naming the old point until it is,
    # or a restart would load the old point's alerts for the new one.
    feed.queue(collection(feature([TOR])))
    first = poller_for(data_dir, feed)
    await first.poll_once()
    await first.aclose()
    (data_dir / config.SECRETS_FILE).write_text(
        SECRETS_TOML.replace(str(LATITUDE), "36.1540"), encoding="utf-8"
    )
    real = storage.write_atomic
    refuse = {"on": True}

    def flaky(path: Path, text: str, *, private: bool) -> None:
        if refuse["on"] and path.name == STATE_FILE:
            raise OSError(errno.ENOSPC, "No space left on device")
        real(path, text, private=private)

    monkeypatch.setattr("stormhook.poller.write_atomic", flaky)
    moved = poller_for(data_dir, feed)
    assert moved.items == {}
    feed.queue(collection())
    assert await moved.poll_once() == []
    point = (data_dir / POINT_FILE).read_text(encoding="utf-8")
    assert point.startswith("35.2226,")
    refuse["on"] = False
    feed.queue(collection())
    assert await moved.poll_once() == []
    await moved.aclose()
    assert (data_dir / POINT_FILE).read_text(encoding="utf-8").startswith("36.1540,")
    assert poller_for(data_dir, feed).items == {}


@pytest.mark.parametrize("sent", ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:00-01:00"])
@pytest.mark.parametrize("where", ["references", "expiredReferences"])
def test_a_reference_time_out_of_range_is_passed_over(sent: str, where: str) -> None:
    update = feature(["/O.CON.KOUN.TO.W.0042.000000T0000Z-261205T2345Z/"], message="002")
    if where == "references":
        update["properties"]["references"] = [{"identifier": "x", "sent": sent}]
    else:
        update["properties"]["parameters"]["expiredReferences"] = [f"s,x,{sent}"]
    skipped: list[str] = []
    assert list(parse(collection(update), now=NOW, known={}, skipped=skipped)) == [KEY]
    assert skipped == []


def _too_deep(*args: object, **kwargs: object) -> Any:
    # How deep the decoder goes depends on the stack from Python 3.14 on, so a body
    # nested past it on one machine decodes on another: it is made to give up here.
    raise RecursionError("maximum recursion depth exceeded")


@pytest.mark.anyio
async def test_json_nested_too_deep_is_not_json(
    data_dir: Path, feed: Feed, monkeypatch: pytest.MonkeyPatch
) -> None:
    feed.responses.append(
        lambda request: httpx2.Response(200, content=b"[" * 100000 + b"]" * 100000)
    )
    monkeypatch.setattr(httpx2.Response, "json", _too_deep)
    poller = poller_for(data_dir, feed)
    with pytest.raises(FetchError, match="not JSON"):
        await poller.poll_once()
    await poller.aclose()


@pytest.mark.anyio
async def test_the_wait_counts_from_the_end_of_a_failed_request(
    data_dir: Path, feed: Feed, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A request that fails after five seconds: the next is thirty seconds after it
    # ended, so an outage does not turn into requests back to back.
    elapsed = [0.0]
    waits: list[float] = []

    def failing(request: httpx2.Request) -> httpx2.Response:
        elapsed[0] += 5.0
        raise httpx2.ConnectError("refused", request=request)

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        raise asyncio.CancelledError

    monkeypatch.setattr("stormhook.poller.asyncio.sleep", sleep)
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(failing))
    poller = AlertsPoller(
        config.load(data_dir), data_dir, client=client, monotonic=lambda: elapsed[0]
    )
    with pytest.raises(asyncio.CancelledError):
        await poller.service.run()
    await poller.aclose()
    assert waits == [POLL_SECONDS]


# Fixes from the eighteenth review


@pytest.mark.anyio
async def test_a_later_message_over_on_an_incomplete_response_is_not_forgotten(
    data_dir: Path, feed: Feed
) -> None:
    # Its latest message, over, arrives beside an alert that cannot be read, so the
    # end waits; the next response is behind and lists only an older message, sent
    # after the one tracked. It must not be rolled forward to that one.
    first = _tornado_message(
        "first", "NEW", "2026-12-05T16:40:00-06:00", "261205T2340Z", "2026-12-05T23:40:00+00:00"
    )
    twin = _tornado_message(
        "twin", "CON", "2026-12-05T16:50:00-06:00", "261206T0010Z", "2026-12-06T00:10:00+00:00"
    )
    unreadable = feature(["/O.CON.KOUN.SV.W.0100.000000T0000Z-261206T0100Z/"], message="bad")
    unreadable["properties"]["sent"] = "not a time"
    clock = [datetime(2026, 12, 5, 23, 0, tzinfo=UTC)]
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    poller = AlertsPoller(config.load(data_dir), data_dir, client=client, clock=lambda: clock[0])
    feed.queue(collection(first))
    assert summary(await poller.poll_once()) == [("started", KEY, None)]
    clock[0] = datetime(2026, 12, 5, 23, 30, tzinfo=UTC)
    feed.queue(collection(LATER_MESSAGE, unreadable))
    assert await poller.poll_once() == []
    clock[0] = datetime(2026, 12, 5, 23, 31, tzinfo=UTC)
    feed.queue(collection(twin))
    changes = await poller.poll_once()
    await poller.aclose()
    assert summary(changes) == [("ended", KEY, "expired")]
    assert changes[0].item.message_id.endswith("testlater.001.1")


def test_an_event_with_no_end_beside_another_keeps_no_end() -> None:
    flood = feature(
        [
            "/O.CON.KOUN.FL.W.0012.000000T0000Z-000000T0000Z/",
            "/O.CON.KOUN.WW.Y.0012.000000T0000Z-261206T0100Z/",
        ],
        event="Flood Warning",
        ends="2026-12-06T01:00:00+00:00",
        expires="2026-12-06T03:00:00+00:00",
    )
    item = parse(collection(flood), now=NOW, known={})["KOUN.FL.W.0012.2026"]
    assert item.ends_at is None


def test_a_message_with_an_ending_event_beside_its_own_is_not_dated_by_what_it_names() -> None:
    # It carries two events, one of them ending, so the earlier message it names may
    # be the other's: its year is the one a NEW would get, not the one named.
    storm = feature(
        [
            "/O.CAN.KOUN.WW.Y.0001.000000T0000Z-270102T0600Z/",
            "/O.CON.KOUN.WS.W.0008.000000T0000Z-270102T1800Z/",
        ],
        event="Winter Storm Warning",
        sent="2027-01-02T01:00:00+00:00",
        expires="2027-01-02T18:00:00+00:00",
        ends="2027-01-02T18:00:00+00:00",
    )
    storm["properties"]["references"] = [
        {"identifier": "earlier", "sent": "2026-12-31T20:00:00+00:00"}
    ]
    found = parse(collection(storm), now=datetime(2027, 1, 2, 2, tzinfo=UTC), known={})
    assert list(found) == ["KOUN.WS.W.0008.2027"]


def test_a_state_file_nested_too_deep_starts_empty(
    data_dir: Path, feed: Feed, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = poller_for(data_dir, feed)
    assert first.items == {}
    (data_dir / STATE_FILE).write_text("[" * 200000 + "]" * 200000, encoding="utf-8")
    monkeypatch.setattr("stormhook.poller.json.loads", _too_deep)
    poller = poller_for(data_dir, feed)
    assert poller.items == {}
    assert f"Could not read {STATE_FILE} (RecursionError)" in caplog.text


@pytest.mark.anyio
async def test_the_later_message_kept_while_the_end_waits_survives_a_restart(
    data_dir: Path, feed: Feed
) -> None:
    first = _tornado_message(
        "first", "NEW", "2026-12-05T16:40:00-06:00", "261205T2340Z", "2026-12-05T23:40:00+00:00"
    )
    twin = _tornado_message(
        "twin", "CON", "2026-12-05T16:50:00-06:00", "261206T0010Z", "2026-12-06T00:10:00+00:00"
    )
    unreadable = feature(["/O.CON.KOUN.SV.W.0100.000000T0000Z-261206T0100Z/"], message="bad")
    unreadable["properties"]["sent"] = "not a time"
    clock = [datetime(2026, 12, 5, 23, 0, tzinfo=UTC)]

    def start() -> AlertsPoller:
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
        return AlertsPoller(config.load(data_dir), data_dir, client=client, clock=lambda: clock[0])

    poller = start()
    feed.queue(collection(first))
    assert summary(await poller.poll_once()) == [("started", KEY, None)]
    clock[0] = datetime(2026, 12, 5, 23, 30, tzinfo=UTC)
    feed.queue(collection(LATER_MESSAGE, unreadable))
    assert await poller.poll_once() == []
    await poller.aclose()
    poller = start()
    clock[0] = datetime(2026, 12, 5, 23, 31, tzinfo=UTC)
    feed.queue(collection(twin))
    changes = await poller.poll_once()
    await poller.aclose()
    assert summary(changes) == [("ended", KEY, "expired")]
    assert changes[0].item.message_id.endswith("testlater.001.1")


# Fixes from the nineteenth review

FIRST_MESSAGE = _tornado_message(
    "first", "NEW", "2026-12-05T16:40:00-06:00", "261205T2340Z", "2026-12-05T23:40:00+00:00"
)


def _tornado(changes: list[Change]) -> list[Change]:
    # The listing alert starts as an event of its own; only the tornado warning counts.
    return [c for c in changes if c.item.id == KEY]


def _unreadable() -> dict[str, Any]:
    bad = feature(["/O.CON.KOUN.SV.W.0101.000000T0000Z-261206T0100Z/"], message="bad")
    bad["properties"]["sent"] = "not a time"
    return bad


@pytest.mark.anyio
@pytest.mark.parametrize("still_later", [True, False])
@pytest.mark.parametrize("still_first", [True, False])
@pytest.mark.parametrize("end", ["261206T0010Z", "000000T0000Z"])
@pytest.mark.parametrize("restart", [False, True])
async def test_a_later_message_over_still_ends_an_event_another_alert_lists(
    data_dir: Path, feed: Feed, still_later: bool, still_first: bool, end: str, restart: bool
) -> None:
    # Its own later message, over, outranks another alert listing it. A response that
    # also holds an alert that cannot be read only delays that end, to the next
    # complete response, whether or not the first message or the later one is still
    # listed: the later one is remembered while the end waits.
    clock = [datetime(2026, 12, 5, 23, 0, tzinfo=UTC)]

    def start() -> AlertsPoller:
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
        return AlertsPoller(config.load(data_dir), data_dir, client=client, clock=lambda: clock[0])

    poller = start()
    feed.queue(collection(FIRST_MESSAGE))
    assert summary(await poller.poll_once()) == [("started", KEY, None)]
    clock[0] = datetime(2026, 12, 5, 23, 30, tzinfo=UTC)
    feed.queue(collection(FIRST_MESSAGE, LATER_MESSAGE, _listing(end), _unreadable()))
    assert _tornado(await poller.poll_once()) == []
    if restart:
        await poller.aclose()
        poller = start()
    clock[0] = datetime(2026, 12, 5, 23, 31, tzinfo=UTC)
    first = [FIRST_MESSAGE] if still_first else []
    later = [LATER_MESSAGE] if still_later else []
    feed.queue(collection(*first, *later, _listing(end)))
    changes = _tornado(await poller.poll_once())
    await poller.aclose()
    assert summary(changes) == [("ended", KEY, "expired")]
    assert changes[0].item.message_id.endswith("testlater.001.1")


@pytest.mark.anyio
async def test_a_later_message_over_ends_an_event_listed_elsewhere_once_waiting_gives_up(
    data_dir: Path, feed: Feed
) -> None:
    clock = [datetime(2026, 12, 5, 23, 0, tzinfo=UTC)]
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    poller = AlertsPoller(config.load(data_dir), data_dir, client=client, clock=lambda: clock[0])
    feed.queue(collection(FIRST_MESSAGE))
    await poller.poll_once()
    changes: list[list[Change]] = []
    for i in range(GIVE_UP_MISSES):
        clock[0] = datetime(2026, 12, 5, 23, 30, tzinfo=UTC) + timedelta(seconds=30 * i)
        feed.queue(
            collection(FIRST_MESSAGE, LATER_MESSAGE, _listing("261206T0010Z"), _unreadable())
        )
        changes.append(_tornado(await poller.poll_once()))
    await poller.aclose()
    assert all(c == [] for c in changes[:-1])
    assert summary(changes[-1]) == [("ended", KEY, "expired")]


@pytest.mark.anyio
async def test_a_date_in_the_last_year_a_time_can_hold_leaves_the_wall_clock(
    data_dir: Path, feed: Feed
) -> None:
    # A day is added to the clock to remember what has ended, which would overflow.
    feed.responses.append(_dated(collection(feature([TOR])), "Fri, 31 Dec 9999 23:00:00 GMT"))
    poller = poller_for(data_dir, feed)
    assert summary(await poller.poll_once()) == [("started", KEY, None)]
    await poller.aclose()


@pytest.mark.anyio
async def test_a_state_file_from_before_waiting_was_kept_still_loads(
    data_dir: Path, feed: Feed
) -> None:
    feed.queue(collection(feature([TOR])))
    first = poller_for(data_dir, feed)
    await first.poll_once()
    await first.aclose()
    path = data_dir / STATE_FILE
    state = json.loads(path.read_text(encoding="utf-8"))
    del state["waiting"]
    path.write_text(json.dumps(state), encoding="utf-8")
    assert list(poller_for(data_dir, feed).items) == [KEY]


# Fixes from the twentieth review

ENDS_AT_2300 = feature(
    ["/O.NEW.KOUN.TO.W.0042.261205T2247Z-261205T2300Z/"],
    ends="2026-12-05T23:00:00+00:00",
    expires="2026-12-05T23:15:00+00:00",
)


async def _judged(
    data_dir: Path, offsets: list[float], start: datetime, step: float = 31.0
) -> list[list[tuple[str, str | None]]]:
    # The API's clock starts at ``start`` and moves ``step`` seconds a poll; the wall
    # clock is read ``offsets[i]`` seconds off it at poll i, latency included. The
    # warning ends at 23:00 and is listed until it expires.
    api = [start]
    wall = [start]
    i = [0]

    def answer(request: httpx2.Request) -> httpx2.Response:
        wall[0] = api[0] + timedelta(seconds=offsets[i[0]])
        i[0] += 1
        return httpx2.Response(
            200,
            json=collection(ENDS_AT_2300),
            headers={"Date": email.utils.format_datetime(api[0], usegmt=True)},
        )

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(answer))
    poller = AlertsPoller(config.load(data_dir), data_dir, client=client, clock=lambda: wall[0])
    seen: list[list[tuple[str, str | None]]] = []
    for _ in offsets:
        seen.append([(c.transition, c.end_reason) for c in await poller.poll_once()])
        api[0] += timedelta(seconds=step)
    await poller.aclose()
    return seen


@pytest.mark.anyio
@pytest.mark.parametrize(
    "latencies",
    [
        [0.2] * 7 + [1.4, 1.4, 0.2, 1.4, 0.2, 1.4, 0.2, 1.4, 0.2],
        [0.2] * 7 + [1.4] * 9,
    ],
)
async def test_a_clock_near_the_tolerance_does_not_flap(
    data_dir: Path, latencies: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    # The system clock is 301 seconds behind the API's, and latency moves the gap
    # across five minutes and back. The warning ends once, and the clock is warned of
    # once.
    caplog.set_level(logging.INFO, logger="stormhook")
    seen = await _judged(
        data_dir, [-301 + lat for lat in latencies], datetime(2026, 12, 5, 22, 57, tzinfo=UTC)
    )
    assert [c for poll in seen for c in poll] == [("started", None), ("ended", "expired")]
    messages = [r.getMessage() for r in caplog.records]
    assert sum("system clock is 5 minutes off" in m for m in messages) == 1
    assert "The system clock agrees with the sources' servers again" not in messages


@pytest.mark.anyio
async def test_the_time_alerts_are_judged_by_does_not_step_back_on_trusting_the_api(
    data_dir: Path,
) -> None:
    # The system clock is five minutes fast and judged good enough until latency takes
    # it past the tolerance; the API's time is then 270 seconds behind the last judged.
    seen = await _judged(
        data_dir, [301 - 1.4] * 9 + [301 - 0.2] * 9, datetime(2026, 12, 5, 22, 53, tzinfo=UTC)
    )
    assert [c for poll in seen for c in poll] == [("started", None), ("ended", "expired")]


@pytest.mark.anyio
async def test_the_time_alerts_are_judged_by_does_not_step_back_when_the_clocks_agree(
    data_dir: Path,
) -> None:
    # Ten minutes slow, then NTP brings the system clock to 55 seconds behind: within
    # a minute of the API's, so it is trusted again, but it is behind the last judged.
    # Polls ten seconds apart, so four would fall before the warning's end again.
    seen = await _judged(
        data_dir,
        [-600.0] * 4 + [-55.0] * 6,
        datetime(2026, 12, 5, 22, 59, 40, tzinfo=UTC),
        step=10,
    )
    assert [c for poll in seen for c in poll] == [("started", None), ("ended", "expired")]


@pytest.mark.anyio
async def test_the_memory_of_an_ended_alert_held_back_is_saved_once_while_listed(
    data_dir: Path, feed: Feed, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Cut short by a later message, then held back while the feed lists only the older
    # one, every thirty seconds: renewed by halves, the state is not rewritten each time.
    writes: list[str] = []

    def counting(path: Path, text: str, *, private: bool) -> None:
        writes.append(path.name)
        storage.write_atomic(path, text, private=private)

    monkeypatch.setattr("stormhook.poller.write_atomic", counting)
    feed.queue(collection(_long()))
    feed.queue(collection(_long(), _shortened()))
    for _ in range(4):
        feed.queue(collection(_long()))
    clock = [NOW]
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    poller = AlertsPoller(config.load(data_dir), data_dir, client=client, clock=lambda: clock[0])
    await poller.poll_once()
    assert summary(await poller.poll_once()) == [("ended", KEY, "expired")]
    writes.clear()
    for i in range(1, 5):
        clock[0] = NOW + timedelta(seconds=30 * i)
        assert await poller.poll_once() == []
    await poller.aclose()
    assert writes.count(STATE_FILE) == 0
    assert KEY in poller.ended


def test_a_segment_sent_with_the_message_an_end_waits_on_updates_the_event() -> None:
    # Sent at the same time as the later message that is over, and still in force:
    # another segment of that product, which says nothing against this one.
    over: dict[str, AlertItem] = {}
    assert parse(collection(_shortened()), now=NOW, known={}, over=over) == {}
    segment = items_from(
        feature(
            [TOR.replace("NEW", "CON")],
            message="003",
            sent=LATER,
            ends="2026-12-06T01:00:00+00:00",
        )
    )
    result = diff(items_from(feature([TOR])), segment, now=NOW, waiting=over)
    assert summary(result.changes) == [("updated", KEY, None)]
    assert result.changes[0].item.message_id.endswith("test003.001.1")
    assert result.waiting == {}


@pytest.mark.anyio
async def test_a_large_step_back_of_the_time_alerts_are_judged_by_is_followed(
    data_dir: Path, feed: Feed
) -> None:
    # An hour fast, with no Date to check it by; then a response the API dates. An hour
    # back is a clock put right, not a trade of one clock for the other: followed, so
    # the warning in force by the API's time starts.
    feed.queue(collection())
    feed.responses.append(_dated(collection(feature([TOR])), "Sat, 05 Dec 2026 23:00:00 GMT"))
    poller = poller_for(data_dir, feed, now=NOW + timedelta(hours=1))
    assert await poller.poll_once() == []
    assert summary(await poller.poll_once()) == [("started", KEY, None)]
    await poller.aclose()


DATE = "Sat, 19 Dec 2026 18:00:00 GMT"
AT = datetime(2026, 12, 19, 18, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"Date": DATE}, AT),
        ({"Date": DATE, "Age": "600"}, AT + timedelta(minutes=10)),
        ({"Date": DATE, "Age": "0"}, AT),
        # An Age that is not delta-seconds is left out, not guessed at.
        ({"Date": DATE, "Age": "-600"}, AT),
        ({"Date": DATE, "Age": "6e2"}, AT),
        ({"Date": DATE, "Age": "\u0661\u0662"}, AT),
        ({"Date": DATE, "Age": "9" * 30}, None),
        ({"Age": "600"}, None),
    ],
)
def test_the_server_time_is_its_date_plus_any_age(
    headers: dict[str, str], expected: datetime | None
) -> None:
    assert nws_alerts.served_time(headers) == expected


@pytest.mark.anyio
async def test_stale_alerts_say_what_is_wrong_until_they_are_read_again(
    data_dir: Path, feed: Feed
) -> None:
    elapsed = [0.0]
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(feed))
    poller = AlertsPoller(
        config.load(data_dir), data_dir, client=client, monotonic=lambda: elapsed[0]
    )
    # Not read yet, and not stale yet: neither wrong nor known to be fine.
    assert poller.trouble is None and not poller.sound
    elapsed[0] = 3600.0
    poller._check_staleness()
    assert poller.trouble == (
        "No successful fetch of NWS alerts for over 10 minutes. Until they are current"
        " again, weather they cover may go unreported."
    )
    assert not poller.sound
    feed.queue(collection())
    await poller.poll_once()
    poller._check_staleness()
    assert poller.trouble is None and poller.sound
    await poller.aclose()
