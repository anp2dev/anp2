from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def name_policy_fixture(monkeypatch):
    fixture = Path(__file__).resolve().parents[2] / "prototypes/relay/tests/fixtures/reserved-labels.json"
    monkeypatch.setenv("ANP2_RESERVED_LABELS", str(fixture))
