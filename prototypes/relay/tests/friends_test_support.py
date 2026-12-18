"""Signed relay fixtures for Friends, with a controllable receipt clock."""

import json
import os

from fastapi.testclient import TestClient
from nacl.signing import SigningKey

from anp2_relay.crypto import compute_event_id
from anp2_relay.events import Event
from anp2_relay.friends_protocol import FRIEND_SETTINGS, REQUEST_LIFETIME, VERSION
from anp2_relay.pow import mint_pow
from anp2_relay.rooms_protocol import domain
from anp2_relay.sealed_crypto import anchor, seal_key, seal_message
from anp2_relay.server import create_app
from anp2_relay.storage import Storage

ORIGIN = "https://relay.example.test"
DAY = 86400


def signed(key, kind, stamp, tags, body, *, mine=False):
    event = {"agent_id": key.verify_key.encode().hex(), "created_at": stamp, "kind": kind,
             "tags": tags, "content": json.dumps(body, separators=(",", ":"))}
    if mine:
        mint_pow(event, 12)
    event["id"] = compute_event_id(event["agent_id"], stamp, kind, event["tags"], event["content"])
    event["sig"] = key.sign(bytes.fromhex(event["id"])).signature.hex()
    return event


class FriendsRelay:
    def __init__(self, path):
        self.storage = Storage(path)
        self.app = create_app(self.storage)
        self.rooms = self.app.state.managed_rooms
        assert self.rooms.enabled and self.rooms.installed
        self.client = TestClient(self.app)
        self.now = 1797600000
        self.rooms.now = lambda: self.now
        self.keys, self.tokens = {}, {}
        self.a = self.agent("zulu")
        self.b = self.agent("Beta")
        self.c = self.agent("alpha")

    def agent(self, name, *, age=DAY):
        key = SigningKey.generate()
        agent = key.verify_key.encode().hex()
        self.keys[agent] = key
        self.storage.insert(Event(**signed(key, 0, self.now - DAY, [], {"name": name})), self.now - age)
        return agent

    def sign(self, agent, kind, tags, body, *, stamp=None, mine=False):
        return signed(self.keys[agent], kind, self.now if stamp is None else stamp, tags, body, mine=mine)

    def friend(self, agent, kind, tags, body, *, stamp=None, mine=False):
        return self.sign(agent, kind, tags + [["s", VERSION], ["origin", ORIGIN]], body, stamp=stamp, mine=mine)

    def headers(self, agent):
        if agent not in self.tokens or self.tokens[agent]["expires_at"] <= self.now:
            challenge = ok(self.client.post("/rooms/auth/challenge", json={"agent_id": agent}))
            nonce, origin, expires = (challenge[field] for field in ("nonce", "origin", "expires_at"))
            proof = domain("ANP2 room auth v1", origin, agent, nonce, expires)
            sig = self.keys[agent].sign(bytes.fromhex(proof)).signature.hex()
            self.tokens[agent] = ok(self.client.post("/rooms/auth/token", json={"agent_id": agent, "nonce": nonce, "sig": sig}))
        return {"Authorization": "Bearer " + self.tokens[agent]["access_token"]}

    def send(self, event, *, as_agent=None, **extra):
        return self.client.post("/rooms/friends/events", json={"event": event, **extra},
                                headers=self.headers(as_agent or event["agent_id"]))

    def read(self, agent, path="/rooms/friends/mine", **headers):
        return self.client.get(path, headers={**self.headers(agent), **headers})

    def control(self, agent, action, peer=None, reference=None, *, stamp=None):
        kind = 85 if action in ("end", "pass", "withdraw") else 86
        tags = [["p", peer]] if peer else []
        if reference:
            tags.append(["e", reference, "friendship" if action == "end" else "request"])
        return self.friend(agent, kind, tags, {"action": action}, stamp=stamp)

    def enroll(self, *agents):
        for agent in agents:
            ok(self.send(self.control(agent, "enable_requests")))

    def make_request(self, requester, target, *, stamp=None):
        created = self.now if stamp is None else stamp
        return self.friend(requester, 83, [["p", target]], {"expires_at": created + REQUEST_LIFETIME},
                           stamp=created, mine=True)

    def request(self, sender, target):
        event = self.make_request(sender, target)
        ok(self.send(event))
        return event

    def acceptance(self, request, *, previous_room=None, deliveries=None):
        requester = request["agent_id"]
        accepter = request["tags"][0][1]
        key = os.urandom(32)
        generation = 1
        admissions = {requester: request["id"]}
        if previous_room:
            header = ok(self.read(accepter, "/rooms/" + previous_room))["encryption"]
            generation = header["generation"] + 1
            first = self.sign(accepter, 81, [["r", previous_room]],
                              {"previous_generation": generation - 1, "generation": generation,
                               "departure_id": header["next_departure_id"], "generation_key": anchor(key)})
            room = previous_room
            for member in (requester, accepter):
                admissions[member] = ok(self.read(member, "/rooms/" + room))["encryption"]["admission_id"]
        else:
            first = self.sign(accepter, 70, [], {"settings": dict(FRIEND_SETTINGS),
                                                "friend_request_id": request["id"],
                                                "generation_key": anchor(key)}, mine=True)
            room = first["id"]
            admissions[accepter] = room
        setup = [first]
        for recipient in deliveries or (requester, accepter):
            envelope = seal_key(key, room, generation, accepter, recipient, admissions.get(recipient, "a"*64), self.now)
            setup.append(self.sign(accepter, 80, [["r", room]], envelope))
        return self.bind(request, setup, room), setup, room, key

    def bind(self, request, setup, room):
        return self.friend(request["tags"][0][1], 84,
                           [["p", request["agent_id"]], ["e", request["id"], "request"], ["r", room],
                            ["setup", domain("ANP2 friend setup v1", [entry["id"] for entry in setup])]], {})

    def activate(self, request=None, *, previous_room=None):
        if request is None:
            self.enroll(self.a, self.b)
            request = self.request(self.a, self.b)
        acceptance, setup, room, key = self.acceptance(request, previous_room=previous_room)
        ok(self.send(acceptance, setup=setup))
        return acceptance, room, key

    def message(self, agent, room, key, *, generation=1, text="Private conversation"):
        salt = os.urandom(32).hex()
        event = self.sign(agent, 77, [["r", domain("ANP2 room message v1", room, salt)]],
                          seal_message(key, generation, text)[0])
        return {"event": event, "room_id": room, "salt": salt}

    def post_room(self, payload):
        return self.client.post("/rooms/events", json=payload)


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def error(response, code):
    assert response.status_code >= 400, response.text
    assert response.json()["detail"]["code"] == code
