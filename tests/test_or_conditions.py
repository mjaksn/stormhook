"""A trigger with more than one condition: an item that meets any of them starts.

Each condition is of the trigger's own kind, written under ``[[triggers.or]]``. Every
file and forecast here is invented, in the shape of a live one; no test touches the
network.
"""

import json
import tomllib
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest
import test_nws_forecast as forecast
import test_spc_outlook as categorical
from test_delivery import TARGET_URL, Sleeps, Target, client_for, drain
from test_mail import Recorder
from test_spc_outlook import LATITUDE, LONGITUDE, NOW
from test_spc_probabilities import (
    Failing,
    Spc,
    at,
    chances,
    every_file,
    first,
    hatched,
    planned,
    poller_for,
    ticking_poller,
)

from stormhook import config
from stormhook.delivery import plan
from stormhook.service import Service
from stormhook.sources import nws_forecast, spc_outlook
from stormhook.sources.spc_outlook import OutlookItem, diff, parse_probability
from stormhook.spc_poller import SpcOutlookPoller
from stormhook.ui import forms

TARGETS = """
[[targets]]
id = "ha-prep"
name = "Home Assistant: prep reminders"

[[targets]]
id = "ha-freeze"
name = "Home Assistant: freeze"
"""

SECRETS_TOML = f"""
[location]
latitude = {LATITUDE}
longitude = {LONGITUDE}

[contact]
email = "someone@example.com"

[targets.ha-prep]
url = "{TARGET_URL}"

[targets.ha-freeze]
url = "{TARGET_URL}"
"""

# The trigger this was asked for: a 2 percent tornado risk tomorrow, or 10 percent hail.
SEVERE = """
[[triggers]]
id = "severe-tomorrow"
name = "Severe storms tomorrow"
target = "ha-prep"
report = ["started", "updated", "ended"]
source = "spc.outlook"
product = "tornado"
day = "tomorrow"
at_least_percent = 2

[[triggers.or]]
product = "hail"
day = "tomorrow"
at_least_percent = 10
"""

# One more condition, valid by itself, to add under SEVERE's own.
ANOTHER = '\n[[triggers.or]]\nproduct = "wind"\nday = "today"\nat_least_percent = 5\n'

# One hazard on two days, the nearer day asking for more.
TORNADO = """
[[triggers]]
id = "tornado"
name = "Tornado risk"
target = "ha-prep"
report = ["started", "updated", "ended"]
source = "spc.outlook"
product = "tornado"
day = "today"
at_least_percent = 10

[[triggers.or]]
product = "tornado"
day = "tomorrow"
at_least_percent = 2
"""


def on(triggers: str, hazard: str, day: str) -> str:
    """Return ``triggers`` with its condition on ``hazard`` moved from tomorrow to ``day``."""
    old = f'product = "{hazard}"\nday = "tomorrow"'
    assert old in triggers
    return triggers.replace(old, f'product = "{hazard}"\nday = "{day}"')


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def target() -> Target:
    return Target()


def settings_of(directory: Path, triggers: str) -> config.Settings:
    (directory / config.CONFIG_FILE).write_text(TARGETS + triggers, encoding="utf-8")
    (directory / config.SECRETS_FILE).write_text(SECRETS_TOML, encoding="utf-8")
    return config.load(directory)


def today(
    *percents: int, hazard: spc_outlook.Hazard = "tornado", issue: str = "202612051630"
) -> OutlookItem:
    """Return the Day 1 period, 12Z on the 5th to 12Z on the 6th, for one hazard."""
    expire = "202612061200"
    return parse_probability(
        chances(*percents, issue=issue, expire=expire),
        hatched(None, issue=issue, expire=expire),
        hazard,
        1,
        latitude=LATITUDE,
        longitude=LONGITUDE,
    )


def tomorrow(
    *percents: int, hazard: spc_outlook.Hazard = "tornado", issue: str = "202612051730"
) -> OutlookItem:
    """Return the Day 2 period, 12Z on the 6th to 12Z on the 7th, for one hazard."""
    return parse_probability(
        chances(*percents, issue=issue),
        hatched(None, issue=issue),
        hazard,
        2,
        latitude=LATITUDE,
        longitude=LONGITUDE,
    )


# The configuration


def test_the_conditions_are_the_triggers_own_and_then_each_under_or(tmp_path: Path) -> None:
    (trigger,) = settings_of(tmp_path, SEVERE).config.triggers
    assert isinstance(trigger, config.SpcProbabilityTrigger)
    assert [(c.product, c.day, c.at_least_percent) for c in trigger.conditions] == [
        ("tornado", "tomorrow", 2),
        ("hail", "tomorrow", 10),
    ]


def test_a_trigger_with_one_condition_is_saved_as_it_always_was(tmp_path: Path) -> None:
    settings = settings_of(tmp_path, SEVERE.partition("[[triggers.or]]")[0])
    config.save(tmp_path, settings)
    (saved,) = tomllib.loads((tmp_path / config.CONFIG_FILE).read_text(encoding="utf-8"))[
        "triggers"
    ]
    assert "or" not in saved
    assert config.load(tmp_path) == settings


def test_the_other_conditions_are_saved_and_read_back(tmp_path: Path) -> None:
    settings = settings_of(tmp_path, SEVERE)
    config.save(tmp_path, settings)
    (saved,) = tomllib.loads((tmp_path / config.CONFIG_FILE).read_text(encoding="utf-8"))[
        "triggers"
    ]
    assert saved["or"] == [
        {
            "product": "hail",
            "day": "tomorrow",
            "at_least_percent": 10,
            "require_conditional_intensity": False,
        }
    ]
    assert config.load(tmp_path) == settings


@pytest.mark.parametrize(
    ("triggers", "where"),
    [
        # SPC has no single-hazard probability for Day 3, under or as anywhere.
        (
            on(SEVERE, "hail", "day_after_tomorrow"),
            "or.0.day: Value error, SPC publishes no single-hazard probability for Day 3",
        ),
        (SEVERE.replace("at_least_percent = 10", "at_least_percent = 0"), "or.0.at_least_percent"),
        # A condition of another kind: the categorical outlook is a trigger of its own.
        (SEVERE.replace('product = "hail"', 'product = "categorical"'), "or.0.product"),
        (SEVERE + "at_least = 5\n", "or.0.at_least"),
        (SEVERE + ANOTHER * 5, "or: List should have at most 5 items"),
    ],
)
def test_a_condition_under_or_is_checked_as_the_triggers_own_is(
    tmp_path: Path, triggers: str, where: str
) -> None:
    with pytest.raises(config.ConfigError) as refused:
        settings_of(tmp_path, triggers)
    assert any(where in problem for problem in refused.value.problems), refused.value.problems


def test_a_trigger_takes_five_more_conditions_and_no_sixth(tmp_path: Path) -> None:
    (trigger,) = settings_of(tmp_path, SEVERE + ANOTHER * 4).config.triggers
    assert len(getattr(trigger, "or_", [])) == 5


@pytest.mark.parametrize(
    "trigger",
    [
        'source = "nws.alerts"\nevents = ["Tornado Warning"]\n\n[[triggers.or]]\nevents = ["x"]\n',
        'source = "spc.md"\n\n[[triggers.or]]\nmin_watch_probability_percent = 40\n',
    ],
)
def test_alerts_and_discussions_take_no_other_conditions(tmp_path: Path, trigger: str) -> None:
    # An alert trigger's events are any of several already, and of two watch
    # probabilities the lower one is the whole condition.
    head = '\n[[triggers]]\nid = "t"\nname = "T"\ntarget = "ha-prep"\nreport = ["started"]\n'
    with pytest.raises(config.ConfigError) as refused:
        settings_of(tmp_path, head + trigger)
    assert any("or" in problem for problem in refused.value.problems)


def test_a_forecast_condition_under_or_needs_one_threshold_too(tmp_path: Path) -> None:
    both = FREEZE_OR_HEAT.replace("above = 55", "above = 55\nbelow = 10")
    with pytest.raises(config.ConfigError, match="needs exactly one of below or above"):
        settings_of(tmp_path, both)


# SPC probabilities


def test_an_item_that_meets_either_condition_starts(tmp_path: Path) -> None:
    settings = settings_of(tmp_path, SEVERE)
    # Hail is short of its 10 percent, and nothing asks about wind.
    quiet = first(tomorrow(2), tomorrow(5, hazard="hail"), tomorrow(30, hazard="wind"))
    out, _ = planned(settings, quiet)
    assert out == [("started", "tornado/2026-12-06T12:00Z", None, 2)]
    # A tornado risk short of 2 percent, with hail at 15.
    out, _ = planned(settings, first(tomorrow(), tomorrow(15, hazard="hail")))
    assert out == [("started", "hail/2026-12-06T12:00Z", None, 15)]


def test_each_item_that_meets_a_condition_is_reported_on_its_own(tmp_path: Path) -> None:
    settings = settings_of(tmp_path, SEVERE)
    both = first(tomorrow(5), tomorrow(15, hazard="hail"))
    out, memory = planned(settings, both)
    # In no order that matters: each item's deliveries keep their own.
    assert sorted(out) == [
        ("started", "hail/2026-12-06T12:00Z", None, 15),
        ("started", "tornado/2026-12-06T12:00Z", None, 5),
    ]
    # Hail falls back under its level: it ends, and the tornado risk goes on.
    lower = tomorrow(5, hazard="hail", issue="202612051930")
    held = dict(both.tracked) | {lower.id: lower}
    out, memory = planned(settings, diff(both.tracked, held, now=NOW), memory)
    assert out == [("ended", lower.id, "forecast_changed", 5)]
    assert list(memory["severe-tomorrow"].items) == ["tornado/2026-12-06T12:00Z"]


def test_a_condition_is_met_only_by_its_own_day(tmp_path: Path) -> None:
    # Five percent is enough for tomorrow and not for today.
    out, memory = planned(settings_of(tmp_path, TORNADO), first(today(5), tomorrow(5)))
    assert out == [("started", "tornado/2026-12-06T12:00Z", None, 5)]
    assert memory["tornado"].items["tornado/2026-12-06T12:00Z"].day == "tomorrow"


def test_an_item_is_held_to_the_condition_it_started_under(tmp_path: Path) -> None:
    settings = settings_of(tmp_path, TORNADO)
    one = first(today(10))
    out, memory = planned(settings, one)
    assert out == [("started", "tornado/2026-12-05T12:00Z", None, 10)]
    # Down to 5 percent, which tomorrow's condition would take: this is today's.
    lower = today(5, issue="202612051930")
    two = diff(one.tracked, {lower.id: lower}, now=NOW)
    out, memory = planned(settings, two, memory)
    assert out == [("ended", lower.id, "forecast_changed", 5)]
    # And it does not start again at the next poll.
    out, memory = planned(settings, diff(two.tracked, {}, now=NOW, ended=two.ended), memory)
    assert out == [] and memory == {}


def test_tomorrows_risk_is_kept_past_midnight_under_the_condition_that_started_it(
    tmp_path: Path,
) -> None:
    settings = settings_of(tmp_path, TORNADO)
    started = first(tomorrow(5))
    _, memory = planned(settings, started)
    # Half past midnight at the point: the 6th is today, where 10 percent is asked.
    after_midnight = datetime(2026, 12, 6, 6, 30, tzinfo=UTC)
    held = diff(started.tracked, {}, now=after_midnight, ended=started.ended)
    out, memory = planned(settings, held, memory, now=after_midnight, today=date(2026, 12, 6))
    assert out == []
    assert list(memory["tornado"].items) == ["tornado/2026-12-06T12:00Z"]


def test_taking_a_condition_away_ends_what_it_started(tmp_path: Path) -> None:
    both = first(tomorrow(5), tomorrow(15, hazard="hail"))
    _, memory = planned(settings_of(tmp_path, SEVERE), both)
    alone = settings_of(tmp_path, SEVERE.partition("[[triggers.or]]")[0])
    out, memory = planned(alone, diff(both.tracked, {}, now=NOW, ended=both.ended), memory)
    assert out == [("ended", "hail/2026-12-06T12:00Z", "trigger_changed", 15)]
    assert list(memory["severe-tomorrow"].items) == ["tornado/2026-12-06T12:00Z"]


def test_a_condition_moved_to_another_day_ends_the_old_day_and_starts_the_new(
    tmp_path: Path,
) -> None:
    hail = first(today(15, hazard="hail"), tomorrow(15, hazard="hail"), tomorrow(5))
    out, memory = planned(settings_of(tmp_path, SEVERE), hail)
    assert sorted(o[1] for o in out) == ["hail/2026-12-06T12:00Z", "tornado/2026-12-06T12:00Z"]
    moved = settings_of(tmp_path, on(SEVERE, "hail", "today"))
    out, memory = planned(moved, diff(hail.tracked, {}, now=NOW, ended=hail.ended), memory)
    assert sorted(out) == [
        ("ended", "hail/2026-12-06T12:00Z", "trigger_changed", 15),
        ("started", "hail/2026-12-05T12:00Z", None, 15),
    ]
    # The tornado condition was not touched, so its item is neither ended nor started again.
    assert memory["severe-tomorrow"].items["hail/2026-12-05T12:00Z"].day == "today"
    assert memory["severe-tomorrow"].items["tornado/2026-12-06T12:00Z"].day == "tomorrow"


# The categorical outlook

ENHANCED = """
[[triggers]]
id = "severe"
name = "Severe weather"
target = "ha-prep"
report = ["started", "ended"]
source = "spc.outlook"
product = "categorical"
day = "tomorrow"
at_least = "ENH"

[[triggers.or]]
day = "today"
at_least = "SLGT"
"""


def test_a_categorical_trigger_can_ask_less_of_one_day_than_another(tmp_path: Path) -> None:
    settings = settings_of(tmp_path, ENHANCED)
    slight_today = categorical.read(
        categorical.cake("SLGT", issue="202612051630", expire="202612061200"), 1
    )
    slight_tomorrow = categorical.read(categorical.cake("SLGT"))
    result = categorical.tracked_of(slight_today, slight_tomorrow)
    out, _ = categorical.planned(settings, result.changes, result.tracked)
    assert out == [("started", slight_today.id, None, "SLGT")]


AFTER_MIDNIGHT = datetime(2026, 12, 6, 6, 30, tzinfo=UTC)
THE_6TH = date(2026, 12, 6)
PERIOD = "categorical/2026-12-06T12:00Z"


def enhanced_tomorrow(settings: config.Settings) -> tuple[spc_outlook.Diff, Any]:
    """Start the period of the 6th under tomorrow's condition, on the 5th."""
    started = categorical.tracked_of(categorical.read(categorical.cake("ENH")))
    out, memory = categorical.planned(settings, started.changes, started.tracked)
    assert out == [("started", PERIOD, None, "ENH")]
    assert memory["severe"].items[PERIOD].day == "tomorrow"
    return started, memory


def test_a_period_lowered_after_midnight_goes_on_under_the_condition_for_today(
    tmp_path: Path,
) -> None:
    # An end here would be a false all-clear: the next poll would start it again.
    quiet = settings_of(tmp_path, ENHANCED)
    settings = settings_of(tmp_path, ENHANCED.replace('"started", ', '"started", "updated", '))
    started, memory = enhanced_tomorrow(settings)
    slight = categorical.read(categorical.cake("SLGT", issue="202612060600"), 1)
    lowered = diff(started.tracked, {slight.id: slight}, now=AFTER_MIDNIGHT)
    out, memory = categorical.planned(
        settings, lowered.changes, lowered.tracked, memory, now=AFTER_MIDNIGHT, today=THE_6TH
    )
    assert out == [("updated", PERIOD, None, "SLGT")]
    assert memory["severe"].items[PERIOD].day == "today"
    # A trigger that reports no updates hears nothing, and above all no end.
    unheard, kept = categorical.planned(
        quiet,
        lowered.changes,
        lowered.tracked,
        enhanced_tomorrow(quiet)[1],
        now=AFTER_MIDNIGHT,
        today=THE_6TH,
    )
    assert unheard == [] and kept["severe"].items[PERIOD].day == "today"
    out, memory = categorical.planned(
        settings, [], lowered.tracked, memory, now=AFTER_MIDNIGHT, today=THE_6TH
    )
    assert out == [] and list(memory["severe"].items) == [PERIOD]
    # Below what today asks as well, it ends.
    marginal = categorical.read(categorical.cake("MRGL", issue="202612060900"), 1)
    lower = diff(lowered.tracked, {marginal.id: marginal}, now=AFTER_MIDNIGHT)
    out, memory = categorical.planned(
        settings, lower.changes, lower.tracked, memory, now=AFTER_MIDNIGHT, today=THE_6TH
    )
    assert out == [("ended", PERIOD, "forecast_changed", "MRGL")]
    assert memory == {}


def test_a_period_lowered_before_midnight_ends_though_today_asks_less(tmp_path: Path) -> None:
    # It is still tomorrow's period, and what today asks is asked of another one.
    settings = settings_of(tmp_path, ENHANCED)
    started, memory = enhanced_tomorrow(settings)
    slight = categorical.read(categorical.cake("SLGT", issue="202612052000"))
    lowered = diff(started.tracked, {slight.id: slight}, now=NOW)
    out, memory = categorical.planned(settings, lowered.changes, lowered.tracked, memory)
    assert out == [("ended", PERIOD, "forecast_changed", "SLGT")]
    out, memory = categorical.planned(settings, [], lowered.tracked, memory)
    assert out == [] and memory == {}


def test_asking_more_of_tomorrow_after_midnight_keeps_a_period_today_still_takes(
    tmp_path: Path,
) -> None:
    started, memory = enhanced_tomorrow(settings_of(tmp_path, ENHANCED))
    higher = settings_of(tmp_path, ENHANCED.replace('at_least = "ENH"', 'at_least = "MDT"'))
    out, memory = categorical.planned(
        higher, [], started.tracked, memory, now=AFTER_MIDNIGHT, today=THE_6TH
    )
    # Nothing to say: the trigger watched the period before the edit and does after it.
    assert out == []
    assert memory["severe"].items[PERIOD].day == "today"
    # On the 5th the same edit ends it, since today's condition is for another period.
    started, memory = enhanced_tomorrow(settings_of(tmp_path, ENHANCED))
    out, memory = categorical.planned(higher, [], started.tracked, memory)
    assert out == [("ended", PERIOD, "trigger_changed", "ENH")]


@pytest.mark.parametrize("lowered", [True, False])
def test_a_period_moved_to_another_target_and_another_day_starts_there_at_once(
    tmp_path: Path, lowered: bool
) -> None:
    # Pointed elsewhere after midnight. In the same poll the period stops meeting what
    # tomorrow asked: a later issue lowers it, or the same save asks more of tomorrow.
    reporting = ENHANCED.replace('"started", ', '"started", "updated", ')
    started, memory = enhanced_tomorrow(settings_of(tmp_path, reporting))
    moved = reporting.replace('target = "ha-prep"', 'target = "ha-freeze"')
    if lowered:
        slight = categorical.read(categorical.cake("SLGT", issue="202612060600"), 1)
        now = diff(started.tracked, {slight.id: slight}, now=AFTER_MIDNIGHT)
        changes, tracked = now.changes, now.tracked
    else:
        moved = moved.replace('at_least = "ENH"', 'at_least = "MDT"')
        changes, tracked = [], started.tracked
    triggers = settings_of(tmp_path, moved).config.triggers
    deliveries, there = plan(
        changes,
        tracked,
        memory,
        triggers,
        source=spc_outlook.SOURCE,
        now=AFTER_MIDNIGHT,
        today=THE_6TH,
    )
    # Both in the one poll, as for any trigger pointed elsewhere: no poll in between
    # in which the trigger holds nothing and its sensor says off.
    assert [(d.transition, d.target, d.end_reason, d.day) for d in deliveries] == [
        ("ended", "ha-prep", "trigger_changed", None),
        ("started", "ha-freeze", None, "today"),
    ]
    held = there["severe"].items[PERIOD]
    assert (held.target, held.day) == ("ha-freeze", "today")
    quiet, kept = plan(
        [], tracked, there, triggers, source=spc_outlook.SOURCE, now=AFTER_MIDNIGHT, today=THE_6TH
    )
    assert quiet == [] and kept == there


@pytest.mark.anyio
async def test_a_saved_start_for_a_day_the_trigger_lost_is_not_sent_again_with_its_end(
    tmp_path: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    settings_of(tmp_path, ENHANCED)
    before = categorical.poller_for(tmp_path, categorical.Spc(categorical.files()), target)
    await before.poll_once()
    await before.aclose()
    # As saved when a try was under way: the start may have reached the receiver.
    state = tmp_path / before.state_file
    saved = json.loads(state.read_text(encoding="utf-8"))
    (queued,) = saved["outbox"]
    assert (queued["transition"], queued["day"]) == ("started", "tomorrow")
    queued["in_flight"], queued["attempts"] = True, 1
    state.write_text(json.dumps(saved), encoding="utf-8")
    # While stormhook is stopped, the trigger loses its condition for tomorrow.
    settings_of(tmp_path, ENHANCED.partition("[[triggers.or]]")[0].replace("tomorrow", "today"))
    later = {
        1: categorical.cake("ENH", issue="202612060600"),
        2: categorical.cake("TSTM", issue="202612060600", expire="202612081200"),
        3: categorical.cake("TSTM", issue="202612060600", expire="202612091200"),
    }
    again = categorical.poller_for(
        tmp_path, categorical.Spc(later), target, now=lambda: AFTER_MIDNIGHT
    )
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    # The period ended for the trigger and started anew under today. The old start is
    # of the day the trigger left, so it is not sent a second time before that end.
    assert [(b["transition"], b["item"].get("end_reason")) for b in target.bodies] == [
        ("ended", "trigger_changed"),
        ("started", None),
    ]
    assert "no longer watches the categorical outlook for tomorrow" in caplog.text


@pytest.mark.anyio
async def test_a_trigger_that_reports_no_end_starts_a_period_it_took_up_again_only_once(
    tmp_path: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    # One condition, on tomorrow, and nothing but its start reported.
    alone = ENHANCED.partition("[[triggers.or]]")[0].replace('"started", "ended"', '"started"')
    settings_of(tmp_path, alone)
    before = categorical.poller_for(tmp_path, categorical.Spc(categorical.files()), target)
    await before.poll_once()
    # Saved, not yet sent, when stormhook stops.
    (queued,) = before.sender.pending
    assert (queued.transition, queued.day) == ("started", "tomorrow")
    await before.aclose()
    # It watches today instead, and by now the same period is today's.
    settings_of(tmp_path, alone.replace("tomorrow", "today"))
    later = {
        1: categorical.cake("ENH", issue="202612060600"),
        2: categorical.cake("TSTM", issue="202612060600", expire="202612081200"),
        3: categorical.cake("TSTM", issue="202612060600", expire="202612091200"),
    }
    again = categorical.poller_for(
        tmp_path, categorical.Spc(later), target, now=lambda: AFTER_MIDNIGHT
    )
    await again.poll_once()
    old, new = again.sender.pending
    assert (old.id, new.transition, new.day) == (queued.id, "started", "today")
    await drain(again.sender)
    await again.aclose()
    # With no end queued between them, only the later start says that they are two. Both
    # sent, under an id each, would run the automation twice for one period.
    assert [(b["transition"], b["delivery"]["id"]) for b in target.bodies] == [("started", new.id)]
    assert f"Dropped delivery {old.id}: trigger severe has started it again since" in caplog.text


@pytest.mark.anyio
async def test_a_start_still_queued_goes_when_its_period_is_kept_under_today(
    tmp_path: Path, target: Target
) -> None:
    settings_of(tmp_path, ENHANCED)
    before = categorical.poller_for(tmp_path, categorical.Spc(categorical.files()), target)
    await before.poll_once()
    # Saved, not yet sent, when stormhook stops.
    assert [(d.transition, d.item.id, d.day) for d in before.sender.pending] == [
        ("started", PERIOD, "tomorrow")
    ]
    await before.aclose()
    # After midnight the period is today's, and a new outlook has it at Slight.
    later = {
        1: categorical.cake("SLGT", issue="202612060600"),
        2: categorical.cake("TSTM", issue="202612060600", expire="202612081200"),
        3: categorical.cake("TSTM", issue="202612060600", expire="202612091200"),
    }
    again = categorical.poller_for(
        tmp_path, categorical.Spc(later), target, now=lambda: AFTER_MIDNIGHT
    )
    await again.poll_once()
    assert again.sent["severe"].items[PERIOD].day == "today"
    await drain(again.sender)
    await again.aclose()
    # The trigger watches it still, so the target must hear that it started.
    assert [(b["transition"], b["item"]["id"]) for b in target.bodies] == [("started", PERIOD)]


def after_midnight(top: str) -> categorical.Spc:
    """Return the files of the 6th, with the period that was tomorrow's now today's at ``top``."""
    return categorical.Spc(
        {
            1: categorical.cake(top, issue="202612060600"),
            2: categorical.cake("TSTM", issue="202612060600", expire="202612081200"),
            3: categorical.cake("TSTM", issue="202612060600", expire="202612091200"),
        }
    )


@pytest.mark.anyio
async def test_an_update_saved_for_a_day_the_trigger_left_is_not_sent(
    tmp_path: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    # Nothing but updates reported, so neither an end nor a start is queued behind this
    # one to tell that the trigger stopped watching tomorrow and took the period up anew.
    alone = ENHANCED.partition("[[triggers.or]]")[0]
    alone = alone.replace('"started", "ended"', '"updated"').replace("ENH", "SLGT")
    settings_of(tmp_path, alone)
    slight = categorical.cake("SLGT", issue="202612051630")
    for spc in (categorical.Spc(categorical.files(slight)), categorical.Spc(categorical.files())):
        before = categorical.poller_for(tmp_path, spc, target)
        await before.poll_once()
        queued = before.sender.pending
        await before.aclose()
    # Raised to Enhanced, and not yet sent when stormhook stops.
    assert [(d.transition, d.day) for d in queued] == [("updated", "tomorrow")]
    settings_of(tmp_path, alone.replace("tomorrow", "today"))
    # By now it is back at Slight, which the trigger does not report: it has only just
    # taken the period up. The old update would leave the receiver at Enhanced.
    again = categorical.poller_for(
        tmp_path, after_midnight("SLGT"), target, now=lambda: AFTER_MIDNIGHT
    )
    await again.poll_once()
    assert again.sent["severe"].items[PERIOD].day == "today"
    await drain(again.sender)
    await again.aclose()
    assert target.bodies == []
    assert "no longer watches the categorical outlook for tomorrow" in caplog.text


@pytest.mark.anyio
async def test_a_start_kept_under_today_still_goes_once_the_trigger_leaves_tomorrow(
    tmp_path: Path, target: Target
) -> None:
    settings_of(tmp_path, ENHANCED)
    before = categorical.poller_for(tmp_path, categorical.Spc(categorical.files()), target)
    await before.poll_once()
    await before.aclose()
    # Kept under today after midnight, with the start still to be sent at the next stop.
    kept = categorical.poller_for(
        tmp_path, after_midnight("SLGT"), target, now=lambda: AFTER_MIDNIGHT
    )
    await kept.poll_once()
    assert kept.sent["severe"].items[PERIOD].day == "today"
    assert [(d.transition, d.day) for d in kept.sender.pending] == [("started", "tomorrow")]
    await kept.aclose()
    # Then tomorrow's condition is taken away, and today's stays. The trigger has watched
    # the period all along, and nothing else will tell the target that it started.
    alone = ENHANCED.partition("[[triggers.or]]")[0]
    settings_of(tmp_path, alone.replace("tomorrow", "today").replace("ENH", "SLGT"))
    again = categorical.poller_for(
        tmp_path, after_midnight("SLGT"), target, now=lambda: AFTER_MIDNIGHT
    )
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    assert [(b["transition"], b["item"]["id"]) for b in target.bodies] == [("started", PERIOD)]


# The forecast

FREEZE_OR_HEAT = """
[[triggers]]
id = "extremes"
name = "Freeze or warmth"
target = "ha-freeze"
report = ["started", "ended"]
source = "nws.forecast"
metric = "min_temperature"
below = 32
within_hours = 24

[[triggers.or]]
metric = "max_temperature"
above = 55
within_hours = 48
"""


def test_a_forecast_trigger_can_watch_a_low_and_a_high(tmp_path: Path) -> None:
    settings = settings_of(tmp_path, FREEZE_OR_HEAT)
    tracked = nws_forecast.diff({}, forecast.items(), now=forecast.NOW)
    out, memory = forecast.planned(settings, tracked.changes, tracked.tracked, now=forecast.NOW)
    # The low of 29 on the 6th, and that day's high of 57; the 5th's high is 52.
    assert sorted(out) == [
        ("extremes", "started", "max_temperature/2026-12-06", None, 57),
        ("extremes", "started", "min_temperature/2026-12-06", None, 29),
    ]
    # Each window is its condition's own: the low of the 7th is 37, and a high within 48
    # hours is not a low within 24.
    assert set(memory["extremes"].items) == {
        "min_temperature/2026-12-06",
        "max_temperature/2026-12-06",
    }


@pytest.mark.anyio
async def test_a_unit_changed_before_a_lone_start_is_sent_gives_one_start(
    tmp_path: Path, target: Target
) -> None:
    # Reported in another unit, the low starts anew, and with no end to come between, the
    # start saved in the old unit would run the automation a second time.
    low = FREEZE_OR_HEAT.partition("[[triggers.or]]")[0]
    low = low.replace('"started", "ended"', '"started"')
    settings_of(tmp_path, low)
    before = forecast.poller_for(tmp_path, forecast.Api(forecast.ok(forecast.grid_body())), target)
    await before.poll_once()
    assert [d.transition for d in before.sender.pending] == ["started"]
    await before.aclose()
    settings_of(tmp_path, low.replace("below = 32", 'below = 0\nunit = "C"'))
    again = forecast.poller_for(tmp_path, forecast.Api(forecast.ok(forecast.grid_body())), target)
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    assert [(b["transition"], b["item"]["value"], b["item"]["unit"]) for b in target.bodies] == [
        ("started", -2, "C")
    ]


# A high within 4 hours, or a low within 48. From 23:00 UTC on the 5th the high of 57 on
# the 6th starts in 14 hours, the low of 29 on the 6th in 2 and the low of 37 on the 7th
# in 26.
NEAR_HEAT_OR_ANY_CHILL = """
[[triggers]]
id = "extremes"
name = "Warmth soon or a chill"
target = "ha-freeze"
report = ["started", "ended"]
source = "nws.forecast"
metric = "max_temperature"
above = 55
within_hours = 4

[[triggers.or]]
metric = "min_temperature"
below = 40
within_hours = 48
"""


def test_each_forecast_condition_has_a_window_of_its_own(tmp_path: Path) -> None:
    tracked = nws_forecast.diff({}, forecast.items(), now=forecast.NOW)

    def started(triggers: str) -> list[str]:
        settings = settings_of(tmp_path, triggers)
        out, _ = forecast.planned(settings, tracked.changes, tracked.tracked, now=forecast.NOW)
        return sorted(item for _, _, item, _, _ in out)

    # Both lows are within 48 hours, and the high is not within 4.
    assert started(NEAR_HEAT_OR_ANY_CHILL) == [
        "min_temperature/2026-12-06",
        "min_temperature/2026-12-07",
    ]
    # With the windows the other way round: the high is within 48, and one low within 4.
    swapped = NEAR_HEAT_OR_ANY_CHILL.replace("= 4\n", "= 480\n").replace("= 48\n", "= 4\n")
    assert started(swapped.replace("= 480\n", "= 48\n")) == [
        "max_temperature/2026-12-06",
        "min_temperature/2026-12-06",
    ]


@pytest.mark.anyio
async def test_a_forecast_with_no_high_fails_where_only_another_condition_reads_highs(
    tmp_path: Path, target: Target
) -> None:
    settings_of(tmp_path, FREEZE_OR_HEAT)
    poller = forecast.poller_for(
        tmp_path, forecast.Api(forecast.ok(forecast.grid_body(highs=[]))), target
    )
    with pytest.raises(nws_forecast.FetchError, match="max_temperature"):
        await poller.poll_once()
    await poller.aclose()


# What a sensor may show: whether a trigger's having nothing is known

# Higher than anything in the test files, so neither condition starts and the trigger is off.
QUIET = SEVERE.replace("at_least_percent = 2", "at_least_percent = 45").replace(
    "at_least_percent = 10", "at_least_percent = 60"
)
ALONE = QUIET.partition("[[triggers.or]]")[0]
HAIL_FILES = {"day1otlk_hail", "day1otlk_cighail", "day2otlk_hail", "day2otlk_cighail"}


def only(settings: config.Settings) -> config.Trigger:
    (trigger,) = settings.config.triggers
    return trigger


@pytest.mark.anyio
@pytest.mark.parametrize(("triggers", "known"), [(QUIET, False), (ALONE, True)])
async def test_a_hazard_under_or_not_read_since_the_start_leaves_the_trigger_unknown(
    tmp_path: Path, target: Target, triggers: str, known: bool
) -> None:
    # The hail risk may be what the trigger would have started for.
    trigger = only(settings_of(tmp_path, triggers))
    poller = poller_for(tmp_path, Failing(every_file(), set(HAIL_FILES)), target)
    await poller.poll_once()
    assert poller.sent == {}
    assert poller.current(trigger) is known
    await poller.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(("triggers", "known"), [(QUIET, False), (ALONE, True)])
async def test_a_trigger_is_as_fresh_as_the_hazard_under_or_read_longest_ago(
    tmp_path: Path, target: Target, triggers: str, known: bool
) -> None:
    trigger = only(settings_of(tmp_path, triggers))
    ticks = [0.0]
    spc = Failing(every_file(), set())
    poller = ticking_poller(tmp_path, spc, target, ticks, Recorder())
    await at(poller, ticks, 0)
    assert poller.current(trigger)
    # From here only the tornado files are read. The limit is 120 minutes.
    spc.failing.update(HAIL_FILES)
    await at(poller, ticks, 119)
    assert poller.current(trigger)
    await at(poller, ticks, 121)
    assert poller.sent == {}
    assert poller.current(trigger) is known
    await poller.aclose()


# Nothing reaches High, so nothing starts. After midnight on the 6th the files still
# hold the periods of the 5th, 6th and 7th, and none holds the 8th.
NO_FILE_YET = """
[[triggers]]
id = "severe"
name = "Severe weather"
target = "ha-prep"
report = ["started", "ended"]
source = "spc.outlook"
product = "categorical"
day = "today"
at_least = "HIGH"

[[triggers.or]]
day = "day_after_tomorrow"
at_least = "HIGH"
"""


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("triggers", "known"),
    [(NO_FILE_YET, False), (NO_FILE_YET.partition("[[triggers.or]]")[0], True)],
)
async def test_a_day_under_or_that_no_file_covers_yet_leaves_the_trigger_unknown(
    tmp_path: Path, target: Target, triggers: str, known: bool
) -> None:
    trigger = only(settings_of(tmp_path, triggers))
    poller = categorical.poller_for(
        tmp_path, categorical.Spc(categorical.files()), target, now=lambda: AFTER_MIDNIGHT
    )
    await poller.poll_once()
    assert poller.sent == {}
    assert sorted(i.local_date for i in poller.items.values()) == [
        date(2026, 12, 5),
        date(2026, 12, 6),
        date(2026, 12, 7),
    ]
    assert poller.current(trigger) is known
    await poller.aclose()


# Colder and warmer than anything in the test forecast, so nothing starts.
NEITHER_EXTREME = FREEZE_OR_HEAT.replace("below = 32", "below = 0").replace(
    "above = 55", "above = 99"
)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("triggers", "known"),
    [(NEITHER_EXTREME, False), (NEITHER_EXTREME.partition("[[triggers.or]]")[0], True)],
)
async def test_a_high_left_out_leaves_a_trigger_that_reads_highs_under_or_unknown(
    tmp_path: Path, target: Target, triggers: str, known: bool
) -> None:
    trigger = only(settings_of(tmp_path, triggers))
    body = forecast.grid_body()
    # A high that cannot be read, which may be the one over the threshold.
    body["properties"]["maxTemperature"]["values"].append(
        {"validTime": "2026-12-07T13:00:00+00:00/PT13H", "value": "hot"}
    )
    poller = forecast.poller_for(tmp_path, forecast.Api(forecast.ok(body)), target)
    await poller.poll_once()
    assert poller.sent == {}
    assert poller.current(trigger) is known
    await poller.aclose()


# The pollers


@pytest.mark.anyio
async def test_the_hazards_of_every_condition_are_fetched(tmp_path: Path, target: Target) -> None:
    settings_of(tmp_path, SEVERE)
    spc = Spc(every_file())
    poller = poller_for(tmp_path, spc, target)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    hazards = {name.split("_")[1] for name in spc.names} - {"cat"}
    assert hazards == {"torn", "cigtorn", "hail", "cighail"}
    # Tomorrow is at 10 percent for each hazard in these files.
    assert sorted(b["item"]["id"] for b in target.bodies) == [
        "hail/2026-12-06T12:00Z",
        "tornado/2026-12-06T12:00Z",
    ]


@pytest.mark.anyio
async def test_a_saved_start_for_a_condition_that_is_gone_is_dropped(
    tmp_path: Path, target: Target
) -> None:
    only_starts = SEVERE.replace('["started", "updated", "ended"]', '["started"]')
    settings_of(tmp_path, only_starts)
    before = poller_for(tmp_path, Spc(every_file()), target)
    await before.poll_once()
    # Saved, not yet sent, when stormhook stops.
    assert sorted(d.item.id for d in before.sender.pending) == [
        "hail/2026-12-06T12:00Z",
        "tornado/2026-12-06T12:00Z",
    ]
    await before.aclose()
    settings_of(tmp_path, on(only_starts, "hail", "today"))
    again = poller_for(tmp_path, Spc(every_file()), target)
    await again.poll_once()
    await drain(again.sender)
    await again.aclose()
    # Today's hail is at 2 percent, and tomorrow's is no longer watched.
    assert [b["item"]["id"] for b in target.bodies] == ["tornado/2026-12-06T12:00Z"]


@pytest.mark.anyio
async def test_a_trigger_is_not_current_while_no_file_covers_one_conditions_day(
    tmp_path: Path, target: Target
) -> None:
    # Its own condition is on today, which a file always covers.
    (trigger,) = settings_of(tmp_path, on(SEVERE, "tornado", "today")).config.triggers
    periods = ((1, "202612061200", "202612051630"), (2, "202612071200", "202612051730"))
    calm = every_file(
        **{
            f"day{day}otlk_{hazard}": chances(expire=expire, issue=issue)
            for day, expire, issue in periods
            for hazard in ("torn", "hail")
        }
    )
    seen = []
    # Half past midnight at the point, before Day 2 moves on to the new tomorrow.
    for now in (NOW, datetime(2026, 12, 6, 6, 30, tzinfo=UTC)):
        poller = _poller_at(tmp_path, calm, target, now)
        await poller.poll_once()
        seen.append(poller.current(trigger))
        await poller.aclose()
    assert seen == [True, False]


def _poller_at(
    directory: Path, files: dict[str, Any], target: Target, now: datetime
) -> SpcOutlookPoller:
    settings = config.load(directory)
    service = Service(settings, directory, clock=lambda: now, callback_key=b"k" * 32)
    return SpcOutlookPoller(
        settings,
        directory,
        service=service,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(Spc(files))),
        delivery_client=client_for(target),
        sleep=Sleeps(),
    )


# What the pages say


def test_a_triggers_description_names_every_condition(tmp_path: Path) -> None:
    said = {
        t.id: forms.describe(t)
        for t in settings_of(tmp_path, SEVERE + ENHANCED + FREEZE_OR_HEAT).config.triggers
    }
    assert said == {
        "severe-tomorrow": "Tornado 2% or higher, tomorrow; or hail 10% or higher, tomorrow",
        "severe": "Enhanced or higher, tomorrow; or slight or higher, today",
        "extremes": "Low below 32° within 24 h; or high above 55° within 48 h",
    }
