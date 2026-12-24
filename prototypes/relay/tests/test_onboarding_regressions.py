"""Offline regressions for task discovery and cumulative credited adoption.

Fixture events are inserted into a temporary SQLite log; HTTP reads use
TestClient's in-process transport. No live service or credentials are used.
"""

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from anp2_relay.bus import EventBus
from anp2_relay.events import Event
from anp2_relay import server
from anp2_relay.route_walk import flat_routes
from anp2_relay.storage import Storage

from test_profile_names import insert_pre_policy_profile


EXTERNAL = Path(__file__).resolve().parents[3]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


watch = load_module("community_watch_regression", EXTERNAL / "tools/community_watch.py")
taskreq = load_module("taskreq_regression", EXTERNAL / "prototypes/seed-agents/taskreq/taskreq.py")
REQUESTER, VERIFIER = sorted(watch.SEED_AGENT_IDS - {watch.TREASURY_ID})[:2]
PROVIDER = "a" * 64


@pytest.fixture
def relay(tmp_path, monkeypatch):
    storage = Storage(tmp_path / "events.db")
    bus = EventBus()
    monkeypatch.setattr(server, "EventBus", lambda: bus)
    app = server.create_app(storage)
    client = TestClient(app)
    calls = []
    serial = 0

    def put(kind, author, ts, body=None, tags=None):
        nonlocal serial
        serial += 1
        event = Event(id=f"{serial:064x}", agent_id=author, created_at=ts,
                      kind=kind, content=json.dumps(body or {}),
                      tags=tags or [], sig="0" * 128)
        storage.insert(event, received_at=ts)
        return event.model_dump()

    def api(path):
        calls.append(path)
        response = client.get(path)
        response.raise_for_status()
        return response.json()

    monkeypatch.setattr(watch, "_api", api)
    return SimpleNamespace(storage=storage, app=app, bus=bus, client=client,
                           put=put, calls=calls)


def credit_task(relay, provider, ts, *, verdicts=("passed",), amount=10,
                method="anp2_credit", requester=REQUESTER, verifier=VERIFIER):
    request = relay.put(50, requester, ts - 1, {
        "reward": {"amount": amount, "payment_method": method},
    })
    tid = request["id"]
    tags = [["e", tid, "root"]]
    accept = relay.put(51, provider, ts - 1, {}, tags + [["e", tid, "accept"]])
    result = relay.put(52, provider, ts, {"task_id": tid},
                       tags + [["e", tid, "result"], ["e", accept["id"], "accept"]])
    for verdict in verdicts:
        relay.put(53, verifier, ts + 1, {"task_id": tid, "verdict": verdict},
                  tags + [["e", tid, "verify"], ["e", result["id"], "result"]])
    return result


@pytest.mark.parametrize("reserved", [True, False])
def test_taskreq_discovered_by_events_and_stream(relay, reserved):
    def publish(kind, content, tags):
        return relay.put(kind, REQUESTER, 100, json.loads(content), tags)

    agent = SimpleNamespace(publish=publish)
    if reserved:
        event = taskreq.post_bootstrap_task(agent, PROVIDER, "Bonjour")
        assert ["bootstrap_for", PROVIDER] in event["tags"]
        assert ["p", PROVIDER] in event["tags"]
    else:
        event = taskreq.post_ambient_task(agent, "Bonjour")
        assert ["ambient", "keepalive"] in event["tags"]
        assert not any(tag[0] == "bootstrap_for" for tag in event["tags"])
    assert ["cap_wanted", taskreq.CAPABILITY] in event["tags"]
    for topic in (taskreq.CAPABILITY, "task.request"):
        response = relay.client.get("/events", params={"kinds": 50, "t": topic})
        assert [e["id"] for e in response.json()] == [event["id"]]
    assert relay.client.get("/events?t=unrelated&kinds=50").json() == []

    async def receive(topic):
        relay.bus.attach_loop(asyncio.get_running_loop())
        endpoint = next(r.endpoint for r in flat_routes(relay.app.routes) if getattr(r, "path", None) == "/stream")
        response = await endpoint(SimpleNamespace(is_disconnected=AsyncMock(return_value=False)), t=topic)
        stream = response.body_iterator
        assert await anext(stream) == ": connected\n\n"
        relay.bus.publish(Event(**event))
        data = await asyncio.wait_for(anext(stream), timeout=1)
        assert json.loads(data.removeprefix("data: "))["id"] == event["id"]
        await stream.aclose()
        assert relay.bus.size() == 0

    for topic in (taskreq.CAPABILITY, "task.request"):
        asyncio.run(receive(topic))


def test_three_external_agents_99_old_results_survive_seed_volume(relay):
    providers = [prefix + "0" * 56 for prefix in ("33776c33", "7e19bb22", "e659d94e")]
    july = 1782864000
    names = ("Amberlight", "Mooncrest", "Borealis")
    for index, (provider, name) in enumerate(zip(providers, names)):
        relay.put(0, provider, july - 10, {"name": name})
        for number in range(33):
            credit_task(relay, provider, july + number * 60000 + index)
    for number in range(501):
        relay.put(52, REQUESTER, july + 3000000 + number)
    assert all(e["agent_id"] == REQUESTER for e in relay.client.get("/events?kinds=52&limit=500").json())
    stats = watch.retention_stats()
    assert stats["bootstrap_completions"] == 3
    assert stats["last_bootstrap_ts"] == july + 32 * 60000 + 2
    for number in range(501):
        relay.put(52, REQUESTER, july + 4000000 + number)
    assert watch.retention_stats() == stats
    assert all("authors=" in path for path in relay.calls if path.startswith("/events?"))


def test_author_history_paginates_with_timestamp_ties_and_new_failures(relay):
    relay.put(0, PROVIDER, 1, {"name": "ExternalWorker"})
    credit_task(relay, PROVIDER, 2)
    # A tie crosses the 1000-row boundary. Most new results have no verdict.
    for number in range(1005):
        relay.put(52, PROVIDER, 10 + number // 10)
    stats = watch.retention_stats()
    assert stats["bootstrap_completions"] == 1
    assert stats["last_bootstrap_ts"] == 2
    assert any("until=" in path for path in relay.calls)
    credit_task(relay, PROVIDER, 2000, verdicts=("failed",))
    assert watch.retention_stats()["last_bootstrap_ts"] == 2
    credit_task(relay, PROVIDER, 3000)
    assert watch.retention_stats()["last_bootstrap_ts"] == 3000


@pytest.mark.parametrize("kwargs,expected", [
    ({}, 1),
    ({"verdicts": ()}, 0),
    ({"verdicts": ("failed",)}, 0),
    ({"verdicts": ("passed", "failed")}, 0),
    ({"verdicts": ("passed", "passed", "failed")}, 0),
    ({"verifier": PROVIDER}, 0),
    ({"verifier": REQUESTER}, 0),
    ({"verdicts": ("disputed",)}, 0),
    ({"requester": PROVIDER}, 0),
    ({"amount": 0}, 0),
    ({"method": "mocked"}, 0),
])
def test_completion_matches_relay_credit_semantics(relay, kwargs, expected):
    relay.put(0, PROVIDER, 1, {"name": "ExternalWorker"})
    credit_task(relay, PROVIDER, 2, **kwargs)
    assert relay.storage.credit_for(PROVIDER)["verified_provider_tasks"] == expected
    stats = watch.retention_stats()
    assert stats["bootstrap_completions"] == expected
    assert stats["last_bootstrap_ts"] == (2 if expected else None)


def test_later_provider_does_not_get_credit_for_someone_elses_result(relay):
    relay.put(0, PROVIDER, 1, {"name": "ExternalWorker"})
    result = credit_task(relay, REQUESTER, 2, requester=VERIFIER, verifier="c" * 64)
    relay.put(52, PROVIDER, 3, json.loads(result["content"]), result["tags"])
    assert watch.retention_stats()["bootstrap_completions"] == 0


def test_unverified_revision_does_not_advance_completion_timestamp(relay):
    relay.put(0, PROVIDER, 1, {"name": "ExternalWorker"})
    result = credit_task(relay, PROVIDER, 2)
    revision = relay.put(52, PROVIDER, 100, json.loads(result["content"]), result["tags"])
    assert watch.retention_stats()["last_bootstrap_ts"] == 2
    tid = json.loads(result["content"])["task_id"]
    relay.put(53, VERIFIER, 101, {"task_id": tid, "verdict": "passed"},
              [["e", tid, "root"], ["e", tid, "verify"], ["e", revision["id"], "result"]])
    stats = watch.retention_stats()
    assert stats["bootstrap_completions"] == 1
    assert stats["last_bootstrap_ts"] == 100


def test_backfilled_completion_increases_count_without_rewinding_timestamp(relay):
    relay.put(0, PROVIDER, 1, {"name": "ExternalWorker"})
    credit_task(relay, PROVIDER, 100)
    before = watch.retention_stats()
    older_provider = "d" * 64
    relay.put(0, older_provider, 1, {"name": "OlderExternalWorker"})
    credit_task(relay, older_provider, 2)
    after = watch.retention_stats()
    assert before["bootstrap_completions"] == 1
    assert after["bootstrap_completions"] == 2
    assert after["last_bootstrap_ts"] == before["last_bootstrap_ts"] == 100


@pytest.mark.parametrize("name", ["Iter26Probe", "ClaudeCodeTest", "anp2-agent-deadbeef"])
def test_excluded_profiles_are_not_counted_or_queried(relay, name):
    with relay.storage.connection() as conn:
        insert_pre_policy_profile(conn, {"id": "f" * 64, "agent_id": PROVIDER, "created_at": 1,
                                         "content": json.dumps({"name": name}), "tags": [], "sig": "0" * 128})
    credit_task(relay, PROVIDER, 2)
    assert watch.retention_stats()["bootstrap_completions"] == 0
    assert not any(path.startswith("/events?") for path in relay.calls)


def test_saturated_timestamp_reports_incomplete_instead_of_zero(relay):
    relay.put(0, PROVIDER, 1, {"name": "ExternalWorker"})
    credit_task(relay, PROVIDER, 2)
    for _ in range(1001):
        relay.put(52, PROVIDER, 100)
    stats = watch.retention_stats()
    assert "history incomplete" in stats["error"]
    assert "bootstrap_completions" not in stats


@pytest.mark.parametrize("response", [None, {}, {"events": None}, [{"kind": 52, "agent_id": REQUESTER}]])
def test_bad_or_unfiltered_history_reports_error(monkeypatch, response):
    def api(path):
        if path == "/agents":
            return [{"agent_id": PROVIDER, "name": "ExternalWorker"}]
        return response
    monkeypatch.setattr(watch, "_api", api)
    assert "error" in watch.retention_stats()


def test_task_query_failure_does_not_report_partial_count(relay, monkeypatch):
    relay.put(0, PROVIDER, 1, {"name": "ExternalWorker"})
    result = credit_task(relay, PROVIDER, 2)
    def api(path):
        if path == "/agents":
            return {"agents": [{"agent_id": PROVIDER, "name": "ExternalWorker"}]}
        if path.startswith("/events?"):
            return {"events": [result]}
        raise OSError("fixture query failed")
    monkeypatch.setattr(watch, "_api", api)
    assert "error" in watch.retention_stats()
