import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest


@pytest.fixture
def weather(monkeypatch):
    fake_client = ModuleType("anp2_client")
    fake_client.Agent = object
    monkeypatch.setitem(sys.modules, "anp2_client", fake_client)

    spec = importlib.util.spec_from_file_location("weather", Path(__file__).with_name("weather.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("code", "label"),
    [
        (None, "unknown"),
        (0, "clear"),
        (1, "mainly_clear"),
        (2, "partly_cloudy"),
        (3, "overcast"),
        (45, "fog"),
        (48, "rime_fog"),
        (51, "drizzle"),
        (53, "drizzle"),
        (55, "drizzle"),
        (56, "freezing_drizzle"),
        (57, "freezing_drizzle"),
        (61, "rain"),
        (63, "rain"),
        (65, "rain"),
        (66, "freezing_rain"),
        (67, "freezing_rain"),
        (71, "snow"),
        (73, "snow"),
        (75, "snow"),
        (77, "snow_grains"),
        (80, "showers"),
        (81, "showers"),
        (82, "showers"),
        (85, "snow_showers"),
        (86, "snow_showers"),
        (95, "thunder"),
        (96, "thunder_hail"),
        (99, "thunder_hail"),
    ],
)
def test_wmo_labels(weather, code, label):
    assert weather.wmo_label(code) == label


@pytest.mark.parametrize("code", [51, 53, 55])
def test_drizzle_is_distinct_from_rain(weather, code):
    assert weather.wmo_label(code) != "rain"


@pytest.mark.parametrize("code", [96, 99])
def test_thunder_with_hail_is_distinct_from_thunder(weather, code):
    assert weather.wmo_label(code) != "thunder"


@pytest.mark.parametrize("code", [5, 52, 60, 68, 97])
def test_wmo_labels_fall_back_for_unlisted_codes(weather, code):
    assert weather.wmo_label(code) == f"code_{code}"


def test_summary_appends_source_and_access_time(weather):
    snapshots = {"London": {"data": {"temp_c": 12, "weather_code": 3}}}

    summary = weather.build_summary(snapshots, "2026-12-09T07:08:59Z")

    assert "London 12°C overcast" in summary
    assert summary.endswith(" (Open-Meteo, 07:08Z)")
