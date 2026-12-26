from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def name_policy_fixture(monkeypatch):
    monkeypatch.setenv("ANP2_RESERVED_LABELS", str(Path(__file__).parent / "fixtures/reserved-labels.json"))


@pytest.fixture(autouse=True)
def uncached_endpoints(monkeypatch):
    monkeypatch.setenv("ANP2_ENDPOINT_CACHE", "0")


@pytest.fixture
def friends(tmp_path, monkeypatch):
    from friends_test_support import FriendsRelay, ORIGIN

    monkeypatch.setenv("ANP2_MANAGED_ROOMS", "1")
    monkeypatch.setenv("ANP2_ENCRYPTED_ROOMS", "1")
    monkeypatch.setenv("ANP2_ROOMS_ORIGIN", ORIGIN)
    monkeypatch.delenv("ANP2_FRIENDS", raising=False)
    monkeypatch.delenv("ANP2_FRIEND_ROOMS", raising=False)
    return FriendsRelay(tmp_path / "friends.db")
