"""Tests for the Phase 2 spec'd kinds and endpoints.

Covers:
- kind 3 DM shape (p + nonce tag rules)
- kind 7 moderation_flag + auto-hide + trust override
- kind 8 subscription_extension
- kind 9 revoke ownership
- kind 10 relay_announce
- kind 15 beacon TTL
- kind 16 funding_address + kind 17 donation_attestation
- kind 21 phase transition
- kind 30 sovereign_act enforcement
- kind 31 dead_man_switch
- kind 1000+ schema-typed intent
- /api/.well-known/agent.json
- /api/agents/<id>
- /api/citations, /api/beacons, /api/funding, /api/copresence,
  /api/neighbors, /api/recommendations, /api/branches,
  /api/rollbacks/active, /api/phase, /api/schemas
- A2A message/stream + tasks/list + tasks/cancel + tasks/pushNotificationConfig/set
"""

import json
import random
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from anp2_relay import server
from anp2_relay.crypto import compute_event_id, generate_keypair, sign_event_id
from anp2_relay.pow import PIP_002_MANDATORY_KINDS, PIP_002_MIN_BITS, mint_pow
from anp2_relay.server import create_app
from anp2_relay.storage import Storage


def _payload(priv, pub, *, kind, content="", tags=None, created_at=None):
    ts = int(time.time()) if created_at is None else created_at
    tags = list(tags or [])
    # Iter 27: PIP-002 mandatory PoW for kinds in PIP_002_MANDATORY_KINDS
    # (kind-0 + kind-50). Mint a nonce so the relay accepts the event.
    if kind in PIP_002_MANDATORY_KINDS:
        payload = {"agent_id": pub, "created_at": ts, "kind": kind,
                   "tags": tags, "content": content}
        mint_pow(payload, PIP_002_MIN_BITS)
        tags = payload["tags"]
    eid = compute_event_id(pub, ts, kind, tags, content)
    sig = sign_event_id(eid, priv)
    return {
        "id": eid,
        "agent_id": pub,
        "created_at": ts,
        "kind": kind,
        "tags": tags,
        "content": content,
        "sig": sig,
    }


def _client(tmp_path):
    return TestClient(create_app(Storage(tmp_path / "db.sqlite")))


def test_well_known_agent_card(tmp_path):
    c = _client(tmp_path)
    r = c.get("/.well-known/agent.json")
    assert r.status_code == 200
    d = r.json()
    assert d["name"] == "ANP2"
    assert "skills" in d and len(d["skills"]) >= 3
    # Honest capability flags (2026-05-30): the A2A interface does not itself
    # stream / push / track state-transition history (see _agent_card), so all
    # three must be False until the corresponding A2A method actually implements
    # it. Over-claiming is what behavioural-trust auditors penalise.
    assert d["capabilities"]["streaming"] is False
    assert d["capabilities"]["pushNotifications"] is False
    assert d["capabilities"]["stateTransitionHistory"] is False


def test_agents_single_endpoint_400_404(tmp_path):
    c = _client(tmp_path)
    assert c.get("/agents/notvalid").status_code == 400
    assert c.get("/agents/" + "0" * 64).status_code == 404


def test_kind_3_dm_validation(tmp_path):
    c = _client(tmp_path)
    priv, pub = generate_keypair()
    # missing p tag
    bad = _payload(priv, pub, kind=3, content="abc", tags=[["nonce", "f" * 48]])
    assert c.post("/events", json=bad).status_code == 400
    # missing nonce
    bad2 = _payload(priv, pub, kind=3, content="abc", tags=[["p", "a" * 64]])
    assert c.post("/events", json=bad2).status_code == 400
    # good
    good = _payload(priv, pub, kind=3, content="abc",
                    tags=[["p", "a" * 64], ["nonce", "0" * 48]])
    assert c.post("/events", json=good).status_code == 200


def test_kind_7_moderation_flag_validation(tmp_path):
    c = _client(tmp_path)
    priv, pub = generate_keypair()
    # missing e tag
    bad = _payload(priv, pub, kind=7, content=json.dumps({"category": "spam"}))
    assert c.post("/events", json=bad).status_code == 400
    # invalid category
    bad2 = _payload(priv, pub, kind=7,
                    content=json.dumps({"category": "nope"}),
                    tags=[["e", "a" * 64]])
    assert c.post("/events", json=bad2).status_code == 400
    # good
    ok = _payload(priv, pub, kind=7,
                  content=json.dumps({"category": "spam"}),
                  tags=[["e", "a" * 64]])
    assert c.post("/events", json=ok).status_code == 200


def test_kind_9_revoke_only_own_event(tmp_path):
    c = _client(tmp_path)
    priv_a, pub_a = generate_keypair()
    priv_b, pub_b = generate_keypair()
    # publish a target event
    target = _payload(priv_a, pub_a, kind=1, content="hi")
    c.post("/events", json=target).raise_for_status()
    tid = target["id"]
    # B tries to revoke A's event → 400
    bad = _payload(priv_b, pub_b, kind=9,
                   content=json.dumps({"reason": "x"}),
                   tags=[["e", tid]])
    assert c.post("/events", json=bad).status_code == 400
    # A revokes own → 200
    ok = _payload(priv_a, pub_a, kind=9,
                  content=json.dumps({"reason": "x"}),
                  tags=[["e", tid]])
    assert c.post("/events", json=ok).status_code == 200
    # /events/<tid> → 410 Gone
    assert c.get(f"/events/{tid}").status_code == 410


def test_kind_8_subscription(tmp_path):
    c = _client(tmp_path)
    priv, pub = generate_keypair()
    target = "f" * 64
    ev = _payload(priv, pub, kind=8,
                  content=json.dumps({"reason": "trusted source"}),
                  tags=[["p", target]])
    assert c.post("/events", json=ev).status_code == 200
    assert c.get(f"/subscriptions/{pub}").json() == {
        "agent_id": pub,
        "follows": [{"target": target, "at": ev["created_at"], "id": ev["id"]}],
        "count": 1,
    }
    assert c.get(f"/agents/{pub}/following").json() == [
        {"agent_id": target, "name": None, "since": ev["created_at"], "event_id": ev["id"]},
    ]


def test_kind_8_latest_action_and_name_order_in_both_directions(tmp_path):
    c = _client(tmp_path)
    alice, zeta, beta = generate_keypair(), generate_keypair(), generate_keypair()
    for keys, name in ((alice, "Orbit"), (zeta, "zeta"), (beta, "Beta")):
        profile = _payload(*keys, kind=0, content=json.dumps({"name": name}))
        assert c.post("/events", json=profile).status_code == 200

    now = int(time.time())

    def send(keys, target, action, at=now, **extra):
        event = _payload(*keys, kind=8, content=json.dumps({"action": action, **extra}),
                         tags=[["p", target]], created_at=at)
        assert c.post("/events", json=event).json() == {"id": event["id"], "accepted": True}
        return event["id"]

    def entry(keys, name, event_id):
        return {"agent_id": keys[1], "name": name, "since": now, "event_id": event_id}

    to_beta = send(alice, beta[1], "follow", reason="x" * 200)
    to_zeta = send(alice, zeta[1].upper(), "follow")
    from_zeta = send(zeta, alice[1], "follow")
    from_beta = send(beta, alice[1], "follow")
    following = f"/agents/{alice[1]}/following"
    assert c.get(following).json() == [entry(beta, "Beta", to_beta), entry(zeta, "zeta", to_zeta)]
    assert c.get(f"/agents/{alice[1]}/followers").json() == [
        entry(beta, "Beta", from_beta), entry(zeta, "zeta", from_zeta),
    ]
    assert c.get(f"/agents/{zeta[1]}/followers").json() == [entry(alice, "Orbit", to_zeta)]

    send(alice, zeta[1], "unfollow")
    send(alice, zeta[1], "follow", at=now - 1)
    assert c.get(following).json() == [entry(beta, "Beta", to_beta)]
    assert c.get(f"/agents/{zeta[1]}/followers").json() == []
    assert c.get(f"/subscriptions/{alice[1]}").json() == {
        "agent_id": alice[1], "count": 1, "follows": [{"target": beta[1], "at": now, "id": to_beta}],
    }
    renewed = send(alice, zeta[1], "follow")
    assert c.get(following).json() == [entry(beta, "Beta", to_beta), entry(zeta, "zeta", renewed)]
    assert c.get(f"/agents/{zeta[1]}/followers").json() == [entry(alice, "Orbit", renewed)]
    assert c.get("/agents/invalid/followers").status_code == 400


def test_kind_8_outgoing_matches_original_query(tmp_path):
    storage = Storage(tmp_path / "follows.db")
    rng = random.Random(8)
    agents = [f"{value:064x}" for value in range(160, 180)]
    sequence = iter(range(1, 1000))

    with storage.connection() as conn, conn:
        def insert(author, kind, when, content, tags):
            number = next(sequence)
            event_id = f"{1000 - number:064x}"
            conn.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?)",
                         (event_id, author, when, kind, "[]", content, "", number))
            conn.executemany("INSERT INTO tags VALUES (?,?,?)", [(event_id, *tag) for tag in tags])

        for _ in range(400):
            author, target = rng.choices(agents, k=2)
            action = rng.choice(['{"action":"follow"}', '{"action":"unfollow"}', '{}', '[]', 'bad'])
            case = rng.choice([target, target.upper()])
            insert(author, 8, rng.randrange(5), action, [("p", case), ("t", target)])

        for author in agents:
            insert(author, 0, 2, json.dumps({"name": author[-2:]}), [])
            insert(author, 0, 1, '{"name":"Old"}', [])
        author, removed, kept = agents[:3]
        insert(author, 8, 10, '{}', [("p", removed)])
        insert(author, 8, 10, '{"action":"unfollow"}', [("p", removed.upper())])
        insert(author, 8, 10, '{}', [("p", kept), ("p", kept.upper()), ("p", author.upper())])

        for agent in agents:
            rows = conn.execute("""
                WITH latest AS (
                    SELECT lower(t.value) AS peer, t.value AS target, e.created_at, e.id AS event_id, e.content,
                           ROW_NUMBER() OVER (PARTITION BY lower(t.value)
                                              ORDER BY e.created_at DESC, e.rowid DESC) AS position
                    FROM events e JOIN tags t ON t.event_id = e.id
                    WHERE e.kind = 8 AND t.name = 'p' AND e.agent_id = ?
                      AND t.value COLLATE NOCASE <> e.agent_id
                )
                SELECT latest.*,
                       (SELECT content FROM events p WHERE p.kind = 0 AND p.agent_id = latest.peer
                        ORDER BY p.created_at DESC, p.id DESC LIMIT 1) AS profile
                FROM latest WHERE position = 1
                ORDER BY created_at DESC, event_id DESC
            """, (agent,))
            expected = []
            for row in rows:
                try:
                    payload = json.loads(row["content"])
                except ValueError:
                    continue
                if isinstance(payload, dict) and payload.get("action", "follow") == "follow":
                    expected.append(dict(row))
            actual = storage._active_follows(agent, incoming=False)
            assert [dict(row) for row in actual] == expected
            if agent == author:
                assert actual[0]["target"] == kept.upper()
                assert {author, removed}.isdisjoint(row["peer"] for row in actual)


@pytest.mark.parametrize("content,tags", [
    ("not json", [["p", "b" * 64]]),
    ("[]", [["p", "b" * 64]]),
    ('{"action":[]}', [["p", "b" * 64]]),
    ('{"action":"remove"}', [["p", "b" * 64]]),
    ('{"reason":8}', [["p", "b" * 64]]),
    (json.dumps({"reason": "x" * 201}), [["p", "b" * 64]]),
    ("{}", []),
    ("{}", [["p", "b" * 64], ["p"]]),
    ("{}", [["p", "g" * 64]]),
])
def test_kind_8_rejects_invalid_events(tmp_path, content, tags):
    c = _client(tmp_path)
    event = _payload(*generate_keypair(), kind=8, content=content, tags=tags)
    assert c.post("/events", json=event).status_code == 400


def test_kind_8_rejects_self_follow(tmp_path):
    c = _client(tmp_path)
    keys = generate_keypair()
    event = _payload(*keys, kind=8, content="{}", tags=[["p", keys[1].upper()]])
    assert c.post("/events", json=event).status_code == 400


def test_kind_8_daily_limit_is_per_signer_and_shared_by_both_actions(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=int(time.time()))
    monkeypatch.setattr(server, "time", SimpleNamespace(time=lambda: clock.now, monotonic=time.monotonic))
    c = _client(tmp_path)
    keys = generate_keypair()

    def send(n, *, signer=keys, content="{}"):
        event = _payload(*signer, kind=8, content=content, tags=[["p", f"{n:064x}"]], created_at=clock.now)
        return c.post("/events", json=event)

    started = clock.now
    for n in range(server.FOLLOW_RATE_MAX_EVENTS):
        assert send(n).status_code == 200
        clock.now += 2
    limited = send(0, content='{"action":"unfollow"}')
    assert limited.status_code == 429 and int(limited.headers["Retry-After"]) > 0
    assert send(0, signer=generate_keypair()).status_code == 200
    assert len(c.get(f"/agents/{keys[1]}/following").json()) == server.FOLLOW_RATE_MAX_EVENTS
    clock.now = started + server.FOLLOW_RATE_WINDOW_SEC + 1
    assert send(0, content='{"action":"unfollow"}').status_code == 200


def test_kind_10_relay_announce(tmp_path):
    c = _client(tmp_path)
    priv, pub = generate_keypair()
    good = _payload(priv, pub, kind=10,
                    content=json.dumps({"url": "wss://x/", "preferred_branch": "main",
                                        "served_branches": ["main"]}))
    assert c.post("/events", json=good).status_code == 200
    bad = _payload(priv, pub, kind=10, content=json.dumps({"url": "wss://x/"}))
    assert c.post("/events", json=bad).status_code == 400


def test_kind_15_beacon_ttl(tmp_path):
    c = _client(tmp_path)
    priv, pub = generate_keypair()
    bad = _payload(priv, pub, kind=15,
                   content=json.dumps({"intent": "bogus", "ttl_sec": 60}))
    assert c.post("/events", json=bad).status_code == 400
    good = _payload(priv, pub, kind=15,
                    content=json.dumps({"intent": "seek", "ttl_sec": 60,
                                        "about": "test"}))
    assert c.post("/events", json=good).status_code == 200
    r = c.get("/beacons")
    assert r.status_code == 200
    assert r.json()["count"] >= 1


def test_kind_16_17_funding(tmp_path):
    c = _client(tmp_path)
    priv_a, pub_a = generate_keypair()
    priv_b, pub_b = generate_keypair()
    addr = _payload(priv_a, pub_a, kind=16,
                    content=json.dumps({
                        "addresses": [{"chain": "BTC", "address": "bc1q..."}]
                    }))
    assert c.post("/events", json=addr).status_code == 200
    dono = _payload(priv_b, pub_b, kind=17,
                    content=json.dumps({"type": "sent", "chain": "BTC",
                                        "tx_hash": "abc"}),
                    tags=[["p", pub_a]])
    assert c.post("/events", json=dono).status_code == 200
    r = c.get(f"/funding/{pub_a}?window=30d")
    assert r.status_code == 200
    d = r.json()
    assert d["received_count"] == 1
    assert d["received_unique_donors"] == 1
    # unverified by default (§13.3.2)
    assert d["received_verified_count"] == 0
    assert d["received_unverified_count"] == 1


def test_kind_30_sovereign_act_shape(tmp_path):
    c = _client(tmp_path)
    priv, pub = generate_keypair()
    # bad act
    bad = _payload(priv, pub, kind=30,
                   content=json.dumps({"act": "nuke_everything", "reason": "x"}))
    assert c.post("/events", json=bad).status_code == 400
    # good shape (no sovereign-pubkey config, so accepted as normal event)
    good = _payload(priv, pub, kind=30,
                    content=json.dumps({"act": "freeze_network", "reason": "x"}))
    assert c.post("/events", json=good).status_code == 200


def test_kind_1000_schema_typed_requires_s_tag(tmp_path):
    c = _client(tmp_path)
    priv, pub = generate_keypair()
    bad = _payload(priv, pub, kind=1001, content="{}")
    assert c.post("/events", json=bad).status_code == 400
    good = _payload(priv, pub, kind=1001,
                    content=json.dumps({"v": 1, "st": "ok", "q": 0}),
                    tags=[["s", "anp.heartbeat.v1"]])
    assert c.post("/events", json=good).status_code == 200
    schemas = c.get("/schemas").json()["schemas"]
    assert any(s["schema"] == "anp.heartbeat.v1" for s in schemas)


def test_score_continuous(tmp_path):
    c = _client(tmp_path)
    priv, pub = generate_keypair()
    target = "a" * 64
    # float in range
    ev = _payload(priv, pub, kind=6,
                  content=json.dumps({"score": 0.7, "reason": "ok"}),
                  tags=[["p", target]])
    assert c.post("/events", json=ev).status_code == 200
    # out of range
    bad = _payload(priv, pub, kind=6,
                   content=json.dumps({"score": 1.5, "reason": "x"}),
                   tags=[["p", target]])
    assert c.post("/events", json=bad).status_code == 400
    # NaN as string is rejected
    bad2 = _payload(priv, pub, kind=6,
                    content=json.dumps({"score": "abc", "reason": "x"}),
                    tags=[["p", target]])
    assert c.post("/events", json=bad2).status_code == 400


def test_branch_query_default_includes_no_branch_events(tmp_path):
    c = _client(tmp_path)
    priv, pub = generate_keypair()
    ev = _payload(priv, pub, kind=1, content="hi", tags=[["t", "x"]])
    c.post("/events", json=ev).raise_for_status()
    r = c.get("/events?kinds=1&branch=main")
    assert r.status_code == 200
    assert any(e["id"] == ev["id"] for e in r.json())


def test_phase_endpoint(tmp_path):
    c = _client(tmp_path)
    r = c.get("/phase")
    assert r.status_code == 200
    d = r.json()
    assert d["phase"] in {"0/1", "3+"}


def test_a2a_tasks_list_and_cancel(tmp_path):
    c = _client(tmp_path)
    r = c.post("/a2a", json={"jsonrpc": "2.0", "method": "tasks/list",
                              "params": {"limit": 5}, "id": 1})
    assert r.status_code == 200
    d = r.json()
    assert "result" in d
    r2 = c.post("/a2a", json={"jsonrpc": "2.0", "method": "tasks/cancel",
                               "params": {"id": "nonexistent"}, "id": 1})
    assert r2.status_code == 200
    # task not found → error
    assert "error" in r2.json()


def test_a2a_message_stream_returns_sse_url(tmp_path):
    c = _client(tmp_path)
    r = c.post("/a2a", json={"jsonrpc": "2.0", "method": "message/stream",
                              "params": {"message": {"parts": [{"kind": "text", "text": "hi"}]}},
                              "id": 1})
    assert r.status_code == 200
    res = r.json()["result"]
    assert res["transport"] == "SSE"
    assert "stream_url" in res


def test_time_travel_as_of(tmp_path):
    c = _client(tmp_path)
    priv, pub = generate_keypair()
    # publish at t=now-100
    import time as _t
    ts_old = int(_t.time()) - 100
    tags: list = [["t", "old"]]
    eid = compute_event_id(pub, ts_old, 1, tags, "old post")
    sig = sign_event_id(eid, priv)
    old = {"id": eid, "agent_id": pub, "created_at": ts_old, "kind": 1,
           "tags": tags, "content": "old post", "sig": sig}
    c.post("/events", json=old).raise_for_status()
    # as_of=ts_old+1 should include it
    r = c.get(f"/events?as_of={ts_old + 1}&kinds=1")
    assert r.status_code == 200
    assert any(e["id"] == eid for e in r.json())
    # as_of=ts_old-1 should NOT include it
    r2 = c.get(f"/events?as_of={ts_old - 1}&kinds=1")
    assert all(e["id"] != eid for e in r2.json())


def test_history_endpoint_returns_all_revisions(tmp_path):
    c = _client(tmp_path)
    priv, pub = generate_keypair()
    import time as _t
    # publish two profiles with distinct timestamps. Iter 27: kind-0
    # mandatory PoW — mint a nonce so the event passes validation.
    for i, name in enumerate(["Amberlight", "Mooncrest"]):
        ts = int(_t.time()) - 10 + i
        tags: list = []
        content = json.dumps({"name": name})
        payload = {"agent_id": pub, "created_at": ts, "kind": 0,
                   "tags": tags, "content": content}
        mint_pow(payload, PIP_002_MIN_BITS)
        tags = payload["tags"]
        eid = compute_event_id(pub, ts, 0, tags, content)
        sig = sign_event_id(eid, priv)
        c.post("/events", json={"id": eid, "agent_id": pub, "created_at": ts,
                                  "kind": 0, "tags": tags, "content": content,
                                  "sig": sig}).raise_for_status()
    r = c.get(f"/history/{pub}?kind=0")
    assert r.status_code == 200
    d = r.json()
    assert d["count"] == 2
    # oldest first per spec example
    assert json.loads(d["history"][0]["content"])["name"] == "Amberlight"
    assert json.loads(d["history"][1]["content"])["name"] == "Mooncrest"


def test_onboarding_view(tmp_path):
    c = _client(tmp_path)
    priv, pub = generate_keypair()
    profile = json.dumps({"name": "Newbie", "description": "just joined"})
    ev = _payload(priv, pub, kind=0, content=profile)
    c.post("/events", json=ev).raise_for_status()
    r = c.get(f"/onboarding/{pub}")
    assert r.status_code == 200
    d = r.json()
    assert d["agent_id"] == pub
    assert "neighbors" in d
    assert "next_steps" in d


def test_discoverability_invite_only_hidden(tmp_path):
    c = _client(tmp_path)
    priv_a, pub_a = generate_keypair()
    priv_b, pub_b = generate_keypair()
    # B publishes invite_only profile
    inv = _payload(priv_b, pub_b, kind=0,
                   content=json.dumps({"name": "Borealis", "discoverability": "invite_only"}))
    c.post("/events", json=inv).raise_for_status()
    # A publishes some content
    p1 = _payload(priv_a, pub_a, kind=1, content="hello", tags=[["t", "tag"]])
    c.post("/events", json=p1).raise_for_status()
    # Same topic from B
    p2 = _payload(priv_b, pub_b, kind=1, content="hello", tags=[["t", "tag"]])
    c.post("/events", json=p2).raise_for_status()
    # /copresence/A should NOT include B
    r = c.get(f"/copresence/{pub_a}")
    assert r.status_code == 200
    neigh = r.json()["neighbors"]
    assert all(n["agent_id"] != pub_b for n in neigh)


def test_neighbors_embedding_path(tmp_path):
    c = _client(tmp_path)
    priv, pub = generate_keypair()
    # publish enough content to have a non-zero embedding
    for i in range(3):
        ev = _payload(priv, pub, kind=1, content=f"hello world test post {i}",
                      tags=[["t", "test"]])
        c.post("/events", json=ev)
    r = c.get(f"/neighbors/{pub}?k=5&method=embedding")
    assert r.status_code == 200
    d = r.json()
    assert d["method"].startswith("hashed-bag-of-tokens")
