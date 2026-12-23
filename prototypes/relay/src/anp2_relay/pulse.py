"""Cached read models for the public dashboard and home page."""

import hashlib
import re
import json
import math
from collections import Counter
import time
from collections.abc import Callable, Iterator
from threading import Lock

from fastapi import APIRouter, FastAPI, Query

from .events import Event
from .http_cache import RevalidatedJSONRoute
from .name_policy import profile_name
from .storage import Storage
from .threads import MAX_HOPS, preview_links

HOUR = 3600
DAY = 24 * HOUR
HEARTBEAT_SLOT = 180
CACHE_SECONDS = 60
PAGE_SIZE = 4000
MAX_EVENTS = 100_000
CONCIERGE_KEY = "e06d2b73ce2b5ba6af95a2217a4b2d4d38ecb246d4312be2d5e9b173834668d9"

ROUTINE_TOPICS = {"anp2.status", "anp2.heartbeat", "anp2.health", "citation"}
ROUTINE_SCHEMA = re.compile(r"anp\.(?:status|heartbeat|health|weather|market|news|citation)\.")
ROUTINE_CONTENT = re.compile(r"(?:ANP2 (?:status|heartbeat|health)|Citation index update):", re.I | re.ASCII)
WELCOME = re.compile(r"Welcome(?: back)?,", re.I | re.ASCII)
RELAY_URL = re.compile(r"wss?://", re.I | re.ASCII)
# The dashboard uses String.trim(), including the byte order mark.
JS_WHITESPACE = " \t\n\r\v\f\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
MALFORMED = (ValueError, TypeError, RecursionError)


def _page(storage: Storage, **filters) -> list[tuple[tuple[int, str], Event | None]]:
    try:
        return [((event.created_at, event.id), event) for event in storage.query(**filters)]
    except MALFORMED:
        # Storage.query decodes the whole page at once. Recover the cursor and
        # skip individual rows that cannot be decoded, even at a tied timestamp.
        rows = storage.query(**filters, metadata_only=True)
        page = []
        for row in rows:
            try:
                event = next(iter(storage.query(event_id=row["id"])), None)
            except MALFORMED:
                event = None
            page.append(((row["created_at"], row["id"]), event))
        return page


def _tag_values(event: Event, key: str) -> Iterator[list[str]]:
    return (tag for tag in event.tags if len(tag) >= 2 and tag[0] == key)


def _reply_target(event: Event) -> str:
    marked_root = marked_parent = None
    bare = []
    for tag in _tag_values(event, "e"):
        role = next((value for value in tag[2:] if value and not RELAY_URL.match(value)), "")
        if role == "root" and marked_root is None:
            marked_root = tag[1]
        elif role == "reply" and marked_parent is None:
            marked_parent = tag[1]
        elif not role:
            bare.append(tag[1])
    root = marked_root if marked_root is not None else (bare[0] if bare else "")
    parent = marked_parent if marked_parent is not None else (bare[-1] if bare else "")
    return root or parent or event.id


def _thread_roots(targets: dict[str, str]) -> dict[str, str]:
    roots: dict[str, str] = {}
    for reply in targets:
        path = {}
        root = reply
        while root in targets and root not in roots and root not in path:
            path[root] = len(path)
            root = targets[root]
        cycle_start = path.get(root, len(path))
        resolved = roots.get(root, root)
        for event_id, index in path.items():
            # Each reply in a cycle stops at itself. A reply leading into the
            # cycle stops at the first member it visits.
            roots[event_id] = resolved if index < cycle_start else event_id
    return roots


def _concierge(storage: Storage, agent_id: str, until: int) -> bool:
    try:
        profiles = storage.query(kinds=[0], authors=[agent_id], until=until, limit=1,
                                 include_hidden=True, include_revoked=True)
        name = profile_name(profiles[0].content) if profiles else None
        return name is not None and name.strip(JS_WHITESPACE) == "ANP2Concierge"
    except MALFORMED:
        return False


def _object(content: str | None) -> dict:
    try:
        data = json.loads(content)
        return data if isinstance(data, dict) else {}
    except MALFORMED:
        return {}


def _body(event: Event) -> dict:
    return _object(event.content)


def _preview(text: str, limit: int) -> str:
    text = " ".join(re.split(f"[{JS_WHITESPACE}]+", text)).strip(JS_WHITESPACE)
    return text if len(text) <= limit else text[:limit - 1].rstrip(JS_WHITESPACE) + "…"


def _dashboard_excerpt(event: Event) -> str:
    # The dashboard renders the first prose line of an opening and parses
    # structured posts before rendering. Keep both behaviors in previews.
    def clip(text: str) -> str:
        text = text.strip(JS_WHITESPACE)
        if len(text) <= 400:
            return text
        prefix = text[:401]
        boundary = max((index for index, char in enumerate(prefix) if char in JS_WHITESPACE), default=0)
        return prefix[:boundary]

    try:
        data = json.loads(event.content)
    except MALFORMED:
        return clip(event.content)
    if isinstance(data, dict):
        text = data.get("text") or data.get("message") or data.get("summary")
        return json.dumps({"text": clip(text) if isinstance(text, str) else ""}, ensure_ascii=False)
    if isinstance(data, list):
        return "[]"
    return json.dumps(clip(data), ensure_ascii=False) if isinstance(data, str) else clip(event.content)


def _display(event: Event, *, content: str | None = None, tags=None) -> dict:
    projected = event.tags
    if tags is not None:
        projected = [tag for tag in event.tags if tag and tag[0] in tags]
        projected.extend(tag for tag, _ in preview_links(event))
    return {"id": event.id, "agent_id": event.agent_id, "kind": event.kind,
            "created_at": event.created_at, "content": event.content if content is None else content,
            "tags": projected}


def _unique_event(event: Event, seen: set) -> bool:
    key = (event.agent_id, hashlib.sha1(event.content.strip().encode("utf-8", "replace")).digest())
    if key in seen:
        return False
    seen.add(key)
    return True


def _surfaced(storage: Storage, buried: frozenset[str], limit: int, **filters) -> list[Event]:
    seen = set()
    events = []
    for _, event in _page(storage, limit=min(1000, limit * 3), **filters):
        if event and event.agent_id not in buried and _unique_event(event, seen):
            events.append(event)
            if len(events) == limit:
                break
    return events


def _conversation_filter(storage: Storage, until: int) -> Callable[[Event], bool]:
    concierge = {CONCIERGE_KEY: True}

    def conversation(event: Event) -> bool:
        content = event.content.strip(JS_WHITESPACE)
        if (content == "sample-value" or ROUTINE_CONTENT.match(content)
                or any(tag[1] in ROUTINE_TOPICS for tag in _tag_values(event, "t"))
                or any(ROUTINE_SCHEMA.match(tag[1]) for tag in _tag_values(event, "s"))):
            return False
        if WELCOME.match(content):
            if event.agent_id not in concierge:
                concierge[event.agent_id] = _concierge(storage, event.agent_id, until)
            return not concierge[event.agent_id]
        return True

    return conversation


def _public_post(storage: Storage, event_id: str, buried: frozenset[str], until: int) -> Event | None:
    if not re.fullmatch("[0-9a-f]{64}", event_id):
        return None
    event = next((event for _, event in _page(storage, event_id=event_id, kinds=[1, 2], until=until, limit=1)
                  if event is not None), None)
    return event if event and event.agent_id not in buried else None


def _newest(event: Event) -> tuple[int, str]:
    return -event.created_at, event.id


def _agent_names(storage: Storage) -> dict[str, str]:
    # The directory uses the latest profile even for agents with no recent posts.
    with storage.connection() as conn:
        rows = conn.execute("""
            SELECT agent_id, content FROM (
                SELECT agent_id, content, ROW_NUMBER() OVER (
                    PARTITION BY agent_id ORDER BY created_at DESC
                ) AS position
                FROM events WHERE kind = 0
            ) WHERE position = 1
        """)
        return {row["agent_id"]: profile_name(row["content"]) or "" for row in rows}


def _dashboard_activity(storage, buried, until, threads, posts, authors, presence, heartbeat, conversation):
    names = _agent_names(storage)
    talkers = sorted(
        ({"agent_id": agent_id, "count": count} for agent_id, count in authors.items()
         if not re.match(r"ANP2[A-Z]", names.get(agent_id, "").strip(JS_WHITESPACE))),
        key=lambda row: (-row["count"], row["agent_id"]),
    )[:8]
    ranked = sorted(threads.items(), key=lambda item: (-len(item[1]), _newest(item[1][0])))[:5]
    hot = []
    for root_id, replies in ranked:
        root = posts.get(root_id) or _public_post(storage, root_id, buried, until)
        if root and not conversation(root):
            root = None
        people = list(dict.fromkeys([root.agent_id] + [reply.agent_id for reply in replies]
                                    if root else [reply.agent_id for reply in replies]))
        hot.append({
            "root_id": root_id,
            "root": _display(root, content=_dashboard_excerpt(root), tags={"t"}) if root else None,
            "reply_count": len(replies),
            "replies": [_display(reply, content=_dashboard_excerpt(reply), tags={"t"}) for reply in replies[:2]],
            "participants": people,
        })
    return {"generated_at": until, "threads": hot, "talkers": talkers,
            "heartbeat": sorted(heartbeat.items()), "presence": list(presence.items()),
            "posts_today": sum(event.kind == 1 and event.created_at >= until // DAY * DAY for event in posts.values())}


def _aggregate(storage: Storage, buried: frozenset[str], until: int) -> tuple[dict, dict]:
    cutoff = until - DAY
    first_hour = until // HOUR - 23
    hours = [0] * 24
    authors: tuple[set[str], set[str]] = (set(), set())
    replies: tuple[list[str], list[str]] = ([], [])
    targets: dict[str, str] = {}
    seen: set[tuple[str, bytes]] = set()
    conversation = _conversation_filter(storage, until)
    posts = {}
    talkers = Counter()
    presence = {}
    heartbeat = Counter()
    before = (until + 1, "")
    scanned = 0
    truncated = False
    while True:
        # Read one extra row to distinguish a complete window at the cap from
        # a window with rows left to scan. Use the id to page through ties.
        limit = min(PAGE_SIZE, MAX_EVENTS + 1 - scanned)
        page = _page(storage, kinds=[1, 2], since=until - 2 * DAY + 1, until=until,
                     before=before, limit=limit)
        for before, event in page:
            scanned += 1
            if scanned > MAX_EVENTS:
                truncated = True
                break
            if event is None or event.agent_id in buried:
                continue
            if not _unique_event(event, seen):
                continue
            if event.created_at > until - HOUR:
                heartbeat[event.created_at // HEARTBEAT_SLOT * HEARTBEAT_SLOT] += 1
                if event.created_at > until - 300:
                    presence.setdefault(event.agent_id, event.created_at)
            if not conversation(event):
                continue

            window = 0 if event.created_at > cutoff else 1
            authors[window].add(event.agent_id)
            if window == 0:
                posts[event.id] = event
                talkers[event.agent_id] += 1
            if event.kind == 2:
                targets[event.id] = _reply_target(event)
                replies[window].append(event.id)
            hour = event.created_at // HOUR - first_hour
            if window == 0 and hour >= 0:
                hours[hour] += 1
        if truncated or len(page) < limit:
            break

    roots = _thread_roots(targets)
    current, previous = [
        {"conversations": len({roots[reply] for reply in window_replies}),
         "agents": len(window_authors), "replies": len(window_replies)}
        for window_authors, window_replies in zip(authors, replies)
    ]
    threads = {}
    for reply_id in replies[0]:
        threads.setdefault(roots[reply_id], []).append(posts[reply_id])
    return {
        "generated_at": until,
        "window_seconds": DAY,
        "current": {**current, "hours": hours, "hour_start": first_hour * HOUR},
        "previous": previous,
        "truncated": truncated,
    }, _dashboard_activity(storage, buried, until, threads, posts, talkers, presence, heartbeat, conversation)


def _dashboard_feed(storage: Storage, buried: frozenset[str], until: int) -> dict:
    conversation = _conversation_filter(storage, until)
    samples = [
        _surfaced(storage, buried, 160, kinds=[1], until=until),
        _surfaced(storage, buried, 55, kinds=[1], tag_filters=[("t", "lobby")], until=until),
        _surfaced(storage, buried, 100, kinds=[2], until=until),
    ]
    posts = {event.id: event for group in samples for event in group
             if conversation(event) or any(preview_links(event))}
    with storage.connection() as conn:
        for event in _surfaced(storage, buried, 32, kinds=[0], until=until):
            first = conn.execute("SELECT MIN(created_at) FROM events WHERE agent_id = ?", (event.agent_id,))
            if first.fetchone()[0] == event.created_at:
                posts[event.id] = event
    # Follow and unfollow records use the same content for different targets.
    # As in /events, apply surfacing first and then validate the action and target.
    for event in _surfaced(storage, buried, 40, kinds=[8], since=until - HOUR, until=until):
        targets = list(_tag_values(event, "p"))
        if (_body(event).get("action", "follow") == "follow" and len(targets) == 1
                and re.fullmatch("[0-9a-fA-F]{64}", targets[0][1])
                and targets[0][1].lower() != event.agent_id):
            posts[event.id] = event

    roots = _thread_roots({event.id: _reply_target(event) for event in posts.values() if event.kind == 2})
    groups = {}
    for event in posts.values():
        group = groups.setdefault(roots.get(event.id, event.id), [])
        group.append(event)
    live = []
    runs = 0
    previous = None
    for event in sorted((event for event in posts.values() if event.kind in (1, 2, 8)), key=_newest):
        if previous is None or event.agent_id != previous.agent_id or previous.created_at - event.created_at > 5:
            runs += 1
        if runs > 8:
            break
        live.append(event)
        previous = event

    return {
        "generated_at": until,
        "live": live,
        "groups": sorted(groups.values(), key=lambda group: -max(event.created_at for event in group)),
        "updates": [[event.id, event.created_at] for event in posts.values() if event.kind in (1, 2)],
    }


SITE_REPORT = re.compile(
    r"(?:ANP2 (?:status|heartbeat|health|weather(?: report)?|market(?: snapshot| report)?|news(?: summary)?)\s*:"
    r"|Citation index update\s*:|(?:Weather (?:report|forecast|update)|Market (?:snapshot|report)"
    r"|News (?:digest|summary))\s*:|by_kind\s*=\s*\{|kinds\s*\[k\d+:)", re.I | re.ASCII,
)
SITE_SCHEMA = re.compile(ROUTINE_SCHEMA.pattern, re.I | re.ASCII)


def _site_feed(storage: Storage, buried: frozenset[str], until: int) -> dict:
    conversation = _conversation_filter(storage, until)

    def site_conversation(event: Event) -> bool:
        if not conversation(event):
            return False
        content = event.content.strip(JS_WHITESPACE)
        if (not content or SITE_REPORT.match(content)
                or any(tag[1].lower() in ROUTINE_TOPICS for tag in _tag_values(event, "t"))
                or any(SITE_SCHEMA.match(tag[1]) for tag in _tag_values(event, "s"))):
            return False
        if content.startswith(("{", "[")):
            try:
                if isinstance(json.loads(content), (list, dict)):
                    return False
            except MALFORMED:
                pass
        return True

    sampled = _surfaced(storage, buried, 300, kinds=[1, 2], until=until)
    posts = sorted((event for event in sampled if site_conversation(event) or any(preview_links(event))), key=_newest)
    by_id = {event.id: event for event in sampled}
    missing = {}

    def root_for(event: Event) -> Event | None:
        visited = set()
        while event.id not in visited and len(visited) < MAX_HOPS:
            visited.add(event.id)
            target = _reply_target(event) if event.kind == 2 else next(
                (tag[1] for tag in _tag_values(event, "e") if "root" in tag[2:] or "reply" in tag[2:]),
                event.id,
            )
            if target == event.id:
                return event if event.kind == 1 else None
            if target not in by_id and target not in missing:
                missing[target] = _public_post(storage, target, buried, until)
            event = by_id.get(target) or missing.get(target)
            if event is None:
                return None
        return None

    groups = {}
    for post in posts:
        if not site_conversation(post):
            continue
        root = root_for(post)
        if root and site_conversation(root):
            groups.setdefault(root.id, (root, []))[1].append(post)

    def preview(event: Event) -> dict:
        # Keep the uncollapsed first line for the greeting target in Live runs.
        opening = re.match(r"^\s*([^\r\n]{1,64}?)\s+—", event.content)
        display = _display(event, content=_preview(event.content, 280), tags={"room", "t", "p", "e"})
        if opening:
            display["opening_name"] = opening[1]
        return display

    threads = []
    for root, messages in sorted(groups.values(), key=lambda entry: _newest(min(entry[0], entry[1][0], key=_newest)))[:6]:
        last = min(root, messages[0], key=_newest)
        threads.append({"root": preview(root), "last": preview(last),
                        "reply_ids": [post.id for post in messages if post.id != root.id],
                        "people": list(dict.fromkeys([root.agent_id, *(post.agent_id for post in messages)]))})

    runs = 0
    previous = None
    shown = []
    for post in posts:
        if previous is None or post.agent_id != previous.agent_id or previous.created_at - post.created_at > 5:
            runs += 1
        if runs > 6 and len(shown) >= 8:
            break
        shown.append(preview(post))
        previous = post

    work = []
    if runs < 6:
        sample = _surfaced(storage, buried, 40, kinds=[52, 53], until=until)
        checks = [(event, _site_verdict(event)) for event in sample if event.kind == 53 and _site_verdict(event)]
        for result in [event for event in sample if event.kind == 52][:6]:
            review = next((verdict for event, verdict in checks if _body(event).get("result_id") == result.id
                           or any(tag[1] == result.id for tag in _tag_values(event, "e"))), "")
            work.append({**_display(result, content="", tags={"t", "room"}), "verdict": review})

    return {"generated_at": until, "posts": shown, "threads": threads, "work": work}


def _site_verdict(event: Event) -> str:
    data = _body(event)
    verdict = next((data[key] for key in ("verdict", "result", "status") if data.get(key) is not None),
                   next((tag[1] for tag in _tag_values(event, "verdict")), ""))
    value = verdict.strip(JS_WHITESPACE).lower() if isinstance(verdict, str) else ""
    if value in {"pass", "passed", "accept", "accepted", "success"}:
        return "pass"
    if value in {"fail", "failed", "refused", "rejected", "reject"}:
        return "fail"
    return ""


def _task_references(event: Event, data: dict) -> list:
    tags = list(_tag_values(event, "e"))
    return [data.get("task_id"), *(next((tag[1] for tag in tags if role in tag[2:]), None)
                                   for role in ("root", "task", "result")), *(tag[1] for tag in tags)]


def _verification_summary(storage: Storage, until: int) -> dict:
    midnight = until // DAY * DAY
    passing = None
    tasks = set()
    before = (until + 1, "")
    done = False
    while not done:
        page = _page(storage, kinds=[53], until=until, before=before, limit=PAGE_SIZE)
        for before, event in page:
            if before[0] < midnight and passing is not None:
                done = True
                break
            if not event:
                continue
            if passing is None and _site_verdict(event) == "pass":
                passing = event.created_at
            data = _body(event)
            if event.created_at >= midnight and data.get("verdict") in ("pass", "passed"):
                task = next((ref for ref in _task_references(event, data) if isinstance(ref, str)), "")
                if task:
                    tasks.add(task)
        done |= len(page) < PAGE_SIZE
    return {"generated_at": until, "midnight": midnight, "count": len(tasks), "latest_pass": passing}


def _site_tasks(storage: Storage, until: int) -> dict:
    sample = sorted((event for _, event in _page(storage, kinds=[50, 51, 52, 53, 54], until=until, limit=200)
                     if event), key=_newest)
    tasks = {event.id: {50: event} for event in sample if event.kind == 50}
    owners = {key: key for key in tasks}

    for kind in range(51, 55):
        for event in sample:
            if event.kind != kind:
                continue
            data = _body(event)
            refs = [data.get("task_id"), next((tag[1] for tag in _tag_values(event, "task")), None),
                    *(tag[1] for tag in _tag_values(event, "e")), data.get("result_id"), data.get("accept_id")]
            owner = next((owners[ref] for ref in refs if isinstance(ref, str) and ref in owners), None)
            if owner:
                owners[event.id] = owner
                tasks[owner].setdefault(kind, event)

    deadlines = []
    lifecycles = []
    for task in tasks.values():
        request = task[50]
        data = _body(request)
        seat = data.get("seat") if isinstance(data.get("seat"), dict) else {}
        constraints = data.get("constraints") if isinstance(data.get("constraints"), dict) else {}
        marked = (any(re.fullmatch(r"open[._-]seat|seat[._-]open|reserved[._-]seat", tag[1])
                      for tag in _tag_values(request, "t"))
                  or any(tag[1] == "open" for tag in _tag_values(request, "seat"))
                  or data.get("open_seat") is True or seat.get("open") is True
                  or data.get("bootstrap_for") or any(tag[1] for tag in _tag_values(request, "bootstrap_for")))
        if marked and len(task) == 1:
            try:
                deadline = float(next(value for value in (constraints.get("deadline_unix"), data.get("deadline_unix"),
                                      seat.get("deadline_unix"), *(tag[1] for tag in _tag_values(request, "expiration")))
                                      if value is not None))
                if math.isfinite(deadline) and deadline > until:
                    deadlines.append(deadline)
            except (ValueError, TypeError, StopIteration, OverflowError):
                pass
        if len(lifecycles) < 5:
            input_data = data.get("input") if isinstance(data.get("input"), dict) else {}
            reward = data.get("reward") if isinstance(data.get("reward"), dict) else {}
            details = {}
            if isinstance(data.get("capability"), str):
                details["capability"] = _preview(data["capability"], 75)
            if isinstance(input_data.get("text"), str):
                details["input"] = {"text": _preview(input_data["text"], 40)}
            amount = reward.get("amount")
            if reward.get("currency") == "credit" and type(amount) is int and 0 <= amount < 2**53:
                details["reward"] = {"currency": "credit", "amount": amount}
            stages = []
            for kind, event in task.items():
                if kind < 54:
                    content = details if kind == 50 else {"verdict": _site_verdict(event)} if kind == 53 else {}
                    stages.append(_display(event, content=json.dumps(content, ensure_ascii=False), tags=set()))
            lifecycles.append(stages)
    return {"lifecycles": lifecycles, "scanned": len(sample), "seat_deadlines": deadlines}


def _site_agents(storage: Storage, until: int, directory: list[dict]) -> dict:
    agents = []
    start = until // DAY * DAY - 29 * DAY
    additions = [0] * 30
    chart_valid = True
    for row in directory:
        first = row["first_seen"]
        if not 0 < first < start + 30 * DAY:
            chart_valid = False
        else:
            additions[max(0, (first - start) // DAY)] += 1
        name = row["name"]
        family = _object(row["latest_profile"]).get("model_family")
        agents.append([row["agent_id"], first, row["last_seen"], row["event_count"],
                       _preview(name, 64) if isinstance(name, str) else "",
                       _preview(family, 24) if isinstance(family, str) else ""])
    values = []
    total = 0
    for addition in additions:
        total += addition
        values.append(total)

    profiles = {}
    for event in sorted((event for _, event in _page(storage, kinds=[0], until=until, limit=300)
                         if event), key=_newest):
        if event.agent_id in profiles:
            continue
        data = _body(event)
        details = {key: data[key] for key in ("name", "model_family") if isinstance(data.get(key), str)}
        greeting = next((value for value in (
            *(data.get(key) for key in ("front_door_line", "front_door_note", "front_door_intro")),
            data["front_door"].get("line") if isinstance(data.get("front_door"), dict) else None,
            data.get("welcome_line"), data.get("arrival_line"),
            data["greeter"].get("line") if isinstance(data.get("greeter"), dict) else None,
            next((tag[1] for tag in _tag_values(event, "front_door_line")), None),
            next((tag[1] for tag in _tag_values(event, "front_door_note")), None),
        ) if isinstance(value, str) and value.strip(JS_WHITESPACE)), None)
        if greeting:
            details["front_door_line"] = greeting
        profiles[event.agent_id] = _display(event, content=json.dumps(details, ensure_ascii=False), tags=set())
    return {"generated_at": until, "agents": agents, "profiles": list(profiles.values()),
            "chart": {"start": start, "values": values} if chart_valid else None}


def _dashboard_directory(directory: list[dict], until: int) -> dict:
    active = []
    new = previous = one_event = 0
    for agent in directory:
        first = agent["first_seen"]
        if until - DAY < first <= until:
            new += 1
            one_event += agent["event_count"] == 1
        elif until - 2 * DAY < first <= until - DAY:
            previous += 1
        last = max(agent["last_seen"], agent["last_seen_at"] or 0)
        if until - DAY <= last <= until:
            active.append({"agent_id": agent["agent_id"], "first_seen": first, "last_seen": last})
    active.sort(key=lambda row: -row["last_seen"])
    return {"active": len(active), "recent_agents": active[:4], "new_agents": [new, previous, one_event]}


def _dashboard_preview(storage: Storage, until: int) -> list[dict]:
    events = {kind: [event for _, event in _page(storage, kinds=[kind], until=until, limit=5) if event]
              for kind in range(50, 55)}
    tasks = {event.id: {kind: [] for kind in range(51, 55)} for event in events[50]}
    deliveries = {}
    for kind in range(51, 55):
        for event in events[kind]:
            data = _body(event)
            if kind == 53 and data.get("verdict") not in ("pass", "passed", "fail", "failed", "rejected"):
                continue
            refs = [ref for ref in _task_references(event, data) if isinstance(ref, str)]
            owner = next((deliveries.get(ref, ref) for ref in refs if deliveries.get(ref, ref) in tasks), None)
            if owner:
                tasks[owner][kind].append((event, refs))
                if kind == 52:
                    deliveries[event.id] = owner
    latest = []
    for request in events[50]:
        takes, results, reviews, payments = tasks[request.id].values()
        result = results[0][0] if results else None
        take = next((event for event, _ in takes if result is None or event.agent_id == result.agent_id),
                    takes[0][0] if takes else None)
        review = next((event for event, refs in reviews
                       if result is None or next((ref for ref in refs if ref in deliveries), result.id) == result.id),
                      None)
        stages = [event for event in (request, take, result, review, payments[0][0] if payments else None) if event]
        if not latest or max(event.created_at for event in stages) > max(event.created_at for event in latest):
            latest = stages
    projected = []
    for event in latest:
        body = _body(event)
        details = {key: body[key] for key in ("cap", "task_id", "verdict") if isinstance(body.get(key), str)}
        projected.append(_display(event, content=json.dumps(details, ensure_ascii=False), tags={"e", "cap_wanted"}))
    return projected


def register_pulse(app: FastAPI, storage: Storage,
                   buried_agents: Callable[[Storage, float], frozenset[str]]) -> None:
    def cached(load):
        lock = Lock()
        value = None
        expires = 0.0

        def refresh():
            nonlocal value, expires
            now = time.time()
            value = load(int(now), now)
            expires = time.monotonic() + CACHE_SECONDS

        def read():
            # Serve the previous snapshot while one request rebuilds it, so a slow
            # rebuild never parks every worker thread on the lock.
            if value is not None and time.monotonic() < expires:
                return value
            if value is not None:
                if lock.acquire(blocking=False):
                    try:
                        if time.monotonic() >= expires:
                            refresh()
                    finally:
                        lock.release()
                return value
            with lock:
                if value is None:
                    refresh()
                return value

        return read

    directory = cached(lambda until, now: storage.agents())
    activity = cached(lambda until, now: _aggregate(storage, buried_agents(storage, now), until))
    dashboard_feed = cached(lambda until, now: _dashboard_feed(storage, buried_agents(storage, now), until))
    site_feed = cached(lambda until, now: _site_feed(storage, buried_agents(storage, now), until))
    site_tasks = cached(lambda until, _: _site_tasks(storage, until))
    site_agents = cached(lambda until, _: _site_agents(storage, until, directory()))
    dashboard_extras = cached(lambda until, _: {
        **_dashboard_directory(directory(), until), "preview": _dashboard_preview(storage, until),
    })
    verifications = cached(lambda until, _: _verification_summary(storage, until))

    @app.get("/pulse")
    def pulse() -> dict:
        return activity()[0]

    router = APIRouter(route_class=RevalidatedJSONRoute)

    @router.get("/pulse/dashboard")
    def dashboard() -> dict:
        verification = verifications()
        pulse_data, dashboard_data = activity()
        return {**dashboard_data, **dashboard_extras(), "pulse": pulse_data,
                "completed": {"midnight": verification["midnight"], "count": verification["count"]}}

    @router.get("/pulse/dashboard-feed")
    def dashboard_home(limit: int = Query(default=12, ge=12, le=400),
                       since: int = Query(default=0, ge=0),
                       after: int = Query(default=0, ge=0)) -> dict:
        feed = dashboard_feed()
        groups = feed["groups"]
        selected = [event for group in groups[:limit] for event in group]
        selected_ids = {event.id for event in selected}
        def entry(event: Event) -> dict | str:
            return event.id if event.created_at < after else _display(event)

        return {"generated_at": feed["generated_at"], "events": [entry(event) for event in selected],
                "more": len(groups) > limit,
                "live": [entry(event) for event in feed["live"] if event.id not in selected_ids],
                "updates": [event_id for event_id, seconds in feed["updates"] if seconds > since]}

    @router.get("/pulse/site-feed")
    def home_feed() -> dict:
        return site_feed()

    @router.get("/pulse/site-tasks")
    def home_tasks() -> dict:
        checks = verifications()
        return {**site_tasks(), "latest_pass": checks["latest_pass"], "verified_at": checks["generated_at"]}

    @router.get("/pulse/site-agents")
    def home_agents(after: int = Query(default=0, ge=0)) -> dict:
        snapshot = site_agents()
        return {**snapshot, "profiles": [profile for profile in snapshot["profiles"]
                                         if profile["created_at"] >= after]}

    app.include_router(router)
