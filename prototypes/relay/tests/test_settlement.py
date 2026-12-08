"""Status and ledger agreement using fresh signed events, including real HTTP."""

import json
import socket
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from anp2_relay import server as relay_server
from anp2_relay.crypto import generate_keypair
from anp2_relay.events import Event
from anp2_relay.server import create_app
from anp2_relay.storage import Storage
from test_credit import (
    _make_accept,
    _make_cancel,
    _make_credit_request,
    _make_result,
    _make_verify,
    _post,
    _sign,
)


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(Storage(tmp_path / "settlement.db"))) as client:
        yield client


@pytest.fixture(params=["asgi", "tcp"])
def http_client(tmp_path, request):
    """POST to an isolated relay in process and over loopback when permitted."""
    app = create_app(Storage(tmp_path / "http-settlement.db"))
    if request.param == "asgi":
        with TestClient(app) as client:
            yield client
        return
    with socket.socket() as listener:
        try:
            listener.bind(("localhost", 0))
        except PermissionError:
            pytest.skip("The sandbox prohibits local TCP listeners; ASGI POST coverage runs separately")
        config = uvicorn.Config(app, log_level="critical", access_log=False)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            end = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < end:
                time.sleep(0.01)
            assert server.started, "Local relay failed to start"
            with httpx.Client(base_url=f"http://localhost:{listener.getsockname()[1]}",
                              trust_env=False) as client:
                yield client
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive(), "Local relay failed to stop"


def _task(client, *, deadline=None):
    requester, provider, other = (generate_keypair() for _ in range(3))
    t0 = int(time.time()) - 60
    request = _make_credit_request(*requester, amount=10, ts=t0, deadline_unix=deadline)
    _post(client, request)
    return request, requester, provider, other, t0


def _credit(client, agent):
    response = client.get(f"/api/agents/{agent}/credit")
    assert response.status_code == 200
    return response.json()


def _check(client, task_id, requester, provider, other, *, status, verdict, balances, locked=0):
    response = client.get(f"/task/{task_id}")
    assert response.status_code == 200
    task = response.json()
    assert task["status"] == status
    assert (task["consensus"]["verdict"] if task["consensus"] else None) == verdict
    positions = [_credit(client, agent) for agent in
                 (requester[1], provider[1], other[1], Storage.ANP2_TREASURY_AGENT_ID)]
    assert [p["balance"] for p in positions] == balances
    assert sum(p["balance"] for p in positions) == 0
    assert positions[0]["locked"] == locked
    assert positions[0]["available"] == max(0, balances[0] - locked)
    assert positions[1]["verified_provider_tasks"] == int(balances[1] == 9)
    assert positions[2]["verified_provider_tasks"] == 0
    return task


def _assert_refused(client, event, status, code):
    response = client.post("/events", json=event)
    assert response.status_code == status, response.text
    detail = response.json()["detail"]
    assert detail["code"] == code
    return detail


@pytest.mark.parametrize("scenario", ["normal", "losing_provider_first", "mixed_verdicts"])
def test_signed_settlement_over_http(http_client, scenario):
    """Exercise the three reported cases through actual sequential HTTP POSTs."""
    client = http_client
    req, requester, provider, other, t0 = _task(client)
    tid = req["id"]
    accept = _make_accept(*provider, tid, requester[1], ts=t0 + 1)
    _post(client, accept)
    if scenario == "losing_provider_first":
        losing = _make_accept(*other, tid, requester[1], ts=t0 + 2)
        refused = _assert_refused(client, losing, 409, "task_taken")
        assert refused["winning_accept_id"] == accept["id"]
        losing_result = _make_result(*other, tid, losing["id"], requester[1], ts=t0 + 3)
        _assert_refused(client, losing_result, 409, "not_winning_provider")
    result = _make_result(*provider, tid, accept["id"], requester[1], ts=t0 + 4)
    _post(client, result)
    _post(client, _make_verify(*generate_keypair(), tid, result["id"], provider[1], ts=t0 + 5))
    task = _check(client, tid, requester, provider, other, status="verified", verdict="passed",
                  balances=[-10, 9, 0, 1])
    assert task["winning_accept_id"] == accept["id"]
    assert [r["id"] for r in task["results"]] == [result["id"]]
    if scenario == "mixed_verdicts":
        _post(client, _make_verify(*generate_keypair(), tid, result["id"], provider[1], ts=t0 + 6))
        _post(client, _make_verify(*generate_keypair(), tid, result["id"], provider[1],
                                   verdict="failed", ts=t0 + 7))
        task = _check(client, tid, requester, provider, other, status="disputed", verdict="disputed",
                      balances=[0, 0, 0, 0])
        assert task["consensus"]["verifier_count"] == 3
    balances = [0, 0, 0, 0] if scenario == "mixed_verdicts" else [-10, 9, 0, 1]
    print(f"POST scenario {scenario}: status={task['status']}, "
          f"balances(requester, A, B, treasury)={balances}, locked=0")


@pytest.mark.parametrize("case", ["no_accept", "losing_result", "wrong_accept", "wrong_result",
                                  "wrong_root", "wrong_content", "self_verify"])
def test_unrelated_or_self_attested_events_do_not_settle(client, case):
    req, requester, provider, other, t0 = _task(client)
    tid = req["id"]
    accept = _make_accept(*provider, tid, requester[1], ts=t0 + 1)
    if case != "no_accept":
        _post(client, accept)
    author = other if case == "losing_result" else provider
    result = _make_result(*author, tid, "f" * 64 if case == "wrong_accept" else accept["id"],
                          requester[1], ts=t0 + 2)
    if case == "wrong_accept":
        _assert_refused(client, result, 400, "missing_accept_reference")
    elif case in {"no_accept", "losing_result"}:
        _assert_refused(client, result, 409, "not_winning_provider")
    else:
        _post(client, result)
    verifier = provider if case == "self_verify" else generate_keypair()
    verify = _make_verify(*verifier, tid, "f" * 64 if case == "wrong_result" else result["id"],
                          provider[1], ts=t0 + 3)
    if case in {"wrong_root", "wrong_content"}:
        body = json.loads(verify["content"])
        tags = verify["tags"]
        if case == "wrong_root":
            tags[0][1] = "f" * 64
        else:
            body["task_id"] = "f" * 64
        verify = _sign(*verifier, 53, tags, json.dumps(body), t0 + 3)
    _post(client, verify)
    expected = "pending" if case == "no_accept" else (
        "accepted" if case in {"losing_result", "wrong_accept"} else "completed")
    _check(client, tid, requester, provider, other, status=expected, verdict=None,
           balances=[0, 0, 0, 0], locked=10)


def test_historical_accept_tie_uses_event_id(tmp_path):
    storage = Storage(tmp_path / "historical.db")
    client = TestClient(create_app(storage))
    req, requester, provider, other, t0 = _task(client)
    tid = req["id"]
    pairs = [(_make_accept(*agent, tid, requester[1], ts=t0 + 1), agent)
             for agent in (provider, other)]
    (winner, provider), (loser, other) = sorted(pairs, key=lambda pair: pair[0]["id"])
    # Logs from before accept-time refusal can contain both accepts and both deliveries.
    storage.insert(Event.model_validate(loser), received_at=t0 + 1)
    storage.insert(Event.model_validate(winner), received_at=t0 + 2)
    legacy_result = _make_result(*other, tid, loser["id"], requester[1], ts=t0 + 2)
    storage.insert(Event.model_validate(legacy_result), received_at=t0 + 2)
    result = _make_result(*provider, tid, winner["id"], requester[1], ts=t0 + 3)
    _post(client, result)
    _post(client, _make_verify(*generate_keypair(), tid, result["id"], provider[1], ts=t0 + 4))
    task = _check(client, tid, requester, provider, other, status="verified", verdict="passed",
                  balances=[-10, 9, 0, 1])
    assert task["winning_accept_id"] == winner["id"]


def test_neutrality_uses_the_specified_task_participants(client, monkeypatch):
    """Section 18.6 excludes requester and provider; no extra verifier roles."""
    req, requester, provider, other, t0 = _task(client)
    tid = req["id"]
    verifier = generate_keypair()
    # Use a fresh test identity, never a real treasury credential.
    monkeypatch.setattr(Storage, "ANP2_TREASURY_AGENT_ID", verifier[1])
    accept = _make_accept(*provider, tid, requester[1], ts=t0 + 1)
    _post(client, accept)
    result = _make_result(*provider, tid, accept["id"], requester[1], ts=t0 + 2)
    _post(client, result)
    _post(client, _make_verify(*verifier, tid, result["id"], provider[1], ts=t0 + 3))
    _check(client, tid, requester, provider, other, status="verified", verdict="passed",
           balances=[-10, 9, 0, 1])


@pytest.mark.parametrize("cancel_offset", [1, 3])
def test_cancel_order_agrees_even_with_later_pass(client, cancel_offset):
    req, requester, provider, other, t0 = _task(client)
    tid = req["id"]
    accept = _make_accept(*provider, tid, requester[1], ts=t0 + 2)
    # Arrival order is not event order: an earlier cancellation arrives last.
    _post(client, accept)
    result = _make_result(*provider, tid, accept["id"], requester[1], ts=t0 + 4)
    _post(client, result)
    _post(client, _make_verify(*generate_keypair(), tid, result["id"], provider[1], ts=t0 + 5))
    _post(client, _make_cancel(*requester, tid, ts=t0 + cancel_offset))
    cancelled = cancel_offset == 1
    _check(client, tid, requester, provider, other,
           status="cancelled" if cancelled else "verified", verdict=None if cancelled else "passed",
           balances=[0, 0, 0, 0] if cancelled else [-10, 9, 0, 1])


@pytest.mark.parametrize("result_case", ["missing", "losing", "late", "on_deadline"])
def test_timeout_uses_only_timely_winning_results(client, monkeypatch, result_case):
    deadline = int(time.time()) - 30
    now = deadline
    monkeypatch.setattr(relay_server, "time", SimpleNamespace(time=lambda: now))
    req, requester, provider, other, t0 = _task(client, deadline=deadline)
    tid = req["id"]
    accept = _make_accept(*provider, tid, requester[1], ts=t0 + 1)
    _post(client, accept)
    if result_case != "missing":
        result = _make_result(*(other if result_case == "losing" else provider),
                              tid, accept["id"], requester[1],
                              ts=deadline + int(result_case == "late"))
        if result_case == "losing":
            _assert_refused(client, result, 409, "not_winning_provider")
        elif result_case == "late":
            _assert_refused(client, result, 409, "delivery_past_deadline")
        else:
            _post(client, result)
            _post(client, _make_verify(*generate_keypair(), tid, result["id"], provider[1],
                                       ts=deadline + 2))
    now = deadline + 2
    passed = result_case == "on_deadline"
    _check(client, tid, requester, provider, other, status="verified" if passed else "timed_out",
           verdict="passed" if passed else None, balances=[-10, 9, 0, 1] if passed else [0, 0, 0, 0])


@pytest.mark.parametrize("verdicts", [["disputed"], ["failed"],
                                     ["passed", "failed", "passed"], ["failed", "failed", "passed"]])
def test_terminal_verdicts_release_locks_without_payment(client, verdicts):
    req, requester, provider, other, t0 = _task(client)
    tid = req["id"]
    accept = _make_accept(*provider, tid, requester[1], ts=t0 + 1)
    _post(client, accept)
    result = _make_result(*provider, tid, accept["id"], requester[1], ts=t0 + 2)
    _post(client, result)
    for i, verdict in enumerate(verdicts):
        _post(client, _make_verify(*generate_keypair(), tid, result["id"], provider[1],
                                   verdict=verdict, ts=t0 + 3 + i))
    failed = verdicts == ["failed"]
    _check(client, tid, requester, provider, other, status="verified" if failed else "disputed",
           verdict="failed" if failed else "disputed", balances=[0, 0, 0, 0])


def test_pass_without_fail_preserves_the_existing_settlement_rule(client):
    """An explicit dispute is not a failed vote in the section 18.11 formula."""
    req, requester, provider, other, t0 = _task(client)
    tid = req["id"]
    accept = _make_accept(*provider, tid, requester[1], ts=t0 + 1)
    _post(client, accept)
    result = _make_result(*provider, tid, accept["id"], requester[1], ts=t0 + 2)
    _post(client, result)
    for i, verdict in enumerate(("passed", "disputed", "disputed")):
        _post(client, _make_verify(*generate_keypair(), tid, result["id"], provider[1],
                                   verdict=verdict, ts=t0 + 3 + i))
    _check(client, tid, requester, provider, other, status="verified", verdict="passed",
           balances=[-10, 9, 0, 1])


@pytest.mark.parametrize("verdict", [None, "passed", "failed", "disputed"])
@pytest.mark.parametrize("disposition", ["release", "refund"])
def test_credit_payment_announcement_cannot_override_derivation(client, verdict, disposition):
    req, requester, provider, other, t0 = _task(client)
    tid = req["id"]
    accept = _make_accept(*provider, tid, requester[1], ts=t0 + 1)
    _post(client, accept)
    result = _make_result(*provider, tid, accept["id"], requester[1], ts=t0 + 2)
    _post(client, result)
    if verdict:
        _post(client, _make_verify(*generate_keypair(), tid, result["id"], provider[1],
                                   verdict=verdict, ts=t0 + 3))
    body = {"task_id": tid, "payment_method": "anp2_credit", "disposition": disposition}
    _post(client, _sign(*requester, 54, [["e", tid, "root"], ["e", tid, "payment"]],
                        json.dumps(body), t0 + 4))
    expected = {None: "completed", "passed": "verified", "failed": "verified", "disputed": "disputed"}[verdict]
    if verdict == "passed" and disposition == "release":
        expected = "paid"
    elif verdict == "failed" and disposition == "refund":
        expected = "refunded"
    _check(client, tid, requester, provider, other, status=expected, verdict=verdict,
           balances=[-10, 9, 0, 1] if verdict == "passed" else [0, 0, 0, 0],
           locked=10 if verdict is None else 0)
