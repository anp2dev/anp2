"""Build changed agent pages from relay SSE and site file changes."""

import argparse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import logging
import os
from pathlib import Path
import shlex
import subprocess
import sys
import threading
import time
from urllib.request import Request, urlopen

if __package__:
    from . import agent_pages as pages
    from . import agent_pages_trigger as trigger
else:
    import agent_pages as pages
    import agent_pages_trigger as trigger


DEBOUNCE = 3
POLL = 2
LISTING_POLL = 10
# The public API allows 60 requests per IP per minute. Leave six for --only builds.
LISTINGS_PER_POLL = 9
PRODUCTION_CONFIG = Path("/opt/anp2/agent-pages")
RECOVERY_INTERVAL = 15
RECOVERY_OVERLAP = 30
MAX_PENDING = 512
MAX_SEEN = 4096
MAX_RESPONSE_BYTES = 24 * 1024 * 1024
SOURCE_ERRORS = (OSError, http.client.HTTPException, ValueError, RecursionError)
STREAM_ERRORS = SOURCE_ERRORS + (EOFError,)
LOG = logging.getLogger("agent_pages_watch")


def profile_change(event):
    if not isinstance(event, dict) or not all(pages.valid_id(event.get(k)) for k in ("agent_id", "id")):
        return False
    if event.get("kind") == 5:
        return pages.tagged_page_claim([event]) is not None
    if event.get("kind") == 0:
        name = (pages.json_object(event.get("content")) or {}).get("name")
        return isinstance(name, str) and bool(name.strip())
    return False


class WatchState:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        saved = pages.read_optin(self.path)
        self.pending = saved.get("pending", {})
        self.attempts = saved.get("attempts", {})
        self.seen = OrderedDict.fromkeys(saved.get("seen", []))
        self.replay_since = saved.get("replay_since", max(0, int(time.time()) - 120))
        self.files_after = saved.get("files_after", 0)
        self.listings = saved.get("listings", {})
        self.deferred = {}

    def save(self):
        pages.write_atomic(self.path, pages.render_json({
            "pending": self.pending, "attempts": self.attempts, "seen": list(self.seen),
            "replay_since": self.replay_since, "files_after": self.files_after, "listings": self.listings,
        }), durable=True, mode=0o600)

    def enqueue(self, key, source, now):
        current = self.pending.get(key)
        if current:
            if current["running"]:
                current.update(due=now + DEBOUNCE, failures=0, running=False)
            current["revision"] += 1
            LOG.info("coalesced agent=%s source=%s", key, source)
        elif len(self.pending) >= MAX_PENDING:
            LOG.info("deferred-to-batch agent=%s source=%s reason=queue-full", key, source)
        else:
            self.pending[key] = {"due": now + DEBOUNCE, "revision": 0, "failures": 0, "running": False}
            LOG.info("queued agent=%s source=%s", key, source)

    def events(self, events, source):
        with self.lock:
            updated = False
            for event in events:
                if not profile_change(event) or event["id"] in self.seen:
                    continue
                self.seen[event["id"]] = None
                if len(self.seen) > MAX_SEEN:
                    self.seen.popitem(last=False)
                self.enqueue(event["agent_id"], source, time.time())
                updated = True
            if updated:
                self.save()

    def files(self, rows):
        with self.lock:
            after = self.files_after
            for row in rows:
                if (not isinstance(row, dict) or not pages.valid_id(row.get("agent_id"))
                        or type(row.get("id")) is not int or row["id"] <= after):
                    raise ValueError("invalid page change position")
                after = row["id"]
            for key in dict.fromkeys(row["agent_id"] for row in rows):
                self.enqueue(key, "files", time.time())
            if rows:
                self.files_after = after
                self.save()

    def listing_changes(self, marks, keys):
        with self.lock:
            if marks != self.listings:
                self.listings = marks
                for key in dict.fromkeys(keys):
                    self.enqueue(key, "public-listing", time.time())
                self.save()

    def recovered(self, until):
        with self.lock:
            self.replay_since = until
            self.save()

    def next_build(self, now):
        with self.lock:
            self.attempts = {key: [t for t in times if t > now - 3600]
                             for key, times in self.attempts.items() if times[-1] > now - 3600}
            recent = sorted(t for times in self.attempts.values() for t in times if t > now - 60)
            global_due = recent[-6] + 60 if len(recent) >= 6 else now
            for key, job in sorted(self.pending.items(), key=lambda item: item[1]["due"]):
                if job["due"] > now:
                    break
                times = self.attempts.get(key, [])
                limits = [(global_due, "global-minute")]
                if times:
                    limits.append((times[-1] + 10, "agent-10-seconds"))
                if len(times) >= 30:
                    limits.append((times[-30] + 3600, "agent-hour"))
                allowed, reason = max(limits)
                if allowed > now:
                    if self.deferred.get(key) != (allowed, reason):
                        LOG.info("rate-deferred agent=%s reason=%s until=%.3f", key, reason, allowed)
                        self.deferred[key] = (allowed, reason)
                    continue
                self.deferred.pop(key, None)
                self.attempts.setdefault(key, []).append(now)
                job["running"] = True
                self.save()
                return key, job["revision"]
            return None

    def finished(self, attempt, success):
        key, revision = attempt
        with self.lock:
            job = self.pending[key]
            if job["revision"] != revision and not job["running"]:
                return
            if success or job["failures"] >= 2:
                del self.pending[key]
                if not success:
                    LOG.info("deferred-to-batch agent=%s reason=retry-limit", key)
            else:
                job.update(running=False, failures=job["failures"] + 1, due=time.time() + DEBOUNCE)
                LOG.info("retry-queued agent=%s", key)
            self.save()


def read_json(request, *, changes=False):
    with urlopen(request, timeout=8) as response:
        if changes and response.headers.get("X-ANP2-Event-Changes") != "1":
            raise ValueError("relay does not support receipt-time recovery")
        data = response.read(MAX_RESPONSE_BYTES + 1)
        if len(data) > MAX_RESPONSE_BYTES:
            raise ValueError("response exceeded size limit")
        return json.loads(data)


def recover(base, state):
    # The SSE endpoint has no replay cursor. Query the durable feed by receipt
    # time; paginate its stable snapshot using (created_at, id) only for ordering.
    until = int(time.time()) - 2
    if until <= state.replay_since:
        return
    since = max(0, state.replay_since - RECOVERY_OVERLAP)
    endpoint = f"{base}/events?kinds=0,5&changes=true&since={since}&published_until={until}&limit=200"
    cursor = None
    while True:
        suffix = f"&before_created_at={cursor[0]}&before_id={cursor[1]}" if cursor else ""
        events = read_json(endpoint + suffix, changes=True)
        if not isinstance(events, list) or len(events) > 200:
            raise ValueError("invalid relay recovery page")
        for event in events:
            if (not isinstance(event, dict) or not pages.valid_id(event.get("id"))
                    or type(event.get("created_at")) is not int or event["created_at"] < 0):
                raise ValueError("invalid relay recovery event")
            position = event["created_at"], event["id"]
            if cursor and position >= cursor:
                raise ValueError("relay recovery cursor did not advance")
            cursor = position
        state.events(events, "relay-replay")
        if len(events) < 200:
            state.recovered(until)
            return


def recovery_loop(base, state, wake):
    while True:
        wake.wait(RECOVERY_INTERVAL)
        wake.clear()
        try:
            recover(base, state)
        except SOURCE_ERRORS as error:
            LOG.warning("relay-replay-error type=%s", type(error).__name__)


def stream_once(base, state, wake):
    with urlopen(base + "/stream", timeout=22) as response:
        wake.set()
        data = bytearray()
        while True:
            line = response.readline(MAX_RESPONSE_BYTES + 1)
            if not line:
                raise EOFError("relay stream closed")
            if len(line) > MAX_RESPONSE_BYTES:
                raise ValueError("relay stream line exceeded size limit")
            line = line.rstrip(b"\r\n")
            if line.startswith(b"data:"):
                data.extend(line[5:].lstrip(b" "))
                data.append(10)
                if len(data) > MAX_RESPONSE_BYTES:
                    raise ValueError("relay stream frame exceeded size limit")
            elif not line and data:
                state.events([json.loads(data)], "relay-stream")
                data.clear()


def stream_loop(base, state, wake):
    delay = 1
    while True:
        started = time.monotonic()
        try:
            stream_once(base, state, wake)
        except STREAM_ERRORS as error:
            LOG.warning("relay-stream-reconnect type=%s delay=%s", type(error).__name__, delay)
            wake.set()
            time.sleep(delay)
            delay = 1 if time.monotonic() - started > 20 else min(15, delay * 2)


def poll_files(url, token, state):
    while True:
        delay = POLL
        try:
            request = Request(f"{url}?after={state.files_after}")
            request.add_unredirected_header("Authorization", "Bearer " + token)
            payload = read_json(request)
            rows = payload.get("changes") if isinstance(payload, dict) else None
            if not isinstance(rows, list) or len(rows) > 100:
                raise ValueError("invalid page changes response")
            state.files(rows)
        except SOURCE_ERRORS as error:
            LOG.warning("files-poll-error type=%s", type(error).__name__)
            delay = 15
        time.sleep(delay)


def poll_listings(out, state):
    offset = 0
    with ThreadPoolExecutor(max_workers=LISTINGS_PER_POLL) as pool:
        while True:
            next_poll = time.monotonic() + LISTING_POLL
            labels = trigger.pending_labels(out)
            names = list(labels)
            offset %= len(names) or 1
            selected = (names[offset:] + names[:offset])[:LISTINGS_PER_POLL]
            offset += len(selected)
            marks = state.listings.copy()
            changed = trigger.files_changed(pages.SITE_FILES_URL, labels, marks,
                                            poll_labels=selected, map_listings=pool.map,
                                            first_nonempty=True)
            state.listing_changes(marks, (labels[label] for label in changed))
            time.sleep(max(0, next_poll - time.monotonic()))


def run_builds(state, command, stop):
    stopped = False
    while True:
        if stop.exists():
            if not stopped:
                LOG.info("stopped file=%s", stop)
            stopped = True
        else:
            if stopped:
                LOG.info("resumed file=%s", stop)
            stopped = False
            attempt = state.next_build(time.time())
            if attempt:
                key, _ = attempt
                LOG.info("build-start agent=%s", key)
                try:
                    status = subprocess.run([*command, "--only", key], timeout=90, check=False).returncode
                except (OSError, subprocess.TimeoutExpired) as error:
                    status = type(error).__name__
                LOG.info("build-finish agent=%s status=%s", key, status)
                state.finished(attempt, status == 0)
                continue
        time.sleep(0.25)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--relay", default="http://127.0.0.1:8000")
    parser.add_argument("--files-feed", default="https://publish.anp2.com/api/page-changes")
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--out", default=pages.AGENT_PAGES_ROOT)
    parser.add_argument("--state-dir", type=Path, default=Path("/var/lib/anp2-agent-pages-watch"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    token_file = args.token_file
    credentials = os.environ.get("CREDENTIALS_DIRECTORY")
    if token_file is None and credentials:
        token_file = Path(credentials) / "page-changes-token"
    token = ""
    if token_file is not None:
        try:
            token = token_file.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            pass
        except (OSError, UnicodeError) as error:
            parser.error(f"cannot read the page changes credential: {error}")
    if not token:
        LOG.info("page-changes feed disabled: no token configured; polling public file listings")
    args.state_dir.mkdir(parents=True, exist_ok=True)
    state = WatchState(args.state_dir / "state.json")
    os.environ.setdefault("ANP2_RESERVED_LABELS", str(PRODUCTION_CONFIG / "reserved-labels.json"))
    command = [sys.executable, "-B", str(Path(pages.__file__).resolve()),
               "--base", pages.SITE_ORIGIN, "--out", args.out,
               "--exclude-keys", str(PRODUCTION_CONFIG / "exclude-keys.txt"),
               "--allow-moves", str(PRODUCTION_CONFIG / "moves.txt"),
               *shlex.split(os.environ.get("ANP2_AGENT_PAGES_BUILD_ARGS", ""))]
    base = args.relay.rstrip("/")
    wake = threading.Event()
    wake.set()
    file_source = (poll_files, (args.files_feed, token, state)) if token else (poll_listings, (args.out, state))
    for function, arguments in ((stream_loop, (base, state, wake)), (recovery_loop, (base, state, wake)), file_source):
        threading.Thread(target=function, args=arguments, daemon=True).start()
    run_builds(state, command, args.state_dir / "STOP")


if __name__ == "__main__":
    main()
