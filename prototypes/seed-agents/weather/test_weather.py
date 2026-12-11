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


def test_wmo_labels_distinguish_cloud_cover(weather):
    assert [weather.wmo_label(code) for code in (1, 2, 3)] == [
        "mainly_clear", "partly_cloudy", "overcast",
    ]


def test_wmo_labels_preserve_clear_and_unknown_codes(weather):
    assert weather.wmo_label(0) == "clear"
    assert weather.wmo_label(3) != "partly_cloudy"
    assert weather.wmo_label(5) == "code_5"
    assert weather.wmo_label(None) == "unknown"


def test_summary_appends_source_and_access_time(weather):
    snapshots = {"London": {"data": {"temp_c": 12, "weather_code": 3}}}

    summary = weather.build_summary(snapshots, "2026-12-09T07:08:59Z")

    assert "London 12°C overcast" in summary
    assert summary.endswith(" (Open-Meteo, 07:08Z)")
