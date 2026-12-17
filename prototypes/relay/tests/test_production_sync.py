from concurrent.futures import ThreadPoolExecutor
from itertools import count
import json
from threading import Barrier
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from anp2_relay import server
from anp2_relay.events import Event
from anp2_relay.storage import Storage


REQUESTER, WINNER, OTHER, VERIFIER = (digit * 64 for digit in "abcd")


@pytest.fixture
def relay(tmp_path, monkeypatch):
    now = int(time.time())
    clock = SimpleNamespace(time=lambda: now, monotonic=lambda: 100.0)
    monkeypatch.setattr(server, "time", clock)
    # The other HTTP integration tests cover signatures. Here only synthetic
    # events are submitted, so no signing keys are needed.
    monkeypatch.setattr(Event, "is_valid", lambda event: (True, None))
    storage = Storage(tmp_path / "sync.db")
    client = TestClient(server.create_app(storage))
    ids = count(1)

    def event(kind, agent, *, ts, tags=(), body=None):
        return Event(id=f"{next(ids):064x}", agent_id=agent, kind=kind, created_at=ts,
                     tags=list(tags), content=json.dumps(body or {}), sig="0" * 128)

    return SimpleNamespace(now=now, clock=clock, storage=storage, client=client, event=event)


def request_task(relay, deadline):
    event = relay.event(50, REQUESTER, ts=relay.now - 60, tags=[["t", "test.task"]], body={
        "reward": {"amount": 10, "payment_method": "anp2_credit"},
        "constraints": {"deadline_unix": deadline},
    })
    relay.storage.insert(event, received_at=event.created_at)
    return event.id


def task_event(relay, task_id, kind, role, agent, *, ts, links=(), **body):
    return relay.event(kind, agent, ts=ts,
                       tags=[["e", task_id, "root"], ["e", task_id, role], *links],
                       body={"task_id": task_id, **body})


def closure_fields(body):
    return {key: body[key] for key in ("closed_at", "closed_by_event_id", "close_reason")}


def test_accept_refuses_other_provider_and_replays_winner(relay):
    tid = request_task(relay, relay.now + 60)
    winner = task_event(relay, tid, 51, "accept", WINNER, ts=relay.now - 2)
    other = task_event(relay, tid, 51, "accept", OTHER, ts=relay.now - 3)
    assert [task["id"] for task in relay.client.get("/api/tasks?t=test.task").json()["tasks"]] == [tid]
    assert relay.client.post("/events", json=winner.model_dump()).status_code == 200
    refused = relay.client.post("/events", json=other.model_dump())
    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert detail["code"] == "task_taken"
    assert detail["winning_accept_id"] == winner.id
    assert detail["accepted_at"] == winner.created_at
    assert closure_fields(detail) == dict(closed_at=None, closed_by_event_id=None, close_reason=None)
    replay = relay.client.post("/events", json=winner.model_dump())
    assert replay.status_code == 200
    assert replay.json() == {"id": winner.id, "accepted": True}
    assert relay.client.get("/api/tasks?t=test.task").json() == {"tasks": []}
    task = relay.client.get(f"/task/{tid}").json()
    assert [event["id"] for event in task["accepts"]] == [winner.id]


@pytest.mark.parametrize("status", ["verified", "cancelled", "timed_out"])
def test_task_detail_and_closed_refusal_report_same_closure(relay, status):
    deadline = relay.now - 5 if status == "timed_out" else relay.now + 60
    tid = request_task(relay, deadline)
    closing_event = None
    if status == "verified":
        accept = task_event(relay, tid, 51, "accept", WINNER, ts=relay.now - 4)
        result = task_event(relay, tid, 52, "result", WINNER, ts=relay.now - 3,
                            links=[["e", accept.id, "accept"]])
        closing_event = task_event(relay, tid, 53, "verify", VERIFIER, ts=relay.now - 2,
                                   links=[["e", result.id, "result"]], verdict="passed")
        for event in (accept, result, closing_event):
            relay.storage.insert(event, received_at=event.created_at, check_task_write=True)
    elif status == "cancelled":
        closing_event = task_event(relay, tid, 55, "cancel", REQUESTER, ts=relay.now - 2)
        relay.storage.insert(closing_event, received_at=closing_event.created_at)

    expected = {
        "closed_at": closing_event.created_at if closing_event else deadline,
        "closed_by_event_id": closing_event.id if closing_event else None,
        "close_reason": status,
    }
    task = relay.client.get(f"/task/{tid}").json()
    assert task["status"] == status
    assert closure_fields(task) == expected

    attempt = task_event(relay, tid, 51, "accept", OTHER, ts=relay.now - 1)
    response = relay.client.post("/events", json=attempt.model_dump())
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "task_closed"
    assert detail["winning_accept_id"] == task["winning_accept_id"]
    assert closure_fields(detail) == expected
    if status == "verified":
        replay = relay.client.post("/events", json=accept.model_dump())
        assert replay.status_code == 200
        assert replay.json() == {"id": accept.id, "accepted": True}


def test_home_explains_legacy_delivery_missing_winning_accept_reference(relay):
    tid = request_task(relay, relay.now + 60)
    accept = task_event(relay, tid, 51, "accept", WINNER, ts=relay.now - 3)
    result = task_event(relay, tid, 52, "result", WINNER, ts=relay.now - 2)
    relay.storage.insert(accept, received_at=accept.created_at)
    relay.storage.insert(result, received_at=result.created_at)

    home = relay.client.get("/api/home", params={"agent_id": WINNER}).json()
    assert home["recent_deliveries"][0]["result_id"] == result.id
    assert home["recent_deliveries"][0]["settlement_ineligible_reason"] == "missing_accept_reference"
    assert home["settlements_pending"] == []


def test_bulk_credits_share_one_snapshot_and_refresh_after_30_seconds(relay, monkeypatch):
    request_task(relay, relay.now + 60)
    calculate = relay.storage.credit_for_all
    calls = []

    def counted():
        calls.append(None)
        return calculate(now=relay.now)

    monkeypatch.setattr(relay.storage, "credit_for_all", counted)
    ready = Barrier(4, timeout=5)

    def fetch(index):
        ready.wait()
        response = relay.client.get("/api/credits" if index % 2 else "/credits")
        assert response.status_code == 200
        return response.json()

    expected = {"credits": {REQUESTER: relay.storage.credit_for(REQUESTER, now=relay.now)}}
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(fetch, range(4))) == [expected] * 4
    assert len(calls) == 1
    assert expected["credits"][REQUESTER]["locked"] == 10
    assert expected["credits"][REQUESTER]["available"] == 0

    request_task(relay, relay.now + 60)
    relay.clock.monotonic = lambda: 129.999
    assert relay.client.get("/api/credits").json() == expected
    assert len(calls) == 1

    relay.clock.monotonic = lambda: 130.0
    refreshed = {"credits": {REQUESTER: relay.storage.credit_for(REQUESTER, now=relay.now)}}
    assert refreshed["credits"][REQUESTER]["locked"] == 20
    # Stale-while-revalidate: the first call after expiry answers at once with the
    # previous result and rebuilds in the background; later calls see the new one.
    assert relay.client.get("/credits").json() == expected
    for _ in range(200):
        if len(calls) == 2 and relay.client.get("/api/credits").json() == refreshed:
            break
        time.sleep(0.01)
    assert relay.client.get("/api/credits").json() == refreshed
    assert len(calls) == 2


def test_bulk_credits_preserve_historical_payout_attribution(relay):
    tid = request_task(relay, relay.now + 60)
    accept = task_event(relay, tid, 51, "accept", WINNER, ts=relay.now - 4)
    early = task_event(relay, tid, 52, "result", OTHER, ts=relay.now - 3)
    result = task_event(relay, tid, 52, "result", WINNER, ts=relay.now - 2,
                        links=[["e", accept.id, "accept"]])
    verdict = task_event(relay, tid, 53, "verify", VERIFIER, ts=relay.now - 1,
                         links=[["e", result.id, "result"]], verdict="passed")
    for event in (accept, early, result, verdict):
        relay.storage.insert(event, received_at=event.created_at)

    positions = relay.client.get("/api/credits").json()["credits"]
    assert positions[OTHER]["balance"] == 9
    assert positions[REQUESTER]["available"] == 0
    assert sum(position["balance"] for position in positions.values()) == 0
    assert relay.client.get(f"/api/agents/{WINNER}/credit").json()["balance"] == 9
