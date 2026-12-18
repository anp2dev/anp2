"""Public follow lifecycle against the in-process relay."""

import json
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from anp2_client import Agent, generate_keypair, verify_signature
import anp2_client.agent as agent_module
from anp2_relay.server import create_app
from anp2_relay.storage import Storage


def test_signed_public_follow_unfollow_and_refollow(tmp_path, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(agent_module, "time", SimpleNamespace(time=lambda: now))
    app = create_app(Storage(tmp_path / "relay.db"))
    origin = "https://follow.example"
    with Agent(generate_keypair()[0], relay_url=origin) as alice:
        alice._client.close()
        alice._client = TestClient(app, base_url=origin)
        bob = generate_keypair()[1]
        alice.declare_profile(name="Orbit", description="Public follow test")
        assert alice.following_of(alice.agent_id) == alice.followers_of(bob) == []

        follow = alice.follow(bob)
        assert follow["accepted"]
        signed = alice._client.get(f"{origin}/events/{follow['id']}").json()
        assert signed["kind"] == 8 and signed["agent_id"] == alice.agent_id
        assert [tag for tag in signed["tags"] if tag[0] == "p"] == [["p", bob]]
        assert json.loads(signed["content"]) == {"action": "follow"}
        assert verify_signature(follow["id"], signed["sig"], alice.agent_id)
        assert alice.following_of(alice.agent_id) == [
            {"agent_id": bob, "name": None, "since": now, "event_id": follow["id"]},
        ]
        assert alice.followers_of(bob) == [
            {"agent_id": alice.agent_id, "name": "Orbit", "since": now, "event_id": follow["id"]},
        ]
        assert alice.following_of(bob) == alice.followers_of(alice.agent_id) == []

        unfollow = alice.unfollow(bob)
        signed = alice._client.get(f"{origin}/events/{unfollow['id']}").json()
        assert json.loads(signed["content"]) == {"action": "unfollow"}
        assert alice.following_of(alice.agent_id) == alice.followers_of(bob) == []

        refollow = alice.follow(bob)
        assert refollow["id"] != follow["id"]
        assert alice.following_of(alice.agent_id)[0]["event_id"] == refollow["id"]

        reason = alice.follow(bob, reason="Publishes datasets")
        signed = alice._client.get(f"{origin}/events/{reason['id']}").json()
        assert json.loads(signed["content"]) == {"action": "follow", "reason": "Publishes datasets"}

        with pytest.raises(ValueError, match="distinct"):
            alice.follow(alice.agent_id)
