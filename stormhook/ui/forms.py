"""Turning form fields into configuration, and configuration into what a page shows.

Every setting a form changes is checked by the same models that load the files, so
the UI can save nothing the loader would refuse. A problem is reported by the setting
it is about, never by the value given, which may be a secret.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Container, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

from stormhook import config
from stormhook.config import (
    NwsAlertsTrigger,
    NwsForecastTrigger,
    SpcCategoricalTrigger,
    SpcMdTrigger,
    SpcProbabilityTrigger,
    Trigger,
)
from stormhook.ui import events

# What a trigger watches, as the UI offers it: one choice per form.
KINDS: dict[str, str] = {
    "nws.alerts": "NWS alerts",
    "nws.forecast": "NWS forecast temperature",
    "spc.categorical": "SPC categorical outlook",
    "spc.probability": "SPC tornado, wind or hail probability",
    "spc.md": "SPC mesoscale discussion",
}
DAYS = {"today": "Today", "tomorrow": "Tomorrow", "day_after_tomorrow": "The day after tomorrow"}
LEVELS = {
    "TSTM": "General thunderstorms",
    "MRGL": "Marginal",
    "SLGT": "Slight",
    "ENH": "Enhanced",
    "MDT": "Moderate",
    "HIGH": "High",
}
HAZARDS = {"tornado": "Tornado", "wind": "Wind", "hail": "Hail"}
TRANSITIONS = ("started", "updated", "ended")
# A Home Assistant webhook's URL, without a login. The first group is where it is reached.
_WEBHOOK_URL = re.compile(
    r"(https?://(?:[a-z0-9._-]+|\[[0-9a-f:.]+\])(?::[0-9]+)?)/api/webhook/", re.IGNORECASE
)


class FormError(Exception):
    """What is wrong with a form, as lines fit to show beside it."""

    def __init__(self, problems: list[str]) -> None:
        """Keep the problems."""
        self.problems = problems
        super().__init__("; ".join(problems))


def mask_url(url: str) -> str:
    """Show a target URL as its scheme, host, port and last four characters, nothing more.

    A Home Assistant webhook id is the whole of its key, so the page shows only enough
    to tell one target from another.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "(not a valid URL)"
    tail = url.rstrip("/")[-4:] if parts.path not in ("", "/") else ""
    return f"{parts.scheme}://{host}{port}" + (f"/…{tail}" if tail else "")


def webhook_id(url: str) -> str | None:
    """Return the Webhook ID in a Home Assistant target's URL, or None for any other URL."""
    try:
        path = urlsplit(url).path
    except ValueError:
        return None
    _, _, found = path.partition("/api/webhook/")
    return unquote(found.rstrip("/")) or None


def home_assistant_address(urls: Iterable[str]) -> str:
    """Return where most of these webhook URLs reach Home Assistant, or an empty text.

    It is the scheme, host and port alone, which the pages show already, and only of a URL
    with no login in it.
    """
    found = (_WEBHOOK_URL.match(url) for url in urls)
    addresses = Counter(match[1] for match in found if match)
    return addresses.most_common(1)[0][0] if addresses else ""


def kind_of(trigger: Trigger) -> str:
    """Return the form a trigger is edited with: one of :data:`KINDS`."""
    if isinstance(trigger, SpcCategoricalTrigger):
        return "spc.categorical"
    if isinstance(trigger, SpcProbabilityTrigger):
        return "spc.probability"
    return trigger.source


def describe(trigger: Trigger) -> str:
    """Say in a few words what a trigger waits for."""
    match trigger:
        case NwsAlertsTrigger():
            return ", ".join(trigger.events)
        case NwsForecastTrigger():
            what = "Low" if trigger.metric == "min_temperature" else "High"
            how, value = (
                ("below", trigger.below)
                if trigger.below is not None
                else (
                    "above",
                    trigger.above,
                )
            )
            unit = f" °{trigger.unit}" if trigger.unit else "°"
            return f"{what} {how} {value:g}{unit} within {trigger.within_hours} h"
        case SpcCategoricalTrigger():
            return f"{LEVELS[trigger.at_least]} or higher, {DAYS[trigger.day].lower()}"
        case SpcProbabilityTrigger():
            cig = ", with hatching" if trigger.require_conditional_intensity else ""
            return (
                f"{HAZARDS[trigger.product]} {trigger.at_least_percent}% or higher, "
                f"{DAYS[trigger.day].lower()}{cig}"
            )
        case SpcMdTrigger():
            if trigger.min_watch_probability_percent is None:
                return "Any discussion covering the location"
            return f"Watch probability {trigger.min_watch_probability_percent}% or higher"
    return ""


def _text(form: Mapping[str, Any], name: str) -> str:
    value = form.get(name)
    return value.strip() if isinstance(value, str) else ""


def _optional_number(form: Mapping[str, Any], name: str) -> str | None:
    value = _text(form, name)
    return value or None


@dataclass(frozen=True)
class NewTarget:
    """A target typed in on a trigger's form, to be saved with the trigger."""

    id: str
    name: str
    url: str


def target_id(name: str, taken: Container[str]) -> str:
    """Make a new target's id from its name: one the files can use that is not ``taken``.

    Nobody types it, and a new name leaves it as it is, so it only has to be told apart.
    """
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    # Short enough to leave room for a number within the 63 characters an id can have.
    start = re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")[:50].strip("-") or "target"
    made, number = start, 1
    while made in taken:
        number += 1
        made = f"{start}-{number}"
    return made


def distinct_name(name: str, others: Iterable[config.Target | Trigger], kind: str) -> None:
    """Raise :class:`FormError` if one of ``others`` has ``name``, ignoring case.

    Only the pages ask this. A file written by hand may hold two of one name,
    and still loads.
    """
    for other in others:
        if other.name.casefold() == name.casefold():
            raise FormError(
                [f"Another {kind} is already called {other.name}. Give this one its own name."]
            )


def trigger_name(typed: str) -> str:
    """Return a trigger's name with its spaces tidied, or raise :class:`FormError`.

    The pages take only what an id can be made from by one plain rule, so that a name and
    its id are easily told to belong together. A file written by hand may hold any name,
    and so may one saved by a version before 0.3.0; a trigger keeps such a name until it
    is renamed.
    """
    name = re.sub(" +", " ", typed).strip(" ")
    if not plain_name(name):
        raise FormError(
            ["The name can have letters A to Z, digits and spaces, up to 63 of them in all."]
        )
    return name


def same_name(typed: str, name: str) -> bool:
    """Whether a form's name is the one it was filled in with.

    A browser takes the line breaks out of a box of one line.
    """
    return typed == re.sub(r"[\r\n]", "", name)


def plain_name(name: str) -> bool:
    """Whether ``name`` is one the pages take for a trigger that is new or renamed."""
    return re.fullmatch(r"[A-Za-z0-9 ]{1,63}", name) is not None


def trigger_id(name: str) -> str:
    """Return the id that goes with a trigger's name, as :func:`trigger_name` gives it."""
    return name.lower().replace(" ", "-")


def distinct_trigger(name: str, others: Sequence[Trigger]) -> None:
    """Raise :class:`FormError` if one of ``others`` has this name or the id that goes with it.

    A trigger keeps its id when it is renamed, so an id can be taken under another name.
    """
    distinct_name(name, others, "trigger")
    made = trigger_id(name)
    for other in others:
        if other.id == made:
            raise FormError(
                [
                    f"The name {name} goes with the ID {made}, which the trigger {other.name} has."
                    " Give this one another name."
                ]
            )


def new_target(
    form: Mapping[str, Any], targets: Sequence[config.Target], owed: Iterable[str] = ()
) -> NewTarget | None:
    """Return the target a trigger's form adds, or None where its boxes are both empty.

    Its id is none of ``owed``: see :attr:`stormhook.service.Service.owed`.

    Raises :class:`FormError` for one that is not whole, or named as one of ``targets``.
    The models check the values.
    """
    name, url = _text(form, "new_target_name"), _text(form, "new_target_url")
    if not (name or url):
        return None
    if not name:
        raise FormError(["The new target needs a name."])
    if not url:
        raise FormError(["The new target needs a URL."])
    distinct_name(name, targets, "target")
    return NewTarget(target_id(name, {t.id for t in targets} | set(owed)), name, url)


def trigger_fields(form: Mapping[str, Any], kind: str, trigger_id: str) -> dict[str, Any]:
    """Return a trigger as the configuration holds it, from its form's fields.

    The models check the values; this only gathers them, so a number left as text is
    reported by the setting it belongs to.
    """
    report = [t for t in TRANSITIONS if form.get(f"report_{t}")]
    data: dict[str, Any] = {
        "id": trigger_id,
        "name": _text(form, "name"),
        "enabled": bool(form.get("enabled")),
        "target": _text(form, "target"),
        "expect_callback": bool(form.get("expect_callback")),
        "report": report,
    }
    if kind == "nws.alerts":
        chosen = events.chosen(_text(form, "events"))
        if not chosen:
            raise FormError(["Choose at least one NWS event."])
        data |= {"source": "nws.alerts", "events": chosen}
    elif kind == "nws.forecast":
        direction = _text(form, "direction")
        threshold = _optional_number(form, "threshold")
        data |= {
            "source": "nws.forecast",
            "metric": _text(form, "metric"),
            "within_hours": _optional_number(form, "within_hours"),
        }
        if direction in ("below", "above"):
            data[direction] = threshold
        unit = _text(form, "unit")
        if unit:
            data["unit"] = unit
    elif kind == "spc.categorical":
        data |= {
            "source": "spc.outlook",
            "product": "categorical",
            "day": _text(form, "day"),
            "at_least": _text(form, "at_least"),
        }
    elif kind == "spc.probability":
        data |= {
            "source": "spc.outlook",
            "product": _text(form, "product"),
            "day": _text(form, "day"),
            "at_least_percent": _optional_number(form, "at_least_percent"),
            "require_conditional_intensity": bool(form.get("require_conditional_intensity")),
        }
    elif kind == "spc.md":
        data["source"] = "spc.md"
        minimum = _optional_number(form, "min_watch_probability_percent")
        if minimum is not None:
            data["min_watch_probability_percent"] = minimum
    else:
        raise FormError(["Choose what the trigger watches."])
    return {k: v for k, v in data.items() if v is not None}


def checked_config(data: Mapping[str, Any]) -> config.Config:
    """Validate ``config.toml``'s content as the loader would, or raise :class:`FormError`."""
    try:
        return config.parse_config(data)
    except config.ConfigError as e:
        raise FormError([_plain(p) for p in e.problems]) from None


def checked_secrets(data: Mapping[str, Any]) -> config.Secrets:
    """Validate ``secrets.toml``'s content as the loader would, or raise :class:`FormError`."""
    try:
        return config.parse_secrets(data)
    except config.ConfigError as e:
        raise FormError([_plain(p) for p in e.problems]) from None


def _plain(problem: str) -> str:
    """Say a problem as a form would: by the field, without list indexes or union tags."""
    where, _, message = problem.partition(": ")
    # pydantic names the union member it tried, such as "nws.alerts" or "categorical",
    # which the form already says, and a list index means nothing on a form.
    for tag in sorted({*KINDS, "spc.outlook", *HAZARDS, "categorical"}, key=len, reverse=True):
        where = where.replace(f".{tag}.", ".")
    parts = [p for p in where.split(".") if not p.isdigit()]
    if parts and parts[0] == "triggers":
        parts = parts[1:]
    message = message.removeprefix("Value error, ")
    return f"{'.'.join(parts) or 'form'}: {message}"


def config_data(cfg: config.Config) -> dict[str, Any]:
    """Return ``config.toml``'s content as plain data, to change and check again."""
    return cfg.model_dump(by_alias=True, exclude_none=True)


def secrets_data(secrets: config.Secrets) -> dict[str, Any]:
    """Return ``secrets.toml``'s content as plain data, secrets included, to change."""
    data: dict[str, Any] = config.plain(secrets.model_dump(by_alias=True, exclude_none=True))
    return data
