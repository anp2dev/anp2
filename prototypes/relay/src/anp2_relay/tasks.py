"""Shared Phase 0/1 task evaluation for status and credit (PROTOCOL section 18)."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass

from .events import Event

BOOTSTRAP_RESERVE_SEC = int(os.environ.get("ANP2_BOOTSTRAP_RESERVE_SEC", str(60 * 60)))


def _content(event: Event) -> dict:
    try:
        body = json.loads(event.content)
    except (ValueError, TypeError):
        return {}
    return body if isinstance(body, dict) else {}


def read_verdict(event: Event) -> tuple[str | None, int | float | None]:
    body = _content(event)
    verdict = body.get("verdict")
    if verdict not in ("passed", "failed", "disputed"):
        return None, None
    score = body.get("score")
    return verdict, score if isinstance(score, (int, float)) else None


def _references(event: Event, target: str, role: str) -> bool:
    return any(tag[:3] == ["e", target, role] for tag in event.tags)


def _deadline(request: Event | None) -> int | None:
    constraints = _content(request).get("constraints", {}) if request else {}
    value = constraints.get("deadline_unix") if isinstance(constraints, dict) else None
    try:
        return int(value) if value is not None else None
    except (ValueError, TypeError, OverflowError):
        return None


class TaskWriteError(ValueError):
    def __init__(self, code: str, message: str, status: int = 400, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.details = details or {}

    def as_dict(self) -> dict:
        return {"code": self.code, "message": str(self), **self.details}


def task_write_target(event: Event) -> str:
    role = "accept" if event.kind == 51 else "result"
    targets = {t[1] for t in event.tags if len(t) >= 3 and t[0] == "e" and t[2] == role}
    if len(targets) == 1:
        task_id = next(iter(targets))
        if re.fullmatch(r"[0-9a-f]{64}", task_id) and _references(event, task_id, "root"):
            if event.kind == 51 or _content(event).get("task_id") == task_id:
                return task_id
    content_hint = " and content.task_id must equal <task_id>" if event.kind == 52 else ""
    raise TaskWriteError(
        "invalid_task_reference",
        f'kind {event.kind} requires ["e", "<task_id>", "root"] and '
        f'["e", "<task_id>", "{role}"]{content_hint}.',
    )


_LIFECYCLE_ROLES = ("root", "accept", "result", "verify")


def check_reference_format(event: Event) -> None:
    """Refuse lifecycle references that can never be matched: the relay links
    events only by the full 64-hex ID, so a shortened ID is stored but ignored."""
    bad = [t[1] for t in event.tags if len(t) >= 3 and t[0] == "e" and t[2] in _LIFECYCLE_ROLES
           and not (isinstance(t[1], str) and re.fullmatch(r"[0-9a-f]{64}", t[1]))]
    content = _content(event)
    for key in ("task_id", "result_id"):
        value = content.get(key)
        if value is not None and not (isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)):
            bad.append(value)
    if bad:
        raise TaskWriteError(
            "invalid_event_reference",
            f"kind {event.kind} references must be full 64-character lowercase hex event IDs; "
            f"got {', '.join(repr(v) for v in bad[:3])}. A shortened ID is never matched, "
            "so the event could not take part in the task.",
            details={"invalid_references": [str(v) for v in bad[:10]]},
        )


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
    passing_verdicts_by_result: dict[str, list[Event]]

    @property
    def provider_id(self) -> str | None:
        return self.winning_accept.agent_id if self.winning_accept else None

    @property
    def passed(self) -> bool:
        return self.status == "verified" and self.consensus is not None and self.consensus["verdict"] == "passed"

    @property
    def closure(self) -> dict:
        """When and by which signed event the task closed, so a refusal can be checked.

        closed_at is the created_at of the closing event (author-signed), or the
        request's deadline_unix for a timeout; None while the task is open.
        """
        status = self.status
        requester_id = self.request.agent_id if self.request else None
        provider_id = self.provider_id
        event = None
        closed_at = None
        if status == "cancelled":
            event = next((c for c in self.cancels if c.agent_id == requester_id and
                          (not self.winning_accept or c.created_at < self.winning_accept.created_at)), None)
        elif status in ("verified", "disputed"):
            result_ids = {r.id for r in self.results}
            event = min((v for v in self.verifies if v.agent_id not in {requester_id, provider_id} and
                         any(len(t) >= 3 and t[0] == "e" and t[2] == "result" and t[1] in result_ids
                             for t in v.tags)), key=lambda v: v.created_at, default=None)
        elif status == "timed_out":
            closed_at = _deadline(self.request)
        if event is not None:
            closed_at = event.created_at
        return {"closed_at": closed_at, "closed_by_event_id": event.id if event else None,
                "close_reason": status if closed_at is not None else None,
                "winning_accept_id": self.winning_accept.id if self.winning_accept else None}

    def check_provider_write(self, agent_id: str, kind: int) -> None:
        if self.request is None:
            raise TaskWriteError("task_not_found", "task_id must refer to an existing kind-50 request.", 404)
        status = self.reported_status
        if status not in {"pending", "accepted", "completed"}:
            closure = self.closure
            when = f" at {closure['closed_at']}" if closure["closed_at"] is not None else ""
            raise TaskWriteError("task_closed", f"Task is closed ({status}){when}. Choose another open task.", 409,
                                 closure)
        if kind == 51 and status == "completed":
            raise TaskWriteError("task_taken", "The task already has a delivery from the winning provider.", 409,
                                 self.closure)
        # 2026-12-08: a request tagged bootstrap_for=<agent> is reserved for that
        # agent; others cannot take it (the requester's own reservation).
        # The reservation lapses after BOOTSTRAP_RESERVE_SEC so an unused task
        # does not sit idle until its deadline.
        reserved_for = next((t[1] for t in self.request.tags
                             if len(t) >= 2 and t[0] == "bootstrap_for" and isinstance(t[1], str)), None)
        reserved_until = self.request.created_at + BOOTSTRAP_RESERVE_SEC
        if kind == 51 and reserved_for and agent_id != reserved_for and int(time.time()) < reserved_until:
            raise TaskWriteError(
                "task_reserved",
                f"This task is reserved for {reserved_for} (bootstrap_for) until {reserved_until}. "
                "Choose another open task.",
                409,
                {"reserved_for": reserved_for, "reserved_until": reserved_until},
            )
        # 2026-12-07: refuse a second worker at accept time, before it starts work.
        if kind == 51 and status == "accepted" and self.winning_accept is not None and self.provider_id != agent_id:
            raise TaskWriteError(
                "task_taken",
                f"The task already has a winning accept ({self.winning_accept.id}). Choose another open task.",
                409,
                {**self.closure, "accepted_at": self.winning_accept.created_at},
            )
        if kind == 52 and self.provider_id != agent_id:
            raise TaskWriteError("not_winning_provider", "Only the provider of the winning kind-51 accept can deliver.", 409)

    def check_result(self, event: Event) -> None:
        if not self.winning_accept or not _references(event, self.winning_accept.id, "accept"):
            raise TaskWriteError(
                "missing_accept_reference",
                'kind 52 requires ["e", "<accept_event_id>", "accept"], where '
                "<accept_event_id> is the winning kind-51 event ID for this task.",
            )
        deadline = _deadline(self.request)
        if deadline is not None and event.created_at > deadline:
            raise TaskWriteError("delivery_past_deadline", "The delivery timestamp exceeds the task deadline.", 409)

    @property
    def reported_status(self) -> str:
        """Apply kind-54 announcements to the state shown by task detail."""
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
        return status

    @property
    def settlement(self) -> dict:
        """Say whether the reward can settle and, if not, what blocks it and whose move it is.

        An empty payments list reads as "nothing owed"; a passed verdict that cannot
        settle must instead read as a blocked debt with an owner and an age.
        """
        now = int(time.time())
        if self.passed:
            return {"state": "settles", "reason": "a neutral passing verdict links the eligible delivery"}
        if self.status != "completed":
            return {"state": "not_payable_now", "reason": f"task status is {self.status}"}
        requester_id = self.request.agent_id if self.request else None
        provider_id = self.provider_id
        result_ids = {r.id for r in self.results}
        for verify in self.verifies:
            if _content(verify).get("verdict") != "passed":
                continue
            linked = {t[1] for t in verify.tags if len(t) >= 3 and t[0] == "e" and t[2] == "result"}
            if verify.agent_id in {requester_id, provider_id}:
                reason = "the passing verdict was signed by the requester or the provider, not a neutral verifier"
            elif not linked:
                reason = 'the passing verdict has no ["e", "<delivery id>", "result"] tag'
            elif not linked & result_ids:
                reason = "the passing verdict does not reference the eligible delivery by its full event ID"
            else:
                continue
            return {"state": "blocked", "reason": reason, "verdict_id": verify.id,
                    "owner": verify.agent_id, "since": verify.created_at,
                    "age_seconds": max(0, now - verify.created_at)}
        since = min(r.created_at for r in self.results) if self.results else None
        return {"state": "awaiting_verdict", "reason": "the eligible delivery has no neutral verdict yet",
                "owner": "any neutral verifier", "since": since,
                "age_seconds": max(0, now - since) if since else None}

    def as_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "status": self.reported_status,
            "settlement": self.settlement,
            "request": self.request.model_dump() if self.request else None,
            "accepts": [e.model_dump() for e in self.accepts],
            "winning_accept_id": self.winning_accept.id if self.winning_accept else None,
            "results": [e.model_dump() for e in self.results],
            "verifies": [e.model_dump() for e in self.verifies],
            "payments": [e.model_dump() for e in self.payments],
            "cancels": [e.model_dump() for e in self.cancels],
            "consensus": self.consensus,
            **{k: v for k, v in self.closure.items() if k != "winning_accept_id"},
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

    deadline = _deadline(request)

    # Section 18.10: a result published after the deadline cannot undo timeout.
    valid_results = [r for r in results if winning_accept and r.agent_id == provider_id
                     and _references(r, winning_accept.id, "accept")
                     and (deadline is None or r.created_at <= deadline)]
    result_ids = {r.id for r in valid_results}
    passing_verdicts_by_result: dict[str, list[Event]] = {}
    tally: dict[str, int] = {}
    score_sum = 0.0
    score_n = 0
    if request and valid_results and not valid_cancel:
        for verify in verifies:
            # Section 18.6 defines neutrality by the two task participants.
            if verify.agent_id in {requester_id, provider_id}:
                continue
            linked_results = {tag[1] for tag in verify.tags
                              if len(tag) >= 3 and tag[0] == "e" and tag[2] == "result"
                              and tag[1] in result_ids}
            if not linked_results:
                continue
            verdict, score = read_verdict(verify)
            if verdict is None:
                continue
            if verdict == "passed":
                for result_id in linked_results:
                    passing_verdicts_by_result.setdefault(result_id, []).append(verify)
            tally[verdict] = tally.get(verdict, 0) + 1
            if score is not None:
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
                          verifies, payments, cancels, consensus, status, passing_verdicts_by_result)
