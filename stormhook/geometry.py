"""Whether a point lies inside a GeoJSON area, by a small even-odd test.

No geometry library: shapely publishes no 32-bit arm wheel, and the SPC's polygons are
small (the most seen was 167 vertices). The research round ran this test against live
outlooks and found it enough: their outer rings run clockwise, the reverse of RFC 7946,
and their rings never cross the antimeridian, neither of which the even-odd rule minds.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


def _ring(longitude: float, latitude: float, ring: Sequence[Any]) -> bool:
    """Whether a ray from the point eastward crosses ``ring`` an odd number of times."""
    inside = False
    points = [(float(p[0]), float(p[1])) for p in ring]
    for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1], strict=True):
        if (y1 > latitude) != (y2 > latitude):
            crossing = x1 + (latitude - y1) * (x2 - x1) / (y2 - y1)
            if longitude < crossing:
                inside = not inside
    return inside


def _polygon(longitude: float, latitude: float, rings: Sequence[Any]) -> bool:
    # Every ring counts the same way, so a hole (an inner ring) takes the point out
    # again, whichever way the rings are wound.
    inside = False
    for ring in rings:
        if _ring(longitude, latitude, ring):
            inside = not inside
    return inside


# The fewest positions a ring can enclose anything with. RFC 7946 closes a ring by
# repeating its first position, so three corners take four; three positions hold
# only two corners, which enclose nothing.
_SMALLEST_RING = 4


def _closed(ring: Any) -> bool:
    """Whether ``ring`` is long enough to enclose something and ends where it starts.

    A ring cut short loses its closing position, and the even-odd test would join its
    last corner to its first and count a smaller area, so it is refused instead.
    """
    if not isinstance(ring, list | tuple) or len(ring) < _SMALLEST_RING:
        return False
    first, last = ring[0], ring[-1]
    return (
        isinstance(first, list | tuple)
        and isinstance(last, list | tuple)
        and len(first) >= 2
        and len(last) >= 2
        and list(first[:2]) == list(last[:2])
    )


def _whole(polygon: Any) -> bool:
    """Whether ``polygon`` has rings, each closed and long enough to enclose something."""
    return isinstance(polygon, list | tuple) and bool(polygon) and all(map(_closed, polygon))


def is_area(geometry: Any) -> bool:
    """Whether ``geometry`` is a GeoJSON geometry that can hold a point, all of it.

    A polygon, a multipolygon or a collection of them. One with nothing in it is not,
    and neither is one that has lost a part: a polygon with no ring, a ring too short
    to enclose anything, or a ring that does not end where it starts. :func:`contains`
    would call the point outside such a shape, when what it was meant to cover is not
    known.
    """
    if not isinstance(geometry, dict):
        return False
    kind = geometry.get("type")
    if kind == "Polygon":
        return _whole(geometry.get("coordinates"))
    parts = geometry.get("coordinates" if kind == "MultiPolygon" else "geometries")
    if not isinstance(parts, list | tuple) or not parts:
        return False
    if kind == "MultiPolygon":
        return all(_whole(p) for p in parts)
    if kind == "GeometryCollection":
        return all(is_area(g) for g in parts)
    return False


def contains(geometry: Any, longitude: float, latitude: float) -> bool:
    """Whether the point lies inside ``geometry``, a GeoJSON geometry object.

    Polygons, multipolygons and collections of them; any other geometry, or none,
    holds no point. A point exactly on an edge may count either way. Raises
    :class:`ValueError` for coordinates that are not pairs of numbers.
    """
    if not isinstance(geometry, dict):
        return False
    kind = geometry.get("type")
    try:
        if kind == "Polygon":
            return _polygon(longitude, latitude, geometry["coordinates"])
        if kind == "MultiPolygon":
            return any(_polygon(longitude, latitude, p) for p in geometry["coordinates"])
        if kind == "GeometryCollection":
            return any(contains(g, longitude, latitude) for g in geometry.get("geometries", []))
    except (KeyError, TypeError, IndexError, ValueError) as e:
        raise ValueError(f"a geometry stormhook cannot read ({type(e).__name__})") from None
    return False
