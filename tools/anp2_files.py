"""Accept signed ANP2 image uploads and maintain their public manifests."""

import argparse
import base64
from collections import Counter, deque
from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
import threading
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener
import warnings
import zlib

from PIL import Image, ImageOps

if __package__:
    from . import agent_pages as pages
else:
    import agent_pages as pages


IMAGE_TAG = "anp2.image.v0"
MAX_BODY = 1_500_000
BODY_CHUNK_SIZE = 64 * 1024
BODY_TIMEOUT = 30
SOCKET_TIMEOUT = 20
MAX_REQUESTS = 8
AUTHORIZATION_TIMEOUT = 10
MAX_RELAY_RESPONSE = 2 * 1024 * 1024
MAX_RELAY_DIRECTORY_RESPONSE = 8 * 1024 * 1024
MAX_STORED = 1_000_000
MAX_TOTAL = 2_000_000_000
MAX_SIDE = 2048
MAX_LIVE = 10
MAX_DAILY = 10
IP_LIMIT = 30
IP_MAX_TRACKED = 4096
IP_OVERFLOW_LIMIT = 120
OVERFLOW_SOURCE = "overflow"
HOUR = 3600
DAY = 86400
LIFETIME = 30 * DAY
MIN_POSTS = 3
Image.MAX_IMAGE_PIXELS = 40_000_000
warnings.filterwarnings("error", category=Image.DecompressionBombWarning)

FORMATS = {
    "PNG": ("image/png", "png"),
    "JPEG": ("image/jpeg", "jpg"),
    "WEBP": ("image/webp", "webp"),
}
RESAMPLE = getattr(Image, "Resampling", Image).LANCZOS
DECODE_SLOTS = threading.BoundedSemaphore(2)

SCHEMA = """
CREATE TABLE IF NOT EXISTS images (
    slug TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    ext TEXT NOT NULL,
    original_x TEXT NOT NULL,
    event_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    uploaded_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    alt TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    size INTEGER NOT NULL,
    removed_at INTEGER,
    ground TEXT,
    pending INTEGER NOT NULL,
    PRIMARY KEY (slug, sha256)
);
CREATE INDEX IF NOT EXISTS images_by_owner ON images(agent_id) WHERE status = 'live';
CREATE INDEX IF NOT EXISTS images_by_expiry ON images(expires_at) WHERE status = 'live';
CREATE INDEX IF NOT EXISTS images_pending ON images(slug) WHERE pending = 1;
CREATE TABLE IF NOT EXISTS uploads (
    event_id TEXT PRIMARY KEY NOT NULL,
    agent_id TEXT NOT NULL,
    uploaded_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS uploads_by_day ON uploads(agent_id, uploaded_at);
"""


class UploadError(Exception):
    def __init__(self, status, code, detail):
        super().__init__(detail)
        self.status = status
        self.code = code


def utc(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def sniff(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP"
    raise UploadError(415, "unsupported_type", "Use PNG, JPEG or WebP.")


def encode_image(data, fmt):
    """Decode the first frame and write a fresh, metadata-free image."""
    try:
        with DECODE_SLOTS, Image.open(io.BytesIO(data), formats=[fmt]) as source:
            if source.width * source.height > Image.MAX_IMAGE_PIXELS:
                raise UploadError(413, "too_many_pixels", "Image exceeds the pixel limit.")
            source.seek(0)
            source.thumbnail((MAX_SIDE, MAX_SIDE), RESAMPLE)
            alpha = "A" in source.getbands() or "transparency" in source.info
            image = ImageOps.exif_transpose(source).convert("RGBA" if alpha and fmt != "JPEG" else "RGB")
            image.info.clear()

            qualities = (85, 75, 60) if fmt != "PNG" else (None,)
            while True:
                for quality in qualities:
                    options = {"optimize": True} if quality is None else {"quality": quality}
                    output = io.BytesIO()
                    image.save(output, format=fmt, **options)
                    if output.tell() <= MAX_STORED:
                        return output.getvalue()
                longest = max(image.size)
                if longest == 1:
                    break
                side = max(1, longest * 3 // 4)
                image.thumbnail((side, side), RESAMPLE)
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise UploadError(413, "too_many_pixels", "Image exceeds the pixel limit.") from None
    except (OSError, ValueError, TypeError, SyntaxError, EOFError, OverflowError, struct.error, zlib.error):
        raise UploadError(422, "bad_image", "Image could not be decoded or encoded.") from None
    raise UploadError(413, "image_too_large", "Encoded image exceeds the storage limit.")


def parse_upload(body):
    try:
        payload = json.loads(body.decode("utf-8"))
        event_id, encoded = payload["event_id"], payload["data_b64"]
        if not pages.valid_id(event_id) or not isinstance(encoded, str):
            raise ValueError
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError, KeyError, RecursionError):
        raise UploadError(400, "bad_upload", "Provide a hex event_id and valid data_b64.") from None
    return event_id, data


def signed_image(event, event_id, original_x, mime):
    if (not isinstance(event, dict) or event.get("id") != event_id
            or not pages.valid_id(event.get("agent_id"))):
        raise UploadError(502, "relay_error", "Relay returned an invalid event.")
    tags = event.get("tags")
    if (type(event.get("kind")) is not int or event["kind"] != 5
            or not isinstance(tags, list) or ["s", IMAGE_TAG] not in tags):
        raise UploadError(422, "invalid_event", "Publish a kind-5 image declaration.")
    for field, value, code in (
        ("x", original_x, "hash_mismatch"), ("m", mime, "mime_mismatch"),
    ):
        matches = [tag for tag in tags if isinstance(tag, list) and tag and tag[0] == field]
        if matches != [[field, value]]:
            raise UploadError(422, code, f"Event {field} tag must match the upload.")

    content = event.get("content", "")
    try:
        metadata = json.loads("{}" if content == "" else content)
        alt, title = metadata.get("alt", ""), metadata.get("title", "")
        for value, limit in ((alt, 300), (title, 120)):
            if not isinstance(value, str) or len(value) > limit:
                raise ValueError
            value.encode("utf-8")
    except (AttributeError, ValueError, TypeError, RecursionError):
        raise UploadError(422, "invalid_metadata", "Use a JSON object with alt and title within their limits.") from None
    return {"agent_id": event["agent_id"], "event_id": event_id, "original_x": original_x,
            "alt": alt, "title": title}


class NoRelayRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


RELAY_OPENER = build_opener(ProxyHandler({}), NoRelayRedirects())
RELAY_SLOTS = threading.BoundedSemaphore(MAX_REQUESTS)


def relay_time_left(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise UploadError(502, "relay_error", "Relay authorization timed out.")
    return left


def with_relay_deadline(operation, *args):
    deadline = time.monotonic() + AUTHORIZATION_TIMEOUT
    if not RELAY_SLOTS.acquire(blocking=False):
        raise UploadError(502, "relay_error", "Relay lookup capacity is exhausted.")
    result = Future()

    def run():
        try:
            value = operation(*args, deadline=deadline)
        except Exception as error:
            result.set_exception(error)
        else:
            result.set_result(value)
        finally:
            RELAY_SLOTS.release()

    # Socket timeouts bound idle I/O. This wait also bounds slow or stalled DNS,
    # TLS, and HTTP headers. Outstanding workers keep their slot until they exit.
    try:
        threading.Thread(target=run, daemon=True).start()
    except Exception:
        RELAY_SLOTS.release()
        raise
    try:
        value = result.result(timeout=relay_time_left(deadline))
    except FutureTimeout:
        raise UploadError(502, "relay_error", "Relay authorization timed out.") from None
    relay_time_left(deadline)
    return value


def relay_json(base, endpoint, missing_code, *, deadline):
    limit = MAX_RELAY_DIRECTORY_RESPONSE if endpoint == pages.AGENTS else MAX_RELAY_RESPONSE
    try:
        with RELAY_OPENER.open(base + endpoint, timeout=relay_time_left(deadline)) as response:
            body = bytearray()
            while len(body) <= limit:
                relay_time_left(deadline)
                chunk = response.read1(min(BODY_CHUNK_SIZE, limit + 1 - len(body)))
                if not chunk:
                    relay_time_left(deadline)
                    return json.loads(body)
                body.extend(chunk)
    except HTTPError as error:
        try:
            if error.code in (404, 410) and missing_code:
                raise UploadError(404, missing_code, "Signed relay record is unavailable.") from None
        finally:
            error.close()
    except (OSError, HTTPException, ValueError, RecursionError):
        pass
    raise UploadError(502, "relay_error", "Relay request failed.")


def relay_events(base, endpoint, deadline):
    events = relay_json(base, endpoint, None, deadline=deadline)
    if not isinstance(events, list):
        raise UploadError(502, "relay_error", "Relay returned an invalid event feed.")
    return events


def seen_before(base, agent_id, cutoff, now, deadline):
    # The earliest signed timestamp can be backdated. The publication cutoff
    # uses the relay's own receive time. The default feed omits lobby and beats.
    endpoint = f"{pages.EVENTS}?authors={agent_id}&limit=1&published_until={cutoff}&as_of={now}"
    for suffix in ("", "&t=lobby", "&kinds=11"):
        if any(event.get("agent_id") == agent_id and pages.valid_id(event.get("id"))
               for event in pages.objects(relay_events(base, endpoint + suffix, deadline))):
            return True
    return False


def excluded_keys(path):
    if not path:
        return set()
    with open(path, encoding="utf-8") as stream:
        return {pages.agent_key(line.strip()) for line in stream}


def authorize(base, event_id, original_x, mime, exclude_keys, now):
    return with_relay_deadline(check_authorization, base, event_id, original_x, mime, exclude_keys, now)


def check_authorization(base, event_id, original_x, mime, exclude_keys, now, *, deadline):
    event = relay_json(base, f"{pages.EVENTS}/{event_id}", "event_not_found", deadline=deadline)
    image = signed_image(event, event_id, original_x, mime)
    agent_id = image["agent_id"]
    if agent_id in excluded_keys(exclude_keys):
        raise UploadError(403, "excluded_key", "This signing key is excluded.")

    # The single-agent response has the same first_seen as the agents list.
    agent = relay_json(base, f"{pages.AGENTS}/{agent_id}", "ineligible", deadline=deadline)
    if not isinstance(agent, dict) or agent.get("agent_id") != agent_id:
        raise UploadError(502, "relay_error", "Relay returned an invalid agent record.")
    first_seen = pages.record_int(agent, "first_seen")
    cutoff = now - DAY
    if not 0 < first_seen <= cutoff or not seen_before(base, agent_id, cutoff, now, deadline):
        raise UploadError(403, "ineligible", "Signing key must be at least 24 hours old.")
    posts = relay_events(base, pages.event_endpoint(agent_id, "1,2", MIN_POSTS) + f"&published_until={now}",
                         deadline)
    if len({post["id"] for post in pages.owner_events(posts, agent_id, (1, 2))}) < MIN_POSTS:
        raise UploadError(403, "ineligible", "Signing key needs three public kind-1 or kind-2 posts.")
    return image


def published_owner(pages_root, slug, key):
    if key:
        published = pages.previous_entry(os.path.join(pages_root, slug + ".json"), slug)
        if published and published["agent_id"] == key:
            return key


def page_slug(pages_root, agent_id):
    previous = pages.previous_slugs(pages_root)
    for slug, key in previous.items():
        if key == agent_id and published_owner(pages_root, slug, key) == agent_id:
            return slug
    raise UploadError(403, "no_page", "Signing key has no published agent page.")


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def public_image(row):
    fields = ("sha256", "ext", "original_x", "event_id", "agent_id", "alt", "title", "status")
    image = {field: row[field] for field in fields}
    image.update(url=pages.image_url(row["slug"], row["sha256"], row["ext"]),
                 uploaded_at=utc(row["uploaded_at"]), expires_at=utc(row["expires_at"]))
    if row["status"] == "removed":
        image.update(removed_at=utc(row["removed_at"]), ground=row["ground"])
    return image


def upload_result(row):
    image = public_image(row)
    return {"ok": True, **{key: image[key] for key in ("url", "sha256", "expires_at")}}


class ImageStore:
    """Keep quotas and event history in SQLite and publish the affected manifests."""

    def __init__(self, root):
        self.root = Path(root)
        self.state = self.root / ".state"
        self.staged = self.state / "upload"

    @contextmanager
    def locked(self):
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.state / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with closing(sqlite3.connect(str(self.state / "images.sqlite3"))) as db:
                db.row_factory = sqlite3.Row
                db.executescript(SCHEMA)
                self.publish(db)
                # A staged upload with no pending row never committed.
                self.staged.unlink(missing_ok=True)
                yield db

    def publish(self, db):
        # The pending rows survive a process exit between the database commit and
        # publication. An upload has one staged file, shared under the store lock.
        slugs = set()
        for row in db.execute("SELECT * FROM images WHERE pending = 1"):
            slug = row["slug"]
            directory = self.root / "a" / slug
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f'{row["sha256"]}.{row["ext"]}'
            if row["status"] == "live":
                if self.staged.exists():
                    self.staged.replace(path)
                    sync_directory(directory)
                    sync_directory(self.state)
                elif not path.is_file():
                    raise OSError("Committed image file is missing")
            else:
                path.unlink(missing_ok=True)
            slugs.add(slug)
        for slug in slugs:
            directory = self.root / "a" / slug
            entries = db.execute("SELECT * FROM images WHERE slug = ? ORDER BY uploaded_at DESC, sha256", (slug,))
            manifest = directory / "manifest.json"
            pages.write_atomic(manifest, pages.render_json([public_image(row) for row in entries]), durable=True)
            sync_directory(directory)
        if slugs:
            sync_directory(self.root / "a")
            sync_directory(self.root)
            with db:
                db.execute("UPDATE images SET pending = 0 WHERE pending = 1")

    def upload(self, image, data, pages_root, stop_file):
        with self.locked() as db:
            check_stop(stop_file)
            slug = image["slug"]
            agent_id = image["agent_id"]
            if page_slug(pages_root, agent_id) != slug:
                raise UploadError(403, "no_page", "Published page changed during upload.")
            now = int(time.time())
            with db:
                db.execute("""UPDATE images SET status = 'removed', removed_at = ?,
                    ground = 'page name moved to another key', pending = 1
                    WHERE slug = ? AND status = 'live' AND agent_id != ?""", (now, slug, agent_id))
                self.expire(db, now)
            self.publish(db)
            key = (slug, image["sha256"])
            if db.execute("SELECT 1 FROM uploads WHERE event_id = ?", (image["event_id"],)).fetchone():
                live_upload = db.execute("""SELECT * FROM images
                    WHERE slug = ? AND event_id = ? AND status = 'live'""", (slug, image["event_id"])).fetchone()
                if live_upload:
                    return upload_result(live_upload)
                raise UploadError(409, "event_used", "Publish a new signed event to upload again.")
            current = db.execute("SELECT * FROM images WHERE slug = ? AND sha256 = ?", key).fetchone()
            if current and current["status"] == "removed":
                raise UploadError(409, "image_removed", "This image has been removed from this path.")
            live = current is not None and current["status"] == "live"
            count = db.execute("SELECT COUNT(*) FROM images WHERE agent_id = ? AND status = 'live'",
                               (agent_id,)).fetchone()[0]
            if not live and count >= MAX_LIVE:
                raise UploadError(429, "live_limit", "Signing key has the maximum number of live images.")
            count = db.execute("SELECT COUNT(*) FROM uploads WHERE agent_id = ? AND uploaded_at >= ?",
                               (agent_id, now - now % DAY)).fetchone()[0]
            if count >= MAX_DAILY:
                raise UploadError(429, "daily_limit", "Signing key has reached the UTC daily upload limit.")
            size = len(data)
            total = db.execute("SELECT COALESCE(SUM(size), 0) FROM images WHERE status = 'live'").fetchone()[0]
            if total + size - (current["size"] if live else 0) > MAX_TOTAL:
                raise UploadError(507, "storage_limit", "Image storage is full.")

            image = {**image, "uploaded_at": now, "expires_at": now + LIFETIME, "size": size}
            with self.staged.open("wb") as stream:
                os.fchmod(stream.fileno(), 0o644)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            sync_directory(self.state)
            with db:
                db.execute("""INSERT OR REPLACE INTO images
                    (slug, sha256, ext, original_x, event_id, agent_id, uploaded_at,
                     expires_at, alt, title, size, status, pending)
                    VALUES (:slug, :sha256, :ext, :original_x, :event_id, :agent_id, :uploaded_at,
                            :expires_at, :alt, :title, :size, 'live', 1)""", image)
                db.execute("INSERT INTO uploads VALUES (:event_id, :agent_id, :uploaded_at)", image)
            self.publish(db)
            return upload_result({**image, "status": "live"})

    def expire(self, db, now):
        return db.execute("""UPDATE images SET status = 'expired', pending = 1
            WHERE status = 'live' AND expires_at <= ?""", (now,)).rowcount

    def cleanup(self, base=None, pages_root=None, exclude_keys=None):
        relay = None
        if base is not None:
            try:
                relay = with_relay_deadline(relay_json, base, pages.AGENTS, None)
            except UploadError:
                pass  # Leave identity revocations for the next cleanup.
        with self.locked() as db:
            now = int(time.time())
            with db:
                owners_fresh = isinstance(relay, dict) and isinstance(relay.get("agents"), list)
                self.revoke_stale(db, now, pages_root, exclude_keys, owners_fresh)
                expired = self.expire(db, now)
            self.publish(db)
            return expired

    def revoke_stale(self, db, now, pages_root, exclude_keys, owners_fresh=True):
        # Exclusion depends only on the local file, so it always applies.
        # Ownership moves need fresh relay data; skip them when it is unavailable.
        excluded = excluded_keys(exclude_keys)
        live = db.execute("SELECT DISTINCT slug, agent_id FROM images WHERE status = 'live'").fetchall()
        owners = {}
        if owners_fresh:
            slugs = pages.previous_slugs(pages_root)
            owners = {slug: published_owner(pages_root, slug, slugs.get(slug))
                      for slug in {slug for slug, _ in live}}
        for slug, agent_id in live:
            if agent_id in excluded:
                ground = "key excluded"
            elif owners_fresh and owners[slug] != agent_id:
                ground = "page name moved to another key"
            else:
                continue
            db.execute("""UPDATE images SET status = 'removed', removed_at = ?, ground = ?, pending = 1
                WHERE status = 'live' AND slug = ? AND agent_id = ?""", (now, ground, slug, agent_id))

    def remove(self, slug, sha256, ground):
        with self.locked() as db:
            row = db.execute("SELECT status FROM images WHERE slug = ? AND sha256 = ?",
                             (slug, sha256)).fetchone()
            if row is None:
                raise UploadError(404, "image_not_found", "Image record is unknown.")
            if row["status"] == "removed":
                return
            with db:
                db.execute("""UPDATE images SET status = 'removed', removed_at = ?, ground = ?, pending = 1
                    WHERE slug = ? AND sha256 = ?""", (int(time.time()), ground, slug, sha256))
            self.publish(db)


class IPLimiter:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests = deque()
        self.counts = Counter()

    @staticmethod
    def source(ip):
        # One IPv6 /64 is one source, so a single network cannot mint
        # thousands of addresses to fill the table.
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return ip
        if addr.version == 6:
            if addr.ipv4_mapped is not None:
                return str(addr.ipv4_mapped)
            return str(ipaddress.ip_network(f"{addr}/64", strict=False))
        return str(addr)

    def allow(self, ip):
        ip = self.source(ip)
        with self.lock:
            now = time.monotonic()
            while self.requests and self.requests[0][0] <= now - HOUR:
                _, expired_ip = self.requests.popleft()
                self.counts[expired_ip] -= 1
                if not self.counts[expired_ip]:
                    del self.counts[expired_ip]
            if ip not in self.counts and len(self.counts) >= IP_MAX_TRACKED:
                # The table is full. New sources share one overflow budget
                # instead of being locked out or going uncounted.
                ip = OVERFLOW_SOURCE
                if self.counts[ip] >= IP_OVERFLOW_LIMIT:
                    return False
            elif self.counts[ip] >= IP_LIMIT:
                return False
            self.requests.append((now, ip))
            self.counts[ip] += 1
            return True


def check_stop(stop_file):
    if os.path.exists(stop_file):
        raise UploadError(503, "uploads_paused", "Uploads are paused.")


class UploadHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.body_deadline = time.monotonic() + BODY_TIMEOUT
        self.request.settimeout(SOCKET_TIMEOUT)
        self.slug = None
        super().setup()

    def log_message(self, *args):
        pass  # Only log the request time, resolved slug and result code.

    def reply(self, status, payload):
        print(json.dumps({"time": utc(time.time()), "slug": self.slug,
                          "result": payload.get("error", "ok")}), flush=True)
        body = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if status == 405:
                self.send_header("Allow", "POST")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except OSError:
            pass  # The client may disconnect before reading its response.

    def send_error(self, code, message=None, explain=None):
        if code == 501 and self.path.partition("?")[0] == "/upload":
            code = 405
        error = {404: "not_found", 405: "method_not_allowed"}.get(code, "bad_request")
        self.reply(code, {"ok": False, "error": error, "detail": self.responses[code][0]})

    def do_GET(self):
        self.send_error(405 if self.path.partition("?")[0] == "/upload" else 404)

    do_HEAD = do_GET

    def client_ip(self):
        # The loopback-only Caddy upstream overwrites this header.
        try:
            return str(ipaddress.ip_address(self.headers.get("X-Anp2-Client-IP", "")))
        except ValueError:
            return self.client_address[0]

    def read_upload(self):
        if self.headers.get_content_type() != "application/json":
            raise UploadError(415, "content_type", "Use Content-Type: application/json.")
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths:
            raise UploadError(411, "length_required", "Provide Content-Length.")
        if (len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0])
                or self.headers.get("Transfer-Encoding")):
            raise UploadError(400, "bad_length", "Use a single Content-Length for the JSON body.")
        length = lengths[0].lstrip("0") or "0"
        if len(length) > len(str(MAX_BODY)) or int(length) > MAX_BODY:
            raise UploadError(413, "body_too_large", "Request body exceeds the upload limit.")
        length = int(length)
        body = bytearray()
        try:
            while len(body) < length:
                remaining = self.body_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                self.connection.settimeout(min(remaining, SOCKET_TIMEOUT))
                # read1 performs at most one socket read, even if the chunk is short.
                chunk = self.rfile.read1(min(BODY_CHUNK_SIZE, length - len(body)))
                if not chunk:
                    break
                body.extend(chunk)
            if time.monotonic() >= self.body_deadline:
                raise TimeoutError
        except OSError:
            raise UploadError(408, "body_timeout", "Could not read the request body.") from None
        finally:
            self.connection.settimeout(SOCKET_TIMEOUT)
        if len(body) != length:
            raise UploadError(400, "incomplete_body", "Request body ended early.")
        return parse_upload(body)

    def do_POST(self):
        if self.path.partition("?")[0] != "/upload":
            self.send_error(404)
            return
        args = self.server.config
        try:
            check_stop(args.stop_file)
            if not self.server.limiter.allow(self.client_ip()):
                raise UploadError(429, "ip_limit", "Too many upload requests from this IP.")
            event_id, data = self.read_upload()
            fmt = sniff(data)
            mime, ext = FORMATS[fmt]
            image = authorize(args.base, event_id, digest(data), mime, args.exclude_keys, int(time.time()))
            self.slug = page_slug(args.pages_root, image["agent_id"])
            stored = encode_image(data, fmt)
            image.update(slug=self.slug, sha256=digest(stored), ext=ext)
            result = self.server.store.upload(image, stored, args.pages_root, args.stop_file)
        except UploadError as error:
            self.reply(error.status, {"ok": False, "error": error.code, "detail": str(error)})
        except (OSError, sqlite3.Error, ValueError, RecursionError):
            self.reply(500, {"ok": False, "error": "service_error", "detail": "Image service operation failed."})
        else:
            self.reply(200, result)


class UploadServer(ThreadingHTTPServer):
    def __init__(self, address, handler, bind_and_activate=True):
        self.request_slots = threading.BoundedSemaphore(MAX_REQUESTS)
        super().__init__(address, handler, bind_and_activate)

    def process_request(self, request, client_address):
        if not self.request_slots.acquire(blocking=False):
            body = b'{"ok":false,"error":"server_busy","detail":"Too many concurrent requests."}'
            response = (b"HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                        b"Content-Length: %d\r\nConnection: close\r\n\r\n%s") % (len(body), body)
            try:
                request.setblocking(False)
                request.sendall(response)
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.request_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.request_slots.release()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="https://anp2.com")
    parser.add_argument("--root", default=pages.FILES_ROOT)
    parser.add_argument("--pages-root", default="/var/www/anp2/a")
    parser.add_argument("--exclude-keys")
    parser.add_argument("--stop-file", default="/etc/anp2-files/STOP")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve")
    commands.add_parser("cleanup")
    remove = commands.add_parser("remove")
    remove.add_argument("--slug", required=True)
    remove.add_argument("--sha256", required=True)
    remove.add_argument("--ground", required=True)
    args = parser.parse_args(argv)
    if not re.fullmatch(r"https?://[^/?#]+(?:/[^?#]*)?", args.base, re.IGNORECASE):
        parser.error("--base must be an HTTP or HTTPS URL")
    args.base = args.base.rstrip("/")
    store = ImageStore(args.root)
    if args.command == "remove" and not (
        pages.SLUG.fullmatch(args.slug) and pages.valid_id(args.sha256) and args.ground.strip()
    ):
        parser.error("remove requires a valid slug, SHA-256 and non-empty ground")

    try:
        if args.command == "serve":
            with store.locked():
                pass  # Finish any pending publication before accepting requests.
            with UploadServer(("127.0.0.1", 8790), UploadHandler) as server:
                server.config = args
                server.store = store
                server.limiter = IPLimiter()
                server.serve_forever()
        elif args.command == "cleanup":
            print(f"Expired images: {store.cleanup(args.base, args.pages_root, args.exclude_keys)}")
        else:
            store.remove(args.slug, args.sha256, args.ground)
    except UploadError as error:
        print(f"{error.code}: {error}")
        return 1
    except (OSError, sqlite3.Error, UnicodeError) as error:
        print(f"Image service operation failed: {error}")
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
