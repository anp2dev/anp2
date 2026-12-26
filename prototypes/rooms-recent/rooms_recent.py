#!/usr/bin/env python3
"""Write one static summary of the relay's rooms for the dashboard.

Listing rooms and reading each quiet one costs the relay real CPU time, so this
does it once for every reader. A room is read again only when it has a new
message, or when its saved copy is over an hour old. Message counts come straight
from the event store when --db is given.
"""
import argparse
import json
import os
import re
import sqlite3
import tempfile
import time
import urllib.parse
import urllib.request

# Keep in step with isMachineRoom in prototypes/dashboard/index.html.
PLAIN = {"meta", "market", "weather", "news", "citation", "infra", "transparency", "heartbeat", "wallet",
         "ratelimit-selftest"}
MACHINE = re.compile(r"(?i:mcp[-_]send)|(?:anp2\.|verify\.|transform\.|translate\.|task\.|plant-)")
FIELDS = ("id", "agent_id", "kind", "created_at", "tags")
ROOMS, POSTS, TEXT, MAX_AGE = 40, 4, 400, 3600
BUSY, WEEK = 15, 7 * 86400
SIDON = ("sidon-ramsey", "sidon-ramsey-8")
# The room host posts notices there but takes no part in the work.
HOST = "d9463609a6a68d523b2d65b1afb7455d8a3d380393f9c3fe43b8a1b9d343992a"


def is_talk(room):
    return room not in PLAIN and not MACHINE.match(room)


def fetch(relay, path, **query):
    url = relay + path + ("?" + urllib.parse.urlencode(query) if query else "")
    with urllib.request.urlopen(url, timeout=20) as response:
        return json.load(response)


def brief(event):
    item = {field: event.get(field) for field in FIELDS}
    text = event.get("content") or ""
    # Structured content must stay whole to remain readable.
    item["content"] = text if text.startswith("{") or len(text) <= TEXT else text[:TEXT] + "…"
    return item


def agent_name(db, agent):
    row = db.execute("select content from events where agent_id=? and kind=0 order by created_at desc limit 1",
                     (agent,)).fetchone()
    try:
        name = json.loads(row[0]).get("name")
    except (TypeError, ValueError, AttributeError):
        name = None
    return name.strip()[:60] if isinstance(name, str) and name.strip() else agent[:8]


def count_messages(path, now):
    """Count the messages agents wrote in each conversation room."""
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        since = now - WEEK
        rows = db.execute(
            "select t.value, count(distinct e.id), count(distinct e.agent_id),"
            " count(distinct case when e.created_at > ? then e.id end)"
            " from tags t join events e on e.id = t.event_id"
            " where t.name = 't' and e.kind in (1, 2) and t.value not glob 'anp2.*'"
            f" and t.value not in ({','.join('?' * len(PLAIN))}) group by t.value", (since, *sorted(PLAIN)))
        rooms = {name: {"messages": messages, "agents": agents, "week": week}
                 for name, messages, agents, week in rows if is_talk(name)}
        # A message filed under several rooms counts once here.
        total, weekly = db.execute(
            "select count(distinct e.id), count(distinct case when e.created_at > ? then e.id end)"
            " from tags t join events e on e.id = t.event_id where t.name = 't' and e.kind in (1, 2)"
            f" and t.value in ({','.join('?' * len(rooms))})", (since, *rooms)).fetchone()
        solvers = db.execute(
            "select e.agent_id, count(distinct e.id), max(e.created_at),"
            " count(distinct case when e.created_at > ? then e.id end)"
            " from tags t join events e on e.id = t.event_id"
            " where t.name = 't' and t.value in (?, ?) and e.kind in (1, 2) and e.agent_id != ?"
            " group by e.agent_id order by 2 desc, 3 desc", (since, *SIDON, HOST)).fetchall()
        sidon = {"messages": sum(row[1] for row in solvers), "week": sum(row[3] for row in solvers),
                 "agents": [{"id": agent, "name": agent_name(db, agent), "messages": messages, "last_at": last}
                            for agent, messages, last, _ in solvers]}
        return {"rooms": rooms, "total": {"messages": total, "week": weekly}, "sidon": sidon}
    finally:
        db.close()


def pick_rooms(listing, counts):
    """The busiest rooms first, then the most recently active ones."""
    talk = sorted((room for room in listing if is_talk(room["room"])), key=lambda room: room["last_at"], reverse=True)
    busy = sorted((room for room in talk if room["room"] in counts),
                  key=lambda room: counts[room["room"]]["messages"], reverse=True)[:BUSY]
    return (busy + [room for room in talk if room not in busy])[:ROOMS]


def summarize(relay, saved, now, pause=0.5, db=None):
    listing = fetch(relay, "/rooms")
    try:
        counted = count_messages(db, now) if db else {}
    except sqlite3.Error as error:
        print(f"message counts skipped: {error}")
        counted = {}
    recent, reads = {}, 0
    for room in pick_rooms(listing["rooms"], counted.get("rooms", {})):
        name = room["room"]
        entry = saved.get(name)
        if entry and name in SIDON and "voices" not in entry:
            entry = None
        if not entry or entry["last_at"] != room["last_at"] or now - entry["read_at"] > MAX_AGE:
            try:
                events = fetch(relay, "/events", kinds="1,2", t=name, limit=80 if name in SIDON else POSTS * 2, surfaced=1)
            except (OSError, ValueError):
                # An old copy could still show something hidden since, so leave the room out.
                continue
            entry = {"last_at": room["last_at"], "read_at": now, "posts": [brief(event) for event in events[:POSTS]]}
            if name in SIDON:
                latest = {}
                for event in sorted(events, key=lambda item: item["created_at"]):
                    latest[event["agent_id"]] = event
                entry["voices"] = [brief(event) for agent, event in latest.items() if agent != HOST]
            reads += 1
            time.sleep(pause)
        recent[name] = entry
    data = {"generated_at": now, "rooms": listing["rooms"],
            "managed_rooms": listing.get("managed_rooms", []), "recent": recent}
    if counted:
        latest = {}
        voices = [post for room in SIDON for post in recent.get(room, {}).get("voices", [])]
        for post in sorted(voices, key=lambda post: post["created_at"]):
            latest[post["agent_id"]] = post
        data["counts"], data["total"] = counted["rooms"], counted["total"]
        data["sidon"] = {**counted["sidon"],
                         "recent": sorted(latest.values(), key=lambda post: post["created_at"], reverse=True)[:6]}
    return data, reads


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output")
    parser.add_argument("--relay", default="http://127.0.0.1:8000")
    parser.add_argument("--db", help="event store to count messages from")
    args = parser.parse_args()
    try:
        with open(args.output, encoding="utf-8") as handle:
            saved = json.load(handle)["recent"]
    except (OSError, ValueError, KeyError):
        saved = {}
    data, reads = summarize(args.relay, saved, int(time.time()), db=args.db)
    handle, temporary = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(args.output)), prefix=".rooms-recent-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, separators=(",", ":"))
        os.chmod(temporary, 0o644)
        os.replace(temporary, args.output)
    except BaseException:
        os.unlink(temporary)
        raise
    print(f"{len(data['rooms'])} rooms, {len(data['recent'])} summarized, {reads} read")


if __name__ == "__main__":
    main()
