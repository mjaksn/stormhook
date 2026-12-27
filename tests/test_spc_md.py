"""SPC mesoscale discussions: reading the product text, tracking and delivering.

The texts are invented in the shape the research round quoted (2026-12-04), with
invented places; no test touches the network.
"""

import asyncio
import json
import logging
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest
from test_delivery import HOOK_ID, TARGET_URL, Sleeps, Target, client_for, drain
from test_mail import Recorder

from stormhook import config
from stormhook.__main__ import make_service
from stormhook.delivery import plan
from stormhook.md_poller import STATE_FILE, TEXT_FETCHES, MdRead, SpcMdPoller
from stormhook.service import Service
from stormhook.sources import spc_md
from stormhook.sources.nws_alerts import FetchError
from stormhook.sources.spc_md import DiscussionItem, diff, parse

LATITUDE, LONGITUDE = 35.2226, -97.4395
CONTACT = "someone@example.com"
ISSUED = datetime(2026, 12, 4, 0, 21, tzinfo=UTC)
NOW = datetime(2026, 12, 4, 0, 30, tzinfo=UTC)
LIST_PATH = "/products/types/SWO/locations/MCD"
# A box around the point, written as SPC writes it: 3420N 9650W and so on.
AROUND = "34209850 36209850 36209650 34209650 34209850"
# A box west of 100 W, with the leading 1 left off: 3420N 10450W and so on.
WEST = "34200450 36200450 36200250 34200250 34200450"


def text(
    number: int = 2484,
    area: str = AROUND,
    *,
    probability: str | None = "Probability of Watch Issuance...40 percent",
    concerning: str = "Severe potential...Watch possible",
    valid: str = "Valid 040021Z - 040145Z",
) -> str:
    """Return a discussion's product text."""
    return "\n".join(
        line
        for line in [
            "",
            "ACUS11 KWNS 040021",
            "SWOMCD",
            "SPC MCD 040021",
            "",
            f"Mesoscale Discussion {number:04d}",
            "NWS Storm Prediction Center Norman OK",
            "0621 PM CST Thu Dec 03 2026",
            "",
            "Areas affected...Parts of an invented county",
            "",
            f"Concerning...{concerning}",
            "",
            valid,
            "",
            probability or "",
            "",
            "SUMMARY...Storms may organize this evening.",
            "",
            "ATTN...WFO...XYZ...",
            "",
            f"LAT...LON   {area}",
            "",
        ]
    )


def read(body: str, issued: datetime = ISSUED) -> DiscussionItem | None:
    return parse(body, issued, latitude=LATITUDE, longitude=LONGITUDE)


# Reading


def test_a_discussion_covering_the_point_is_read() -> None:
    item = read(text())
    assert item is not None
    assert item.id == "2026-2484"
    assert item.number == 2484
    assert item.concerning == "Severe potential...Watch possible"
    assert item.valid_from == datetime(2026, 12, 4, 0, 21, tzinfo=UTC)
    assert item.valid_to == datetime(2026, 12, 4, 1, 45, tzinfo=UTC)
    assert item.watch_probability_percent == 40
    assert item.url == "https://www.spc.noaa.gov/products/md/md2484.html"


def test_one_elsewhere_is_not_an_item() -> None:
    elsewhere = "30209850 31209850 31209650 30209650 30209850"
    assert read(text(area=elsewhere)) is None


def test_longitudes_west_of_100_are_read_with_their_leading_1() -> None:
    body = text(area=WEST)
    assert parse(body, ISSUED, latitude=35.2, longitude=-103.5) is not None
    assert parse(body, ISSUED, latitude=35.2, longitude=-3.5) is None


def test_no_probability_line_means_none() -> None:
    item = read(text(probability=None, concerning="Tornado Watch 707..."))
    assert item is not None
    assert item.watch_probability_percent is None
    assert item.concerning == "Tornado Watch 707"


def test_a_window_across_a_month_end_is_dated_right() -> None:
    issued = datetime(2026, 12, 31, 23, 50, tzinfo=UTC)
    item = read(text(valid="Valid 312350Z - 010130Z"), issued)
    assert item is not None
    assert item.valid_from == issued
    assert item.valid_to == datetime(2027, 1, 1, 1, 30, tzinfo=UTC)
    assert item.id == "2026-2484"


def test_a_concerning_line_that_wraps_is_read_whole() -> None:
    item = read(text(concerning="Severe potential...\nTornado Watch likely"))
    assert item is not None
    assert item.concerning == "Severe potential... Tornado Watch likely"


def test_a_discussion_elsewhere_still_gives_its_key() -> None:
    elsewhere = "30209850 31209850 31209650 30209650 30209850"
    key, item = spc_md.read(text(area=elsewhere), ISSUED, latitude=LATITUDE, longitude=LONGITUDE)
    assert (key, item) == ("2026-2484", None)


def test_a_text_without_an_area_cannot_be_read() -> None:
    with pytest.raises(ValueError, match="area"):
        read(text().replace("LAT...LON", "LATLON"))


def test_the_payload_is_the_documented_shape() -> None:
    item = read(text())
    assert item is not None
    assert item.payload() == {
        "source": "spc.md",
        "id": "2026-2484",
        "number": 2484,
        "concerning": "Severe potential...Watch possible",
        "valid_from": "2026-12-04T00:21:00Z",
        "valid_to": "2026-12-04T01:45:00Z",
        "watch_probability_percent": 40,
        "url": "https://www.spc.noaa.gov/products/md/md2484.html",
    }


# Tracking and planning


def test_a_discussion_starts_and_ends_when_its_window_closes() -> None:
    item = read(text())
    assert item is not None
    first = diff({}, {item.id: item}, now=NOW)
    assert [c.transition for c in first.changes] == ["started"]
    closed = datetime(2026, 12, 4, 1, 45, tzinfo=UTC)
    second = diff(first.tracked, {item.id: item}, now=closed, ended=first.ended)
    assert [(c.transition, c.end_reason) for c in second.changes] == [("ended", "expired")]
    third = diff(second.tracked, {item.id: item}, now=closed, ended=second.ended)
    assert third.changes == []


def test_a_correction_updates_the_discussion() -> None:
    item = read(text())
    raised = read(text(probability="Probability of Watch Issuance...80 percent"))
    assert item is not None and raised is not None
    first = diff({}, {item.id: item}, now=NOW)
    second = diff(first.tracked, {raised.id: raised}, now=NOW, ended=first.ended)
    (change,) = second.changes
    assert (change.transition, change.before) == ("updated", item)
    assert second.tracked[item.id].watch_probability_percent == 80
    again = diff(second.tracked, {raised.id: raised}, now=NOW, ended=second.ended)
    assert again.changes == []


def test_a_correction_off_the_point_ends_the_discussion_as_gone() -> None:
    item = read(text())
    assert item is not None
    first = diff({}, {item.id: item}, now=NOW)
    second = diff(first.tracked, {}, now=NOW, ended=first.ended, withdrawn={item.id})
    assert [(c.transition, c.end_reason) for c in second.changes] == [("ended", "gone")]
    assert second.tracked == {}
    # A later correction back over the point starts it again.
    third = diff(second.tracked, {item.id: item}, now=NOW, ended=second.ended)
    assert [c.transition for c in third.changes] == ["started"]


def test_a_correction_that_closes_the_window_ends_it_as_expired() -> None:
    item = read(text())
    closed = read(text(valid="Valid 040021Z - 040025Z"))
    assert item is not None and closed is not None
    first = diff({}, {item.id: item}, now=NOW)
    second = diff(first.tracked, {closed.id: closed}, now=NOW, ended=first.ended)
    assert [(c.transition, c.end_reason) for c in second.changes] == [("ended", "expired")]
    assert second.tracked == {}
    # The end carries the window as corrected, not one still open.
    assert second.changes[0].item.valid_to == datetime(2026, 12, 4, 0, 25, tzinfo=UTC)


def test_a_correction_that_extends_the_window_keeps_it_going_past_the_old_end() -> None:
    item = read(text())
    longer = read(text(valid="Valid 040021Z - 040330Z"))
    assert item is not None and longer is not None
    first = diff({}, {item.id: item}, now=NOW)
    # Polled after the window first given has closed, but within the corrected one.
    after = datetime(2026, 12, 4, 1, 50, tzinfo=UTC)
    second = diff(first.tracked, {longer.id: longer}, now=after, ended=first.ended)
    assert [c.transition for c in second.changes] == ["updated"]
    assert second.tracked[item.id].valid_to == datetime(2026, 12, 4, 3, 30, tzinfo=UTC)
    closed = datetime(2026, 12, 4, 3, 31, tzinfo=UTC)
    third = diff(second.tracked, {longer.id: longer}, now=closed, ended=second.ended)
    assert [(c.transition, c.end_reason) for c in third.changes] == [("ended", "expired")]


CONFIG_TOML = """
[[targets]]
id = "ha-prep"
name = "Home Assistant: prep reminders"

[[triggers]]
id = "md-here"
name = "Mesoscale discussion covering home"
target = "ha-prep"
report = ["started", "ended"]
source = "spc.md"
min_watch_probability_percent = 40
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


def planned(settings: config.Settings, *items: DiscussionItem | None) -> list[str]:
    found = {i.id: i for i in items if i is not None}
    result = diff({}, found, now=NOW)
    deliveries, _ = plan(
        result.changes, result.tracked, {}, settings.config.triggers, source=spc_md.SOURCE, now=NOW
    )
    return [d.item.id for d in deliveries]


def test_a_minimum_watch_probability_is_honoured(data_dir: Path) -> None:
    settings = config.load(data_dir)
    assert planned(settings, read(text())) == ["2026-2484"]
    low = read(text(2485, probability="Probability of Watch Issuance...20 percent"))
    none = read(text(2486, probability=None))
    assert planned(settings, low, none) == []


def test_without_a_minimum_every_discussion_covering_the_point_starts(data_dir: Path) -> None:
    text_ = CONFIG_TOML.replace("min_watch_probability_percent = 40\n", "")
    (data_dir / config.CONFIG_FILE).write_text(text_, encoding="utf-8")
    none = read(text(2486, probability=None))
    assert planned(config.load(data_dir), none) == ["2026-2486"]


def test_a_correction_below_the_minimum_ends_the_discussion(data_dir: Path) -> None:
    triggers = config.load(data_dir).config.triggers
    item = read(text())
    low = read(text(probability="Probability of Watch Issuance...20 percent"))
    assert item is not None and low is not None
    first = diff({}, {item.id: item}, now=NOW)
    _, sent = plan(first.changes, first.tracked, {}, triggers, source=spc_md.SOURCE, now=NOW)
    second = diff(first.tracked, {low.id: low}, now=NOW, ended=first.ended)
    deliveries, memory = plan(
        second.changes, second.tracked, sent, triggers, source=spc_md.SOURCE, now=NOW
    )
    assert [(d.transition, d.end_reason) for d in deliveries] == [("ended", "forecast_changed")]
    assert memory == {}


def test_a_correction_above_the_minimum_starts_the_discussion(data_dir: Path) -> None:
    triggers = config.load(data_dir).config.triggers
    low = read(text(probability="Probability of Watch Issuance...20 percent"))
    item = read(text())
    assert item is not None and low is not None
    first = diff({}, {low.id: low}, now=NOW)
    out, sent = plan(first.changes, first.tracked, {}, triggers, source=spc_md.SOURCE, now=NOW)
    assert out == []
    second = diff(first.tracked, {item.id: item}, now=NOW, ended=first.ended)
    deliveries, _ = plan(
        second.changes, second.tracked, sent, triggers, source=spc_md.SOURCE, now=NOW
    )
    assert [d.transition for d in deliveries] == ["started"]


# The poller


class Api:
    """A stand-in for the NWS API's discussion list and product texts."""

    def __init__(self, products: dict[str, tuple[datetime, str]]) -> None:
        """Serve ``products`` by id: when each was issued, and its text."""
        self.products = products
        self.requests: list[httpx2.Request] = []
        self.failing: set[str] = set()

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        path = request.url.path
        if path == LIST_PATH:
            graph: list[dict[str, Any]] = [
                {"id": k, "issuanceTime": v[0].isoformat(), "productCode": "SWO"}
                for k, v in self.products.items()
            ]
            return httpx2.Response(200, json={"@graph": graph})
        product = path.rsplit("/", 1)[1]
        if product in self.failing:
            return httpx2.Response(503)
        issued, body = self.products[product]
        return httpx2.Response(200, json={"productText": body, "issuanceTime": issued.isoformat()})

    @property
    def texts(self) -> list[str]:
        return [r.url.path for r in self.requests if r.url.path != LIST_PATH]


Handler = (
    Callable[[httpx2.Request], httpx2.Response]
    | Callable[[httpx2.Request], Coroutine[None, None, httpx2.Response]]
)


def poller_for(data_dir: Path, api: Handler, target: Target) -> SpcMdPoller:
    service = Service(config.load(data_dir), data_dir, clock=lambda: NOW, callback_key=b"k" * 32)
    return SpcMdPoller(
        config.load(data_dir),
        data_dir,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(api)),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )


def products() -> dict[str, tuple[datetime, str]]:
    elsewhere = "30209850 31209850 31209650 30209650 30209850"
    return {
        "aaaa-0001": (ISSUED, text()),
        "aaaa-0002": (ISSUED, text(2483, area=elsewhere)),
        "aaaa-0003": (ISSUED - timedelta(hours=20), text(2400)),
    }


@pytest.mark.anyio
async def test_a_poll_delivers_a_discussion_covering_the_point(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    api = Api(products())
    poller = poller_for(data_dir, api, target)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    (sent,) = target.bodies
    assert sent["transition"] == "started"
    assert sent["item"]["number"] == 2484
    # An old one is not read at all.
    assert sorted(api.texts) == ["/products/aaaa-0001", "/products/aaaa-0002"]
    state = (data_dir / STATE_FILE).read_text(encoding="utf-8")
    for secret in ("35.2226", "-97.4395", CONTACT, HOOK_ID):
        assert secret not in state
        assert secret not in caplog.text


@pytest.mark.anyio
async def test_the_md_poller_keeps_its_last_read(data_dir: Path, target: Target) -> None:
    api = Api(products())
    down = [False]

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503) if down[0] else api(request)

    poller = poller_for(data_dir, handler, target)
    assert poller.last_read is None
    await poller.poll_once()
    # Three listed, two of them recent, both read, and one of those covers the point.
    assert poller.last_read == MdRead(listed=3, recent=2, read=2)
    down[0] = True
    with pytest.raises(FetchError):
        await poller.poll_once()
    await poller.aclose()
    assert poller.last_read == MdRead(listed=3, recent=2, read=2)


@pytest.mark.anyio
async def test_the_md_poller_keeps_the_list_and_each_text(data_dir: Path, target: Target) -> None:
    api = Api(products())
    down = [False]

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503) if down[0] else api(request)

    poller = poller_for(data_dir, handler, target)
    assert not poller.last_bodies
    await poller.poll_once()
    parts = poller.last_bodies
    # The old product is listed but not read, so it has no part of its own.
    assert [(p.label, p.fetched_at) for p in parts] == [
        ("Discussion list", NOW),
        ("MD 2483", NOW),
        ("MD 2484", NOW),
    ]
    assert "aaaa-0003" in parts[0].text
    assert parts[1].text == api.products["aaaa-0002"][1]
    assert parts[2].text == api.products["aaaa-0001"][1]
    down[0] = True
    with pytest.raises(FetchError):
        await poller.poll_once()
    await poller.aclose()
    assert poller.last_bodies == parts


@pytest.mark.anyio
async def test_each_text_is_read_once(data_dir: Path, target: Target) -> None:
    api = Api(products())
    poller = poller_for(data_dir, api, target)
    await poller.poll_once()
    await poller.poll_once()
    await poller.aclose()
    assert sorted(api.texts) == ["/products/aaaa-0001", "/products/aaaa-0002"]


@pytest.mark.anyio
async def test_a_text_that_cannot_be_read_is_logged_once_and_not_fetched_again(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    api = Api({"aaaa-0009": (ISSUED, "nothing to read here")})
    poller = poller_for(data_dir, api, target)
    await poller.poll_once()
    await poller.poll_once()
    await poller.aclose()
    assert api.texts == ["/products/aaaa-0009"]
    assert caplog.text.count("Could not read an SPC mesoscale discussion") == 1


@pytest.mark.anyio
@pytest.mark.parametrize("product", ["../alerts?x=1", "aaaa-0001\n", ""])
async def test_an_id_that_cannot_go_in_a_url_is_left_out(
    data_dir: Path, target: Target, product: str
) -> None:
    api = Api({product: (ISSUED, text())})
    poller = poller_for(data_dir, api, target)
    await poller.poll_once()
    await poller.aclose()
    assert api.texts == []


def test_the_service_reads_discussions_only_while_a_trigger_does(data_dir: Path) -> None:
    service = make_service(config.load(data_dir), data_dir)
    assert service is not None
    assert sorted(s.source for s in service.sources) == ["nws.alerts", "spc.md"]
    disabled = CONFIG_TOML.replace('source = "spc.md"', 'source = "spc.md"\nenabled = false')
    (data_dir / config.CONFIG_FILE).write_text(disabled, encoding="utf-8")
    service = make_service(config.load(data_dir), data_dir)
    assert service is not None
    assert [s.source for s in service.sources] == ["nws.alerts"]


@pytest.mark.anyio
async def test_the_list_is_read_from_the_swo_mcd_products(data_dir: Path, target: Target) -> None:
    api = Api(products())
    poller = poller_for(data_dir, api, target)
    await poller.poll_once()
    await poller.aclose()
    assert api.requests[0].url.path == "/products/types/SWO/locations/MCD"


@pytest.mark.anyio
async def test_a_text_that_fails_to_fetch_holds_up_nothing_else(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    found = products()
    found["aaaa-0004"] = (ISSUED, text(2485))
    api = Api(found)
    api.failing.add("aaaa-0001")
    poller = poller_for(data_dir, api, target)
    await poller.poll_once()
    await poller.poll_once()
    await drain(poller.sender)
    assert [b["item"]["number"] for b in target.bodies] == [2485]
    assert caplog.text.count("Could not fetch an SPC mesoscale discussion") == 1
    assert api.texts.count("/products/aaaa-0001") == 2
    # Once it can be fetched it is read, and starts.
    api.failing.clear()
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    assert sorted(b["item"]["number"] for b in target.bodies) == [2484, 2485]


class Gated:
    """Serves ``api``, holding every text request until ``gate`` is set."""

    def __init__(self, api: Api) -> None:
        """Serve ``api`` with the gate shut."""
        self.api = api
        self.gate = asyncio.Event()
        self.waiting = 0
        self.most_waiting = 0

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path != LIST_PATH:
            self.waiting += 1
            self.most_waiting = max(self.most_waiting, self.waiting)
            await self.gate.wait()
            self.waiting -= 1
        return self.api(request)


@pytest.mark.anyio
async def test_slow_texts_are_fetched_a_few_at_a_time(data_dir: Path, target: Target) -> None:
    found = {f"aaaa-{n:04}": (ISSUED, text(2490 + n)) for n in range(TEXT_FETCHES + 2)}
    gated = Gated(Api(found))
    poller = poller_for(data_dir, gated, target)
    poll = asyncio.create_task(poller.poll_once())
    for _ in range(100):
        await asyncio.sleep(0)
    # Slow texts overlap, so one does not wait out the deadline of every one before it,
    # but no more than the limit are asked for at once.
    assert gated.most_waiting == TEXT_FETCHES
    gated.gate.set()
    await poll
    await drain(poller.sender)
    await poller.aclose()
    assert len(target.bodies) == len(found)


@pytest.mark.anyio
async def test_the_newest_correction_decides(data_dir: Path, target: Target) -> None:
    elsewhere = "30209850 31209850 31209650 30209650 30209850"
    later = ISSUED + timedelta(minutes=10)
    # Newest first, as the API lists them: the correction moved the area off the point.
    api = Api({"aaaa-0011": (later, text(area=elsewhere)), "aaaa-0010": (ISSUED, text())})
    poller = poller_for(data_dir, api, target)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    assert target.bodies == []


@pytest.mark.anyio
async def test_a_correction_off_the_point_ends_what_started(data_dir: Path, target: Target) -> None:
    elsewhere = "30209850 31209850 31209650 30209650 30209850"
    api = Api({"aaaa-0010": (ISSUED, text())})
    poller = poller_for(data_dir, api, target)
    await poller.poll_once()
    await drain(poller.sender)
    api.products = {
        "aaaa-0011": (ISSUED + timedelta(minutes=10), text(area=elsewhere)),
        **api.products,
    }
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    assert [(b["transition"], b["item"].get("end_reason")) for b in target.bodies] == [
        ("started", None),
        ("ended", "gone"),
    ]


@pytest.mark.anyio
async def test_a_restart_does_not_set_a_correction_back_to_the_original(
    data_dir: Path, target: Target
) -> None:
    low = "Probability of Watch Issuance...20 percent"
    high = "Probability of Watch Issuance...80 percent"
    later = ISSUED + timedelta(minutes=10)
    found = {
        "aaaa-0011": (later, text(probability=high)),
        "aaaa-0010": (ISSUED, text(probability=low)),
    }
    first = poller_for(data_dir, Api(found), target)
    await first.poll_once()
    await drain(first.sender)
    await first.aclose()
    # After a restart the correction's text fails, and only the original is read.
    api = Api(found)
    api.failing.add("aaaa-0011")
    again = poller_for(data_dir, api, target)
    await again.poll_once()
    await drain(again.sender)
    (held,) = again.items.values()
    assert held.watch_probability_percent == 80
    api.failing.clear()
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    assert [b["transition"] for b in target.bodies] == ["started"]


@pytest.mark.anyio
async def test_a_restart_does_not_start_what_a_correction_moved_away(
    data_dir: Path, target: Target
) -> None:
    elsewhere = "30209850 31209850 31209650 30209650 30209850"
    found = {
        "aaaa-0011": (ISSUED + timedelta(minutes=10), text(area=elsewhere)),
        "aaaa-0010": (ISSUED, text()),
    }
    first = poller_for(data_dir, Api(found), target)
    await first.poll_once()
    await first.aclose()
    api = Api(found)
    api.failing.add("aaaa-0011")
    again = poller_for(data_dir, api, target)
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    assert target.bodies == []


@pytest.mark.anyio
async def test_a_text_that_keeps_failing_makes_the_source_stale(
    data_dir: Path, target: Target
) -> None:
    ticks = [0.0]
    service = Service(
        config.load(data_dir),
        data_dir,
        clock=lambda: NOW + timedelta(seconds=ticks[0]),
        monotonic=lambda: ticks[0],
        callback_key=b"k" * 32,
    )
    api = Api({"aaaa-0010": (ISSUED, text())})
    poller = SpcMdPoller(
        config.load(data_dir),
        data_dir,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(api)),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )
    await poller.poll_once()
    # A new discussion is listed whose text keeps failing, while the list answers.
    api.products["aaaa-0012"] = (ISSUED + timedelta(minutes=1), text(2490))
    api.failing.add("aaaa-0012")
    ticks[0] = 60.0
    await poller.poll_once()
    assert not poller.stale
    ticks[0] = 32 * 60.0
    await poller.poll_once()
    assert poller.stale
    assert poller.last_success == NOW + timedelta(minutes=32)
    assert poller.last_good() == NOW
    # Read at last: current again.
    api.failing.clear()
    await poller.poll_once()
    await poller.aclose()
    assert not poller.stale


@pytest.mark.anyio
async def test_a_text_that_cannot_be_read_makes_the_source_stale_until_it_is_too_old(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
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
    api = Api({"aaaa-0050": (ISSUED, text())})
    poller = SpcMdPoller(
        config.load(data_dir),
        data_dir,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(api)),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )
    await poller.poll_once()
    # A new discussion is listed whose text stormhook cannot read. It may cover home.
    api.products["aaaa-0051"] = (ISSUED + timedelta(minutes=1), "nothing to read here")
    ticks[0] = 60.0
    await poller.poll_once()
    poller._check_staleness()
    assert not poller.stale
    ticks[0] = 32 * 60.0
    await poller.poll_once()
    poller._check_staleness()
    assert poller.stale
    assert poller.last_good() == NOW
    # Once it is older than the look-back it no longer counts, though it was never read.
    ticks[0] = 13 * 60 * 60.0
    await poller.poll_once()
    poller._check_staleness()
    await poller.aclose()
    assert not poller.stale
    assert api.texts.count("/products/aaaa-0051") == 1
    stale, current = recorder.reported
    assert stale.title == "SPC mesoscale discussions are stale"
    assert stale.detail.startswith(
        "The text of one or more discussions could not be read for over 30 minutes."
    )
    assert "could not be read for over 30 minutes" in caplog.text
    assert current.detail.startswith(
        "No recent discussion's text is overdue any more. Everything was last read at"
    )
    for said in (stale.detail, current.detail):
        assert "successful fetch" not in said and "fetched successfully" not in said


@pytest.mark.anyio
async def test_a_text_that_keeps_failing_is_named_as_not_fetched(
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
    api = Api({"aaaa-0052": (ISSUED, text())})
    api.failing.add("aaaa-0052")
    poller = SpcMdPoller(
        config.load(data_dir),
        data_dir,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(api)),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )
    await poller.poll_once()
    ticks[0] = 31 * 60.0
    await poller.poll_once()
    poller._check_staleness()
    await poller.aclose()
    (stale,) = recorder.reported
    assert stale.detail.startswith(
        "The text of one or more discussions could not be fetched for over 30 minutes."
    )


def ticking_poller(
    data_dir: Path, api: Handler, target: Target, ticks: list[float], recorder: Recorder
) -> SpcMdPoller:
    """Make a poller whose clocks read ``ticks[0]`` seconds after NOW, mailing ``recorder``."""
    service = Service(
        config.load(data_dir),
        data_dir,
        clock=lambda: NOW + timedelta(seconds=ticks[0]),
        monotonic=lambda: ticks[0],
        callback_key=b"k" * 32,
        mailer=recorder,
    )
    return SpcMdPoller(
        config.load(data_dir),
        data_dir,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(api)),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )


@pytest.mark.anyio
async def test_a_failing_text_that_then_cannot_be_read_stays_stale_from_when_it_first_failed(
    data_dir: Path, target: Target
) -> None:
    ticks = [0.0]
    recorder = Recorder()
    api = Api({"aaaa-0060": (ISSUED, text())})
    poller = ticking_poller(data_dir, api, target, ticks, recorder)
    await poller.poll_once()
    api.products["aaaa-0061"] = (ISSUED + timedelta(minutes=1), "nothing to read here")
    api.failing.add("aaaa-0061")
    ticks[0] = 60.0
    await poller.poll_once()
    ticks[0] = 32 * 60.0
    await poller.poll_once()
    poller._check_staleness()
    assert poller.stale
    # The text now arrives, and cannot be read. Nothing was read whole meanwhile, so
    # the source is as stale as it was: no all-clear, and no new count from here.
    api.failing.clear()
    ticks[0] = 34 * 60.0
    await poller.poll_once()
    poller._check_staleness()
    assert poller.stale
    assert poller.last_good() == NOW
    ticks[0] = 70 * 60.0
    await poller.poll_once()
    poller._check_staleness()
    await poller.aclose()
    (stale,) = recorder.reported
    assert stale.title == "SPC mesoscale discussions are stale"
    assert api.texts.count("/products/aaaa-0061") == 3


@pytest.mark.anyio
async def test_texts_not_fetched_and_not_read_are_both_named(
    data_dir: Path, target: Target
) -> None:
    ticks = [0.0]
    recorder = Recorder()
    api = Api(
        {
            "aaaa-0062": (ISSUED, text()),
            "aaaa-0063": (ISSUED + timedelta(minutes=1), "nothing to read here"),
        }
    )
    api.failing.add("aaaa-0062")
    poller = ticking_poller(data_dir, api, target, ticks, recorder)
    await poller.poll_once()
    ticks[0] = 31 * 60.0
    await poller.poll_once()
    poller._check_staleness()
    await poller.aclose()
    (stale,) = recorder.reported
    assert stale.detail.startswith(
        "The text of one or more discussions could not be fetched or read for over 30 minutes."
    )


@pytest.mark.anyio
async def test_a_list_that_cannot_be_fetched_is_reported_as_no_fetch_at_all(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    ticks = [0.0]
    recorder = Recorder()
    api = Api({"aaaa-0064": (ISSUED, text())})
    api.failing.add("aaaa-0064")
    down = [False]

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503) if down[0] else api(request)

    poller = ticking_poller(data_dir, handler, target, ticks, recorder)
    await poller.poll_once()
    # The list goes too. A text is overdue as well, but the whole source is unfetched,
    # and saying only that a text went unread would understate it.
    down[0] = True
    ticks[0] = 31 * 60.0
    with pytest.raises(FetchError):
        await poller.poll_once()
    poller._check_staleness()
    await poller.aclose()
    (stale,) = recorder.reported
    assert stale.detail.startswith(
        "No successful fetch of SPC mesoscale discussions for over 30 minutes."
    )
    assert "no successful fetch for over 30 minutes" in caplog.text
    assert "one or more discussions" not in stale.detail + caplog.text


@pytest.mark.anyio
async def test_a_list_that_goes_too_after_a_text_was_reported_is_emailed_as_well(
    data_dir: Path, target: Target
) -> None:
    ticks = [0.0]
    recorder = Recorder()
    api = Api({"aaaa-0065": (ISSUED, text())})
    api.failing.add("aaaa-0065")
    down = [False]

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503) if down[0] else api(request)

    poller = ticking_poller(data_dir, handler, target, ticks, recorder)
    await poller.poll_once()
    ticks[0] = 31 * 60.0
    await poller.poll_once()
    poller._check_staleness()
    assert len(recorder.reported) == 1
    # Then the list cannot be fetched either, for longer than the limit: the wider
    # failure is not left under the name of the narrower one.
    down[0] = True
    for minute in (32, 63):
        ticks[0] = minute * 60.0
        with pytest.raises(FetchError):
            await poller.poll_once()
        poller._check_staleness()
    down[0] = False
    api.failing.clear()
    ticks[0] = 65 * 60.0
    await poller.poll_once()
    poller._check_staleness()
    await poller.aclose()
    first, second, current = recorder.reported
    assert first.detail.startswith(
        "The text of one or more discussions could not be fetched for over 30 minutes."
    )
    assert second.detail.startswith(
        "No successful fetch of SPC mesoscale discussions for over 30 minutes."
    )
    assert current.detail.startswith("No recent discussion's text is overdue any more.")


@pytest.mark.anyio
async def test_a_later_failing_text_does_not_hold_up_a_new_discussion(
    data_dir: Path, target: Target
) -> None:
    api = Api(
        {
            "aaaa-0021": (ISSUED + timedelta(minutes=1), text(2490)),
            "aaaa-0020": (ISSUED, text()),
        }
    )
    api.failing.add("aaaa-0021")
    poller = poller_for(data_dir, api, target)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    assert [b["item"]["number"] for b in target.bodies] == [2484]


@pytest.mark.anyio
async def test_a_failing_text_too_old_to_fetch_no_longer_counts(
    data_dir: Path, target: Target
) -> None:
    ticks = [0.0]
    service = Service(
        config.load(data_dir),
        data_dir,
        clock=lambda: NOW + timedelta(seconds=ticks[0]),
        monotonic=lambda: ticks[0],
        callback_key=b"k" * 32,
    )
    api = Api({"aaaa-0030": (ISSUED, text())})
    api.failing.add("aaaa-0030")
    poller = SpcMdPoller(
        config.load(data_dir),
        data_dir,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(api)),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )
    await poller.poll_once()
    ticks[0] = 31 * 60.0
    await poller.poll_once()
    assert poller.stale
    # A discussion thirteen hours newer is listed: the failing one is no longer fetched,
    # so it no longer keeps the source stale while it stays in the list.
    api.products["aaaa-0031"] = (ISSUED + timedelta(hours=13), text(2499))
    await poller.poll_once()
    await poller.aclose()
    assert not poller.stale


@pytest.mark.anyio
async def test_a_failing_text_stops_counting_once_it_is_too_old_with_nothing_newer(
    data_dir: Path, target: Target
) -> None:
    ticks = [0.0]
    service = Service(
        config.load(data_dir),
        data_dir,
        clock=lambda: NOW + timedelta(seconds=ticks[0]),
        monotonic=lambda: ticks[0],
        callback_key=b"k" * 32,
    )
    api = Api({"aaaa-0040": (ISSUED, text())})
    api.failing.add("aaaa-0040")
    poller = SpcMdPoller(
        config.load(data_dir),
        data_dir,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(api)),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )
    await poller.poll_once()
    ticks[0] = 31 * 60.0
    await poller.poll_once()
    assert poller.stale
    # A quiet spell: nothing newer is issued, and the product stays in the list. Once
    # it is older than the look-back it is neither fetched nor counted any more.
    ticks[0] = 13 * 60 * 60.0
    await poller.poll_once()
    fetched = len(api.texts)
    assert not poller.stale
    ticks[0] += 120.0
    await poller.poll_once()
    await poller.aclose()
    assert len(api.texts) == fetched
    assert not poller.stale


@pytest.mark.anyio
async def test_an_old_product_still_listed_is_not_saved_again_at_every_poll(
    data_dir: Path, target: Target, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = [NOW]
    api = Api({"aaaa-0050": (ISSUED, text())})
    poller = clocked_poller(data_dir, api, target, at)
    await poller.poll_once()
    await drain(poller.sender)
    # Thirteen hours on, a discussion elsewhere is listed above the old one.
    elsewhere = "30209850 31209850 31209650 30209650 30209850"
    later = ISSUED + timedelta(hours=13)
    api.products = {"aaaa-0051": (later, text(2490, area=elsewhere)), **api.products}
    at[0] = later + timedelta(minutes=9)
    await poller.poll_once()
    await drain(poller.sender)
    write = poller._write
    writes: list[str] = []

    def counted(state: str) -> None:
        writes.append(state)
        write(state)

    monkeypatch.setattr(poller, "_write", counted)
    for _ in range(3):
        await poller.poll_once()
    await poller.aclose()
    # Nothing changed, so nothing is written.
    assert writes == []


@pytest.mark.anyio
async def test_the_list_gives_the_servers_time_with_a_cached_copys_age() -> None:
    api = Api(products())

    def cached(request: httpx2.Request) -> httpx2.Response:
        response = api(request)
        response.headers["Date"] = "Fri, 04 Dec 2026 00:20:00 GMT"
        response.headers["Age"] = "600"
        return response

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(cached)) as client:
        listed, served, body = await spc_md.fetch_list(client, contact=CONTACT)
    assert len(listed) == len(api.products)
    assert served == datetime(2026, 12, 4, 0, 30, tzinfo=UTC)
    assert isinstance(body, dict)
    assert len(body["@graph"]) == len(api.products)


@pytest.mark.anyio
async def test_recent_is_counted_by_the_servers_time_when_the_clock_is_wrong(
    data_dir: Path, target: Target
) -> None:
    api = Api({"aaaa-0060": (ISSUED, text())})

    def dated(request: httpx2.Request) -> httpx2.Response:
        response = api(request)
        response.headers["Date"] = "Fri, 04 Dec 2026 00:30:00 GMT"
        return response

    # A clock two days fast, as before NTP has set it, would call every product old.
    service = Service(
        config.load(data_dir),
        data_dir,
        clock=lambda: NOW + timedelta(days=2),
        callback_key=b"k" * 32,
    )
    poller = SpcMdPoller(
        config.load(data_dir),
        data_dir,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(dated)),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    assert api.texts == ["/products/aaaa-0060"]
    assert [b["transition"] for b in target.bodies] == ["started"]


@pytest.mark.anyio
async def test_an_end_delivers_the_window_a_correction_closed(
    data_dir: Path, target: Target
) -> None:
    at = [NOW]
    api = Api({"aaaa-0070": (ISSUED, text())})
    poller = clocked_poller(data_dir, api, target, at)
    await poller.poll_once()
    await drain(poller.sender)
    # A correction closes the window at 00:40Z, and the next poll comes after that.
    corrected = text(valid="Valid 040021Z - 040040Z")
    api.products = {"aaaa-0071": (ISSUED + timedelta(minutes=10), corrected), **api.products}
    at[0] = datetime(2026, 12, 4, 0, 45, tzinfo=UTC)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    assert [(b["transition"], b["item"]["valid_to"]) for b in target.bodies] == [
        ("started", "2026-12-04T01:45:00Z"),
        ("ended", "2026-12-04T00:40:00Z"),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("winners", [{"2026-2484": "no time"}, [], "none"])
async def test_a_state_file_with_winners_that_cannot_be_read_starts_from_nothing(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture, winners: Any
) -> None:
    first = poller_for(data_dir, Api({"aaaa-0080": (ISSUED, text())}), target)
    await first.poll_once()
    await drain(first.sender)
    await first.aclose()
    state = json.loads((data_dir / STATE_FILE).read_text(encoding="utf-8"))
    assert state["items"] and "winners" in state
    state["winners"] = winners
    (data_dir / STATE_FILE).write_text(json.dumps(state), encoding="utf-8")
    again = poller_for(data_dir, Api({"aaaa-0080": (ISSUED, text())}), target)
    assert again.items == {} and again.sent == {}
    assert "Could not read spc-md.json" in caplog.text
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    # Reported again, which is better than not at all.
    assert [b["transition"] for b in target.bodies] == ["started", "started"]


def test_a_newer_correction_still_open_starts_again_after_an_early_end() -> None:
    # The correction extending the window was read only after the window first given
    # closed: the end has gone, but the receiver still hears of the rest.
    item = read(text())
    longer = read(text(valid="Valid 040021Z - 040330Z"))
    assert item is not None and longer is not None
    first = diff({}, {item.id: item}, now=NOW)
    after = datetime(2026, 12, 4, 1, 50, tzinfo=UTC)
    second = diff(first.tracked, {item.id: item}, now=after, ended=first.ended)
    assert [(c.transition, c.end_reason) for c in second.changes] == [("ended", "expired")]
    later = after + timedelta(minutes=2)
    third = diff(
        second.tracked, {longer.id: longer}, now=later, ended=second.ended, newer={item.id}
    )
    assert [c.transition for c in third.changes] == ["started"]
    assert third.tracked[item.id].valid_to == datetime(2026, 12, 4, 3, 30, tzinfo=UTC)
    assert item.id not in third.ended
    # A product read before, or one whose window has closed too, does not.
    again = diff(second.tracked, {item.id: item}, now=later, ended=second.ended)
    assert again.changes == []
    closed = read(text(valid="Valid 040021Z - 040150Z"))
    assert closed is not None
    shut = diff(second.tracked, {closed.id: closed}, now=later, ended=second.ended, newer={item.id})
    assert shut.changes == []
    assert item.id in shut.ended


def clocked_poller(data_dir: Path, api: Api, target: Target, at: list[datetime]) -> SpcMdPoller:
    service = Service(config.load(data_dir), data_dir, clock=lambda: at[0], callback_key=b"k" * 32)
    return SpcMdPoller(
        config.load(data_dir),
        data_dir,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(api)),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )


@pytest.mark.anyio
async def test_an_extension_read_after_the_old_window_closed_starts_again(
    data_dir: Path, target: Target
) -> None:
    at = [NOW]
    api = Api({"aaaa-0010": (ISSUED, text())})
    poller = clocked_poller(data_dir, api, target, at)
    await poller.poll_once()
    await drain(poller.sender)
    # An extension is issued, but its text fails until after the first window closes.
    api.products = {
        "aaaa-0011": (ISSUED + timedelta(hours=1), text(valid="Valid 040021Z - 040330Z")),
        **api.products,
    }
    api.failing.add("aaaa-0011")
    at[0] = datetime(2026, 12, 4, 1, 50, tzinfo=UTC)
    await poller.poll_once()
    await drain(poller.sender)
    api.failing.clear()
    at[0] = datetime(2026, 12, 4, 1, 52, tzinfo=UTC)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    assert [(b["transition"], b["item"].get("end_reason")) for b in target.bodies] == [
        ("started", None),
        ("ended", "expired"),
        ("started", None),
    ]
    assert target.bodies[-1]["item"]["valid_to"] == "2026-12-04T03:30:00Z"


async def saved_start(data_dir: Path, found: dict[str, tuple[datetime, str]]) -> None:
    """Poll once and stop, leaving the discussion's started saved and unsent."""
    first = poller_for(data_dir, Api(found), Target())
    await first.poll_once()
    await first.aclose()
    assert [d.transition for d in first.sender.pending] == ["started"]


@pytest.mark.anyio
async def test_a_saved_start_waits_until_its_text_is_read_again(
    data_dir: Path, target: Target
) -> None:
    found = {"aaaa-0010": (ISSUED, text())}
    await saved_start(data_dir, found)
    api = Api(found)
    api.failing.add("aaaa-0010")
    again = poller_for(data_dir, api, target)
    await again.poll_once()
    await drain(again.sender)
    # Kept from before the restart is not confirmed: nothing goes yet.
    assert target.bodies == []
    api.failing.clear()
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    assert [b["transition"] for b in target.bodies] == ["started"]


@pytest.mark.anyio
async def test_a_saved_start_a_correction_moved_away_is_never_sent(
    data_dir: Path, target: Target
) -> None:
    elsewhere = "30209850 31209850 31209650 30209650 30209850"
    found = {"aaaa-0010": (ISSUED, text())}
    await saved_start(data_dir, found)
    # Corrected off the point while stormhook was stopped; at first no text can be read.
    found = {"aaaa-0011": (ISSUED + timedelta(minutes=10), text(area=elsewhere)), **found}
    api = Api(found)
    api.failing.update(found)
    again = poller_for(data_dir, api, target)
    await again.poll_once()
    await drain(again.sender)
    api.failing.clear()
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    assert target.bodies == []


@pytest.mark.anyio
async def test_a_trigger_is_current_only_once_every_recent_text_is_read(
    data_dir: Path, target: Target
) -> None:
    api = Api(products())
    api.failing = {"aaaa-0001", "aaaa-0002"}
    poller = poller_for(data_dir, api, target)
    (trigger,) = [t for t in config.load(data_dir).config.triggers if t.source == "spc.md"]
    await poller.poll_once()
    # The list was read, but one of the texts it names may cover the point.
    assert not poller.current(trigger)
    api.failing.clear()
    await poller.poll_once()
    assert poller.current(trigger)
    # One it has started is in effect whatever another text would have said.
    assert trigger.id in poller.sent
    api.products["aaaa-0005"] = (ISSUED, text(2485))
    api.failing = {"aaaa-0005"}
    await poller.poll_once()
    assert poller.current(trigger)
    await poller.aclose()


@pytest.mark.anyio
async def test_a_text_read_halfway_through_a_poll_is_not_current_before_it_is_judged(
    data_dir: Path, target: Target
) -> None:
    api = Api(products())
    api.failing = {"aaaa-0001"}
    (trigger,) = [t for t in config.load(data_dir).config.triggers if t.source == "spc.md"]
    seen: list[bool] = []

    async def serve(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("aaaa-0004"):
            # Slower than the one that covers the point, read meanwhile.
            while "aaaa-0001" not in poller._read:
                await asyncio.sleep(0)
            seen.append(poller.current(trigger))
        return api(request)

    poller = poller_for(data_dir, serve, target)
    await poller.poll_once()
    api.failing.clear()
    api.products["aaaa-0004"] = (ISSUED, text(2485, area="30209850 31209850 31209650 30209650"))
    await poller.poll_once()
    after = (poller.current(trigger), trigger.id in poller.sent)
    await poller.aclose()
    assert seen == [False]
    assert after == (True, True)


@pytest.mark.anyio
async def test_a_trigger_is_not_current_while_a_recent_text_cannot_be_read(
    data_dir: Path, target: Target
) -> None:
    (trigger,) = [t for t in config.load(data_dir).config.triggers if t.source == "spc.md"]
    poller = poller_for(data_dir, Api({"aaaa-0001": (ISSUED, "not a discussion")}), target)
    await poller.poll_once()
    current = poller.current(trigger)
    await poller.aclose()
    assert not current


@pytest.mark.anyio
async def test_a_stale_text_read_again_does_not_make_a_trigger_current_before_it_is_judged(
    data_dir: Path, target: Target
) -> None:
    # On, then with a later text unread for too long, which may be its correction.
    api = Api({"aaaa-0001": (ISSUED, text())})
    (trigger,) = [t for t in config.load(data_dir).config.triggers if t.source == "spc.md"]
    ticks = [0.0]
    seen: list[bool] = []

    async def serve(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("aaaa-0006"):
            while "aaaa-0005" not in poller._read:
                await asyncio.sleep(0)
            seen.append(poller.current(trigger))
        return api(request)

    service = Service(
        config.load(data_dir),
        data_dir,
        clock=lambda: NOW,
        monotonic=lambda: ticks[0],
        callback_key=b"k" * 32,
    )
    poller = SpcMdPoller(
        config.load(data_dir),
        data_dir,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(serve)),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )
    await poller.poll_once()
    api.products["aaaa-0005"] = (ISSUED, text(2485))
    api.failing = {"aaaa-0005"}
    await poller.poll_once()
    ticks[0] = 29 * 60.0
    await poller.poll_once()
    before = poller.current(trigger)
    ticks[0] = 31 * 60.0
    stale = poller.current(trigger)
    api.failing.clear()
    api.products["aaaa-0006"] = (ISSUED, text(2486))
    await poller.poll_once()
    after = poller.current(trigger)
    await poller.aclose()
    assert (before, stale, after) == (True, False, True)
    assert seen == [False]
