"""The Home Assistant blueprints in blueprints/ read the payload stormhook sends.

They are only read as text here: Home Assistant itself is not a dependency. What can
drift unnoticed is the wording they make from the payload's fields, so that is rendered
from the payloads a test of each example trigger sends.
"""

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from jinja2 import Environment, StrictUndefined

from stormhook import config
from stormhook.callbacks import Callbacks
from stormhook.samples import sample_payload

ROOT = Path(__file__).resolve().parent.parent
BLUEPRINTS = sorted((ROOT / "blueprints").glob("*.yaml"))
NOW = datetime(2026, 12, 27, 18, tzinfo=UTC)


def _template(blueprint: Path, name: str) -> str:
    """Return the folded template ``name`` from the blueprint's variables."""
    found = re.search(
        rf"^  {name}: >-\n((?:    .*\n)+)", blueprint.read_text(encoding="utf-8"), re.MULTILINE
    )
    assert found, f"{blueprint.name} has no {name}"
    return " ".join(found[1].split())


def _say(name: str, trigger_id: str, **changes: Any) -> str:
    """Render ``name`` as Home Assistant would, for a made-up payload of the trigger."""
    settings = config.load(ROOT / "examples")
    trigger = next(t for t in settings.config.triggers if t.id == trigger_id)
    payload: dict[str, Any] = sample_payload(trigger, settings, NOW)
    item = payload["item"] | changes.pop("item", {})
    environment = Environment(undefined=StrictUndefined)
    # Home Assistant's own test and filters; UTC stands in for its time zone.
    environment.tests["match"] = lambda value, pattern: bool(re.match(pattern, value))
    environment.filters["as_datetime"] = datetime.fromisoformat
    environment.filters["as_local"] = lambda moment: moment
    known = {
        "trigger": {"json": payload},
        "item": item,
        "transition": "started",
        "is_test": False,
    } | changes
    rendered = environment.from_string(_template(BLUEPRINTS[0], name)).render(known)
    return " ".join(rendered.split())


def test_both_blueprints_word_the_weather_and_call_back_alike() -> None:
    assert [b.name for b in BLUEPRINTS] == ["stormhook_actions.yaml", "stormhook_phone.yaml"]
    actions, phone = BLUEPRINTS
    for name in ("title", "message", "callback_topic"):
        assert _template(actions, name) == _template(phone, name)
    # The one field that says where a callback may go, explained in both.
    fields = {
        b.read_text(encoding="utf-8").partition("        stormhook_url:\n")[2].partition("\n\n#")[0]
        for b in BLUEPRINTS
    }
    assert len(fields) == 1 and "Address receivers call back to" in fields.pop()
    endings = {b.read_text(encoding="utf-8").partition("  # Last, so that")[2] for b in BLUEPRINTS}
    assert len(endings) == 1 and "mqtt.publish" in endings.pop().partition("\n")[2]


@pytest.mark.parametrize(
    ("trigger_id", "title", "message"),
    [
        ("tornado-warning", "Tornado Warning", "Test Tornado Warning from stormhook"),
        (
            "severe-tomorrow",
            "Severe weather: Enhanced Risk",
            "Enhanced risk or higher tomorrow, for Monday, December 28",
        ),
        (
            "tornado-tomorrow",
            "Tornado risk: 10%",
            "Ten percent tornado risk tomorrow, for Monday, December 28",
        ),
        ("md-here", "Mesoscale discussion 0", "A test from stormhook, until 8:00 PM"),
        ("freeze-24h", "Low of 31°F", "Freeze in the next 24 hours, for Monday, December 28"),
    ],
)
def test_the_wording_fits_each_kind_of_weather(trigger_id: str, title: str, message: str) -> None:
    assert _say("title", trigger_id) == title
    assert _say("message", trigger_id) == message


@pytest.mark.parametrize(
    ("transition", "item", "title"),
    [
        ("updated", {}, "Updated: Low of 31°F"),
        ("ended", {"end_reason": "expired"}, "Over: Low of 31°F"),
        ("ended", {"end_reason": "gone"}, "Over: Low of 31°F"),
        # The item is then the later forecast, 38 in place of the 31 that set it off, so
        # its value is what is expected now.
        (
            "ended",
            {"end_reason": "forecast_changed", "value": 38},
            "No longer expected: Freeze in the next 24 hours",
        ),
        # The weather may still be there; only the trigger stopped following it.
        (
            "ended",
            {"end_reason": "trigger_changed"},
            "No longer followed: Freeze in the next 24 hours",
        ),
    ],
)
def test_the_title_says_what_changed(transition: str, item: dict[str, Any], title: str) -> None:
    assert _say("title", "freeze-24h", transition=transition, item=item) == title


def test_an_outlook_lowered_to_no_risk_at_all_has_a_title() -> None:
    item = {"end_reason": "forecast_changed", "category": None}
    title = _say("title", "severe-tomorrow", transition="ended", item=item)
    assert title == "No longer expected: Enhanced risk or higher tomorrow"


def test_the_title_says_when_it_is_a_test() -> None:
    assert _say("title", "tornado-warning", is_test=True) == "Test: Tornado Warning"


def _topic(callback: dict[str, Any] | None) -> str:
    environment = Environment(undefined=StrictUndefined)
    environment.tests["match"] = lambda value, pattern: bool(re.match(pattern, value))
    template = environment.from_string(_template(BLUEPRINTS[0], "callback_topic"))
    return template.render({"trigger": {"json": {"delivery": {"callback": callback}}}}).strip()


@pytest.mark.parametrize("prefix", ["stormhook", "storm_hook-2"])
def test_a_callback_goes_to_the_topic_stormhook_gave(tmp_path: Path, prefix: str) -> None:
    broker = config.MqttBroker(host="192.0.2.30", topic=prefix)
    callbacks = Callbacks(
        tmp_path, b"k" * 32, base_url=None, mqtt_topic=broker.callbacks, timeout=30
    )
    said = callbacks.payload("dlv_invented0000000000000", NOW)
    assert said is not None and said["mqtt_topic"]
    assert _topic(said) == said["mqtt_topic"]


@pytest.mark.parametrize(
    "callback",
    [
        None,
        # From a stormhook older than this, and from one with no broker.
        {"url": "http://192.0.2.10:5002/callbacks/cb_made-up"},
        {"url": "http://192.0.2.10:5002/callbacks/cb_made-up", "mqtt_topic": None},
        # Whoever knows the webhook could otherwise have Home Assistant publish anywhere.
        {"mqtt_topic": "homeassistant/status"},
        {"mqtt_topic": "zigbee2mqtt/lock/set"},
        {"mqtt_topic": "a/stormhook/callback/cb_" + "x" * 43},
        {"mqtt_topic": "stormhook/callback/cb_" + "x" * 43 + "/set"},
    ],
)
def test_nothing_is_published_anywhere_else(callback: dict[str, Any] | None) -> None:
    assert _topic(callback) == ""


@pytest.mark.parametrize("blueprint", BLUEPRINTS, ids=lambda b: b.stem)
def test_the_setup_guide_offers_the_blueprint(blueprint: Path) -> None:
    url = f"https://github.com/mjaksn/stormhook/blob/main/blueprints/{blueprint.name}"
    assert f"source_url: {url}\n" in blueprint.read_text(encoding="utf-8")
    assert url in (ROOT / "docs" / "setup.md").read_text(encoding="utf-8")
