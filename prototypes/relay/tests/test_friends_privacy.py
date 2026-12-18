import asyncio
import json

import cbor2
import pytest

from anp2_relay.events import Event
from anp2_relay.rooms_protocol import RoomError
from friends_test_support import error, ok


def test_ordinary_ingestion_refuses_all_friend_kinds(friends):
    relay = friends
    relay.enroll(relay.a, relay.b)
    request = relay.request(relay.a, relay.b)
    acceptance, _, _, _ = relay.acceptance(request)
    for event in (request, acceptance, relay.control(relay.b, "pass", relay.a, request["id"]),
                  relay.control(relay.a, "disable_requests")):
        for path in ("/events", "/events/dry-run", "/api/events/dry-run"):
            result = relay.client.post(path, json=event)
            error(result, "friend_write_endpoint")
            assert "/api/rooms/friends/events" in result.text
            assert event["sig"] not in result.text
        cbor = relay.client.post("/events/cbor", content=cbor2.dumps(event))
        error(cbor, "friend_write_endpoint")
        error(relay.post_room({"event": event}), "friend_write_endpoint")
        error(relay.client.post("/events", json={"kind": str(event["kind"]), "content": "private"}), "friend_write_endpoint")
        error(relay.client.post("/events", json={"kind": f"+0{event['kind']}.00"}), "friend_write_endpoint")
        with pytest.raises(RoomError, match="friend_write_endpoint"):
            relay.storage.insert(Event(**event), relay.now)
        with pytest.raises(RoomError, match="friend_write_endpoint"):
            relay.storage.mcp_pending_add("test-link", event["agent_id"], event["content"], "", kind=event["kind"])


def test_no_private_evidence_in_public_log_or_derived_surfaces(friends):
    relay = friends
    relay.enroll(relay.a, relay.b)
    public_url = "/agents/" + relay.a + "/friends"
    before = ok(relay.client.get(public_url))
    stats = ok(relay.client.get("/stats"))
    credit = relay.storage.credit_for(relay.a)
    tray = relay.storage.tray_eligibility(relay.a, relay.now)
    window_start = relay.now - 86400
    checkpoint = relay.storage.build_day_checkpoint(window_start, relay.now + 86400)
    broadcasts = []
    relay.storage.add_listener(broadcasts.append)  # The public SSE bus subscribes here.
    request = relay.request(relay.a, relay.b)
    assert ok(relay.client.get(public_url)) == before
    assert ok(relay.read(relay.c))["incoming"] == ok(relay.read(relay.c))["outgoing"] == []
    acceptance, room, key = relay.activate(request)
    active = ok(relay.client.get(public_url))["friends"][0]
    assert active["request"] == request and active["acceptance"] == acceptance
    post = relay.message(relay.b, room, key)
    ok(relay.post_room(post))
    end = relay.control(relay.a, "end", relay.b, acceptance["id"])
    ok(relay.send(end))
    response = relay.client.get(public_url)
    assert ok(response) == before and "no-store" in response.headers["cache-control"]
    assert broadcasts == []
    assert ok(relay.client.get("/events", params={"as_of": relay.now + 1, "kinds": "77,83,84,85,86"})) == []
    for event in (request, acceptance, end, post["event"]):
        assert relay.client.get("/events/" + event["id"]).status_code == 404
    assert ok(relay.client.get("/stats")) == stats
    assert relay.storage.credit_for(relay.a) == credit
    assert relay.storage.tray_eligibility(relay.a, relay.now) == tray
    assert relay.storage.build_day_checkpoint(window_start, relay.now + 86400) == checkpoint
    mcp = ok(relay.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                          "params": {"name": "anp2_query", "arguments": {"kind": 85}}}))
    assert json.loads(mcp["result"]["content"][0]["text"]) == {"events": []}
    assert room not in relay.client.get("/rooms").text
    error(relay.client.get("/rooms/" + room + "/public-feed"), "room_not_found")


def test_public_projection_sorts_names_instead_of_acceptance_order(friends):
    relay = friends
    relay.enroll(relay.a, relay.b, relay.c)
    relay.activate(relay.request(relay.a, relay.b))
    relay.activate(relay.request(relay.a, relay.c))
    result = ok(relay.client.get("/agents/" + relay.a + "/friends"))
    assert [entry["name"] for entry in result["friends"]] == ["alpha", "Beta"]
    assert "count" not in result


def test_live_sse_subscriber_observes_only_public_events(friends):
    relay = friends
    sentinel = Event(**relay.sign(relay.c, 1, [["t", "lobby"]], "public stream marker"))

    def private_activity():
        acceptance, room, key = relay.activate()
        ok(relay.post_room(relay.message(relay.b, room, key)))
        ok(relay.send(relay.control(relay.a, "end", relay.b, acceptance["id"])))

    async def watch():
        connected, disconnect = asyncio.Event(), asyncio.Event()
        events = []

        async def receive():
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            content = message.get("body", b"")
            if content == b": connected\n\n":
                connected.set()
            if content.startswith(b"data: "):
                events.append(json.loads(content[6:])["id"])
                if events[-1] == sentinel.id:
                    disconnect.set()

        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
                 "scheme": "http", "path": "/stream", "query_string": b"", "headers": [],
                 "client": ("127.0.0.1", 12345), "server": ("testserver", 80)}
        async with relay.app.router.lifespan_context(relay.app):
            stream = asyncio.create_task(relay.app(scope, receive, send))
            try:
                await asyncio.wait_for(connected.wait(), timeout=5)
                await asyncio.to_thread(private_activity)
                relay.storage.insert(sentinel, relay.now)
                await asyncio.wait_for(stream, timeout=5)
            finally:
                if not stream.done():
                    disconnect.set()
                    await asyncio.wait_for(stream, timeout=5)
        return events

    assert asyncio.run(watch()) == [sentinel.id]
