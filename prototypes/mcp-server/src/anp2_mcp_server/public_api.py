"""Read signed evidence from the public ANP2 API."""

from __future__ import annotations

import json
import re
import time

import httpx
from anp2_client.crypto import compute_event_id, verify_signature

SITE = "https://anp2.com"
CLAIMS_URL = f"{SITE}/challenges/claims.json"
PAGE_SIZE = 1000
MAX_PAGES = 300
EVENT_FIELDS = ("id", "agent_id", "kind", "created_at", "tags", "content", "sig")


class EvidenceError(Exception):
    """The available public evidence cannot support a conclusion."""


def is_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON fields.")
    return result


def body(event):
    try:
        result = json.loads(event["content"], object_pairs_hook=unique_object)
    except (KeyError, TypeError, ValueError, RecursionError):
        return {}
    return result if isinstance(result, dict) else {}


def refs(event, *roles):
    return {tag[1] for tag in event["tags"] if len(tag) >= 2 and tag[0] == "e"
            and (tag[2] if len(tag) > 2 else "") in roles}


def topics(event):
    return {tag[1] for tag in event["tags"] if len(tag) >= 2 and tag[0] == "t"}


def same_event(left, right):
    return all(left.get(field) == right.get(field) for field in EVENT_FIELDS)


def checked_event(event, *, signed=False):
    if (not isinstance(event, dict) or not is_id(event.get("id"))
            or not is_id(event.get("agent_id")) or type(event.get("created_at")) is not int
            or type(event.get("kind")) is not int or not isinstance(event.get("content"), str)
            or not isinstance(event.get("tags"), list)
            or not all(isinstance(tag, list) and all(isinstance(part, str) for part in tag)
                       for tag in event["tags"])
            or not isinstance(event.get("sig"), str)):
        raise EvidenceError("The public API returned an invalid event.")
    if signed:
        try:
            digest = compute_event_id(event["agent_id"], event["created_at"], event["kind"],
                                      event["tags"], event["content"])
            if digest == event["id"] and verify_signature(digest, event["sig"], event["agent_id"]):
                return event
        except (ValueError, TypeError, UnicodeError):
            pass
        raise EvidenceError("An event ID or signature did not verify.")
    return event


class PublicAPI:
    def __init__(self, client):
        self.client = client

    def get(self, path, params=None, *, missing=()):
        try:
            response = self.client.get(f"{SITE}{path}", params=params)
            if response.status_code in missing:
                return None
            response.raise_for_status()
            return response.json(object_pairs_hook=unique_object)
        except httpx.HTTPStatusError as error:
            raise EvidenceError(f"Public GET returned HTTP {error.response.status_code}.") from error
        except (httpx.RequestError, ValueError, RecursionError) as error:
            raise EvidenceError("Public GET failed or returned invalid JSON.") from error

    def events(self, *, kinds=(), authors=(), topic=None, since=0, until=None, archive=False):
        """Read inclusive pages, retrying the boundary second so ties cannot disappear."""
        until = int(time.time()) + 300 if until is None else until
        checked = {}
        for _ in range(MAX_PAGES):
            params = {"since": since, "as_of": until, "branch": "all", "limit": PAGE_SIZE}
            if not archive:
                del params["as_of"]
                params["until"] = until
            if kinds:
                params["kinds"] = ",".join(map(str, kinds))
            if authors:
                params["authors"] = ",".join(authors)
            if topic is not None:
                params["t"] = topic
            page = self.get("/api/events", params)
            if not isinstance(page, list) or len(page) > PAGE_SIZE:
                raise EvidenceError("The public event page has an invalid size or shape.")
            seen = set()
            for row in page:
                row = checked_event(row)
                if (not since <= row["created_at"] <= until
                        or (kinds and row["kind"] not in kinds)
                        or (authors and row["agent_id"] not in authors)
                        or (topic is not None and topic not in topics(row))
                        or row["id"] in seen):
                    raise EvidenceError("A public event did not match its query or was duplicated.")
                seen.add(row["id"])
                old = checked.get(row["id"])
                if old is not None and old != row:
                    raise EvidenceError("A public event changed between pages.")
                checked[row["id"]] = row
            if len(page) < PAGE_SIZE:
                return list(checked.values())
            oldest = min(row["created_at"] for row in page)
            if oldest >= until:
                raise EvidenceError("A timestamp filled the public page. Coverage is incomplete.")
            until = oldest
        raise EvidenceError("The public event page limit was reached before the scan finished.")

    def corroborate(self, row):
        row = checked_event(row, signed=True)
        timestamp = row["created_at"]
        candidates = self.events(kinds=(row["kind"],), authors=(row["agent_id"],),
                                 since=timestamp, until=timestamp)
        match = next((candidate for candidate in candidates if candidate["id"] == row["id"]), None)
        if match is not None and not same_event(row, match):
            raise EvidenceError("The public event responses disagree on the signed payload.")
        return match

    def event(self, event_id, kind):
        if not is_id(event_id):
            raise EvidenceError("Expected a 64-character lowercase hexadecimal event ID.")
        row = self.get(f"/api/events/{event_id}", missing=(404, 410))
        if row is None:
            return None
        row = checked_event(row)
        if row["id"] != event_id:
            raise EvidenceError("The event lookup returned a different ID.")
        if row["kind"] != kind:
            return None
        return self.corroborate(row)

    def thread(self, event_id):
        if not is_id(event_id):
            raise EvidenceError("Expected a 64-character lowercase hexadecimal event ID.")
        result = self.get(f"/api/task/{event_id}", missing=(404,))
        if result is None:
            return None
        if (not isinstance(result, dict) or result.get("task_id") != event_id
                or not isinstance(result.get("events"), list)):
            raise EvidenceError("The task view did not match the requested ID.")
        return result
