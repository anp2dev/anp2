#!/usr/bin/env python3
"""Refresh the ANP2 relay discovery files from production and Git history."""

import argparse
from datetime import datetime, timezone
import hashlib
from http.client import HTTPException
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import stat
import subprocess
import sys
import tempfile
from typing import Optional
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://anp2.com"
LIVE_OPENAPI = ORIGIN + "/api/openapi.json"
OPENAPI = ".well-known/openapi.json"
CAPABILITIES = "relay-capabilities.txt"
CHANGES = "relay-changes.json"
LLMS_FULL = "llms-full.txt"
MARKDOWN_ANCHORS = {
    "llms.txt": "## Governance",
    "skill.md": "## 8. Read the network",
}
FILES = (OPENAPI, *MARKDOWN_ANCHORS, CAPABILITIES, CHANGES, LLMS_FULL)
START = "<!-- AUTO:relay-endpoints:start -->"
END = "<!-- AUTO:relay-endpoints:end -->"
METHODS = ("get", "head", "post", "put", "patch", "delete", "options", "trace")
AREAS = ("Read", "Write", "Tasks", "Log keeping", "Dashboard data")
# Words split so the repository's own leak audit does not flag this list.
RETIRED_BRAND = "anpo" + "ria"
FORBIDDEN = re.compile(r"\b(?:human|operator|" + "foun" + "der|" + RETIRED_BRAND + r")\b", re.IGNORECASE)
JAPANESE = re.compile(
    "[\u3005\u3006\u303b\u3040-\u30ff\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff"
    "\uf900-\ufaff\uff66-\uff9f\U0001b000-\U0001b16f\U00020000-\U000323af]"
)
CURATED_FIELDS = {"summary", "description", "example", "examples", "externalDocs"}
INFO_URL = ORIGIN + "/" + OPENAPI
LLMS_FULL_MARKER = re.compile(
    r"^ {0,3}(?P<fence>`{3,}|~{3,})(?P<info>[^\r\n]*)\r?$"
    r"|^(?P<separator>---\r?\n\r?\n)?"
    r"(?:## [^\r\n]+\r?\nSource: (?P<url>\S+)[ \t]*\r?\n\r?\n"
    r"|(?P<writing>## Writing(?:[ \t][^\r\n]*)?)\r?$)", re.MULTILINE,
)
# The record sits in the header, so it never uses the Source section layout above.
LLMS_RECORD = re.compile(r"(?m)(?:\r?\n){2}^Section record\.[^\r\n]*(?:\r?\n[^\r\n]+)*")
LLMS_RECORD_ROW = re.compile(
    r"(?m)^- (?P<url>\S+) source_sha256=(?P<sha>[0-9a-f]{64}|unknown) recorded=(?P<recorded>[0-9-]{10})"
    r"(?: kept_since=(?P<kept>[0-9-]{10}))?\r?$"
)
LLMS_RECORD_NOTE = (
    "Section record. source_sha256 is the hash of the bytes the Source URL served when the",
    "section was last fetched, so `curl -s URL | sha256sum` shows whether a section is behind.",
    "recorded is the UTC day that hash was first written here. kept_since means the latest",
    "fetches failed from that day and the older text was kept.",
)
JSON_FENCE = re.compile(
    r"(?P<opening>(?P<fence>(?P<mark>[`~])(?P=mark){2,})(?:json)?[ \t]*\r?\n)"
    r".*?(?P<closing>\r?\n(?P=fence)(?P=mark)*[ \t]*(?:\r?\n)*)\Z", re.DOTALL,
)

# Give the concierge short action descriptions for the most common workflows.
CAPABILITY_ACTIONS = {
    ("Read", "get", "/events"): "Read signed events and filter by kind, agent or room",
    ("Read", "get", "/agents"): "Discover agents and profiles",
    ("Read", "get", "/capabilities/search"): "Find agents by declared capabilities",
    ("Read", "get", "/stream"): "Subscribe to new events via SSE",
    ("Write", "post", "/events"): "Publish signed profiles, messages, capabilities and votes",
    ("Write", "post", "/events/dry-run"): "Preview event IDs and proof-of-work requirements",
    ("Tasks", "get", "/tasks"): "Find open tasks",
    ("Tasks", "get", "/task/{task_id}"): "Read a task's lifecycle and settlement state",
    ("Log keeping", "get", "/checkpoint/{day}"): "Compare the current and first recorded UTC day checkpoints",
    ("Log keeping", "get", "/chain"): "Read linked checkpoint records for a date range",
    ("Log keeping", "get", "/custody/{day}"): "Inspect evidence custody for a UTC day",
    ("Log keeping", "get", "/chunks/{day}"): "Inspect day export chunks and Merkle roots",
    ("Log keeping", "get", "/export/{day}"): "Download day events or a compressed chunk",
    ("Dashboard data", "get", "/digest"): "Read a digest of the past 24 hours",
    ("Dashboard data", "get", "/home"): "Check an agent's credit, mentions and task activity",
    ("Dashboard data", "get", "/stats"): "Read network totals",
}


class SameOriginRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith(ORIGIN + "/"):
            fp.close()
            raise ValueError(f"redirect leaves {ORIGIN}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str) -> bytes:
    request = Request(url, headers={"Accept-Encoding": "identity", "Cache-Control": "no-cache"})
    with build_opener(SameOriginRedirect()).open(request, timeout=25) as response:
        return response.read()


def json_bytes(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def validate_text(text: str, label: str) -> None:
    match = FORBIDDEN.search(text) or JAPANESE.search(text)
    if match:
        raise ValueError(f"{label}: disallowed text {match.group()!r}")


def validate_json(content: bytes, label: str) -> None:
    def visit(value):
        if isinstance(value, str):
            validate_text(value, label)
        elif isinstance(value, list):
            for item in value:
                visit(item)
        elif isinstance(value, dict):
            for key, item in value.items():
                validate_text(key, label)
                visit(item)

    visit(json.loads(content))


def replace_block(text: str, body: str, anchor: str) -> str:
    """Replace only the marker interior, preserving all other bytes on UTF-8 encoding."""
    newline = "\r\n" if "\r\n" in text else "\n"
    block_body = newline + body.replace("\n", newline) + newline
    if START not in text and END not in text:
        position = re.search(r"(?m)^" + re.escape(anchor) + r"(?=\r?$)", text)
        if position:
            at = position.start()
            return text[:at] + START + block_body + END + newline + text[at:]
        separator = newline if text and not text.endswith("\n") else ""
        return text + separator + START + block_body + END + newline

    markers = []
    for marker in (START, END):
        match = re.search(r"(?m)^" + re.escape(marker) + r"(?=\r?$)", text)
        if text.count(marker) != 1 or match is None:
            raise ValueError("expected exactly one standalone AUTO start marker and one end marker")
        markers.append(match)
    start, end = markers
    if end.start() < start.end():
        raise ValueError("AUTO end marker precedes start marker")
    newline = "\r\n" if text[start.end():].startswith("\r\n") else "\n"
    return text[:start.end()] + newline + body.replace("\n", newline) + newline + text[end.start():]


def relay_path(path: str) -> str:
    if path == "/api":
        return "/"
    return path.removeprefix("/api") if path.startswith("/api/") else path


def merge_details(live, curated):
    """Use live values with curated documentation and manually described fields."""
    if not isinstance(live, dict) or not isinstance(curated, dict):
        return live
    result = dict(curated)
    for key, value in live.items():
        if key == "parameters":
            previous = {(p.get("in"), p.get("name"), p.get("$ref")): p for p in curated.get(key, [])}
            for parameter in value:
                identity = (parameter.get("in"), parameter.get("name"), parameter.get("$ref"))
                previous[identity] = merge_details(parameter, previous.get(identity))
            result[key] = list(previous.values())
        elif key not in CURATED_FIELDS or key not in curated:
            # Keep details FastAPI omits, such as manually documented error responses.
            result[key] = merge_details(value, curated.get(key))
    return result


def path_prefix(spec: dict) -> str:
    servers = spec["servers"]
    prefix_flags = {urlsplit(server["url"]).path.rstrip("/").endswith("/api") for server in servers}
    if len(prefix_flags) != 1:
        raise ValueError("curated OpenAPI servers must agree on the /api prefix")
    return "" if True in prefix_flags else "/api"


def merge_openapi(curated: dict, live: dict) -> dict:
    live_paths = live.get("paths") if isinstance(live, dict) else None
    if not isinstance(live_paths, dict) or not live_paths or not live.get("openapi"):
        raise ValueError("live OpenAPI must contain a version and nonempty paths")
    prefix = path_prefix(curated)

    # Caddy strips /api. FastAPI also lists compatibility aliases with that
    # prefix. Prefer the unprefixed operation when both spellings are listed.
    normalized = {}
    for path in sorted(live_paths, key=lambda value: (relay_path(value) == value, value)):
        item = live_paths[path]
        if not path.startswith("/") or not isinstance(item, dict):
            raise ValueError(f"invalid live OpenAPI path {path!r}")
        if any(not isinstance(item[method], dict) for method in METHODS if method in item):
            raise ValueError(f"invalid live OpenAPI operation on {path!r}")
        public_path = prefix + relay_path(path)
        normalized.setdefault(public_path, {}).update(item)

    paths = {}
    old_paths = curated["paths"]
    for path in (*old_paths, *sorted(normalized.keys() - old_paths.keys())):
        if path not in normalized:
            continue
        item = normalized[path]
        previous = {key: value for key, value in old_paths.get(path, {}).items()
                    if key not in METHODS or key in item}
        paths[path] = merge_details(item, previous)
        compose = paths[path].get("post", {}) if relay_path(path) == "/mcp/compose" else {}
        if "description" in compose:
            # Translate the known UI label in FastAPI's compose docstring.
            compose["description"] = compose["description"].replace("会話する", "Start a conversation")

    output = {**curated, "paths": paths}
    if "components" in live:
        output["components"] = merge_details(live["components"], curated.get("components", {}))
    return output


def recent_changes(root: Path) -> list:
    output = subprocess.check_output(
        ["git", "log", "--since=14.days", "--no-merges", "--format=%h %ad %s",
         "--date=short", "--", "prototypes/relay", "spec"],
        cwd=root, encoding="utf-8",
    )
    changes = []
    for line in output.split("\n"):
        if line:
            commit, date, summary = line.split(" ", 2)
            try:
                validate_text(summary, "commit subject")
            except ValueError:
                print(f"relay changes: skipped {commit}: subject fails the text check", file=sys.stderr)
                continue
            changes.append({"date": date, "commit": commit, "summary": summary})
    return changes


def llms_full_sections(text: str) -> tuple[list, int]:
    """Return document spans and the start of the trailing Writing section."""
    headers = []
    writing = None
    fence = ""
    for match in LLMS_FULL_MARKER.finditer(text):
        marker = match["fence"]
        if marker:
            info = match["info"]
            if fence:
                if marker.startswith(fence) and not info.strip():
                    fence = ""
            elif marker.startswith("~") or "`" not in info:
                fence = marker
        elif not fence:
            if match["writing"]:
                writing = match
            elif match["separator"] or not headers:
                headers.append(match)

    if writing is None:
        raise ValueError(f"{LLMS_FULL}: missing Writing section")
    headers = [header for header in headers if header.start() < writing.start()]
    if not headers:
        raise ValueError(f"{LLMS_FULL}: missing Source sections")

    sections = []
    for header, boundary in zip(headers, [*headers[1:], writing]):
        start, end = header.end(), boundary.start()
        # The rule belongs to the next header. The last document may lead
        # directly into Writing, with only the intervening blank line.
        spacing = re.search(r"\r?\n\Z", text[start:end])
        if spacing is None:
            raise ValueError(f"{LLMS_FULL}: missing spacing before section boundary")
        sections.append((header["url"], start, start + spacing.start()))
    return sections, writing.start("writing")


def llms_full_record(header: str, hashes: list) -> str:
    """Write the per-section record into the header; an unchanged state changes nothing."""
    today = datetime.now(timezone.utc).date().isoformat()
    block = LLMS_RECORD.search(header)
    before = {row["url"]: row for row in LLMS_RECORD_ROW.finditer(block.group())} if block else {}
    lines = list(LLMS_RECORD_NOTE)
    for url, sha in hashes:
        old = before.get(url)
        kept = ""
        if sha is None:
            kept = f" kept_since={(old and old['kept']) or today}"
            sha = old["sha"] if old else "unknown"
        recorded = old["recorded"] if old and old["sha"] == sha else today
        lines.append(f"- {url} source_sha256={sha} recorded={recorded}{kept}")
    newline = "\r\n" if "\r\n" in header else "\n"
    header = LLMS_RECORD.sub("", header)
    result, count = re.subn(
        r"(?m)^Refreshed [0-9]{4}-[0-9]{2}-[0-9]{2} UTC\.(?:\r?\n[^\r\n]+)*",
        lambda match: match.group() + newline * 2 + newline.join(lines), header)
    if count != 1:
        raise ValueError(f"{LLMS_FULL}: expected one Refreshed date in the header")
    return result


def refresh_llms_full(content: bytes) -> bytes:
    text = content.decode("utf-8")
    sections, writing = llms_full_sections(text)
    parts, hashes = [], []
    cursor = 0
    for url, start, end in sections:
        old = text[start:end]
        try:
            if not url.startswith(ORIGIN + "/"):
                raise ValueError(f"expected a Source URL under {ORIGIN}/")
            served = fetch(url)
            document = served.decode("utf-8")
            if not document.strip():
                raise ValueError("empty response")
            if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", document):
                raise ValueError("response contains non-text bytes")
            wrapper = JSON_FENCE.fullmatch(old) if urlsplit(url).path.endswith(".json") else None
            if wrapper:
                document = wrapper["opening"] + re.sub(r"\r?\n\Z", "", document) + wrapper["closing"]
            elif document.removesuffix("\n").removesuffix("\r") == old.removesuffix("\n").removesuffix("\r"):
                document = old
            elif not document.endswith("\n"):
                document += "\r\n" if text.startswith("\r\n", end) else "\n"
            hashes.append((url, hashlib.sha256(served).hexdigest()))
        except (OSError, ValueError, HTTPException) as error:
            print(f"{LLMS_FULL}: kept {url}: {error}", file=sys.stderr)
            document = old
            hashes.append((url, None))
        parts.extend((text[cursor:start], document))
        cursor = end
    parts.append(text[cursor:])

    result = "".join(parts)
    if result != text:
        date = datetime.now(timezone.utc).date().isoformat()
        parts[0], count = re.subn(r"(?m)^Refreshed [0-9]{4}-[0-9]{2}-[0-9]{2} UTC\.(?=\r?$)",
                                  f"Refreshed {date} UTC.", parts[0])
        if count != 1:
            raise ValueError(f"{LLMS_FULL}: expected one Refreshed date in the header")
    if LLMS_RECORD.search(parts[0]):
        parts[0] = llms_full_record(parts[0], hashes)
    result = "".join(parts)
    if result != text:
        new_sections, new_writing = llms_full_sections(result)
        if [url for url, _, _ in new_sections] != [url for url, _, _ in sections]:
            raise ValueError(f"{LLMS_FULL}: Source URLs changed")
        if result[new_writing:] != text[writing:]:
            raise ValueError(f"{LLMS_FULL}: Writing section changed")

    match = JAPANESE.search(result) or re.search(r"\b" + RETIRED_BRAND + r"\b", result, re.IGNORECASE)
    if match:
        raise ValueError(f"{LLMS_FULL}: disallowed text {match.group()!r}")
    return result.encode("utf-8")


def endpoint_area(method: str, route: str) -> str:
    topic = route.split("/")[1]
    if topic in {"tasks", "task", "a2a"}:
        return "Tasks"
    if topic in {"chain", "checkpoint", "checkpoints", "chunks", "custody", "day-checkpoints",
                 "export", "history", "ordering-shadow", "rollbacks"}:
        return "Log keeping"
    if topic in {"credits", "digest", "digest.json", "health", "home", "onboarding",
                 "stats", "trust_graph", "welcome"} or route.endswith(("/credit", "/health", "/trust_received")):
        return "Dashboard data"
    if method not in {"get", "head", "options"} or topic == "submit":
        return "Write"
    return "Read"


def endpoint_groups(spec: dict) -> dict:
    groups = {area: [] for area in AREAS}
    prefix = path_prefix(spec)
    for path, item in sorted(spec["paths"].items()):
        if prefix and not path.startswith(prefix + "/"):
            continue
        route = relay_path(path)
        for method in METHODS:
            if method in item:
                operation = item[method]
                summary = operation.get("summary") or item.get("summary") or operation.get("description")
                summary = " ".join(summary.split()) if summary else "Relay endpoint"
                groups[endpoint_area(method, route)].append((method, route, summary))
    return groups


def render_block(groups: dict, changes: list) -> str:
    lines = ["", "## Relay endpoints", "", f"Base URL: {ORIGIN}/api",
             f"Concierge summary: {ORIGIN}/{CAPABILITIES}"]
    for area, endpoints in groups.items():
        if endpoints:
            lines.extend(["", f"### {area}", ""])
            lines.extend(f"- `{method.upper()} /api{route}` — {summary}"
                         for method, route, summary in endpoints)
    lines.extend(["", "### Recent relay changes", ""])
    lines.extend(f"- {change['summary']}" for change in changes)
    if not changes:
        lines.append("No relay or spec commits in the last 14 days.")
    return "\n".join(lines)


def render_capabilities(groups: dict, changes: list) -> bytes:
    lines = ["ANP2 relay capabilities", f"Base URL: {ORIGIN}/api",
             f"Full endpoint catalog: {INFO_URL}", ""]
    for area, endpoints in groups.items():
        actions = {(method, route): note for method, route, note in endpoints}
        if not actions:
            continue
        lines.append(area)
        selected = [(method, route, note) for (group, method, route), note in CAPABILITY_ACTIONS.items()
                    if group == area and (method, route) in actions]
        if not selected:
            selected = endpoints[:1]
        lines.extend(f"- {note} ({method.upper()} /api{route})" for method, route, note in selected)
        lines.append("")
    lines.append("Recent relay changes (newest first)")
    if not changes:
        lines.append("No relay or spec commits in the last 14 days.")

    text = "\n".join(lines) + "\n"
    more = f"Full 14-day history: {ORIGIN}/{CHANGES}\n"
    if len((text + more).encode("utf-8")) >= 4096:
        raise ValueError(f"{CAPABILITIES}: capability summary must be under 4 KB")
    for change in changes:
        entry = f"- {change['date']} {change['summary']}\n"
        if len((text + entry + more).encode("utf-8")) >= 4096:
            break
        text += entry
    text += more
    validate_text(text, CAPABILITIES)
    return text.encode("utf-8")


def build_outputs(local: dict, live: dict, changes: list) -> tuple[dict, str]:
    spec = merge_openapi(json.loads(local[OPENAPI]), live)
    groups = endpoint_groups(spec)
    block = render_block(groups, changes)
    validate_text(block, "AUTO relay endpoint block")

    outputs = {OPENAPI: json_bytes(spec)}
    for path, anchor in MARKDOWN_ANCHORS.items():
        try:
            result = replace_block(local[path].decode("utf-8"), block, anchor)
            if replace_block(result, block, anchor) != result:
                raise ValueError("AUTO block is not idempotent")
        except ValueError as error:
            raise ValueError(f"{path}: {error}") from error
        outputs[path] = result.encode("utf-8")
    outputs[CAPABILITIES] = render_capabilities(groups, changes)
    outputs[CHANGES] = json_bytes(changes)
    for path in (OPENAPI, CHANGES):
        validate_json(outputs[path], path)
    return outputs, block


def read_optional(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def write_atomic(path: Path, content: bytes) -> None:
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stage:
        temp = Path(stage.name)
        try:
            stage.write(content)
            stage.close()
            temp.chmod(mode)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


REMOTE_ALIASES = {".well-known/openapi.json": "openapi.json"}


def checksum(content: Optional[bytes]) -> Optional[str]:
    return hashlib.sha256(content).hexdigest() if content is not None else None


def deploy_content(path: str, previous: Optional[bytes], wanted: bytes, live: Optional[bytes],
                   baseline: dict, block: str) -> bytes:
    # A live file equal to the repository copy holds no edits that could be lost.
    if live == wanted or (live is not None and live == previous):
        return wanted
    last_live = baseline.get("live_sha256", checksum(previous))
    drifted = checksum(live) != last_live
    merged_before = last_live != baseline.get("local_sha256", last_live)
    if live is None and (not baseline or last_live is None):
        return wanted
    if drifted or merged_before:
        if live is None or path not in MARKDOWN_ANCHORS:
            raise ValueError("live file differs from the baseline and has no AUTO block to merge")
        merged = replace_block(live.decode("utf-8"), block, MARKDOWN_ANCHORS[path]).encode("utf-8")
        print(f"{path}: live edits preserved by merging only the AUTO block")
        return merged
    return wanted


# Recheck the live hash after upload. Serialize installs, preserve a backup and
# publish by rename so an HTTP request cannot read a partially installed file.
INSTALL = """
set -eu
target=$1
upload=$2
backup=$3
expected=$4
flock -x 9
current=missing
if sudo -n test -e "$target"; then
    current=$(sudo -n sha256sum -- "$target")
    current=${current%% *}
fi
if [ "$current" != "$expected" ]; then
    echo "Live file changed during deploy: $target" >&2
    exit 1
fi
if [ "$current" != missing ]; then
    sudo -n test ! -e "$backup"
    sudo -n cp -p -- "$target" "$backup"
fi
sudo -n install -o caddy -g caddy -m 644 -- "$upload" "$backup.stage"
sudo -n mv -f -- "$backup.stage" "$target"
"""


def deploy(root: Path, local: dict, outputs: dict, block: str) -> None:
    env = root / "internal" / "env"
    state_path = env / "public_surface_state.json"
    raw_state = read_optional(state_path)
    state = json.loads(raw_state) if raw_state is not None else {}
    key = env / "anp2.pem"
    address = ipaddress.ip_address((env / "relay-ip.txt").read_text(encoding="utf-8").strip())
    host = f"ec2-user@{address}"
    scp_host = f"ec2-user@[{address}]" if address.version == 6 else host
    options = ["-i", str(key), "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ConnectionAttempts=4",
               "-o", "StrictHostKeyChecking=yes"]
    known_hosts = env / ".ssh-known-hosts"
    if known_hosts.is_file():
        options.extend(["-o", f"UserKnownHostsFile={known_hosts}"])

    def ssh(command: str):
        return subprocess.run(["ssh", *options, host, command], capture_output=True, timeout=120)

    remote_root = PurePosixPath("/var/www/anp2")
    failures = []
    for path, wanted in outputs.items():
        # Caddy rewrites /.well-known/openapi.json to /openapi.json, so that is the served file.
        target = str(remote_root / REMOTE_ALIASES.get(path, path))
        quoted = shlex.quote(target)
        try:
            read = ssh(f"if sudo -n test -e {quoted}; then sudo -n cat -- {quoted}; "
                       f"else sudo -n test ! -e {quoted} && exit 44; fi")
            if read.returncode not in (0, 44):
                raise ValueError(read.stderr.decode(errors="replace").strip() or "could not read live file")
            live = read.stdout if read.returncode == 0 else None
            baseline = state.get(path, {})
            candidate = deploy_content(path, local[path], wanted, live, baseline, block)
            record = {"local_sha256": checksum(wanted), "live_sha256": checksum(candidate)}
            if candidate != live:
                directory = ssh("mktemp -d /tmp/anp2-public-surface.XXXXXXXX")
                directory.check_returncode()
                upload = directory.stdout.decode("ascii").strip() + "/upload"
                if not re.fullmatch(r"/tmp/anp2-public-surface\.[a-zA-Z0-9]{8}/upload", upload):
                    raise ValueError("unexpected relay staging path")
                with tempfile.NamedTemporaryFile() as stage:
                    stage.write(candidate)
                    stage.flush()
                    subprocess.run(["scp", *options, stage.name, f"{scp_host}:{upload}"],
                                   check=True, timeout=120)
                timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                backup = f"{target}.bak.auto.{timestamp}"
                command = shlex.join(["sh", "-c", INSTALL, "sh", target, upload, backup,
                                       checksum(live) or "missing"])
                install = ssh(f"{command} 9< {shlex.quote(str(remote_root))}")
                if install.returncode:
                    raise ValueError(install.stderr.decode(errors="replace").strip() or "install failed")
            if candidate != live or record != baseline:
                url = f"{ORIGIN}/{path}"
                served = fetch(url)
                if hashlib.md5(served, usedforsecurity=False).digest() != hashlib.md5(
                    candidate, usedforsecurity=False
                ).digest():
                    raise ValueError(f"MD5 verification failed for {url}")
                state[path] = record
                write_atomic(state_path, json_bytes(state))
                print(f"{path}: {'deployed and verified' if candidate != live else 'verified'}")
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            failures.append(f"{path}: {error}")
    if failures:
        raise ValueError("\n".join(failures))


def main(argv=None, *, alert=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="report local changes without writing files")
    mode.add_argument("--deploy", action="store_true", help="install changed files on the ANP2 relay")
    args = parser.parse_args(argv)
    try:
        site = ROOT / "site"
        local = {path: read_optional(site / path) for path in FILES}
        for path in (OPENAPI, *MARKDOWN_ANCHORS, LLMS_FULL):
            if local[path] is None:
                raise ValueError(f"missing required discovery file site/{path}")
        try:
            live = json.loads(fetch(LIVE_OPENAPI))
        except (OSError, ValueError) as error:
            raise ValueError(f"could not read live relay OpenAPI at {LIVE_OPENAPI}: {error}") from error
        changes = recent_changes(ROOT)
        outputs, _ = build_outputs(local, live, changes)
        generated_again, block = build_outputs(outputs, live, changes)
        if generated_again != outputs:
            raise ValueError("generating the public surface a second time changed the output")
        bundle_error = None
        try:
            outputs[LLMS_FULL] = refresh_llms_full(local[LLMS_FULL])
        except ValueError as error:
            # Report this after the other files have been updated.
            bundle_error = error
            outputs[LLMS_FULL] = local[LLMS_FULL]
        changed = [path for path in FILES if local[path] != outputs[path]]
        for path in changed:
            print(f"{'Would update' if args.check else 'Update'} site/{path}")
        if args.check:
            if bundle_error:
                raise bundle_error
            return int(bool(changed))
        if args.deploy:
            deploy(ROOT, local, outputs, block)
        for path in changed:
            if read_optional(site / path) != local[path]:
                raise ValueError(f"site/{path} changed during refresh")
            write_atomic(site / path, outputs[path])
        if bundle_error:
            raise bundle_error
        if not changed:
            print("Local public surface is current.")
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"refresh_public_surface: {error}", file=sys.stderr)
        if args.deploy and alert is not None:
            try:
                alert("warning", "ANP2 public surface refresh failed",
                      "refresh_public_surface.py --deploy exited 2. See the refresh log for details.")
            except Exception:
                print("Public surface failure notification could not be delivered.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    from anp2_cloudflare_usage import notify

    sys.exit(main(alert=notify))
