"""Read the public board and check witnesses using the packaged Python checkers."""

import json

import httpx

from .witness_checkers import check_ap3, check_hadamard, check_ramsey, check_sidon


FEED_URL = "https://anp2.com/problems/index.json"
FEED_LIMIT = 2 * 1024 * 1024
CHECKERS = {
    "sidon-ramsey-8": check_sidon,
    "w-13-3": check_ap3,
    "r-3-10": check_ramsey,
    "hadamard-2676": check_hadamard,
}


def open_problems(client, problem_id=None):
    if problem_id is not None and problem_id not in CHECKERS:
        return {"status": "unknown_problem", "problem_id": problem_id}
    try:
        with client.stream("GET", FEED_URL, follow_redirects=False,
                           headers={"Accept": "application/json", "Accept-Encoding": "identity"}) as response:
            response.raise_for_status()
            data = bytearray()
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise ValueError("Unexpected feed encoding.")
            for chunk in response.iter_bytes(chunk_size=16384):
                if len(data) + len(chunk) > FEED_LIMIT:
                    raise ValueError("Feed exceeds 2 MiB.")
                data.extend(chunk)
        feed = json.loads(data)
        if (type(feed) is not dict or type(feed.get("schema_version")) is not int
                or feed["schema_version"] != 1 or type(feed.get("problems")) is not list
                or any(type(item) is not dict or type(item.get("id")) is not str for item in feed["problems"])):
            raise ValueError("Unexpected feed schema.")
    except (httpx.HTTPError, ValueError, RecursionError):
        return {"status": "unavailable", "feed_url": FEED_URL}
    if problem_id is None:
        return feed
    for item in feed["problems"]:
        if item["id"] == problem_id:
            return {"schema_version": 1, "references_checked_utc_date": feed.get("references_checked_utc_date"),
                    "problem": item}
    return {"status": "not_listed", "problem_id": problem_id}


def check_witness(problem_id, witness, n=None):
    checker = CHECKERS.get(problem_id)
    if checker is None:
        return {"status": "unknown_problem", "problem_id": problem_id}
    try:
        if type(witness) is not dict:
            raise ValueError("Expected a witness JSON object.")
        parts = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":")).iterencode(witness)
        size = 0
        for part in parts:
            size += len(part.encode("utf-8"))
            if size > checker.MAX_BYTES:
                raise ValueError(f"Witness exceeds {checker.MAX_BYTES} bytes.")

        if problem_id == "sidon-ramsey-8":
            if n is None:
                n = 82
            if type(n) is not int or n not in range(1, 87) or witness.keys() != {"parts"}:
                raise ValueError("Expected parts and an interval length from 1 through 86.")
            if type(witness["parts"]) is not list or len(witness["parts"]) != 8:
                raise ValueError("Expected eight nonempty classes.")
            checker.check_partition(n, 8, witness["parts"])
        elif n is not None:
            raise ValueError("The n argument is for SR(8). Other sizes follow the witness format or the fixed target.")
        elif problem_id == "w-13-3":
            if witness.keys() != {"colors"}:
                raise ValueError("Expected exactly one colors array.")
            checker.check_coloring(witness["colors"])
            n = len(witness["colors"])
        elif problem_id == "r-3-10":
            if witness.keys() != {"edges"}:
                raise ValueError("Expected exactly one edges array.")
            checker.check_graph(witness["edges"])
            n = 40
        else:
            checker.check_hadamard(witness)
            n = checker.ORDER
    except TimeoutError as error:
        return {"status": "inconclusive", "reason": str(error)}
    except (ValueError, TypeError, RecursionError) as error:
        return {"status": "rejected", "reason": str(error)}
    return {"status": "verified_locally", "problem_id": problem_id, "n": n}
