import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest


@pytest.fixture
def market(monkeypatch):
    fake_client = ModuleType("anp2_client")
    fake_client.Agent = object
    monkeypatch.setitem(sys.modules, "anp2_client", fake_client)

    spec = importlib.util.spec_from_file_location("market", Path(__file__).with_name("market.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_summary_shows_change_window_and_access_time(market):
    data = {
        "bitcoin": {"usd": 48950, "usd_24h_change": -1.2},
        "ethereum": {"usd": 2300, "usd_24h_change": 0.25},
    }

    summary = market.build_summary(data, "2026-12-09T07:08:59Z")

    assert "BTC=$48,950 (24h -1.20%)" in summary
    assert "ETH=$2,300 (24h +0.25%)" in summary
    assert summary.endswith(" (CoinGecko, as of 07:08Z)")


def test_summary_handles_missing_price_and_access_time(market):
    summary = market.build_summary({"bitcoin": {"usd_24h_change": -1.2}})

    assert summary == "ANP2 market snapshot: BTC=n/a, ETH=n/a, USDC=n/a, SOL=n/a"
