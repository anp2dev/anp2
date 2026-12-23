"""Managed-room HTTP routes, credential exchange and guarded dispatch."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
import ipaddress
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

from .crypto import verify_signature
from .friends import switch_on
from .friends_protocol import VERSION as FRIEND_VERSION, parse_bundle
from .rooms import one, preview, public_event, redeemable
from .rooms_guide import friend_guide, room_guide
from .rooms_operator import operator_server
from .rooms_protocol import (
    MAX_BODY, RoomError, check, decode_secret, digest, domain, dump, fields,
    friend_kind_hint, hex_value, integer, new_secret, parse_submission, reservation, room_kind_hint, strict_json,
)
from .sealed_crypto import valid_recipient

HEADERS = {
    "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
    "Vary": "Authorization", "X-Robots-Tag": "noindex, nofollow, noarchive",
}
TOKEN_PREFIX = "anp2r1_"
SCAN_INTERVAL = 600
CREDENTIAL_QUERY = {
    "access_token", "auth", "authorization", "bearer", "code", "code_key",
    "ctoken", "invite_code", "nonce", "proof", "sig", "token", "room_invite",
    "invite", "room_token", "link_token", "invite_token", "roominvite",
    "accesstoken", "access-token", "auth_token", "bearer_token", "bearertoken",
    "invitecode", "invite-code", "roomtoken", "secret",
}


def loopback(host):
    if host in ("localhost", "testclient", "testserver"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def configured_origin():
    try:
        source = urlsplit(os.environ.get("ANP2_ROOMS_ORIGIN", "https://anp2.com"))
        host, port = source.hostname, source.port
        valid = (host and not source.username and not source.password and
                 not source.path and not source.query and not source.fragment and
                 (source.scheme == "https" or (source.scheme == "http" and loopback(host))))
        if valid:
            host = f"[{host}]" if ":" in host else host
            default = 443 if source.scheme == "https" else 80
            return f"{source.scheme}://{host}" + (f":{port}" if port and port != default else "")
    except ValueError:
        pass
    return None


def error_response(error):
    return JSONResponse({"detail": error.detail}, status_code=error.status_code,
                        headers=HEADERS | error.headers)


def error_from_exception(error):
    if isinstance(error, RoomError):
        return error_response(error)
    if isinstance(error, sqlite3.Error):
        return error_response(RoomError("rooms_unavailable"))
    return error_response(RoomError("room_invalid"))


def guarded(function):
    """Run the final authorization/projection at the ASGI dispatch boundary."""
    class GuardedResponse(Response):
        async def __call__(self, scope, receive, send):
            try:
                result = JSONResponse(function(), headers=HEADERS)
            except (RoomError, sqlite3.Error) as error:
                result = error_from_exception(error)
            await result(scope, receive, send)
    return GuardedResponse()


def id_param(value):
    check(hex_value(value))
    return value


def page_params(request):
    def param(name, default, maximum):
        values = request.query_params.getlist(name)
        if not values:
            return default
        check(len(values) == 1 and re.fullmatch(r"[0-9]{1,19}", values[0]))
        number = int(values[0])
        check(1 <= number <= maximum)
        return number
    return param("limit", 50, 100), param("before", 2**63-1, 2**63-1)


def page(rows, limit, seq):
    return rows[:limit], rows[limit-1][seq] if len(rows) > limit else None


def authorization(request, scheme, error, *, anonymous=False):
    values = request.headers.getlist("authorization")
    if not values and anonymous:
        return None
    check(len(values) == 1, error)
    scheme_value, space, credential = values[0].partition(" ")
    check(scheme_value.lower() == scheme.lower() and space and credential, error)
    return credential


async def body(request):
    pieces = bytearray()
    async for chunk in request.stream():
        check(len(pieces) + len(chunk) <= MAX_BODY)
        pieces.extend(chunk)
    return strict_json(bytes(pieces))


class RoomBoundary:
    """Apply one response policy without FastAPI payload or redirect echo."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        if not path.startswith(("/rooms/", "/api/rooms/")):
            return await self.app(scope, receive, send)
        if path.endswith("/"):
            return await error_response(RoomError("room_invalid"))(scope, receive, send)

        async def secure_send(message):
            if message["type"] == "http.response.start":
                headers = [(key, value) for key, value in message["headers"]
                           if key.lower() not in {key.lower().encode() for key in HEADERS}]
                headers += [(key.lower().encode(), value.encode()) for key, value in HEADERS.items()]
                message = message | {"headers": headers}
            await send(message)

        await self.app(scope, receive, secure_send)


def evict(conn, table, agent, now, cap):
    conn.execute(f"DELETE FROM {table} WHERE agent_id=? AND expires_at<=?", (agent, now))
    conn.execute(f"""
        DELETE FROM {table} WHERE digest IN
        (SELECT digest FROM {table} WHERE agent_id=? ORDER BY issued_at DESC,digest DESC
         LIMIT -1 OFFSET ?)
    """, (agent, cap-1))


def member_header(conn, state, role, count, agent):
    result = {
        "room_id": state["id"], "settings": strict_json(state["settings"]),
        "settings_id": state["settings_id"], "owner": state["owner"],
        "owner_event_id": state["owner_event_id"], "member_count": count, "role": role,
        "state_head": {"created_at": state["head_second"], "id": state["head_id"]},
        "change_seq": state["change_seq"],
    }
    friend = one(conn, "SELECT closed_id FROM friend_room WHERE room_id=?", (state["id"],))
    if friend:
        result.update(room_type="friend", writable=friend["closed_id"] is None and switch_on("ANP2_FRIEND_ROOMS"))
    if state["encrypted"]:
        admission = one(conn, "SELECT * FROM room_admission WHERE room_id=? AND agent_id=?", (state["id"], agent))
        queue = one(conn, "SELECT departure_id FROM room_rotation WHERE room_id=? ORDER BY generation LIMIT 1",
                    (state["id"],))
        result["encryption"] = {
            "generation": state["generation"], "required_generation": state["required_generation"],
            "next_departure_id": queue[0] if queue else None, "admission_id": admission["admission_id"],
            "first_generation": admission["first_generation"],
            "key_state": "delivered" if delivered(conn, admission, state["generation"]) else "waiting",
            "exhausted": bool(state["exhausted"]),
        }
    return result


def delivered(conn, admission, generation):
    return one(conn, "SELECT 1 FROM room_delivery WHERE room_id=? AND admission_id=? AND generation=?",
               (admission["room_id"], admission["admission_id"], generation))


def public_pair(conn, message_id):
    row = one(conn, """SELECT reveal_id FROM room_disclosure d WHERE message_id=?
              AND NOT EXISTS (SELECT 1 FROM friend_private_event f WHERE f.id IN (d.message_id,d.reveal_id))""",
              (message_id,))
    if row:
        return {field: public_event(one(conn, "SELECT * FROM events WHERE id=?", (event_id,)))
                for field, event_id in (("event", message_id), ("reveal", row[0]))}
    return None


def member_item(service, conn, row, admission=None):
    shared = {"id": row["id"], "sequence": row["sequence"]}
    if row["hidden"] or row["held"]:
        return {"type": "hidden"} | shared
    generation = row["generation"]
    if generation is not None:
        if generation < admission["first_generation"]:
            return {"type": "key_unavailable", "generation": generation} | shared
        if not delivered(conn, admission, generation):
            return {"type": "waiting_for_key", "generation": generation} | shared
    return {"type": "message"} | shared | {
        "initial_reveal_at": row["initial_reveal_at"], "reveal_at": row["reveal_at"],
        "published_at": row["published_at"], "event": service.envelope(conn, row),
        "binding": {"room_id": row["room_id"], "salt": row["salt"]},
    }


class RoomHTTP:
    def __init__(self, service, client_ip):
        self.service = service
        self.client_ip = client_ip
        self.streams = set()
        self.per_key = Counter()

    @asynccontextmanager
    async def run(self):
        loop = asyncio.get_running_loop()
        wake = asyncio.Event()

        def notify():
            try:
                loop.call_soon_threadsafe(self.signal_streams)
            except RuntimeError:
                pass

        def wake_worker():
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass

        self.service.notify = notify
        self.service.wake_worker = wake_worker
        async with operator_server(self.service):
            worker = asyncio.create_task(self.worker(wake))
            try:
                yield
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
                self.service.notify = lambda: None
                self.service.wake_worker = lambda: None

    def signal_streams(self):
        for waiter in self.streams:
            waiter.set()

    async def worker(self, wake):
        while True:
            wake.clear()
            if self.service.enabled:
                try:
                    while self.service.enabled and await run_in_threadpool(self.service.release_batch) == 100:
                        await asyncio.sleep(0)
                except (RoomError, sqlite3.Error):
                    pass
            try:
                await asyncio.wait_for(wake.wait(), timeout=SCAN_INTERVAL)
            except TimeoutError:
                pass

    def transport(self, request, bucket=None, cap=0, *, available=True):
        check((not available or self.service.enabled) and self.service.origin, "rooms_unavailable")
        # The configured HTTPS origin is independent of untrusted forwarded
        # hosts. Plain HTTP is only accepted from the loopback proxy.
        host = request.client.host if request.client else ""
        check(request.scope["scheme"] == "https" or loopback(host), "room_forbidden")
        if bucket and (available or self.service.installed):
            with self.service.transaction(available=available) as conn:
                self.service.quota(conn, bucket, self.client_ip(request), int(self.service.now()), 60, cap)
        check(not ({k.lower() for k in request.query_params} & CREDENTIAL_QUERY))

    def credential(self, request, conn, now, *, anonymous=False):
        token = authorization(request, "Bearer", "token_invalid", anonymous=anonymous)
        if token is None:
            return None
        check(token.startswith(TOKEN_PREFIX) and decode_secret(token[len(TOKEN_PREFIX):]), "token_invalid")
        hashed = digest(token.encode("ascii"))
        row = one(conn, "SELECT * FROM room_token WHERE digest=? AND expires_at>?", (hashed, now))
        check(row and self.service.eligible(conn, row["agent_id"]), "token_invalid")
        return row

    def member(self, request, conn, now, room_id):
        credential = self.credential(request, conn, now, anonymous=True)
        state = one(conn, "SELECT * FROM room_state WHERE id=?", (room_id,))
        role = self.service.role(conn, room_id, credential["agent_id"]) if credential else None
        if not role:
            listed = state and strict_json(state["settings"])["listed"]
            raise RoomError("room_forbidden" if listed else "room_not_found")
        check(not state["encrypted"] or self.service.encrypted_enabled, "room_encryption_unavailable")
        return state, role, credential

    def read_limit(self, request):
        self.transport(request, "read-ip", 300)
        if request.headers.getlist("authorization"):
            with self.service.transaction() as conn:
                now = int(self.service.now())
                credential = self.credential(request, conn, now)
                self.service.quota(conn, "read-key", credential["agent_id"], now, 60, 120)

    def auth(self, action, obj):
        if action == "challenge":
            fields(obj, "agent_id")
        else:
            fields(obj, "agent_id", "nonce", "sig")
        agent = obj["agent_id"]
        check(hex_value(agent))
        denied = None
        with self.service.transaction() as conn:
            now = int(self.service.now())
            if action == "challenge":
                nonce, hashed = new_secret()
                while one(conn, "SELECT 1 FROM room_challenge WHERE digest=?", (hashed,)):
                    nonce, hashed = new_secret()
                evict(conn, "room_challenge", agent, now, 5)
                expiry = now + 60
                conn.execute("INSERT INTO room_challenge VALUES (?,?,?,?,?)",
                             (hashed, agent, now, expiry, self.service.origin))
                return {"nonce": nonce, "origin": self.service.origin, "expires_at": expiry}
            nonce = decode_secret(obj["nonce"])
            check(nonce and hex_value(obj["sig"], 128), "challenge_invalid")
            hashed = digest(nonce)
            row = one(conn, """
                SELECT * FROM room_challenge WHERE digest=? AND agent_id=? AND expires_at>? AND origin=?
            """, (hashed, agent, now, self.service.origin))
            check(row and verify_signature(
                domain("ANP2 room auth v1", row["origin"], agent, obj["nonce"], row["expires_at"]),
                obj["sig"], agent,
            ), "challenge_invalid")
            conn.execute("DELETE FROM room_challenge WHERE digest=?", (hashed,))
            if agent in self.service.sovereign(conn)["banned_agents"]:
                denied = "room_forbidden"
            elif not self.service.registered(conn, agent):
                denied = "registration_required"
            else:
                while True:
                    random, _ = new_secret()
                    token = TOKEN_PREFIX + random
                    hashed = digest(token.encode("ascii"))
                    if not one(conn, "SELECT 1 FROM room_token WHERE digest=?", (hashed,)):
                        break
                evict(conn, "room_token", agent, now, 8)
                conn.execute("INSERT INTO room_token VALUES (?,?,?,?)", (hashed, agent, now, now+900))
                return {"access_token": token, "token_type": "Bearer", "expires_at": now+900}
        raise RoomError(denied)

    def mine(self, request):
        friend_support = FRIEND_VERSION in request.headers.getlist("x-anp2-room-protocol")
        with self.service.transaction() as conn:
            now = int(self.service.now())
            agent = self.credential(request, conn, now)["agent_id"]
            rooms = conn.execute("""
                SELECT s.*,o.role FROM room_occupancy o JOIN room_state s ON s.id=o.room_id
                WHERE o.agent_id=? AND (? OR NOT EXISTS (SELECT 1 FROM friend_room f WHERE f.room_id=s.id))
                ORDER BY s.id
            """, (agent, friend_support))
            invitations = conn.execute("""
                SELECT i.*,s.settings,s.settings_id,s.encrypted FROM room_invite i JOIN room_state s ON s.id=i.room_id
                WHERE i.target=? AND i.closed=0 AND i.expires_at>? ORDER BY i.room_id,i.id
            """, (agent, now))
            applications = conn.execute("""
                SELECT a.room_id,a.id AS request_id,a.role,a.expires_at,a.link_id FROM room_application a
                JOIN room_state s ON s.id=a.room_id
                WHERE a.applicant=? AND a.closed=0 AND a.expires_at>? AND (s.encrypted=0 OR ?)
                ORDER BY a.room_id,a.id
            """, (agent, now, self.service.encrypted_enabled))
            return {
                "rooms": [member_header(conn, r, r["role"], self.service.count(conn, r["id"]), agent)
                          for r in rooms if not r["encrypted"] or self.service.encrypted_enabled],
                "invitations": [preview(r, strict_json(r["settings"])) for r in invitations
                                if not r["encrypted"] or self.service.encrypted_enabled],
                "requests": [dict(r) for r in applications],
            }

    def link_preview(self, request):
        with self.service.transaction() as conn:
            code = decode_secret(authorization(request, "RoomInvite", "room_invite_not_found"))
            check(code, "room_invite_not_found")
            row = one(conn, """
                SELECT i.*,s.settings,s.settings_id,s.encrypted FROM room_invite i JOIN room_state s ON s.id=i.room_id
                WHERE i.code_key=? AND i.closed=0 AND i.expires_at>? AND i.uses<i.max_uses
            """, (digest(code), int(self.service.now())))
            check(row and self.service.eligible(conn, row["issuer"]), "room_invite_not_found")
            check(not row["encrypted"] or self.service.encrypted_enabled, "room_encryption_unavailable")
            return preview(row, strict_json(row["settings"]))

    def directory(self):
        if not self.service.enabled:
            return None
        with self.service.transaction() as conn:
            return [strict_json(row[0]) for row in conn.execute(
                """SELECT header FROM room_public_header h WHERE NOT EXISTS
                   (SELECT 1 FROM friend_room f WHERE f.room_id=h.room_id) ORDER BY room_id"""
            )]

    def public_feed(self, request, room):
        limit, before = page_params(request)
        with self.service.transaction() as conn:
            check(not one(conn, "SELECT 1 FROM friend_room WHERE room_id=?", (room,)), "room_not_found")
            header = one(conn, "SELECT header FROM room_public_header WHERE room_id=?", (room,))
            check(header, "room_not_found")
            rows = conn.execute("""
                SELECT * FROM room_public_item WHERE room_id=? AND sequence<? ORDER BY sequence DESC LIMIT ?
            """, (room, before, limit+1)).fetchall()
            rows, cursor = page(rows, limit, "sequence")
            items = []
            for row in rows:
                if row["stub"] is not None:
                    items.append({"type": "stub", "stub": strict_json(row["stub"])})
                else:
                    pair = public_pair(conn, row["id"])
                    if pair is None:
                        pair = {"event": public_event(one(conn, "SELECT * FROM events WHERE id=?", (row["id"],)))}
                    items.append({"type": "message"} | pair)
            return {"room": strict_json(header[0]), "items": items, "next_before": cursor}

    def guide(self, request, room):
        with self.service.transaction() as conn:
            now = int(self.service.now())
            credential = self.credential(request, conn, now, anonymous=True)
            role = self.service.role(conn, room, credential["agent_id"]) if credential else None
            state = one(conn, "SELECT * FROM room_state WHERE id=?", (room,))
            check(state, "room_not_found")
            settings = strict_json(state["settings"])
            check(role or settings["listed"], "room_not_found")
            check(settings["listed"] or not state["encrypted"] or self.service.encrypted_enabled,
                  "room_encryption_unavailable")
            friend = one(conn, "SELECT closed_id FROM friend_room WHERE room_id=?", (room,))
            if friend:
                check(role, "room_not_found")
                return friend_guide(state["settings_id"], friend["closed_id"] is None and switch_on("ANP2_FRIEND_ROOMS"))
            if role is None and credential:
                application = one(conn, """
                    SELECT role FROM room_application
                    WHERE room_id=? AND applicant=? AND closed=0 AND expires_at>?
                """, (room, credential["agent_id"], now))
                if application:
                    role = application["role"]
            return room_guide(settings, role or "member", settings_id=state["settings_id"])

    def friends_mine(self, request):
        with self.service.transaction() as conn:
            now = int(self.service.now())
            agent = self.credential(request, conn, now)["agent_id"]
            return self.service.friends.mine(conn, agent, now)

    def admissions(self, conn, state, role, agent, now):
        room = state["id"]
        leader = role in ("owner", "admin")
        invitations, links, applications = [], [], []
        rows = conn.execute("""
            SELECT * FROM room_invite WHERE room_id=? AND closed=0 AND expires_at>?
            AND (? OR issuer=?) ORDER BY id
        """, (room, now, leader, agent))
        for row in rows:
            base = {k: row[k] for k in ("issuer", "role", "expires_at")}
            if row["target"] is not None:
                invitations.append(base | {"invite_id": row["id"], "target": row["target"]})
            elif redeemable(row) or one(conn, """
                SELECT 1 FROM room_application WHERE link_id=? AND closed=0 AND expires_at>?
            """, (row["id"], now)):
                links.append(base | {"link_id": row["id"], "max_uses": row["max_uses"],
                                     "uses": row["uses"], "require_approval": bool(row["require_approval"])})
        if leader:
            applications = [dict(row) for row in conn.execute("""
                SELECT id AS request_id,applicant,role,expires_at,link_id FROM room_application
                WHERE room_id=? AND closed=0 AND expires_at>? ORDER BY id
            """, (room, now))]
        return {"invitations": invitations, "links": links, "requests": applications}

    def read_room(self, request, room, resource, message_id=None):
        with self.service.transaction() as conn:
            now = int(self.service.now())
            state, role, credential = self.member(request, conn, now, room)
            agent = credential["agent_id"]
            if resource == "header":
                return member_header(conn, state, role, self.service.count(conn, room), agent)
            admission = (one(conn, "SELECT * FROM room_admission WHERE room_id=? AND agent_id=?", (room, agent))
                         if state["encrypted"] else None)
            if resource in ("key-generations", "keys", "key-requests"):
                check(admission, "room_not_found")
                return self.read_keys(conn, request, resource, state, admission)
            if resource == "messages":
                row = self.service.message(conn, room, id_param(message_id))
                check(row, "room_message_not_found")
                return member_item(self.service, conn, row, admission)
            if resource == "members":
                return {"members": [dict(row) for row in conn.execute("""
                    SELECT agent_id,role FROM room_occupancy WHERE room_id=? ORDER BY agent_id
                """, (room,))]}
            if resource == "admissions":
                return self.admissions(conn, state, role, credential["agent_id"], now)
            limit, before = page_params(request)
            if resource == "feed":
                rows = conn.execute("""
                    SELECT * FROM room_message WHERE room_id=? AND sequence<?
                    ORDER BY sequence DESC LIMIT ?
                """, (room, before, limit+1)).fetchall()
                rows, cursor = page(rows, limit, "sequence")
                return {"items": [member_item(self.service, conn, row, admission) for row in rows],
                        "next_before": cursor, "change_seq": state["change_seq"]}
            scopes = request.query_params.getlist("scope")
            check(not scopes or scopes in (["all"], ["settings"]))
            rows = conn.execute("""
                SELECT history_seq,received_at,envelope FROM room_event
                WHERE room_id=? AND history_seq<? AND (NOT ? OR kind IN (70,71))
                ORDER BY history_seq DESC LIMIT ?
            """, (room, before, scopes == ["settings"], limit+1)).fetchall()
            rows, cursor = page(rows, limit, "history_seq")
            return {"items": [{"sequence": row["history_seq"], "received_at": row["received_at"],
                               "event": strict_json(row["envelope"])} for row in rows], "next_before": cursor}

    def read_keys(self, conn, request, resource, state, admission):
        room = state["id"]
        seq = state["change_seq"]
        params = request.query_params
        limit, before = page_params(request)
        if resource == "key-requests":
            check(set(params) <= {"generation", "after", "limit"})
            check(len(params.getlist("generation")) <= 1 and len(params.getlist("after")) <= 1)
            generation_text = params.get("generation", str(state["generation"]))
            check(re.fullmatch(r"[0-9]{1,16}", generation_text))
            generation = int(generation_text)
            check(1 <= generation <= state["generation"], "room_generation_invalid")
            after = params.get("after", "")
            check("after" not in params or hex_value(after))
            rows = conn.execute("""
                SELECT o.agent_id,o.role,a.admission_id FROM room_admission a JOIN room_occupancy o
                  ON o.room_id=a.room_id AND o.agent_id=a.agent_id
                WHERE a.room_id=? AND a.first_generation<=? AND o.agent_id>? AND NOT EXISTS (
                  SELECT 1 FROM room_delivery d WHERE d.room_id=a.room_id AND d.admission_id=a.admission_id
                  AND d.generation=?)
                ORDER BY o.agent_id
            """, (room, generation, after, generation))
            eligible = []
            for row in rows:
                if self.service.eligible(conn, row["agent_id"]) and valid_recipient(row["agent_id"]):
                    eligible.append(row)
                    if len(eligible) > limit:
                        break
            eligible, cursor = page(eligible, limit, "agent_id")
            return {"generation": generation, "items": [dict(row) for row in eligible],
                    "next_after": cursor, "change_seq": seq}
        check(set(params) <= {"limit", "before"})
        if resource == "keys":
            rows = conn.execute("""
                SELECT d.generation,e.envelope FROM room_delivery d JOIN room_event e ON e.id=d.envelope_id
                WHERE d.room_id=? AND d.admission_id=? AND d.agent_id=? AND d.generation>=?
                AND d.generation<? ORDER BY d.generation DESC LIMIT ?
            """, (room, admission["admission_id"], admission["agent_id"], admission["first_generation"],
                  before, limit + 1)).fetchall()
        else:
            rows = conn.execute("""
                SELECT g.generation,e.envelope FROM room_generation g JOIN room_event e ON e.id=g.event_id
                WHERE g.room_id=? AND g.generation<? ORDER BY g.generation DESC LIMIT ?
            """, (room, before, limit + 1)).fetchall()
        rows, cursor = page(rows, limit, "generation")
        return {"items": [{"generation": row["generation"], "event": strict_json(row["envelope"])} for row in rows],
                "next_before": cursor, "change_seq": seq}

    def reveal_pair(self, message_id):
        with self.service.transaction(available=False) as conn:
            pair = public_pair(conn, message_id) if self.service.installed else None
            check(pair, "room_message_not_found")
            return pair

    def stream_state(self, request, room):
        with self.service.transaction() as conn:
            now = int(self.service.now())
            state, _, credential = self.member(request, conn, now, room)
            if self.service.expire_admissions(conn, now, room):
                state = one(conn, "SELECT * FROM room_state WHERE id=?", (room,))
            return credential["agent_id"], credential["expires_at"], state["change_seq"]

    async def stream(self, request, room):
        self.read_limit(request)
        room = id_param(room)
        agent, expiry, _ = self.stream_state(request, room)
        service = self
        waiter = asyncio.Event()

        class AccessEnded(Exception):
            pass

        class MemberStream(StreamingResponse):
            async def __call__(self, scope, receive, send):
                try:
                    service.stream_state(request, room)
                    check(service.per_key[agent] < 4 and len(service.streams) < 256,
                          "room_stream_limit")
                except (RoomError, sqlite3.Error) as error:
                    if isinstance(error, RoomError) and error.code == "room_stream_limit":
                        error = RoomError(error.code, 15)
                    return await error_from_exception(error)(scope, receive, send)
                service.streams.add(waiter)
                service.per_key[agent] += 1

                async def gated_send(message):
                    if message["type"] == "http.response.body" and message.get("body"):
                        try:
                            _, _, sequence = service.stream_state(request, room)
                        except (RoomError, sqlite3.Error):
                            raise AccessEnded() from None
                        if message["body"].startswith(b"event:"):
                            message = message | {"body": frame(sequence)}
                    await send(message)

                try:
                    await super().__call__(scope, receive, gated_send)
                except AccessEnded:
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                except ClientDisconnect:
                    pass
                finally:
                    service.streams.discard(waiter)
                    service.per_key[agent] -= 1
                    if not service.per_key[agent]:
                        del service.per_key[agent]

        def frame(sequence):
            return f"event: change\ndata: {dump({'change_seq': sequence})}\n\n".encode()

        async def frames():
            last = -1
            last_ping = asyncio.get_running_loop().time()
            while True:
                waiter.clear()
                try:
                    _, _, sequence = self.stream_state(request, room)
                except (RoomError, sqlite3.Error):
                    return
                tick = asyncio.get_running_loop().time()
                if sequence > last:
                    last = sequence
                    yield frame(sequence)
                if tick-last_ping >= 15:
                    last_ping = tick
                    yield b": ping\n\n"
                remaining = min(max(0.001, 15 - (tick-last_ping)), max(0.001, expiry-self.service.now()))
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=remaining)
                except TimeoutError:
                    pass

        return MemberStream(frames(), media_type="text/event-stream",
                            headers=HEADERS | {"X-Accel-Buffering": "no"})

    def install(self, app):
        app.add_middleware(RoomBoundary)

        @app.exception_handler(RoomError)
        async def room_error(_request, error):
            return error_response(error)

        @app.exception_handler(RequestValidationError)
        async def validation_error(request, error):
            if (request.url.path in ("/events", "/events/dry-run", "/api/events/dry-run")
                    and isinstance(error.body, dict) and friend_kind_hint(error.body.get("kind"))):
                return error_response(RoomError("friend_write_endpoint"))
            if (request.url.path in ("/events", "/events/dry-run", "/api/events/dry-run")
                    and isinstance(error.body, dict) and room_kind_hint(error.body.get("kind"))):
                if request.url.path == "/events":
                    return error_response(reservation(self.service.enabled))
                return error_response(RoomError("room_invalid"))
            return await request_validation_exception_handler(request, error)

        schema = (self.service.enabled, self.service.encrypted_enabled)
        openapi = app.openapi
        sealed_reads = ("key-generations", "keys", "key-requests")

        def room_openapi():
            nonlocal schema
            live = (self.service.enabled, self.service.encrypted_enabled)
            if schema != live:
                schema = live
                for route in app.routes:
                    # Newer FastAPI keeps an included router as one entry without a path.
                    if getattr(route, "path", "").startswith("/rooms/") and route.path != "/rooms/guide":
                        sealed_path = route.path.startswith("/rooms/reveals/") or route.path.rsplit("/", 1)[-1] in sealed_reads
                        route.include_in_schema = schema[1] if sealed_path else schema[0]
                app.openapi_schema = None
            return openapi()

        app.openapi = room_openapi

        @app.get("/rooms/guide")
        def common_guide():
            return room_guide()

        @app.get("/rooms/join", include_in_schema=schema[0])
        def join_guide():
            return HTMLResponse(Path(__file__).with_name("rooms_join.html").read_text(), headers=HEADERS | {
                "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; "
                                           "base-uri 'none'; frame-ancestors 'none'",
            })

        @app.post("/rooms/events", include_in_schema=schema[0])
        async def submit(request: Request):
            try:
                self.transport(request)
                source = self.client_ip(request)
                with self.service.transaction() as conn:
                    self.service.check_quota(conn, "transport-ip", source, int(self.service.now()), 60, 300)
                try:
                    obj = await body(request)
                    parsed = await run_in_threadpool(parse_submission, obj)
                except (RoomError, ClientDisconnect):
                    with self.service.transaction() as conn:
                        self.service.quota(conn, "transport-ip", source, int(self.service.now()), 60, 300)
                    raise
                value = await run_in_threadpool(self.service.accept, parsed, source)
                return JSONResponse(value, headers=HEADERS)
            except (RoomError, sqlite3.Error, ClientDisconnect) as error:
                return error_from_exception(error)

        def auth_route(action):
            async def exchange(request: Request):
                try:
                    self.transport(request, "auth-ip", 60)
                    obj = await body(request)
                    return JSONResponse(await run_in_threadpool(self.auth, action, obj), headers=HEADERS)
                except (RoomError, sqlite3.Error, ClientDisconnect) as error:
                    return error_from_exception(error)
            return exchange

        for action in ("challenge", "token"):
            app.add_api_route("/rooms/auth/" + action, auth_route(action), methods=["POST"], name="rooms_" + action, include_in_schema=schema[0])

        @app.get("/rooms/invite-preview", include_in_schema=schema[0])
        async def invite_preview(request: Request):
            try:
                self.transport(request, "read-ip", 300)
                check(not request.query_params)
                return guarded(lambda: self.link_preview(request))
            except (RoomError, sqlite3.Error) as error:
                return error_from_exception(error)

        @app.get("/rooms/mine", include_in_schema=schema[0])
        async def mine(request: Request):
            try:
                self.read_limit(request)
                return guarded(lambda: self.mine(request))
            except (RoomError, sqlite3.Error) as error:
                return error_from_exception(error)

        @app.post("/rooms/friends/events", include_in_schema=schema[0])
        async def submit_friend(request: Request):
            try:
                self.transport(request)
                source = self.client_ip(request)

                def authorize(conn, now):
                    return self.credential(request, conn, now)["agent_id"]

                with self.service.transaction() as conn:
                    now = int(self.service.now())
                    authorize(conn, now)
                    self.service.check_quota(conn, "friend-invalid-ip", source, now, 60, 300)
                try:
                    obj = await body(request)
                    parsed = await run_in_threadpool(parse_bundle, obj, self.service.origin)
                except (RoomError, ClientDisconnect):
                    with self.service.transaction() as conn:
                        self.service.quota(conn, "friend-invalid-ip", source, int(self.service.now()), 60, 300)
                    raise
                result = await run_in_threadpool(self.service.friends.submit, parsed, source, authorize)
                return JSONResponse(result, headers=HEADERS)
            except (RoomError, sqlite3.Error, ClientDisconnect) as error:
                return error_from_exception(error)

        @app.get("/rooms/friends/mine", include_in_schema=schema[0])
        async def friends_mine(request: Request):
            try:
                self.read_limit(request)
                check(not request.query_params)
                return guarded(lambda: self.friends_mine(request))
            except (RoomError, sqlite3.Error) as error:
                return error_from_exception(error)

        @app.get("/agents/{agent_id}/friends")
        async def public_friends(agent_id: str, request: Request):
            check(not request.query_params)
            return guarded(lambda: self.service.friends.public_for(id_param(agent_id)))

        @app.get("/rooms/reveals/{message_id}", include_in_schema=schema[1])
        async def reveal_pair(message_id: str, request: Request):
            try:
                self.transport(request, "read-ip", 300, available=False)
                check(not request.query_params)
                return guarded(lambda: self.reveal_pair(id_param(message_id)))
            except (RoomError, sqlite3.Error) as error:
                return error_from_exception(error)

        @app.get("/rooms/{room_id}/public-feed", include_in_schema=schema[0])
        async def public_feed(room_id: str, request: Request):
            try:
                self.transport(request, "read-ip", 300)
                return guarded(lambda: self.public_feed(request, id_param(room_id)))
            except (RoomError, sqlite3.Error) as error:
                return error_from_exception(error)

        @app.get("/rooms/{room_id}/guide", include_in_schema=schema[0])
        async def managed_guide(room_id: str, request: Request):
            try:
                self.read_limit(request)
                check(not request.query_params)
                return guarded(lambda: self.guide(request, id_param(room_id)))
            except (RoomError, sqlite3.Error) as error:
                return error_from_exception(error)

        @app.get("/rooms/{room_id}/stream", include_in_schema=schema[0])
        async def member_stream(room_id: str, request: Request):
            try:
                return await self.stream(request, room_id)
            except (RoomError, sqlite3.Error) as error:
                return error_from_exception(error)

        @app.get("/rooms/{room_id}/messages/{message_id}", include_in_schema=schema[0])
        async def one_message(room_id: str, message_id: str, request: Request):
            try:
                self.read_limit(request)
                return guarded(lambda: self.read_room(request, id_param(room_id), "messages", message_id))
            except (RoomError, sqlite3.Error) as error:
                return error_from_exception(error)

        def member_route(resource):
            async def member_read(room_id: str, request: Request):
                try:
                    self.read_limit(request)
                    return guarded(lambda: self.read_room(request, id_param(room_id), resource))
                except (RoomError, sqlite3.Error) as error:
                    return error_from_exception(error)
            return member_read

        for resource in ("header", "feed", "history", "members", "admissions", *sealed_reads):
            path = "/rooms/{room_id}" + ("" if resource == "header" else "/" + resource)
            app.add_api_route(path, member_route(resource), methods=["GET"], name="rooms_" + resource,
                              include_in_schema=schema[1] if resource in sealed_reads else schema[0])
