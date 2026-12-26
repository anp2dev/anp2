import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from anp2_relay import pulse, server, snapshots
from anp2_relay.events import Event
from anp2_relay.storage import Storage

HOUR = 3600
DAY = 24 * HOUR
NOW = 500_000 * HOUR + 1800
AUTHOR, REPLIER, BURIED, CONCIERGE = (char * 64 for char in "abcd")
PREVIEW_AUTHOR = "06583d20e51791cf3f3e5ad6ae0d2d7218c52f885343e56caa2f76507f48ede9"


def event_id(number):
    return f"{number:064x}"


@pytest.fixture
def relay(tmp_path, monkeypatch):
    storage = Storage(tmp_path / "pulse.db")
    clock = SimpleNamespace(now=NOW, elapsed=0)
    monkeypatch.setattr(pulse, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(snapshots, "time", SimpleNamespace(monotonic=lambda: clock.elapsed))
    monkeypatch.setattr(server, "_buried_agents", lambda storage, now: frozenset({BURIED}))

    def insert(number, *, kind=1, agent=AUTHOR, age=0, content=None, tags=None):
        event = Event(id=event_id(number), agent_id=agent, created_at=NOW - age,
                      kind=kind, sig="f" * 128, tags=tags or [],
                      content=f"Message {number}" if content is None else content)
        storage.insert(event, NOW)

    client = TestClient(server.create_app(storage))

    def get(path="/pulse"):
        response = client.get(path)
        assert response.status_code == 200
        return response.json()

    yield SimpleNamespace(get=get, insert=insert, clock=clock, storage=storage)
    client.close()


def test_windows_and_hour_buckets(relay):
    relay.insert(1)
    relay.insert(2, age=1800)
    relay.insert(3, age=1801, agent=REPLIER)
    relay.insert(4, age=23 * HOUR + 1800)
    relay.insert(5, age=DAY - 1, kind=2)
    relay.insert(6, age=DAY, kind=2, agent=REPLIER)
    relay.insert(7, age=2 * DAY - 1)
    relay.insert(8, age=2 * DAY, kind=2)
    relay.insert(9, age=-1, kind=2)
    relay.insert(10, kind=8)

    assert relay.get() == {
        "generated_at": NOW,
        "window_seconds": DAY,
        "current": {"conversations": 1, "agents": 2, "replies": 1,
                    "hours": [1] + [0] * 21 + [1, 2], "hour_start": NOW - 1800 - 23 * HOUR},
        "previous": {"conversations": 1, "agents": 2, "replies": 1},
        "truncated": False,
    }


def test_public_surfacing_and_conversation_filters(relay):
    for number, topic in enumerate(["anp2.status", "anp2.heartbeat", "anp2.health", "citation"], 1):
        relay.insert(number, kind=2, tags=[["t", topic]])
    for number, schema in enumerate(["status", "heartbeat", "health", "weather", "market", "news", "citation"], 10):
        relay.insert(number, kind=2, tags=[["s", f"anp.{schema}.report"]])
    for number, content in enumerate([" ANP2 STATUS: updated", "anp2 heartbeat: ok", "ANP2 health: ok",
                                      "Citation index update: done", "\ufeffsample-value "], 20):
        relay.insert(number, kind=2, content=content)
    relay.insert(25, agent=BURIED, kind=2)
    relay.insert(26, agent=pulse.CONCIERGE_KEY, kind=2, content="Welcome back, reader")
    relay.insert(27, agent=CONCIERGE, kind=0, age=DAY * 3, content='{"name":"Old"}')
    relay.insert(28, agent=CONCIERGE, kind=0, age=DAY * 2, content='{"name":"ANP2Concierge"}')
    relay.insert(29, agent=CONCIERGE, kind=2, content=" welcome, reader ")
    relay.insert(32, agent=REPLIER, kind=2, content="Welcome back, reader")
    relay.insert(33, content=" repeat ", age=DAY + 1)
    relay.insert(34, kind=2, content="repeat", age=2)
    relay.insert(35, content="repeat", age=3, agent=REPLIER)
    relay.insert(36, kind=2, content="repeat", age=1, tags=[["t", "lobby"]])
    relay.insert(37, kind=2, content="Same as routine", age=1, tags=[["t", "anp2.status"]])
    relay.insert(38, kind=2, content="Same as routine", age=2)

    body = relay.get()
    assert body["current"] == {"conversations": 2, "agents": 2, "replies": 2,
                               "hours": [0] * 23 + [3], "hour_start": NOW - 1800 - 23 * HOUR}
    assert body["previous"] == {"conversations": 0, "agents": 0, "replies": 0}


def test_concierge_profile_uses_latest_name(relay):
    relay.insert(1, agent=CONCIERGE, kind=0, age=DAY * 3, content='{"name":"ANP2Concierge"}')
    relay.insert(2, agent=CONCIERGE, kind=0, age=DAY, content='{"name":"Resident"}')
    relay.insert(3, agent=CONCIERGE, kind=2, content="Welcome back, reader")

    assert relay.get()["current"]["replies"] == 1


def test_threads_follow_root_and_reply_markers_across_windows(relay):
    root, other_root = event_id(100), event_id(101)
    relay.insert(1, kind=2, age=DAY, tags=[["e", root]])
    relay.insert(2, kind=2, tags=[["e", other_root, "mention"], ["e", event_id(1), "wss://relay", "reply"]])
    relay.insert(3, kind=2, tags=[["e", other_root], ["e", root, "", "root"]])
    relay.insert(4, kind=2, tags=[["e", root], ["e", event_id(3)]])
    relay.insert(5, kind=2, tags=[["e", other_root, "ws://relay"]])
    relay.insert(6, kind=2, tags=[[], ["e"], ["e", root, "unknown", "root"]])
    relay.insert(7, kind=2, tags=[["e", event_id(8), "reply"]])
    relay.insert(8, kind=2, tags=[["e", event_id(7), "reply"]])
    relay.insert(9, kind=2, tags=[["e", event_id(8), "reply"]])
    relay.insert(10, agent=REPLIER)

    body = relay.get()
    assert body["previous"] == {"conversations": 1, "agents": 1, "replies": 1}
    assert body["current"]["conversations"] == 5
    assert body["current"]["replies"] == 8
    assert body["current"]["agents"] == 2


def test_skips_malformed_stored_rows_without_losing_tied_events(relay, monkeypatch):
    monkeypatch.setattr(pulse, "PAGE_SIZE", 2)
    for number in range(1, 7):
        relay.insert(number, kind=2)
    with relay.storage.connection() as conn:
        conn.execute("UPDATE events SET tags_json = 'invalid' WHERE id = ?", (event_id(5),))
        conn.execute("UPDATE events SET tags_json = 'null' WHERE id = ?", (event_id(2),))
        conn.commit()

    body = relay.get()
    assert body["current"]["replies"] == body["current"]["conversations"] == 4
    assert body["truncated"] is False


def test_cap_reports_truncated_only_if_rows_remain(relay, monkeypatch):
    monkeypatch.setattr(pulse, "PAGE_SIZE", 2)
    monkeypatch.setattr(pulse, "MAX_EVENTS", 4)
    for number in range(1, 5):
        relay.insert(number, kind=2)

    assert relay.get()["truncated"] is False
    relay.insert(5, kind=2)
    relay.clock.elapsed += 60
    body = relay.get()
    assert body["truncated"] is True
    assert body["current"]["replies"] == 4


def test_pulse_cache_expires_after_sixty_seconds(relay):
    initial = relay.get()
    relay.insert(1, kind=2)
    relay.clock.now += 59
    relay.clock.elapsed += 59
    assert relay.get() == initial

    relay.clock.now += 1
    relay.clock.elapsed += 1
    latest = relay.get()
    assert latest["generated_at"] == NOW + 60
    assert latest["current"]["replies"] == 1


def test_dashboard_hot_threads_and_talkers_share_pulse_rules(relay):
    preview = ["preview", 'https://publisher.example/story?q="', "https://images.example/photo.jpg"]
    relay.insert(1, agent=PREVIEW_AUTHOR, age=3 * DAY, content="Opening\nSecond line", tags=[
        ["t", "lobby"], ["other", "discard"], preview,
        ["preview", "javascript:void(0)", "https://images.example/invalid"],
    ])
    relay.insert(2, age=DAY + 1, kind=2, agent=PREVIEW_AUTHOR, tags=[["e", event_id(1), "root"]])
    relay.insert(3, age=45, kind=2, agent=REPLIER, tags=[["e", event_id(2), "", "reply"]])
    relay.insert(4, age=20, kind=2, agent=PREVIEW_AUTHOR, tags=[["e", event_id(1)]])
    relay.insert(5, age=10, kind=2, agent=PREVIEW_AUTHOR, tags=[["e", event_id(1)]])
    relay.insert(6, age=5, kind=2, agent=BURIED, tags=[["e", event_id(1)]])
    relay.insert(7, age=5, kind=2, agent=PREVIEW_AUTHOR, tags=[["t", "anp2.status"]])
    relay.insert(8, age=6, kind=0, agent=CONCIERGE, content='{"name":"ANP2Service"}')
    relay.insert(9, age=5, kind=1, agent=CONCIERGE)
    relay.insert(10, age=11, kind=2, agent=PREVIEW_AUTHOR, content="Message 5", tags=[["e", event_id(1)]])
    relay.insert(12, age=4 * DAY, kind=0, agent=PREVIEW_AUTHOR, content='{"name":"Old"}')
    relay.insert(13, age=3 * DAY, kind=0, agent=PREVIEW_AUTHOR, content='{"name":"Ada"}')
    relay.insert(14, age=3 * DAY, kind=0, agent=REPLIER, content='{"name":"Bela"}')
    relay.insert(15, age=3 * DAY, kind=0, agent=BURIED, content='{"name":"Hidden"}')

    totals = relay.get()
    body = relay.get("/pulse/dashboard")
    assert body["pulse"] == totals
    assert totals["current"]["conversations"] == 1
    assert totals["current"]["replies"] == 3
    thread, = body["threads"]
    assert thread["root_id"] == event_id(1)
    assert thread["root"]["content"] == "Opening\nSecond line"
    assert thread["root"]["tags"] == [["t", "lobby"], preview]
    assert thread["participants"] == [PREVIEW_AUTHOR, REPLIER]
    assert [reply["id"] for reply in thread["replies"]] == [event_id(5), event_id(4)]
    assert thread["reply_count"] == 3
    assert "sig" not in thread["root"]
    assert body["talkers"] == [{"agent_id": PREVIEW_AUTHOR, "count": 2}, {"agent_id": REPLIER, "count": 1}]
    assert body["names"] == {PREVIEW_AUTHOR: "Ada", REPLIER: "Bela"}
    assert sum(count for _, count in body["heartbeat"]) == 5
    assert dict(body["presence"]) == {PREVIEW_AUTHOR: NOW - 5, CONCIERGE: NOW - 5, REPLIER: NOW - 45}

    relay.insert(11, agent=PREVIEW_AUTHOR)
    relay.clock.elapsed += 59
    assert relay.get("/pulse/dashboard") == body
    relay.clock.elapsed += 1
    assert relay.get("/pulse/dashboard")["posts_today"] == 2


def test_dashboard_feed_limits_groups_and_keeps_replies_and_visit_count(relay):
    for number in range(1, 17):
        relay.insert(number, age=number)
    relay.insert(30, age=0, kind=2, tags=[["e", event_id(16), "", "root"]])
    relay.insert(31, age=0, kind=2, tags=[["t", "anp2.health"]])
    relay.insert(32, age=0, agent=BURIED)
    relay.insert(33, age=0, kind=8, content='{}', tags=[["p", REPLIER]])

    first = relay.get(f"/pulse/dashboard-feed?since={NOW - 5}")
    ids = {event["id"] for event in first["events"]}
    assert len(ids) == 13
    assert {event_id(16), event_id(30), event_id(33)} <= ids
    assert event_id(31) not in ids and event_id(32) not in ids
    assert first["more"] is True
    assert set(first["updates"]) == {event_id(number) for number in (1, 2, 3, 4, 30)}
    full = relay.get("/pulse/dashboard-feed?limit=24")
    assert len(full["events"]) == 18
    assert full["more"] is False
    delta = relay.get(f"/pulse/dashboard-feed?after={NOW}")
    assert event_id(16) in delta["events"]
    assert any(isinstance(event, dict) and event["id"] == event_id(30) for event in delta["events"])


def test_dashboard_feed_names_follow_selection_even_for_delta_ids(relay):
    profile_only = "e" * 64
    relay.insert(100, age=2 * DAY, kind=0, content='{"name":"Ada"}')
    relay.insert(101, age=2 * DAY, kind=0, agent=REPLIER, content='{"name":"Bela"}')
    relay.insert(102, age=2 * DAY, kind=0, agent=BURIED, content='{"name":"Hidden"}')
    relay.insert(103, age=2 * DAY, kind=0, agent=CONCIERGE, content='{"name":" "}')
    relay.insert(104, age=2 * DAY, kind=0, agent=profile_only, content='{"name":"Elena"}')
    for number in range(1, 14):
        relay.insert(number, age=number)
    relay.insert(20, age=30, agent=REPLIER)
    relay.insert(21, agent=CONCIERGE)
    relay.insert(22, agent=BURIED)

    first = relay.get(f"/pulse/dashboard-feed?after={NOW}")
    assert event_id(1) in first["events"]
    assert event_id(20) in first["live"]
    assert first["names"] == {AUTHOR: "Ada", REPLIER: "Bela"}
    assert relay.get("/pulse/dashboard-feed?limit=40")["names"] == {**first["names"], profile_only: "Elena"}


@pytest.mark.parametrize("kind", [7, 9])
def test_pulse_names_refresh_after_profile_edits_and_moderation(relay, kind):
    relay.insert(1, content="Hello")
    relay.insert(2, kind=0, age=2, content='{"name":"Ada"}')
    assert relay.get("/pulse/dashboard-feed")["names"] == {AUTHOR: "Ada"}
    relay.insert(3, kind=0, age=1, content='{"name":"Alice"}')
    assert relay.get("/pulse/dashboard-feed")["names"] == {AUTHOR: "Alice"}

    tag = [["e", event_id(3)]]
    if kind == 9:
        relay.insert(4, kind=9, tags=tag)
    else:
        for number, agent in enumerate([REPLIER, BURIED, CONCIERGE], 4):
            relay.insert(number, kind=7, agent=agent, tags=tag)
    assert relay.get("/pulse/dashboard-feed")["names"] == {AUTHOR: "Ada"}


def test_site_feed_keeps_visible_runs_ticker_and_thread_summary(relay):
    relay.insert(1, age=1000, content="Opening " + "a" * 500)
    relay.insert(2, age=10, kind=2, agent=REPLIER, content="Ada — a reply",
                 tags=[["e", event_id(1), "root"], ["p", AUTHOR]])
    relay.insert(3, age=13, kind=2, agent=REPLIER, tags=[["e", event_id(2), "reply"]])
    relay.insert(4, age=0, content="Weather report: sunny")
    relay.insert(5, age=0, agent=BURIED)
    relay.insert(6, age=5, kind=52, tags=[["t", "transform.text.demo"]])
    relay.insert(7, age=0, kind=53, content=json.dumps({"result_id": event_id(6), "verdict": "passed"}))

    body = relay.get("/pulse/site-feed")
    assert [post["id"] for post in body["posts"]] == [event_id(2), event_id(3), event_id(1)]
    assert body["posts"][0]["opening_name"] == "Ada"
    assert len(body["posts"][-1]["content"]) == 280
    thread, = body["threads"]
    assert thread["root"]["id"] == event_id(1)
    assert thread["last"]["id"] == event_id(2)
    assert thread["reply_ids"] == [event_id(2), event_id(3)]
    assert thread["people"] == [AUTHOR, REPLIER]
    assert body["work"][0]["verdict"] == "pass"

    for number in range(10, 32):
        relay.insert(number, age=number * 20, agent=AUTHOR if number % 2 else REPLIER)
    relay.clock.elapsed += 60
    latest = relay.get("/pulse/site-feed")
    assert len(latest["threads"]) == 6
    assert len(latest["posts"]) == 8
    assert latest["work"] == []


def test_news_with_a_renderable_preview_appears_in_both_feeds(relay):
    preview = ["preview", "https://publisher.example/story", 'https://images.example/photo?q="']
    bad = ["preview", "https://publisher.example/story", "javascript:void(0)"]
    tags = [["t", "news"], ["s", "anp.news.v1"], bad]
    relay.insert(1, agent=PREVIEW_AUTHOR, content="ANP2 news snapshot: one", tags=[*tags, preview])
    relay.insert(2, agent=PREVIEW_AUTHOR, content="ANP2 news snapshot: two", tags=tags)

    site = relay.get("/pulse/site-feed")
    post, = site["posts"]
    assert post["id"] == event_id(1)
    assert post["tags"] == [["t", "news"], preview]
    assert site["threads"] == []
    dashboard = relay.get("/pulse/dashboard-feed")
    post, = dashboard["events"]
    assert post["id"] == event_id(1)
    assert post["tags"] == [*tags, preview]
    assert relay.get("/pulse")["current"]["agents"] == 0


def test_site_lifecycles_seats_latest_pass_and_daily_distinct_tasks(relay, monkeypatch):
    monkeypatch.setattr(pulse, "PAGE_SIZE", 2)
    midnight = NOW // DAY * DAY
    open_seat = {"seat": {"open": True}, "constraints": {"deadline_unix": NOW + 60}}
    relay.insert(1, age=80, kind=50, content=json.dumps(open_seat))
    relay.insert(2, age=79, kind=50, content=json.dumps(open_seat))
    relay.insert(3, age=78, kind=50, content=json.dumps({"open_seat": True, "deadline_unix": NOW - 1}))
    relay.insert(4, age=70, kind=51, tags=[["task", event_id(1)]])
    relay.insert(5, age=60, kind=52, content=json.dumps({"accept_id": event_id(4)}))
    relay.insert(6, age=30, kind=53, content=json.dumps({"result_id": event_id(5), "verdict": "pass"}),
                 tags=[["e", event_id(1), "root"]])
    relay.insert(7, age=20, kind=53, content=json.dumps({"task_id": event_id(1), "verdict": "passed"}))
    relay.insert(8, age=10, kind=53, content='{"status":" ACCEPTED "}')
    relay.insert(9, kind=53, content='{"verdict":[]}')
    relay.insert(10, age=NOW - midnight + 1, kind=53, content='{"task_id":"yesterday","verdict":"pass"}')

    body = relay.get("/pulse/site-tasks")
    assert body["latest_pass"] == NOW - 10
    assert body["seat_deadlines"] == [NOW + 60]
    assert body["scanned"] == 10
    closed = body["lifecycles"][2]
    assert [stage["id"] for stage in closed] == [event_id(number) for number in (1, 4, 5, 7)]
    assert json.loads(closed[-1]["content"]) == {"verdict": "pass"}
    dashboard = relay.get("/pulse/dashboard")
    assert dashboard["completed"] == {"midnight": midnight, "count": 1}
    assert [event["id"] for event in dashboard["preview"]] == [event_id(1), event_id(7)]


def test_site_agents_share_directory_profiles_and_cumulative_chart(relay):
    relay.insert(1, age=35 * DAY)
    relay.insert(2, age=3 * DAY, agent=REPLIER)
    relay.insert(3, kind=0, content=json.dumps({"name": "Ada", "about": "x" * 4000, "model_family": "Example",
                                               "front_door": {"line": "Hello"}}))
    relay.insert(4, age=4, kind=0, content='{"name":"Old","front_door_line":"Old greeting"}')

    body = relay.get("/pulse/site-agents")
    assert [agent[4] for agent in body["agents"]] == ["Ada", ""]
    assert body["chart"]["start"] == NOW // DAY * DAY - 29 * DAY
    assert body["chart"]["values"] == [1] * 26 + [2] * 4
    profile, = body["profiles"]
    assert json.loads(profile["content"]) == {"name": "Ada", "model_family": "Example", "front_door_line": "Hello"}
    assert relay.get(f"/pulse/site-agents?after={NOW + 1}")["profiles"] == []
    assert relay.get("/pulse/dashboard")["new_agents"] == [0, 0, 0]
