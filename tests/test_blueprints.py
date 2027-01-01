"""The Home Assistant blueprints in blueprints/ read the payload stormhook sends.

They are only read as text here: Home Assistant itself is not a dependency. What can
drift unnoticed is the wording they make from the payload's fields, so that is rendered
from the payloads a test of each example trigger sends.
"""

import ast
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest
from jinja2 import Environment, StrictUndefined

from stormhook import config
from stormhook.callbacks import TOKEN, Callbacks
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
        "custom_name": "",
    } | changes
    # Home Assistant works the variables out in order, so one can use those before it.
    for earlier in ("weather", name):
        rendered = environment.from_string(_template(BLUEPRINTS[0], earlier)).render(known)
        known[earlier] = " ".join(rendered.split())
    return str(known[name])


def test_each_variable_is_written_after_those_it_uses() -> None:
    # Home Assistant works the variables out in the order written, and one used before
    # it is written is undefined there. _say works them out in an order of its own, so
    # it would not show a file that has them the wrong way round.
    order = ["custom_name", "item", "transition", "is_test", "weather", "title", "message"]
    for blueprint in BLUEPRINTS:
        variables = blueprint.read_text(encoding="utf-8").partition("\nvariables:\n")[2]
        places = [variables.index(f"\n  {name}:") for name in order]
        assert places == sorted(places), blueprint.name
        for later, earlier in (
            ("title", "weather"),
            ("message", "weather"),
            ("title", "custom_name"),
        ):
            assert earlier in _template(blueprint, later), (blueprint.name, later)


def test_both_blueprints_word_the_weather_and_call_back_alike() -> None:
    assert [b.name for b in BLUEPRINTS] == ["stormhook_actions.yaml", "stormhook_phone.yaml"]
    actions, phone = BLUEPRINTS
    for name in ("weather", "title", "message", "callback_topic"):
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


NAME = "Storms likely, get ready!"


@pytest.mark.parametrize(
    ("trigger_id", "message"),
    [
        # The NWS's own headline and a discussion's subject say what the weather is already.
        ("tornado-warning", "Test Tornado Warning from stormhook"),
        ("md-here", "A test from stormhook, until 8:00 PM"),
        # Here the message was the trigger's name, and the title said what the weather is.
        ("severe-tomorrow", "Severe weather: Enhanced Risk, for Monday, December 28"),
        ("tornado-tomorrow", "Tornado risk: 10%, for Monday, December 28"),
        ("freeze-24h", "Low of 31°F, for Monday, December 28"),
    ],
)
def test_a_name_of_your_own_is_the_title_and_the_message_says_the_weather(
    trigger_id: str, message: str
) -> None:
    assert _say("title", trigger_id, custom_name=NAME) == NAME
    assert _say("message", trigger_id, custom_name=NAME) == message


@pytest.mark.parametrize(
    ("changes", "title"),
    [
        ({"transition": "updated"}, f"Updated: {NAME}"),
        ({"transition": "ended", "item": {"end_reason": "expired"}}, f"Over: {NAME}"),
        (
            {"transition": "ended", "item": {"end_reason": "forecast_changed", "value": 38}},
            f"No longer expected: {NAME}",
        ),
        (
            {"transition": "ended", "item": {"end_reason": "trigger_changed"}},
            f"No longer followed: {NAME}",
        ),
        ({"is_test": True}, f"Test: {NAME}"),
    ],
)
def test_a_name_of_your_own_still_says_what_changed(changes: dict[str, Any], title: str) -> None:
    assert _say("title", "freeze-24h", custom_name=NAME, **changes) == title


def test_a_later_value_is_not_given_as_the_weather_that_is_over() -> None:
    # The item is then the forecast that came after, 38 in place of the 31 that set it
    # off, so the message keeps to the trigger's name, as it does with no name typed.
    changes = {"transition": "ended", "item": {"end_reason": "forecast_changed", "value": 38}}
    said = _say("message", "freeze-24h", custom_name=NAME, **changes)
    assert said == "Freeze in the next 24 hours, for Monday, December 28"


def test_a_name_of_spaces_alone_is_no_name() -> None:
    assert _say("title", "tornado-tomorrow", custom_name="  ") == "Tornado risk: 10%"
    said = _say("message", "tornado-tomorrow", custom_name="  ")
    assert said == "Ten percent tornado risk tomorrow, for Monday, December 28"


def test_a_name_has_the_space_around_it_taken_off() -> None:
    assert _say("title", "tornado-warning", custom_name=f" {NAME} ") == NAME


def test_an_outlook_lowered_to_no_risk_at_all_can_have_a_name() -> None:
    item = {"end_reason": "forecast_changed", "category": None}
    title = _say("title", "severe-tomorrow", transition="ended", item=item, custom_name=NAME)
    assert title == f"No longer expected: {NAME}"


def test_both_blueprints_ask_for_the_name_in_the_same_words_and_need_none() -> None:
    fields = set()
    for blueprint in BLUEPRINTS:
        text = blueprint.read_text(encoding="utf-8")
        field = re.search(r"^    custom_name:\n((?:      .*\n|\n)+)", text, re.MULTILINE)
        assert field, blueprint.name
        fields.add(field[1])
        # An automation made before the field was there has nothing in it.
        assert '      default: ""\n      selector:\n        text:\n' in field[1]
        assert "  custom_name: !input custom_name\n" in text
    assert len(fields) == 1


@pytest.mark.parametrize(
    ("ring", "transition", "loud"),
    [
        (True, "started", True),
        (True, "updated", False),
        (True, "ended", False),
        (False, "started", False),
    ],
)
def test_one_switch_says_whether_a_start_rings(ring: bool, transition: str, loud: bool) -> None:
    environment = Environment(undefined=StrictUndefined)
    template = environment.from_string(_template(BLUEPRINTS[1], "loud"))
    said = template.render(ring_on_silent=ring, transition=transition).strip()
    assert ast.literal_eval(said) is loud


@pytest.mark.parametrize("blueprint", BLUEPRINTS, ids=lambda b: b.stem)
def test_no_field_asks_for_a_triggers_id(blueprint: Path) -> None:
    # A trigger already picks its target, and an ID copied by hand is easily wrong.
    text = blueprint.read_text(encoding="utf-8")
    assert "trigger_ids" not in text
    assert "conditions:" not in text.partition("\ntriggers:\n")[2].partition("\nactions:\n")[0]


def test_ringing_is_off_until_it_is_turned_on() -> None:
    # A key of its own: an automation from before has a list under the old one.
    field = BLUEPRINTS[1].read_text(encoding="utf-8").partition("    ring_on_silent:\n")[2]
    field = field.partition("    say_when_over:\n")[0]
    assert "      name: Ring even on silent\n" in field
    assert "      default: false\n      selector:\n        boolean:\n" in field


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


# Made-up phones, by device id, and the notify entity each has.
# Two of them have one name, and so one action, which reaches one of the two.
PHONES = {"d-ann": "Ann Phone", "d-ann-2": "Ann phone", "d-bo": "Bo Phone", "d-old": "Old Tablet"}
GROUPS = {
    "notify.family": ["notify.ann", "notify.bo", "notify.speaker"],
    # A device that is turned off has no entity to find.
    "notify.unused": [],
}


def _phone(template: str, others: Mapping[str, str] = MappingProxyType({}), **known: Any) -> Any:
    """Render one of the phone blueprint's templates against the made-up phones."""
    environment = Environment(undefined=StrictUndefined)
    # A phone's sensors are the app's too, and one that nobody picked is registered as well.
    devices = {"notify.ann": "d-ann", "sensor.bo_battery": "d-bo", "notify.bo": "d-bo"} | dict(
        others
    )
    environment.globals["integration_entities"] = lambda domain: list(devices)
    environment.globals["expand"] = lambda group: [{"entity_id": e} for e in GROUPS[group]]
    environment.globals["device_attr"] = lambda device, _: PHONES.get(device)
    environment.filters["device_id"] = devices.get
    environment.filters["slugify"] = lambda text: re.sub(r"[^a-z0-9]+", "_", text.lower())
    environment.filters["regex_replace"] = lambda text, find, put: re.sub(find, put, text)
    # What is left is read as Home Assistant reads it, without the space around it.
    return ast.literal_eval(environment.from_string(template).render(known).strip())


def _missed(
    sent: list[str], others: Mapping[str, str] = MappingProxyType({}), **chosen: Any
) -> bool:
    """Say whether the callback is held back once these phones were sent to.

    ``others`` are entities of phones that are registered too, each with its device.
    """
    source = BLUEPRINTS[1].read_text(encoding="utf-8")
    found = re.search(r"if a phone was missed\n +if: >-\n((?: {14}.*\n)+)", source)
    assert found
    known = {"picked": [], "grouped": [], "yaml_groups": []} | chosen
    # Each phone once, as the blueprint has them.
    phones = known["picked"] + [p for group in known["grouped"] for p in group]
    known["phones"] = list(dict.fromkeys(phones))
    held = _phone(" ".join(found[1].split()), others, sent=sent, **known)
    assert isinstance(held, bool)
    return held


def test_a_new_field_leaves_automations_made_before_it_alone() -> None:
    inputs = BLUEPRINTS[1].read_text(encoding="utf-8")
    for name in ("phones", "phone_groups", "notify_actions"):
        field = re.search(rf"^    {name}:\n((?:      .*\n)+)", inputs, re.MULTILINE)
        assert field, name
        assert "      default: []\n" in field[1]


def test_a_helper_groups_phones_are_found_and_nothing_else_in_it() -> None:
    grouped = _phone(
        _template(BLUEPRINTS[1], "grouped"), phone_groups=["notify.family", "notify.unused"]
    )
    assert grouped == [["d-ann", "d-bo"], []]


def test_a_group_from_configuration_yaml_can_be_typed_in_any_usual_way() -> None:
    typed = [" notify.my_devices ", "my_devices", "My Devices", "notify.others", " "]
    names = _phone(_template(BLUEPRINTS[1], "yaml_groups"), notify_actions=typed)
    assert names == ["my_devices", "others"]


@pytest.mark.parametrize(
    ("sent", "chosen", "missed"),
    [
        (["ann_phone", "bo_phone"], {"picked": ["d-ann", "d-bo"]}, False),
        (["ann_phone"], {"picked": ["d-ann", "d-bo"]}, True),
        ([], {}, True),
        # One phone of a group is enough, but there has to be one.
        (["bo_phone"], {"grouped": [["d-bo", "d-old"]]}, False),
        ([], {"grouped": [["d-bo", "d-old"]]}, True),
        (["bo_phone"], {"grouped": [["d-bo"], []]}, True),
        # A phone that was picked counts, though its group did without it.
        (["bo_phone"], {"picked": ["d-old"], "grouped": [["d-bo", "d-old"]]}, True),
        (["bo_phone"], {"picked": ["d-bo"], "grouped": [["d-bo", "d-old"]]}, False),
        # One action went to one of two phones with one name. Inside one group that is
        # one of the group. Across two groups, or a group and a picked phone, it is not
        # known which, so neither counts as reached.
        (["ann_phone"], {"grouped": [["d-ann", "d-ann-2"]]}, False),
        (["ann_phone"], {"grouped": [["d-ann"], ["d-ann-2"]]}, True),
        (["ann_phone"], {"picked": ["d-ann"], "grouped": [["d-ann-2"]]}, True),
        (["ann_phone"], {"picked": ["d-ann", "d-ann-2"]}, True),
        (["ann_phone", "bo_phone"], {"grouped": [["d-ann", "d-bo"], ["d-ann-2", "d-bo"]]}, False),
        # Groups from configuration.yaml are sent to beside this, and say so themselves.
        ([], {"yaml_groups": ["my_devices"]}, False),
        ([], {"picked": ["d-ann"], "yaml_groups": ["my_devices"]}, True),
    ],
)
def test_the_callback_waits_for_picked_phones_and_one_of_each_group(
    sent: list[str], chosen: dict[str, Any], missed: bool
) -> None:
    assert _missed(sent, **chosen) is missed


def test_a_callback_s_topic_is_checked_by_the_token_s_own_shape() -> None:
    # One shape, wherever it is written out: a change in one place alone would lose
    # every callback over MQTT without an error anywhere.
    shape = "/callback/" + TOKEN.pattern + "$"
    for blueprint in BLUEPRINTS:
        assert shape in _template(blueprint, "callback_topic"), blueprint.name
    for name in ("setup.md", "design/payload-and-config.md"):
        guide = (ROOT / "docs" / name).read_text(encoding="utf-8")
        assert shape in guide, name
        # Never straight from the request: its caller could name any topic on the broker.
        assert 'topic: "{{ trigger.json' not in guide, name


@pytest.mark.parametrize("chosen", [{"picked": ["d-ann"]}, {"grouped": [["d-ann"]]}])
def test_a_phone_nobody_picked_can_have_the_name_of_one_that_was(chosen: dict[str, Any]) -> None:
    # The one action both have may have gone to that one, such as a phone since replaced.
    assert not _missed(["ann_phone"], **chosen)
    assert _missed(["ann_phone"], {"notify.ann_2": "d-ann-2"}, **chosen)


def test_neither_a_phone_nor_a_group_that_is_gone_keeps_the_rest_from_being_done() -> None:
    # Home Assistant ends a sequence at an action it does not know, but not the one beside it.
    actions = BLUEPRINTS[1].read_text(encoding="utf-8").partition("\nactions:\n")[2]
    before, found, after = actions.partition("  - parallel:\n")
    # Not even the phones that go first: where none has a notify entity, all of them do.
    assert found
    assert all(line.startswith("  #") for line in before.splitlines())
    branches, _, last = after.partition("\n  # Last, so that")
    assert "Call stormhook back" in last
    groups, own, phones = re.split(r"^      - alias: .+\n", branches, flags=re.MULTILINE)[1:]
    assert 'for_each: "{{ yaml_groups }}"' in groups
    assert "!input also_started" in own
    # What was sent to is known only inside its own branch.
    order = ["sent: []", '"{{ reachable }}"', "reject('in', reachable)", "if a phone was missed"]
    assert sorted(order, key=phones.index) == order
