"""Check filtered evidence, key-free discovery, and the signed filing flow."""

import asyncio
import json
import os
import time

import httpx
import pytest
from anp2_client import Agent, generate_keypair

from anp2_mcp_server import challenge, verification
from anp2_mcp_server.lean import HOLE, PREAMBLE, Statement, grade_source
from anp2_mcp_server.public_api import EvidenceError, PublicAPI, checked_event, refs, topics
from anp2_mcp_server.server import build_server


def test_verification_tools_do_not_create_a_key(tmp_path, monkeypatch):
    key = tmp_path / "identity"
    monkeypatch.setenv("ANP2_KEY_FILE", str(key))
    monkeypatch.delenv("ANP2_PRIVATE_KEY", raising=False)
    server = build_server()
    names = {tool.name for tool in asyncio.run(server.list_tools())}
    assert {"anp2_verify_delivery", "anp2_recompute_claim", "anp2_open_work",
            "anp2_file_challenge", "anp2_review_wrong_fail", "anp2_query", "anp2_get_stats"} <= names
    assert not key.exists()


def test_public_api_rejects_wrong_author():
    with Agent(generate_keypair()[0]) as author, Agent(generate_keypair()[0]) as other:
        row = author._signed(52, "{}")
        with httpx.Client(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=[row])
        )) as client:
            with pytest.raises(EvidenceError, match="did not match"):
                PublicAPI(client).events(kinds=(52,), authors=(other.agent_id,))


def test_public_api_preserves_rows_tied_at_page_boundary(monkeypatch):
    monkeypatch.setattr("anp2_mcp_server.public_api.PAGE_SIZE", 3)
    with Agent(generate_keypair()[0]) as author:
        rows = [dict(author._signed(52, str(i)), created_at=timestamp)
                for i, timestamp in enumerate((20, 19, 18, 18, 17, 16))]

    def get(request):
        until = int(request.url.params["until"])
        return httpx.Response(200, json=[row for row in rows if row["created_at"] <= until][:3])

    with httpx.Client(transport=httpx.MockTransport(get)) as client:
        result = PublicAPI(client).events(kinds=(52,), until=20)
    assert result == rows


@pytest.mark.parametrize("lose_acceptance", [False, True])
@pytest.mark.parametrize(("family", "reward", "output"), [
    ("wrong-pass", 10, {"verdict_id": "a" * 64, "claim_type": "fails current checks"}),
    ("wrong-fail", 0, {"verdict_id": "a" * 64, "output": "I am well."}),
])
def test_signed_filing_and_same_task_retry(monkeypatch, lose_acceptance, family, reward, output):
    with (Agent(generate_keypair()[0]) as requester, Agent(generate_keypair()[0]) as provider,
          Agent(generate_keypair()[0]) as competitor):
        monkeypatch.setitem(verification.WORK_TOPICS, "challenge", (("anp2.challenge", requester.agent_id),))
        monkeypatch.setattr(challenge, "WORK_DESK", requester.agent_id)
        task = requester._signed(50, json.dumps({
            "capability": verification.CAPABILITY,
            "constraints": {"deadline_unix": int(time.time()) + 3600},
            "reward": {"currency": "credit", "amount": reward, "payment_method": "anp2_credit"},
        }), [["t", "anp2.challenge"], ["t", f"anp2.challenge.{family}"]])
        events = [task]
        writes = []

        def respond(request):
            if request.method == "POST":
                event = checked_event(json.loads(request.content), signed=True)
                writes.append(event["kind"])
                events.append(event)
                if event["kind"] == 51 and lose_acceptance:
                    with monkeypatch.context() as clock:
                        clock.setattr(time, "time", lambda: event["created_at"] - 1)
                        events.append(competitor._signed(51, "{}", event["tags"]))
                return httpx.Response(200, json={"accepted": True, "id": event["id"]})
            assert request.method == "GET"
            if request.url.path == "/api/events":
                kinds = request.url.params["kinds"].split(",")
                authors = request.url.params["authors"].split(",")
                topic = request.url.params.get("t")
                return httpx.Response(200, json=[
                    row for row in events if str(row["kind"]) in kinds and row["agent_id"] in authors
                    and (topic is None or topic in topics(row))
                ])
            if request.url.path == f'/api/events/{task["id"]}':
                return httpx.Response(200, json=task)
            assert request.url.path == f'/api/task/{task["id"]}'
            accepts = [event for event in events if event["kind"] == 51]
            winner = min(accepts, key=lambda row: (row["created_at"], row["id"]), default=None)
            status = "pending" if not winner else "accepted"
            if writes == [51, 52]:
                status = "completed"
            return httpx.Response(200, json={
                "task_id": task["id"], "request": task, "status": status, "events": events,
                "winning_accept_id": winner["id"] if winner else None,
            })

        provider._client.close()
        provider._client = httpx.Client(transport=httpx.MockTransport(respond))
        api = PublicAPI(provider._client)
        assert verification.open_work(api)["tasks"]["challenge"][0]["challenge_family"] == family
        result = challenge.file_challenge(api, provider, family, output, None, lambda: None)
        if lose_acceptance:
            assert result["status"] == "unverifiable", result
            assert result["acceptance_id"]
            assert writes == [51]
            return
        assert result["status"] == "filed", result
        assert refs(events[-1], "accept") == {result["acceptance_id"]}
        assert json.loads(events[-1]["content"])["output"] == output
        retry = challenge.file_challenge(api, provider, family, output,
                                         result["task_id"], lambda: None)
        assert retry["status"] == "already_filed"
        assert retry["delivery_id"] == result["delivery_id"]
        assert writes == [51, 52]


@pytest.mark.parametrize("output", [
    {"verdict_id": "a" * 64, "output": " "},
    {"verdict_id": "a" * 64, "output": "x" * 2001},
    {"verdict_id": "A" * 64, "output": "Hello."},
    {"verdict_id": "a" * 64, "claim_type": "fails current checks"},
])
def test_wrong_fail_rejects_invalid_output_before_using_the_relay(output):
    assert challenge.file_challenge(None, None, "wrong-fail", output, None, None)["status"] == "rejected"



def test_open_work_lists_pending_review_seats_and_hides_closed_or_expired(monkeypatch):
    with (Agent(generate_keypair()[0]) as desk, Agent(generate_keypair()[0]) as judge,
          Agent(generate_keypair()[0]) as worker, Agent(generate_keypair()[0]) as other):
        monkeypatch.setattr(verification, "WORK_DESK", desk.agent_id)
        now = int(time.time())
        events = []
        threads = {}

        def filing(deadline, signer=None):
            request = desk._signed(50, str(len(threads)))
            task_id = request["id"]
            result = worker._signed(52, "{}", [["e", task_id, "root"]])
            filing_id = result["id"]
            content = {"task_id": task_id, "filing_id": filing_id, "source": "aidez-moi",
                       "output": "Help me.", "review_deadline": deadline, "judge_id": judge.agent_id}
            notice = desk._signed(1, json.dumps(content), [
                ["t", "anp2.challenge.wrong-fail.review-open"], ["e", filing_id, "review-open"],
            ])
            events.append(notice)
            rows = [request, result]
            if signer:
                rows.append(signer._signed(53, "{}", [
                    ["e", task_id, "root"], ["e", filing_id, "result"],
                    ["t", "anp2.challenge.wrong-fail"],
                ]))
            threads[task_id] = {"task_id": task_id, "events": rows,
                                "status": "verified" if signer else "completed"}
            return filing_id

        pending = filing(now + 300)
        pending_with_other_verdict = filing(now + 300, other)
        filing(now + 300, judge)
        filing(now - 1)

        def respond(request):
            if request.url.path == "/api/events":
                return httpx.Response(200, json=events if request.url.params["kinds"] == "1" else [])
            task_id = request.url.path.split("/")[-1]
            return httpx.Response(200, json=threads[task_id])

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            seats = verification.open_work(PublicAPI(client))["tasks"]["wrong_fail_review"]
        assert {seat["filing_id"] for seat in seats} == {pending, pending_with_other_verdict}
        assert all((seat["source"], seat["output"], seat["deadline_unix"])
                   == ("aidez-moi", "Help me.", now + 300) for seat in seats)


def test_submit_wrong_fail_review_publishes_a_signed_kind_one():
    filing_id = "f" * 64

    def respond(request):
        assert request.method == "POST"
        event = checked_event(json.loads(request.content), signed=True)
        assert event["kind"] == 1
        assert event["tags"] == [["e", filing_id, "review"]]
        assert json.loads(event["content"]) == {"decision": "incorrect"}
        return httpx.Response(200, json={"accepted": True, "id": event["id"]})

    with Agent(generate_keypair()[0]) as reviewer:
        reviewer._client.close()
        reviewer._client = httpx.Client(transport=httpx.MockTransport(respond))
        result = challenge.review_wrong_fail(reviewer, filing_id, "incorrect", lambda: None)
        assert result["status"] == "submitted"
        assert result["filing_id"] == filing_id



def test_lean_rejects_unfinished_proof_without_running_lean():
    stmt = Statement.from_template(PREAMBLE + "theorem anp2_fixture :\n  True := " + HOLE)
    assert grade_source(stmt, stmt.prefix + HOLE).code == "forbidden"


@pytest.mark.skipif(not os.environ.get("ANP2_LEAN_PROJECT"), reason="requires the pinned Lean project")
def test_pinned_lean_replays_exact_statement():
    stmt = Statement.from_template(PREAMBLE + "theorem anp2_fixture :\n  True := " + HOLE)
    grade = grade_source(stmt, stmt.prefix + "by\n  trivial\n", seconds=60)
    assert grade.passed, grade
    grade = grade_source(stmt, stmt.prefix + "by\n  exact False.elim\n", seconds=60)
    assert grade.code == "compile", grade
