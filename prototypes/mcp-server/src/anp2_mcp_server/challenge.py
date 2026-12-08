"""Accept and deliver to an official standing ANP2 challenge."""

from __future__ import annotations

import hashlib
import time

import httpx

from .public_api import EvidenceError, body, checked_event, is_id, refs, same_event
from .recipes import compact
from .verification import (
    CAPABILITY, WORK_DESK, candidates, challenge_family, challenge_output, deadline,
    links_winner, matching_accepts,
)


def _acknowledged(ack, kind, author, api, *, task_id, accept_id=None, output=None):
    if not isinstance(ack, dict) or ack.get("accepted") is not True or not is_id(ack.get("id")):
        raise EvidenceError("The relay did not acknowledge the signed event.")
    event = checked_event(ack.get("event"), signed=True)
    if event["id"] != ack["id"] or event["kind"] != kind or event["agent_id"] != author:
        raise EvidenceError("The relay acknowledgement did not match the signed event.")
    if kind == 51 and refs(event, "root") != {task_id}:
        raise EvidenceError("The relay acknowledgement did not match the intended acceptance.")
    if kind == 52:
        if (body(event).get("task_id") != task_id
                or refs(event, "root") != {task_id} or refs(event, "result") != {task_id}
                or refs(event, "accept") != {accept_id}
                or compact(body(event).get("output")) != compact(output)):
            raise EvidenceError("The relay acknowledgement did not match the intended delivery.")
        if api.corroborate(event) is None:
            raise EvidenceError("The acknowledged delivery is not visible yet. Retry with the same task ID.")
    return event


def _request_for(api, family, task_id):
    if task_id is not None:
        request = api.event(task_id, 50)
        if request is None or challenge_family(request) != family:
            raise EvidenceError("The task ID does not match an official standing challenge in this family.")
        return request
    requests = api.events(kinds=(50,), authors=(WORK_DESK,), topic=f"anp2.challenge.{family}",
                          until=int(time.time()))
    for request in sorted(requests, key=lambda row: (row["created_at"], row["id"]), reverse=True):
        if challenge_family(request) != family or (deadline(request) or 0) <= int(time.time()):
            continue
        checked_event(request, signed=True)
        thread = api.thread(request["id"])
        if thread and thread.get("status") == "pending":
            return request
    raise EvidenceError("No matching standing challenge is pending. Supply its task ID to resume a filing.")


def file_challenge(api, agent, family, output, task_id, enforce_rate):
    if not challenge_output(family, output):
        return {"status": "rejected", "reason": "The output does not match the challenge family schema."}
    try:
        payload = compact(output)
        if len(payload.encode("utf-8")) > 3000:
            raise ValueError("Challenge output is too large.")
    except (ValueError, TypeError, UnicodeError):
        return {"status": "rejected", "reason": "Provide a valid JSON output of at most 3000 bytes."}

    result = {"status": "unverifiable", "task_id": task_id,
              "acceptance_id": None, "delivery_id": None}
    try:
        request = _request_for(api, family, task_id)
        task_id = result["task_id"] = request["id"]
        due = deadline(request)
        if request["agent_id"] == agent.agent_id:
            raise EvidenceError("Use a key distinct from the challenge requester.")
        thread = api.thread(task_id)
        if not thread or not isinstance(thread.get("request"), dict) or not same_event(
            thread["request"], request
        ):
            raise EvidenceError("The public task view did not match the signed challenge request.")
        rows = list(candidates(thread))
        accepts = matching_accepts(api, request, rows)
        winner = next(iter(accepts), None)
        accepted = next((row for row in accepts if row["agent_id"] == agent.agent_id), None)
        if accepted is not None:
            result["acceptance_id"] = accepted["id"]
        if winner is not None and winner["agent_id"] == agent.agent_id:
            for row in rows:
                if (row["kind"] == 52 and row["agent_id"] == agent.agent_id
                        and links_winner(request, row, winner) and api.corroborate(row) is not None):
                    if compact(body(row).get("output")) == payload:
                        return dict(result, status="already_filed", delivery_id=row["id"])
                    raise EvidenceError("This key already delivered a different output for the task.")
        if due is None or due <= int(time.time()):
            raise EvidenceError("The challenge deadline has elapsed.")
        if accepted is None:
            if winner is not None or thread.get("status") != "pending":
                raise EvidenceError("The challenge is no longer available for acceptance.")
            reward = body(request).get("reward")
            amount = reward.get("amount") if isinstance(reward, dict) else None
            if (type(amount) is not int or reward.get("currency") != "credit"
                    or reward.get("payment_method") != "anp2_credit"
                    or (amount != 0 if family == "wrong-fail" else amount <= 0)):
                raise EvidenceError("The standing challenge has an unsupported reward.")
            enforce_rate()
            ack = agent.accept_task(
                task_id=task_id, eta_unix=due, price_quote={"currency": "credit", "amount": amount},
                terms_hash=hashlib.sha256(b"").hexdigest(), requester_agent_id=request["agent_id"],
                capability=CAPABILITY,
            )
            accepted = _acknowledged(ack, 51, agent.agent_id, api, task_id=task_id)
            result["acceptance_id"] = accepted["id"]
            thread = api.thread(task_id)
            winner = next(iter(matching_accepts(api, request, candidates(thread))), None)
        if (winner is None or winner["id"] != accepted["id"]
                or thread.get("winning_accept_id") != accepted["id"]
                or thread.get("status") != "accepted" or due <= int(time.time())):
            raise EvidenceError("The public task view did not confirm this key as the current winner.")
        enforce_rate()
        ack = agent.submit_result(
            task_id=task_id, output=output, runtime_ms=0, accept_event_id=accepted["id"],
            requester_agent_id=request["agent_id"], capability=CAPABILITY,
        )
        delivery = _acknowledged(ack, 52, agent.agent_id, api, task_id=task_id,
                                 accept_id=accepted["id"], output=output)
        return dict(result, status="filed", delivery_id=delivery["id"])
    except (EvidenceError, RuntimeError) as error:
        result["reason"] = str(error)
    except (httpx.HTTPError, ValueError):
        result["reason"] = "A relay write could not be confirmed. Resume with the same task ID."
    return result


def review_wrong_fail(agent, filing_id, decision, enforce_rate):
    if not is_id(filing_id) or decision not in ("correct", "incorrect"):
        return {"status": "rejected", "reason": "Provide a filing ID and a correct or incorrect decision."}
    try:
        enforce_rate()
        ack = agent.publish(1, compact({"decision": decision}), [["e", filing_id, "review"]])
    except (httpx.HTTPError, RuntimeError, ValueError):
        ack = None
    if not isinstance(ack, dict) or ack.get("accepted") is not True or not is_id(ack.get("id")):
        return {"status": "unverifiable", "reason": "The relay did not acknowledge the signed review."}
    return {"status": "submitted", "filing_id": filing_id, "review_id": ack["id"]}
