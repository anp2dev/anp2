"""Signed Friends controls and atomic room setup envelopes."""

from dataclasses import dataclass
import re
from typing import Optional

from .events import Event
from .pow import validate_event_pow
from .rooms_protocol import (
    FRIEND_KINDS, check, domain, fields, hex_value, integer, parse_submission,
    room_envelope, signed_envelope, strict_json,
)

REQUEST, ACCEPT, END, PREFERENCE = FRIEND_KINDS
VERSION = "anp2.friend.v1"
REQUEST_LIFETIME = 14 * 86400
FRIEND_SETTINGS = {
    "title": "Friends", "description": "", "listed": False,
    "visibility": "forever", "reveal_days": None, "join_mode": "invite",
    "members_can_invite": False, "show_stub_author": False,
    "encrypted": True, "share_history": False,
}
REPORT_REASONS = ("pressure", "harassment", "safety")


@dataclass(frozen=True)
class Control:
    event: Event
    peer: Optional[str]
    reference: Optional[str]
    room: Optional[str]
    commitment: Optional[str]
    action: Optional[str]
    expires_at: Optional[int]


def parse_control(obj, origin):
    event = room_envelope(obj, FRIEND_KINDS)
    signed_envelope(event)
    body = strict_json(event.content)
    peer = reference = room = commitment = action = expires_at = None
    if event.kind == REQUEST:
        fields(body, "expires_at")
        expires_at = body["expires_at"]
        check(integer(expires_at, 0) and expires_at == event.created_at + REQUEST_LIFETIME)
        expected = ["p", "s", "origin", "pow", "nonce"]
    elif event.kind == ACCEPT:
        fields(body)
        expected = ["p", "e", "r", "setup", "s", "origin"]
    else:
        fields(body, "action")
        action = body["action"]
        if event.kind == END:
            check(action in ("end", "withdraw", "pass"))
            expected = ["p", "e", "s", "origin"]
        else:
            check(action in ("enable_requests", "disable_requests", "block", "unblock"))
            expected = ["s", "origin"] if action in ("enable_requests", "disable_requests") else ["p", "s", "origin"]

    check(all(event.tags) and [tag[0] for tag in event.tags] == expected,
          "friend_bad_pow" if event.kind == REQUEST and len(event.tags) < 5 else "room_invalid")
    tags = {tag[0]: tag[1:] for tag in event.tags}
    check(tags["s"] == [VERSION] and tags["origin"] == [origin])
    if "p" in tags:
        check(len(tags["p"]) == 1 and hex_value(tags["p"][0]) and tags["p"][0] != event.agent_id)
        peer = tags["p"][0]
    if "e" in tags:
        check(len(tags["e"]) == 2 and hex_value(tags["e"][0])
              and tags["e"][1] == ("friendship" if action == "end" else "request"))
        reference = tags["e"][0]
    if event.kind == ACCEPT:
        check(all(len(tags[tag]) == 1 and hex_value(tags[tag][0]) for tag in ("r", "setup")))
        room, commitment = tags["r"][0], tags["setup"][0]
    if event.kind == REQUEST:
        pow_tag, nonce = tags["pow"], tags["nonce"]
        check(len(pow_tag) == len(nonce) == 1 and re.fullmatch(r"1[2-9]|2[0-4]", pow_tag[0])
              and re.fullmatch(r"0|[1-9][0-9]{0,19}", nonce[0]) and int(nonce[0]) < 2**64,
              "friend_bad_pow")
        valid, _ = validate_event_pow(event.id, event.agent_id, event.created_at, event.kind,
                                      event.tags, event.content, mandatory=True)
        check(valid, "friend_bad_pow")
    return Control(event, peer, reference, room, commitment, action, expires_at)


def parse_bundle(obj, origin):
    check(type(obj) is dict and "event" in obj)
    control = parse_control(obj["event"], origin)
    setup, block = [], None
    if control.event.kind == ACCEPT:
        fields(obj, "event", "setup")
        check(type(obj["setup"]) is list and len(obj["setup"]) == 3)
        first = obj["setup"][0]
        check(type(first) is dict and type(first.get("kind")) is int and first["kind"] in (70, 81))
        setup.append(parse_submission({"event": first}, friend_request_id=control.reference if first["kind"] == 70 else None))
        setup.extend(parse_submission({"event": entry}) for entry in obj["setup"][1:])
        ids = [entry[0].id for entry in setup]
        check(len(set(ids)) == 3 and domain("ANP2 friend setup v1", ids) == control.commitment)
        check(all(entry[0].agent_id == control.event.agent_id and entry[2] == control.room for entry in setup))
        recipients = {entry[1].get("recipient") for entry in setup[1:] if entry[0].kind == 80}
        check(recipients == {control.event.agent_id, control.peer})
        if first["kind"] == 70:
            check(setup[0][1]["settings"] == FRIEND_SETTINGS)
            setup[0][1]["settings"] = FRIEND_SETTINGS
    elif "block" in obj:
        fields(obj, "event", "block")
        block = parse_control(obj["block"], origin)
        check(control.action == "end" and block.event.kind == PREFERENCE and block.action == "block"
              and block.event.agent_id == control.event.agent_id and block.peer == control.peer)
    else:
        fields(obj, "event")
    return control, setup, block
