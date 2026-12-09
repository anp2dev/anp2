import json

from anp2_relay.events import Event
from anp2_relay.storage import Storage

T, A, C, D = "a" * 64, "b" * 64, "c" * 64, "d" * 64
REQ, PRO = "1" * 64, "2" * 64


def ev(id_, kind, agent, tags, content, at):
    return Event(id=id_, agent_id=agent, created_at=at, kind=kind, sig="f" * 128, tags=tags,
                 content=json.dumps(content) if isinstance(content, dict) else content)


def test_shadow_flags_backdated_late_delivery(tmp_path):
    s = Storage(str(tmp_path / "t.db"))
    rows = [
        (ev(T, 50, REQ, [], {"input": "x", "constraints": {"deadline_unix": 100}}, 1), 1),
        (ev(A, 51, PRO, [["e", T, "root"], ["e", T, "accept"]], "", 2), 2),
        (ev(D, 52, PRO, [["e", T, "root"], ["e", T, "result"], ["e", A, "accept"]],
            {"task_id": T, "output": "y"}, 90), 160),
    ]
    with s.connection() as conn:
        for event, received in rows:
            s._write_event_rows(conn, event, received)
    out = s.ordering_shadow()
    assert out["decisions_compared"]["delivery_vs_deadline"] == 1
    assert out["disagreements"] == 1
    assert out["delivery_lateness"] == {"received_after_deadline": 1, "signed_after_deadline": 0,
                                        "both_after_deadline": 0}
    row = out["disagreement_rows"][0]
    assert row["signed_order_winner"] == "on_time" and row["arrival_order_winner"] == "late"
    assert row["arrival_minus_deadline_seconds"] == 60


def test_live_shadow_row_is_appended_at_arrival_and_never_rewritten(tmp_path):
    s = Storage(str(tmp_path / "live.db"))
    s.insert(ev(T, 50, REQ, [], {"input": "x", "constraints": {"deadline_unix": 100}}, 1), 1)
    s.insert(ev(A, 51, PRO, [["e", T, "root"], ["e", T, "accept"]], "", 2), 2)
    s.insert(ev(D, 52, PRO, [["e", T, "root"], ["e", T, "result"], ["e", A, "accept"]],
                {"task_id": T, "output": "y"}, 90), 160)
    log = s.ordering_shadow_log()
    assert log["epochs"][0]["decisions"] == {"delivery_vs_deadline": 1}
    assert log["epochs"][0]["disagreements"] == 1
    row = log["disagreement_rows"][0]
    assert row["appended_at"] == 160 and row["rule_version"] == log["current_rule_version"]
    # the same event again is a duplicate and leaves the stored row untouched
    s.insert(ev(D, 52, PRO, [["e", T, "root"], ["e", T, "result"], ["e", A, "accept"]],
                {"task_id": T, "output": "y"}, 90), 999)
    assert s.ordering_shadow_log()["disagreement_rows"][0]["appended_at"] == 160


def test_live_shadow_records_cancel_race(tmp_path):
    s = Storage(str(tmp_path / "c.db"))
    s.insert(ev(T, 50, REQ, [], {"input": "x"}, 1), 1)
    s.insert(ev(A, 51, PRO, [["e", T, "root"], ["e", T, "accept"]], "", 10), 10)
    s.insert(ev(C, 55, REQ, [["e", T, "root"], ["e", T, "cancel"]], {"task_id": T}, 5), 20)
    row = s.ordering_shadow_log()["disagreement_rows"][0]
    assert row["race"] == "cancel_vs_accept"
    assert row["signed_order_winner"] == "cancel" and row["arrival_order_winner"] == "accept"
