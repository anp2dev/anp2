#!/usr/bin/env python3
"""Count daily agent page views and export raw requests from Caddy access logs."""

import argparse
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import heapq
import json
import math
import os
from pathlib import Path
import re
import secrets
import sys
from urllib.request import Request, urlopen

if __package__:
    from . import agent_pages as pages
else:
    import agent_pages as pages


LOG_DIR = Path("/var/log/caddy")
OUTPUT = Path(pages.VIEWS_STATE_DIR) / "daily.json"
AGENT_LOG = "agent-pages.log"
LEGACY_LOG = "access.log"
PAGE_PATH = re.compile(rf"/a/({pages.SLUG.pattern})/(?:index\.html)?")
SLUG_PATH = re.compile(rf"/a/({pages.SLUG.pattern})(?:\.json(?=/|$))?(?:/.*)?")
PUBLIC_PATH = re.compile(
    rf"/a/{pages.SLUG.pattern}(?:\.json|/(?:record\.ndjson|views\.json|subdomain-views\.json|access\.ndjson)?)"
)
RAW_DAY_LIMIT = 5_000
RAW_EXPORT_BYTES = 8 * 1024 * 1024
RAW_EXPORT_VERSION = 1
UA_LIMIT = 300


def _own_ips():
    # The relay host's own public address is resolved at run time so it never
    # needs to be written into the repository.
    ips = {"127.0.0.1", "::1"}
    try:
        import socket
        for info in socket.getaddrinfo("anp2.com", 443):
            ips.add(info[4][0])
    except OSError:
        pass
    return ips


OWN_IPS = _own_ips()
DEDUPE_SECONDS = 30 * 60
BOT_NAMES = {
    "search": (
        "Googlebot", "bingbot", "YandexBot", "Baiduspider", "DuckDuckBot", "Applebot",
        "Slurp", "Sogou", "SeznamBot", "Yeti", "PetalBot", "Qwantbot", "MojeekBot",
    ),
    "ai": (
        "GPTBot", "OAI-SearchBot", "ChatGPT-User", "ClaudeBot", "Claude-User",
        "Claude-SearchBot", "anthropic-ai", "PerplexityBot", "Perplexity-User",
        "Google-Extended", "CCBot", "Bytespider", "Amazonbot", "meta-externalagent",
        "Meta-ExternalFetcher", "Muse-PersonalAgent", "cohere-ai", "Diffbot", "YouBot",
        "MistralAI-User", "DeepSeekBot",
    ),
    "other_bot": (
        "facebookexternalhit", "Twitterbot", "Slackbot", "Discordbot", "LinkedInBot",
        "TelegramBot", "WhatsApp",
    ),
}
BOT_TOKENS = {category: tuple(name.lower() for name in names) for category, names in BOT_NAMES.items()}
OTHER_BOT = re.compile(
    r"bot|crawler|spider|curl|wget|python|httpx|go-http|axios|node-fetch|java|libwww|headless|preview|"
    r"aiohttp|okhttp|scrapy"
)
METHOD = (
    "A view is a GET with a User-Agent that returns status 200, 301 or 302 for the legacy agent page URL. "
    "The same IP address and User-Agent count once per page in each fixed 30-minute UTC interval. "
    "The counter excludes ANP2 automation and requests for JSON, records, and images. Browser, AI, "
    "search crawler, and other bot classes are inferred from the User-Agent, which callers can set "
    "freely. Totals cover available UTC days, which may be partial. Counts and raw request lines "
    "update about every minute when enabled. The raw export covers the last 7 UTC days. Browser-class "
    "lines show the UTC hour, have an empty ua field, and appear after that hour ends. "
    "Bot-class lines show the UTC time to the second and include up to 300 characters of the User-Agent. "
    "Published files never include IP address, port, referrer, cookie, authorization, or query string "
    "fields. The collector keeps only salted visitor deduplication keys for today and yesterday in its "
    "private state. When counts are public, views.json names the latest closed UTC hour for browser "
    "lines (browser_closed_through) and the raw line format version (export_version)."
)

def classify(user_agent):
    ua = user_agent.lower()
    for category, tokens in BOT_TOKENS.items():
        if any(token in ua for token in tokens):
            return category
    return "other_bot" if OTHER_BOT.search(ua) else "browser"


def request_identity(request):
    ip = request.get("client_ip")
    if not isinstance(ip, str) or not ip:
        ip = request.get("remote_ip")
    if not isinstance(ip, str):
        ip = ""
    headers = request.get("headers")
    if not isinstance(headers, dict):
        return ip, ""
    agents = next((values for name, values in headers.items() if name.lower() == "user-agent"), None)
    ua = agents[0] if isinstance(agents, list) and agents else None
    return ip, ua if isinstance(ua, str) else ""


def render_raw_line(entry):
    if entry["class"] == "browser":
        ts = datetime.fromisoformat(entry["ts"])
        entry["ts"] = ts.replace(minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
        entry["ua"] = ""
    return json.dumps(entry, separators=(",", ":")) + "\n"


def raw_line(ts, method, path, status, size, ua):
    if not isinstance(method, str) or type(status) is not int or type(size) is not int:
        return None
    category = classify(ua)
    return render_raw_line({
        "ts": datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds"),
        "method": method if re.fullmatch(r"[A-Z]{1,32}", method) else "other",
        "path": path if PUBLIC_PATH.fullmatch(path) else "other",
        "status": status,
        "bytes": size,
        "class": category,
        "ua": ua[:UA_LIMIT],
    })


def log_snapshot(current):
    # Compression can briefly leave both names in the directory. Prefer the plain file.
    paths = {path.stem: path for path in current.parent.glob(f"{current.stem}-*.log.gz")}
    paths.update({path.name: path for path in current.parent.glob(f"{current.stem}-*.log")})
    snapshot = {}
    for path in [*sorted(paths.values()), current]:
        try:
            info = path.stat()
        except FileNotFoundError:
            if path != current:
                raise
        else:
            snapshot[path] = ((info.st_dev, info.st_ino), info.st_size)
    return snapshot


def checkpoint_anchor(stream, offset):
    # Gzip creates a new inode. A fingerprint at the saved offset identifies the old active log.
    start = max(0, offset - 256)
    stream.seek(start)
    return hashlib.sha256(stream.read(offset - start)).hexdigest()


def log_records(current, snapshot, cursor):
    active = cursor.get("active")
    completed = set(cursor.get("rotated", ()))
    rotated = []
    for path, (identity, size) in snapshot.items():
        is_current = path == current
        archive = path.name.removesuffix(".gz")
        if not is_current:
            rotated.append(archive)
            if archive in completed:
                continue
        open_log = gzip.open if path.suffix == ".gz" else open
        with open_log(path, "rb") as stream:
            offset = 0
            if active and (list(identity) == active["identity"] or path.suffix == ".gz"):
                saved_offset = active["offset"]
                if checkpoint_anchor(stream, saved_offset) == active["anchor"]:
                    offset = saved_offset
                    if not is_current:
                        active = None
            stream.seek(offset)
            while not is_current or offset < size:
                line = stream.readline(size - offset if is_current else -1)
                if not line.endswith(b"\n"):
                    break
                offset += len(line)
                try:
                    entry = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(entry, dict):
                    yield entry
            if is_current:
                active = {"identity": list(identity), "offset": offset,
                          "anchor": checkpoint_anchor(stream, offset)}
    cursor.update(active=active, rotated=rotated)


def ingest(state, records, now, optin, *, legacy):
    today = now.date()
    oldest = (today - timedelta(days=pages.VIEW_DAYS - 1)).isoformat()
    raw_oldest = (today - timedelta(days=pages.RAW_VIEW_DAYS - 1)).isoformat()
    latest = now.timestamp()
    dedupe = state["dedupe"]
    for entry in records:
        ts, request = entry.get("ts"), entry.get("request")
        if type(ts) not in (int, float) or not 0 <= ts <= latest or not isinstance(request, dict):
            continue
        # Caddy timestamps each logger write separately. Cut over at export precision.
        second = int(ts)
        if legacy:
            if state.get("agent_since") is not None and second >= state["agent_since"]:
                continue
            state["legacy_through"] = max(second, state.get("legacy_through", second))
        else:
            if second <= state.get("legacy_through", -1):
                continue
            state["agent_since"] = min(second, state.get("agent_since", second))

        day = datetime.fromtimestamp(ts, timezone.utc).date().isoformat()
        if day < oldest:
            continue
        state["first_date"] = min(day, state.get("first_date", day))
        state["last_date"] = max(day, state.get("last_date", day))
        uri = request.get("uri")
        path = uri.partition("?")[0] if isinstance(uri, str) else ""
        match = SLUG_PATH.fullmatch(path)
        if match is None:
            continue
        slug = match[1]
        consent = optin.get(slug)
        if (consent is None or ts < consent["since"]
                or (consent["until"] is not None and ts >= consent["until"])):
            continue
        ip, ua = request_identity(request)
        if ip in OWN_IPS or ua.lower().startswith("anp2-"):
            continue
        method, status = request.get("method"), entry.get("status")
        if consent["claim"]["raw"] and day >= raw_oldest:
            line = raw_line(ts, method, path, status, entry.get("size"), ua)
            if line is not None:
                lines = state["raw"].setdefault(day, {}).setdefault(slug, [])
                item = [ts, line]
                if len(lines) < RAW_DAY_LIMIT:
                    heapq.heappush(lines, item)
                else:
                    heapq.heappushpop(lines, item)
        if (not consent["claim"]["views"] or method != "GET" or type(status) is not int
                or status not in (200, 301, 302) or not ip or not ua.strip()
                or not PAGE_PATH.fullmatch(path)):
            continue

        if day not in dedupe:
            dedupe[day] = {"salt": secrets.token_hex(32), "slugs": {}}
        visitor = json.dumps([ip, ua, slug, second // DEDUPE_SECONDS], separators=(",", ":"))
        visitor_key = hashlib.sha256(bytes.fromhex(dedupe[day]["salt"]) + visitor.encode("ascii")).hexdigest()
        category = classify(ua)
        keys = dedupe[day]["slugs"].setdefault(slug, {})
        if visitor_key not in keys:
            keys[visitor_key] = True
            slugs = state["counts"].setdefault(day, {})
            slugs.setdefault(slug, pages.view_counts(None))[category] += 1


def load_state(path):
    try:
        with path.open(encoding="utf-8") as stream:
            return json.load(stream)
    except FileNotFoundError:
        return {"files": {}, "counts": {}, "dedupe": {}, "raw": {}}


def sync_consents(state, optin):
    previous = state.get("consents", {})
    retained = {slug for slug, consent in optin.items() if consent == previous.get(slug)}
    for field in ("raw", "counts"):
        for day, slugs in state[field].items():
            state[field][day] = {slug: value for slug, value in slugs.items() if slug in retained}
    for day in state["dedupe"].values():
        day["slugs"] = {slug: keys for slug, keys in day["slugs"].items() if slug in retained}
    state.pop("previous", None)  # Legacy totals have no signing key or consent interval.
    state["consents"] = optin


def summarize(state, now):
    today = now.date()
    for field, days in (("counts", pages.VIEW_DAYS), ("raw", pages.RAW_VIEW_DAYS), ("dedupe", 2)):
        oldest = (today - timedelta(days=days - 1)).isoformat()
        state[field] = {day: slugs for day, slugs in state[field].items()
                        if oldest <= day <= today.isoformat()}
    first = state.get("first_date", "")
    last = state.get("last_date", "")
    days = {}
    for offset in reversed(range(pages.VIEW_DAYS)):
        day = (today - timedelta(days=offset)).isoformat()
        if first <= day <= last:
            days[day] = state["counts"].get(day, {})
    return {"as_of": now.isoformat(timespec="seconds"), "method": METHOD, "days": days}


def collect(sources, state_path, optin):
    for _ in range(3):
        try:
            snapshots = [(log, legacy, log_snapshot(log)) for log, legacy in sources]
            now = datetime.now(timezone.utc)
            state = load_state(state_path)
            sync_consents(state, optin)
            for log, legacy, snapshot in snapshots:
                cursor = state["files"].setdefault(str(log.resolve()), {})
                ingest(state, log_records(log, snapshot, cursor), now, optin, legacy=legacy)
                after = log_snapshot(log)
                if (snapshot.keys() != after.keys()
                        or any(identity != after[path][0] or size > after[path][1]
                               for path, (identity, size) in snapshot.items())):
                    break
            else:
                return state
        except (FileNotFoundError, EOFError, gzip.BadGzipFile):
            continue
    raise OSError("Caddy logs changed while reading")


def active_optins(root, manifest, now):
    active = {}
    for slug, entry in manifest.items():
        if not pages.SLUG.fullmatch(slug) or not isinstance(entry, dict):
            continue
        key, since, claim = entry.get("agent_id"), entry.get("owner_since"), entry.get("claim")
        if (not pages.valid_id(key) or not isinstance(entry.get("epoch"), str)
                or type(since) not in (int, float) or not math.isfinite(since)
                or not isinstance(claim, dict) or not pages.valid_id(claim.get("event_id"))
                or type(claim.get("created_at")) is not int):
            continue
        directory = root / slug
        if directory.is_symlink() or not pages.regular_file(directory / ".generated"):
            continue
        try:
            with (directory / "index.json").open(encoding="utf-8") as stream:
                page = json.load(stream)
            if (page["schema"] != pages.SCHEMA or page["slug"] != slug or page["agent_id"] != key
                    or claim != pages.analytics_claim(page["declared"]["page_claim"])):
                continue
            expiry = claim["expires_at"]
            until = None
            if expiry is not None:
                parsed = pages.parse_utc_date(expiry)
                if parsed is None:
                    continue
                *seconds, fraction = parsed
                until = datetime(*seconds, tzinfo=timezone.utc).timestamp() + float("0." + fraction)
        except (OSError, ValueError, RecursionError, KeyError, TypeError, AttributeError):
            continue
        since = max(since, claim["created_at"])
        if since <= now.timestamp() and (until is None or now.timestamp() < until):
            active[slug] = {**entry, "since": since, "until": until}
    return active


def raw_export(state, slug, now):
    current_hour = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    cutoff = current_hour.isoformat(timespec="seconds")
    lines = []
    for slugs in state["raw"].values():
        for _, line in slugs.get(slug, ()):
            entry = json.loads(line)
            if entry["class"] == "browser":
                line = render_raw_line(entry)
                if entry["ts"] >= cutoff:
                    continue
            lines.append((entry["ts"], line))

    lines.sort(reverse=True)
    kept = []
    size = 0
    for _, line in lines:
        size += len(line)  # Raw lines use ASCII JSON.
        if size > RAW_EXPORT_BYTES:
            break
        kept.append(line)
    return "".join(reversed(kept)), len(kept), cutoff


def publish(root, optin, *, now, state=None, result=None):
    if not root.is_dir():
        return
    for directory in root.iterdir():
        if (not pages.SLUG.fullmatch(directory.name) or directory.is_symlink()
                or not pages.regular_file(directory / ".generated")):
            continue
        slug = directory.name
        access = directory / "access.ndjson"
        counts = directory / "views.json"
        documents = directory / "subdomain-views.json"
        policy = optin.get(slug)
        claim = policy["claim"] if policy else {}
        if not claim.get("raw"):
            access.unlink(missing_ok=True)
        if not claim.get("views"):
            counts.unlink(missing_ok=True)
            documents.unlink(missing_ok=True)
        if state is None or policy is None:
            continue
        if claim["raw"]:
            content, line_count, cutoff = raw_export(state, slug, now)
            pages.write_atomic(access, content)
        if claim["views"]:
            since = datetime.fromtimestamp(policy["since"], timezone.utc).date().isoformat()
            summary = pages.view_summary(result, slug, now.date(), since)
            if claim["raw"]:
                summary["raw"] = {
                    "url": f"https://anp2.com/a/{slug}/access.ndjson",
                    "days": pages.RAW_VIEW_DAYS, "lines": line_count,
                    "sha256": hashlib.sha256(content.encode("ascii")).hexdigest(),
                    "browser_closed_through": cutoff.removesuffix("+00:00") + "Z",
                    "export_version": RAW_EXPORT_VERSION,
                }
            pages.write_atomic(counts, pages.render_json(summary))


def publish_subdomain_views(root, optin, account, token):
    policies = {slug: policy for slug, policy in optin.items() if policy["claim"]["views"]}
    if not policies:
        return
    registry = pages.site_registry(root)
    totals = {}
    sql = """SELECT index1, blob1, blob2, blob3, SUM(_sample_interval) AS views
        FROM anp2_agent_page_views WHERE timestamp >= NOW() - INTERVAL '30' DAY
        GROUP BY index1, blob1, blob2, blob3 LIMIT 10000 FORMAT JSON"""
    request = Request(f"https://api.cloudflare.com/client/v4/accounts/{account}/analytics_engine/sql",
                      data=sql.encode(), headers={"Authorization": f"Bearer {token}",
                                                  "Content-Type": "text/plain", "User-Agent": "anp2-page-views"})
    with urlopen(request, timeout=12) as stream:
        result = json.load(stream)
    if result.get("error") or len(result["data"]) >= 10_000:
        raise ValueError("Analytics Engine query failed or was truncated")
    for row in result["data"]:
        kind = row["blob1"]
        if kind in ("profile", "uploaded"):
            totals.setdefault((row["index1"], row["blob2"], row["blob3"]), {})[kind] = int(row["views"])
    now = datetime.now(timezone.utc)
    for slug, policy in policies.items():
        path = root / slug / "subdomain-views.json"
        if policy["until"] is not None and now.timestamp() >= policy["until"]:
            path.unlink(missing_ok=True)
            continue
        label = registry.get(policy["agent_id"], {}).get("label")
        if label is None:
            continue
        counts = totals.get((label, policy["agent_id"], policy["epoch"]), {})
        pages.write_atomic(path, pages.render_json({
            "source": "Workers Analytics Engine",
            "method": "Estimated successful subdomain HTML GETs over the last 30 days in the current consent epoch.",
            "as_of": now.isoformat(), "days": 30,
            "generated_profile": counts.get("profile", 0), "uploaded_documents": counts.get("uploaded", 0),
        }))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--logs", type=Path, help="legacy log directory or a specific .log file")
    parser.add_argument("--backfill", action="store_true", help="also import history from access.log and its rotations")
    parser.add_argument("--out", type=Path, default=OUTPUT, help="daily summary, with state.json and optin.json alongside")
    parser.add_argument("--pages-root", type=Path, default=Path(pages.AGENT_PAGES_ROOT))
    args = parser.parse_args(argv)
    log = LOG_DIR / AGENT_LOG if args.logs is None else args.logs
    if log.suffix != ".log":
        log = log / LEGACY_LOG
    sources = [(log, log.name != AGENT_LOG)]
    if args.backfill:
        sources = [(log.with_name(AGENT_LOG), False), (log.with_name(LEGACY_LOG), True)]

    state_dir = args.out.parent
    state_path = state_dir / "state.json"
    optin_path = state_dir / "optin.json"
    try:
        with pages.views_lock(state_dir):
            manifest = pages.read_optin(optin_path)
            now = datetime.now(timezone.utc)
            optin = active_optins(args.pages_root, manifest, now)
            publish(args.pages_root, optin, now=now)
            state = collect(sources, state_path, optin)
            now = datetime.now(timezone.utc)
            optin = {slug: policy for slug, policy in optin.items()
                     if policy["until"] is None or now.timestamp() < policy["until"]}
            sync_consents(state, optin)
            result = summarize(state, now)
            pages.write_atomic(state_path, json.dumps(state, separators=(",", ":")) + "\n",
                               durable=True, mode=0o600)
            pages.write_atomic(args.out, pages.render_json(result), durable=True)
            publish(args.pages_root, optin, now=now, state=state, result=result)
            account, token = os.environ.get("CF_ACCOUNT_ID"), os.environ.get("CF_SITES_VIEWS_READ_TOKEN")
            if account and token:
                try:
                    publish_subdomain_views(args.pages_root, optin, account, token)
                except (OSError, ValueError, KeyError, TypeError):
                    print("Could not refresh subdomain document views", file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
        parser.exit(1, f"Could not collect or publish page views: {error}\n")


if __name__ == "__main__":
    main()
