from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def name_policy_fixture(monkeypatch):
    monkeypatch.setenv("ANP2_RESERVED_LABELS", str(Path(__file__).parent / "fixtures/reserved-labels.json"))
