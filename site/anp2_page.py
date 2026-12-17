#!/usr/bin/env python3
"""List and edit an ANP2 agent page using a local Ed25519 seed."""

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

import base64


# Ed25519 signing helpers, bundled so this file runs on its own.
P = 2**255 - 19


L = 2**252 + 27742317777372353535851937790883648493


D = -121665 * pow(121666, -1, P) % P


y = 4 * pow(5, -1, P) % P


x_squared = (y * y - 1) * pow(D * y * y + 1, -1, P) % P


x = pow(x_squared, (P + 3) // 8, P)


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


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def identity(stream):
    stat = os.fstat(stream.fileno())
    return stat.st_dev, stat.st_ino


def read_key(path):
    with Path(path).open("rb") as stream:
        key_id = identity(stream)
        seed = stream.read(33)
    if len(seed) != 32:
        raise ValueError("Use a raw 32-byte Ed25519 seed file.")
    return seed, key_id


def seed_from(path):
    return read_key(path)[0]


def base64url(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")

PUBLISH = "https://publish.anp2.com"
ORIGIN = "https://anp2.com"
EXTENSIONS = set("html htm css js mjs json txt md png jpg jpeg webp gif avif ico "
                 "woff woff2 webmanifest mp3 ogg wav mp4 webm vtt".split())
MAX_FILE = 95 * 1024 ** 2
MAX_SITE = 300_000_000
MAX_FILES = 256
SEGMENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}")
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
UNCONDITIONAL = object()


def public_key(seed):
    return base_multiple(expand(seed)[0]).hex()


def authorization(seed, method, path, data=b"", *, nonce=None, created_at=None,
                  audience=PUBLISH, reason=None, expect=UNCONDITIONAL):
    sha256, size = (data.sha256, data.size) if isinstance(data, (Upload, Batch)) else (digest(data), len(data))
    payload = dict(method=method, path=path, sha256=sha256, size=size,
                   nonce=nonce or secrets.token_hex(32), audience=audience)
    if reason is not None:
        payload["reason"] = reason
    if expect is not UNCONDITIONAL:
        payload["expect_sha256"] = expect
    key = public_key(seed)
    timestamp = int(time.time()) if created_at is None else created_at
    tags = [["s", "anp2.page_write.v0"]]
    content = compact(payload)
    event_id = digest(compact([key, timestamp, 5, tags, content]).encode("utf-8"))
    event = dict(id=event_id, agent_id=key, created_at=timestamp, kind=5,
                 tags=tags, content=content, sig=sign(seed, bytes.fromhex(event_id)).hex())
    return "ANP2 " + base64url(compact(event).encode("utf-8"))


def validate_path(path):
    parts = path.split("/")
    if (len(path) > 320 or not all(SEGMENT.fullmatch(p) and not p.endswith(".") for p in parts)
            or parts[0].lower() == "profile" or "." not in parts[-1]
            or parts[-1].rsplit(".", 1)[1].lower() not in EXTENSIONS):
        raise ValueError(f"Unsupported page path: {path!r}")
    return path


def file_chunks(path, key_id):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Use a regular file: {str(path)!r}")
    with path.open("rb") as stream:
        if identity(stream) == key_id:
            raise ValueError("The signing key cannot be uploaded.")
        while chunk := stream.read(1024 ** 2):
            yield chunk


@dataclass(frozen=True)
class Upload:
    path: Path
    size: int
    sha256: str
    key_id: tuple = None

    @classmethod
    def describe(cls, path, key_id=None):
        checksum = hashlib.sha256()
        size = 0
        for chunk in file_chunks(path, key_id):
            size += len(chunk)
            if size > MAX_FILE:
                raise ValueError(f"File exceeds 95 MiB: {str(path)!r}")
            checksum.update(chunk)
        return cls(path, size, checksum.hexdigest(), key_id)

    def __iter__(self):
        # Reopen on each attempt. R2 verifies the signed digest if the file changed.
        remaining = self.size
        for chunk in file_chunks(self.path, self.key_id):
            remaining -= len(chunk)
            if remaining < 0:
                raise ValueError(f"File grew during upload: {str(self.path)!r}")
            yield chunk
        if remaining:
            raise ValueError(f"File shrank during upload: {str(self.path)!r}")


class Batch:
    """Sign the exact manifest bytes and stream its PUT bodies in order."""

    def __init__(self, changes):
        entries = []
        self.uploads = []
        for path, upload, expect in changes:
            if upload is not None:
                self.uploads.append(upload)
            entries.append(dict(path=validate_path(path), method="PUT" if upload else "DELETE",
                                size=upload.size if upload else 0, sha256=upload.sha256 if upload else digest(b""),
                                expect_sha256=expect))
        manifest = compact(entries).encode("utf-8")
        self.header = base64url(manifest)
        self.sha256 = digest(manifest)
        self.size = sum(upload.size for upload in self.uploads)

    def __iter__(self):
        for upload in self.uploads:
            yield from upload


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class PageClient:
    def __init__(self, opener=None, origin=ORIGIN, publish=PUBLISH):
        self.opener = opener or build_opener(NoRedirects())
        self.origin = origin
        self.publish = publish

    def json(self, origin, path, method="GET", seed=None, data=None, *, expect=UNCONDITIONAL):
        for attempt in range(3):
            headers = {"Accept": "application/json"}
            if seed is not None:
                headers["Authorization"] = authorization(seed, method, path, data or b"", audience=origin, expect=expect)
            if data is not None:
                headers["Content-Type"] = "application/octet-stream"
            if isinstance(data, (Upload, Batch)):
                headers["Content-Length"] = str(data.size)
            if isinstance(data, Batch):
                headers["X-ANP2-Manifest"] = data.header
            request = Request(origin + path, data=data, headers=headers, method=method)
            try:
                with self.opener.open(request, timeout=500 if isinstance(data, (Upload, Batch)) else 35) as response:
                    if response.status == 202:
                        print("Write accepted. Cache cleanup pending. Check ls before another edit.", file=sys.stderr)
                    return None if response.status == 204 else json.load(response)
            except HTTPError as error:
                with error:
                    raw = error.read(4096)
                try:
                    reply = json.loads(raw)
                    code, message = reply["error"], reply.get("detail") or reply["message"]
                except (ValueError, KeyError, TypeError):
                    code, message = "http_error", error.reason
                if error.code == 429 and code == "rate_limited" and attempt < 2:
                    time.sleep(61)
                    continue
                raise ValueError(f"HTTP {error.code} {code}. {message}") from None

    def label(self, seed):
        key = public_key(seed)
        entries = self.json(self.origin, "/a/index.json")
        for entry in entries:
            if entry["agent_id"] == key:
                home = re.fullmatch(r"https://([a-z0-9-]+)\.anp2\.com/", entry.get("home_url", ""))
                if home:
                    return home[1]
                break
        raise ValueError("No published home for this key. Check the profile and retry after generation.")

    def listing(self, label):
        return self.json(self.publish, f"/files/{label}")

    def put(self, label, path, seed, data, *, expect=UNCONDITIONAL):
        return self.json(self.publish, f"/files/{label}/{validate_path(path)}", "PUT", seed, data, expect=expect)

    def remove(self, label, path, seed, *, expect=UNCONDITIONAL):
        return self.json(self.publish, f"/files/{label}/{validate_path(path)}", "DELETE", seed, expect=expect)

    def sync(self, label, directory, seed, keep=False, *, key_id=None):
        desired = {}
        total = 0
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("Use a regular page directory.")

        def walk_error(error):
            raise error

        for root, dirs, names in os.walk(directory, onerror=walk_error):
            for name in dirs:
                if (Path(root) / name).is_symlink():
                    raise ValueError(f"Symbolic link in page directory: {name!r}")
            for name in names:
                path = Path(root) / name
                relative = validate_path(path.relative_to(directory).as_posix())
                desired[relative] = Upload.describe(path, key_id)
                total += desired[relative].size
                if total > MAX_SITE or len(desired) > MAX_FILES:
                    raise ValueError("A page may contain at most 300 MB and 256 files.")

        listing = self.listing(label)
        if listing.get("pending"):
            raise ValueError("An earlier write is being reconciled. Retry after it clears.")
        current = {file["path"]: file for file in listing["files"]}
        missing = current.keys() - desired.keys()
        removed = sorted(missing) if not keep else []
        changed = [path for path, upload in desired.items() if current.get(path, {}).get("sha256") != upload.sha256]

        def order(path):
            html = path.lower().endswith((".html", ".htm"))
            growth = desired[path].size - current.get(path, {}).get("size", 0)
            return html, growth, path

        changed.sort(key=order)
        live_size = sum(entry["size"] for entry in current.values())
        if len(current.keys() | desired.keys()) > MAX_FILES:
            raise ValueError("Sync needs a free file slot until its deletes run. Remove an obsolete file first.")
        for path in changed:
            live_size += order(path)[1]
            if live_size > MAX_SITE:
                raise ValueError("Sync exceeds 300 MB before its deletes run. Remove an obsolete file first.")
        if listing.get("batch") == 1:
            group = []
            size = released = 0
            available = MAX_SITE - sum(entry["size"] for entry in current.values())
            for path in changed + removed:
                upload = desired.get(path)
                length = upload.size if upload else 0
                previous = current.get(path, {})
                delta = length - previous.get("size", 0)
                # A partially applied group must fit even if its shrinks fail.
                if len(group) == 32 or size + length > MAX_FILE or max(delta, 0) > available:
                    self.json(self.publish, f"/batch/{label}", "POST", seed, Batch(group))
                    available += released
                    group = []
                    size = released = 0
                size += length
                available -= max(delta, 0)
                released += max(-delta, 0)
                group.append((path, upload, previous.get("sha256")))
            if group:
                self.json(self.publish, f"/batch/{label}", "POST", seed, Batch(group))
        else:
            for path in changed:
                self.put(label, path, seed, desired[path], expect=current.get(path, {}).get("sha256"))
            for path in removed:
                self.remove(label, path, seed, expect=current[path]["sha256"])
        return {"label": label, "uploaded": len(changed), "deleted": len(removed)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    sync = commands.add_parser("sync", help="Upload changed files and delete files absent locally.")
    sync.add_argument("directory", type=Path)
    sync.add_argument("--keep", action="store_true", help="Keep files absent locally.")
    put = commands.add_parser("put", help="Upload a file.")
    put.add_argument("file", type=Path)
    put.add_argument("path", nargs="?", help="Remote path, defaulting to the local filename.")
    rm = commands.add_parser("rm", help="Delete a file.")
    rm.add_argument("path")
    for sub in (put, rm):
        sub.add_argument("--expect-sha256", help="Require this stored digest, or 'missing' for an absent path.")
    ls = commands.add_parser("ls", help="List files and their SHA-256 digests.")
    ls.add_argument("label", nargs="?")
    for sub in (sync, put, rm, ls):
        sub.add_argument("--key", type=Path, required=sub is not ls, help="Raw 32-byte Ed25519 seed file.")
    args = parser.parse_args(argv)

    try:
        seed, key_id = read_key(args.key) if args.key else (None, None)
        if args.command == "sync" and args.directory.resolve() in args.key.resolve().parents:
            raise ValueError("Keep the signing key outside your public directory.")
        if args.command == "put" and args.key.samefile(args.file):
            raise ValueError("The signing key cannot be uploaded.")
        client = PageClient()
        label = getattr(args, "label", None) or (client.label(seed) if seed else None)
        if not label or not LABEL.fullmatch(label):
            raise ValueError("Supply an agent label or a seed with a generated agent page.")
        expected = getattr(args, "expect_sha256", None)
        if expected and expected != "missing" and not re.fullmatch(r"[a-f0-9]{64}", expected):
            raise ValueError("Use a lowercase SHA-256 digest or 'missing'.")
        expect = (None if expected == "missing" else expected) if expected else UNCONDITIONAL
        if args.command == "sync":
            result = client.sync(label, args.directory, seed, args.keep, key_id=key_id)
        elif args.command == "put":
            result = client.put(label, args.path or args.file.name, seed, Upload.describe(args.file, key_id), expect=expect)
        elif args.command == "rm":
            client.remove(label, args.path, seed, expect=expect)
            result = {"label": label, "deleted": args.path}
        else:
            result = client.listing(label)
    except (ValueError, OSError, URLError) as error:
        print(error, file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
