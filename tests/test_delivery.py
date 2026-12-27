import asyncio
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from test_nws_alerts import CONTACT, NOW, TOR, collection, feature

from stormhook import config
from stormhook.app import create_app
from stormhook.config import Transition
from stormhook.delivery import (
    ATTEMPTS,
    BACKOFF_SECONDS,
    SCHEMA,
    Delivery,
    Item,
    Opened,
    Sender,
    Sent,
    Started,
    body,
    dropped_why,
    plan,
)
from stormhook.poller import STATE_FILE, AlertsPoller
from stormhook.sources.nws_alerts import AlertItem, FetchError, parse
from stormhook.tracking import Change

# Invented, like every place and URL here. The webhook id is the part that must never
# be printed.
HOOK_ID = "invented-webhook-id-4242"
TARGET_URL = f"http://ha.example.invalid:8123/api/webhook/{HOOK_ID}"

CONFIG_TOML = """
[[targets]]
id = "ha-tornado"
name = "Home Assistant: tornado"

[[targets]]
id = "ha-other"
name = "Home Assistant: other"

[[triggers]]
id = "tornado-warning"
name = "Tornado warning"
target = "ha-tornado"
report = ["started", "updated", "ended"]
source = "nws.alerts"
events = ["Tornado Warning"]
"""

SECRETS_TOML = f"""
[location]
latitude = 35.2226
longitude = -97.4395

[contact]
email = "{CONTACT}"

[targets.ha-tornado]
url = "{TARGET_URL}"

[targets.ha-other]
url = "http://other.example.invalid/api/webhook/invented-other-id"
"""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    (tmp_path / config.CONFIG_FILE).write_text(CONFIG_TOML, encoding="utf-8")
    (tmp_path / config.SECRETS_FILE).write_text(SECRETS_TOML, encoding="utf-8")
    return tmp_path


def settings_with(
    data_dir: Path, extra: str = "", *, replace: tuple[str, str] | None = None
) -> config.Settings:
    text = CONFIG_TOML + extra
    if replace is not None:
        text = text.replace(*replace)
    (data_dir / config.CONFIG_FILE).write_text(text, encoding="utf-8")
    return config.load(data_dir)


def alert(message: str = "001", vtec: str = TOR, event: str = "Tornado Warning") -> AlertItem:
    items = parse(collection(feature([vtec], event=event, message=message)), now=NOW, known={})
    (item,) = items.values()
    return item


class Target:
    """A stand-in receiver: answers each request with the next queued answer."""

    def __init__(self) -> None:
        """Start answering 204 to everything."""
        self.answers: list[Callable[[httpx2.Request], httpx2.Response]] = []
        self.requests: list[httpx2.Request] = []
        self.on_request: Callable[[httpx2.Request], None] | None = None

    def answer(self, status: int) -> None:
        self.answers.append(lambda request: httpx2.Response(status))

    def refuse(self) -> None:
        def raise_(request: httpx2.Request) -> httpx2.Response:
            # Text that quotes the URL, as real exceptions do: none of it may be logged.
            raise httpx2.ConnectError(f"refused: {request.url}", request=request)

        self.answers.append(raise_)

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if self.on_request is not None:
            self.on_request(request)
        if self.answers:
            return self.answers.pop(0)(request)
        return httpx2.Response(204)

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


@pytest.fixture
def target() -> Target:
    return Target()


class Sleeps:
    """Records each wait instead of waiting."""

    def __init__(self) -> None:
        """Start with none."""
        self.waits: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)


def client_for(target: Target) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.MockTransport(target))


async def drain(sender: Sender) -> None:
    """Run the sender until nothing is pending, then stop it."""
    task = asyncio.create_task(sender.run())
    sender.wake()
    # Real time, briefly: a finished delivery's save runs in a thread.
    for _ in range(500):
        await asyncio.sleep(0.01)
        if sender.idle:
            break
    else:
        raise AssertionError("the sender never went idle")
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def delivery(item: Item | None = None, **fields: Any) -> Delivery:
    defaults: dict[str, Any] = {
        "id": "dlv_invented0000000000000",
        "trigger": "tornado-warning",
        "target": "ha-tornado",
        "transition": "started",
        "item": item or alert(),
    }
    return Delivery(**(defaults | fields))


async def nothing() -> None:
    return None


ALL: list[Transition] = ["started", "updated", "ended"]


def memory(items: dict[str, str], *, report: list[Transition] = ALL) -> Sent:
    """Return what the tornado trigger remembers starting, reporting ``report``."""
    expects_end = {"started", "ended"} <= set(report)
    return {
        "tornado-warning": Started(
            name="Tornado warning",
            report=report,
            items={k: Opened(target=v, expects_end=expects_end) for k, v in items.items()},
        )
    }


# Planning


def kinds(deliveries: list[Delivery]) -> list[tuple[str, str, str, str]]:
    return [(d.trigger, d.target, d.transition, d.item.id) for d in deliveries]


def test_a_matching_trigger_starts_updates_and_ends(data_dir: Path) -> None:
    triggers = config.load(data_dir).config.triggers
    first, second = alert(), alert("002", TOR.replace("NEW", "CON"))
    started, sent = plan([Change("started", first)], {first.id: first}, {}, triggers)
    updated, sent = plan([Change("updated", second)], {first.id: second}, sent, triggers)
    ended, sent = plan([Change("ended", second, "expired")], {}, sent, triggers)
    key = first.id
    assert kinds(started) == [("tornado-warning", "ha-tornado", "started", key)]
    assert kinds(updated) == [("tornado-warning", "ha-tornado", "updated", key)]
    assert kinds(ended) == [("tornado-warning", "ha-tornado", "ended", key)]
    assert ended[0].end_reason == "expired"
    assert ended[0].item == second
    assert sent == {}
    # Every delivery its own id, and all of them random.
    assert len({d.id for d in started + updated + ended}) == 3


def test_only_the_transitions_a_trigger_reports_are_delivered(data_dir: Path) -> None:
    triggers = settings_with(
        data_dir, replace=('["started", "updated", "ended"]', '["ended"]')
    ).config.triggers
    item = alert()
    started, sent = plan([Change("started", item)], {item.id: item}, {}, triggers)
    ended, _ = plan([Change("ended", item, "gone")], {}, sent, triggers)
    # Nothing for the start, but the trigger remembers it, so the end is sent.
    assert started == []
    assert kinds(ended) == [("tornado-warning", "ha-tornado", "ended", item.id)]


def test_no_end_goes_out_for_an_item_the_trigger_never_started(data_dir: Path) -> None:
    triggers = config.load(data_dir).config.triggers
    item = alert()
    assert plan([Change("ended", item, "gone")], {}, {}, triggers) == ([], {})


def test_a_new_trigger_catches_up_with_an_alert_already_in_force(data_dir: Path) -> None:
    triggers = config.load(data_dir).config.triggers
    item = alert()
    # Tracked from before the trigger existed, and nothing changed this poll.
    deliveries, sent = plan([], {item.id: item}, {}, triggers)
    assert kinds(deliveries) == [("tornado-warning", "ha-tornado", "started", item.id)]
    assert sent == memory({item.id: "ha-tornado"})
    # Once only.
    assert plan([], {item.id: item}, sent, triggers) == ([], sent)


def test_a_retargeted_trigger_ends_at_its_old_target_and_starts_at_its_new(
    data_dir: Path,
) -> None:
    item = alert()
    sent = memory({item.id: "ha-tornado"})
    triggers = settings_with(
        data_dir, replace=('target = "ha-tornado"', 'target = "ha-other"')
    ).config.triggers
    deliveries, sent = plan([], {item.id: item}, sent, triggers)
    assert kinds(deliveries) == [
        ("tornado-warning", "ha-tornado", "ended", item.id),
        ("tornado-warning", "ha-other", "started", item.id),
    ]
    assert deliveries[0].end_reason == "trigger_changed"
    ended, _ = plan([Change("ended", item, "gone")], {}, sent, triggers)
    assert kinds(ended) == [("tornado-warning", "ha-other", "ended", item.id)]


def test_an_alert_that_ended_after_a_retarget_ends_where_it_started(data_dir: Path) -> None:
    item = alert()
    triggers = settings_with(
        data_dir, replace=('target = "ha-tornado"', 'target = "ha-other"')
    ).config.triggers
    ended, sent = plan(
        [Change("ended", item, "expired")], {}, memory({item.id: "ha-tornado"}), triggers
    )
    assert kinds(ended) == [("tornado-warning", "ha-tornado", "ended", item.id)]
    assert ended[0].end_reason == "expired"
    assert sent == {}


def test_a_trigger_no_longer_watching_the_event_ends_the_alert(data_dir: Path) -> None:
    item = alert()
    triggers = settings_with(
        data_dir, replace=('events = ["Tornado Warning"]', 'events = ["Flood Warning"]')
    ).config.triggers
    deliveries, sent = plan([], {item.id: item}, memory({item.id: "ha-tornado"}), triggers)
    assert kinds(deliveries) == [("tornado-warning", "ha-tornado", "ended", item.id)]
    assert deliveries[0].end_reason == "trigger_changed"
    assert sent == {}


def test_a_disabled_trigger_ends_what_it_started_and_then_forgets(data_dir: Path) -> None:
    item, other = alert(), alert("002", TOR.replace("0042", "0043"))
    triggers = settings_with(
        data_dir, replace=('source = "nws.alerts"', 'source = "nws.alerts"\nenabled = false')
    ).config.triggers
    sent = memory({item.id: "ha-tornado", other.id: "ha-tornado"})
    # One still in force, one that ended this poll: each gets its own reason.
    deliveries, sent = plan([Change("ended", other, "gone")], {item.id: item}, sent, triggers)
    assert sorted((d.item.id, d.transition, d.end_reason) for d in deliveries) == [
        (item.id, "ended", "trigger_changed"),
        (other.id, "ended", "gone"),
    ]
    assert sent == {}
    assert plan([Change("started", item)], {item.id: item}, {}, triggers) == ([], {})


@pytest.mark.parametrize(
    ("report", "told"),
    [(ALL, True), (["started"], False), (["ended"], False)],
)
def test_a_removed_trigger_ends_what_it_started_as_it_was_configured(
    data_dir: Path, report: list[Transition], told: bool
) -> None:
    item = alert()
    sent = memory({item.id: "ha-tornado"}, report=report)
    # An alert that really ended meanwhile gets its end only if it reported ends.
    real, _ = plan([Change("ended", item, "expired")], {}, sent, [])
    assert [d.end_reason for d in real] == (["expired"] if "ended" in report else [])
    deliveries, sent = plan([], {item.id: item}, sent, [])
    assert sent == {}
    if not told:
        # One that heard no end could take it for a new alarm, and one that heard
        # only ends for the all-clear on a warning still in force.
        assert deliveries == []
        return
    (ended,) = deliveries
    assert (ended.target, ended.transition, ended.end_reason) == (
        "ha-tornado",
        "ended",
        "trigger_changed",
    )
    assert ended.trigger_name == "Tornado warning"


@pytest.mark.parametrize(
    "now",
    [
        'target = "ha-other"\nreport = ["ended"]',
        'target = "ha-other"\nreport = ["started", "ended"]',
    ],
)
def test_a_target_that_heard_only_ends_gets_no_all_clear_when_the_trigger_moves(
    data_dir: Path, now: str
) -> None:
    item = alert()
    # Started while it reported only ends; whatever it reports now, the old target
    # never heard a start, so an early end there would read as the all-clear.
    triggers = settings_with(
        data_dir, replace=('target = "ha-tornado"\nreport = ["started", "updated", "ended"]', now)
    ).config.triggers
    sent = memory({item.id: "ha-tornado"}, report=["ended"])
    deliveries, sent = plan([], {item.id: item}, sent, triggers)
    assert all(d.target == "ha-other" for d in deliveries)
    ended, _ = plan([Change("ended", item, "expired")], {}, sent, triggers)
    assert kinds(ended) == [("tornado-warning", "ha-other", "ended", item.id)]


def test_an_item_updated_into_an_unwatched_event_is_ended_by_the_trigger(
    data_dir: Path,
) -> None:
    triggers = config.load(data_dir).config.triggers
    item = alert()
    other = alert("002", TOR.replace("NEW", "CON"), event="Severe Thunderstorm Warning")
    sent = memory({item.id: "ha-tornado"})
    deliveries, sent = plan([Change("updated", other)], {other.id: other}, sent, triggers)
    assert kinds(deliveries) == [("tornado-warning", "ha-tornado", "ended", item.id)]
    assert deliveries[0].end_reason == "trigger_changed"
    assert sent == {}


def test_events_edited_while_the_alert_updates_still_end_it(data_dir: Path) -> None:
    item = alert()
    update = alert("002", TOR.replace("NEW", "CON"))
    triggers = settings_with(
        data_dir, replace=('events = ["Tornado Warning"]', 'events = ["Flood Warning"]')
    ).config.triggers
    sent = memory({item.id: "ha-tornado"})
    deliveries, sent = plan([Change("updated", update)], {item.id: update}, sent, triggers)
    assert kinds(deliveries) == [("tornado-warning", "ha-tornado", "ended", item.id)]
    assert deliveries[0].end_reason == "trigger_changed"
    assert sent == {}


def test_a_dropped_lane_says_whether_its_item_ended_or_its_trigger_left() -> None:
    start = delivery()
    expired = delivery(transition="ended", end_reason="expired")
    left = delivery(transition="ended", end_reason="trigger_changed")
    # No end queued: the item is no longer tracked, so it is over.
    assert dropped_why([start]) == "it ended"
    assert dropped_why([start, expired]) == "it ended"
    assert dropped_why([start, left]) == "the trigger stopped reporting it there"


def test_memory_of_an_item_no_longer_tracked_is_dropped(data_dir: Path) -> None:
    triggers = config.load(data_dir).config.triggers
    sent = memory({"KOUN.TO.W.0001.2026": "ha-tornado"})
    assert plan([], {}, sent, triggers) == ([], {})


# The payload


# The tornado trigger's id, given to a forecast trigger that reports only starts.
TO_FORECAST = (
    'name = "Tornado warning"\ntarget = "ha-tornado"\nreport = ["started", "updated", "ended"]\n'
    'source = "nws.alerts"\nevents = ["Tornado Warning"]',
    'name = "Freeze"\ntarget = "ha-tornado"\nreport = ["started"]\nsource = "nws.forecast"\n'
    'metric = "min_temperature"\nbelow = 32\nwithin_hours = 24',
)


def test_a_trigger_now_reading_another_source_ends_alerts_as_it_was_configured(
    data_dir: Path,
) -> None:
    triggers = settings_with(data_dir, replace=TO_FORECAST).config.triggers
    assert [t.source for t in triggers] == ["nws.forecast"]
    item = alert()
    sent = memory({item.id: "ha-tornado"})
    # Gone from NWS alerts: the alert's own end still goes where it was set to.
    real, _ = plan([Change("ended", item, "expired")], {}, sent, triggers)
    assert [(d.transition, d.end_reason, d.trigger_name) for d in real] == [
        ("ended", "expired", "Tornado warning")
    ]
    # Still in force: the trigger's own end, and nothing started by the new one.
    deliveries, sent = plan([], {item.id: item}, sent, triggers)
    assert [(d.transition, d.end_reason, d.trigger_name) for d in deliveries] == [
        ("ended", "trigger_changed", "Tornado warning")
    ]
    assert sent == {}


def test_the_payload_is_the_documented_shape_in_utc() -> None:
    # Central time, as the NWS writes it; the payload gives UTC.
    central = timezone(timedelta(hours=-6))
    item = alert().model_copy(
        update={
            "issued_at": datetime(2026, 12, 5, 16, 47, tzinfo=central),
            "expires_at": datetime(2026, 12, 5, 17, 45, tzinfo=central),
            "ends_at": None,
        }
    )
    payload = body(
        delivery(item, attempts=2),
        "Tornado warning",
        datetime(2026, 12, 5, 23, 0, 9, 500_000, tzinfo=UTC),
    )
    assert set(payload) == {"schema", "delivery", "trigger", "transition", "item"}
    assert payload["schema"] == SCHEMA
    assert payload["delivery"] == {
        "id": "dlv_invented0000000000000",
        "attempt": 2,
        "sent_at": "2026-12-05T23:00:09Z",
        "test": False,
        "callback": None,
    }
    assert payload["trigger"] == {"id": "tornado-warning", "name": "Tornado warning"}
    assert payload["transition"] == "started"
    out = payload["item"]
    assert out["source"] == "nws.alerts"
    assert out["id"] == item.id
    assert out["issued_at"] == "2026-12-05T22:47:00Z"
    assert out["expires_at"] == "2026-12-05T23:45:00Z"
    assert out["ends_at"] is None
    assert "end_reason" not in out
    assert "35.2226" not in json.dumps(payload)
    assert "97.4395" not in json.dumps(payload)


def test_an_ended_payload_says_why() -> None:
    payload = body(delivery(transition="ended", end_reason="gone"), "Tornado warning", NOW)
    assert payload["item"]["end_reason"] == "gone"


# Sending


@pytest.mark.anyio
async def test_a_delivery_is_posted_as_json_and_then_forgotten(
    data_dir: Path, target: Target
) -> None:
    saves: list[list[bool]] = []

    async def save() -> None:
        saves.append([d.in_flight for d in sender.pending])

    sender = Sender(config.load(data_dir), save=save, client=client_for(target), clock=lambda: NOW)
    sender.add([delivery()])
    await drain(sender)
    await sender.aclose()
    (request,) = target.requests
    assert request.method == "POST"
    assert str(request.url) == TARGET_URL
    assert request.headers["Content-Type"] == "application/json"
    assert CONTACT not in json.dumps(dict(request.headers))
    assert target.bodies[0]["delivery"]["attempt"] == 1
    assert sender.pending == []
    # Marked in flight on disk before the request, and forgotten once answered.
    assert saves == [[True], []]
    assert sender.failed == 0


@pytest.mark.anyio
@pytest.mark.parametrize("fail", ["503", "408", "429", "refused"])
async def test_a_failed_request_is_retried_twice_with_backoff(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture, fail: str
) -> None:
    caplog.set_level(logging.DEBUG)
    for _ in range(ATTEMPTS):
        target.refuse() if fail == "refused" else target.answer(int(fail))
    sleeps = Sleeps()
    sender = Sender(config.load(data_dir), save=nothing, client=client_for(target), sleep=sleeps)
    sender.add([delivery()])
    await drain(sender)
    await sender.aclose()
    assert [b["delivery"]["attempt"] for b in target.bodies] == [1, 2, 3]
    assert {b["delivery"]["id"] for b in target.bodies} == {"dlv_invented0000000000000"}
    assert sleeps.waits == list(BACKOFF_SECONDS)
    assert sender.failed == 1
    assert sender.pending == []
    assert "after 3 attempts" in caplog.text
    assert HOOK_ID not in caplog.text
    assert "refused:" not in caplog.text


@pytest.mark.anyio
async def test_a_retry_that_succeeds_is_not_a_failure(data_dir: Path, target: Target) -> None:
    target.answer(502)
    sleeps = Sleeps()
    sender = Sender(config.load(data_dir), save=nothing, client=client_for(target), sleep=sleeps)
    sender.add([delivery()])
    await drain(sender)
    await sender.aclose()
    assert len(target.requests) == 2
    assert sleeps.waits == [BACKOFF_SECONDS[0]]
    assert sender.failed == 0


@pytest.mark.anyio
@pytest.mark.parametrize("status", [400, 404, 405])
async def test_a_client_error_is_not_retried(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    target.answer(status)
    sender = Sender(config.load(data_dir), save=nothing, client=client_for(target), sleep=Sleeps())
    sender.add([delivery()])
    await drain(sender)
    await sender.aclose()
    assert len(target.requests) == 1
    assert sender.failed == 1
    assert f"HTTP {status}); not retried" in caplog.text


@pytest.mark.anyio
async def test_a_target_without_a_url_fails_without_a_request(
    data_dir: Path, target: Target
) -> None:
    (data_dir / config.SECRETS_FILE).write_text(
        SECRETS_TOML.split("[targets.ha-tornado]")[0], encoding="utf-8"
    )
    sender = Sender(config.load(data_dir), save=nothing, client=client_for(target))
    sender.add([delivery()])
    await drain(sender)
    await sender.aclose()
    assert target.requests == []
    assert sender.failed == 1


@pytest.mark.anyio
async def test_a_delivery_after_a_restart_gets_one_more_try_at_least(
    data_dir: Path, target: Target
) -> None:
    for _ in range(5):
        target.answer(503)
    sender = Sender(config.load(data_dir), save=nothing, client=client_for(target), sleep=Sleeps())
    sender.add([delivery(attempts=3)])
    await drain(sender)
    await sender.aclose()
    assert [b["delivery"]["attempt"] for b in target.bodies] == [4]


@pytest.mark.anyio
async def test_order_is_kept_per_item_and_a_stuck_one_holds_up_nothing_else(
    data_dir: Path, target: Target
) -> None:
    first = alert()
    other = alert("sv", TOR.replace(".TO.W.0042", ".TO.W.0043"))
    release = asyncio.Event()

    async def held_sleep(seconds: float) -> None:
        await release.wait()

    target.answer(503)  # The first item's started fails once and waits to retry.
    sender = Sender(
        config.load(data_dir), save=nothing, client=client_for(target), sleep=held_sleep
    )
    sender.add(
        [
            delivery(first, id="dlv_a_started_00000000000"),
            delivery(first, id="dlv_a_updated_00000000000", transition="updated"),
            delivery(other, id="dlv_b_started_00000000000"),
        ]
    )
    task = asyncio.create_task(sender.run())
    sender.wake()
    for _ in range(200):
        await asyncio.sleep(0)
    sent = [b["delivery"]["id"] for b in target.bodies]
    # The other item went while the first waits; the first item's update did not.
    assert sent == ["dlv_a_started_00000000000", "dlv_b_started_00000000000"]
    release.set()
    for _ in range(200):
        await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await sender.aclose()
    sent = [b["delivery"]["id"] for b in target.bodies]
    assert sent[2:] == ["dlv_a_started_00000000000", "dlv_a_updated_00000000000"]


# With the poller


@pytest.mark.anyio
async def test_a_start_for_a_trigger_now_reading_another_source_is_dropped(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    settings = settings_with(data_dir, replace=TO_FORECAST)
    sender = Sender(settings, save=nothing, client=client_for(target))
    sender.add([delivery()])
    await drain(sender)
    await sender.aclose()
    assert target.requests == []
    assert (
        "Dropped delivery dlv_invented0000000000000: trigger tornado-warning now reads"
        " another source"
    ) in caplog.text


def poller_for(
    data_dir: Path,
    feed: Callable[[httpx2.Request], httpx2.Response],
    target: Target,
    now: datetime = NOW,
    **kw: Any,
) -> AlertsPoller:
    return AlertsPoller(
        config.load(data_dir),
        data_dir,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(feed)),
        delivery_client=client_for(target),
        clock=lambda: now,
        **({"sleep": Sleeps()} | kw),
    )


def answering(*bodies: dict[str, Any]) -> Callable[[httpx2.Request], httpx2.Response]:
    queue = list(bodies)

    def answer(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=queue.pop(0) if queue else collection())

    return answer


@pytest.mark.anyio
async def test_a_delivery_is_on_disk_before_it_is_first_sent(
    data_dir: Path, target: Target
) -> None:
    on_disk: list[list[str]] = []

    def look(request: httpx2.Request) -> None:
        path = data_dir / STATE_FILE
        saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        on_disk.append([d["id"] for d in saved.get("outbox", [])])

    target.on_request = look
    poller = poller_for(data_dir, answering(collection(feature([TOR]))), target)
    # Sending while the poll runs, as it does in service, so a wake that came before
    # the save would send before the file was written.
    sending = asyncio.create_task(poller.sender.run())
    await poller.poll_once()
    await drain(poller.sender)
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)
    await poller.aclose()
    sent_id = target.bodies[0]["delivery"]["id"]
    assert on_disk == [[sent_id]]
    saved = json.loads((data_dir / STATE_FILE).read_text(encoding="utf-8"))
    assert saved["outbox"] == []
    assert saved["sent"] == {
        "tornado-warning": {
            "name": "Tornado warning",
            "report": ["started", "updated", "ended"],
            "items": {"KOUN.TO.W.0042.2026": {"target": "ha-tornado", "expects_end": True}},
        }
    }
    # Target ids only: no URL reaches the state file.
    assert HOOK_ID not in (data_dir / STATE_FILE).read_text(encoding="utf-8")


@pytest.mark.anyio
async def test_a_restart_sends_what_was_pending_with_the_same_id(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(data_dir, answering(collection(feature([TOR]))), Target())
    await first.poll_once()
    await first.aclose()
    (pending,) = first.sender.pending
    again = poller_for(data_dir, answering(collection(feature([TOR]))), target)
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    # Sent once, with the id it was saved under, and not started a second time.
    assert [b["delivery"]["id"] for b in target.bodies] == [pending.id]


@pytest.mark.anyio
async def test_a_delivery_goes_out_even_when_the_state_cannot_be_saved(
    data_dir: Path, target: Target, monkeypatch: pytest.MonkeyPatch
) -> None:
    poller = poller_for(data_dir, answering(collection(feature([TOR]))), target)

    def broken(text: str) -> None:
        raise OSError("disk")

    monkeypatch.setattr(poller, "_write", broken)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    assert [b["transition"] for b in target.bodies] == ["started"]


def test_a_trigger_made_to_expect_a_callback_carries_on_with_what_it_started(
    data_dir: Path,
) -> None:
    # Callbacks are built, so expecting one is no reason to stand the target down.
    item = alert()
    triggers = settings_with(
        data_dir,
        '\n[callbacks]\nbase_url = "http://192.0.2.10:5002"\n',
        replace=('source = "nws.alerts"', 'source = "nws.alerts"\nexpect_callback = true'),
    ).config.triggers
    later = alert("002", TOR.replace("NEW", "CON"))
    deliveries, sent = plan(
        [Change("updated", later)], {item.id: later}, memory({item.id: "ha-tornado"}), triggers
    )
    assert kinds(deliveries) == [("tornado-warning", "ha-tornado", "updated", item.id)]
    assert sent == memory({item.id: "ha-tornado"})
    started, _ = plan([Change("started", item)], {item.id: item}, {}, triggers)
    assert kinds(started) == [("tornado-warning", "ha-tornado", "started", item.id)]


@pytest.mark.anyio
async def test_a_state_file_from_before_deliveries_still_loads(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(data_dir, answering(collection(feature([TOR]))), Target())
    await first.poll_once()
    await first.aclose()
    path = data_dir / STATE_FILE
    saved = json.loads(path.read_text(encoding="utf-8"))
    del saved["outbox"], saved["sent"]
    path.write_text(json.dumps(saved), encoding="utf-8")
    again = poller_for(data_dir, answering(collection(feature([TOR]))), target)
    assert list(again.items) == ["KOUN.TO.W.0042.2026"]
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    # Nothing remembered, so the trigger catches up with the alert in force.
    assert [b["transition"] for b in target.bodies] == ["started"]


def test_health_counts_failed_deliveries(data_dir: Path) -> None:
    # Mocked both ways and polling once an hour, so nothing leaves the machine.
    poller = poller_for(data_dir, answering(), Target(), interval=3600)
    poller.sender.failed = 2
    with TestClient(create_app(poller.service)) as client:
        answer = client.get("/health").json()
    assert answer["failed_deliveries"] == 2
    assert answer["status"] == "ok"


@pytest.mark.anyio
async def test_a_sender_that_dies_stops_the_poller_with_its_own_error(
    data_dir: Path, target: Target, monkeypatch: pytest.MonkeyPatch
) -> None:
    poller = poller_for(data_dir, answering(), target, interval=3600)

    async def boom() -> None:
        raise LookupError("sender")

    monkeypatch.setattr(poller.sender, "run", boom)
    with pytest.raises(LookupError):
        await poller.service.run()
    await poller.aclose()


@pytest.mark.anyio
async def test_a_saved_delivery_follows_the_trigger_as_it_is_now(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    why = "is disabled"
    settings = settings_with(
        data_dir, replace=('source = "nws.alerts"', 'source = "nws.alerts"\nenabled = false')
    )
    sender = Sender(settings, save=nothing, client=client_for(target))
    sender.add([delivery()])
    await drain(sender)
    await sender.aclose()
    assert target.requests == []
    assert sender.failed == 0
    assert f"Dropped delivery dlv_invented0000000000000: trigger tornado-warning {why}" in (
        caplog.text
    )


@pytest.mark.anyio
async def test_a_receiver_that_never_finishes_answering_is_a_failed_request(
    data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def stall(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(5)
        return httpx2.Response(204)

    sleeps = Sleeps()
    sender = Sender(
        config.load(data_dir),
        save=nothing,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(stall)),
        sleep=sleeps,
        deadline=0.05,
    )
    sender.add([delivery()])
    await drain(sender)
    await sender.aclose()
    assert sleeps.waits == list(BACKOFF_SECONDS)
    assert sender.failed == 1
    assert "failed (no answer in time) after 3 attempts" in caplog.text


# After a restart. The alert ends at 23:45Z; this is after it.
LATER = datetime(2026, 12, 6, 1, 0, tzinfo=UTC)


async def saved_start(data_dir: Path) -> Delivery:
    """Poll once and stop, leaving the alert's started saved and unsent."""
    first = poller_for(data_dir, answering(collection(feature([TOR]))), Target())
    await first.poll_once()
    await first.aclose()
    (pending,) = first.sender.pending
    return pending


@pytest.mark.anyio
async def test_nothing_saved_goes_out_before_the_first_good_poll(
    data_dir: Path, target: Target
) -> None:
    pending = await saved_start(data_dir)
    calls = [0]

    def feed(request: httpx2.Request) -> httpx2.Response:
        calls[0] += 1
        if calls[0] == 1:
            raise httpx2.ConnectError("refused", request=request)
        return httpx2.Response(200, json=collection(feature([TOR])))

    poller = poller_for(data_dir, feed, target)
    sending = asyncio.create_task(poller.sender.run())
    with pytest.raises(FetchError):
        await poller.poll_once()
    for _ in range(20):
        await asyncio.sleep(0.01)
    assert target.requests == []
    await poller.poll_once()
    await drain(poller.sender)
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)
    await poller.aclose()
    assert [b["delivery"]["id"] for b in target.bodies] == [pending.id]


@pytest.mark.anyio
async def test_an_alert_that_came_and_went_unannounced_is_not_sent_late(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    await saved_start(data_dir)
    poller = poller_for(data_dir, answering(collection()), target, now=LATER)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    assert target.requests == []
    assert (
        "Dropped 2 delivery(ies) for trigger tornado-warning, KOUN.TO.W.0042.2026 to target"
        in caplog.text
    )
    saved = json.loads((data_dir / STATE_FILE).read_text(encoding="utf-8"))
    assert saved["outbox"] == []
    assert saved["sent"] == {}


@pytest.mark.anyio
async def test_an_announced_alert_still_gets_its_update_and_end_after_a_restart(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(
        data_dir,
        answering(
            collection(feature([TOR])),
            collection(feature([TOR.replace("NEW", "CON")], message="002")),
        ),
        target,
    )
    await first.poll_once()
    await drain(first.sender)  # The start goes out.
    await first.poll_once()  # The update is saved, and then stormhook stops.
    await first.aclose()
    assert [d.transition for d in first.sender.pending] == ["updated"]
    again = poller_for(data_dir, answering(collection()), target, now=LATER)
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    assert [b["transition"] for b in target.bodies] == ["started", "updated", "ended"]


@pytest.mark.anyio
async def test_an_alert_cancelled_while_stormhook_was_down_is_not_announced_late(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    await saved_start(data_dir)
    # Not over by its own time, but no longer listed: cancelled. One response leaving
    # it out does not end it, so it is still tracked after the first poll.
    poller = poller_for(data_dir, answering(collection(), collection()), target)
    await poller.poll_once()
    await drain(poller.sender)
    assert target.requests == []
    assert [d.transition for d in poller.sender.pending] == ["started"]
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    assert target.requests == []
    assert "Dropped 2 delivery(ies) for trigger tornado-warning" in caplog.text
    saved = json.loads((data_dir / STATE_FILE).read_text(encoding="utf-8"))
    assert saved["outbox"] == []


@pytest.mark.anyio
async def test_a_held_start_goes_out_once_the_alert_is_listed_again(
    data_dir: Path, target: Target
) -> None:
    pending = await saved_start(data_dir)
    # Left out of one response, a copy briefly behind, and then listed again.
    poller = poller_for(data_dir, answering(collection(), collection(feature([TOR]))), target)
    await poller.poll_once()
    await drain(poller.sender)
    assert target.requests == []
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    assert [b["delivery"]["id"] for b in target.bodies] == [pending.id]


@pytest.mark.anyio
async def test_a_start_that_arrived_before_a_failed_save_still_gets_its_end(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(data_dir, answering(collection(feature([TOR]))), target)
    await first.poll_once()
    saving = first.sender._save
    calls = [0]

    async def failing_after_the_first() -> None:
        # The save before the request works; the one after the answer does not.
        calls[0] += 1
        if calls[0] == 1:
            await saving()

    first.sender._save = failing_after_the_first
    await drain(first.sender)
    await first.aclose()
    (started,) = target.bodies
    saved = json.loads((data_dir / STATE_FILE).read_text(encoding="utf-8"))
    assert [d["in_flight"] for d in saved["outbox"]] == [True]
    # The alert ends while stormhook is down. It may have heard the start, so the
    # start goes again with its own id, and the end follows it.
    again = poller_for(data_dir, answering(collection()), target, now=LATER)
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    assert [(b["transition"], b["delivery"]["id"]) for b in target.bodies[1:]] == [
        ("started", started["delivery"]["id"]),
        ("ended", target.bodies[2]["delivery"]["id"]),
    ]


class Stuck:
    """A wait that never ends, as when stormhook stops between attempts.

    The first ``passes`` waits end at once.
    """

    def __init__(self, passes: int = 0) -> None:
        """Not yet waiting."""
        self.waiting = asyncio.Event()
        self.passes = passes

    async def __call__(self, seconds: float) -> None:
        if self.passes:
            self.passes -= 1
            return
        self.waiting.set()
        await asyncio.Event().wait()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("failures", "resent"),
    [
        (["refused"], False),
        (["read timeout"], True),
        (["503"], True),
        # The first may have arrived, so the second being refused does not undo that.
        (["503", "refused"], True),
    ],
)
async def test_only_a_request_known_not_to_have_arrived_counts_as_unsent(
    data_dir: Path, target: Target, failures: list[str], resent: bool
) -> None:
    def failing(failure: str) -> Callable[[httpx2.Request], httpx2.Response]:
        def fail(request: httpx2.Request) -> httpx2.Response:
            if failure == "refused":
                raise httpx2.ConnectError("invented", request=request)
            if failure == "read timeout":
                raise httpx2.ReadTimeout("invented", request=request)
            # A proxy may say this after passing the request on.
            return httpx2.Response(503)

        return fail

    target.answers.extend(failing(f) for f in failures)
    stuck = Stuck(passes=len(failures) - 1)
    first = poller_for(data_dir, answering(collection(feature([TOR]))), target, sleep=stuck)
    sending = asyncio.create_task(first.sender.run())
    await first.poll_once()
    await asyncio.wait_for(stuck.waiting.wait(), 5)
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)
    await first.aclose()
    # Ended while stormhook was down. A start that cannot have arrived is dropped
    # with its end; one that may have is sent again, and then its end.
    again = poller_for(data_dir, answering(collection()), target, now=LATER)
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    later = [b["transition"] for b in target.bodies[len(failures) :]]
    assert later == (["started", "ended"] if resent else [])


@pytest.mark.anyio
async def test_a_trigger_retargeted_while_down_drops_its_unsent_start_and_starts_anew(
    data_dir: Path, target: Target
) -> None:
    await saved_start(data_dir)
    settings_with(data_dir, replace=('target = "ha-tornado"', 'target = "ha-other"'))
    poller = poller_for(data_dir, answering(collection(feature([TOR]))), target)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    # The old target never heard of it, so it hears nothing; the new one starts.
    assert [
        (r.url.host, b["transition"]) for r, b in zip(target.requests, target.bodies, strict=True)
    ] == [("other.example.invalid", "started")]


@pytest.mark.anyio
async def test_a_trigger_retargeted_while_down_ends_at_the_old_target(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(data_dir, answering(collection(feature([TOR]))), target)
    await first.poll_once()
    await drain(first.sender)
    await first.aclose()
    settings_with(data_dir, replace=('target = "ha-tornado"', 'target = "ha-other"'))
    again = poller_for(data_dir, answering(collection(feature([TOR]))), target)
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    got = [
        (r.url.host, b["transition"], b["item"].get("end_reason"))
        for r, b in zip(target.requests, target.bodies, strict=True)
    ]
    assert got[0] == ("ha.example.invalid", "started", None)
    assert sorted(got[1:]) == [
        ("ha.example.invalid", "ended", "trigger_changed"),
        ("other.example.invalid", "started", None),
    ]


@pytest.mark.anyio
async def test_a_removed_trigger_tells_its_target_by_the_name_it_had(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(data_dir, answering(collection(feature([TOR]))), target)
    await first.poll_once()
    await drain(first.sender)
    await first.aclose()
    (data_dir / config.CONFIG_FILE).write_text(
        CONFIG_TOML.split("[[triggers]]")[0], encoding="utf-8"
    )
    again = poller_for(data_dir, answering(collection(feature([TOR]))), target)
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    ended = target.bodies[-1]
    assert (ended["transition"], ended["item"]["end_reason"]) == ("ended", "trigger_changed")
    assert ended["trigger"] == {"id": "tornado-warning", "name": "Tornado warning"}


@pytest.mark.anyio
async def test_an_old_target_that_does_not_answer_holds_up_no_new_start(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(data_dir, answering(collection(feature([TOR]))), target)
    await first.poll_once()
    await drain(first.sender)
    await first.aclose()
    settings_with(data_dir, replace=('target = "ha-tornado"', 'target = "ha-other"'))

    def old_is_down(request: httpx2.Request) -> None:
        if request.url.host == "ha.example.invalid":
            raise httpx2.ConnectError("invented", request=request)

    target.on_request = old_is_down
    stuck = Stuck()
    again = poller_for(data_dir, answering(collection(feature([TOR]))), target, sleep=stuck)
    sending = asyncio.create_task(again.sender.run())
    await again.poll_once()
    await asyncio.wait_for(stuck.waiting.wait(), 5)
    for _ in range(500):
        if any(r.url.host == "other.example.invalid" for r in target.requests):
            break
        await asyncio.sleep(0.01)
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)
    await again.aclose()
    # The old target's end waits out its retries; the new target's start does not.
    assert [
        b["transition"]
        for r, b in zip(target.requests, target.bodies, strict=True)
        if r.url.host == "other.example.invalid"
    ] == ["started"]


@pytest.mark.anyio
async def test_a_trigger_disabled_while_down_still_ends_an_alert_that_ended(
    data_dir: Path, target: Target
) -> None:
    first = poller_for(data_dir, answering(collection(feature([TOR]))), target)
    await first.poll_once()
    await drain(first.sender)
    await first.aclose()
    settings_with(
        data_dir, replace=('source = "nws.alerts"', 'source = "nws.alerts"\nenabled = false')
    )
    again = poller_for(data_dir, answering(collection()), target, now=LATER)
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    assert [(b["transition"], b["item"].get("end_reason")) for b in target.bodies] == [
        ("started", None),
        ("ended", "expired"),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "change",
    [
        ('target = "ha-tornado"', 'target = "ha-other"'),
        ('events = ["Tornado Warning"]', 'events = ["Flood Warning"]'),
    ],
)
async def test_a_saved_start_does_not_go_where_its_trigger_no_longer_reports_it(
    data_dir: Path, target: Target, change: tuple[str, str]
) -> None:
    # No ends reported, so no early end will settle the saved start either.
    settings_with(data_dir, replace=('["started", "updated", "ended"]', '["started", "updated"]'))
    await saved_start(data_dir)
    text = (data_dir / config.CONFIG_FILE).read_text(encoding="utf-8")
    (data_dir / config.CONFIG_FILE).write_text(text.replace(*change), encoding="utf-8")
    poller = poller_for(data_dir, answering(collection(feature([TOR]))), target)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    assert all(r.url.host != "ha.example.invalid" for r in target.requests)


class Gate:
    """A wait that lasts until the test opens it."""

    def __init__(self) -> None:
        """Start closed, and not yet waited on."""
        self.waiting = asyncio.Event()
        self.open = asyncio.Event()

    async def __call__(self, seconds: float) -> None:
        self.waiting.set()
        await self.open.wait()


@pytest.mark.anyio
async def test_a_start_still_waiting_to_be_retried_goes_with_the_alert(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    target.refuse()
    gate = Gate()
    poller = poller_for(
        data_dir,
        answering(collection(feature([TOR])), collection(), collection()),
        target,
        sleep=gate,
    )
    sending = asyncio.create_task(poller.sender.run())
    await poller.poll_once()
    await asyncio.wait_for(gate.waiting.wait(), 5)
    # Cancelled while the start waits to be tried again: gone after two responses.
    await poller.poll_once()
    await poller.poll_once()
    assert [d.transition for d in poller.sender.pending] == ["started", "ended"]
    gate.open.set()
    for _ in range(500):
        if poller.sender.idle:
            break
        await asyncio.sleep(0.01)
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)
    await poller.aclose()
    # Only the first, refused try: no late alarm, and no end for a start never heard.
    assert len(target.requests) == 1
    assert "Dropped 2 delivery(ies) for trigger tornado-warning" in caplog.text


@pytest.mark.anyio
async def test_a_saved_start_follows_its_alert_into_an_event_the_trigger_does_not_watch(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    # No ends reported, so no early end will settle the saved start either.
    settings_with(data_dir, replace=('["started", "updated", "ended"]', '["started", "updated"]'))
    await saved_start(data_dir)
    # Updated while stormhook was down, into an event the trigger does not watch.
    moved = feature([TOR.replace("NEW", "CON")], event="Severe Thunderstorm Warning", message="002")
    poller = poller_for(data_dir, answering(collection(moved)), target)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    assert target.requests == []
    assert "trigger tornado-warning does not watch Severe Thunderstorm Warning" in caplog.text


@pytest.mark.anyio
async def test_a_saved_update_does_not_go_once_its_trigger_stops_reporting_updates(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    update = feature([TOR.replace("NEW", "CON")], message="002")
    first = poller_for(data_dir, answering(collection(feature([TOR])), collection(update)), target)
    await first.poll_once()
    await drain(first.sender)  # The start goes out.
    await first.poll_once()  # The update is saved, and then stormhook stops.
    await first.aclose()
    assert [d.transition for d in first.sender.pending] == ["updated"]
    settings_with(data_dir, replace=('["started", "updated", "ended"]', '["started", "ended"]'))
    again = poller_for(data_dir, answering(collection(update)), target)
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    assert [b["transition"] for b in target.bodies] == ["started"]
    assert "trigger tornado-warning no longer reports updated" in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("report", "dropped"),
    [
        # Its early end is queued, and goes with it.
        ('["started", "updated", "ended"]', "Dropped 2 delivery(ies) for trigger tornado-warning"),
        # No end is reported, so the start goes on its own.
        ('["started", "updated"]', "trigger tornado-warning does not watch Severe"),
    ],
)
async def test_a_start_waiting_to_be_retried_goes_with_an_alert_it_stops_watching(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture, report: str, dropped: str
) -> None:
    settings_with(data_dir, replace=('["started", "updated", "ended"]', report))
    target.refuse()
    gate = Gate()
    moved = feature([TOR.replace("NEW", "CON")], event="Severe Thunderstorm Warning", message="002")
    poller = poller_for(
        data_dir, answering(collection(feature([TOR])), collection(moved)), target, sleep=gate
    )
    sending = asyncio.create_task(poller.sender.run())
    await poller.poll_once()
    await asyncio.wait_for(gate.waiting.wait(), 5)
    # Updated into an event the trigger does not watch while the start waits.
    await poller.poll_once()
    gate.open.set()
    for _ in range(500):
        if poller.sender.idle:
            break
        await asyncio.sleep(0.01)
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)
    await poller.aclose()
    # Only the first, refused try: no end for a start the target never heard.
    assert len(target.requests) == 1
    assert dropped in caplog.text


async def refused_start_waiting(
    data_dir: Path, target: Target, gate: Gate, *, report: str | None = None
) -> tuple[AlertsPoller, asyncio.Task[None]]:
    """Poll once with the first try refused, and leave the start waiting on ``gate``.

    The next two responses leave the alert out, so the second of them ends it.
    """
    if report is not None:
        settings_with(data_dir, replace=('["started", "updated", "ended"]', report))
    target.refuse()
    poller = poller_for(
        data_dir,
        answering(collection(feature([TOR])), collection(), collection()),
        target,
        sleep=gate,
    )
    sending = asyncio.create_task(poller.sender.run())
    await poller.poll_once()
    await asyncio.wait_for(gate.waiting.wait(), 5)
    await poller.poll_once()
    return poller, sending


async def stop(poller: AlertsPoller, sending: asyncio.Task[None]) -> None:
    for _ in range(500):
        if poller.sender.idle:
            break
        await asyncio.sleep(0.01)
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)
    await poller.aclose()


@pytest.mark.anyio
async def test_a_start_whose_wait_ends_while_its_end_is_being_saved_goes_with_it(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    gate = Gate()
    poller, sending = await refused_start_waiting(data_dir, target, gate)
    saving = poller._save

    async def save_once_the_lane_has_run() -> None:
        # The end is planned and not yet released: the wait ends now.
        gate.open.set()
        for _ in range(500):
            if not poller.sender._busy:
                break
            await asyncio.sleep(0.01)
        await saving()

    poller._save = save_once_the_lane_has_run  # type: ignore[method-assign]
    await poller.poll_once()
    await stop(poller, sending)
    assert len(target.requests) == 1
    assert "Dropped 2 delivery(ies) for trigger tornado-warning" in caplog.text


@pytest.mark.anyio
async def test_a_start_whose_end_is_planned_while_it_is_saved_goes_with_it(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    gate = Gate()
    poller, sending = await refused_start_waiting(data_dir, target, gate)
    saving = poller.sender._save

    async def poll_during_the_save() -> None:
        # The save that marks the second try in flight: the alert ends meanwhile.
        if gate.open.is_set() and not polled:
            polled.append(True)
            await poller.poll_once()
        await saving()

    polled: list[bool] = []
    poller.sender._save = poll_during_the_save
    gate.open.set()
    await stop(poller, sending)
    assert polled
    assert len(target.requests) == 1
    assert "Dropped 2 delivery(ies) for trigger tornado-warning" in caplog.text


@pytest.mark.anyio
async def test_a_start_waiting_for_a_trigger_that_reports_no_end_goes_with_its_alert(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    gate = Gate()
    poller, sending = await refused_start_waiting(data_dir, target, gate, report='["started"]')
    await poller.poll_once()  # Gone from a second response: over, with no end to send.
    assert poller.items == {}
    gate.open.set()
    await stop(poller, sending)
    assert len(target.requests) == 1
    assert "Dropped 1 delivery(ies) for trigger tornado-warning" in caplog.text


@pytest.mark.anyio
async def test_alerts_are_current_from_the_first_good_poll_until_they_go_stale(
    data_dir: Path, target: Target
) -> None:
    ticks = [0.0]
    poller = poller_for(data_dir, answering(collection()), target, monotonic=lambda: ticks[0])
    (trigger,) = config.load(data_dir).config.triggers
    seen = [poller.current(trigger)]
    await poller.poll_once()
    seen.append(poller.current(trigger))
    ticks[0] = 11 * 60.0
    seen.append(poller.current(trigger))
    await poller.aclose()
    assert seen == [False, True, False]


@pytest.mark.anyio
async def test_alerts_are_not_current_while_one_listed_cannot_be_read(
    data_dir: Path, target: Target
) -> None:
    broken = feature([TOR])
    broken["properties"]["expires"] = None
    other = feature(["/O.NEW.KOUN.TO.W.0043.261205T2247Z-261205T2345Z/"], message="003")
    poller = poller_for(data_dir, answering(collection(broken), collection(broken, other)), target)
    (trigger,) = config.load(data_dir).config.triggers
    await poller.poll_once()
    seen = [poller.current(trigger)]
    # Once the trigger has something in effect, that much is known.
    await poller.poll_once()
    seen.append(poller.current(trigger))
    await poller.poll_once()
    await poller.aclose()
    assert seen == [False, True]
