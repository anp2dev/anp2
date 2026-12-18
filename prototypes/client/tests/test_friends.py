"""Friends SDK lifecycle against the real in-process room service."""

from contextlib import ExitStack
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest

from anp2_client import Agent, generate_keypair, verify_signature
import anp2_client.agent as agent_module
from anp2_client.pow import verify_pow
from anp2_relay.events import Event
from anp2_relay.sealed_crypto import open_key
from anp2_relay.server import create_app
from anp2_relay.storage import Storage


DAY = 86400
ORIGIN = "https://pilot.example"


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    monkeypatch.setenv("ANP2_MANAGED_ROOMS", "1")
    monkeypatch.setenv("ANP2_ENCRYPTED_ROOMS", "1")
    monkeypatch.setenv("ANP2_ROOMS_ORIGIN", ORIGIN)
    monkeypatch.setenv("ANP2_FRIENDS", "on")
    monkeypatch.setenv("ANP2_FRIEND_ROOMS", "on")
    clock = SimpleNamespace(now=1797600000)
    monkeypatch.setattr(agent_module, "time", SimpleNamespace(time=lambda: clock.now))
    storage = Storage(tmp_path / "pilot.db")
    app = create_app(storage)
    app.state.managed_rooms.now = lambda: clock.now
    with ExitStack() as stack:
        agents = []
        for name in ("Orbit Pilot", "Beacon Pilot"):
            relay_url = ORIGIN
            agent = stack.enter_context(Agent(generate_keypair()[0], relay_url=relay_url))
            agent._client.close()
            agent._client = TestClient(app, base_url=relay_url)
            profile = agent._signed(0, json.dumps({"name": name}), created_at=clock.now - DAY)
            storage.insert(Event(**profile), clock.now - DAY)
            agents.append(agent)
        yield (*agents, clock)


def delivered_key(agent, room_id):
    path = f"/rooms/{room_id}"
    generation = agent._room_request("GET", f"{path}/key-generations?limit=1")["items"][0]
    anchor = json.loads(generation["event"]["content"])["generation_key"]
    delivery = agent._room_request("GET", f"{path}/keys?limit=1")["items"][0]
    event = delivery["event"]
    assert delivery["generation"] == generation["generation"]
    return open_key(json.loads(event["content"]), room_id, event["agent_id"], event["created_at"],
                    bytes.fromhex(agent.private_hex), anchor)


def test_friend_request_accept_projection_end_and_renew(pilot):
    alice, bob, clock = pilot
    assert alice.my_friends()["requests_enabled"] is False
    assert alice.friend_participate()["accepted"]
    assert bob.friend_participate()["accepted"]
    request_id = alice.friend_request(bob.agent_id)["id"]
    assert alice.friends_of(bob.agent_id)["friends"] == []
    outgoing = alice.my_friends()["outgoing"][0]
    request = bob.my_friends()["incoming"][0]["request"]
    assert outgoing["request"] == request and request["id"] == request_id
    assert json.loads(request["content"]) == {"expires_at": request["created_at"] + 14 * DAY}
    assert ["origin", ORIGIN] in request["tags"] and verify_pow(request, 12)

    acceptance = bob.friend_accept(request_id)
    for agent, peer in ((alice, bob), (bob, alice)):
        friendship, = agent.friends_of(agent.agent_id)["friends"]
        assert friendship["agent_id"] == peer.agent_id
        assert friendship["request"] == request
        assert friendship["acceptance_id"] == acceptance["id"]
        assert friendship["since"] == clock.now
        proof = friendship["acceptance"]
        assert verify_signature(proof["id"], proof["sig"], bob.agent_id)
    room_id = friendship["room_id"]
    path = f"/rooms/{room_id}"
    key = delivered_key(alice, room_id)
    assert delivered_key(bob, room_id) == key
    assert bob._room_request("GET", path)["member_count"] == 2

    clock.now += 1
    assert alice.friend_end(bob.agent_id)["accepted"]
    assert bob.friends_of(alice.agent_id)["friends"] == []
    assert alice.friends_of(bob.agent_id)["friends"] == []
    assert bob.my_friends()["archived"][0]["room_id"] == room_id
    assert bob._room_request("GET", path)["writable"] is False
    assert delivered_key(bob, room_id) == key

    # Reverse the request direction to exercise the original admission IDs
    # even when the renewing accepter did not sign the original room creation.
    clock.now += 30 * DAY
    bob.friend_request(alice.agent_id)
    incoming, = alice.my_friends()["incoming"]
    renewal = alice.friend_accept(incoming["request"])
    renewed, = bob.my_friends()["friends"]
    assert renewed["room_id"] == room_id and renewed["acceptance_id"] == renewal["id"]
    header = alice._room_request("GET", path)
    assert header["writable"] is True and header["encryption"]["generation"] == 2
    renewed_key = delivered_key(alice, room_id)
    assert renewed_key != key and delivered_key(bob, room_id) == renewed_key


def test_friend_block_pass_withdraw_and_opt_out(pilot):
    alice, bob, clock = pilot
    alice.friend_participate()
    bob.friend_participate()
    bob.friend_block(alice.agent_id)
    assert bob.my_friends()["blocks"] == [alice.agent_id]
    with pytest.raises(httpx.HTTPStatusError, match="friend_unavailable"):
        alice.friend_request(bob.agent_id)

    clock.now += 1
    bob.friend_block(alice.agent_id, on=False)
    request_id = alice.friend_request(bob.agent_id)["id"]
    assert bob.friend_end(alice.agent_id, request_id, action="pass")["accepted"]
    assert bob.my_friends()["incoming"] == []
    assert alice.my_friends()["outgoing"][0]["request"]["id"] == request_id
    assert alice.friend_end(bob.agent_id, action="withdraw")["accepted"]
    assert alice.my_friends()["outgoing"] == []
    assert alice.friend_participate(on=False)["accepted"]
    assert alice.my_friends()["requests_enabled"] is False


def test_room_challenge_must_match_relay_origin():
    def respond(request):
        assert request.url.path == "/api/rooms/auth/challenge"
        return httpx.Response(200, json={"origin": ORIGIN, "nonce": "nonce", "expires_at": 1797600060})

    with Agent(generate_keypair()[0], relay_url="https://different.example/api") as agent:
        agent._client.close()
        agent._client = httpx.Client(transport=httpx.MockTransport(respond))
        with pytest.raises(ValueError, match="Room challenge origin"):
            agent.my_friends()
