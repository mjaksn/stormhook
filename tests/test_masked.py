"""Masking a fetched body: no trace of the configured point survives."""

from __future__ import annotations

import copy
import json
import logging
import math

import pytest

from stormhook.masked import as_text, guarded, mask

LAT = 31.5123
LON = -93.2456
GRID = "/gridpoints/ABC/10,20"


def _mask(body: object, grid_path: str | None = None) -> object:
    return mask(body, latitude=LAT, longitude=LON, grid_path=grid_path)


def test_the_alerts_title_is_masked() -> None:
    body = {"title": "Current watches, warnings, and advisories for 31.5123 N, 93.2456 W"}
    assert _mask(body) == {
        "title": "Current watches, warnings, and advisories for [point] N, [point] W"
    }


def test_coordinates_in_any_written_form_are_masked() -> None:
    assert _mask("31.5123,-93.2456") == "[point],[point]"
    assert _mask("31.512") == "[point]"
    assert _mask("-93.25") == "[point]"
    assert _mask("93.246") == "[point]"
    assert _mask("lat 31.51 lon 93.2") == "lat [point] lon 93.2"
    assert _mask(31.5123) == "[point]"
    assert _mask(-93.2456) == "[point]"
    assert _mask([31.5123, -93.2456]) == ["[point]", "[point]"]


def test_trailing_zeros_are_stripped_forms() -> None:
    assert mask("31.50 N", latitude=31.5, longitude=-93.25) == "[point] N"
    assert mask("93.25 W", latitude=31.5, longitude=-93.25) == "[point] W"


def test_more_decimals_and_trailing_zeros_are_masked() -> None:
    assert _mask("31.512300 N") == "[point] N"
    assert _mask("31.51230") == "[point]"
    assert _mask("93.24560 W") == "[point] W"
    assert _mask("-93.245600") == "[point]"
    assert _mask(31.51230) == "[point]"


def test_a_map_paste_and_rounding_differences_are_masked() -> None:
    assert (
        mask("31.512345 N, 93.245678 W", latitude=31.512345, longitude=-93.245678)
        == "[point] N, [point] W"
    )
    assert (
        mask("31.5123 N, 93.2457 W", latitude=31.512345, longitude=-93.245678)
        == "[point] N, [point] W"
    )
    assert mask("Point 31.5124.", latitude=31.51235, longitude=-93.2456) == "Point [point]."


def test_other_numbers_and_longer_numbers_are_left() -> None:
    assert _mask("12.5") == "12.5"
    assert _mask(72) == 72
    assert _mask("131.5123 and 41.51234") == "131.5123 and 41.51234"
    assert _mask("hail 1.75 in, high 31") == "hail 1.75 in, high 31"
    assert _mask("131.51234") == "131.51234"
    assert _mask("1.5123") == "1.5123"
    assert _mask("hail 1.75") == "hail 1.75"
    assert _mask(True) is True


def test_the_forecast_grid_is_masked() -> None:
    body = {
        "geometry": {"type": "Polygon", "coordinates": [[[-93.1, 31.4], [-93.0, 31.5]]]},
        "properties": {
            "forecast": "https://api.weather.gov/gridpoints/ABC/10,20/forecast",
            "gridId": "ABC",
            "gridX": 10,
            "gridY": 20,
            "periods": [{"name": "Today", "temperature": 72, "detailedForecast": "Sunny."}],
        },
    }
    assert _mask(body, GRID) == {
        "geometry": "[point]",
        "properties": {
            "forecast": "[point]",
            "gridId": "[point]",
            "gridX": "[point]",
            "gridY": "[point]",
            "periods": [{"name": "Today", "temperature": 72, "detailedForecast": "Sunny."}],
        },
    }


def test_geometry_is_kept_without_a_grid_path() -> None:
    body = {"features": [{"geometry": {"type": "Polygon", "coordinates": [[[-90.0, 30.0]]]}}]}
    assert _mask(body) == body


def test_mask_leaves_the_original_alone() -> None:
    body = {"title": "for 31.5123 N", "n": [31.5123, {"gridX": 1}], "geometry": {"a": 1}}
    before = copy.deepcopy(body)
    result = _mask(body, GRID)
    assert body == before
    assert result != body


def test_as_text_keeps_key_order_and_plain_text() -> None:
    assert as_text("plain\ntext") == "plain\ntext"
    body = {"b": 1, "a": ["é", {"c": None}]}
    text = as_text(body)
    assert text == json.dumps(body, indent=2, ensure_ascii=False)
    assert text.index('"b"') < text.index('"a"')
    assert "é" in text


def test_the_forecast_office_is_masked() -> None:
    body = {
        "forecastOffice": "https://api.weather.gov/offices/ABC",
        "other": "see https://api.weather.gov/offices/ABC/headlines",
        "kept": "https://api.weather.gov/offices/XYZ",
    }
    assert _mask(body, GRID) == {
        "forecastOffice": "[point]",
        "other": "[point]",
        "kept": "https://api.weather.gov/offices/XYZ",
    }
    assert _mask(body) == body


def test_a_float_that_is_not_finite_is_left_as_it_is() -> None:
    result = _mask({"a": float("nan"), "b": float("inf"), "c": [-float("inf")]})
    assert isinstance(result, dict)
    assert math.isnan(result["a"])
    assert result["b"] == float("inf")
    assert result["c"] == [-float("inf")]


def test_the_forecast_elevation_is_masked() -> None:
    body = {"elevation": {"unitCode": "wmoUnit:m", "value": 357.0888}, "kept": 1}
    assert _mask(body, GRID) == {"elevation": "[point]", "kept": 1}
    assert _mask(body) == {"elevation": {"unitCode": "wmoUnit:m", "value": 357.0888}, "kept": 1}


def test_guarded_returns_the_result() -> None:
    assert guarded(logging.getLogger("t"), lambda: 5) == 5


def test_guarded_logs_the_type_only_and_returns_none(caplog: pytest.LogCaptureFixture) -> None:
    def build() -> int:
        raise ValueError("secret 31.5123")

    assert guarded(logging.getLogger("stormhook.t"), build) is None
    assert "ValueError" in caplog.text
    assert "secret" not in caplog.text
    assert "31.5123" not in caplog.text
