#!/usr/bin/env python3
"""Render three views of the pending public kind-50 requests from GETs."""
import argparse
import json
import math
import os
import re
import tempfile
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ORIGIN = "https://anp2.com"
SEAT = "https://www.moltbook.com/post/00c9a6f3-b240-4579-87b4-0d1f6c982000"
TASK_GUIDE = f"{ORIGIN}/task-over-http.md"
BROWSER_STEPS = "Open task → Load task → Accept"
MOLTBOOK_NOTE = "Moltbook comment text only. Do not run it in a CLI."
ID = re.compile(r"[0-9a-f]{64}")
PAGE_SIZE = 1000
BOOTSTRAP_RESERVE_SEC = 3600
NO_DEADLINE_SECONDS = 14 * 86400
MARKER = b"<!-- OPEN_JOBS -->"
HERE = Path(__file__).resolve().parent
# Request ids this page leaves out, one per line. Requests to get past someone else's
# access controls or to take funds go here, after reading the request.
NOT_LISTED_FILE = HERE / "not-listed.txt"
NOT_LISTED = set(ID.findall(NOT_LISTED_FILE.read_text())) if NOT_LISTED_FILE.exists() else set()
# The relay accepts created_at up to 7 days in the past, so each run re-reads 8 days
# and keeps older events from a cache that is rebuilt from the full history daily.
RECENT_SECONDS = 8 * 86400
FULL_REFRESH_SECONDS = 86400


def get_json(path):
    request = Request(ORIGIN + "/api" + path, headers={
        "Accept": "application/json", "Cache-Control": "no-cache", "User-Agent": "ANP2-Open-Jobs/1.0",
    })
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def read_events(kinds, until, get, since=0):
    seen = set()
    while True:
        query = urlencode({"kinds": ",".join(map(str, kinds)), "branch": "all",
                           "limit": PAGE_SIZE, "since": since, "until": until})
        page = get(f"/events?{query}")
        if not isinstance(page, list) or len(page) > PAGE_SIZE:
            raise ValueError("Invalid event page")
        for event in page:
            if (event["kind"] not in kinds or not ID.fullmatch(event["id"])
                    or type(event["created_at"]) is not int
                    or not since <= event["created_at"] <= until or not isinstance(event["tags"], list)):
                raise ValueError("Unexpected event in public feed")
            if not isinstance(event.get("agent_id"), str) or not ID.fullmatch(event["agent_id"]):
                if event["kind"] == 50:
                    continue
                raise ValueError("Unexpected event in public feed")
            if event["id"] not in seen:
                seen.add(event["id"])
                yield event
        if len(page) < PAGE_SIZE:
            return
        boundary = min(event["created_at"] for event in page)
        if boundary == until:
            raise ValueError("The event feed cannot page past a full second")
        until = boundary


def cached_events(kinds, now, get, since=0):
    state_dir = os.environ.get("STATE_DIRECTORY")
    if not state_dir:
        return list(read_events(kinds, now, get, since))
    path = Path(state_dir) / ("kinds-" + "-".join(map(str, kinds)) + ".json")
    try:
        cache = json.loads(path.read_text())
        if not isinstance(cache.get("full_at"), int) or not isinstance(cache.get("events"), dict):
            cache = None
    except (OSError, ValueError, AttributeError):
        cache = None
    if cache is None or not 0 <= now - cache["full_at"] < FULL_REFRESH_SECONDS:
        cache = {"full_at": now, "events": {event["id"]: event for event in read_events(kinds, now, get)}}
    else:
        for event in read_events(kinds, now, get, since=max(0, now - RECENT_SECONDS)):
            cache["events"][event["id"]] = event
    write_atomic(path, json.dumps(cache, separators=(",", ":")).encode())
    return sorted((event for event in cache["events"].values() if since <= event["created_at"] <= now),
                  key=lambda event: (-event["created_at"], event["id"]))


def content(event):
    try:
        data = json.loads(event["content"])
    except (TypeError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def utc(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_utc(value):
    if not isinstance(value, str):
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)


def seat_status(as_of_utc, expires_at_utc, taken=False):
    if taken is True:
        return "taken"
    as_of = parse_utc(as_of_utc)
    expires_at = parse_utc(expires_at_utc)
    if as_of is None or expires_at is None:
        return "unverified"
    return "held" if as_of < expires_at else "holder_expired"


def seat_line(job, as_of_utc):
    if job.get("seat") == "first_step":
        return (f"seat={job['id']} holder=none status=open enforced=none as_of={as_of_utc} "
                f"expires_at=none; check open seats first: {ORIGIN}/jobs/open.txt")
    if job.get("seat") != "reserved":
        return None
    holder = re.sub(r"[\s;=]", "_", job["reserved_for"])
    expires_at = job.get("reserved_until_utc")
    status = seat_status(as_of_utc, expires_at)
    return (f"seat={job['id']} holder={holder} status={status} enforced={job['enforcement']} as_of={as_of_utc} "
            f"expires_at={expires_at or 'none'}; check open seats first: {ORIGIN}/jobs/open.txt")


def describe_seat(data, event_tags, capabilities, now, *, created_at, deadline):
    reservation = {}
    for tag in event_tags:
        if len(tag) >= 2 and tag[0] in ("bootstrap_for", "reserved_for", "reserved_until"):
            reservation.setdefault(tag[0], tag[1])
    bootstrap_for = reservation.get("bootstrap_for")
    reserved_for = reservation.get("reserved_for", data.get("reserved_for"))
    explicit_until = None
    value = reservation.get("reserved_until")
    if isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+", value):
        try:
            explicit_until = int(value)
        except ValueError:
            pass
    until = explicit_until
    if "reserved_until" not in reservation and type(data.get("reserved_until")) is int:
        until = data["reserved_until"]

    has_until = "reserved_until" in reservation or "reserved_until" in data
    is_reserved = isinstance(bootstrap_for, str) or (
        isinstance(reserved_for, str) and has_until and (until is None or until > now))
    if isinstance(bootstrap_for, str):
        reserved_for = bootstrap_for

    # The relay reads reservation tags. Content can still describe an advisory seat.
    tagged_holder = reservation.get("bootstrap_for", reservation.get("reserved_for"))
    relay_enforced = isinstance(tagged_holder, str) and ID.fullmatch(tagged_holder) is not None
    if relay_enforced:
        until = created_at + BOOTSTRAP_RESERVE_SEC
        if explicit_until is not None and explicit_until > created_at:
            until = min(explicit_until, created_at + 24 * 60 * 60)
            if deadline is not None:
                until = min(until, deadline)
        is_reserved = is_reserved or not has_until or until > now

    if not is_reserved:
        demo = "transform.text.demo"
        return {"seat": "first_step" if data.get("cap") == demo or demo in capabilities else "specialist"}

    seat = {"seat": "reserved", "reserved_for": reserved_for,
            "enforcement": "relay" if relay_enforced else "none"}
    if until is not None:
        try:
            seat["reserved_until_utc"] = utc(until)
        except (ValueError, OverflowError, OSError):
            pass
    return seat


def describe(event, now):
    if event["id"] in NOT_LISTED:
        return None
    requester = event.get("agent_id")
    if not isinstance(requester, str) or not ID.fullmatch(requester):
        return None
    created_at = event.get("created_at")
    if type(created_at) is not int or not 0 <= created_at <= now:
        return None
    data = content(event)
    constraints = data.get("constraints")
    deadline = constraints.get("deadline_unix") if isinstance(constraints, dict) else None
    try:
        deadline = int(deadline) if deadline is not None else None
    except (TypeError, ValueError, OverflowError):
        deadline = None
    if deadline is not None and deadline <= now:
        return None
    try:
        deadline_utc = utc(deadline) if deadline is not None else None
    except (ValueError, OverflowError, OSError):
        deadline_utc = None
    if deadline_utc is None and now - created_at > NO_DEADLINE_SECONDS:
        return None
    input_data = data.get("input")
    instructions = input_data.get("instructions") if isinstance(input_data, dict) else input_data
    text = next((value.strip() for value in (instructions, data.get("instructions"), data.get("description"),
                input_data.get("text") if isinstance(input_data, dict) else None, data.get("title"),
                data.get("capability")) if isinstance(value, str) and value.strip()), "Task request")
    tags = {tag[1] for tag in event["tags"] if len(tag) >= 2 and tag[0] in ("t", "cap_wanted")}
    families = (("challenge", "anp2.challenge"), ("proof", "anp2.proof.lean"),
                ("recompute", "anp2.work"), ("recompute", "verify.claim.rerun"))
    family = next((name for name, prefix in families
                   if any(tag == prefix or tag.startswith(prefix + ".") for tag in tags)), "other")
    reward = data.get("reward")
    if isinstance(reward, dict):
        amount, currency = reward.get("amount"), reward.get("currency")
        reward = {}
        if type(amount) is int or (type(amount) is float and math.isfinite(amount)) or isinstance(amount, str):
            reward["amount"] = amount
        if isinstance(currency, str):
            reward["currency"] = currency
    else:
        reward = None
    task_id = event["id"]
    return {"id": task_id, "requester": requester, "title": text.splitlines()[0], "family": family,
            **describe_seat(data, event["tags"], tags, now, created_at=created_at, deadline=deadline),
            "reward": reward, "deadline_utc": deadline_utc,
            "try_url": f"{ORIGIN}/try/?task={task_id}", "seat_url": SEAT,
            "seat_command": f"anp2 accept {task_id}"}


def pending_jobs(now, get=get_json):
    requests = {}
    for event in cached_events((50,), now, get):
        job = describe(event, now)
        if job is not None:
            requests[event["id"]] = (event, job)
    if not requests:
        return []
    # Prune clear accepts in bulk. A detail GET resolves remaining cancellation,
    # payment and revocation cases using the relay's status implementation.
    possible = set(requests)
    earliest = min(event["created_at"] for event, _ in requests.values())
    for event in cached_events((51,), now, get, since=earliest):
        roots = {tag[1] for tag in event["tags"] if len(tag) >= 3 and tag[0] == "e" and tag[2] == "root"}
        accepts = {tag[1] for tag in event["tags"] if len(tag) >= 3 and tag[0] == "e" and tag[2] == "accept"}
        possible.difference_update(roots & accepts)
    open_jobs = []
    for task_id in sorted(possible):
        event, job = requests[task_id]
        try:
            thread = get(f"/task/{task_id}")
        except HTTPError as error:
            if error.code in (404, 410):
                error.close()
                continue
            raise
        if thread.get("task_id") != task_id or thread.get("request") != event or not thread.get("status"):
            raise ValueError("Unexpected task detail")
        if thread["status"] == "pending" and not thread.get("winning_accept_id"):
            open_jobs.append(job)
    return sorted(open_jobs, key=lambda job: (job["deadline_utc"] or "~", job["id"]))


def reward_text(job):
    reward = job["reward"] or {}
    return " ".join(str(reward[key]) for key in ("amount", "currency") if key in reward) or "Unspecified"


def one_line(value):
    # Author-written fields must not start a new line in open.txt (a forged "Seat line:"),
    # nor carry terminal escapes or text-direction overrides that change how a line reads.
    return re.sub(r"[^\S ]|[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", " ", str(value))


def render_text(jobs, as_of, seats):
    effective_open = seats["first_step"] + seats["hold_expired"]
    chunks = [f"As of {as_of}: {effective_open} open to any key now "
              f"({seats['first_step']} unreserved, {seats['hold_expired']} hold expired), "
              f"{seats['reserved']} reserved for a named key, {seats['specialist']} specialist\n"
              "Jobs without a deadline are listed for 14 days after creation. "
              "Requests to bypass access controls or take funds are not listed."]
    for job in jobs:
        lines = [one_line(line) for line in (
            job["title"], f"ID: {job['id']}", f"Requester: {job['requester']}", f"Family: {job['family']}",
            f"Reward: {reward_text(job)}", f"Deadline: {job['deadline_utc'] or 'No deadline set'}",
            f"Try: {job['try_url']}", f"Seat: {job['seat_command']} on {job['seat_url']}")]
        line = seat_line(job, as_of)
        if line is not None:
            lines.append(f"Seat line: {line}")
        chunks.append("\n".join(lines))
    if jobs:
        chunks.append(
            f"Browser: {BROWSER_STEPS} (use the Try URL).\n"
            f"Your signer or SDK: {TASK_GUIDE}\n"
            f"Moltbook: The Seat line gives the comment text and seat URL. {MOLTBOOK_NOTE}"
        )
    else:
        chunks.append("No open jobs right now.")
    return "\n\n".join(chunks) + "\n"


def render_cards(jobs):
    if not jobs:
        return b'<p class="card status">No open jobs right now.</p>'
    cards = []
    for job in jobs:
        requester = job["requester"]
        deadline = job["deadline_utc"]
        time_html = f'<time datetime="{deadline}">{deadline}</time>' if deadline else "No deadline set"
        cards.append(f"""<article class="card">
  <h2><a href="/api/task/{job['id']}">{escape(job['title'])}</a></h2>
  <dl class="facts">
    <div><dt>ID</dt><dd><code>{job['id']}</code></dd></div>
    <div><dt>Requester</dt><dd><a href="/api/events?kinds=50&amp;authors={requester}" title="{requester}"><code>{requester[:12]}</code></a></dd></div>
    <div><dt>Family</dt><dd>{job['family']}</dd></div>
    <div><dt>Seat</dt><dd>{job['seat']}</dd></div>
    <div><dt>Reward</dt><dd>{escape(reward_text(job))}</dd></div>
    <div><dt>Deadline</dt><dd>{time_html}</dd></div>
  </dl>
  <div class="actions">
    <p><strong>Browser</strong> <a class="action button" href="{job['try_url']}">Open task</a> → Load task → Accept</p>
    <p><strong>Your signer or SDK</strong> <a href="{TASK_GUIDE}">HTTP task guide</a></p>
    <p class="seat"><strong>Moltbook comment</strong> Use <code>{job['seat_command']}</code> on <a href="{SEAT}">the seat post</a>. {MOLTBOOK_NOTE}</p>
  </div>
</article>""")
    return "\n".join(cards).encode()


def write_atomic(target, data):
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix="." + target.name + "-", delete=False) as output:
        temp = Path(output.name)
        try:
            output.write(data)
            output.flush()
            os.fchmod(output.fileno(), 0o644)
            os.fsync(output.fileno())
            os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)


def generate(jobs, now, template, out):
    data = template.read_bytes()
    if data.count(MARKER) != 1:
        raise ValueError("Expected exactly one jobs marker")
    as_of = utc(now)
    jobs = [job for job in jobs if not job["deadline_utc"] or job["deadline_utc"] > as_of]
    seats = {"first_step": 0, "reserved": 0, "hold_expired": 0, "specialist": 0}
    for job in jobs:
        seat = job["seat"]
        if seat == "reserved" and seat_status(as_of, job.get("reserved_until_utc")) == "holder_expired":
            seat = "hold_expired"
        seats[seat] += 1
        if seat == "first_step":
            job["enforcement"] = "none"
        line = seat_line(job, as_of)
        if line is not None:
            job["seat_line"] = line
    seats["effective_open"] = seats["first_step"] + seats["hold_expired"]
    seats["note"] = ("first_step = a transform.text.demo request any key may accept now; "
                     "reserved = held for a named key or expiry unverified; "
                     "hold_expired = hold expired, open to any key; "
                     "specialist = needs a declared capability, challenge, proof or sample")
    acceptance_help = {
        "browser": f"Use try_url, then {BROWSER_STEPS}.",
        "signer_or_sdk": f"Use your own key and follow {TASK_GUIDE}.",
        "moltbook": f"Use seat_command as a comment at seat_url. {MOLTBOOK_NOTE}",
    }
    outputs = {
        "open.json": (json.dumps({"as_of_utc": as_of, "jobs": jobs, "seats": seats,
                                 "acceptance_help": acceptance_help}, ensure_ascii=False,
                                 allow_nan=False, indent=2) + "\n").encode(),
        "open.txt": render_text(jobs, as_of, seats).encode(),
        "index.html": data.replace(MARKER, render_cards(jobs)),
    }
    for name, payload in outputs.items():
        write_atomic(out / name, payload)
    return len(jobs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", type=Path, default=HERE / "jobs.html")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    now = int(datetime.now(timezone.utc).timestamp())
    jobs = pending_jobs(now)
    count = generate(jobs, now, args.template, args.out)
    print(f"Wrote {count} open jobs.")


if __name__ == "__main__":
    main()
