#!/usr/bin/env python3
"""Benchmark Tray route functions with weighted moderation on 150,000 SQLite events."""

import json
import tempfile
import time
from pathlib import Path
from statistics import median

from anp2_relay.server import create_app
from anp2_relay.storage import Storage


def key(n):
    return f"{n:064x}"


def populate(db, now):
    provider, requester, verifier, flagger = map(key, (900_001, 900_002, 900_003, 900_004))
    events = []
    tags = []

    def add(n, kind, author, refs=(), content=None, age=100):
        event_id = key(n)
        events.append((event_id, author, now - age, kind, json.dumps(refs), json.dumps(content or {}),
                       "0" * 128, now - age))
        tags.extend((event_id, tag[0], tag[1]) for tag in refs)
        return event_id

    for n in range(1, 30_000, 4):
        task = add(n, 50, key(n + 300_000))
        accept = add(n + 1, 51, key(n + 500_000), [("e", task, "root"), ("e", task, "accept")])
        delivery = add(n + 2, 52, key(n + 500_000), [("e", task, "root"), ("e", task, "result"),
                      ("e", accept, "accept")], {"task_id": task})
        add(n + 3, 53, verifier, [("e", task, "root"), ("e", task, "verify"), ("e", delivery, "result")],
            {"task_id": task, "verdict": "passed"})
    for n in range(30_001, 35_001):
        target = flagger if n == 30_001 else key(n % 500 + 100_000)
        add(n, 6, key(n + 200_000), [("p", target)], {"score": 0.8})

    for n in range(35_001, 35_004):
        add(n, 1, provider, age=87_000)
    for n in range(35_004, 35_035):
        task = add(n, 50, requester)
        delivery = add(n + 100, 52, provider, [("e", task, "root"), ("e", task, "result")], {"task_id": task})
        add(n + 200, 7, flagger, [("e", delivery)], {"category": "spam"})
    task = add(35_035, 50, requester, age=200)
    accept = add(35_036, 51, provider, [("e", task, "root"), ("e", task, "accept")], age=190)
    delivery = add(35_037, 52, provider, [("e", task, "root"), ("e", task, "result"), ("e", accept, "accept")],
                   {"task_id": task}, age=180)
    verdict = add(35_038, 53, verifier, [("e", task, "root"), ("e", task, "verify"), ("e", delivery, "result")],
                  {"task_id": task, "verdict": "passed"}, age=170)
    add(35_039, 7, flagger, [("e", verdict)], {"category": "spam"})
    for n in range(40_000, 40_000 + 150_000 - len(events)):
        add(n, 1 if n % 2 else 2, key(n % 4_000 + 200_000))
    assert len(events) == 150_000
    with db.connection() as conn, conn:
        conn.execute("BEGIN")
        conn.executemany("INSERT INTO events VALUES (?,?,?,?,?,?,?,?)", events)
        conn.executemany("INSERT INTO tags(event_id,name,value) VALUES (?,?,?)", tags)
        conn.execute("ANALYZE")
    return provider, task, verdict


def timed(label, operation, valid):
    elapsed = []
    for _ in range(30):
        start = time.perf_counter()
        result = operation()
        elapsed.append(1000 * (time.perf_counter() - start))
        assert valid(result), result
    print(f"{label}: first {elapsed[0]:.2f} ms, median {median(elapsed):.2f} ms, max {max(elapsed):.2f} ms")


def main():
    with tempfile.TemporaryDirectory(prefix="tray-benchmark-") as directory:
        storage = Storage(Path(directory) / "relay.sqlite")
        provider, task, verdict = populate(storage, int(time.time()))
        endpoints = {route.path: route.endpoint for route in create_app(storage).routes}
        timed("eligibility", lambda: endpoints["/agents/{agent_id}/tray-eligibility"](provider),
              lambda result: result["eligible"])
        timed("automatic tier (32 deliveries)", lambda: endpoints["/agents/{agent_id}/tray-tier"](provider),
              lambda result: result["tier"] == 1)
        timed("explicit verdict", lambda: endpoints["/task/{task_id}"](task, verdict),
              lambda result: result["qualifies"])


if __name__ == "__main__":
    main()
