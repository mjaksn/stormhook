"""A fetched body as text, with the configured coordinates and the forecast's cell masked.

The status page shows each source's last body, and a body can place the home: the NWS
alerts title names the coordinates, and the forecast carries the grid cell's outline,
links, office and elevation. The alerts and forecast pollers mask a body as they take
it, so the UI never holds the unmasked text of either. The SPC files and discussions are
national, so they are kept as received. Alert polygons, area names and county codes stay
as received.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

MASK = "[point]"

_GRID_KEYS = frozenset({"gridId", "gridX", "gridY"})
_OFFICE_KEY = "forecastOffice"
# Whole values masked, beside the grid keys, when the body is a gridpoint forecast.
_CELL_KEYS = ("geometry", _OFFICE_KEY, "elevation")


@dataclass(frozen=True)
class Part:
    """One labelled, timed piece of a source's last good read, as its poller keeps it."""

    label: str
    fetched_at: datetime
    text: str


def guarded[T](log: logging.Logger, build: Callable[[], T]) -> T | None:
    """Return what build returns, or None, with a warning, if it raises.

    The status page's copy of a body is for display only, so building it must never
    fail a poll. The warning names the exception's type and nothing else, since its
    text or the body could carry the location.
    """
    try:
        return build()
    except Exception as e:
        log.warning("Could not keep the last body for display (%s)", type(e).__name__)
        return None


def as_text(body: object) -> str:
    """Return the body as text: a mapping or list pretty-printed, a string as it is."""
    if isinstance(body, str):
        return body
    return json.dumps(body, indent=2, ensure_ascii=False)


# A decimal number with at least 2 decimals, not inside a longer run of digits or points.
_NUMBER = re.compile(r"(?<![\d.])-?\d+\.\d{2,}(?!\d|\.\d)")


def _near(value: float, decimals: int, targets: tuple[float, float]) -> bool:
    """Say whether a number written with this many decimals names a coordinate.

    It does when it is within the precision it was written to (at most 4 decimals) of
    either coordinate's absolute value. A number with fewer than 2 decimals must equal
    one exactly, so an integer or a hail size is not taken for a coordinate.
    """
    tolerance = 10.0 ** -min(decimals, 4) if decimals >= 2 else 0.0
    return any(abs(abs(value) - target) <= tolerance + 1e-9 for target in targets)


def mask(
    body: object,
    *,
    latitude: float,
    longitude: float,
    grid_path: str | None = None,
) -> object:
    """Return a masked copy of the body, which is left as it was."""
    targets = (abs(latitude), abs(longitude))
    parts = grid_path.split("/") if grid_path is not None else []
    office = f"/offices/{parts[2]}" if len(parts) > 2 and parts[2] else None

    def replace(found: re.Match[str]) -> str:
        token = found.group()
        decimals = len(token.rsplit(".", 1)[1])
        return MASK if _near(float(token), decimals, targets) else token

    def walk(node: object) -> object:
        if isinstance(node, str):
            if grid_path is not None and grid_path in node:
                return MASK
            if office is not None and re.search(re.escape(office) + r"(?![\w-])", node):
                return MASK
            return _NUMBER.sub(replace, node)
        if isinstance(node, bool):
            return node
        if isinstance(node, float) and not math.isfinite(node):
            return node
        if isinstance(node, int | float):
            decimals = max(0, -int(Decimal(repr(node)).as_tuple().exponent))
            return MASK if _near(node, decimals, targets) else node
        if isinstance(node, dict):
            result: dict[object, object] = {}
            for key, value in node.items():
                if key in _GRID_KEYS or (key in _CELL_KEYS and grid_path is not None):
                    result[key] = MASK
                else:
                    result[walk(key) if isinstance(key, str) else key] = walk(value)
            return result
        if isinstance(node, list | tuple):
            return [walk(item) for item in node]
        return node

    return walk(body)
