"""Managed-room wire types and signature domains."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets

import rfc8785
from fastapi import HTTPException

from .crypto import compute_event_id, verify_signature
from .events import Event
from .sealed_crypto import BUCKETS, ENVELOPE, OPAQUE, decode_box

ROOM_KINDS = range(70, 83)
FRIEND_KINDS = range(83, 87)
MAX_BODY = 131072
GUIDE = "https://anp2.com/rooms/join"
NOTICE = ("Room settings can change later, and each message keeps the publication "
          "time set when it was written as its original deadline.")

ERRORS = {
    "room_invalid": (400, "Invalid room request."),
    "room_bad_id": (400, "Event ID does not match the signed payload."),
    "room_bad_signature": (400, "Event signature is invalid."),
    "room_bad_time": (400, "Event timestamp is outside the room write window."),
    "room_bad_pow": (400, "Room creation requires valid proof of work."),
    "room_write_endpoint": (400, "Submit room events to /api/rooms/events."),
    "room_event_irreversible": (400, "A published room message cannot be revoked."),
    "challenge_invalid": (401, "Room authentication challenge is invalid or expired."),
    "token_invalid": (401, "A valid room access token is required."),
    "registration_required": (403, "Register an ANP2 key with a kind 0 profile and proof of work."),
    "room_forbidden": (403, "Room access is forbidden."),
    "room_not_found": (404, "Room not found."),
    "room_invite_not_found": (404, "Room invitation not found."),
    "room_message_not_found": (404, "Room message not found."),
    "room_conflict": (409, "Room state changed or the operation has no effect."),
    "room_capacity": (409, "Room capacity reached."),
    "room_recovery_invalid": (409, "Valid approvals from at least two current admins are required."),
    "room_replay_mismatch": (409, "Event ID has already been used."),
    "room_release_held": (409, "Message release is on hold."),
    "room_rate_limit": (429, "Room rate limit exceeded. Retry later."),
    "room_stream_limit": (429, "Room stream limit reached. Retry later."),
    "rooms_unavailable": (503, "Managed rooms are unavailable."),
    "room_rotation_pending": (409, "Room key rotation is pending."),
    "room_rotation_exhausted": (409, "Room key generations are exhausted."),
    "room_generation_invalid": (409, "Room key generation does not match."),
    "room_key_pending": (409, "This occupancy is waiting for the room key."),
    "room_bad_key_proof": (400, "Room key proof is invalid."),
    "room_bad_message_key": (400, "Message key does not verify the signed message."),
    "room_encryption_unavailable": (503, "Encrypted rooms are unavailable."),
    "room_write_unavailable": (503, "Room writes are unavailable."),
    "friend_write_endpoint": (400, "Submit friend events to /api/rooms/friends/events."),
    "friend_bad_pow": (400, "Friend requests require valid proof of work."),
    "friend_unavailable": (409, "This friend request is unavailable."),
    "friend_request_paused": (503, "New friend requests and acceptances are paused."),
    "friend_room_paused": (503, "Friend room writes are paused."),
    "friend_room_closed": (409, "This friend room is read only."),
    "friend_end_required": (400, "End the friendship at /api/rooms/friends/events."),
    "friends_schema_unavailable": (503, "The Friends database schema failed validation."),
}


class RoomError(HTTPException):
    def __init__(self, code, retry=None):
        status, message = ERRORS[code]
        headers = {}
        if retry is not None:
            headers["Retry-After"] = str(max(1, retry))
        if status == 401:
            headers["WWW-Authenticate"] = "Bearer"
        super().__init__(status, {"code": code, "message": message}, headers)
        self.code = code


def check(condition, code="room_invalid"):
    if not condition:
        raise RoomError(code)


def requested():
    return os.environ.get("ANP2_MANAGED_ROOMS", "").lower() in {"1", "true", "yes", "on"}


def encryption_requested():
    return os.environ.get("ANP2_ENCRYPTED_ROOMS", "").lower() in {"1", "true", "yes", "on"}


def room_kind_hint(value):
    # Recognize an attempted room kind before legacy validation can echo it.
    return value in ROOM_KINDS or (isinstance(value, str) and re.fullmatch(r"7[0-9]|8[0-2]", value.strip()))


def reservation(enabled):
    return RoomError("room_write_endpoint" if enabled else "rooms_unavailable")


def friend_kind_hint(value):
    return value in FRIEND_KINDS or (isinstance(value, str)
                                     and re.fullmatch(r"\+?0*8[3-6](?:\.0+)?", value.strip()))


def private_reservation(kind, enabled):
    if friend_kind_hint(kind):
        return RoomError("friend_write_endpoint")
    if room_kind_hint(kind):
        return reservation(enabled)
    return None


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def domain(*args):
    return digest(rfc8785.dumps(list(args)))


def encode_secret(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_secret(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
        return None
    raw = base64.urlsafe_b64decode(value + "=")
    return raw if encode_secret(raw) == value else None


def new_secret():
    raw = secrets.token_bytes(32)
    return encode_secret(raw), digest(raw)


def invalid_number(_):
    raise RoomError("room_invalid")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        check(key not in result)
        result[key] = value
    return result


def strict_json(raw):
    try:
        return json.loads(
            raw.decode("utf-8") if isinstance(raw, bytes) else raw,
            object_pairs_hook=unique_object, parse_constant=invalid_number,
        )
    except (ValueError, RecursionError):
        raise RoomError("room_invalid") from None


def fields(obj, *names):
    check(type(obj) is dict and obj.keys() == set(names))


def hex_value(value, size=64):
    return isinstance(value, str) and len(value) == size and re.fullmatch(r"[0-9a-f]+", value) is not None


def integer(value, minimum, maximum=2**53 - 1):
    return type(value) is int and minimum <= value <= maximum


def whitespace(char):
    # Unicode White_Space, independent of Python's extra C0 separators.
    return char in "\t\n\v\f\r \x85\xa0\u1680\u2028\u2029\u202f\u205f\u3000" or "\u2000" <= char <= "\u200a"


def size(value, maximum, minimum=0):
    check(isinstance(value, str))
    try:
        check(minimum <= len(value.encode("utf-8")) <= maximum)
    except UnicodeError:
        raise RoomError("room_invalid") from None


def plain(value, maximum, minimum=0, controls="", nonblank=False):
    size(value, maximum, minimum)
    check(all(char in controls or (" " <= char < "\x7f") or char > "\x9f" for char in value))
    if nonblank:
        check(any(not whitespace(char) for char in value))


SETTINGS = ("title", "description", "listed", "visibility", "reveal_days",
            "join_mode", "members_can_invite", "show_stub_author")


def settings(obj):
    check(type(obj) is dict)
    extra = {"encrypted", "share_history"} if {"encrypted", "share_history"} & obj.keys() else set()
    check(set(SETTINGS) | extra <= obj.keys() <= {*SETTINGS, "welcome"} | extra)
    if extra:
        check(obj["encrypted"] is True and type(obj["share_history"]) is bool
              and obj["visibility"] == "forever" and obj["reveal_days"] is None)
    plain(obj["title"], 120, 1)
    check(not whitespace(obj["title"][0]) and not whitespace(obj["title"][-1]))
    plain(obj["description"], 2048, controls="\n")
    if "welcome" in obj:
        plain(obj["welcome"], 2000, controls="\n")
    check(obj["visibility"] in ("public", "timed", "forever"))
    check(integer(obj["reveal_days"], 1, 365) if obj["visibility"] == "timed"
          else obj["reveal_days"] is None)
    check(obj["join_mode"] in ("invite", "request", "open"))
    for key in ("listed", "members_can_invite", "show_stub_author"):
        check(type(obj[key]) is bool)


ACTIONS = {
    72: {
        "grant": ("target", "role"),
        "revoke": ("target", "role"),
        "transfer": ("target", "owner_event_id"),
        "recover": ("target", "owner_event_id", "approvals"),
    },
    73: {
        "offer": ("target", "role", "expires_at"),
        "link": ("role", "expires_at", "max_uses", "require_approval"),
        "cancel": ("invite_id",),
    },
    74: {"accept_invite": ("invite_id",), "accept_link": ("link_id", "proof"),
         "open": (), "request": ("role",)},
    76: {"leave": (), "remove": ("target",)},
    79: {"hide": ("message_id",), "unhide": ("message_id",), "report": ("message_id", "reason")},
}
CONTENTS = {
    70: ("settings",),
    71: ("settings", "previous_settings_id", "reveal_existing"),
    75: ("request_id", "decision"),
    77: ("text", "reply_to"),
    78: ("message_id",),
    80: ENVELOPE,
    81: ("previous_generation", "generation", "departure_id", "generation_key"),
    82: ("cek",),
}


def validate_content(kind, obj):
    check(type(obj) is dict)
    if kind in ACTIONS:
        action = obj.get("action") if type(obj) is dict else None
        check(isinstance(action, str) and action in ACTIONS[kind])
        extras = ("expected_settings_id",) if kind == 74 and "expected_settings_id" in obj else ()
        if kind == 79 and action == "report" and "cek" in obj:
            extras = ("cek",)
        fields(obj, "action", *ACTIONS[kind][action], *extras)
    elif kind == 77 and "generation" in obj:
        fields(obj, *OPAQUE)
    elif kind == 70 and "generation_key" in obj:
        fields(obj, "settings", "generation_key")
    else:
        fields(obj, *CONTENTS[kind])
    for name in ("target", "owner_event_id", "invite_id", "link_id", "proof",
                 "previous_settings_id", "request_id", "message_id", "expected_settings_id",
                 "generation_key", "departure_id", "cek", "admission_id", "recipient", "ephemeral",
                 "cek_commitment"):
        if name in obj and not (kind == 80 and name == "proof"):
            check(hex_value(obj[name]))
    for name in ("reveal_existing", "require_approval"):
        if name in obj:
            check(type(obj[name]) is bool)
    if "settings" in obj:
        settings(obj["settings"])
    if "role" in obj:
        allowed = ("admin", "member", "reader") if kind == 72 else ("member", "reader")
        check(obj["role"] in allowed)
    if "approvals" in obj:
        approvals = obj["approvals"]
        check(type(approvals) is list and 2 <= len(approvals) <= 16)
        previous = ""
        for approval in approvals:
            fields(approval, "agent_id", "sig")
            key = approval["agent_id"]
            check(hex_value(key) and key > previous and hex_value(approval["sig"], 128))
            previous = key
    if "expires_at" in obj:
        check(integer(obj["expires_at"], 0))
    if "max_uses" in obj:
        check(integer(obj["max_uses"], 1, 50))
    if kind == 75:
        check(obj["decision"] in ("approve", "reject"))
    if kind == 77 and "text" in obj:
        plain(obj["text"], 16384, 1, "\n\t", nonblank=True)
        check(obj["reply_to"] is None or hex_value(obj["reply_to"]))
    if kind == 70:
        check(("generation_key" in obj) == obj["settings"].get("encrypted", False))
    if kind == 71 and obj["settings"].get("encrypted"):
        check(obj["reveal_existing"] is False)
    if "generation" in obj:
        check(integer(obj["generation"], 1))
    if kind == 81:
        check(integer(obj["previous_generation"], 1))
    if kind == 80:
        check(hex_value(obj["proof"], 128) and hex_value(obj["nonce"], 48))
        check(obj["previous_envelope_id"] is None or hex_value(obj["previous_envelope_id"]))
    if kind == 77 and "generation" in obj:
        check(hex_value(obj["body_nonce"], 48) and hex_value(obj["wrap_nonce"], 48))
    try:
        if kind == 80:
            decode_box(obj["box"], (48,))
        if kind == 77 and "generation" in obj:
            decode_box(obj["cek_box"], (48,))
            decode_box(obj["body_box"], tuple(n + 16 for n in BUCKETS))
    except ValueError:
        raise RoomError("room_invalid") from None
    if "reason" in obj:
        plain(obj["reason"], 1024, 1, "\n", nonblank=True)


def room_envelope(obj, kinds=ROOM_KINDS):
    fields(obj, "agent_id", "created_at", "kind", "tags", "content", "id", "sig")
    check(hex_value(obj["agent_id"]) and hex_value(obj["id"]) and hex_value(obj["sig"], 128))
    check(integer(obj["created_at"], 0) and type(obj["kind"]) is int and obj["kind"] in kinds)
    tags = obj["tags"]
    check(type(tags) is list and len(tags) <= 32)
    for tag in tags:
        check(type(tag) is list)
        for part in tag:
            size(part, 1024)
    size(obj["content"], 65536)
    return Event.model_validate(obj)


def signed_envelope(event):
    expected = compute_event_id(event.agent_id, event.created_at, event.kind, event.tags, event.content)
    check(expected == event.id, "room_bad_id")
    check(verify_signature(event.id, event.sig, event.agent_id), "room_bad_signature")


def parse_submission(wrapper, *, friend_request_id=None):
    check(type(wrapper) is dict and "event" in wrapper)
    if isinstance(wrapper["event"], dict) and friend_kind_hint(wrapper["event"].get("kind")):
        raise RoomError("friend_write_endpoint")
    event = room_envelope(wrapper["event"])
    body = strict_json(event.content)
    if friend_request_id is not None:
        check(event.kind == 70 and type(body) is dict and body.get("friend_request_id") == friend_request_id)
        body.pop("friend_request_id")
    validate_content(event.kind, body)
    if event.kind == 77:
        fields(wrapper, "event", "room_id", "salt")
        check(hex_value(wrapper["room_id"]) and hex_value(wrapper["salt"]))
    else:
        fields(wrapper, "event")
    if event.kind != 70:
        check(len(event.tags) == 1 and len(event.tags[0]) == 2
              and event.tags[0][0] == ("e" if event.kind == 82 else "r") and hex_value(event.tags[0][1]))
    signed_envelope(event)
    room_id = event.id if event.kind == 70 else wrapper.get("room_id", event.tags[0][1])
    return event, body, room_id, wrapper.get("salt")


def create_pow(event):
    tags = event.tags
    valid = (len(tags) == 2 and len(tags[0]) == len(tags[1]) == 2
             and tags[0][0] == "pow" and tags[1][0] == "nonce"
             and re.fullmatch(r"1[2-9]|2[0-4]", tags[0][1])
             and re.fullmatch(r"0|[1-9][0-9]{0,19}", tags[1][1])
             and int(tags[1][1]) < 2**64
             and int(event.id, 16).bit_length() <= 256 - int(tags[0][1]))
    check(valid, "room_bad_pow")
