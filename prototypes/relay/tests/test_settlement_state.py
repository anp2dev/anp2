import json

from anp2_relay.events import Event
from anp2_relay.tasks import evaluate_task

T, A, R = "a" * 64, "b" * 64, "c" * 64
REQ, PRO, VER = "1" * 64, "2" * 64, "3" * 64


def ev(id_, kind, agent, tags, content, at):
    return Event(id=id_, agent_id=agent, created_at=at, kind=kind, sig="f" * 128, tags=tags,
                 content=json.dumps(content) if isinstance(content, dict) else content)


def thread(verdict_result_ref=None, verdict_agent=VER):
    events = [
        ev(T, 50, REQ, [], {"input": "bonjour", "deadline_unix": 10**10}, 1),
        ev(A, 51, PRO, [["e", T, "root"], ["e", T, "accept"]], "", 2),
        ev(R, 52, PRO, [["e", T, "root"], ["e", T, "result"], ["e", A, "accept"]],
           {"task_id": T, "output": "hello"}, 3),
    ]
    if verdict_result_ref:
        events.append(ev("d" * 64, 53, verdict_agent,
                         [["e", T, "root"], ["e", T, "verify"], ["e", verdict_result_ref, "result"]],
                         {"task_id": T, "verdict": "passed"}, 4))
    return evaluate_task(T, events, 5)


def test_passed_verdict_settles():
    assert thread(R).settlement["state"] == "settles"


def test_no_verdict_is_awaiting():
    s = thread().settlement
    assert s["state"] == "awaiting_verdict" and s["since"] == 3


def test_short_reference_is_blocked_with_owner():
    s = thread(R[:12]).settlement
    assert s["state"] == "blocked" and s["owner"] == VER and "full event ID" in s["reason"]


def test_non_neutral_verdict_is_blocked():
    assert "requester or the provider" in thread(R, verdict_agent=REQ).settlement["reason"]
