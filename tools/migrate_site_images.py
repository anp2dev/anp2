#!/usr/bin/env python3
"""Check a frozen anp2-files snapshot, copy to R2 and export metadata only."""

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import tempfile

BUCKET = "anp2-sites-static"
STATIC = "https://static.anp2.com"
MIME = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
HEX = re.compile("[0-9a-f]{64}")


def snapshot(root, now):
    # Only public files under a/ are in scope. Never traverse the SQLite state.
    public = root / "a"
    if public.is_symlink() or not public.is_dir():
        raise ValueError("Expected the snapshot's a/ directory")
    images, manifests = {}, {}
    for directory in sorted(public.iterdir()):
        slug = directory.name
        if directory.is_symlink() or not directory.is_dir() or not re.fullmatch("[a-z0-9-]{1,48}", slug):
            raise ValueError(f"Unexpected directory: {directory}")
        for child in directory.iterdir():
            if child.is_symlink() or not child.is_file():
                raise ValueError(f"Unexpected entry: {child}")
        entries = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        if not isinstance(entries, list):
            raise ValueError(f"Invalid manifest for {slug}")
        expected = {"manifest.json"}
        seen = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError(f"Invalid entry for {slug}")
            digest, ext = entry.get("sha256"), entry.get("ext")
            if (not isinstance(digest, str) or not HEX.fullmatch(digest) or digest in seen
                    or not isinstance(ext, str) or ext not in MIME
                    or not HEX.fullmatch(str(entry.get("agent_id", "")))):
                raise ValueError(f"Invalid or duplicate image for {slug}")
            seen.add(digest)
            entry.pop("url", None)
            if entry.get("status") in ("expired", "removed"):
                continue
            if entry.get("status") != "live":
                raise ValueError(f"Unknown status for {slug}/{digest}")
            expires = datetime.strptime(entry.pop("expires_at", ""), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            if expires <= now:
                raise ValueError(f"Run legacy cleanup before migration: {slug}/{digest} expired")
            name = f"{digest}.{ext}"
            expected.add(name)
            path = directory / name
            if path.stat().st_size > 1_000_000:
                raise ValueError(f"Oversized legacy image: {path}")
            data = path.read_bytes()
            if sha256(data).hexdigest() != digest:
                raise ValueError(f"SHA-256 mismatch: {path}")
            key = f"_legacy/{slug}/{name}"
            images[key] = (data, MIME[ext])
            entry.update(url=f"{STATIC}/{key}", retention="until_removed_on_request")
        if expected != {child.name for child in directory.iterdir()}:
            raise ValueError(f"Unlisted files in {directory}. Reconcile the snapshot before proceeding.")
        data = (json.dumps(entries, indent=2) + "\n").encode()
        manifests[f"_legacy/{slug}/manifest.json"] = (data, "application/json")
    if not manifests:
        raise ValueError("No manifests found")
    return images, manifests


def transfer(objects, wrangler, apply):
    with tempfile.TemporaryDirectory() as temp:
        for key, (data, mime) in objects.items():
            target = f"{BUCKET}/{key}"
            command = [wrangler, "r2", "object"]
            if apply:
                source = Path(temp) / "source"
                source.write_bytes(data)
                subprocess.run([*command, "put", target, "--remote", "--file", str(source),
                                "--content-type", mime, "--cache-control", "public, max-age=60"], check=True)
            result = Path(temp) / "download"
            subprocess.run([*command, "get", target, "--remote", "--file", str(result)], check=True)
            actual = sha256(result.read_bytes()).hexdigest()
            result.unlink()
            expected = sha256(data).hexdigest() if mime == "application/json" else Path(key).stem
            if actual != expected:
                raise ValueError(f"Remote SHA-256 mismatch: {target}")
            print(f"Verified {actual}  {target}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="Snapshot containing a/<slug>/manifest.json and image files")
    parser.add_argument("--wrangler", default="wrangler")
    parser.add_argument("--ledger", type=Path, help="New metadata-only directory for the generator")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Write remote objects and verify by downloading each one")
    mode.add_argument("--verify", action="store_true", help="Only download and verify remote objects")
    args = parser.parse_args(argv)
    if args.ledger and (args.ledger.exists() or not (args.apply or args.verify)):
        parser.error("--ledger requires a new directory and --apply or --verify")
    try:
        images, manifests = snapshot(args.root, datetime.now(timezone.utc))
        total = sum(len(data) for data, _ in [*images.values(), *manifests.values()])
        print(f"{len(images)} images, {len(manifests)} manifests, {total} bytes")
        for key in manifests:
            print(key, sum(name.startswith(key.rsplit('/', 1)[0] + '/') for name in images), "images")
        if not (args.apply or args.verify):
            print("Local validation only. No remote operations.")
            return
        # Publish manifests only once every referenced image has passed read-back.
        transfer(images, args.wrangler, args.apply)
        transfer(manifests, args.wrangler, args.apply)
        if args.ledger:
            args.ledger.mkdir()
            for key, (data, _) in manifests.items():
                path = args.ledger / "a" / Path(key).parent.name / "manifest.json"
                path.parent.mkdir(parents=True)
                path.write_bytes(data)
    except (OSError, ValueError, TypeError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Migration incomplete: {error}\n")


if __name__ == "__main__":
    main()
