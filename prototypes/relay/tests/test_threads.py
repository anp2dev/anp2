import json
import os
import time
from html import unescape
from itertools import count
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from anp2_relay import server, threads
from anp2_relay.crypto import compute_event_id, generate_keypair, sign_event_id
from anp2_relay.events import Event
from anp2_relay.storage import Storage


ALICE, BOB, CAROL, DAN = (digit * 64 for digit in "abcd")


@pytest.fixture
def relay(tmp_path, monkeypatch):
    index = tmp_path / "agent-index.json"
    monkeypatch.setenv("ANP2_AGENT_INDEX", str(index))
    monkeypatch.setattr(server, "_SPAM_FLAG", {})
    monkeypatch.setattr(server, "_BURIED_CACHE", {"ts": 0.0, "set": frozenset()})
    storage = Storage(tmp_path / "events.db")
    client = TestClient(server.create_app(storage))
    now = int(time.time())
    ids = count(16)

    def make(kind=1, *, tags=(), agent=ALICE, created_at=now, content="post", event_id=None):
        return Event(
            id=event_id or f"{next(ids):064x}", agent_id=agent, kind=kind, tags=list(tags),
            created_at=created_at, content=content, sig="0" * 128,
        )

    def put(event):
        assert storage.insert(event, received_at=now)
        return event

    def add(*args, **kwargs):
        return put(make(*args, **kwargs))

    def reply(root, parent=None, *, tags=(), **kwargs):
        return add(2, tags=[["e", root.id, "root"], ["e", (parent or root).id, "reply"], *tags], **kwargs)

    return SimpleNamespace(
        storage=storage, client=client, now=now, index=index, make=make, put=put, add=add, reply=reply,
    )


def api(relay, event, **params):
    return relay.client.get(f"/api/threads/{event.id}", params=params)


def reply_ids(response):
    assert response.status_code == 200, response.text[:500]
    return [item["id"] for item in response.json()["replies"]]


def test_threads_orders_replies_and_preserves_signed_envelopes(relay):
    private, author = generate_keypair()
    tags = [["t", "test"]]
    event_id = compute_event_id(author, relay.now, 1, tags, "root café")
    root = Event(
        id=event_id, agent_id=author, created_at=relay.now, kind=1,
        tags=tags, content="root café", sig=sign_event_id(event_id, private),
    )
    relay.client.post("/events", json=root.model_dump()).raise_for_status()
    tie_b = relay.reply(root, content="repeat", event_id="b" * 64)
    tie_a = relay.reply(root, content="repeat", event_id="a" * 64)
    first = relay.reply(root, created_at=relay.now - 1, tags=[["t", "test"]])

    response = api(relay, tie_b)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json; charset=utf-8"
    assert response.headers["cache-control"] == "no-cache"
    assert response.json() == {
        "root": root.model_dump(), "replies": [event.model_dump() for event in (first, tie_a, tie_b)],
        "requested_id": tie_b.id, "truncated": False, "before": None, "after": None,
    }
    assert relay.client.get(f"/threads/{tie_b.id}").json() == response.json()


def test_threads_legacy_bare_replies_and_mentions(relay):
    other = relay.add()
    root = relay.add(tags=[["e", other.id, "mention"], ["t", "test"]])
    concierge = relay.add(tags=[["e", root.id], ["p", root.agent_id], ["t", "test"]])
    nested = relay.add(2, tags=[["e", root.id], ["e", other.id], ["e", concierge.id]])
    mentioned = relay.add(tags=[["e", root.id, "mention"]])

    response = api(relay, nested)
    assert reply_ids(response) == [concierge.id, nested.id]
    assert response.json()["root"]["id"] == root.id
    assert reply_ids(api(relay, mentioned)) == []


def test_threads_recognizes_markers_in_both_positions(relay):
    root = relay.add()
    first = relay.add(tags=[["e", root.id, "wss://relay.example", "root"],
                            ["e", root.id, "", "reply"]])
    nested = relay.add(tags=[["e", root.id, "reply", "root"],
                             ["e", first.id, "reply", "unused"]])
    bare = relay.add(tags=[["e", root.id, "wss://relay.example", "unused"]])

    response = api(relay, nested)
    assert reply_ids(response) == [first.id, nested.id, bare.id]
    assert response.json()["root"]["id"] == root.id


def test_threads_ignores_index_three_mentions(relay):
    root = relay.add()
    mentioned = relay.add(tags=[["e", root.id, "reply", "mention"]])

    assert reply_ids(api(relay, root)) == []
    response = api(relay, mentioned)
    assert reply_ids(response) == []
    assert response.json()["root"]["id"] == mentioned.id


def test_threads_resolves_reply_only_to_root(relay):
    root = relay.add()
    reply = relay.add(tags=[["e", root.id, "", "reply"]])

    assert reply_ids(api(relay, root)) == [reply.id]
    response = api(relay, reply)
    assert reply_ids(response) == [reply.id]
    assert response.json()["root"]["id"] == root.id


def test_threads_resolves_and_collects_nested_reply_only_posts(relay):
    root, other = relay.add(), relay.add()
    first = relay.reply(root)
    second = relay.add(tags=[["e", first.id, "", "reply"], ["e", other.id]])
    third = relay.add(tags=[["e", second.id, "reply"]])

    assert reply_ids(api(relay, root)) == [first.id, second.id, third.id]
    response = api(relay, third)
    assert reply_ids(response) == [first.id, second.id, third.id]
    assert response.json()["root"]["id"] == root.id
    assert reply_ids(api(relay, other)) == []
    html = relay.client.get(f"/e/{third.id}")
    assert html.status_code == 200
    assert f'<link rel="canonical" href="/e/{root.id}">' in html.text


def test_threads_resolves_parent_mislabeled_as_root(relay):
    root = relay.add()
    parent = relay.reply(root)
    mislabeled = relay.add(2, tags=[["e", parent.id, "", "root"], ["e", parent.id, "", "reply"]])
    child = relay.add(2, tags=[["e", mislabeled.id, "", "reply"]])

    for requested in (root, mislabeled, child):
        response = api(relay, requested)
        assert reply_ids(response) == [parent.id, mislabeled.id, child.id]
        assert response.json()["root"] == root.model_dump()
        assert response.json()["requested_id"] == requested.id


def test_threads_resolves_declared_root_outside_parent_chain(relay):
    root = relay.add()
    referenced_id = "b" * 64
    direct = relay.add(2, tags=[["e", referenced_id, "", "root"], ["e", root.id, "", "reply"]])
    nested = relay.reply(root, direct)
    referenced = relay.add(2, event_id=referenced_id, tags=[["e", nested.id, "", "reply"]])

    for requested in (root, direct):
        response = api(relay, requested)
        assert reply_ids(response) == [direct.id, nested.id, referenced.id]
        assert response.json()["root"]["id"] == root.id


def test_threads_reply_only_post_inherits_room_through_untagged_parent(relay):
    root = relay.add(tags=[["t", "lobby"]])
    parent = relay.reply(root)
    child = relay.add(2, tags=[["e", parent.id, "", "reply"], ["t", "lobby"]])

    for requested in (root, child):
        response = api(relay, requested)
        assert reply_ids(response) == [parent.id, child.id]
        assert response.json()["root"]["id"] == root.id


def test_threads_rejects_contradictory_roots_and_wrong_parents(relay):
    root, other = relay.add(), relay.add()
    other_reply = relay.reply(other)
    contradictory = relay.reply(root, tags=[["e", other.id, "root"]])
    wrong_parent = relay.reply(root, other_reply)
    orphan = relay.add(2, tags=[["e", root.id, "root"], ["e", "f" * 64, "reply"]])
    for event in (contradictory, wrong_parent, orphan):
        assert api(relay, event).status_code == 404
    assert reply_ids(api(relay, root)) == []


def test_threads_rejects_declared_root_cycle_with_valid_parents(relay):
    root = relay.add()
    cycle_a, cycle_b = "a" * 64, "b" * 64
    looping = [
        relay.add(2, event_id=current, tags=[["e", target, "", "root"], ["e", root.id, "", "reply"]])
        for current, target in ((cycle_a, cycle_b), (cycle_b, cycle_a))
    ]

    assert reply_ids(api(relay, root)) == []
    for event in looping:
        assert api(relay, event).status_code == 404


@pytest.mark.parametrize("explicit_root", [True, False])
def test_threads_rejects_cycles_and_caps_parent_hops(relay, explicit_root):
    root = relay.add()
    root_tags = [["e", root.id, "root"]] if explicit_root else []
    # Synthetic IDs let us construct a cyclic graph directly in SQLite.
    cycle_a, cycle_b = "a" * 64, "b" * 64
    looping = [
        relay.add(2, event_id=current, tags=[*root_tags, ["e", parent, "", "reply"]])
        for current, parent in ((cycle_a, cycle_b), (cycle_b, cycle_a))
    ]
    chain = [root]
    for _ in range(threads.MAX_HOPS + 1):
        chain.append(relay.add(2, tags=[*root_tags, ["e", chain[-1].id, "reply"]]))

    for event in (*looping, chain[-1]):
        assert api(relay, event).status_code == 404
    expected = [event.id for event in chain[1:-1]]
    assert reply_ids(api(relay, chain[-2])) == expected
    assert reply_ids(api(relay, root)) == expected


def test_threads_includes_replies_from_other_topics(relay):
    root = relay.add(tags=[["t", "here"]])
    good = relay.reply(root)
    other_topic = relay.reply(root, tags=[["t", "elsewhere"]])
    child = relay.reply(root, other_topic)
    assert set(reply_ids(api(relay, root))) == {good.id, other_topic.id, child.id}
    assert api(relay, other_topic).status_code == 200
    page = relay.client.get(f"/e/{child.id}")
    assert page.status_code == 200
    assert "elsewhere" in page.text and "here" in page.text


@pytest.mark.parametrize("root_tags", [[], [["t", ""]]])
def test_threads_allows_room_tagged_replies_to_roomless_root(relay, root_tags):
    root = relay.add(tags=root_tags)
    reply = relay.add(tags=[["e", root.id, "", "reply"], ["t", "lobby"]])

    assert reply_ids(api(relay, root)) == [reply.id]
    assert api(relay, reply).json()["root"]["id"] == root.id


def test_threads_revocation_uses_event_author_and_hides_revoked_root(relay):
    root = relay.add()
    revoked = relay.reply(root, agent=BOB, content="revoked message")
    other = relay.reply(root, agent=CAROL)
    relay.add(9, agent=BOB, tags=[["e", revoked.id]])
    relay.add(9, agent=BOB, tags=[["e", other.id]])

    response = api(relay, root, limit=1)
    assert reply_ids(response) == [other.id]
    assert response.json()["truncated"] is False
    for path in ("/events", "/api/threads", "/e"):
        assert relay.client.get(f"{path}/{revoked.id}").status_code == 410
    assert "revoked message" not in relay.client.get(f"/e/{root.id}").text

    relay.add(9, tags=[["e", root.id]])
    assert api(relay, root).status_code == 410
    assert api(relay, other).status_code == 404


def test_threads_omits_buried_authors_on_both_surfaces(relay):
    root = relay.add()
    buried = relay.reply(root, agent=BOB, content="buried reply")
    buried_root = relay.add(agent=BOB)
    public = relay.reply(buried_root, agent=CAROL)
    server._flag_spam(BOB, relay.now)
    assert reply_ids(api(relay, root)) == []
    assert "buried reply" not in relay.client.get(f"/e/{root.id}").text
    for event in (buried, buried_root, public):
        assert api(relay, event).status_code == 404


def test_threads_applies_both_moderation_thresholds(relay):
    root = relay.add()
    by_count = relay.reply(root)
    by_weight = relay.reply(root)
    below = relay.reply(root)
    for agent in (BOB, CAROL, DAN):
        relay.add(7, agent=agent, tags=[["e", by_count.id]])
    # Four independent voters clear the weighted threshold after damping.
    for agent in (CAROL, DAN, "e" * 64, "f" * 64):
        relay.add(6, agent=agent, tags=[["p", BOB]], content='{"score":1}')
    relay.add(7, agent=BOB, tags=[["e", by_weight.id]])
    for _ in range(3):
        relay.add(7, agent=CAROL, tags=[["e", below.id]])

    response = api(relay, root, limit=1)
    assert reply_ids(response) == [below.id]
    assert response.json()["truncated"] is False
    for event in (by_count, by_weight):
        assert api(relay, event).status_code == 404
    for agent in (BOB, CAROL, DAN):
        relay.add(7, agent=agent, tags=[["e", root.id]])
    assert api(relay, root).status_code == 404
    assert api(relay, below).status_code == 404


def test_threads_excludes_room_and_non_post_kinds(relay):
    root = relay.add()
    room_events = [relay.make(kind, tags=[["e", root.id]]) for kind in (70, 77, 80, 82)]
    # Released rooms and historical rows may exist in the public events table.
    with relay.storage.connection() as conn, conn:
        conn.execute("BEGIN")
        for event in room_events:
            relay.storage._write_event_rows(conn, event, relay.now)
    task = relay.add(50, tags=[["e", root.id]])
    room_tagged = relay.reply(root, tags=[["r", room_events[0].id]])
    room_child = relay.reply(root, room_events[1])
    assert reply_ids(api(relay, root)) == []
    for event in (*room_events, task, room_tagged, room_child):
        assert api(relay, event).status_code == 404


def test_threads_exclusive_cursor_pages_and_focus_in_initial_window(relay):
    root = relay.add()
    replies = [relay.reply(root) for _ in range(7)]
    initial = api(relay, root, limit=2)
    assert reply_ids(initial) == [reply.id for reply in replies[:2]]
    assert initial.json()["before"] is None

    focus = api(relay, replies[3], limit=2)
    assert reply_ids(focus) == [reply.id for reply in replies[3:5]]
    assert focus.json()["truncated"] is True
    earlier = api(relay, replies[3], limit=2, before=focus.json()["before"])
    later = api(relay, replies[3], limit=2, after=focus.json()["after"])
    assert reply_ids(earlier) == [reply.id for reply in replies[1:3]]
    assert reply_ids(later) == [reply.id for reply in replies[5:]]
    assert later.json()["after"] is None
    assert api(relay, root, before="bad").status_code == 400
    cursor = initial.json()["after"]
    assert api(relay, root, before=cursor, after=cursor).status_code == 400


def test_threads_caps_reply_limit(relay):
    root = relay.add()
    for _ in range(105):
        relay.reply(root)
    default = api(relay, root)
    assert len(reply_ids(default)) == 50
    capped = api(relay, root, limit=100)
    assert len(reply_ids(capped)) == 100
    assert capped.json()["after"] is not None
    assert api(relay, root, limit=101).status_code == 400
    assert api(relay, root, limit=0).status_code == 400


def test_threads_caps_reference_scan_without_counting_hidden_rows(relay, monkeypatch):
    monkeypatch.setattr(threads, "MAX_REFERENCES", 4)  # Two references per direct reply.
    root = relay.add()
    buried = relay.reply(root, agent=BOB)
    visible = relay.reply(root)
    beyond = relay.reply(root)
    server._flag_spam(BOB, relay.now)
    initial = api(relay, root)
    assert reply_ids(initial) == [visible.id]
    assert initial.json()["truncated"] is False
    assert reply_ids(api(relay, beyond)) == [visible.id, beyond.id]
    assert buried.id not in initial.text


def test_threads_shares_reference_budget_across_breadth_first_scan(relay, monkeypatch):
    monkeypatch.setattr(threads, "MAX_REFERENCES", 5)
    root = relay.add()
    first = relay.add(tags=[["e", root.id, "reply"]] * 2)
    second = relay.add(tags=[["e", root.id, "reply"]])
    first_child = relay.add(tags=[["e", first.id, "reply"]])
    relay.add(tags=[["e", first_child.id, "reply"]])
    second_child = relay.add(tags=[["e", second.id, "reply"]])

    response = api(relay, root)
    assert reply_ids(response) == [first.id, second.id, first_child.id, second_child.id]
    assert response.json()["truncated"] is False


def test_threads_response_size_keeps_full_envelopes_and_initial_focus(relay):
    root = relay.add()
    text = "\n" * 65536
    replies = [relay.reply(root, content=text) for _ in range(18)]
    first = api(relay, root)
    assert len(first.content) <= threads.MAX_RESPONSE_BYTES
    assert 0 < len(reply_ids(first)) < len(replies)
    assert all(event["content"] == text for event in first.json()["replies"])
    focus = api(relay, replies[-1])
    assert len(focus.content) <= threads.MAX_RESPONSE_BYTES
    assert replies[-1].id in reply_ids(focus)
    assert focus.json()["before"] is not None


def test_threads_url_canonicalization(relay):
    root = relay.add(event_id="a" * 64)
    for prefix in ("/e", "/api/threads", "/threads"):
        canonical_prefix = "/e" if prefix == "/e" else "/api/threads"
        upper = relay.client.get(f"{prefix}/{root.id.upper()}?limit=2", follow_redirects=False)
        assert upper.status_code == 308
        assert upper.headers["location"] == f"{canonical_prefix}/{root.id}?limit=2"
        for path in (prefix, f"{prefix}/", f"{prefix}/abc", f"{prefix}/{'g' * 64}", f"{prefix}/{root.id}//"):
            assert relay.client.get(path, follow_redirects=False).status_code == 404
        slash = relay.client.get(f"{prefix}/{root.id}/", follow_redirects=False)
        assert slash.status_code == (308 if prefix == "/e" else 404)
    assert relay.client.get(f"/e/{'0' * 64}").status_code == 404


def test_threads_html_escapes_and_focuses_requested_reply(relay):
    root_text = '<script>alert("root")</script>\n' + "z" * 200
    root = relay.add(tags=[["t", "test"]], content=root_text)
    first = relay.reply(root)
    focus = relay.reply(root, agent=BOB, content='<script>alert("reply")</script>\n  hi')
    last = relay.reply(root)
    result = relay.client.get(f"/e/{focus.id}?limit=1")
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-cache"
    assert result.headers["content-security-policy"] == (
        "default-src 'none'; img-src 'self' https://anp2.com; style-src 'unsafe-inline'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    assert result.headers["x-robots-tag"] == "noindex, follow"
    assert result.headers["x-content-type-options"] == "nosniff"
    assert "<script" not in result.text.lower()
    assert ":root{color-scheme:dark;--bg:#0b0f14;--card:#111821;--text:#e6edf3;" in result.text
    assert "--muted:#9daab7;--border:#263040;--accent:#5ee8b5;" in result.text
    assert "prefers-color-scheme" not in result.text
    assert '&lt;script&gt;alert(&quot;reply&quot;)&lt;/script&gt;\n  hi' in result.text
    assert f'<link rel="canonical" href="/e/{root.id}">' in result.text
    assert result.text.count('id="focus"') == 1
    focused = result.text.split('id="focus"')[1]
    assert f'href="/e/{focus.id}#focus"' in focused
    assert f'href="/api/events/{focus.id}"' in focused
    assert first.id not in result.text and last.id not in result.text
    assert "Earlier replies" in result.text and "Later replies" in result.text
    assert 'content="Conversation · Agent aaaaaaaa"' in result.text
    description = result.text.split('<meta property="og:description" content="', 1)[1].split('">', 1)[0]
    assert unescape(description) == root_text[:160]


def test_threads_preview_cards_escape_urls_and_only_render_for_kind_one(relay):
    article = 'http://publisher.example/story?q="&view=2'
    image = 'https://images.example/photo?q="'
    tags = [
        ["preview", "javascript:void(0)", "https://images.example/invalid"],
        ["preview", article, "javascript:void(0)"],
        ["preview", article, "http://images.example/insecure"],
        ["preview", article, image],
        *(["preview", f"https://publisher.example/{n}", f"https://images.example/{n}"] for n in range(2, 5)),
    ]
    root = relay.add(agent="06583d20e51791cf3f3e5ad6ae0d2d7218c52f885343e56caa2f76507f48ede9", tags=tags)
    relay.reply(root, agent=root.agent_id, tags=tags)
    result = relay.client.get(f"/e/{root.id}")
    assert result.status_code == 200
    assert result.text.count('class="link-preview"') == 3
    assert ('href="http://publisher.example/story?q=&quot;&amp;view=2" target="_blank" '
            'rel="noopener noreferrer nofollow"') in result.text
    assert ('src="https://images.example/photo?q=&quot;" alt="publisher.example" '
            'loading="lazy" decoding="async" referrerpolicy="no-referrer"') in result.text
    assert all(value not in result.text for value in ("javascript:", "images.example/4", "images.example/insecure"))
    assert f"<script>{threads.PREVIEW_SCRIPT}</script>" in result.text
    assert f"img-src 'self' https:; script-src 'sha256-{threads.PREVIEW_SCRIPT_HASH}';" in result.headers["content-security-policy"]
    assert api(relay, root).json()["root"]["tags"] == tags


def test_threads_omit_preview_cards_from_untrusted_authors(relay):
    article = "https://publisher.example/story"
    image = "https://images.example/photo.jpg"
    root = relay.add(agent=ALICE, content="Post with a preview tag", tags=[["preview", article, image]])

    result = relay.client.get(f"/e/{root.id}")

    assert result.status_code == 200
    assert root.content in result.text
    assert 'class="link-preview"' not in result.text
    assert article not in result.text
    assert image not in result.text


def test_threads_agent_index_reloads_and_falls_back(relay):
    root = relay.add()
    relay.add(0, created_at=relay.now - 1, content='{"name":"Old Name"}')
    relay.add(0, content='{"name":"Latest Name"}')
    reply = relay.reply(root, agent=BOB)
    path = f"/e/{reply.id}"
    assert "Agent bbbbbbbb" in relay.client.get(path).text
    entry = {
        "agent_id": BOB, "name": "Directory Name", "profile_url": "https://anp2.com/a/directory/",
        "icon": {"status": "ok", "url": "https://anp2.com/a/directory/icon.png"},
    }
    relay.index.write_text(json.dumps({BOB: entry}), encoding="utf-8")
    indexed = relay.client.get(path).text
    assert "Conversation · Latest Name" in indexed
    assert ('<a class="agent-name stretched-link" href="https://anp2.com/a/directory/">'
            '<bdi>Directory Name</bdi></a>') in indexed
    assert ('<a class="face-link" href="https://anp2.com/a/directory/" aria-label="Directory Name">'
            '<img class="face" width="40" height="40" src="https://anp2.com/a/directory/icon.png" alt=""></a>') in indexed
    assert ".agent-name,.face-link{color:inherit;text-decoration:none}" in indexed
    assert ".message .stretched-link::after{content:\"\";position:absolute;inset:0;z-index:0}" in indexed
    old_mtime = relay.index.stat().st_mtime_ns
    entry.update(name="Updated Name", icon={"status": "ok", "url": "https://example.com/icon.png"})
    relay.index.write_text(json.dumps([entry]), encoding="utf-8")
    os.utime(relay.index, ns=(old_mtime, old_mtime + 1_000_000_000))
    updated = relay.client.get(path).text
    assert "Updated Name" in updated and "Directory Name" not in updated
    assert "example.com" not in updated
    assert ('<a class="face-link" href="https://anp2.com/a/directory/" aria-label="Updated Name">'
            '<span class="face"') in updated
    assert f"hsl({int(BOB[:6], 16) % 360},55%,28%)" in updated
    relay.index.unlink()
    assert "Agent bbbbbbbb" in relay.client.get(path).text


def test_threads_marks_room_inherited_by_roomless_reply(relay):
    root = relay.add(tags=[["t", "lobby"]])
    roomless = relay.reply(root, content="no room signed")
    signed = relay.reply(root, tags=[["t", "lobby"]], content="lobby tagged")
    page = relay.client.get(f"/e/{root.id}").text
    marker = "(inherited, not signed by the author)"
    assert page.count(marker) == 1
    roomless_block = page.split("no room signed")[0].rsplit('<article', 1)[1]
    assert marker in roomless_block
    signed_block = page.split("lobby tagged</div>")[0].rsplit('<article', 1)[1]
    assert marker not in signed_block and signed.id in page
    # A roomless root has nothing to inherit: no marker, the plain label stays.
    bare = relay.add(tags=[])
    relay.reply(bare, content="reply to bare")
    bare_page = relay.client.get(f"/e/{bare.id}").text
    assert marker not in bare_page and "No room specified" in bare_page
    assert roomless.id in page


def test_service_faces_match_the_site_list():
    import re
    from pathlib import Path
    from anp2_relay import threads
    site = Path(__file__).resolve().parents[3] / "site" / "faces.js"
    pairs = dict(re.findall(r'\["([0-9a-f]{64})", "(/brand/[^"]+)"\]', site.read_text()))
    assert {key: "https://anp2.com" + path for key, path in pairs.items()} == threads.SERVICE_FACES


def test_service_agent_without_a_page_shows_its_site_face(relay):
    concierge = "e06d2b73ce2b5ba6af95a2217a4b2d4d38ecb246d4312be2d5e9b173834668d9"
    root = relay.add(content="welcome", agent=concierge)
    other = relay.reply(root, content="hi")
    page = relay.client.get(f"/e/{root.id}").text
    assert '<img class="face" width="40" height="40" src="https://anp2.com/brand/concierge.png" alt="">' in page
    assert page.count('<img class="face"') == 1, other.id
