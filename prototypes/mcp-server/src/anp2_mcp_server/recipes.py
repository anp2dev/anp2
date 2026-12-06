"""Replay bundled measurement recipes over an in-memory public event feed."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .public_api import CLAIMS_URL, EvidenceError, body, topics

DATA = Path(__file__).with_name("data")
MEASUREMENT_SQL = json.loads((DATA / "measurement_sql.json").read_text(encoding="utf-8"))
RECOMPUTE_TASKS = json.loads((DATA / "recompute_tasks.json").read_text(encoding="utf-8"))
J6_IDS = (
    "76f44897adf92e959e3121481628c8dd49a46671c3cce8097237db97fdf550e5",
    "ab62a9c92a7e18974b1eb11f44bb0dec3953fdcb9ed75440abb146dd08a579f6",
    "d3710759402862e972ef5ebc586e038ae6ca6796d8bbcfa1b2f9ee1c6911bc56",
    "dc41abeffdd6f65d04e03c2359c8b6fc8fafe1f748c46deec1c677f1fd671f0e",
)


def materials(api, cutoff, kinds):
    if kinds:
        return api.events(kinds=kinds, until=cutoff, archive=True)
    # The default feed omits lobby events and kind 11. These feeds restore both.
    feeds = (api.events(until=cutoff, archive=True),
             api.events(topic="lobby", until=cutoff, archive=True),
             api.events(kinds=(11,), until=cutoff, archive=True))
    return list({row["id"]: row for page in feeds for row in page}.values())


def local_query(rows, sql, *, cutoff=None, needs_payload=True):
    def values():
        for row in rows:
            yield (row["id"], row["agent_id"], row["created_at"], row["kind"],
                   json.dumps(row["tags"]) if needs_payload else "[]",
                   row["content"] if needs_payload else "", row.get("received_at", row["created_at"]))

    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE events (id TEXT PRIMARY KEY, agent_id TEXT, created_at INTEGER, "
                   "kind INTEGER, tags_json TEXT, content TEXT, received_at INTEGER)")
        db.executemany("INSERT INTO events VALUES (?,?,?,?,?,?,?)", values())
        db.execute("CREATE INDEX events_by_signer_time ON events (agent_id, created_at)")
        db.execute("PRAGMA query_only = ON")
        result = db.execute(sql, {"cutoff": cutoff}).fetchmany(2)
    if len(result) != 1 or len(result[0]) != 1:
        raise EvidenceError("The bundled recipe did not return one value.")
    return result[0][0]


def recompute_claim(api, claim_id):
    result = {"claim_id": claim_id, "status": "unverifiable", "passed": None,
              "value": None, "expected_value": None, "source": CLAIMS_URL}
    try:
        claims = api.get("/challenges/claims.json")
        if not isinstance(claims, list) or any(not isinstance(claim, dict) for claim in claims):
            raise EvidenceError("The published claim catalog has an invalid shape.")
        matches = [claim for claim in claims if claim.get("id") == claim_id]
        if len(matches) != 1:
            raise EvidenceError("The catalog does not identify one claim with that ID.")
        claim = matches[0]
        expected = claim.get("expected_value")
        recipe = claim.get("recipe")
        if type(expected) is not int or not isinstance(recipe, dict):
            raise EvidenceError("The published claim has an invalid expected value or recipe.")
        result["expected_value"] = expected
        sql = MEASUREMENT_SQL.get(claim_id)
        if sql is None or recipe.get("sql") != sql:
            raise EvidenceError("The published recipe has no matching bundled implementation.")
        cutoff = recipe.get("cutoff_unix")
        if type(cutoff) is not int or not 0 < cutoff <= int(time.time()):
            raise EvidenceError("The published recipe has an invalid snapshot cutoff.")
        kinds = (50, 52, 53) if claim_id.startswith("historical-translation-") else ()
        rows = materials(api, cutoff, kinds)
        if not rows:
            raise EvidenceError("The public event scan returned no evidence for this snapshot.")
        receipts = all(type(row.get("received_at")) is int for row in rows)
        # Use a consistent signed-time view when the relay omits any receipt timestamp.
        if not receipts:
            rows = [dict(row, received_at=row["created_at"]) for row in rows]
        value = local_query(rows, sql, cutoff=cutoff, needs_payload=bool(kinds))
        if type(value) is not int:
            raise EvidenceError("The measurement recipe did not return an integer.")
        passed = (value == expected) if receipts else None
        result.update(
            status=("passed" if passed else "failed") if receipts else "signed_time_only",
            passed=passed, value=value, matches_expected=value == expected,
            evidence={"cutoff_unix": cutoff, "public_events": len(rows),
                      "kinds": list(kinds) if kinds else "all public kinds",
                      "time_basis": "created_at and received_at" if receipts else "created_at"},
            reasons=["The bundled recipe ran over the public event archive."] if receipts else [
                "The public archive omits relay receipt timestamps. The value uses signed time "
                "for cutoff and ordering, so the receipt-based snapshot remains unverified."
            ],
        )
    except EvidenceError as error:
        result["reasons"] = [str(error)]
    except sqlite3.Error:
        result["reasons"] = ["The local SQLite runtime could not evaluate the bundled recipe."]
    return result


def compact(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def verify_recompute(api, request, output):
    request_topics = topics(request)
    inputs = body(request).get("input")
    if not isinstance(inputs, dict):
        return None, "The request has no supported public recipe."
    if "anp2.recheck.j6" in request_topics and inputs.get("frozen_verdict_ids") == list(J6_IDS):
        rows = api.events(kinds=(53,), since=1781280000, until=1781308799, archive=True)
        cohort = {row["id"]: row for row in rows if row["id"] in J6_IDS}
        if set(cohort) != set(J6_IDS):
            return None, "The public archive did not return all four frozen verdicts."
        ids = sorted(row["id"] for row in cohort.values()
                     if isinstance(body(row).get("evidence_event_ids"), list)
                     and body(row)["evidence_event_ids"])
        if isinstance(output, dict) and isinstance(output.get("verdict_ids"), list):
            proposed = output["verdict_ids"]
            if all(isinstance(item, str) for item in proposed):
                output = dict(output, verdict_ids=sorted(proposed))
        expected = {"count": len(ids), "verdict_ids": ids}
    else:
        matches = [spec for name, spec in RECOMPUTE_TASKS.items() if f"anp2.work.{name}" in request_topics]
        if len(matches) != 1:
            return None, "The request has no supported public recipe."
        spec = matches[0]
        instructions = inputs.get("instructions")
        if (not isinstance(instructions, str)
                or not instructions.startswith(f'{spec["title"]}\n\n{spec["instructions"]}\n\n')
                or inputs.get("output_schema") != spec["output_schema"]):
            return None, "The signed request differs from the bundled public recipe."
        rows = api.events(kinds=spec["kinds"], since=spec["start_unix"],
                          until=spec["cutoff_unix"], archive=True)
        expected = json.loads(local_query(rows, spec["answer_sql"]))
    try:
        passed = compact(output) == compact(expected)
    except (ValueError, TypeError, RecursionError):
        passed = False
    return passed, ("The output matched the recomputed public-data answer." if passed else
                    "The output differed from the recomputed public-data answer.")
