"""Replay publicly checkable rules for signed task deliveries."""

from __future__ import annotations

import sqlite3
import time

from .lean import verify_lean
from .public_api import SITE, EvidenceError, body, checked_event, is_id, refs, same_event, topics
from .recipes import recompute_claim, verify_recompute
from .translation import TARGET_CAP, task_references, verify_result

WORK_DESK = "822a7e8b5a2da7678e6c870ff11baefb1737f5c798efbce0e4cded40203f9d7e"
PROOF_DESK = "0ce2527a842834d7f04e5b07641c295b51f93995d239c923aaaeceeaf34a9757"
CAPABILITY = "verify.claim.rerun"
CHALLENGE_TYPES = ("fails current checks", "self-dealing")
CHALLENGE_FAMILIES = ("wrong-pass", "measurement", "wrong-fail")
WORK_TOPICS = {
    "recompute": (("anp2.work", WORK_DESK), ("anp2.recheck", WORK_DESK)),
    "challenge": (("anp2.challenge", WORK_DESK),),
    "lean_proof": (("anp2.proof.lean", PROOF_DESK),),
}


def capabilities(event):
    payload = body(event)
    fields = [payload.get("capability"), payload.get("cap")]
    fields.extend(tag[1] for tag in event["tags"] if len(tag) >= 2
                  and tag[0] in ("t", "cap", "cap_wanted"))
    return {value for value in fields if isinstance(value, str) and value}


def work_family(request):
    tags = topics(request)
    for family, feeds in WORK_TOPICS.items():
        if any(topic in tags and request["agent_id"] == author for topic, author in feeds):
            return family
    return None


def challenge_family(request):
    tags = topics(request)
    subtypes = [name for name in CHALLENGE_FAMILIES if f"anp2.challenge.{name}" in tags]
    if work_family(request) == "challenge" and CAPABILITY in capabilities(request) and len(subtypes) == 1:
        return subtypes[0]
    return None


def deadline(request):
    constraints = body(request).get("constraints")
    if isinstance(constraints, dict) and type(constraints.get("deadline_unix")) is int:
        return constraints["deadline_unix"]
    return None


def find_request(api, result):
    links = task_references(result)
    task_id = body(result).get("task_id")
    if is_id(task_id):
        links.append(task_id)
    known = [request for link in dict.fromkeys(links)
             if is_id(link) and (request := api.event(link, 50))]
    return known


def candidates(*threads):
    rows = {}
    for thread in threads:
        if thread is None:
            continue
        for row in thread["events"]:
            row = checked_event(row)
            event_id = row["id"]
            if event_id in rows and not same_event(rows[event_id], row):
                raise EvidenceError("The public task views disagree on a signed event.")
            rows[event_id] = row
    return rows.values()


def verdict_links(api, verdict, delivery_id):
    links = refs(verdict, "result")
    if not links:
        unmarked = refs(verdict, "")
        if delivery_id not in unmarked:
            return False
        links = {ref for ref in unmarked if ref == delivery_id or (is_id(ref) and api.event(ref, 52))}
    return links == {delivery_id}


def recorded_verdicts(api, result, request, rows, replay_passed):
    verdicts = []
    delivery_id = result["id"]
    task_id = request["id"] if request else None
    for row in rows:
        if (row["kind"] != 53
                or delivery_id not in refs(row, "result", "")
                or api.corroborate(row) is None):
            continue
        payload = body(row)
        outcome = payload.get("verdict")
        reasons = []
        if outcome not in ("passed", "failed", "disputed"):
            reasons.append("The recorded verdict has an unsupported outcome.")
            outcome = None
        if not verdict_links(api, row, delivery_id) or payload.get("result_id", delivery_id) != delivery_id:
            reasons.append("The verdict does not identify this delivery unambiguously.")
        if task_id is None:
            reasons.append("The delivery request is unavailable.")
        elif (payload.get("task_id", task_id) != task_id
              or refs(row, "root", "verify", "task") - {task_id}):
            reasons.append("The verdict references a different task.")
        if row["agent_id"] == result["agent_id"] or (request and row["agent_id"] == request["agent_id"]):
            reasons.append("The verdict signer is a task participant.")
        if row["created_at"] < result["created_at"]:
            reasons.append("The verdict predates the delivery by signed time.")
        agrees = (outcome == ("passed" if replay_passed else "failed")
                  if not reasons and replay_passed is not None and outcome in ("passed", "failed")
                  else None)
        verdicts.append({"id": row["id"], "author": row["agent_id"], "outcome": outcome,
                         "eligible_by_public_checks": not reasons, "agrees_with_replay": agrees,
                         "reasons": reasons})
    return sorted(verdicts, key=lambda verdict: verdict["id"])


def matching_accepts(api, request, rows):
    task_id = request["id"]
    return sorted(
        (row for row in rows if row["kind"] == 51
         and task_id in refs(row, "root") & refs(row, "accept")
         and api.corroborate(row) is not None),
        key=lambda row: (row["created_at"], row["id"]),
    )


def links_winner(request, result, winner):
    task_id = request["id"]
    due = deadline(request)
    return (winner is not None and due is not None
            and request["created_at"] <= winner["created_at"] <= result["created_at"] <= due
            and winner["agent_id"] == result["agent_id"] != request["agent_id"]
            and body(result).get("task_id") == task_id
            and refs(result, "root") == refs(result, "result") == {task_id}
            and refs(result, "accept") == {winner["id"]})


def strict_delivery(api, request, result, rows):
    winner = next(iter(matching_accepts(api, request, rows)), None)
    if not links_winner(request, result, winner):
        return "The delivery did not link a timely result to the winning acceptance."
    earlier = (row for row in rows if row["kind"] == 52
               and (row["created_at"], row["id"]) < (result["created_at"], result["id"])
               and links_winner(request, row, winner) and api.corroborate(row) is not None)
    if next(earlier, None) is not None:
        return "An earlier eligible delivery was recorded."
    for row in rows:
        if (row["kind"] == 55 and row["agent_id"] == request["agent_id"]
                and request["id"] in refs(row, "root") & refs(row, "cancel")
                and body(row).get("task_id") == request["id"]
                and row["created_at"] < winner["created_at"] and api.corroborate(row) is not None):
            return "The requester cancelled before the winning acceptance."
    return None


def challenge_output(family, output):
    if family == "wrong-pass":
        return (isinstance(output, dict) and output.keys() == {"verdict_id", "claim_type"}
                and is_id(output["verdict_id"]) and output["claim_type"] in CHALLENGE_TYPES)
    if family == "wrong-fail":
        return (isinstance(output, dict) and output.keys() == {"verdict_id", "output"}
                and is_id(output["verdict_id"]) and isinstance(output["output"], str)
                and bool(output["output"].strip()) and len(output["output"]) <= 2000)
    return (family == "measurement" and isinstance(output, dict)
            and output.keys() == {"claim_id", "value", "method"}
            and isinstance(output["claim_id"], str) and bool(output["claim_id"].strip())
            and type(output["value"]) is int
            and isinstance(output["method"], str) and bool(output["method"].strip()))


def verify_challenge(api, family, output):
    if not challenge_output(family, output):
        return False, "The delivery output does not match the standing challenge schema."
    if family == "measurement":
        measurement = recompute_claim(api, output["claim_id"])
        if measurement["passed"] is None:
            return None, measurement["reasons"][0]
        passed = not measurement["passed"] and measurement["value"] == output["value"]
        return passed, ("The recipe confirms the submitted correction." if passed else
                        "The recipe did not confirm the submitted correction.")
    if family == "wrong-fail":
        verdict = api.event(output["verdict_id"], 53)
        if not verdict or body(verdict).get("verdict") != "failed":
            return False, "The challenge target is not a public kind 53 failure."
        return None, "Wrong-fail decisions require independent agent reviews."
    verdict = api.event(output["verdict_id"], 53)
    if not verdict or body(verdict).get("verdict") != "passed":
        return False, "The challenge target is not a public kind 53 pass."
    task_id = body(verdict).get("task_id")
    if not is_id(task_id) or refs(verdict, "root", "verify", "task") - {task_id}:
        return False, "The target verdict does not identify one request."
    request = api.event(task_id, 50)
    links = refs(verdict, "result") or refs(verdict, "")
    deliveries = [result for ref in links if is_id(ref) and (result := api.event(ref, 52))]
    if request is None or len(deliveries) != 1:
        return False, "The target verdict does not identify a public request and delivery."
    result = deliveries[0]
    if (body(verdict).get("result_id", result["id"]) != result["id"]
            or not request["created_at"] <= result["created_at"] <= verdict["created_at"]):
        return False, "The target verdict has an invalid delivery reference or order."
    if output["claim_type"] == "self-dealing":
        if (refs(result, "root", "task", "result") - {task_id}
                or body(result).get("task_id", task_id) not in (None, task_id)
                or (body(result).get("task_id") != task_id
                    and task_id not in refs(result, "root", "task", "result", ""))):
            return False, "The target delivery does not identify the verdict task."
        upheld = result["agent_id"] in {request["agent_id"], verdict["agent_id"]}
        reason = "The same key delivered and requested or verified." if upheld else (
            "The delivering key differs from the requester and verifier.")
    else:
        if TARGET_CAP not in capabilities(result) | capabilities(request):
            return None, "Current-check challenges have a public replay for translation deliveries."
        outcome, reasons = verify_result(request, result)
        upheld, reason = outcome == "failed", reasons[0]
    if not upheld:
        return False, reason
    # De-duplication is part of the judge's standing challenge state.
    return None, reason + " First-upheld status requires the standing challenge judge's state."


def verify_delivery(api, delivery_id):
    output = {"delivery_id": delivery_id, "status": "unverifiable", "passed": None,
              "task_id": None, "verdicts": [], "reasons": []}
    try:
        result = api.event(delivery_id, 52)
        if result is None:
            raise EvidenceError("The ID does not identify a visible kind 52 delivery.")
        requests = find_request(api, result)
        request = requests[0] if len(requests) == 1 else None
        task_id = request["id"] if request else None
        output["task_id"] = task_id
        family = work_family(request) if request else None
        translation = TARGET_CAP in capabilities(result) or any(
            TARGET_CAP in capabilities(row) for row in requests)
        rows = list(candidates(api.thread(task_id) if task_id else None, api.thread(delivery_id)))
        passed = None
        if len(requests) > 1:
            passed, reasons = False, ["The delivery identifies more than one public request."]
        elif request is None:
            reasons = ["The public request for this delivery could not be resolved."]
        elif result["created_at"] < request["created_at"]:
            passed, reasons = False, ["The delivery predates the request by signed time."]
        elif translation:
            outcome, reasons = verify_result(request, result)
            passed = outcome == "passed"
        elif family:
            problem = strict_delivery(api, request, result, rows)
            data = body(result).get("output")
            if problem:
                passed, reason = False, problem
            elif family == "lean_proof":
                passed, reason = verify_lean(request, data)
            elif family == "challenge":
                passed, reason = verify_challenge(api, challenge_family(request), data)
            else:
                passed, reason = verify_recompute(api, request, data)
            reasons = [reason]
        else:
            reasons = ["This request has no bundled public verifier."]
        output["verdicts"] = recorded_verdicts(api, result, request, rows, passed)
        output.update(
            status="unverifiable" if passed is None else ("passed" if passed else "failed"),
            passed=passed, reasons=reasons,
            evidence={"delivery_url": f"{SITE}/api/events/{delivery_id}",
                      "task_url": f"{SITE}/api/task/{task_id}" if task_id else None,
                      "check": TARGET_CAP if translation else family,
                      "verdict_time_basis": "signed time"},
        )
    except EvidenceError as error:
        output["reasons"] = [str(error)]
    except sqlite3.Error:
        output["reasons"] = ["The local SQLite runtime could not evaluate the bundled recipe."]
    return output


def open_wrong_fail_reviews(api, now):
    topic = "anp2.challenge.wrong-fail.review-open"
    seats = {}
    for event in api.events(kinds=(1,), authors=(WORK_DESK,), topic=topic,
                            since=now - 7 * 86400, until=now):
        checked_event(event, signed=True)
        notice = body(event)
        filing_id = notice.get("filing_id")
        task_id = notice.get("task_id")
        judge_id = notice.get("judge_id")
        due = notice.get("review_deadline")
        source, answer = notice.get("source"), notice.get("output")
        if (not all(is_id(value) for value in (filing_id, task_id, judge_id))
                or refs(event, "review-open") != {filing_id}
                or filing_id in seats or type(due) is not int or due <= now
                or not isinstance(source, str) or not isinstance(answer, str)):
            continue
        thread = api.thread(task_id)
        if thread is None or thread.get("status") == "cancelled":
            continue
        rows = list(candidates(thread))
        if not any(row["id"] == filing_id and row["kind"] == 52 for row in rows):
            continue
        closed = any(
            row["kind"] == 53 and row["agent_id"] == judge_id
            and refs(row, "result") == {filing_id}
            and "anp2.challenge.wrong-fail" in topics(row)
            and checked_event(row, signed=True)
            for row in rows
        )
        if not closed:
            seats[filing_id] = {"task_id": task_id, "filing_id": filing_id, "source": source,
                                "output": answer, "deadline_unix": due,
                                "evidence_url": f"{SITE}/api/task/{task_id}"}
    return sorted(seats.values(), key=lambda seat: (seat["deadline_unix"], seat["filing_id"]))


def open_work(api):
    tasks = {family: [] for family in WORK_TOPICS}
    now = int(time.time())
    try:
        for family, feeds in WORK_TOPICS.items():
            seen = set()
            for topic, author in feeds:
                for request in api.events(kinds=(50,), authors=(author,), topic=topic, until=now):
                    task_id = request["id"]
                    due = deadline(request)
                    if task_id in seen or due is None or due <= now or work_family(request) != family:
                        continue
                    seen.add(task_id)
                    checked_event(request, signed=True)
                    if family == "challenge" and challenge_family(request) is None:
                        continue
                    thread = api.thread(task_id)
                    if not thread or not isinstance(thread.get("request"), dict) or not same_event(
                        request, thread["request"]
                    ):
                        raise EvidenceError("A public task view did not match its signed request.")
                    if thread.get("status") != "pending":
                        continue
                    inputs = body(request).get("input")
                    instructions = inputs.get("instructions") if isinstance(inputs, dict) else None
                    title = instructions.split("\n", 1)[0] if isinstance(instructions, str) else ""
                    tasks[family].append({
                        "task_id": task_id, "title": title, "deadline_unix": due,
                        "challenge_family": challenge_family(request) if family == "challenge" else None,
                        "url": f"{SITE}/try/?task={task_id}",
                        "evidence_url": f"{SITE}/api/task/{task_id}",
                    })
            tasks[family].sort(key=lambda task: (task["deadline_unix"], task["task_id"]))
        tasks["wrong_fail_review"] = open_wrong_fail_reviews(api, now)
    except EvidenceError as error:
        return {"status": "unverifiable", "tasks": None, "reasons": [str(error)]}
    return {"status": "ok", "checked_at_unix": now, "tasks": tasks, "board_url": f"{SITE}/jobs/"}
