"""/health with a service: which sources are stale."""

from dataclasses import dataclass, field
from pathlib import Path

from fastapi.testclient import TestClient

from stormhook import config
from stormhook.app import create_app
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
