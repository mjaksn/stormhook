"""What each trigger looks like as a Home Assistant sensor: names, states and details."""

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from stormhook import __version__, config
from stormhook.config import Trigger
from stormhook.delivery import Item, Opened, Sent, Started
from stormhook.mail import Mailer
from stormhook.samples import item_for
from stormhook.sensors import Sensors
from stormhook.service import Service, Source
from stormhook.sources.nws_forecast import ForecastItem

NOW = datetime(2026, 12, 5, 23, 0, tzinfo=UTC)

# Invented, like every place and address here.
CONFIG = """
[mqtt]
host = "192.0.2.30"

[[targets]]
id = "ha"
name = "Home Assistant"

[[triggers]]
id = "tornado"
name = "Tornado warning"
target = "ha"
report = ["started"]
source = "nws.alerts"
events = ["Tornado Warning"]

[[triggers]]
id = "freeze-24h"
name = "Freeze coming"
target = "ha"
report = ["ended"]
source = "nws.forecast"
metric = "min_temperature"
below = 0
unit = "C"
within_hours = 24

[[triggers]]
id = "off-now"
name = "Switched off"
target = "ha"
enabled = false
report = ["started"]
source = "nws.alerts"
events = ["Flood Warning"]
"""
SECRETS = """
[location]
latitude = 35.2226
longitude = -97.4395

[contact]
email = "someone@example.com"

[targets.ha]
url = "http://192.0.2.20:8123/api/webhook/made-up-webhook-id"
"""


class Stand:
    """A stand-in source that holds what it is given."""

    def __init__(self, source: str) -> None:
        """Start read and current, with nothing in force."""
        self.source = source
        self.items: Mapping[str, Item] = {}
        self.sent: Sent = {}
        self.stale = False
        self.read = True
        self.sender = SimpleNamespace(failed=0)

    def current(self, trigger: Trigger) -> bool:
        return self.read and not self.stale


class Parts:
    """A service with stand-in sources, and its sensors."""

    def __init__(self, directory: Path, text: str = CONFIG) -> None:
        """Load the settings and stand in for both sources."""
        (directory / config.CONFIG_FILE).write_text(text, encoding="utf-8")
        (directory / config.SECRETS_FILE).write_text(SECRETS, encoding="utf-8")
        self.settings = config.load(directory)
        self.service = Service(self.settings, directory, callback_key=b"k" * 32)
        self.alerts, self.forecast = Stand("nws.alerts"), Stand("nws.forecast")
        self.service.sources += [cast(Source, self.alerts), cast(Source, self.forecast)]
        broker = self.settings.config.mqtt
        assert broker is not None
        self.sensors = Sensors(self.service, broker)

    def trigger(self, trigger_id: str) -> Trigger:
        return next(t for t in self.settings.config.triggers if t.id == trigger_id)

    def start(self, stand: Stand, trigger_id: str, **opened: Any) -> Item:
        """Have ``trigger_id`` start a made-up item it would match."""
        trigger = self.trigger(trigger_id)
        item = item_for(trigger, self.settings, NOW)
        if isinstance(item, ForecastItem):
            # As a poller holds it: the unit is the trigger's, put in only on the way out.
            item = item.model_copy(update={"unit": None})
        stand.items = {**stand.items, item.id: item}
        stand.sent = {
            trigger_id: Started(
                name=trigger.name,
                report=trigger.report,
                items={item.id: Opened(target="ha", expects_end=False, **opened)},
            )
        }
        return item

    def state(self, topic: str) -> dict[str, Any]:
        return cast(dict[str, Any], json.loads(self.sensors.states()[topic]))


GONE = "stormhook/trigger/gone"
GONE_CONFIG = "homeassistant/binary_sensor/stormhook/trigger_gone/config"
GONE_TRIGGER = """
[[triggers]]
id = "gone"
name = "Since removed"
target = "ha"
report = ["started"]
source = "nws.alerts"
events = ["Flood Warning"]
"""


def left_behind(directory: Path) -> dict[str, str]:
    """Return what a copy that still had a trigger "gone" keeps in the broker for it.

    Made by the sensors of such a copy, set up in ``directory``, which must be new.
    """
    directory.mkdir()
    before = Parts(directory, CONFIG + GONE_TRIGGER).sensors
    said = before.configs() | before.states()
    return {topic: said[topic] for topic in (GONE_CONFIG, GONE)}


@pytest.fixture
def parts(tmp_path: Path) -> Parts:
    return Parts(tmp_path)


def test_each_trigger_and_the_sources_together_are_a_sensor(parts: Parts) -> None:
    configs = {k: json.loads(v) for k, v in parts.sensors.configs().items()}
    assert set(configs) == {
        "homeassistant/binary_sensor/stormhook/trigger_tornado/config",
        "homeassistant/binary_sensor/stormhook/trigger_freeze-24h/config",
        "homeassistant/binary_sensor/stormhook/trigger_off-now/config",
        "homeassistant/binary_sensor/stormhook/source_problem/config",
    }
    tornado = configs["homeassistant/binary_sensor/stormhook/trigger_tornado/config"]
    assert tornado == {
        "name": "Tornado warning",
        "unique_id": "stormhook_trigger_tornado",
        "default_entity_id": "binary_sensor.stormhook_tornado",
        "state_topic": "stormhook/trigger/tornado",
        "value_template": "{{ value_json.state }}",
        "json_attributes_topic": "stormhook/trigger/tornado",
        "json_attributes_template": "{{ value_json.attributes | to_json }}",
        "expire_after": 180,
        "availability_mode": "all",
        "availability": [
            {"topic": "stormhook/status"},
            {
                "topic": "stormhook/trigger/tornado",
                "value_template": "{{ 'online' if value_json.available else 'offline' }}",
            },
        ],
        "device": {"identifiers": ["stormhook"], "name": "stormhook", "sw_version": __version__},
        "origin": {
            "name": "stormhook",
            "sw_version": __version__,
            "support_url": "https://github.com/mjaksn/stormhook",
        },
    }
    problem = configs["homeassistant/binary_sensor/stormhook/source_problem/config"]
    assert (problem["device_class"], problem["entity_category"]) == ("problem", "diagnostic")
    freeze = configs["homeassistant/binary_sensor/stormhook/trigger_freeze-24h/config"]
    assert freeze["default_entity_id"] == "binary_sensor.stormhook_freeze_24h"


def test_every_sensor_that_has_a_config_has_a_state(parts: Parts) -> None:
    topics = {json.loads(c)["state_topic"] for c in parts.sensors.configs().values()}
    assert topics == set(parts.sensors.states())


def test_a_second_copy_shares_no_topic_or_id_with_the_first(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first = Parts(tmp_path / "a").sensors
    second = Parts(
        tmp_path / "b",
        CONFIG.replace('host = "192.0.2.30"', 'host = "192.0.2.30"\ntopic = "trial"'),
    ).sensors
    assert not set(first.configs()) & set(second.configs())
    assert not set(first.states()) & set(second.states())
    assert first.status != second.status
    ids = [{json.loads(c)["unique_id"] for c in s.configs().values()} for s in (first, second)]
    assert not ids[0] & ids[1]
    assert json.loads(next(iter(second.configs().values())))["device"]["name"] == "trial"


def test_a_quiet_trigger_is_off_with_nothing_listed(parts: Parts) -> None:
    assert parts.state("stormhook/trigger/tornado") == {
        "available": True,
        "state": "OFF",
        "attributes": {"trigger": "tornado", "source": "nws.alerts", "count": 0, "items": []},
    }


def test_a_started_trigger_is_on_with_what_it_started(parts: Parts) -> None:
    item = parts.start(parts.alerts, "tornado")
    state = parts.state("stormhook/trigger/tornado")
    assert (state["available"], state["state"]) == (True, "ON")
    assert state["attributes"]["count"] == 1
    (shown,) = state["attributes"]["items"]
    # The same names and values a webhook gets, without the long texts, which would
    # push the attributes past what Home Assistant's recorder keeps.
    sent = item.payload()
    assert {"description", "instruction"} <= set(sent)
    assert shown == {k: v for k, v in sent.items() if k not in ("description", "instruction")}


def test_an_item_in_force_that_the_trigger_did_not_start_leaves_it_off(parts: Parts) -> None:
    parts.start(parts.alerts, "tornado")
    parts.alerts.sent = {}
    assert parts.state("stormhook/trigger/tornado")["state"] == "OFF"


def test_a_trigger_that_reports_only_ends_is_still_on_in_between(parts: Parts) -> None:
    parts.start(parts.forecast, "freeze-24h", unit="C")
    state = parts.state("stormhook/trigger/freeze-24h")
    assert state["state"] == "ON"
    # In the unit the trigger reports in, as its deliveries are.
    (shown,) = state["attributes"]["items"]
    assert shown["unit"] == "C"
    assert shown["value"] < 0  # Below the trigger's 0 C, which in F would be above it.


@pytest.mark.parametrize("why", ["not read yet", "stale", "not polled"])
def test_a_trigger_whose_source_says_nothing_is_unavailable_not_off(parts: Parts, why: str) -> None:
    parts.start(parts.alerts, "tornado")
    if why == "not read yet":
        parts.alerts.read = False
    elif why == "stale":
        parts.alerts.stale = True
    else:
        parts.service.sources.remove(cast(Source, parts.alerts))
    state = parts.state("stormhook/trigger/tornado")
    assert (state["available"], state["state"]) == (False, None)
    assert state["attributes"]["items"] == []
    assert parts.state("stormhook/trigger/freeze-24h")["available"]


def test_a_disabled_trigger_is_unavailable(parts: Parts) -> None:
    assert not parts.state("stormhook/trigger/off-now")["available"]


def test_the_source_problem_is_on_while_any_source_is_stale(parts: Parts) -> None:
    quiet = parts.state("stormhook/health")
    assert quiet["state"] == "OFF"
    assert quiet["attributes"] == {
        "stale_sources": [],
        "failed_deliveries": 0,
        "missed_callbacks": 0,
    }
    parts.forecast.stale = True
    parts.alerts.sender.failed = 2
    state = parts.state("stormhook/health")
    assert (state["available"], state["state"]) == (True, "ON")
    assert state["attributes"]["stale_sources"] == ["nws.forecast"]
    assert state["attributes"]["failed_deliveries"] == 2
    parts.service.mailer = cast(Mailer, SimpleNamespace(failed=3))
    assert parts.state("stormhook/health")["attributes"]["failed_emails"] == 3


def test_nothing_published_holds_the_location_or_a_target_url(parts: Parts) -> None:
    parts.start(parts.alerts, "tornado")
    parts.start(parts.forecast, "freeze-24h", unit="C")
    text = "".join([*parts.sensors.configs().values(), *parts.sensors.states().values()])
    for secret in ("35.22", "97.43", "made-up-webhook-id", "someone@example.com", "192.0.2."):
        assert secret not in text


def test_only_its_own_leftovers_are_known_as_such(parts: Parts, tmp_path: Path) -> None:
    sensors = parts.sensors
    assert sensors.patterns == (
        "stormhook/status",
        "stormhook/health",
        "homeassistant/binary_sensor/stormhook/+/config",
        "stormhook/trigger/+",
        # No sensor's: where a callback comes.
        "stormhook/callback/+",
    )
    left = left_behind(tmp_path / "before")
    assert set(left) == {GONE_CONFIG, GONE}
    for topic, payload in left.items():
        assert sensors.leftover(topic, payload.encode())
    for topic, payload in (sensors.configs() | sensors.states()).items():
        assert not sensors.leftover(topic, payload.encode())
    assert not sensors.leftover(sensors.status, b"offline")
    other = "homeassistant/binary_sensor/other/trigger_gone/config"
    assert not sensors.leftover(other, left[GONE_CONFIG].encode())


# Invented: what a device of another program, itself named "stormhook", could keep there.
DOOR = (
    '{"name":"Door","unique_id":"0123456789ab-door","state_topic":"stormhook/door/state",'
    '"availability_topic":"stormhook/status","device":{"identifiers":"0123456789ab"}}'
)


@pytest.mark.parametrize(
    "payload",
    [
        DOOR.encode(),
        # Each half of what marks a discovery message as stormhook's, without the other.
        b'{"unique_id":"stormhook_door","origin":{"name":"another"}}',
        b'{"unique_id":"0123456789ab-door","origin":{"name":"stormhook"}}',
        b'{"unique_id":"stormhook_door","origin":"stormhook"}',
        # A state that names another trigger than its topic does, or none.
        b'{"available":true,"state":"ON","attributes":{"trigger":"window"}}',
        b'{"available":true,"state":"ON","attributes":["door"]}',
        b"ON",
        b"[]",
        b'"door"',
        b"\xff\xfe",
        b"[" * 100_000,
    ],
)
def test_what_another_device_keeps_under_its_name_is_no_leftover(
    parts: Parts, payload: bytes
) -> None:
    # Cleared, it would take that device's sensors out of Home Assistant.
    sensors = parts.sensors
    assert not sensors.leftover("homeassistant/binary_sensor/stormhook/door/config", payload)
    assert not sensors.leftover("stormhook/trigger/door", payload)
