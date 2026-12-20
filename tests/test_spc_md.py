"""SPC mesoscale discussions: reading the product text, tracking and delivering.

The texts are invented in the shape the research round quoted (2026-12-04), with
invented places; no test touches the network.
"""

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest
from test_delivery import HOOK_ID, TARGET_URL, Sleeps, Target, client_for, drain

from stormhook import config
from stormhook.__main__ import make_service
from stormhook.delivery import plan
from stormhook.md_poller import STATE_FILE, SpcMdPoller
from stormhook.service import Service
from stormhook.sources import spc_md
from stormhook.sources.spc_md import DiscussionItem, diff, parse

LATITUDE, LONGITUDE = 35.2226, -97.4395
CONTACT = "someone@example.com"
ISSUED = datetime(2026, 12, 4, 0, 21, tzinfo=UTC)
NOW = datetime(2026, 12, 4, 0, 30, tzinfo=UTC)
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
        if path == "/products/types/SWOMCD":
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
        return [r.url.path for r in self.requests if r.url.path != "/products/types/SWOMCD"]


def poller_for(data_dir: Path, api: Api, target: Target) -> SpcMdPoller:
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
async def test_an_id_that_cannot_go_in_a_url_is_left_out(data_dir: Path, target: Target) -> None:
    api = Api({"../alerts?x=1": (ISSUED, text())})
    poller = poller_for(data_dir, api, target)
    await poller.poll_once()
    await poller.aclose()
    assert api.texts == []


def test_the_service_reads_discussions_only_while_a_trigger_does(data_dir: Path) -> None:
    service = make_service(config.load(data_dir), data_dir)
    assert service is not None
    assert sorted(s.source for s in service.sources) == ["nws.alerts", "spc.md"]
