"""The triggers as Home Assistant sensors: what is published, and nothing about how.

Each trigger is one binary sensor, on while the trigger has an item it started and has
not ended, whichever transitions it reports. One more sensor is on while any source is
stale. Home Assistant finds them by MQTT discovery; :mod:`stormhook.mqtt` publishes them.

A quiet sensor must mean quiet weather, so one whose source has not been read since the
start, is stale or is not polled is unavailable rather than off. Its state, availability
and details go in one message, so a dashboard never shows one without the others.

What is published here can be read by every client of the broker. It has the items as a
target gets them, and never the location, a target's URL or a callback's token.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from stormhook import __version__
from stormhook.config import MqttBroker, Trigger
from stormhook.delivery import in_unit
from stormhook.service import Service, Source

ONLINE, OFFLINE = "online", "offline"
# How long Home Assistant shows a state that is not said again. A broker that lost its
# power gives back what it kept, an old "online" included, with no one to say otherwise.
EXPIRE_SECONDS = 180
# Who Home Assistant is told a sensor is from, which is also how a kept discovery
# message is known as stormhook's own.
_ORIGIN = "stormhook"
_URL = "https://github.com/mjaksn/stormhook"
# Left out of a sensor's details: a few long alerts would take them past the 16 KB
# Home Assistant's recorder keeps for one state. A target still gets both.
_LONG = frozenset({"description", "instruction"})


def _json(value: Mapping[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class Sensors:
    """The messages that describe one service's triggers to Home Assistant."""

    def __init__(self, service: Service, broker: MqttBroker) -> None:
        """Name the topics after ``broker``'s, and read the triggers from ``service``."""
        self._service = service
        self._triggers = service.settings.config.triggers
        self._name = broker.topic
        self._discovery = f"{broker.discovery_prefix}/binary_sensor/{broker.topic}"
        # Says whether stormhook is there at all. The broker sets it to offline itself
        # when the connection is lost.
        self.status = f"{broker.topic}/status"
        self._health = f"{broker.topic}/health"
        # Where an automation can call back: no sensor's, but on the same connection.
        self.callbacks = broker.callbacks
        # What to listen to: the callbacks, and all that is published, to know that it
        # gets there, and with it this copy's sensors, whichever triggers it had when it
        # made them.
        # Another device's messages can come with them: leftover tells those apart.
        self.patterns = (
            self.status,
            self._health,
            f"{self._discovery}/+/config",
            f"{broker.topic}/trigger/+",
            f"{self.callbacks}/+",
        )
        self._own = {*self.configs(), *(self._topic(t) for t in self._triggers)}

    def _topic(self, trigger: Trigger) -> str:
        return f"{self._name}/trigger/{trigger.id}"

    def leftover(self, topic: str, payload: bytes) -> bool:
        """Whether ``payload`` on ``topic`` is this copy's, for a trigger it no longer has.

        The topic alone does not say so. A device of another program can have the name
        this copy has, and so keep messages under the same topics. Clearing those would
        take its sensors out of Home Assistant, so what stormhook did not write is left.
        """
        if topic in self._own:
            return False
        try:
            said = json.loads(payload)
        except ValueError, RecursionError:
            return False
        if not isinstance(said, dict):
            return False
        parent, _, last = topic.rpartition("/")
        if parent == f"{self._name}/trigger":
            details = said.get("attributes")
            return isinstance(details, dict) and details.get("trigger") == last
        node, _, key = parent.rpartition("/")
        if last != "config" or node != self._discovery:
            return False
        origin = said.get("origin")
        return (
            isinstance(origin, dict)
            and origin.get("name") == _ORIGIN
            and said.get("unique_id") == f"{self._name}_{key}"
        )

    def configs(self) -> dict[str, str]:
        """Return each sensor's discovery message, by topic."""
        found = {
            f"{self._discovery}/trigger_{t.id}/config": self._config(
                t.name, f"trigger_{t.id}", t.id, self._topic(t)
            )
            for t in self._triggers
        }
        found[f"{self._discovery}/source_problem/config"] = self._config(
            "Source problem",
            "source_problem",
            "source_problem",
            self._health,
            device_class="problem",
            entity_category="diagnostic",
        )
        return found

    def _config(self, name: str, key: str, entity: str, topic: str, **extra: str) -> str:
        return _json(
            {
                "name": name,
                "unique_id": f"{self._name}_{key}",
                "default_entity_id": f"binary_sensor.{self._name}_{entity}".replace("-", "_"),
                **extra,
                "state_topic": topic,
                "value_template": "{{ value_json.state }}",
                "json_attributes_topic": topic,
                "json_attributes_template": "{{ value_json.attributes | to_json }}",
                "expire_after": EXPIRE_SECONDS,
                "availability_mode": "all",
                "availability": [
                    {"topic": self.status},
                    {
                        "topic": topic,
                        "value_template": (
                            f"{{{{ '{ONLINE}' if value_json.available else '{OFFLINE}' }}}}"
                        ),
                    },
                ],
                "device": {
                    "identifiers": [self._name],
                    "name": self._name,
                    "sw_version": __version__,
                },
                "origin": {"name": _ORIGIN, "sw_version": __version__, "support_url": _URL},
            }
        )

    def states(self) -> dict[str, str]:
        """Return each sensor's state as it is now, by topic."""
        sources = {s.source: s for s in self._service.sources}
        found = {self._topic(t): self._state(t, sources.get(t.source)) for t in self._triggers}
        service = self._service
        details: dict[str, Any] = {
            "stale_sources": service.stale_sources,
            "failed_deliveries": service.failed_deliveries,
            "missed_callbacks": service.callbacks.missed,
        }
        if service.mailer is not None:
            details["failed_emails"] = service.mailer.failed
        found[self._health] = _json(
            {"available": True, "state": "ON" if service.stale else "OFF", "attributes": details}
        )
        return found

    def _state(self, trigger: Trigger, source: Source | None) -> str:
        items: list[dict[str, Any]] = []
        available = trigger.enabled and source is not None and source.current(trigger)
        if available and source is not None:
            memo = source.sent.get(trigger.id)
            for key, opened in memo.items.items() if memo is not None else ():
                item = source.items.get(key)
                if item is not None:
                    payload = in_unit(item, opened.unit).payload()
                    items.append({k: v for k, v in payload.items() if k not in _LONG})
        return _json(
            {
                "available": available,
                "state": ("ON" if items else "OFF") if available else None,
                "attributes": {
                    "trigger": trigger.id,
                    "source": trigger.source,
                    "count": len(items),
                    "items": items,
                },
            }
        )
