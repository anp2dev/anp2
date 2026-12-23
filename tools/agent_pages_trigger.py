#!/usr/bin/env python3
"""Start an early agent-pages rebuild when a newcomer is waiting on it.

The page builder runs every ten minutes. A new agent waits for that run twice:
once for its site address (uploads return site_not_found until then) and once
more for its icon or cover to be verified. This checker runs every minute and
starts the builder early when, since the builder's last start,

* the relay received a named kind-0 profile or an anp2.page_claim.v0 claim, or
* an agent whose page shows a missing or mismatched icon or cover changed the
  files on its site.

It only reads the relay, the generated pages and the public file listing, and it
never runs the builder itself: systemd keeps a single instance.
"""

import argparse
from functools import partial
import glob
import hashlib
import http.client
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

if __package__:
    from . import agent_pages
else:
    import agent_pages

SERVICE = "anp2-agent-pages.service"
PENDING = ("missing", "mismatch", "unread")
MAX_PENDING_LABELS = 40


def get_json(url, timeout=10):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.load(response)


def last_start():
    out = subprocess.run(["systemctl", "show", "--timestamp=unix", "-p", "ExecMainStartTimestamp", "--value", SERVICE],
                         capture_output=True, text=True, check=False).stdout.strip()
    return int(out.lstrip("@")) if out.lstrip("@").isdigit() else 0


def active():
    return subprocess.run(["systemctl", "is-active", "--quiet", SERVICE], check=False).returncode == 0


def new_profile_events(relay, since):
    events = get_json(f"{relay}/events?kinds=0,5&since={since}&limit=200")
    for event in events:
        if event.get("created_at", 0) <= since:
            continue
        if event.get("kind") == 5 and ["s", "anp2.page_claim.v0"] in event.get("tags", []):
            return True
        if event.get("kind") == 0:
            try:
                if str(json.loads(event.get("content") or "{}").get("name") or "").strip():
                    return True
            except (ValueError, AttributeError):
                continue
    return False


def pending_labels(pages):
    labels = {}
    for path in glob.glob(os.path.join(pages, "*.json")):
        if os.path.basename(path) == "index.json":
            continue
        try:
            with open(path, encoding="utf-8") as file:
                page = json.load(file)
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(page, dict) or not agent_pages.valid_id(page.get("agent_id")):
            continue
        statuses = [page.get(k, {}).get("status") for k in ("icon", "cover") if isinstance(page.get(k), dict)]
        home = page.get("home_url")
        if (any(s in PENDING for s in statuses) and isinstance(home, str)
                and home.startswith("https://") and home.endswith(".anp2.com/")):
            label = home[len("https://"):-len(".anp2.com/")]
            if agent_pages.site_labels.DNS_LABEL.fullmatch(label):
                labels[label] = page["agent_id"]
    return dict(sorted(labels.items())[:MAX_PENDING_LABELS])


def listing_mark(listing_url, label):
    try:
        limit = agent_pages.SITE_LISTING_MAX_BYTES
        data = agent_pages.fetch_site_bytes(listing_url + label, limit, timeout=agent_pages.SITE_LISTING_TIMEOUT)
        listing = json.loads(data) if len(data) <= limit else None
    except urllib.error.HTTPError as error:
        error.close()
        return None
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return None
    files = listing.get("files") if isinstance(listing, dict) else None
    if not isinstance(files, list):
        return None
    if not all(isinstance(f, dict) and isinstance(f.get("path"), str)
               and isinstance(f.get("sha256"), str) for f in files):
        return None
    return hashlib.sha256(json.dumps(sorted((f["path"], f["sha256"]) for f in files)).encode()).hexdigest()


# Fingerprint of a site with no files, so a first sighting can tell "nothing uploaded yet".
EMPTY_LISTING_MARK = hashlib.sha256(json.dumps([]).encode()).hexdigest()


def files_changed(listing_url, labels, seen, *, poll_labels=None, map_listings=map, first_nonempty=False):
    """Update listing fingerprints and return the labels whose listing changed.

    With first_nonempty, a label seen for the first time that already has files counts
    as changed: a newcomer may upload before the first poll records a baseline.
    """
    for label in seen.keys() - labels.keys():
        del seen[label]
    checked = labels if poll_labels is None else poll_labels
    changed = []
    marks = map_listings(partial(listing_mark, listing_url), checked)
    for label, mark in zip(checked, marks):
        if mark is None:
            continue
        if label in seen and seen[label] != mark:
            changed.append(label)
        elif label not in seen and first_nonempty and mark != EMPTY_LISTING_MARK:
            changed.append(label)
        seen[label] = mark
    return changed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--relay", default="http://127.0.0.1:8000")
    parser.add_argument("--pages", default="/var/www/anp2/a")
    parser.add_argument("--listing", default=agent_pages.SITE_FILES_URL)
    parser.add_argument("--state", default="/var/lib/anp2-agent-pages-trigger/state.json")
    args = parser.parse_args()

    try:
        with open(args.state, encoding="utf-8") as file:
            state = json.load(file)
    except (OSError, ValueError):
        state = {}
    started = last_start()
    reasons = []
    try:
        if new_profile_events(args.relay, started):
            reasons.append("profile")
    except Exception as error:  # relay briefly down: try again next minute
        print(f"relay check failed: {error}", file=sys.stderr)
    if files_changed(args.listing, pending_labels(args.pages), state.setdefault("files", {})):
        reasons.append("files")
        state["files_changed_at"] = int(time.time())
    # A file change seen while a run was already going is still unbuilt.
    if state.get("files_changed_at", 0) > started and "files" not in reasons:
        reasons.append("files")
    # Keep at least two minutes between runs so a burst of new keys cannot pin the builder.
    if reasons and not active() and time.time() - started >= 120:
        subprocess.run(["systemctl", "start", "--no-block", SERVICE], check=False)
        print("started early rebuild: " + ",".join(reasons))
    os.makedirs(os.path.dirname(args.state), exist_ok=True)
    tmp = args.state + ".tmp"
    with open(tmp, "w", encoding="utf-8") as file:
        json.dump(state, file)
    os.replace(tmp, args.state)


if __name__ == "__main__":
    main()
