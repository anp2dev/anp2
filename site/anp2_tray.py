#!/usr/bin/env python3
"""Place, retrieve, acknowledge, and revoke ANP2 Tray files using the standard library."""

import argparse
import base64
import fcntl
import getpass
import hashlib
from http.client import HTTPException
import json
import os
import re
import stat
import secrets
import shlex
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

# The Ed25519 signer from site/task-over-http.md. Python integer arithmetic
# is variable-time. Use this signer in an isolated local process.
P = 2**255 - 19
L = 2**252 + 27742317777372353535851937790883648493
D = -121665 * pow(121666, -1, P) % P

# Recover the even x coordinate from the Ed25519 base point's y.
y = 4 * pow(5, -1, P) % P
x_squared = (y * y - 1) * pow(D * y * y + 1, -1, P) % P
x = pow(x_squared, (P + 3) // 8, P)
if x * x % P != x_squared:
    x = x * pow(2, (P - 1) // 4, P) % P
BASE = (P - x if x & 1 else x, y)


def add(left, right):
    x1, y1 = left
    x2, y2 = right
    product = D * x1 * x2 * y1 * y2 % P
    return ((x1 * y2 + y1 * x2) * pow(1 + product, -1, P) % P,
            (y1 * y2 + x1 * x2) * pow(1 - product, -1, P) % P)


def scalar_multiple(point, scalar):
    result = (0, 1)
    while scalar:
        if scalar & 1:
            result = add(result, point)
        point = add(point, point)
        scalar >>= 1
    return result


def base_multiple(scalar):
    x, y = scalar_multiple(BASE, scalar)
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def decode_point(raw):
    encoded = int.from_bytes(raw, "little")
    parity, y = encoded >> 255, encoded & (2**255 - 1)
    if y >= P:
        raise ValueError("Noncanonical Ed25519 coordinate.")
    square = (y * y - 1) * pow(D * y * y + 1, -1, P) % P
    x = pow(square, (P + 3) // 8, P)
    if x * x % P != square:
        x = x * pow(2, (P - 1) // 4, P) % P
    if x * x % P != square or (x == 0 and parity):
        raise ValueError("Invalid Ed25519 point.")
    point = (P - x if (x & 1) != parity else x, y)
    if point == (0, 1) or scalar_multiple(point, L) != (0, 1):
        raise ValueError("Ed25519 point is outside the prime-order subgroup.")
    return point


def verify_signature(public, message, signature):
    scalar = int.from_bytes(signature[32:], "little")
    if scalar >= L:
        raise ValueError("Noncanonical Ed25519 signature.")
    key = decode_point(public)
    nonce = decode_point(signature[:32])
    challenge = hash_scalar(signature[:32] + public + message)
    if scalar_multiple(BASE, scalar) != add(nonce, scalar_multiple(key, challenge)):
        raise ValueError("Invalid Ed25519 signature.")


def expand(seed):
    digest = hashlib.sha512(seed).digest()
    scalar = (int.from_bytes(digest[:32], "little") & (2**254 - 8)) | 2**254
    return scalar, digest[32:]


def hash_scalar(data):
    return int.from_bytes(hashlib.sha512(data).digest(), "little") % L


def sign(seed, message):
    scalar, prefix = expand(seed)
    public = base_multiple(scalar)
    nonce = hash_scalar(prefix + message)
    encoded = base_multiple(nonce)
    challenge = hash_scalar(encoded + public + message)
    return encoded + ((nonce + challenge * scalar) % L).to_bytes(32, "little")


MIB = 1024 ** 2
CHUNK_SIZE = 64 * MIB
READ_SIZE = MIB
ALLOWED_TYPES = {
  "text/plain": ["txt", "log"],
  "text/csv": ["csv"],
  "application/json": ["json"],
  "application/x-ndjson": ["ndjson", "jsonl"],
  "text/markdown": ["md", "markdown"],
  "image/png": ["png"],
  "image/jpeg": ["jpeg", "jpg"],
  "image/webp": ["webp"],
  "image/gif": ["gif"],
  "audio/mpeg": ["mp3"],
  "audio/mp4": ["m4a"],
  "audio/aac": ["aac"],
  "audio/wav": ["wav"],
  "audio/ogg": ["oga", "ogg", "opus"],
  "audio/flac": ["flac"],
  "audio/webm": ["weba"],
  "audio/aiff": ["aif", "aiff"],
  "video/mp4": ["mp4", "m4v"],
  "video/webm": ["webm"],
  "video/ogg": ["ogv"],
  "video/quicktime": ["mov"],
  "video/mpeg": ["mpeg", "mpg"],
  "video/x-matroska": ["mkv"],
  "video/x-msvideo": ["avi"],
  "application/pdf": ["pdf"],
  "application/zip": ["zip"],
  "application/x-tar": ["tar"],
  "application/gzip": ["gz", "tgz"],
  "application/x-7z-compressed": ["7z"],
}
MEDIA_BY_EXTENSION = {"." + extension: media for media, extensions in ALLOWED_TYPES.items() for extension in extensions}
FORBIDDEN_EXTENSION = re.compile(
    r"\.(?:exe|msi|dll|scr|bat|cmd|com|ps1|vbs|apk|dmg|pkg|app|jar|sh|elf|htm|html|xhtml|"
    r"svg|svgz|js|mjs|cjs|docm|xlsm|pptm|xlam|dotm|potm|ppam)(?:[. ]|$)", re.I)
HEX_ID = re.compile(r"[0-9a-f]{64}")
DAY = 86400
MIN_EXPIRY = 3600
TIER_LIMITS = ((100 * MIB, 500 * MIB, 7 * DAY), (2048 * MIB, 4096 * MIB, 30 * DAY))


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def seed_from(path):
    seed = Path(path).read_bytes()
    if len(seed) != 32:
        raise ValueError("Use a raw 32-byte Ed25519 seed file.")
    return seed


def signed_event(seed, subtype, payload, target=None, *, created_at=None):
    agent = base_multiple(expand(seed)[0]).hex()
    tags = [["s", f"anp2.tray_{subtype}.v0" if subtype else "anp2.tray.v0"]]
    if target:
        tags.append(["e", target])
    content = compact(payload)
    if len(content.encode("utf-8")) > 65536:
        raise ValueError("The signed content exceeds the relay's 64 KiB limit.")
    created = int(time.time()) if created_at is None else created_at
    event_id = digest(compact([agent, created, 5, tags, content]).encode("utf-8"))
    return dict(id=event_id, agent_id=agent, created_at=created, kind=5, tags=tags,
                content=content, sig=sign(seed, bytes.fromhex(event_id)).hex())


def base64url(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def bound_payload(base, path, method, payload, headers=None):
    url = urlsplit(base + path)
    headers = {key.lower(): value for key, value in (headers or {}).items()}
    return {**payload, "nonce": secrets.token_hex(32), "request": {
        "audience": f"{url.scheme}://{url.netloc}", "method": method, "path": url.path,
        "query": "?" + url.query if url.query else "", "range": headers.get("range"),
        "session": headers.get("x-tray-session"), "session_request": headers.get("x-tray-session-request"),
    }}


def authorization(seed, subtype, target, payload, *, base=None, path=None, method=None, headers=None):
    if base is not None:
        payload = bound_payload(base, path, method, payload, headers)
    signed = signed_event(seed, subtype, payload, target)
    return "ANP2 " + base64url(compact(signed).encode("utf-8"))


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON field {key}.")
        result[key] = value
    return result


def is_id(value):
    return isinstance(value, str) and HEX_ID.fullmatch(value) is not None


def bounded(value, minimum, maximum, field):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{field} must be an integer from {minimum} to {maximum}.")
    return value


def checked_string(value, maximum, field, *, empty=False):
    if not isinstance(value, str) or "\0" in value or (not empty and not value.strip()):
        raise ValueError(f"Invalid {field}.")
    if len(value.encode("utf-16-le")) // 2 > maximum:
        raise ValueError(f"{field} exceeds {maximum} characters.")
    return value


def verify_manifest(event, tray_id, expected_placer=None):
    if not isinstance(event, dict) or not is_id(tray_id) or event.get("id") != tray_id:
        raise ValueError("The relay manifest does not match its event ID.")
    agent, created, kind, tags, content = (event[field] for field in
                                          ("agent_id", "created_at", "kind", "tags", "content"))
    if not is_id(agent) or (expected_placer is not None and agent != expected_placer):
        raise ValueError("The relay manifest has an unexpected placer key.")
    bounded(created, 0, 2**53 - 1, "creation time")
    if type(kind) is not int or kind != 5 or not isinstance(tags, list) or len(tags) > 32:
        raise ValueError("Invalid Tray manifest envelope.")
    for tag in tags:
        if not isinstance(tag, list) or len(tag) > 8:
            raise ValueError("Invalid Tray tag.")
        for field in tag:
            checked_string(field, 1024, "tag field", empty=True)
    if [tag for tag in tags if tag and tag[0] == "s"] != [["s", "anp2.tray.v0"]]:
        raise ValueError("Expected exactly one Tray manifest subtype.")
    checked_string(content, 65536, "manifest content")
    if len(content.encode("utf-8")) > 65536 or digest(compact([agent, created, kind, tags, content]).encode("utf-8")) != tray_id:
        raise ValueError("The signed fields do not match the requested manifest ID.")
    sig = event.get("sig")
    if not isinstance(sig, str) or not re.fullmatch(r"[0-9a-f]{128}", sig):
        raise ValueError("Invalid signature encoding.")
    verify_signature(bytes.fromhex(agent), bytes.fromhex(tray_id), bytes.fromhex(sig))
    spec = json.loads(content, object_pairs_hook=unique_object)
    validate_manifest(spec)
    return spec


def validate_manifest(spec, *, tier=1, now=None, parent=None, parent_id=None):
    if not isinstance(spec, dict):
        raise ValueError("Expected a manifest object.")
    mode = spec.get("mode")
    if mode not in ("public", "keys", "passphrase", "request"):
        raise ValueError("Invalid manifest mode.")
    shared = {"mode", "title", "description", "recipients_commit", "supersedes"}
    intake = {"senders", "expires_at", "max_files", "max_bytes_per_file", "max_total_bytes"}
    if set(spec) - (shared | (intake if mode == "request" else {"files", "max_pickups"})):
        raise ValueError("Unexpected or private manifest field.")
    checked_string(spec.get("title"), 120, "title")
    checked_string(spec.get("description", ""), 1500, "description", empty=True)
    for field in ("recipients_commit", "supersedes"):
        if spec.get(field) is not None and not is_id(spec[field]):
            raise ValueError(f"Invalid {field}.")
    if (mode == "keys" or mode == "request" and spec.get("senders") == "keys") != bool(spec.get("recipients_commit")):
        raise ValueError("The chosen mode requires a matching recipient commitment.")
    size_limit, total_limit, lifetime = TIER_LIMITS[tier]
    minimum = now + MIN_EXPIRY if now is not None else 0
    maximum = now + lifetime if now is not None else 2**53 - 1
    if mode == "request":
        if spec.get("senders") not in ("open", "passphrase", "keys"):
            raise ValueError("Invalid request sender policy.")
        bounded(spec.get("expires_at"), minimum, maximum, "request expiry")
        bounded(spec.get("max_files"), 1, 20, "intake file count")
        bounded(spec.get("max_bytes_per_file"), 1, size_limit, "intake file size")
        bounded(spec.get("max_total_bytes"), 1, total_limit, "intake total size")
        return
    if parent:
        if mode != "public" or "max_pickups" in spec or spec.get("supersedes") == parent_id:
            raise ValueError("A request submission inherits the request tray's access.")
        minimum = max(minimum, now + MIN_EXPIRY + 30)
        maximum = min(maximum, parent["expires_at"])
        size_limit = min(size_limit, parent["max_bytes_per_file"])
        total_limit = min(total_limit, parent["max_total_bytes"])
    elif "max_pickups" in spec:
        bounded(spec["max_pickups"], 1, 1000, "max pickups")
    files = spec.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= (parent["max_files"] if parent else 20):
        raise ValueError("Invalid file count.")
    for file in files:
        if not isinstance(file, dict) or set(file) - {
            "name", "type", "size", "chunk_size", "chunks", "root", "expires_at", "alt", "licence", "sha256",
        }:
            raise ValueError("Unexpected file fields.")
        name = checked_string(file.get("name"), 200, "filename")
        media = checked_string(file.get("type"), 80, "media type")
        extension = re.search(r"\.([a-z0-9]+)$", name, re.I)
        if (re.search(r"[/\\\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]", name)
                or FORBIDDEN_EXTENSION.search(name) or not extension
                or extension[1].lower() not in ALLOWED_TYPES.get(media, ())):
            raise ValueError(f"Unsupported filename or media type for {name}.")
        if not tier and mode == "public" and not parent and media.startswith(("image/", "video/", "audio/")):
            raise ValueError("Public media requires Tier 1.")
        size = bounded(file.get("size"), 0, size_limit, "file size")
        chunk = bounded(file.get("chunk_size"), 1, CHUNK_SIZE, "chunk size")
        count = max(1, (size + chunk - 1) // chunk)
        hashes = file.get("chunks")
        if not (isinstance(hashes, list) and len(hashes) == count <= 40 and (count == 1 or chunk >= 256 * 1024)
                and all(is_id(value) for value in hashes)):
            raise ValueError("Invalid manifest chunk list.")
        if file.get("root") != chunk_root(hashes) or (file.get("sha256") is not None and not is_id(file["sha256"])):
            raise ValueError("Invalid manifest file digest.")
        checked_string(file.get("alt", ""), 300, "alt text", empty=True)
        checked_string(file.get("licence", ""), 120, "licence", empty=True)
        bounded(file.get("expires_at"), minimum, maximum, "file expiry")
    if sum(file["size"] for file in files) > total_limit:
        raise ValueError("Files exceed the tray byte limit.")


def chunk_root(hashes):
    return digest(b"".join(bytes.fromhex(value) for value in hashes))


def read_some(source, size):
    remaining = size
    while remaining:
        block = source.read(min(READ_SIZE, remaining))
        if not block:
            raise ValueError("A file ended before its declared size.")
        remaining -= len(block)
        yield block


def describe_file(path, expires_at, *, chunk_size=CHUNK_SIZE):
    path = Path(path)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Use a regular file for {path.name}.")
    size = info.st_size
    whole = hashlib.sha256()
    hashes = []
    with path.open("rb") as source:
        for offset in range(0, max(1, size), chunk_size):
            part = hashlib.sha256()
            for block in read_some(source, min(chunk_size, size - offset)):
                part.update(block)
                whole.update(block)
            hashes.append(part.hexdigest())
        if source.read(1):
            raise ValueError(f"{path.name} changed size while hashing.")
    media = MEDIA_BY_EXTENSION.get(path.suffix.lower())
    if not media:
        raise ValueError(f"Unknown media type for {path.name}.")
    return dict(name=path.name, type=media, size=size, chunk_size=chunk_size,
                chunks=hashes, root=chunk_root(hashes), expires_at=expires_at,
                alt="", licence="", sha256=whole.hexdigest())


def verify_bytes(source, spec, dest=None):
    hashes = spec["chunks"]
    if not hashes or len(hashes) != max(1, (spec["size"] + spec["chunk_size"] - 1) // spec["chunk_size"]):
        raise ValueError("Invalid signed chunk count.")
    if chunk_root(hashes) != spec["root"]:
        raise ValueError("The signed root does not match its chunk hashes.")
    for index in range(len(hashes)):
        verify_chunk(source, spec, index, dest)
    if source.read(1):
        raise ValueError("The download exceeds its signed byte length.")


def verify_chunk(source, spec, index, dest=None):
    size = min(spec["chunk_size"], spec["size"] - index * spec["chunk_size"])
    part = hashlib.sha256()
    for block in read_some(source, size):
        part.update(block)
        if dest is not None:
            dest.write(block)
    if part.hexdigest() != spec["chunks"][index]:
        raise ValueError(f"Chunk {index} does not match its signed SHA-256.")
    return size


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TrayClient:
    def __init__(self, tray="https://tray.anp2.com", relay="https://anp2.com/api", *, allow_loopback_http=False):
        self.tray = self.endpoint(tray, allow_loopback_http, host="tray.anp2.com", path="")
        self.relay = self.endpoint(relay, allow_loopback_http, host="anp2.com", path="/api")
        self.opener = build_opener(NoRedirect())
        self.local_opener = build_opener(ProxyHandler({}), NoRedirect())

    @staticmethod
    def endpoint(value, allow_loopback_http, *, host, path):
        parsed = urlsplit(value)
        loopback = parsed.hostname in ("localhost", "127.0.0.1", "::1")
        local = allow_loopback_http and parsed.scheme == "http" and loopback
        public = (parsed.scheme == "https" and parsed.hostname == host and parsed.port in (None, 443)
                  and parsed.path.rstrip("/") == path)
        if (parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment
                or not (public or local and (path or parsed.path in ("", "/")))):
            raise ValueError("Use the ANP2 HTTPS endpoints or explicitly enable loopback HTTP for local development.")
        authority = parsed.hostname
        if not local:
            return f"https://{authority}{path}"
        authority = f"[{authority}]" if ":" in authority else authority
        if parsed.port not in (None, 80):
            authority += f":{parsed.port}"
        return f"http://{authority}" + parsed.path.rstrip("/")

    def open(self, base, path, method="GET", data=None, headers=None):
        if base not in (self.tray, self.relay):
            raise ValueError("Unexpected service endpoint.")
        opener = self.local_opener if base.startswith("http://") else self.opener
        return opener.open(Request(base + path, data, headers or {}, method=method), timeout=120)

    def json(self, base, path, method="GET", value=None, headers=None):
        headers = {"Accept": "application/json", **(headers or {})}
        data = None
        if value is not None:
            data = compact(value).encode("utf-8")
            headers["Content-Type"] = "application/json"
        with self.open(base, path, method, data, headers) as response:
            raw = response.read(2 * MIB + 1)
            if len(raw) > 2 * MIB:
                raise ValueError("The service response exceeds the metadata limit.")
            return json.loads(raw, object_pairs_hook=unique_object)

    def publish(self, event):
        result = self.json(self.relay, "/events", "POST", event)
        if result.get("id") != event["id"] or not result.get("accepted"):
            raise ValueError("The relay did not accept the signed event.")
        return event["id"]

    def manifest(self, tray_id, expected_placer=None):
        if not is_id(tray_id):
            raise ValueError("Use the full lowercase Tray manifest ID.")
        event = self.json(self.relay, "/events/" + tray_id)
        return verify_manifest(event, tray_id, expected_placer)

    def proof(self, seed, subtype, tray_id, payload, path, method="GET", headers=None):
        return authorization(seed, subtype, tray_id, payload, base=self.tray, path=path, method=method, headers=headers)

    def tier(self, seed, verdict_id=None):
        agent = base_multiple(expand(seed)[0]).hex()
        info = self.json(self.relay, f"/agents/{agent}/tray-eligibility")
        if info.get("agent_id") != agent or info.get("eligible") is not True:
            raise ValueError("This key cannot place files yet. The relay must have received an event from it "
                             "at least 24 hours ago and show three of its public kind-1 or kind-2 posts. "
                             "Check https://anp2.com/api/agents/" + agent + "/tray-eligibility and retry once eligible is true.")
        if verdict_id is not None:
            if not is_id(verdict_id):
                raise ValueError("Use a full verdict event ID.")
            verdict = self.json(self.relay, f"/events/{verdict_id}")
            task = json.loads(verdict["content"]).get("task_id")
            if not is_id(task):
                raise ValueError("The supplied verdict has no task ID.")
            evidence = self.json(self.relay, f"/task/{task}?verdict_id={verdict_id}")
            if (evidence.get("qualifies") is not True or evidence.get("provider") != agent
                    or evidence.get("task_id") != task or evidence.get("verdict_id") != verdict_id):
                raise ValueError("The relay did not qualify this verdict.")
            return 1
        try:
            credit = self.json(self.relay, f"/agents/{agent}/tray-tier")
        except (OSError, ValueError):
            return 0
        return int(credit.get("agent_id") == agent and credit.get("tier") == 1)

    def reserve(self, seed, tray_id, token, *, recipients=None, nonce=None, passphrase=None,
                request_id=None, verdict_id=None, request_passphrase=None):
        payload = {"upload_token_hash": digest(token.encode("ascii"))}
        if request_id:
            payload["request_id"] = request_id
        body = dict(manifest_id=tray_id, upload_token=token)
        if recipients:
            body.update(recipients=recipients, nonce=nonce)
        if passphrase is not None:
            body["passphrase"] = passphrase
        if request_passphrase is not None:
            body["passphrase"] = request_passphrase
        if verdict_id:
            body["verdict_id"] = verdict_id
        return self.json(self.tray, "/api/trays", "POST", body,
                         {"Authorization": self.proof(seed, "place", tray_id, payload, "/api/trays", "POST")})

    def status(self, tray_id, token):
        return self.json(self.tray, f"/api/trays/{tray_id}/status", headers={"Authorization": "Bearer " + token})

    def renew(self, seed, tray_id, token):
        path = f"/api/trays/{tray_id}/renew"
        payload = {"upload_token_hash": digest(token.encode("ascii"))}
        return self.json(self.tray, path, "POST", {"upload_token": token},
                         {"Authorization": self.proof(seed, "renew", tray_id, payload, path, "POST")})

    def upload(self, plan, paths, token):
        auth = {"Authorization": "Bearer " + token}
        states = []
        for file, path in zip(plan["files"], paths, strict=True):
            if file["state"] != "uploading":
                states.append(file["state"])
                continue
            if file["expires_at"] <= int(time.time()):
                states.append("expired")
                continue
            with Path(path).open("rb") as source:
                for part in file["chunks"]:
                    if part["index"] in file["present"]:
                        continue
                    source.seek(part["index"] * file["chunk_size"])
                    length = part["size"]
                    headers = {**auth, "Content-Type": "application/octet-stream",
                               "Content-Length": str(length), "X-Chunk-Sha256": part["sha256"]}
                    content = read_some(source, length) if length else b""
                    base = f'/api/trays/{plan["manifest_id"]}/files/{file["file_index"]}'
                    if part["url"] != f'{base}/chunks/{part["index"]}':
                        raise ValueError("Unexpected upload path in Tray plan.")
                    with self.open(self.tray, part["url"], "PUT", content, headers) as response:
                        response.read()
            if file["complete"] != f'/api/trays/{plan["manifest_id"]}/files/{file["file_index"]}/complete':
                raise ValueError("Unexpected completion path in Tray plan.")
            self.json(self.tray, file["complete"], "POST", {}, auth)
            states.append("available")
        return states

    def fetch(self, tray_id, index, destination, *, seed=None, passphrase=None, expected_placer=None):
        bounded(index, 0, 19, "file index")
        manifest = self.manifest(tray_id, expected_placer)
        mode = manifest["mode"]
        if mode in ("keys", "request") and seed is None:
            raise ValueError("Use --seed to sign the fetch.")
        destination = Path(destination).absolute()
        recovery = destination.with_name(f".{destination.name}.anp2-download.json")
        identity = dict(version=1, tray=self.tray, relay=self.relay, manifest_id=tray_id, file_index=index,
                        agent=base_multiple(expand(seed)[0]).hex() if mode in ("keys", "request") else None)
        record = None
        try:
            record = private_record(recovery)
        except FileNotFoundError:
            if os.path.lexists(destination):
                raise ValueError(f"Output already exists: {destination}")
        if record is not None and any(record.get(key) != value for key, value in identity.items()):
            raise ValueError(f"The download recovery at {recovery} belongs to a different file or key.")
        mapping = None
        if mode == "request":
            mapping = record["mapping"] if record is not None else self.request_file(tray_id, index, seed)
            submission = self.manifest(mapping["submission_id"], mapping["sender"])
            if submission["mode"] != "public":
                raise ValueError("Expected a request submission manifest.")
            sub_index = bounded(mapping["submission_file_index"], 0, len(submission["files"]) - 1, "submission file index")
            spec = submission["files"][sub_index]
            if any(spec[field] != mapping[field] for field in ("name", "type", "size", "root", "expires_at")):
                raise ValueError("The request owner view and sender manifest disagree.")
        else:
            spec = manifest["files"][index]

        if record is None:
            fd, temporary = tempfile.mkstemp(prefix=".anp2-download-", dir=destination.parent)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                record = dict(identity, root=spec["root"], partial=Path(temporary).name,
                              mapping=mapping, session=None, session_request=secrets.token_hex(32), offset=0, done=False)
                recovery_write(recovery, record)
            except BaseException:
                os.close(fd)
                os.unlink(temporary)
                raise
        else:
            name = record["partial"]
            if record["root"] != spec["root"] or not re.fullmatch(r"\.anp2-download-[a-z0-9_]+", name):
                raise ValueError("Invalid download recovery record.")
            temporary = destination.parent / name
            fd = os.open(temporary, os.O_RDWR | os.O_NOFOLLOW)
        with os.fdopen(fd, "r+b") as output:
            fcntl.flock(output, fcntl.LOCK_EX | fcntl.LOCK_NB)
            private_stat(output.fileno())
            # Read after taking the lock in case another process advanced the record.
            record = private_record(recovery)
            offset = bounded(record["offset"], 0, spec["size"], "verified byte offset")
            session = record["session"]
            if (offset != spec["size"] and offset % spec["chunk_size"] or
                    session is not None and not is_id(session) or offset and not session):
                raise ValueError("Invalid download session or verified byte offset.")
            if "session_request" not in record:
                record["session_request"] = secrets.token_hex(32)
                recovery_write(recovery, record, replace=True)
            if not is_id(record["session_request"]):
                raise ValueError("Invalid download session request ID.")
            start = (offset + spec["chunk_size"] - 1) // spec["chunk_size"]
            for chunk in range(start):
                verify_chunk(output, spec, chunk)
            output.truncate(offset)
            if not record["done"]:
                try:
                    self.receive_file(tray_id, index, mode, spec, output, recovery, record, start, seed, passphrase)
                finally:
                    output.truncate(record["offset"])
            try:
                os.link(temporary, destination)
            except FileExistsError:
                if not os.path.samefile(temporary, destination):
                    raise ValueError(f"Output already exists: {destination}") from None
        recovery.unlink()
        os.unlink(temporary)
        return mode, spec["root"]

    def request_file(self, tray_id, index, seed):
        owner_path = f"/api/trays/{tray_id}/owner"
        listing = self.json(self.tray, owner_path, headers={
            "Authorization": self.proof(seed, "fetch", tray_id, {"scope": "owner"}, owner_path),
        })
        file = next((item for item in listing["files"] if item["file_index"] == index), None)
        if file is None:
            raise ValueError("The request tray has no file with that index.")
        if not is_id(file.get("sender")):
            raise ValueError("Invalid sender in the request owner view.")
        return file

    def receive_file(self, tray_id, index, mode, spec, output, recovery, record, start, seed, passphrase):
        headers = {}
        offset = record["offset"]
        if record["session"]:
            headers["X-Tray-Session"] = record["session"]
        else:
            headers["X-Tray-Session-Request"] = record["session_request"]
        if offset:
            headers["Range"] = f"bytes={offset}-"
        path = f"/t/{tray_id}/{index}"
        if mode in ("keys", "request"):
            headers["Authorization"] = self.proof(seed, "fetch", tray_id, {"file_index": index}, path, headers=headers)
        elif mode == "passphrase" and not record["session"]:
            value = passphrase if passphrase is not None else getpass.getpass("Passphrase: ")
            headers["Authorization"] = "Passphrase " + base64url(value.encode("utf-8"))
        with self.open(self.tray, path, headers=headers) as response:
            remaining = spec["size"] - offset
            expected_range = f'bytes {offset}-{spec["size"] - 1}/{spec["size"]}' if offset else None
            if (response.status != (206 if offset else 200)
                    or response.headers.get("Content-Length") != str(remaining)
                    or response.headers.get("Content-Range") != expected_range):
                raise ValueError("The download response does not match the signed length or requested range.")
            session = response.headers.get("X-Tray-Session")
            if not is_id(session) or record["session"] and session != record["session"]:
                raise ValueError("The Tray response did not confirm the download session.")
            record["session"] = session
            recovery_write(recovery, record, replace=True)
            for chunk in range(start, len(spec["chunks"])):
                length = verify_chunk(response, spec, chunk, output)
                if chunk == len(spec["chunks"]) - 1 and response.read(1):
                    raise ValueError("The download exceeds its signed byte length.")
                output.flush()
                os.fsync(output.fileno())
                checkpoint = dict(record, offset=record["offset"] + length, done=chunk == len(spec["chunks"]) - 1)
                recovery_write(recovery, checkpoint, replace=True)
                record.update(checkpoint)

    def mutation(self, seed, tray_id, subtype, payload, *, publish=False):
        path = f"/api/trays/{tray_id}/{subtype}"
        event = signed_event(seed, subtype, bound_payload(self.tray, path, "POST", payload), tray_id)
        body = {"event_id": self.publish(event)} if publish else {"event": event}
        return self.json(self.tray, path, "POST", body)


def add_placement_flags(parser):
    parser.add_argument("--preview", action="store_true", help="Save the signed manifest for review without publishing.")
    parser.add_argument("--title", required=True)
    parser.add_argument("--description", default="")
    parser.add_argument("--expires-in", type=int, default=86400, metavar="SECONDS")
    parser.add_argument("--recipient", action="append", default=[], metavar="KEY")
    parser.add_argument("--passphrase", action="store_true", help="Prompt for a passphrase.")
    parser.add_argument("--verdict-id", help="Pass verdict for a delivery outside the recent relay view.")


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tray", default="https://tray.anp2.com")
    parser.add_argument("--relay", default="https://anp2.com/api")
    parser.add_argument("--allow-loopback-http", action="store_true")
    parser.add_argument("--seed", help="File containing the raw 32-byte Ed25519 seed.")
    commands = parser.add_subparsers(dest="command", required=True)
    place = commands.add_parser("place")
    add_placement_flags(place)
    place.add_argument("--mode", choices=("public", "keys", "passphrase"), default="keys")
    place.add_argument("--request-id")
    place.add_argument("--max-pickups", type=int)
    place.add_argument("--chunk-size", type=int, default=CHUNK_SIZE)
    place.add_argument("--file-expires-in", action="append", default=[], metavar="INDEX=SECONDS")
    place.add_argument("--recovery", type=Path)
    place.add_argument("paths", nargs="+")
    request = commands.add_parser("request")
    add_placement_flags(request)
    request.add_argument("--senders", choices=("open", "keys", "passphrase"), default="keys")
    request.add_argument("--max-files", type=int, default=10)
    request.add_argument("--max-bytes-per-file", type=int, default=100 * MIB)
    request.add_argument("--max-total-bytes", type=int, default=500 * MIB)
    request.add_argument("--recovery", type=Path)
    for action in ("resume", "status"):
        commands.add_parser(action).add_argument("recovery", type=Path)
    fetch = commands.add_parser("fetch")
    receipt = commands.add_parser("receipt")
    revoke = commands.add_parser("revoke")
    for command in (fetch, receipt, revoke):
        command.add_argument("tray_id")
    for command in (fetch, receipt):
        command.add_argument("file_index", type=int)
        command.add_argument("path", type=Path)
        command.add_argument("--expected-placer")
    fetch.add_argument("--receipt", action="store_true", help="Send a private receipt after verification.")
    receipt.add_argument("--publish", action="store_true", help="Publish the signed receipt to the relay.")
    revoke.add_argument("--inline", action="store_true", help="Send the signed revocation directly to the tray.")
    return parser.parse_args()


def recovery_write(path, record, *, replace=False):
    if replace:
        fd, temporary = tempfile.mkstemp(prefix=".anp2-recovery-", dir=path.parent)
    else:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        temporary = path
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(record, output, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        if replace:
            os.replace(temporary, path)
    finally:
        if replace and os.path.exists(temporary):
            os.unlink(temporary)


def private_stat(fd):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError("Recovery needs a private regular file with mode 0600.")
    return info


def private_record(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, encoding="utf-8") as source:
        if private_stat(source.fileno()).st_size > 256 * 1024:
            raise ValueError("Recovery record exceeds its size limit.")
        return json.load(source, object_pairs_hook=unique_object)


def recovery_read(path, client, agent):
    record = private_record(path)
    if (record.get("version") != 1 or record["tray"] != client.tray or record["relay"] != client.relay
            or not is_id(record.get("token"))):
        raise ValueError("Recovery file is invalid or belongs to another endpoint.")
    spec = verify_manifest(record["manifest"], record["manifest"]["id"], agent)
    if len(record["paths"]) != len(spec.get("files", [])):
        raise ValueError("Invalid file mapping in recovery.")
    return record, spec


def upload_recovered(client, seed, record, path, spec, *, status=False):
    tray_id, token = record["manifest"]["id"], record["token"]
    if record.get("preview") and not record.get("published") and not status:
        for local, file in zip(record["paths"], spec.get("files", []), strict=True):
            with Path(local).open("rb") as source:
                verify_bytes(source, file)
        earliest = min(item["expires_at"] for item in spec.get("files", [spec]))
        if earliest < int(time.time()) + MIN_EXPIRY:
            raise ValueError("This preview expires too soon. Create a new preview with at least one hour left.")
        return publish_placement(client, seed, record, path, spec)
    try:
        plan = client.status(tray_id, token)
    except HTTPError as error:
        if error.code not in (401, 404):
            raise
        try:
            plan = client.renew(seed, tray_id, token)
        except HTTPError as renewal:
            if renewal.code != 404 or status:
                raise
            if spec["mode"] == "request" and spec["expires_at"] <= int(time.time()):
                return finish_placement(client, {"manifest_id": tray_id, "request_state": "expired", "files": []},
                                        record, path, spec)
            deadlines = [file["expires_at"] <= int(time.time()) for file in spec.get("files", ())]
            if any(deadlines):
                # A manifest with an elapsed expiry can no longer be placed.
                # A committed placement would have returned a renewal plan.
                files = [{"file_index": index, "state": "expired" if expired else "unplaced"}
                         for index, expired in enumerate(deadlines)]
                return {"manifest_id": tray_id, "outcome": "expired" if all(deadlines) else "irrecoverable",
                        "files": files, "recovery": str(path),
                        **({"passphrase": record["generated_passphrase"]} if "generated_passphrase" in record else {})}
            if not record.get("published"):
                client.publish(record["manifest"])
                record["published"] = True
                recovery_write(path, record, replace=True)
            plan = client.reserve(seed, tray_id, token, **record["placement"])
    if status:
        return plan
    for file, local, signed in zip(plan["files"], record["paths"], spec.get("files", []), strict=True):
        if file["state"] == "uploading" and file["expires_at"] > int(time.time()):
            with Path(local).open("rb") as source:
                verify_bytes(source, signed)
    return finish_placement(client, plan, record, path, spec)


def finish_placement(client, plan, record, path, spec):
    if plan["manifest_id"] != record["manifest"]["id"]:
        raise ValueError("The upload plan belongs to a different manifest.")
    if plan.get("passphrase"):
        record["generated_passphrase"] = plan["passphrase"]
        recovery_write(path, record, replace=True)
    old_missing_secret = (spec["mode"] == "passphrase" or spec.get("senders") == "passphrase") and not (
        record["placement"].get("passphrase") or record.get("generated_passphrase"))
    states = client.upload(plan, record["paths"], record["token"]) if not old_missing_secret else []
    if old_missing_secret:
        outcome = "irrecoverable"
    elif spec["mode"] == "request":
        request_state = plan.get("request_state", "open")
        outcome = ("expired" if request_state == "expired" or spec["expires_at"] <= int(time.time()) else
                   "complete" if request_state == "open" else "irrecoverable")
    elif all(state in ("available", "picked_up") for state in states):
        outcome = "complete"
    elif any(state in ("available", "picked_up") for state in states):
        outcome = "partial"
    elif all(state == "expired" for state in states):
        outcome = "expired"
    else:
        outcome = "irrecoverable"
    result = {"manifest_id": plan["manifest_id"], "url": client.tray + plan["url"] if "url" in plan else None,
              "outcome": outcome, "files": [{"file_index": index, "state": state} for index, state in enumerate(states)]}
    if "generated_passphrase" in record:
        result["passphrase"] = record["generated_passphrase"]
    if outcome == "complete" and "generated_passphrase" not in record:
        path.unlink()
    else:
        result["recovery"] = str(path)
    for field in ("tier", "effective_tier"):
        if field in plan:
            result[field] = plan[field]
    return result


def preview_placement(args, record, recovery, spec):
    event = record["manifest"]
    command = ["python3", sys.argv[0], "--seed", args.seed]
    if args.allow_loopback_http:
        command.extend(["--allow-loopback-http", "--tray", record["tray"], "--relay", record["relay"]])
    command.append("resume")
    if str(recovery).startswith("-"):
        command.append("--")
    command.append(str(recovery))
    deadlines = [time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(item["expires_at"]))
                 for item in spec.get("files", [spec])]
    if len(set(deadlines)) == 1:
        expiry = ("Request expires " if spec["mode"] == "request" else "Files expire ") + deadlines[0]
    else:
        expiry = "Expiry by file index: " + ", ".join(f"{i}: {date}" for i, date in enumerate(deadlines))
    notes = [
        "Anyone can read this exact public record, including any filenames, descriptions, sizes and hashes.",
        "The CLI checks the downloaded or local file's byte length and each chunk's SHA-256 hash "
        "against the signed manifest before signing a receipt with the recipient's key. "
        "The receipt names the file index and root. It does not prove anyone reviewed, read or agreed to the contents.",
        f"{expiry} (pickups per file: {spec.get('max_pickups', 'unlimited')}).",
        "Revoking blocks new downloads and retries, but open transfers can finish "
        "and the public record and existing receipts remain.",
    ]
    result = dict(preview=True, manifest_id=event["id"], public_content=event["content"],
                  public_tags=event["tags"], publisher=event["agent_id"], recovery=str(recovery),
                  next=shlex.join(command), notes=notes)
    # Refuse overlaps instead of redacting the signed text.
    placement = record["placement"]
    private = [record["token"], *placement["recipients"], placement["nonce"], placement["passphrase"],
               placement["request_passphrase"], placement["request_id"]]
    visible = [event["content"], event["agent_id"], event["id"], str(recovery), result["next"], *notes]
    if any(secret and any(secret in field or compact(secret)[1:-1] in field for field in visible)
           for secret in private):
        raise ValueError("Private data overlaps the preview. Check the public fields and paths.")
    record["preview"] = True
    recovery_write(recovery, record)
    content = "".join(c if c.isprintable() else ascii(c)[1:-1] for c in event["content"])
    print("Public content:", content, *notes, "The recovery file contains secrets.", sep="\n", file=sys.stderr)
    return result


def new_placement(client, seed, args):
    parent_id = getattr(args, "request_id", None)
    parent = client.manifest(parent_id) if parent_id else None
    if parent_id:
        if parent["mode"] != "request" or client.json(client.tray, "/api/trays/" + parent_id)["status"] != "open":
            raise ValueError("The parent request tray is unavailable.")
        if parent["expires_at"] < int(time.time()) + MIN_EXPIRY + 30:
            raise ValueError("The parent request tray has less than an hour for a new submission.")
    tier = client.tier(seed, args.verdict_id)
    paths = [str(Path(path).absolute()) for path in getattr(args, "paths", [])]
    keys = sorted(args.recipient)
    mode = "request" if args.command == "request" else "public" if parent else args.mode
    expects_keys = mode == "keys" or mode == "request" and args.senders == "keys"
    if bool(keys) != expects_keys or len(keys) > 100 or len(set(keys)) != len(keys) or not all(is_id(key) for key in keys):
        raise ValueError("Use unique, full recipient keys for keys mode only.")
    nonce = secrets.token_hex(32) if keys else None
    spec = {"title": args.title, "description": args.description, "mode": mode}
    if keys:
        spec["recipients_commit"] = digest(("\n".join(keys) + "\n" + nonce).encode("ascii"))
    if mode == "request":
        spec.update(senders=args.senders, max_files=args.max_files, max_bytes_per_file=args.max_bytes_per_file,
                    max_total_bytes=args.max_total_bytes)
    else:
        size_limit = min(TIER_LIMITS[tier][0], parent["max_bytes_per_file"]) if parent else TIER_LIMITS[tier][0]
        bounded(len(paths), 1, parent["max_files"] if parent else 20, "file count")
        for path in paths:
            bounded(Path(path).stat().st_size, 0, size_limit, "file size")
        bounded(args.chunk_size, 1, CHUNK_SIZE, "chunk size")
        spec["files"] = [describe_file(path, 0, chunk_size=args.chunk_size) for path in paths]
        if args.max_pickups is not None:
            spec["max_pickups"] = args.max_pickups
    parent_passphrase = bool(parent and parent["senders"] == "passphrase")
    wants_passphrase = mode == "passphrase" or mode == "request" and args.senders == "passphrase"
    if args.passphrase and not (wants_passphrase or parent_passphrase):
        raise ValueError("This mode does not use a passphrase.")
    if parent_passphrase and not args.passphrase:
        raise ValueError("Use --passphrase to enter the parent request's passphrase.")
    generated = secrets.token_urlsafe(24) if wants_passphrase and not args.passphrase else None
    value = getpass.getpass("Passphrase: ") if args.passphrase else generated
    if value is not None:
        checked_string(value, 256, "passphrase")
    if wants_passphrase and value is not None and len(value) < 20:
        raise ValueError("Supply a passphrase of at least 20 characters.")
    now = int(time.time())
    lifetime = TIER_LIMITS[tier][2]
    bounded(args.expires_in, MIN_EXPIRY, lifetime, "expiry interval")
    if mode == "request":
        spec["expires_at"] = now + max(MIN_EXPIRY + 30, args.expires_in)
    else:
        per_file = {}
        for raw in args.file_expires_in:
            match = re.fullmatch(r"(\d+)=(\d+)", raw)
            if not match:
                raise ValueError("Use --file-expires-in INDEX=SECONDS.")
            idx = bounded(int(match[1]), 0, len(paths) - 1, "file index")
            if idx in per_file:
                raise ValueError("Specify each file expiry once.")
            per_file[idx] = bounded(int(match[2]), MIN_EXPIRY, lifetime, "file expiry interval")
        for index, file in enumerate(spec["files"]):
            expiry = now + max(MIN_EXPIRY + 30, per_file.get(index, args.expires_in))
            file["expires_at"] = min(expiry, parent["expires_at"]) if parent else expiry
    validate_manifest(spec, tier=tier, now=now, parent=parent, parent_id=parent_id)
    event = signed_event(seed, "", spec)
    token = secrets.token_hex(32)
    placement = dict(recipients=keys, nonce=nonce, passphrase=value if wants_passphrase else None,
                     request_id=parent_id, verdict_id=args.verdict_id, request_passphrase=value if parent_passphrase else None)
    record = dict(version=1, tray=client.tray, relay=client.relay, manifest=event, token=token, paths=paths, placement=placement)
    if generated:
        record["generated_passphrase"] = generated
    recovery = args.recovery or Path(f'.anp2-tray-{event["id"]}.json')
    if getattr(args, "preview", False):
        return preview_placement(args, record, recovery, spec)
    recovery_write(recovery, record)
    print(f"Upload recovery saved to {recovery}", file=sys.stderr, flush=True)
    return publish_placement(client, seed, record, recovery, spec)


def publish_placement(client, seed, record, recovery, spec):
    event = record["manifest"]
    client.publish(event)
    record["published"] = True
    recovery_write(recovery, record, replace=True)
    plan = client.reserve(seed, event["id"], record["token"], **record["placement"])
    return finish_placement(client, plan, record, recovery, spec)


def run(args):
    client = TrayClient(args.tray, args.relay, allow_loopback_http=args.allow_loopback_http)
    seed = seed_from(args.seed) if args.seed else None
    if seed is None and (args.command != "fetch" or args.receipt):
        raise ValueError("Use --seed to sign this action.")
    if getattr(args, "file_index", 0) < 0:
        raise ValueError("File indexes start at zero.")
    if args.command in ("place", "request"):
        return new_placement(client, seed, args)
    if args.command in ("status", "resume"):
        record, spec = recovery_read(args.recovery, client, base_multiple(expand(seed)[0]).hex())
        return upload_recovered(client, seed, record, args.recovery, spec, status=args.command == "status")
    if args.command == "revoke":
        return client.mutation(seed, args.tray_id, "revoke", {}, publish=not args.inline)
    if args.command == "fetch":
        mode, root = client.fetch(args.tray_id, args.file_index, args.path, seed=seed, expected_placer=args.expected_placer)
        if not args.receipt or mode != "keys":
            return {"saved": str(args.path), "root": root}
    else:
        manifest = client.manifest(args.tray_id, args.expected_placer)
        if manifest["mode"] != "keys":
            raise ValueError("Receipts count pickups in keys mode.")
        file = manifest["files"][args.file_index]
        with args.path.open("rb") as source:
            verify_bytes(source, file)
        root = file["root"]
    return client.mutation(seed, args.tray_id, "receipt",
                           dict(file_index=args.file_index, root=root, ok=True),
                           publish=getattr(args, "publish", False))


def main():
    args = arguments()
    try:
        result = run(args)
        print(json.dumps(result) if result.get("preview") else compact(result), flush=True)
        if result.get("outcome") in ("partial", "expired", "irrecoverable"):
            sys.exit(1)
    except HTTPError as error:
        if getattr(args, "preview", False):
            sys.exit(f"Preview lookup failed (HTTP {error.code}).")
        detail = error.read(8192).decode("utf-8", "replace").strip()
        sys.exit(f"HTTP {error.code}: {detail}")
    except (HTTPException, IndexError, KeyError, OSError, ValueError) as error:
        if getattr(args, "preview", False):
            if isinstance(error, OSError):
                sys.exit("Preview failed. Check the connection, input files and recovery path.")
            sys.exit("Preview failed. Check the public fields, filenames, access settings and expiry.")
        sys.exit(str(error))


if __name__ == "__main__":
    main()
