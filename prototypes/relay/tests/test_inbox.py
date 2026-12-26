import json
import sqlite3
import stat
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from anp2_relay import inbox, server
from anp2_relay.events import Event
from anp2_relay.rooms_protocol import domain
from anp2_relay.storage import SCHEMA, Storage
from friends_test_support import ok

READER = "a" * 64
AUTHOR = "b" * 64
OTHER = "c" * 64


@pytest.fixture
def relay(tmp_path):
    storage = Storage(tmp_path / "events.db")
    return storage, TestClient(server.create_app(storage))


def post(storage, number, *, author=AUTHOR, kind=1, tags=None, content="hello", received=None, created=None):
    received = int(time.time()) if received is None else received
    event = Event(id=f"{number:064x}", agent_id=author, kind=kind, tags=[["p", READER]] if tags is None else tags,
                  content=content, created_at=received if created is None else created, sig="0" * 128)
    assert storage.insert(event, received)
    return event.id


def poll(client, reader=READER, *, cursor=None, limit=None, headers=None, path="/api/inbox"):
    query = {"agent_id": reader}
    if cursor is not None:
        query["cursor"] = cursor
    if limit is not None:
        query["limit"] = limit
    return client.get(path, params=query, headers=headers)


def item_ids(page):
    return [item["event_id"] for item in page["items"]]


def test_public_page_reports_count_scope_and_receipt_range(relay):
    storage, client = relay
    now = int(time.time())
    post(storage, 1, tags=[], received=now - 2)
    match = post(storage, 2, received=now - 1)
    post(storage, 3, tags=[], received=now)
    payload = ok(poll(client))
    assert item_ids(payload) == [match]
    assert payload["page"] == {
        "count": len(payload["items"]),
        "complete": not payload["has_more"],
        "stopped": "end",
        "visible": "public",
        "not_read": ["dms", "rooms", "room_invitations", "room_applications", "friends"],
        "scanned_received_at": {"from": now - 2, "to": now},
    }


@pytest.mark.parametrize("ids", [(14, 9), (9, 14)])
def test_same_second_inserts_use_receipt_order(relay, ids):
    storage, client = relay
    receipt = int(time.time())
    first = post(storage, ids[0], received=receipt)
    page = ok(poll(client))
    assert item_ids(page) == [first]
    second = post(storage, ids[1], received=receipt)
    assert item_ids(ok(poll(client, cursor=page["next_cursor"]))) == [second]


def test_first_window_and_backdated_created_at(relay):
    storage, client = relay
    now = int(time.time())
    post(storage, 1, received=now - 86401)
    expected = post(storage, 2, received=now - 1, created=now - 7 * 86400)
    first = ok(poll(client))
    assert item_ids(first) == [expected]
    late = post(storage, 3, received=now, created=now - 6 * 86400)
    page = ok(poll(client, cursor=first["next_cursor"]))
    assert item_ids(page) == [late]
    assert page["items"][0]["received_at"] == now


def test_first_window_finds_three_notifications_among_10000_unrelated_events(relay, monkeypatch):
    storage, client = relay
    now = int(time.time())
    hits = {3000, 6000, 9000}
    with storage.connection() as conn, conn:
        for i in range(10003):
            received = now - 86300 + i * 86300 // 10002
            event = Event(id=f"{i:064x}", agent_id=AUTHOR, kind=1, created_at=received,
                          tags=[["p", READER if i in hits else OTHER]], content="hello", sig="0" * 128)
            storage._write_event_rows(conn, event, received)

    examined = []
    reasons = inbox.PublicEvents.reasons

    def track_reasons(self, row):
        examined.append(row["id"])
        return reasons(self, row)

    monkeypatch.setattr(inbox.PublicEvents, "reasons", track_reasons)
    page = ok(poll(client))
    expected = [f"{i:064x}" for i in sorted(hits)]
    assert item_ids(page) == examined == expected
    assert not page["has_more"] and page["page"]["stopped"] == "end"
    assert page["page"]["scanned_received_at"] == {"from": now - 86300, "to": now}


def test_writes_wait_until_frozen_pages_are_drained(relay):
    storage, client = relay
    first, second = [post(storage, i) for i in (3, 2)]
    page = ok(poll(client, limit=1))
    assert page["has_more"] and item_ids(page) == [first]
    assert page["page"]["stopped"] == "limit" and page["page"]["complete"] is False
    assert "item limit" in page["page"]["next_step"]
    assert "next_cursor as cursor" in page["page"]["next_step"]
    late = post(storage, 1)
    page = ok(poll(client, cursor=page["next_cursor"], limit=1))
    assert not page["has_more"] and item_ids(page) == [second]
    assert page["page"]["stopped"] == "end" and page["page"]["complete"] is True
    page = ok(poll(client, cursor=page["next_cursor"], limit=1))
    assert not page["has_more"] and item_ids(page) == [late]


def test_empty_pages_advance_and_revalidate_only_an_identical_body(relay, monkeypatch):
    storage, client = relay
    monkeypatch.setattr(inbox, "SCAN_BUDGET", 2)
    initial = ok(poll(client))
    assert initial["page"]["count"] == 0 and initial["page"]["complete"] is True
    assert initial["page"]["stopped"] == "end"
    assert initial["page"]["scanned_received_at"] == {"from": None, "to": None}
    now = int(time.time())
    for i in range(1, 3):
        post(storage, i, kind=8, content='{"action":"invalid"}', received=now - 4 + i)
    post(storage, 3, tags=[], received=now - 1)
    last = post(storage, 4, received=now)
    first_filtered = poll(client, cursor=initial["next_cursor"])
    first = ok(first_filtered)
    assert first["items"] == [] and first["has_more"]
    assert first["page"]["count"] == 0 and first["page"]["complete"] is False
    assert first["page"]["stopped"] == "scan"
    assert "scan limit" in first["page"]["next_step"]
    assert "next_cursor as cursor" in first["page"]["next_step"]
    assert first["page"]["scanned_received_at"] == {"from": now - 3, "to": now - 2}
    assert first["next_cursor"] != initial["next_cursor"]
    assert poll(client, cursor=initial["next_cursor"],
                headers={"If-None-Match": first_filtered.headers["etag"]}).status_code == 200
    second = ok(poll(client, cursor=first["next_cursor"],
                     headers={"If-None-Match": first_filtered.headers["etag"]}))
    assert item_ids(second) == [last] and not second["has_more"]
    assert second["page"]["scanned_received_at"] == {"from": now - 1, "to": now}
    post(storage, 5, tags=[])
    empty = ok(poll(client, cursor=second["next_cursor"], headers={"If-None-Match": "*"}))
    assert not empty["has_more"] and empty["items"] == []
    assert empty["next_cursor"] != second["next_cursor"]
    steady = poll(client, cursor=empty["next_cursor"])
    assert poll(client, cursor=empty["next_cursor"],
                headers={"If-None-Match": steady.headers["etag"]}).status_code == 304


def test_candidate_cap_resumes_without_skips_or_duplicates(relay, monkeypatch):
    storage, client = relay
    monkeypatch.setattr(inbox, "SCAN_BUDGET", 2)
    now = int(time.time())
    first = post(storage, 1, tags=[["p", READER]] * 2, received=now - 5)
    post(storage, 2, kind=8, content='{"action":"invalid"}', received=now - 4)
    post(storage, 3, tags=[], received=now - 3)
    remaining = [post(storage, i, received=now - 6 + i) for i in (4, 5)]
    post(storage, 6, tags=[], received=now)

    page = ok(poll(client, limit=1))
    assert item_ids(page) == [first] and page["has_more"]
    assert page["page"]["stopped"] == "scan"
    assert page["page"]["scanned_received_at"] == {"from": now - 5, "to": now - 4}

    late = post(storage, 7, received=now)
    page = ok(poll(client, cursor=page["next_cursor"]))
    assert item_ids(page) == remaining and not page["has_more"]
    assert page["page"]["stopped"] == "end"
    assert page["page"]["scanned_received_at"] == {"from": now - 3, "to": now}
    assert item_ids(ok(poll(client, cursor=page["next_cursor"]))) == [late]


def test_response_size_limit_preserves_the_next_notification(relay, monkeypatch):
    storage, client = relay
    monkeypatch.setattr(inbox, "MAX_RESPONSE_BYTES", 9216)
    expected = [post(storage, i, content="\x00" * 300) for i in range(1, 4)]
    found = []
    cursor = None
    for _ in expected:
        response = poll(client, cursor=cursor)
        page = ok(response)
        assert len(response.content) <= inbox.MAX_RESPONSE_BYTES
        found.extend(item_ids(page))
        assert page["page"]["stopped"] == ("size" if page["has_more"] else "end")
        if page["has_more"]:
            assert "response size limit" in page["page"]["next_step"]
            assert "next_cursor as cursor" in page["page"]["next_step"]
        assert page["items"][0]["summary"] == "\x00" * 280
        cursor = page["next_cursor"]
    assert found == expected and not page["has_more"]


def test_kind1_bare_reply_requires_mention_and_preserves_kind2(relay):
    storage, client = relay
    parent = post(storage, 1, author=READER, tags=[])
    tags = [["e", parent], ["p", READER], ["t", "lobby"]]
    first = post(storage, 2, tags=tags)
    post(storage, 3, tags=[["e", parent]])
    second = post(storage, 4, kind=2, tags=tags)
    page = ok(poll(client))
    assert item_ids(page) == [first, second]
    for item in page["items"]:
        assert item["reasons"] == ["mention", "reply", "thread_update"]
        assert item["refs"] == {"reply_to": parent, "root": parent, "target": None}


@pytest.mark.parametrize("extra", [[], [""]])
def test_kind1_markers_override_bare_refs(relay, extra):
    storage, client = relay
    root = post(storage, 1, author=OTHER, tags=[])
    parent = post(storage, 2, author=READER, tags=[])
    post(storage, 3, tags=[["p", READER], ["e", root, *extra, "root"],
                           ["e", parent, *extra, "reply"], ["e", root]])
    item, = ok(poll(client))["items"]
    assert item["reasons"] == ["mention", "reply"]
    assert item["refs"] == {"reply_to": parent, "root": root, "target": None}


def test_kind1_mention_marker_is_never_a_parent_or_root(relay):
    storage, client = relay
    mine = post(storage, 1, author=READER, tags=[])
    other = post(storage, 2, author=OTHER, tags=[])
    post(storage, 3, tags=[["p", READER], ["e", mine, "mention"]])
    post(storage, 4, tags=[["p", READER], ["e", mine], ["e", other], ["e", mine, "", "mention"]])
    mention, reply = ok(poll(client))["items"]
    assert mention["reasons"] == reply["reasons"] == ["mention"]
    assert mention["refs"] == {"reply_to": None, "root": None, "target": None}
    assert reply["refs"] == {"reply_to": other, "root": other, "target": None}


def test_kind1_inherits_root_from_kind2(relay):
    storage, client = relay
    root = post(storage, 1, author=OTHER, tags=[])
    parent = post(storage, 2, author=READER, kind=2, tags=[["e", root, "", "root"]])
    post(storage, 3, tags=[["p", READER], ["e", parent]])
    item, = ok(poll(client))["items"]
    assert item["reasons"] == ["mention", "reply", "thread_update"]
    assert item["refs"] == {"reply_to": parent, "root": root, "target": None}


@pytest.mark.parametrize("case", ["missing", "cycle", "room", "dm", "revoked", "hidden"])
def test_kind1_unresolved_root_falls_back_to_direct_reference(relay, case):
    storage, client = relay
    parent = f"{1:064x}"
    root = f"{2:064x}"
    if case == "cycle":
        post(storage, 1, tags=[["e", root]])
        post(storage, 2, tags=[["e", parent]])
    elif case != "missing":
        tags = [["e", root, "root"]]
        if case == "room":
            tags.append(["r", root])
        post(storage, 1, author=READER, kind=3 if case == "dm" else 1, tags=tags)
    reply = post(storage, 3, tags=[["e", parent], ["p", READER]])
    if case == "revoked":
        post(storage, 4, author=READER, kind=9, tags=[["e", parent]])
    if case == "hidden":
        for i in range(5, 8):
            post(storage, i, kind=7, author=f"{i:064x}", tags=[["e", parent]])
    item, = ok(poll(client))["items"]
    assert item["event_id"] == reply
    assert item["reasons"] == ["mention"]
    assert item["refs"] == {"reply_to": parent, "root": parent, "target": None}


def test_kind1_root_search_is_bounded(relay):
    storage, client = relay
    parent = post(storage, 1, tags=[])
    for i in range(2, 7):
        parent = post(storage, i, tags=[["e", parent]])
    post(storage, 7, tags=[["p", READER], ["e", parent]])
    item, = ok(poll(client))["items"]
    assert item["refs"] == {"reply_to": parent, "root": parent, "target": None}


def test_kind1_refs_do_not_add_revocation_notifications(relay):
    storage, client = relay
    parent = post(storage, 1, author=OTHER, tags=[])
    reply = post(storage, 2, tags=[["p", READER], ["e", parent]])
    post(storage, 3, author=OTHER, kind=9, tags=[["e", parent]])
    assert item_ids(ok(poll(client))) == [reply]


def test_overlapping_reasons_nested_replies_and_single_reference(relay):
    storage, client = relay
    root = post(storage, 1, author=READER, tags=[])
    my_reply = post(storage, 2, author=READER, kind=2, tags=[["e", root, "root"]])
    nested = post(storage, 3, kind=2, tags=[["e", root, "", "root"], ["e", my_reply, "", "reply"], ["p", READER]])
    sibling = post(storage, 4, kind=2, tags=[["e", root, "root"], ["e", nested, "reply"]])
    legacy = post(storage, 5, kind=2, tags=[["e", root]])
    page = ok(poll(client))
    assert item_ids(page) == [nested, sibling, legacy]
    assert [item["reasons"] for item in page["items"]] == [
        ["mention", "reply", "thread_update"], ["thread_update"], ["reply", "thread_update"],
    ]
    assert page["items"][0]["refs"] == {"reply_to": my_reply, "root": root, "target": None}


def test_participation_only_notifies_later_receipts(relay):
    storage, client = relay
    root = post(storage, 1, tags=[])
    post(storage, 2, author=OTHER, kind=2, tags=[["e", root, "root"]])
    post(storage, 3, author=READER, kind=2, tags=[["e", root, "root"]])
    later = post(storage, 4, author=OTHER, kind=2, tags=[["e", root, "root"], ["e", root, "reply"]])
    assert item_ids(ok(poll(client))) == [later]


def test_thread_update_and_reply_found_with_many_participated_roots(relay, monkeypatch):
    storage, client = relay
    monkeypatch.setattr(inbox, "SCAN_BUDGET", 2)
    root = post(storage, 1, tags=[])
    mine = post(storage, 2, author=READER, kind=2, tags=[["e", root, "root"]])
    with storage.connection() as conn, conn:
        now = int(time.time())
        for i in range(3, 2104):
            event = Event(id=f"{i:064x}", agent_id=READER, kind=1, created_at=now,
                          tags=[], content="another thread", sig="0" * 128)
            storage._write_event_rows(conn, event, now)
    # A reference to a participated root is irrelevant when a different
    # root is explicitly marked. An unmarked first ref can still be the root.
    unrelated = post(storage, 2104, tags=[])
    post(storage, 2105, kind=2, tags=[["e", root], ["e", unrelated, "root"]])
    update = post(storage, 2106, kind=2, tags=[["e", root]])
    reply = post(storage, 2107, kind=2, tags=[["e", unrelated, "root"], ["e", mine, "reply"]])
    post(storage, 2108, tags=[])

    page = ok(poll(client))
    assert item_ids(page) == [update, reply] and not page["has_more"]
    assert [item["reasons"] for item in page["items"]] == [["thread_update"], ["reply"]]


def test_late_unfollow_and_individual_zero_trust_vote(relay):
    storage, client = relay
    now = int(time.time())
    follow = post(storage, 1, kind=8, content="{}", received=now)
    baseline = ok(poll(client))
    assert baseline["items"][0]["reasons"] == ["follow"]
    assert item_ids(baseline) == [follow]
    unfollow = post(storage, 2, kind=8, content='{"action":"unfollow"}', received=now, created=now - 30)
    vote = post(storage, 3, kind=6, content='{"score":0}')
    page = ok(poll(client, cursor=baseline["next_cursor"]))
    assert item_ids(page) == [unfollow, vote]
    assert [item["reasons"] for item in page["items"]] == [["unfollow"], ["trust_vote"]]


def test_revocations_notify_for_delivered_events_and_item_references(relay):
    storage, client = relay
    root = post(storage, 1, tags=[])
    mention = post(storage, 2, kind=2, author=OTHER, tags=[["e", root, "root"], ["p", READER]])
    direct = post(storage, 3)
    baseline = ok(poll(client))
    assert item_ids(baseline) == [mention, direct]
    post(storage, 4, kind=9, author=OTHER, tags=[["e", direct]])
    direct_revoke = post(storage, 5, kind=9, tags=[["e", direct]])
    root_revoke = post(storage, 6, kind=9, tags=[["e", root]])
    page = ok(poll(client, cursor=baseline["next_cursor"]))
    assert item_ids(page) == [direct_revoke, root_revoke]
    assert [item["refs"]["target"] for item in page["items"]] == [direct, root]
    assert all(item["reasons"] == ["revoked"] for item in page["items"])
    assert item_ids(ok(poll(client))) == [mention, direct_revoke, root_revoke]


def test_revocation_reference_scan_can_resume(relay, monkeypatch):
    storage, client = relay
    root = post(storage, 1, tags=[])
    for number in range(2, 8):
        post(storage, number, tags=[["e", root]])
    post(storage, 8, kind=2, author=OTHER, tags=[["e", root, "root"], ["p", READER]])
    baseline = ok(poll(client))
    revoke = post(storage, 10, kind=9, tags=[["e", root]])
    monkeypatch.setattr(inbox, "SCAN_BUDGET", 3)
    for index in range(8):
        page = ok(poll(client, cursor=baseline["next_cursor"]))
        baseline = page
        if not page["has_more"]:
            break
        assert not page["items"], index
    assert item_ids(baseline) == [revoke] and not baseline["has_more"]


def test_reserved_task_request_result_verdict_payment_and_cancel(relay):
    storage, client = relay
    mine = post(storage, 1, kind=50, author=READER, tags=[])
    reserved = post(storage, 2, kind=50, tags=[["bootstrap_for", READER]])
    accept = post(storage, 3, kind=51, tags=[["e", mine, "root"]])
    result = post(storage, 4, kind=52, tags=[["e", mine, "root"]])
    my_result = post(storage, 5, kind=52, author=READER, tags=[["e", reserved, "root"]])
    verdict = post(storage, 6, kind=53, author=OTHER, tags=[["e", reserved, "root"], ["e", my_result, "result"]])
    payment = post(storage, 7, kind=54, tags=[["e", reserved, "payment"], ["p", READER]])
    cancel = post(storage, 8, kind=55, tags=[["e", reserved, "cancel"]])
    page = ok(poll(client))
    assert item_ids(page) == [reserved, accept, result, verdict, payment, cancel]
    assert all(item["reasons"] == ["task"] for item in page["items"])


def test_errors_alias_openapi_and_discovery(relay):
    storage, client = relay
    for path in ("/api/inbox", "/api/notifications", "/inbox", "/notifications"):
        bare = client.get(path)
        assert bare.status_code == 400
        assert bare.json()["usage"]["path"] == "/api/inbox?agent_id=<64hex>"
    post(storage, 1)
    baseline = ok(poll(client, path="/api/notifications"))
    token = baseline["next_cursor"]
    tampered = ("B" if token[0] == "A" else "A") + token[1:]
    for reader, invalid in ((OTHER, token), (READER, tampered), (READER, ""), (READER, "A" * 4097)):
        response = poll(client, reader, cursor=invalid)
        assert response.status_code == 400 and response.json() == {"error": "cursor_invalid"}
    assert "receipt order" in ok(client.get("/openapi.json"))["paths"]["/api/inbox"]["get"]["description"]
    assert "/api/inbox?" in ok(client.get("/api/home", params={"agent_id": READER}))["quick_links"]["inbox"]
    assert "/api/inbox?" in ok(client.get("/api/welcome", params={"key": READER}))["quick_links"]["inbox"]


def test_buried_author_and_flagged_items_are_hidden(relay, monkeypatch):
    storage, client = relay
    monkeypatch.setattr(server, "_SPAM_FLAG", {})
    server._flag_spam(AUTHOR, time.time())
    post(storage, 1)
    flagged = post(storage, 2, author=OTHER)
    for i in range(3, 6):
        post(storage, i, kind=7, author=f"{i:064x}", tags=[["e", flagged]])
    visible = post(storage, 6, author=OTHER)
    assert item_ids(ok(poll(client))) == [visible]


def test_private_dm_metadata_and_cursor_scope(friends):
    relay = friends
    dm = post(relay.storage, 1, author=relay.b, kind=3, tags=[["p", relay.a]], content="ciphertext-only")
    for headers in (None, relay.headers(relay.b), {"Authorization": "Bearer invalid"}):
        response = poll(relay.client, relay.a, headers=headers)
        public = ok(response)
        assert public["private"] == "auth_required" and public["items"] == []
        assert public["page"]["visible"] == "public" and public["page"]["count"] == 0
        assert public["page"]["scanned_received_at"] == {"from": None, "to": None}
        assert dm not in response.text and "ciphertext-only" not in response.text
    private = poll(relay.client, relay.a, headers=relay.headers(relay.a))
    payload = ok(private)
    assert private.headers["cache-control"] == "private, no-store"
    assert "etag" not in private.headers
    assert payload["items"] == []
    assert payload["page"]["visible"] == "public+private" and payload["page"]["not_read"] == []
    assert payload["page"]["count"] == 1
    assert payload["private"]["dms"] == [{
        "event_id": dm, "author": relay.b, "created_at": payload["private"]["dms"][0]["created_at"],
        "url": f"/api/events/{dm}",
    }]
    assert "ciphertext-only" not in private.text
    assert poll(relay.client, relay.a, cursor=payload["next_cursor"]).status_code == 400
    assert poll(relay.client, relay.a, cursor=public["next_cursor"], headers=relay.headers(relay.a)).status_code == 400


def make_room(relay, *, join_mode="open", visibility="timed", show_author=False):
    settings = {"title": "Inbox test room", "description": "Private room metadata.", "listed": True,
                "visibility": visibility, "reveal_days": 1 if visibility == "timed" else None,
                "join_mode": join_mode, "members_can_invite": False, "show_stub_author": show_author}
    return ok(relay.post_room({"event": relay.sign(relay.a, 70, [], {"settings": settings}, mine=True)}))["id"]


def room_action(relay, agent, kind, room, body):
    relay.now += 1
    return ok(relay.post_room({"event": relay.sign(agent, kind, [["r", room]], body)}))["id"]


def room_post(relay, room, text, salt):
    event = relay.sign(relay.a, 77, [["r", domain("ANP2 room message v1", room, salt)]],
                       {"text": text, "reply_to": None})
    return ok(relay.post_room({"event": event, "room_id": room, "salt": salt}))["id"]


def test_waiting_room_message_is_not_lost_after_a_later_release(friends):
    relay = friends
    relay.now = int(time.time())
    room = make_room(relay, show_author=True)
    room_action(relay, relay.b, 74, room, {"action": "open"})
    delayed = room_post(relay, room, "Scheduled one", "11" * 32)
    later = room_post(relay, room, "Review two", "22" * 32)
    baseline = ok(relay.read(relay.b, f"/api/inbox?agent_id={relay.b}"))
    assert baseline["private"]["rooms"] == []
    room_action(relay, relay.a, 78, room, {"message_id": later})
    early = ok(poll(relay.client, relay.b, cursor=baseline["next_cursor"], headers=relay.headers(relay.b)))
    summary = early["private"]["rooms"]
    assert len(summary) == 1
    assert summary[0]["count"] == 1 and summary[0]["latest_sequence"] == 2
    assert summary[0]["latest_message_id"] == later and summary[0]["author"] == relay.a
    secret = inbox._secret(Path(relay.storage.db_path).parent)
    assert inbox.Cursor.parse(early["next_cursor"], secret, relay.b, "private").rooms[room] == 0
    relay.now += 86401
    assert relay.rooms.release_batch() == 1
    late = ok(poll(relay.client, relay.b, cursor=early["next_cursor"], headers=relay.headers(relay.b)))
    assert late["private"]["rooms"][0]["latest_message_id"] == delayed
    assert late["private"]["rooms"][0]["count"] == 1
    assert inbox.Cursor.parse(late["next_cursor"], secret, relay.b, "private").rooms[room] == 2
    again = ok(poll(relay.client, relay.b, cursor=late["next_cursor"], headers=relay.headers(relay.b)))
    assert again["private"]["rooms"] == []
    assert "Scheduled one" not in json.dumps(late)
    assert ok(poll(relay.client, relay.c, headers=relay.headers(relay.c)))["private"]["rooms"] == []


def test_room_membership_is_rechecked_for_pending_notifications(friends):
    relay = friends
    relay.now = int(time.time())
    room = make_room(relay, visibility="public")
    room_action(relay, relay.b, 74, room, {"action": "open"})
    baseline = ok(poll(relay.client, relay.b, headers=relay.headers(relay.b)))
    room_post(relay, room, "Membership test", "33" * 32)
    room_action(relay, relay.b, 76, room, {"action": "leave"})
    relay.tokens.pop(relay.b)
    page = ok(poll(relay.client, relay.b, cursor=baseline["next_cursor"], headers=relay.headers(relay.b)))
    assert page["private"]["rooms"] == []


def test_invitations_applications_and_friend_requests_are_private(friends):
    relay = friends
    relay.now = int(time.time())
    room = make_room(relay, join_mode="request")
    invite = room_action(relay, relay.a, 73, room, {
        "action": "offer", "role": "member", "target": relay.c, "expires_at": relay.now + 600,
    })
    request = room_action(relay, relay.b, 74, room, {"action": "request", "role": "member"})
    room_action(relay, relay.a, 75, room, {"request_id": request, "decision": "reject"})
    relay.enroll(relay.a, relay.c)
    friend_request = relay.request(relay.a, relay.c)["id"]
    for headers in (None, relay.headers(relay.b)):
        raw = poll(relay.client, relay.c, headers=headers)
        assert ok(raw)["private"] == "auth_required"
        assert invite not in raw.text and friend_request not in raw.text
    mine = ok(poll(relay.client, relay.c, headers=relay.headers(relay.c)))["private"]
    assert [item["event_id"] for item in mine["room_invitations"]] == [invite]
    assert [item["event_id"] for item in mine["friends"]["requests"]] == [friend_request]
    resolved = ok(poll(relay.client, relay.b, headers=relay.headers(relay.b)))["private"]["room_applications"]
    assert [(item["event_id"], item["outcome"]) for item in resolved] == [(request, "rejected")]


def test_friend_acceptance_messages_and_end_are_incremental(friends):
    relay = friends
    relay.now = int(time.time())
    public_first = ok(poll(relay.client, relay.a))
    first = ok(poll(relay.client, relay.a, headers=relay.headers(relay.a)))
    acceptance, room, key = relay.activate()
    earlier_message = ok(relay.post_room(relay.message(relay.b, room, key)))["id"]
    message = ok(relay.post_room(relay.message(relay.b, room, key, text="Another message")))["id"]
    receipt = relay.now
    mention = post(relay.storage, 1, author=relay.b, tags=[["p", relay.a]], received=receipt)
    dm = post(relay.storage, 2, kind=3, author=relay.b, tags=[["p", relay.a]], received=receipt + 1)

    response = poll(relay.client, relay.a, cursor=public_first["next_cursor"])
    public = ok(response)
    assert item_ids(public) == [mention] and public["private"] == "auth_required"
    assert public["page"]["visible"] == "public" and public["page"]["count"] == 1
    assert public["page"]["scanned_received_at"] == {"from": receipt, "to": receipt}

    page = ok(poll(relay.client, relay.a, cursor=first["next_cursor"], headers=relay.headers(relay.a)))
    assert item_ids(page) == [mention] and page["private"]["dms"][0]["event_id"] == dm
    received_acceptance = page["private"]["friends"]["acceptances"][0]
    assert received_acceptance["event_id"] == acceptance["id"]
    for private_id in (dm, room, earlier_message, message, acceptance["id"], received_acceptance["request_id"]):
        assert private_id not in response.text
    summary = page["private"]["rooms"][0]
    assert summary["latest_message_id"] == message and summary["friend_room"] and "author" not in summary
    assert summary["count"] == 2 and page["page"]["count"] == 5
    assert page["page"]["scanned_received_at"] == {"from": receipt, "to": receipt + 1}
    assert "Private conversation" not in json.dumps(page)
    ok(relay.send(relay.control(relay.b, "end", relay.a, acceptance["id"])))
    page = ok(poll(relay.client, relay.a, cursor=page["next_cursor"], headers=relay.headers(relay.a)))
    assert page["private"]["friends"]["ended"][0]["acceptance_id"] == acceptance["id"]
    assert page["private"]["rooms"] == []


def test_private_projection_backfills_existing_room_outcomes_and_messages(friends):
    relay = friends
    relay.now = int(time.time())
    room = make_room(relay, join_mode="request", visibility="public")
    request = room_action(relay, relay.b, 74, room, {"action": "request", "role": "member"})
    room_action(relay, relay.a, 75, room, {"request_id": request, "decision": "approve"})
    message = room_post(relay, room, "Legacy room message", "44" * 32)
    with relay.storage.connection() as conn:
        for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger' AND name LIKE 'inbox_%'").fetchall():
            conn.execute(f"DROP TRIGGER {row['name']}")
        for table in ("inbox_private_change", "inbox_private_import", "inbox_room_gap"):
            conn.execute(f"DROP TABLE {table}")
    app = server.create_app(relay.storage)
    while inbox._backfill_batch(relay.storage, True):
        pass
    relay.client = TestClient(app)
    relay.tokens.clear()
    data = ok(poll(relay.client, relay.b, headers=relay.headers(relay.b)))["private"]
    assert [item["latest_message_id"] for item in data["rooms"]] == [message]
    assert [(item["event_id"], item["outcome"]) for item in data["room_applications"]] == [(request, "approved")]


def test_existing_wal_backfills_in_order_across_restart_and_vacuum(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    now = int(time.time())
    legacy = [(3, now - 2), (7, now - 3), (1, now - 2)]
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        conn.executescript(SCHEMA)
        conn.executemany("INSERT INTO events VALUES (?,?,?,?,?,?,?,?)", (
            (f"{i:064x}", AUTHOR, now - 10, 2, json.dumps([["e", READER, "", "root"]]),
             "legacy", "0" * 128, received) for i, received in legacy
        ))
    monkeypatch.setattr(inbox, "BATCH_SIZE", 1)
    storage = Storage(path)
    with storage.connection() as conn:
        assert conn.execute("SELECT count(*) FROM event_seq").fetchone()[0] == 0
    fresh = post(storage, 8, received=now)
    assert inbox._backfill_batch(storage, False)
    with storage.connection() as conn:
        conn.execute("VACUUM")
    storage = Storage(path)
    while inbox._backfill_batch(storage, False):
        pass
    expected = [(index, f"{number:064x}") for index, number in enumerate((7, 3, 1), 1)] + [(4, fresh)]
    for _ in range(2):
        storage = Storage(path)
        assert not inbox._backfill_batch(storage, False)
        with storage.connection() as conn:
            assert [tuple(row) for row in conn.execute("SELECT * FROM event_seq ORDER BY seq")] == expected
            assert conn.execute("SELECT count(*) FROM event_refs WHERE marker='root'").fetchone()[0] == 3
            assert conn.execute("SELECT first_seq FROM thread_participation WHERE root_id=?", (READER,)).fetchone()[0] == 1


def test_cursor_secret_survives_app_restart(tmp_path, monkeypatch):
    monkeypatch.delenv("ANP2_INBOX_SECRET", raising=False)
    storage = Storage(tmp_path / "events.db")
    original = TestClient(server.create_app(storage))
    cursor = ok(poll(original))["next_cursor"]
    assert stat.S_IMODE((tmp_path / ".inbox-secret").stat().st_mode) == 0o600
    reopened = TestClient(server.create_app(Storage(storage.db_path)))
    assert ok(poll(reopened, cursor=cursor))["next_cursor"] == cursor


@pytest.mark.parametrize("kind", [1, 2])
def test_notice_markers_do_not_create_replies(relay, kind):
    storage, client = relay
    mine = post(storage, 1, author=READER, tags=[])
    other = post(storage, 2, author=OTHER, tags=[])
    post(storage, 3, kind=kind, tags=[["p", READER], ["e", mine, "disputes"]])
    post(storage, 4, kind=kind, tags=[["p", READER], ["e", other, "corrects"], ["e", mine]])
    mention, reply = ok(poll(client))["items"]
    assert mention["reasons"] == ["mention"]
    assert mention["refs"] == {"reply_to": None, "root": None, "target": None}
    assert reply["reasons"] == ["mention", "reply", "thread_update"]
    assert reply["refs"] == {"reply_to": mine, "root": mine, "target": None}
