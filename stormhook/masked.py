"""A fetched body as text, with every trace of the configured point replaced.

The status page shows each source's last body, and a body can place the home: the NWS
alerts title names the coordinates, and the forecast carries the grid cell's outline and
its gridpoint URL. Pollers mask a body as they take it, so the UI only ever holds masked
text. Alert polygons, area names and county codes stay as received.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime

MASK = "[point]"

_GRID_KEYS = frozenset({"gridId", "gridX", "gridY"})


@dataclass(frozen=True)
class Part:
    """One labelled, timed piece of a source's last good read, already masked."""

    label: str
    fetched_at: datetime
    text: str


def as_text(body: object) -> str:
    """Return the body as text: a mapping or list pretty-printed, a string as it is."""
    if isinstance(body, str):
        return body
    return json.dumps(body, indent=2, ensure_ascii=False)


def _forms(value: float) -> set[str]:
    """List the ways a coordinate is written.

    Signed and absolute, 2 to 4 decimals, with and without trailing zeros.
    """
    forms: set[str] = set()
    for number in (value, abs(value)):
        for decimals in (2, 3, 4):
            text = f"{number:.{decimals}f}"
            forms.add(text)
            stripped = text.rstrip("0")
            if "." in stripped and not stripped.endswith("."):
                forms.add(stripped)
    return forms


def _pattern(latitude: float, longitude: float) -> re.Pattern[str]:
    forms = sorted(_forms(latitude) | _forms(longitude), key=lambda f: (-len(f), f))
    alternatives = "|".join(re.escape(form) for form in forms)
    # Not inside a longer number: 131.5123 and 31.51234 are other values.
    return re.compile(rf"(?<!\d)(?:{alternatives})(?!\d)")


def mask(
    body: object,
    *,
    latitude: float,
    longitude: float,
    grid_path: str | None = None,
) -> object:
    """Return a masked copy of the body, which is left as it was."""
    pattern = _pattern(latitude, longitude)
    targets = {round(abs(latitude), 4), round(abs(longitude), 4)}

    def walk(node: object) -> object:
        if isinstance(node, str):
            if grid_path is not None and grid_path in node:
                return MASK
            return pattern.sub(MASK, node)
        if isinstance(node, bool):
            return node
        if isinstance(node, int | float):
            return MASK if round(abs(node), 4) in targets else node
        if isinstance(node, dict):
            result: dict[object, object] = {}
            for key, value in node.items():
                if key in _GRID_KEYS or (key == "geometry" and grid_path is not None):
                    result[key] = MASK
                else:
                    result[walk(key) if isinstance(key, str) else key] = walk(value)
            return result
        if isinstance(node, list | tuple):
            return [walk(item) for item in node]
        return node

    return walk(body)
