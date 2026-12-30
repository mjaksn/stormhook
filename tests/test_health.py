"""/health with a service: which sources are stale."""

from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from fastapi.testclient import TestClient

from stormhook import config
from stormhook.app import create_app
from stormhook.mqtt import Publisher
from stormhook.notifications import Notifier
from stormhook.service import Service


@dataclass
class Stub:
    """A source that does nothing but say whether it is stale."""

    source: str
    stale: bool
    sender: object = field(default=None)


class Sender:
    failed = 0


def service_with(tmp_path: Path, *sources: Stub) -> Service:
    service = Service(config.load(tmp_path), tmp_path, callback_key=b"k" * 32)
    for stub in sources:
        stub.sender = Sender()
        service.sources.append(stub)  # type: ignore[arg-type]
    return service


def test_health_names_the_stale_sources(tmp_path: Path) -> None:
    service = service_with(
        tmp_path,
        Stub("spc.outlook", stale=True),
        Stub("nws.alerts", stale=False),
        Stub("nws.forecast", stale=True),
    )
    body = TestClient(create_app(service)).get("/health")
    assert body.status_code == 503
    assert body.json()["status"] == "stale"
    assert body.json()["stale_sources"] == ["nws.forecast", "spc.outlook"]


class Finished:
    """A polling task that has ended, which is all /health asks of it."""

    def done(self) -> bool:
        return True


def test_health_still_names_the_stale_sources_once_polling_has_stopped(tmp_path: Path) -> None:
    service = service_with(tmp_path, Stub("nws.alerts", stale=True), Stub("spc.md", stale=False))
    app = create_app(service)
    app.state.polling = Finished()
    body = TestClient(app).get("/health")
    assert body.status_code == 503
    assert body.json()["status"] == "polling stopped"
    assert body.json()["stale_sources"] == ["nws.alerts"]


def test_health_lists_none_while_every_source_is_current(tmp_path: Path) -> None:
    service = service_with(tmp_path, Stub("nws.alerts", stale=False), Stub("spc.md", stale=False))
    body = TestClient(create_app(service)).get("/health")
    assert body.status_code == 200
    assert body.json()["stale_sources"] == []


def test_health_says_whether_the_sensors_reach_the_broker_without_failing_over_it(
    tmp_path: Path,
) -> None:
    service = service_with(tmp_path, Stub("nws.alerts", stale=False))
    client = TestClient(create_app(service))
    assert "mqtt_connected" not in client.get("/health").json()
    service.publisher = cast(Publisher, SimpleNamespace(connected=False))
    body = client.get("/health")
    # Webhooks still go out, so a broker that is down does not make stormhook unhealthy.
    assert (body.status_code, body.json()["mqtt_connected"]) == (200, False)
    service.publisher = cast(Publisher, SimpleNamespace(connected=True))
    assert client.get("/health").json()["mqtt_connected"] is True


def test_health_says_whether_home_assistant_takes_notifications_without_failing_over_it(
    tmp_path: Path,
) -> None:
    service = service_with(tmp_path, Stub("nws.alerts", stale=False))
    client = TestClient(create_app(service))
    assert "home_assistant_reached" not in client.get("/health").json()
    service.notifier = cast(Notifier, SimpleNamespace(working=False))
    body = client.get("/health")
    # The weather is still watched, so this does not make stormhook unhealthy.
    assert (body.status_code, body.json()["home_assistant_reached"]) == (200, False)
    # Before the first one nothing is known of Home Assistant, and it does not say so.
    service.notifier = cast(Notifier, SimpleNamespace(working=None))
    assert client.get("/health").json()["home_assistant_reached"] is None
    service.notifier = cast(Notifier, SimpleNamespace(working=True))
    assert client.get("/health").json()["home_assistant_reached"] is True


@pytest.mark.parametrize("working", [None, False, True])
def test_health_says_whether_home_assistant_takes_notifications_with_nothing_polled(
    working: bool | None,
) -> None:
    # A dismissal Home Assistant refuses would otherwise show nowhere but the log.
    notifier = cast(Notifier, SimpleNamespace(working=working))
    body = TestClient(create_app(None, notifier=notifier)).get("/health")
    assert (body.status_code, body.json()["home_assistant_reached"]) == (200, working)
    # Without a token there is no notifier, and nothing to say of Home Assistant.
    assert "home_assistant_reached" not in TestClient(create_app(None)).get("/health").json()


def test_health_says_whether_home_assistant_takes_dismissals_while_a_trigger_waits_for_setup() -> (
    None
):
    # A trigger is enabled before there is a location or a contact address. The notifier
    # runs all the same, so what it says must not go missing with the 503.
    notifier = cast(Notifier, SimpleNamespace(working=False))
    app = create_app(None, needs_polling=True, notifier=notifier)
    body = TestClient(app).get("/health")
    assert body.status_code == 503
    assert body.json()["status"] == "not polling"
    assert body.json()["home_assistant_reached"] is False
    # Without a token there is no notifier, and nothing to say of Home Assistant.
    without = TestClient(create_app(None, needs_polling=True)).get("/health")
    assert without.status_code == 503 and "home_assistant_reached" not in without.json()
