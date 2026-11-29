"""Shared Phase 0/1 task evaluation for status and credit (PROTOCOL section 18)."""

from __future__ import annotations

import json
from dataclasses import dataclass

from .events import Event


def _content(event: Event) -> dict:
    try:
        body = json.loads(event.content)
    except (ValueError, TypeError):
        return {}
    return body if isinstance(body, dict) else {}


def _references(event: Event, target: str, role: str) -> bool:
    return any(tag[:3] == ["e", target, role] for tag in event.tags)


@dataclass
class TaskEvaluation:
    task_id: str
    events: list[Event]
    request: Event | None
    accepts: list[Event]
    winning_accept: Event | None
    results: list[Event]
    verifies: list[Event]
    payments: list[Event]
    cancels: list[Event]
    consensus: dict | None
    status: str

    @property
    def provider_id(self) -> str | None:
        return self.winning_accept.agent_id if self.winning_accept else None

    @property
    def passed(self) -> bool:
        return self.status == "verified" and self.consensus is not None and self.consensus["verdict"] == "passed"

    def as_dict(self) -> dict:
        """Keep the task API shape; kind 54 only decorates the derived state."""
        status = self.status
        if self.payments and self.request:
            disposition = _content(self.payments[-1]).get("disposition")
            reward = _content(self.request).get("reward", {})
            is_credit = isinstance(reward, dict) and reward.get("payment_method") == "anp2_credit"
            # Section 18.11: an announcement cannot override credit derivation.
            if is_credit:
                if self.passed and disposition == "release":
                    status = "paid"
                elif (self.status == "timed_out" or
                      (self.status == "verified" and not self.passed)) and disposition == "refund":
                    status = "refunded"
            elif status != "cancelled":
                if disposition == "release":
                    status = "paid"
                elif disposition == "refund":
                    status = "refunded"
        return {
            "task_id": self.task_id,
            "status": status,
            "request": self.request.model_dump() if self.request else None,
            "accepts": [e.model_dump() for e in self.accepts],
            "winning_accept_id": self.winning_accept.id if self.winning_accept else None,
            "results": [e.model_dump() for e in self.results],
            "verifies": [e.model_dump() for e in self.verifies],
            "payments": [e.model_dump() for e in self.payments],
            "cancels": [e.model_dump() for e in self.cancels],
            "consensus": self.consensus,
            "events": [e.model_dump() for e in self.events],
        }


def evaluate_task(task_id: str, thread: list[Event], now: int) -> TaskEvaluation:
    """Resolve the winner, results, verdict, cancellation and timeout once.

    Sections 18.4-18.7 bind results to the winning accept and verdicts to
    those results. Section 18.11 uses neutral passes with no neutral fails;
    mixed passes and failures are disputed regardless of their relative counts.
    Trust-weighted M-of-N remains deferred in Phase 0/1.
    """
    events = sorted(thread, key=lambda e: (e.created_at, e.id))
    request = next((e for e in events if e.kind == 50 and e.id == task_id), None)
    roles = {51: "accept", 52: "result", 53: "verify", 54: "payment", 55: "cancel"}
    grouped: dict[int, list[Event]] = {kind: [] for kind in roles}
    for event in events:
        role = roles.get(event.kind)
        if role is None or not _references(event, task_id, "root"):
            continue
        if not _references(event, task_id, role):
            continue
        if event.kind != 51 and _content(event).get("task_id") != task_id:
            continue
        grouped[event.kind].append(event)
    accepts, results, verifies, payments, cancels = (grouped[k] for k in (51, 52, 53, 54, 55))
    winning_accept = accepts[0] if request and accepts else None
    requester_id = request.agent_id if request else None
    provider_id = winning_accept.agent_id if winning_accept else None

    # A later accept cannot undo an earlier valid requester cancellation.
    valid_cancel = next((c for c in cancels if requester_id == c.agent_id and
                         (not winning_accept or c.created_at < winning_accept.created_at)), None)

    constraints = _content(request).get("constraints", {}) if request else {}
    deadline = constraints.get("deadline_unix") if isinstance(constraints, dict) else None
    try:
        deadline = int(deadline) if deadline is not None else None
    except (ValueError, TypeError, OverflowError):
        deadline = None

    # Section 18.10: a result published after the deadline cannot undo timeout.
    valid_results = [r for r in results if winning_accept and r.agent_id == provider_id
                     and _references(r, winning_accept.id, "accept")
                     and (deadline is None or r.created_at <= deadline)]
    result_ids = {r.id for r in valid_results}
    tally: dict[str, int] = {}
    score_sum = 0.0
    score_n = 0
    if request and valid_results and not valid_cancel:
        for verify in verifies:
            # Section 18.6 defines neutrality by the two task participants.
            if verify.agent_id in {requester_id, provider_id}:
                continue
            if not any(_references(verify, result_id, "result") for result_id in result_ids):
                continue
            body = _content(verify)
            verdict = body.get("verdict")
            if verdict not in ("passed", "failed", "disputed"):
                continue
            tally[verdict] = tally.get(verdict, 0) + 1
            score = body.get("score")
            if isinstance(score, (int, float)):
                score_sum += float(score)
                score_n += 1

    consensus = None
    if tally:
        if "passed" in tally and "failed" in tally:
            verdict = "disputed"
        elif "passed" in tally:
            verdict = "passed"
        elif "failed" in tally:
            verdict = "failed"
        else:
            verdict = "disputed"
        consensus = {"verdict": verdict, "score": score_sum / score_n if score_n else None,
                     "verifier_count": sum(tally.values())}

    if not request:
        status = "unknown"
    elif valid_cancel:
        status = "cancelled"
    elif consensus:
        status = "disputed" if consensus["verdict"] == "disputed" else "verified"
    elif valid_results:
        status = "completed"
    elif deadline is not None and now > deadline:
        status = "timed_out"
    elif winning_accept:
        status = "accepted"
    else:
        status = "pending"

    return TaskEvaluation(task_id, events, request, accepts, winning_accept, valid_results,
                          verifies, payments, cancels, consensus, status)
