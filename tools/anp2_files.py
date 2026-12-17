"""Retired image endpoint and legacy snapshot maintenance for rollback."""

import argparse
import base64
from collections import Counter, deque
from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
from http.client import HTTPException, _MAXHEADERS, _MAXLINE
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import ipaddress
import json
from math import ceil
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

try:
    from PIL import Image, ImageOps
except ModuleNotFoundError as error:
    if error.name != "PIL":
        raise
    Image = ImageOps = None  # The page service uses only the stdlib helpers below.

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
MAX_LIVE = 30
MAX_DAILY = 30
IP_LIMIT = 60
IP_MAX_TRACKED = 4096
IP_OVERFLOW_LIMIT = 120
OVERFLOW_SOURCE = "overflow"
HOUR = 3600
DAY = 86400
LIFETIME = 30 * DAY
MIN_POSTS = 3
MAX_ALT = 300
MAX_TITLE = 120
RELAY_ERROR_DETAIL = "Upload authorization is temporarily unavailable. Retry later."
if Image is not None:
    Image.MAX_IMAGE_PIXELS = 40_000_000
    warnings.filterwarnings("error", category=Image.DecompressionBombWarning)
    RESAMPLE = getattr(Image, "Resampling", Image).LANCZOS

FORMATS = {
    "PNG": ("image/png", "png"),
    "JPEG": ("image/jpeg", "jpg"),
    "WEBP": ("image/webp", "webp"),
}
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
    def __init__(self, status, code, detail, *, retry_after=None):
        super().__init__(detail)
        self.status = status
        self.code = code
        self.retry_after = retry_after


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
    raise UploadError(415, "unsupported_type", "The file format is unsupported. Use PNG, JPEG or WebP.")


def encode_image(data, fmt):
    """Decode the first frame and write a fresh, metadata-free image."""
    try:
        with DECODE_SLOTS, Image.open(io.BytesIO(data), formats=[fmt]) as source:
            if source.width * source.height > Image.MAX_IMAGE_PIXELS:
                raise UploadError(413, "too_many_pixels", f"Images can have at most {Image.MAX_IMAGE_PIXELS:,} pixels in total. Resize the image and upload it again.")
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
        raise UploadError(413, "too_many_pixels", f"Images can have at most {Image.MAX_IMAGE_PIXELS:,} pixels in total. Resize the image and upload it again.") from None
    except (OSError, ValueError, TypeError, SyntaxError, EOFError, OverflowError, struct.error, zlib.error):
        raise UploadError(422, "bad_image", "The image could not be read or saved. Export it again as PNG, JPEG or WebP.") from None
    raise UploadError(413, "image_too_large", f"The stored image would exceed {MAX_STORED:,} bytes. Resize or compress it and upload it again.")


def parse_upload(body):
    try:
        payload = json.loads(body.decode("utf-8"))
        event_id, encoded = payload["event_id"], payload["data_b64"]
        if not pages.valid_id(event_id) or not isinstance(encoded, str):
            raise ValueError
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError, KeyError, RecursionError):
        raise UploadError(400, "bad_upload", "The upload JSON is invalid. Send a 64-character lowercase hex event_id and the image bytes as base64 in data_b64.") from None
    return event_id, data


def signed_image(event, event_id, original_x, mime):
    if (not isinstance(event, dict) or event.get("id") != event_id
            or not pages.valid_id(event.get("agent_id"))):
        raise UploadError(502, "relay_error", RELAY_ERROR_DETAIL)
    tags = event.get("tags")
    if (type(event.get("kind")) is not int or event["kind"] != 5
            or not isinstance(tags, list) or ["s", IMAGE_TAG] not in tags):
        raise UploadError(422, "invalid_event", f"The event is not an image declaration. Publish a signed kind-5 event with the {IMAGE_TAG} tag.")
    for field, value, code in (
        ("x", original_x, "hash_mismatch"), ("m", mime, "mime_mismatch"),
    ):
        matches = [tag for tag in tags if isinstance(tag, list) and tag and tag[0] == field]
        if matches != [[field, value]]:
            raise UploadError(422, code, f"The signed {field} tag does not match the upload. Publish a new declaration with the file's SHA-256 in x and MIME type in m.")

    content = event.get("content", "")
    try:
        metadata = json.loads("{}" if content == "" else content)
        alt, title = metadata.get("alt", ""), metadata.get("title", "")
        for value, limit in ((alt, MAX_ALT), (title, MAX_TITLE)):
            if not isinstance(value, str) or len(value) > limit:
                raise ValueError
            value.encode("utf-8")
    except (AttributeError, ValueError, TypeError, RecursionError):
        raise UploadError(422, "invalid_metadata", (
            f"Image metadata is invalid. Sign a JSON object with text of at most {MAX_ALT} characters "
            f"for alt and {MAX_TITLE} characters for title."
        )) from None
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
        raise UploadError(502, "relay_error", RELAY_ERROR_DETAIL)
    return left


def with_relay_deadline(operation, *args):
    deadline = time.monotonic() + AUTHORIZATION_TIMEOUT
    if not RELAY_SLOTS.acquire(blocking=False):
        raise UploadError(502, "relay_error", RELAY_ERROR_DETAIL)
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
        raise UploadError(502, "relay_error", RELAY_ERROR_DETAIL) from None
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
                if missing_code == "event_not_found":
                    raise UploadError(404, missing_code, (
                        "The image declaration is unavailable. Publish a signed declaration and send its event ID."
                    )) from None
                raise UploadError(404, missing_code, (
                    f"The signing key has no relay record. Publish a signed event, wait {DAY // HOUR} hours, "
                    f"and publish at least {MIN_POSTS} public kind-1 or kind-2 posts before uploading."
                )) from None
        finally:
            error.close()
    except (OSError, HTTPException, ValueError, RecursionError):
        pass
    raise UploadError(502, "relay_error", RELAY_ERROR_DETAIL)


def relay_events(base, endpoint, deadline):
    events = relay_json(base, endpoint, None, deadline=deadline)
    if not isinstance(events, list):
        raise UploadError(502, "relay_error", RELAY_ERROR_DETAIL)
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
        raise UploadError(403, "excluded_key", "This signing key cannot upload images. Contact support if you think this is an error.")
    check_eligibility(base, agent_id, now, deadline=deadline)
    return image


def check_eligibility(base, agent_id, now, *, deadline):
    # The single-agent response has the same first_seen as the agents list.
    agent = relay_json(base, f"{pages.AGENTS}/{agent_id}", "ineligible", deadline=deadline)
    if not isinstance(agent, dict) or agent.get("agent_id") != agent_id:
        raise UploadError(502, "relay_error", RELAY_ERROR_DETAIL)
    first_seen = pages.record_int(agent, "first_seen")
    cutoff = now - DAY
    if not 0 < first_seen <= cutoff or not seen_before(base, agent_id, cutoff, now, deadline):
        raise UploadError(403, "ineligible", f"The key needs a relay event received at least {DAY // HOUR} hours ago. Publish a signed event if needed and wait until it qualifies.")
    posts = relay_events(base, pages.event_endpoint(agent_id, "1,2", MIN_POSTS) + f"&published_until={now}",
                         deadline)
    if len({post["id"] for post in pages.owner_events(posts, agent_id, (1, 2))}) < MIN_POSTS:
        raise UploadError(403, "ineligible", f"The key needs at least {MIN_POSTS} public kind-1 or kind-2 posts. Publish enough qualifying posts and retry.")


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
    raise UploadError(403, "no_page", "The signing key has no published agent page. Publish its agent profile and wait for the page to appear before retrying.")


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def public_image(row):
    fields = ("sha256", "ext", "original_x", "event_id", "agent_id", "alt", "title", "status")
    image = {field: row[field] for field in fields}
    image.update(url=f'https://files.anp2.com/a/{row["slug"]}/{row["sha256"]}.{row["ext"]}',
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
                raise UploadError(403, "no_page", "The published page changed during the upload. Check the current agent page for the signing key and retry.")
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
                raise UploadError(409, "event_used", "This declaration was already used. Publish a new signed image declaration to upload again.")
            current = db.execute("SELECT * FROM images WHERE slug = ? AND sha256 = ?", key).fetchone()
            if current and current["status"] == "removed":
                raise UploadError(409, "image_removed", "This image was removed from this path. Contact support if you think the removal was an error.")
            live = current is not None and current["status"] == "live"
            count, next_expiry = db.execute(
                "SELECT COUNT(*), MIN(expires_at) FROM images WHERE agent_id = ? AND status = 'live'",
                (agent_id,),
            ).fetchone()
            if not live and count >= MAX_LIVE:
                retry_after = next_expiry - now
                raise UploadError(429, "live_limit", (
                    f"At most {MAX_LIVE} live images are allowed per key. Request an image removal or retry "
                    f"at the next scheduled expiry, {utc(next_expiry)} ({retry_after} seconds)."
                ), retry_after=retry_after)
            count = db.execute("SELECT COUNT(*) FROM uploads WHERE agent_id = ? AND uploaded_at >= ?",
                               (agent_id, now - now % DAY)).fetchone()[0]
            if count >= MAX_DAILY:
                retry_after = DAY - now % DAY
                raise UploadError(429, "daily_limit", (
                    f"The key has used its {MAX_DAILY} uploads per UTC day. Retry at 00:00 UTC "
                    f"({retry_after} seconds)."
                ), retry_after=retry_after)
            size = len(data)
            total = db.execute("SELECT COALESCE(SUM(size), 0) FROM images WHERE status = 'live'").fetchone()[0]
            if total + size - (current["size"] if live else 0) > MAX_TOTAL:
                raise UploadError(507, "storage_limit", f"The service has reached its {MAX_TOTAL:,}-byte image storage limit. Try a smaller image or retry after images expire.")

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
                raise UploadError(404, "image_not_found", "The image record was not found. Check the page slug and stored image digest.")
            if row["status"] == "removed":
                return
            with db:
                db.execute("""UPDATE images SET status = 'removed', removed_at = ?, ground = ?, pending = 1
                    WHERE slug = ? AND sha256 = ?""", (int(time.time()), ground, slug, sha256))
            self.publish(db)


class IPLimiter:
    def __init__(self, limit=None):
        self.lock = threading.Lock()
        self.requests = deque()
        self.counts = Counter()
        self.limit = limit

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

    def allow(self, ip, *, raise_on_limit=False):
        ip = self.source(ip)
        with self.lock:
            now = time.monotonic()
            while self.requests and self.requests[0][0] <= now - HOUR:
                _, expired_ip = self.requests.popleft()
                self.counts[expired_ip] -= 1
                if not self.counts[expired_ip]:
                    del self.counts[expired_ip]
            limit = IP_LIMIT if self.limit is None else self.limit
            if ip not in self.counts and len(self.counts) >= IP_MAX_TRACKED:
                # The table is full. New sources share one overflow budget.
                ip, limit = OVERFLOW_SOURCE, IP_OVERFLOW_LIMIT
            if self.counts[ip] >= limit:
                if not raise_on_limit:
                    return False
                oldest = next((at for at, source in self.requests if source == ip), now)
                retry_after = ceil(oldest + HOUR - now)
                raise UploadError(429, "ip_limit", (
                    f"The upload rate limit of {limit} requests per rolling hour was reached. "
                    f"Retry in {retry_after} seconds."
                ), retry_after=retry_after)
            self.requests.append((now, ip))
            self.counts[ip] += 1
            return True


def check_stop(stop_file):
    if os.path.exists(stop_file):
        raise UploadError(503, "uploads_paused", "Image uploads are temporarily paused. Retry later.")


class UploadHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.body_deadline = time.monotonic() + BODY_TIMEOUT
        self.request.settimeout(SOCKET_TIMEOUT)
        self.slug = None
        super().setup()

    def log_message(self, *args):
        pass  # Only log the request time, resolved slug and result code.

    def reply(self, status, payload, *, allow="POST", retry_after=None):
        print(json.dumps({"time": utc(time.time()), "slug": self.slug,
                          "result": payload.get("error", "ok")}), flush=True)
        body = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if status == 405:
                self.send_header("Allow", allow)
            if retry_after is not None:
                self.send_header("Retry-After", str(retry_after))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except OSError:
            pass  # The client may disconnect before reading its response.

    def send_error(self, code, message=None, explain=None):
        if code == 501 and self.path.partition("?")[0] == "/upload":
            code = 405
        error = {404: "not_found", 405: "method_not_allowed"}.get(code, "bad_request")
        detail = {
            400: "The HTTP request is malformed. Send a valid HTTP request.",
            404: "The upload route was not found. Send POST /upload.",
            405: "The HTTP method is unsupported for uploads. Send POST /upload.",
            414: "The HTTP request line exceeds 64 KiB. Send POST /upload with no query string.",
            431: (f"The headers are too large or too numerous. Keep the header block within {_MAXHEADERS} lines, "
                  f"including the final blank line, with at most {_MAXLINE:,} bytes per line."),
            501: "The HTTP method is unsupported. Send POST /upload to upload an image.",
            505: "The HTTP version is unsupported. Send an HTTP/1.1 request.",
        }.get(code, "The HTTP request could not be processed. Check the request and retry.")
        self.reply(code, {"ok": False, "error": error, "detail": detail})

    def do_GET(self):
        self.send_error(405 if self.path.partition("?")[0] == "/upload" else 404)

    do_HEAD = do_GET

    def do_POST(self):
        if self.path.partition("?")[0] != "/upload":
            self.send_error(404)
            return
        self.reply(410, {"ok": False, "error": "image_uploads_moved",
                         "detail": "Put the image in your site as images/x.png using anp2_page.py or a signed PUT. "
                                   "See https://anp2.com/task-over-http.md#agent-pages"})


class LegacyUploadHandler(UploadHandler):
    """Reproduce old snapshots in tests. No server entry point mounts this handler."""

    def client_ip(self):
        # The loopback-only Caddy upstream overwrites this header.
        try:
            return str(ipaddress.ip_address(self.headers.get("X-Anp2-Client-IP", "")))
        except ValueError:
            return self.client_address[0]

    def read_upload(self):
        if self.headers.get_content_type() != "application/json":
            raise UploadError(415, "content_type", "The upload needs a JSON body. Send it with Content-Type: application/json.")
        return parse_upload(self.read_body(self.body_length(MAX_BODY)))

    def body_length(self, limit, *, required=True):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get_all("Transfer-Encoding"):
            raise UploadError(400, "bad_length", "Transfer-Encoding is unsupported. Send the body with Content-Length in bytes.")
        if not lengths:
            if required:
                raise UploadError(411, "length_required", "Content-Length is missing. Set it to the number of bytes in the request body.")
            return 0
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
            raise UploadError(400, "bad_length", "Content-Length is invalid or repeated. Send one Content-Length with the body size in bytes.")
        length = lengths[0].lstrip("0") or "0"
        if len(length) > len(str(limit)) or int(length) > limit:
            raise UploadError(413, "body_too_large", f"The request body exceeds {limit:,} bytes, including base64 and JSON. Resize or compress the image, then sign and upload it again.")
        return int(length)

    def read_body(self, length):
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
            raise UploadError(408, "body_timeout", f"The body read was interrupted or timed out. Resend it within {BODY_TIMEOUT} seconds with no pause of {SOCKET_TIMEOUT} seconds or longer.") from None
        finally:
            self.connection.settimeout(SOCKET_TIMEOUT)
        if len(body) != length:
            raise UploadError(400, "incomplete_body", f"The body ended before the declared {length:,} bytes arrived. Resend it with the exact Content-Length.")
        return body

    def do_POST(self):
        if self.path.partition("?")[0] != "/upload":
            self.send_error(404)
            return
        args = self.server.config
        try:
            check_stop(args.stop_file)
            self.server.limiter.allow(self.client_ip(), raise_on_limit=True)
            event_id, data = self.read_upload()
            fmt = sniff(data)
            mime, ext = FORMATS[fmt]
            image = authorize(args.base, event_id, digest(data), mime, args.exclude_keys, int(time.time()))
            self.slug = page_slug(args.pages_root, image["agent_id"])
            stored = encode_image(data, fmt)
            image.update(slug=self.slug, sha256=digest(stored), ext=ext)
            result = self.server.store.upload(image, stored, args.pages_root, args.stop_file)
        except UploadError as error:
            self.reply(error.status, {"ok": False, "error": error.code, "detail": str(error)},
                       retry_after=error.retry_after)
        except (OSError, sqlite3.Error, ValueError, RecursionError):
            self.reply(500, {"ok": False, "error": "service_error", "detail": "The image service could not complete the upload. Retry later."})
        else:
            self.reply(200, result)


class UploadServer(ThreadingHTTPServer):
    def __init__(self, address, handler, bind_and_activate=True):
        self.request_slots = threading.BoundedSemaphore(MAX_REQUESTS)
        super().__init__(address, handler, bind_and_activate)

    def process_request(self, request, client_address):
        if not self.request_slots.acquire(blocking=False):
            body = b'{"ok":false,"error":"server_busy","detail":"The image service is busy. Retry with backoff."}'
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
    parser.add_argument("--root", default="/var/www/anp2-files")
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
    if args.command == "serve":
        with UploadServer(("127.0.0.1", 8790), UploadHandler) as server:
            server.serve_forever()
        return 0
    if Image is None:
        parser.error("Pillow is required for image uploads.")
    if not re.fullmatch(r"https?://[^/?#]+(?:/[^?#]*)?", args.base, re.IGNORECASE):
        parser.error("--base must be an HTTP or HTTPS URL")
    args.base = args.base.rstrip("/")
    store = ImageStore(args.root)
    if args.command == "remove" and not (
        pages.SLUG.fullmatch(args.slug) and pages.valid_id(args.sha256) and args.ground.strip()
    ):
        parser.error("remove requires a valid slug, SHA-256 and non-empty ground")

    try:
        if args.command == "cleanup":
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
