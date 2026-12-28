"""The service: what the sources share, and running them together."""

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import httpx2
import pytest
from test_delivery import CONFIG_TOML, SECRETS_TOML, delivery, memory
from test_nws_alerts import NOW, collection

from stormhook import config
from stormhook import service as service_module
from stormhook.callbacks import CALLBACKS_FILE
from stormhook.delivery import Sender, Sent
from stormhook.mqtt import Publisher
from stormhook.poller import AlertsPoller
from stormhook.service import Service, Source

KEY = b"k" * 32


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    (tmp_path / config.CONFIG_FILE).write_text(CONFIG_TOML, encoding="utf-8")
    (tmp_path / config.SECRETS_FILE).write_text(SECRETS_TOML, encoding="utf-8")
    return tmp_path


async def forever() -> None:
    await asyncio.Event().wait()


class Stand:
    """A stand-in source: runs and closes as told, and records that it did."""

    def __init__(
        self,
        name: str,
        log: list[str],
        *,
        run: Callable[[], Awaitable[None]] = forever,
        failed: int = 0,
        close_error: Exception | None = None,
        source: str = "stand",
    ) -> None:
        """Start fresh, with ``failed`` deliveries counted."""
        self.name = name
        self.source = source
        self.log = log
        self._run = run
        self._close_error = close_error
        self.stale = False
        self.sent: Sent = {}
        self.sender = cast(Sender, SimpleNamespace(failed=failed, pending=[]))

    async def run(self) -> None:
        try:
            await self._run()
        finally:
            self.log.append(f"{self.name} stopped")

    async def aclose(self) -> None:
        self.log.append(f"{self.name} closed")
        if self._close_error is not None:
            raise self._close_error


def service_in(data_dir: Path) -> Service:
    return Service(config.load(data_dir), data_dir, callback_key=KEY)


def test_the_service_is_stale_while_any_source_is_and_counts_every_failure(
    data_dir: Path,
) -> None:
    service = service_in(data_dir)
    log: list[str] = []
    first, second = Stand("first", log, failed=1), Stand("second", log, failed=2)
    service.sources += [cast(Source, first), cast(Source, second)]
    assert (service.stale, service.failed_deliveries) == (False, 3)
    second.stale = True
    assert service.stale


@pytest.mark.anyio
async def test_one_source_ending_stops_the_others_with_its_error(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = service_in(data_dir)
    log: list[str] = []

    async def broken() -> None:
        await asyncio.sleep(0.01)
        raise RuntimeError("a bug")

    stops: list[None] = []
    monkeypatch.setattr(service.callbacks, "stop", lambda: stops.append(None))
    service.sources += [
        cast(Source, Stand("steady", log)),
        cast(Source, Stand("broken", log, run=broken)),
    ]
    with pytest.raises(RuntimeError, match="a bug"):
        await service.run()
    assert sorted(log) == ["broken stopped", "steady stopped"]
    assert stops == [None]


@pytest.mark.anyio
async def test_closing_closes_every_source_and_the_callbacks_though_one_fails(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = service_in(data_dir)
    log: list[str] = []

    async def callbacks_closed() -> None:
        log.append("callbacks closed")

    monkeypatch.setattr(service.callbacks, "aclose", callbacks_closed)
    service.sources += [
        cast(Source, Stand("first", log, close_error=OSError("first"))),
        cast(Source, Stand("second", log, close_error=OSError("second"))),
    ]
    with pytest.raises(OSError, match="first"):
        await service.aclose()
    assert log == ["first closed", "second closed", "callbacks closed"]


@pytest.mark.anyio
async def test_a_poller_joins_the_service_it_is_given(data_dir: Path) -> None:
    settings = config.load(data_dir)
    service = Service(settings, data_dir, clock=lambda: NOW, callback_key=KEY)
    client = httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda r: httpx2.Response(200, json=collection()))
    )
    poller = AlertsPoller(settings, data_dir, service=service, client=client)
    assert service.sources == [poller]
    assert poller.callbacks is service.callbacks
    assert poller.mailer is service.mailer
    assert poller.trusted_now == service.clock.now
    assert poller.trusted_now() == NOW
    with pytest.raises(TypeError, match="come from the service"):
        AlertsPoller(settings, data_dir, service=service, clock=lambda: NOW)
    assert service.sources == [poller]
    await service.aclose()


def records_file(data_dir: Path) -> None:
    """Save callback records: one for the alerts, the rest for sources with no poller."""
    record = {
        "trigger": "freeze",
        "trigger_name": "Freeze",
        "transition": "started",
        "item": "min_temperature/2026-12-06",
        "target": "ha-tornado",
        "expires_at": "2026-12-05T23:00:30Z",
        "source": "nws.forecast",
    }
    records = [
        record
        | {"delivery": "dlv_invented0000000000000", "state": "waiting", "source": "nws.alerts"},
        record | {"delivery": "dlv_invented1111111111111", "state": "waiting"},
        record | {"delivery": "dlv_invented2222222222222", "state": "sending"},
        record | {"delivery": "dlv_invented3333333333333", "state": "confirmed"},
        record | {"delivery": "dlv_invented4444444444444", "state": "waiting", "source": "spc.md"},
    ]
    (data_dir / CALLBACKS_FILE).write_text(json.dumps({"records": records}), encoding="utf-8")


def recording(
    service: Service, monkeypatch: pytest.MonkeyPatch, fail: set[str] | None = None
) -> list[tuple[str, list[str]]]:
    """Record each start of the callbacks, raising for the sources in ``fail``."""
    calls: list[tuple[str, list[str]]] = []

    def start(pending: Iterable[str], *, source: str = "") -> None:
        calls.append((source, list(pending)))
        if source in (fail or set()):
            raise RuntimeError(f"a bug timing {source}")

    monkeypatch.setattr(service.callbacks, "start", start)
    return calls


def test_the_first_start_also_times_the_sources_no_poller_reads(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records_file(data_dir)
    service = service_in(data_dir)
    service.sources.append(cast(Source, Stand("alerts", [], source="nws.alerts")))
    calls = recording(service, monkeypatch)
    service.start_callbacks("nws.alerts", ["dlv_invented0000000000000"])
    service.start_callbacks("nws.alerts", [])
    # The alerts' record is the alerts' own call's alone. Of the other sources', what
    # is still being sent or confirmed is passed as in its outbox, which start leaves
    # as it is: that outbox may still hold the deliveries.
    assert calls == [
        ("nws.alerts", ["dlv_invented0000000000000"]),
        ("nws.forecast", ["dlv_invented2222222222222", "dlv_invented3333333333333"]),
        ("spc.md", []),
        ("nws.alerts", []),
    ]


def test_a_fault_timing_one_source_leaves_the_others_timed(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    records_file(data_dir)
    service = service_in(data_dir)
    service.sources.append(cast(Source, Stand("alerts", [], source="nws.alerts")))
    calls = recording(service, monkeypatch, fail={"nws.alerts", "nws.forecast"})
    # The polled source's own fault is the one raised, for its poller to log.
    with pytest.raises(RuntimeError, match=r"a bug timing nws\.alerts"):
        service.start_callbacks("nws.alerts", [])
    assert [source for source, _ in calls] == ["nws.alerts", "nws.forecast", "spc.md"]
    assert (
        "Could not time the callbacks kept for nws.forecast, which nothing polls (RuntimeError)"
        in caplog.text
    )


class Publishing:
    """A stand-in for the MQTT publisher: runs until cancelled, and says it stopped."""

    connected = True

    def __init__(self, log: list[str]) -> None:
        """Record to ``log``."""
        self.log = log

    async def run(self) -> None:
        try:
            await forever()
        finally:
            await asyncio.sleep(0)  # Its goodbye to the broker.
            self.log.append("sensors stopped")


@pytest.mark.anyio
async def test_the_sensors_are_published_beside_the_sources_and_say_goodbye(
    data_dir: Path,
) -> None:
    service = service_in(data_dir)
    log: list[str] = []
    service.sources.append(cast(Source, Stand("steady", log)))
    service.publisher = cast(Publisher, Publishing(log))
    running = asyncio.create_task(service.run())
    await asyncio.sleep(0.01)
    assert log == []
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert sorted(log) == ["sensors stopped", "steady stopped"]


@pytest.mark.anyio
async def test_a_source_with_a_callback_due_waits_for_what_the_broker_kept(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records_file(data_dir)
    service = service_in(data_dir)
    publisher = SimpleNamespace(caught_up=asyncio.Event(), hears=True)
    service.publisher = cast(Publisher, publisher)
    service.sources += [cast(Source, Stand(s, [], source=s)) for s in ("nws.alerts", "spc.outlook")]
    # Nothing of this source's is due, so its first poll waits for nothing.
    await service.kept_callbacks("spc.outlook")
    waiting = asyncio.create_task(service.kept_callbacks("nws.alerts"))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    publisher.caught_up.set()
    await waiting
    # Nor is a broker that never answers waited for long.
    publisher.caught_up.clear()
    monkeypatch.setattr(service_module, "KEPT_SECONDS", 0.01)
    await service.kept_callbacks("nws.alerts")
    service.publisher = None
    await service.kept_callbacks("nws.alerts")


@pytest.mark.anyio
async def test_a_callback_for_a_source_nothing_polls_is_waited_for_too(data_dir: Path) -> None:
    # The first good poll of any source times those records as well, so whichever is
    # first has to have waited: here the alerts' last trigger is gone and its callback due.
    records_file(data_dir)
    service = service_in(data_dir)
    service.sources += [cast(Source, Stand("outlook", [], source="spc.outlook"))]
    publisher = SimpleNamespace(caught_up=asyncio.Event(), hears=True)
    service.publisher = cast(Publisher, publisher)
    waiting = asyncio.create_task(service.kept_callbacks("spc.outlook"))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    publisher.caught_up.set()
    await waiting


def test_a_target_is_owed_what_is_queued_for_it_and_the_end_of_what_it_was_told(
    data_dir: Path,
) -> None:
    service = service_in(data_dir)
    assert service.owed == set()
    alerts, outlook = Stand("alerts", []), Stand("outlook", [])
    alerts.sent = memory({"alert": "told"})
    outlook.sender = cast(Sender, SimpleNamespace(pending=[delivery(target="queued")]))
    service.sources += [cast(Source, alerts), cast(Source, outlook)]
    assert service.owed == {"told", "queued"}
