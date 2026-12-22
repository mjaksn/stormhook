"""One line for each source on the status page: what its last good read held.

The line says what the last read held overall, then what applies to the point. It is
worded from the poller's kept items and its ``last_read``, and it never carries the
location: no coordinates, no alert area, no gridpoint address.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, tzinfo
from typing import Any, Literal

from stormhook.sources import nws_alerts, nws_forecast, spc_md, spc_outlook
from stormhook.sources.spc_outlook import LEVELS

__all__ = ["latest_line"]

# How many alerts or discussions are named before the rest are counted.
NAMED = 3
_BEFORE = "No read since the start."

_Worder = Callable[[Any, tzinfo | None, Literal["F", "C"], datetime], tuple[str, str]]


def local_time(moment: datetime, zone: tzinfo | None) -> str:
    local = moment.astimezone(zone or UTC)
    return f"{local:%a %H:%M} {local:%Z}"


def _name(label: spc_outlook.Label | None) -> str:
    return "no risk" if label is None else LEVELS[label][1]


def _alerts(
    source: Any, zone: tzinfo | None, unit: Literal["F", "C"], now: datetime
) -> tuple[str, str]:
    read = source.last_read
    overall = ""
    if read is not None:
        count = "no alerts" if read.listed == 0 else f"{read.listed} alert"
        if read.listed > 1:
            count += "s"
        overall = f"The feed listed {count} for the point."
    items: list[nws_alerts.AlertItem] = sorted(
        source.items.values(), key=lambda item: item.ends_at or item.expires_at
    )
    if not items:
        return overall, ""
    named = [
        f"{item.event} until {local_time(item.ends_at or item.expires_at, zone)}"
        for item in items[:NAMED]
    ]
    if len(items) > NAMED:
        named.append(f"and {len(items) - NAMED} more")
    return overall, f"In force: {', '.join(named)}."


def _forecast(
    source: Any, zone: tzinfo | None, unit: Literal["F", "C"], now: datetime
) -> tuple[str, str]:
    read = source.last_read
    overall = ""
    if read is not None:
        overall = (
            "The last read brought a new forecast."
            if read.new
            else "The last read found no newer forecast."
        )
    held: list[nws_forecast.ForecastItem] = list(source.items.values())
    parts: list[str] = []
    for metric, word in (("min_temperature", "low"), ("max_temperature", "high")):
        ahead = [item for item in held if item.metric == metric and item.valid_to > now]
        if ahead:
            soonest = min(ahead, key=lambda item: item.valid_to)
            parts.append(f"{word} {soonest.value(unit)}°{unit} {soonest.local_date:%a}")
    if not parts:
        return overall, "No lows or highs held."
    text = f"Next: {', '.join(parts)}."
    stamps = [item.forecast_updated_at for item in held if item.forecast_updated_at is not None]
    if stamps:
        text = f"Updated {local_time(max(stamps), zone)}. {text}"
    return overall, text


def _outlook(
    source: Any, zone: tzinfo | None, unit: Literal["F", "C"], now: datetime
) -> tuple[str, str]:
    read = source.last_read
    overall = ""
    if read is not None:
        overall = f"{read.changed} of {read.files} files changed at the last read."
    # An old period stays tracked until 12Z, beside the new one of the same day.
    newest: dict[tuple[int, str], spc_outlook.OutlookItem] = {}
    for item in source.items.values():
        key = (item.outlook_day, item.product)
        if key not in newest or item.valid_from > newest[key].valid_from:
            newest[key] = item
    items = list(newest.values())
    sentences: list[str] = []
    for day in spc_outlook.DAYS:
        for item in items:
            if item.outlook_day == day and item.product == "categorical":
                label = None if item.category is None else item.category.label
                text = f"Day {day}, issued {local_time(item.issued_at, zone)}: {_name(label)} here"
                if read is not None and day in read.highest:
                    text += f", {_name(read.highest[day])} at most"
                sentences.append(text + ".")
        hazards = []
        for hazard in spc_outlook.HAZARDS:
            for item in items:
                if item.outlook_day == day and item.product == hazard:
                    group = item.probability.conditional_intensity if item.probability else None
                    suffix = f" ({group})" if group else ""
                    hazards.append(f"{hazard} {item.percent}%{suffix}")
        if hazards:
            sentences.append(f"Day {day} here: {', '.join(hazards)}.")
    return overall, " ".join(sentences)


def _discussions(
    source: Any, zone: tzinfo | None, unit: Literal["F", "C"], now: datetime
) -> tuple[str, str]:
    read = source.last_read
    overall = ""
    if read is not None:
        overall = f"The list held {read.listed}; {read.recent} recent, {read.read} read."
    items: list[spc_md.DiscussionItem] = sorted(
        source.items.values(), key=lambda item: item.valid_to
    )
    if not items:
        return overall, "None cover the point."
    sentences = []
    for item in items[:NAMED]:
        text = f"MD {item.number} covers the point until {local_time(item.valid_to, zone)}"
        if item.watch_probability_percent is not None:
            text += f", watch probability {item.watch_probability_percent}%"
        sentences.append(text + ".")
    if len(items) > NAMED:
        sentences.append(f"And {len(items) - NAMED} more.")
    return overall, " ".join(sentences)


_WORDERS: dict[str, _Worder] = {
    nws_alerts.SOURCE: _alerts,
    nws_forecast.SOURCE: _forecast,
    spc_outlook.SOURCE: _outlook,
    spc_md.SOURCE: _discussions,
}


def latest_line(
    source: object, *, zone: tzinfo | None, unit: Literal["F", "C"], now: datetime
) -> str:
    """Word one source's line from its kept items and its last good read.

    Before the first good read since a start the line says so, then what was kept.
    A source this does not know has no line.
    """
    worder = _WORDERS.get(getattr(source, "source", ""))
    if worder is None:
        return ""
    overall, here = worder(source, zone, unit, now)
    if getattr(source, "last_read", None) is None:
        if not getattr(source, "items", None):
            return f"{_BEFORE} Nothing kept."
        return f"{_BEFORE} Kept: {here}"
    return f"{overall} {here}" if here else overall
