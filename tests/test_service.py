"""The service: what the sources share, and running them together."""

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import httpx2
import pytest
from test_delivery import CONFIG_TOML, SECRETS_TOML
from test_nws_alerts import NOW, collection

from stormhook import config
from stormhook.callbacks import CALLBACKS_FILE
from stormhook.delivery import Sender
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
        self.sender = cast(Sender, SimpleNamespace(failed=failed))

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


def test_the_first_start_also_times_the_sources_no_poller_reads(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = {
        "delivery": "dlv_invented1111111111111",
        "trigger": "freeze",
        "trigger_name": "Freeze",
        "transition": "started",
        "item": "min_temperature/2026-12-06",
        "target": "ha-tornado",
        "state": "waiting",
        "expires_at": "2026-12-05T23:00:30Z",
        "source": "nws.forecast",
    }
    # One kept for the alerts' outbox too, which only the alerts' own call may time.
    alerts_record = record | {"delivery": "dlv_invented0000000000000", "source": "nws.alerts"}
    (data_dir / CALLBACKS_FILE).write_text(
        json.dumps({"records": [alerts_record, record]}), encoding="utf-8"
    )
    service = service_in(data_dir)
    service.sources.append(cast(Source, Stand("alerts", [], source="nws.alerts")))
    calls: list[tuple[str, list[str]]] = []

    def start(pending: Iterable[str], *, source: str = "") -> None:
        calls.append((source, list(pending)))

    monkeypatch.setattr(service.callbacks, "start", start)
    service.start_callbacks("nws.alerts", ["dlv_invented0000000000000"])
    service.start_callbacks("nws.alerts", [])
    assert calls == [
        ("nws.alerts", ["dlv_invented0000000000000"]),
        ("nws.forecast", []),
        ("nws.alerts", []),
    ]
