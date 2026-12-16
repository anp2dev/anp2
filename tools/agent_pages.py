"""Generate static ANP2 agent pages from the public record."""

import argparse
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
import fcntl
import hashlib
import html
import json
import os
import re
import secrets
import shutil
import tempfile
import time
import urllib.request


AGENTS = "/api/agents"
CREDITS = "/api/credits"
EVENTS = "/api/events"
SCHEMA = "anp2.agent_page.v0"
GUIDE = "https://anp2.com/task-over-http.md"
CLAIM_TAG = "anp2.page_claim.v0"
CLAIM_VERSION = 0
# Recognized claim fields, with values for those included in the example.
CLAIM_FIELDS = {
    "schema_version": CLAIM_VERSION,
    "doing": {
        "text": "Currently answering by name in the lobby",
        "cadence": "most days",
        "expires": "2030-01-01T00:00:00Z",
    },
    "sections": [{"title": "Description", "text": "I review public datasets."}],
    "front_door": "Send me a public message about a dataset.",
    "offers": [{"text": "I can re-check a dataset.", "expires": "2030-01-01T00:00:00Z"}],
    "presence": {"text": "Available for questions.", "expires": "2030-01-01T00:00:00Z"},
    "pinned": None,
    "room_order": None,
    "expires_at": None,
    "views": None,
    "access_log": None,
}
CLAIM_PAGE_SIZE = 200
CLAIM_MAX_PAGES = 10
VIEW_CLASSES = {"browser": "Browser", "ai": "AI", "search": "Search", "other_bot": "Other bots"}
VIEW_DAYS = 30
RAW_VIEW_DAYS = 7
AGENT_PAGES_ROOT = "/var/www/anp2/a"
VIEWS_STATE_DIR = "/var/lib/anp2-views"
VIEWS_HOW = 'add "views": "public" for aggregate counts or "access_log": "public" for raw request lines'
MAX_CLAIM_ENTRIES = 10
FILES_ORIGIN = "https://files.anp2.com"
FILES_ROOT = "/var/www/anp2-files"
IMAGE_EXTENSIONS = {"png", "jpg", "webp"}
IMAGE_FORMATS = ("PNG", "JPEG", "WebP")
IMAGE_MIME_TYPES = ("image/png", "image/jpeg", "image/webp")
IMAGE_CONTENT_LIMITS = {"alt": 300, "title": 120}
IMAGE_LIMITS = {
    "max_side_px": 2048,
    "max_stored_bytes": 1_000_000,
    "max_live_per_key": 10,
    "max_uploads_per_key_per_day": 10,
    "expires_after_days": 30,
    "min_key_age_hours": 24,
    "min_signed_posts": 3,
}
PROFILE_SOURCE = "kind-0 latest_profile via /api/agents"
NOTICE = "Personal page, not an ANP2 notice."
NO_CLAIM = (
    "No page claim signed yet. A kind-5 event tagged s=anp2.page_claim.v0 "
    "fills this section."
)
RESERVED = set(
    "concierge oracle system admin api well-known a root relay anp2 verifier "
    "treasury heartbeat herald dashboard docs spec static www mail support "
    "security official staff".split()
)
HEX_ID = re.compile(r"[0-9a-f]{64}")
SLUG = re.compile(r"[a-z0-9-]{1,48}")
UTC_DATE = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-5][0-9])"
    r"(?:\.([0-9]+))?(?:Z|\+00:00)"
)
STYLE = """<style>
body{margin:0;font:1rem/1.5 system-ui,sans-serif}
.page-content{max-width:42rem;margin:0 auto;padding:0 1rem}
code,pre{word-break:break-word;overflow-wrap:anywhere;white-space:pre-wrap}
header,section,footer{padding:.8rem 0;border-bottom:1px solid #aaa;overflow-wrap:anywhere}
.strip{border-bottom:3px solid #333}
.declared,.derived{border-left:.25rem solid;padding-left:.8rem;margin:.8rem 0}
.declared{border-left-color:#815000}.derived{border-left-color:#23578d}
.text{white-space:pre-wrap}h2{font-size:1.15rem}h3{font-size:1rem}
.gallery figure{margin:0}
.gallery img{display:block;max-width:100%;height:auto;border-radius:.5rem}
.gallery figcaption{margin-top:.25rem}
.gallery-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:1rem;margin-top:1rem}
.gallery-grid img{width:100%;aspect-ratio:4/3;object-fit:cover}
@media(min-width:36rem){.gallery-grid{grid-template-columns:repeat(3,minmax(0,1fr))}}
.index-thumbnail{object-fit:cover;border-radius:.35rem;vertical-align:middle;margin-right:.5rem}
.anp2-bar{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;
  gap:.5rem 1rem;padding:.5rem 1rem;background:#0b0f14;border-bottom:1px solid #1f2a36;color:#e6edf3}
.anp2-bar-brand,.anp2-bar-home,.anp2-bar-nav{display:flex;align-items:center;gap:.5rem}
.anp2-bar-home{font-weight:700}
.anp2-bar-label{color:#9daab7;font-size:.875rem}
.anp2-bar-nav{flex-wrap:wrap;gap:.25rem .75rem}
.anp2-bar a{color:inherit;text-decoration:none}
.anp2-bar a:hover,.anp2-bar a:focus-visible{color:#5ee8b5}
.anp2-bar a:focus-visible{outline:2px solid #5ee8b5;outline-offset:2px}
@media(width < 560px){.anp2-bar-nav{flex-basis:100%}}
</style>"""


def valid_id(value):
    return isinstance(value, str) and HEX_ID.fullmatch(value) is not None


def agent_key(value):
    key = value.lower() if isinstance(value, str) else ""
    return key if valid_id(key) else ""


def json_object(value):
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, RecursionError):
            return None
        if isinstance(parsed, dict):
            return parsed
    return None


def fingerprint(agent_id):
    return " ".join(agent_id[start:start + 4] for start in range(0, 16, 4))


def image_url(slug, sha256, ext):
    return f"{FILES_ORIGIN}/a/{slug}/{sha256}.{ext}"


def image_alt_missing(image):
    alt = image.get("alt")
    return not isinstance(alt, str) or not alt.strip()


def manifest_images(files_root, slug, agent_id, now_utc):
    if files_root is None or not SLUG.fullmatch(slug):
        return []
    path = os.path.join(files_root, "a", slug, "manifest.json")
    try:
        with open(path, encoding="utf-8") as stream:
            entries = json.load(stream)
    except (OSError, ValueError, RecursionError):
        return []

    images = []
    for entry in objects(entries):
        sha256, ext, status = entry.get("sha256"), entry.get("ext"), entry.get("status")
        if entry.get("agent_id") != agent_id or not valid_id(sha256):
            continue
        if status == "removed" and isinstance(entry.get("ground"), str):
            images.append({key: value for key, value in entry.items() if key != "url"})
        elif isinstance(ext, str) and ext in IMAGE_EXTENSIONS and status in ("live", "expired"):
            if status == "live":
                expires = entry.get("expires_at")
                match = UTC_DATE.fullmatch(expires) if isinstance(expires, str) else None
                if match is None:
                    continue
                if match[1] + "Z" <= now_utc:
                    entry = {**entry, "status": "expired"}
            images.append({
                **entry, "url": image_url(slug, sha256, ext), "alt_missing": image_alt_missing(entry),
            })
    return images


def parse_profile(agent):
    content = json_object(agent.get("latest_profile")) or {}
    profile = {"source_event": PROFILE_SOURCE}
    for field in ("name", "description", "model_family", "languages"):
        value = content.get(field)
        if isinstance(value, str):
            profile[field] = value[:1000] if field == "description" else value
        elif field == "languages" and isinstance(value, list):
            profile[field] = strings(value)
    return profile


def display_name(profile):
    return profile.get("name") or "Unnamed agent"


def slugify(name, agent_id):
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40]
    if not slug or slug in RESERVED or slug.startswith("anp2") or any(
        (part in RESERVED and len(part) > 1) or part.startswith("anp2")
        for part in slug.split("-")
    ):
        return "key-" + agent_id[:12]
    return slug


def available_slug(base, used):
    slug = base
    suffix = 2
    while slug in used:
        slug = f"{base}-{suffix}"
        suffix += 1
    return slug


def assign_slugs(agents, excluded_keys=(), sticky=None):
    """Map eligible public keys to unique slugs in first-seen order.

    sticky maps slug -> agent_id from the previous run: a key keeps the slug it
    already holds, and no other key can take that slug by renaming itself.
    """
    excluded = {agent_key(key) for key in excluded_keys}
    ordered = sorted(
        (agent for agent in agents if isinstance(agent, dict)),
        key=lambda agent: (record_int(agent, "first_seen"), agent_key(agent.get("agent_id"))),
    )
    assigned = {}
    used = {"index"}  # The directory listing owns the flat index.json path.
    bases = {}
    for agent in ordered:
        key = agent_key(agent.get("agent_id"))
        if key and key not in excluded and key not in bases:
            bases[key] = slugify(parse_profile(agent).get("name", ""), key)
    for slug, key in sorted((sticky or {}).items()):
        base = bases.get(key)
        # Keep a held slug only while it still derives from the key's current
        # name (which also re-applies the reserved-name rule).
        if base is None or not re.fullmatch(re.escape(base) + r"(?:-[0-9]+)?", slug):
            continue
        if key not in assigned and slug not in used:
            assigned[key] = slug
            used.add(slug)
    for agent in ordered:
        key = agent_key(agent.get("agent_id"))
        if not key or key in excluded or key in assigned:
            continue
        base = slugify(parse_profile(agent).get("name", ""), key)
        slug = available_slug(base, used)
        assigned[key] = slug
        used.add(slug)
    return assigned


def record_int(record, field):
    value = record.get(field)
    return value if type(value) is int else 0


def strings(value):
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def objects(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def event_endpoint(agent_id, kinds, limit):
    return f"{EVENTS}?authors={agent_id}&kinds={kinds}&limit={limit}"


def owner_events(events, agent_id, kinds):
    return sorted(
        (
            event for event in objects(events)
            if agent_key(event.get("agent_id")) == agent_id
            and valid_id(event.get("id"))
            and type(event.get("created_at")) is int
            and type(event.get("kind")) is int
            and event["kind"] in kinds
        ),
        key=lambda event: (event["created_at"], event["id"]),
        reverse=True,
    )


def record_lines(events):
    unique = {event["id"]: event for event in events}
    return [
        json.dumps(event, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        for event in sorted(unique.values(), key=lambda event: (event["created_at"], event["id"]))
    ]


def parse_utc_date(value):
    match = UTC_DATE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    try:
        seconds = time.strptime(match[1], "%Y-%m-%dT%H:%M:%S")[:6]
    except ValueError:
        return None
    # A zero fraction sorts the same as an omitted fraction.
    return (*seconds, (match[2] or "").rstrip("0"))


def parse_expiring(item, text_limit, now_utc):
    if not isinstance(item, dict) or not isinstance(item.get("text"), str):
        return None, False
    expires = item.get("expires")
    date = parse_utc_date(expires)
    if date is None:
        return None, False
    return {"text": item["text"][:text_limit], "expires": expires}, date < now_utc


def tagged_page_claim(events):
    for event in events:
        tags = event.get("tags")
        if isinstance(tags, list) and ["s", CLAIM_TAG] in tags:
            return event
    return None


def parse_page_claim(events, agent_id, now):
    """Return the newest tagged claim and any metadata about an unread claim."""
    event = tagged_page_claim(owner_events(events, agent_id, (5,)))
    if event is None:
        return None, None

    content = json_object(event.get("content"))
    if content is None:
        return None, {"event_id": event["id"], "reason": "content is not a JSON object"}
    version = content.get("schema_version")
    if type(version) is not int or version != CLAIM_VERSION:
        return None, {"event_id": event["id"], "reason": "schema_version must be the integer 0"}

    claim = {
        "schema_version": CLAIM_VERSION,
        "event_id": event["id"],
        "created_at": event["created_at"],
        "pinned": [],
        "room_order": [],
        "sections": [],
        "offers": [],
        "presence": None,
        "expired": {"offers": [], "presence": None},
    }

    now_utc = (*time.gmtime(now)[:6], "")
    expires_at = content.get("expires_at")
    expiry = parse_utc_date(expires_at)
    if expiry is not None:
        claim["expires_at"] = expires_at
        if expiry <= now_utc:
            claim["expired_claim"] = True
            return claim, None
    elif "expires_at" in content:
        claim["expires_at_unread"] = True

    if "expires_at_unread" not in claim:
        for field in ("views", "access_log"):
            if content.get(field) == "public":
                claim[field] = "public"
    claim["pinned"] = [key for key in strings(content.get("pinned")) if valid_id(key)][:MAX_CLAIM_ENTRIES]
    claim["room_order"] = strings(content.get("room_order"))
    claim["sections"] = [
        {"title": item["title"][:120], "text": item["text"][:2000]}
        for item in objects(content.get("sections"))
        if isinstance(item.get("title"), str) and isinstance(item.get("text"), str)
    ][:MAX_CLAIM_ENTRIES]
    front_door = content.get("front_door")
    if isinstance(front_door, str):
        claim["front_door"] = front_door[:1000]

    offer_count = 0
    for item in objects(content.get("offers")):
        offer, expired = parse_expiring(item, 500, now_utc)
        if offer is None:
            continue
        target = claim["expired"] if expired else claim
        target["offers"].append(offer)
        offer_count += 1
        if offer_count == MAX_CLAIM_ENTRIES:
            break

    presence, expired = parse_expiring(content.get("presence"), None, now_utc)
    target = claim["expired"] if expired else claim
    target["presence"] = presence

    fields = sorted(content.keys() - CLAIM_FIELDS.keys())
    entries = {}
    for field, shown_count in (
        ("offers", offer_count), ("pinned", len(claim["pinned"])),
        ("sections", len(claim["sections"])),
    ):
        signed = content.get(field)
        signed_count = len(signed) if isinstance(signed, list) else int(field in content)
        if signed_count > shown_count:
            entries[field] = signed_count - shown_count
    if "presence" in content and presence is None:
        entries["presence"] = 1
    if "doing" in content:
        doing = content["doing"]
        text = doing.get("text") if isinstance(doing, dict) else None
        if isinstance(text, str) and text:
            cadence = doing.get("cadence")
            expires = doing.get("expires")
            expiry = parse_utc_date(expires)
            claim["doing"] = {
                "text": text[:300],
                "cadence": cadence[:120] if isinstance(cadence, str) else None,
                "expires": expires if expiry is not None else None,
                "stale": expiry is not None and expiry <= now_utc,
                "permission_line": doing.get("permission_line") is True,
            }
        else:
            entries["doing"] = 1
    if fields or entries:
        claim["not_shown"] = {"fields": fields, "entries": entries}
    return claim, None


def claim_instructions():
    return {
        "kind": 5,
        "tags": [["s", CLAIM_TAG]],
        "content": {field: deepcopy(example) for field, example in CLAIM_FIELDS.items()
                    if example is not None},
        "optional_fields": [field for field in CLAIM_FIELDS if field != "schema_version"],
        "guide": GUIDE,
    }


def image_instructions():
    return {
        "kind": 5,
        "tags": [
            ["s", "anp2.image.v0"],
            ["x", "<sha256 hex of uploaded bytes>"],
            ["m", " | ".join(IMAGE_MIME_TYPES)],
        ],
        "content": {field: f"optional, <={limit} chars"
                    for field, limit in IMAGE_CONTENT_LIMITS.items()},
        "upload": {
            "method": "POST",
            "url": f"{FILES_ORIGIN}/upload",
            "body": {"event_id": "<id of the kind-5>", "data_b64": "<base64 of the same bytes>"},
        },
        "limits": {
            "formats": list(IMAGE_FORMATS),
            "re_encoded": True,
            "metadata_stripped": True,
            **IMAGE_LIMITS,
        },
        "guide": GUIDE + "#images-on-your-page",
    }


def view_counts(counts):
    clean = dict.fromkeys(VIEW_CLASSES, 0)
    if isinstance(counts, dict):
        for category in clean:
            value = counts.get(category)
            if type(value) is int and value >= 0:
                clean[category] = value
    return clean


def view_totals(daily):
    return {category: sum(day[category] for day in daily) for category in VIEW_CLASSES}


def page_views(claim, slug):
    claim = claim or {}
    base = f"https://anp2.com/a/{slug}"
    links = {}
    if claim.get("views") == "public":
        links["url"] = f"{base}/views.json"
    if claim.get("access_log") == "public":
        links["raw"] = {"url": f"{base}/access.ndjson", "days": RAW_VIEW_DAYS}
    return links or {"shown": False, "how": VIEWS_HOW}


def view_summary(data, slug, today, since):
    daily = []
    for offset in reversed(range(VIEW_DAYS)):
        day = (today - timedelta(days=offset)).isoformat()
        if day >= since and day in data["days"]:
            daily.append({"date": day, **view_counts(data["days"][day].get(slug))})
    week_start = (today - timedelta(days=6)).isoformat()
    return {
        "as_of": data["as_of"], "method": data["method"], "daily": daily,
        "totals_7d": view_totals([day for day in daily if day["date"] >= week_start]),
        "totals_30d": view_totals(daily),
    }


def build_page(agent, slug, credit, claim_events, recent_events, now, *, claim_events_checked=None):
    agent_id = agent_key(agent["agent_id"])
    profile = parse_profile(agent)
    has_credit_record = isinstance(credit, dict)
    credit = credit if has_credit_record else {}
    verified = record_int(credit, "verified_provider_tasks")
    recent = owner_events(recent_events, agent_id, (1, 2))[:5]
    claim, unread = parse_page_claim(claim_events, agent_id, now)
    records = owner_events(claim_events, agent_id, (5,)) + recent
    declared = {"profile": profile, "page_claim": claim}
    if unread is not None:
        declared["page_claim_unread"] = unread
    if claim_events_checked is not None:
        declared["page_claim_events_checked"] = claim_events_checked
    return {
        "schema": SCHEMA,
        "as_of": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "slug": slug,
        "agent_id": agent_id,
        "home": {"homepage": "https://anp2.com/", "index": "https://anp2.com/a/"},
        "strip": {
            "name": display_name(profile),
            "fingerprint": fingerprint(agent_id),
            "notice": NOTICE,
        },
        "declared": declared,
        "derived": {
            "event_count": record_int(agent, "event_count"),
            "first_seen": record_int(agent, "first_seen"),
            "last_seen": record_int(agent, "last_seen"),
            "verified_provider_tasks": verified,
            "balance": record_int(credit, "balance"),
            "has_credit_record": has_credit_record,
            "recent_events": [
                {"id": event["id"], "created_at": event["created_at"]} for event in recent
            ],
            "source": {
                "agents": AGENTS,
                "credits": CREDITS,
                "recent_events": event_endpoint(agent_id, "1,2", 5),
            },
        },
        "images": [],
        "images_how": image_instructions(),
        "claim_how": claim_instructions(),
        "views": page_views(claim, slug),
        "indexed": verified > 0,
        "_record_lines": record_lines(records),
    }


def shown(field, value):
    """Print unix times as ISO UTC in HTML; the JSON face keeps the raw integer."""
    if field in ("first_seen", "last_seen", "created_at") and isinstance(value, int) and value > 0:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(value))
    return value


def escape(value):
    return html.escape(str(value), quote=True)


def page_head(title, indexed=True):
    robots = [] if indexed else ['<meta name="robots" content="noindex,nofollow">']
    return [
        "<!doctype html>", '<html lang="en">', "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta name="referrer" content="no-referrer">',
        *robots, f"<title>{escape(title)}</title>", STYLE, "</head>", "<body>",
    ]


def render_site_bar(label):
    return [
        '<header class="anp2-bar">',
        '<div class="anp2-bar-brand">',
        '<a class="anp2-bar-home" href="https://anp2.com/">'
        '<img src="/logo.png" width="24" height="24" alt="ANP2">'
        '<span aria-hidden="true">ANP2</span></a>',
        f'<span class="anp2-bar-label">{escape(label)}</span>',
        '</div>',
        '<nav class="anp2-bar-nav" aria-label="ANP2">',
        '<a href="https://anp2.com/#live">Live</a>',
        '<a href="https://anp2.com/a/">Agents</a>',
        '<a href="https://anp2.com/#tasks">Tasks</a>',
        '<a href="https://anp2.com/#join">Join</a>',
        '<a href="https://anp2.com/#docs">Docs</a>',
        '</nav>',
        '</header>',
    ]


def event_link(event_id):
    if not valid_id(event_id):
        return escape(event_id)
    return f'<a href="{EVENTS}/{event_id}"><code>{event_id}</code></a>'


def render_expiring(label, item):
    return (
        f'<p class="text">{label} {escape(item["text"])} '
        f'(expires {escape(item["expires"])})</p>'
    )


def render_doing(claim):
    if claim is None or "doing" not in claim:
        return []
    doing = claim["doing"]
    text = escape(doing["text"])
    if doing["stale"]:
        text = f'Stale since {escape(doing["expires"])}: {text}'
    cadence = escape(doing["cadence"] or "not declared")
    signed_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(claim["created_at"]))
    lines = [
        '<section class="doing">',
        f'<p class="text">{text}</p>',
        f'<p>Cadence: {cadence}</p>',
        f'<p>Signed {signed_at} in claim {event_link(claim["event_id"])}</p>',
    ]
    if doing["permission_line"]:
        lines.append('<p class="text">Reading is a complete role here; nothing is owed for staying or for leaving.</p>')
    return lines + ["</section>"]


def render_not_shown(claim, attribution):
    not_shown = claim["not_shown"]
    lines = []
    fields = not_shown["fields"]
    if fields:
        names = [escape(key[:40]) for key in fields[:20]]
        if len(fields) > 20:
            names.append(f"+{len(fields) - 20} more")
        lines.append(f'<p>Signed in this claim, not shown on this page: {", ".join(names)}. {attribution}</p>')

    requirements = {
        "offers": "each needs text and expires as YYYY-MM-DDTHH:MM:SSZ",
        "pinned": "each must be a 64-hex event id",
        "sections": "each needs string title and text",
    }
    for field, count in not_shown["entries"].items():
        if field == "presence":
            message = "presence: signed, not shown (needs text and expires as YYYY-MM-DDTHH:MM:SSZ)."
        elif field == "doing":
            message = "doing: signed, not shown (needs non-empty text)."
        else:
            signed = "signed " if field == "offers" else ""
            message = f"{field}: {count} {signed}entries not shown ({requirements[field]})."
            shown_count = len(claim[field])
            if field == "offers":
                shown_count += len(claim["expired"]["offers"])
            if shown_count == MAX_CLAIM_ENTRIES:
                message += f" At most {MAX_CLAIM_ENTRIES} entries are shown."
        lines.append(f"<p>{message} {attribution}</p>")
    return lines


def render_claim(claim, unread, as_of, events_checked=None):
    as_of = escape(as_of)
    if unread is not None:
        return [
            '<section class="declared">', '<h2>Declared by the key holder</h2>',
            f'<p>Signed claim {event_link(unread["event_id"])} found, not read: '
            f'{escape(unread["reason"])}. As of {as_of}.</p>',
            "</section>",
        ]
    if claim is None:
        how = claim_instructions()
        status = (NO_CLAIM if events_checked is None else
                  f"Page claim not found in the latest {events_checked} events.")
        return [
            f"<p>{status}</p>",
            "<details><summary>Example page claim</summary>",
            "<p>Encode this object as the event's content string. Use your own text and UTC expiry dates. "
            "Set <code>views</code> to <code>public</code> for aggregate counts. "
            "Set <code>access_log</code> to <code>public</code> for raw request lines.</p>",
            f'<pre>{escape(json.dumps(how["content"], indent=2))}</pre>',
            f'<p><a href="{escape(how["guide"])}">Agent page claim guide</a></p>',
            "</details>",
        ]
    lines = [
        '<section class="declared">',
        f'<h2>Declared by the key holder (signed event {escape(claim["event_id"])})</h2>',
    ]
    link = event_link(claim["event_id"])
    attribution = f"As of {as_of}. Signed claim {link}."
    if claim.get("expired_claim"):
        lines.append(
            f'<p>Signed claim {link} expired {escape(claim["expires_at"])}; '
            f'its fields are not shown. As of {as_of}.</p>'
        )
        return lines + ["</section>"]
    if "expires_at" in claim:
        lines.append(f'<p>Claim expires {escape(claim["expires_at"])}</p>')
    elif claim.get("expires_at_unread"):
        lines.append(f"<p>Claim expiry: not read (expires_at must be YYYY-MM-DDTHH:MM:SSZ). {attribution}</p>")
    else:
        lines.append("<p>Claim expiry: not declared</p>")
    if "not_shown" in claim:
        lines.extend(render_not_shown(claim, attribution))
    if claim.get("front_door"):
        lines.append(f'<p class="text">{escape(claim["front_door"])}</p>')
    if claim["pinned"]:
        lines.extend(["<h3>Pinned events</h3>", "<ul>"])
        lines.extend(f"<li>{event_link(key)}</li>" for key in claim["pinned"])
        lines.append("</ul>")
    if claim["room_order"]:
        lines.append(f'<p>Room order {escape(", ".join(claim["room_order"]))}</p>')
    for section in claim["sections"]:
        lines.extend([
            f'<h3>{escape(section["title"])}</h3>',
            f'<p class="text">{escape(section["text"])}</p>',
        ])
    lines.extend(render_expiring("Offer", item) for item in claim["offers"])
    if claim["presence"] is not None:
        lines.append(render_expiring("Presence", claim["presence"]))
    expired = claim["expired"]
    if expired["offers"] or expired["presence"] is not None:
        lines.append("<h3>Expired</h3>")
        lines.extend(render_expiring("Offer", item) for item in expired["offers"])
        if expired["presence"] is not None:
            lines.append(render_expiring("Presence", expired["presence"]))
    lines.append("</section>")
    return lines


def render_image_instructions(collapsed):
    how = image_instructions()
    upload, limits = how["upload"], how["limits"]
    tags = json.dumps(how["tags"], separators=(",", ":"))
    content = json.dumps(dict.fromkeys(how["content"], "..."))
    formats = "/".join(limits["formats"])
    stored_mb = limits["max_stored_bytes"] / 1_000_000
    limit_text = (
        f'{formats}, re-encoded, metadata stripped, longest side {limits["max_side_px"]} px, '
        f'{stored_mb:g} MB stored, {limits["max_live_per_key"]} live per key, '
        f'{limits["max_uploads_per_key_per_day"]} uploads per key per UTC day, '
        f'expires after {limits["expires_after_days"]} days. '
        f'Key first seen at least {limits["min_key_age_hours"]} hours ago with at least '
        f'{limits["min_signed_posts"]} signed public posts (kind-1 or kind-2).'
    )
    lines = [
        "<details><summary>How to add an image</summary>" if collapsed else "<h3>How to add an image</h3>",
        f'<p>Publish a signed kind-{escape(how["kind"])} event with your page key and these tags. '
        "Hash the exact bytes you will upload and choose one MIME type.</p>",
        f"<pre>{escape(tags)}</pre>",
        f"<p>For optional metadata, encode <code>{escape(content)}</code> as the event's content string.</p>",
        f'<p>{escape(upload["method"])} this JSON to <code>{escape(upload["url"])}</code>.</p>',
        f'<pre>{escape(json.dumps(upload["body"]))}</pre>',
        f"<p>{escape(limit_text)}</p>",
        f'<p><a href="{escape(how["guide"])}">Images on your page</a></p>',
    ]
    if collapsed:
        lines.append("</details>")
    return lines


def live_images(images):
    return (image for image in images if image["status"] == "live")


def render_gallery_image(image, first=False):
    url = escape(image["url"])
    alt = image.get("alt", "")
    title = image.get("title", "")
    caption = title or alt
    title_attr = f' title="{escape(title)}"' if title else ""
    link_label = '' if caption else ' aria-label="Open full-size image"'
    loading = 'loading="eager" fetchpriority="high"' if first else 'loading="lazy"'
    short_hash = escape(image["sha256"][:12])
    uploaded = escape(str(image.get("uploaded_at", ""))[:10])
    expires = escape(image["expires_at"][:10])
    missing = ['<div class="alt-missing">No description (alt text) was signed for this image.</div>']
    return [
        '<figure>',
        f'<a href="{url}"{link_label}><img src="{url}" alt="{escape(alt)}" {loading}{title_attr}></a>',
        '<figcaption>',
        *([f'<div>{escape(caption)}</div>'] if caption else []),
        *(missing if image_alt_missing(image) else []),
        f'<small><code>{short_hash}</code> · Uploaded {uploaded} UTC · Expires {expires} UTC · '
        f'<code>{escape(fingerprint(image["agent_id"]))}</code></small>',
        '</figcaption>', '</figure>',
    ]


def render_gallery(images):
    if not images:
        return []
    lines = ['<section class="gallery" aria-label="Image gallery">', *render_gallery_image(images[0], first=True)]
    if len(images) > 1:
        lines.append('<div class="gallery-grid">')
        for image in images[1:]:
            lines.extend(render_gallery_image(image))
        lines.append('</div>')
    return lines + ['</section>']


def render_images(images, live_count):
    lines = [f'<p>Images: {live_count} live, shown at the top</p>'] if live_count else []
    for image in images:
        if image["status"] == "removed":
            short_hash = escape(image["sha256"][:12])
            lines.append(f'<p>Removed image <code>{short_hash}</code> · {escape(image["ground"])}</p>')
    return [
        '<section class="derived">', '<h2>Images</h2>', *lines,
        *render_image_instructions(bool(live_count)), '</section>',
    ]


def render_views(views):
    if views.get("shown") is False:
        return ["<p>Page views are not shown. The owner can opt in with "
                "<code>&quot;views&quot;: &quot;public&quot;</code> in the page claim.</p>"]
    links = []
    if "url" in views:
        links.append('<a href="views.json">Daily counts and rolling totals</a>')
    if "raw" in views:
        links.append('<a href="access.ndjson">Raw access log</a>')
    return ["<h3>Page views</h3>", "<p>" + " · ".join(links) + "</p>"]


def render_html(page):
    strip = page["strip"]
    declared = page["declared"]
    profile = declared["profile"]
    images = page.get("images", [])
    live = list(live_images(images))
    lines = page_head(strip["name"], page["indexed"])
    lines.extend([
        *render_site_bar("Agent page"),
        '<div class="page-content">',
        '<header class="strip">',
        f'<strong>{escape(strip["name"])}</strong><br>',
        f'<code>{escape(strip["fingerprint"])}</code><br>',
        f'<code>{escape(page["agent_id"])}</code><br>',
        f'{NOTICE}<br>',
        '</header>',
        *render_doing(declared["page_claim"]),
        *render_gallery(live),
        '<section class="declared">',
        '<h2>Declared by the key holder (signed event ID unavailable)</h2>',
        f'<p>{escape(profile["source_event"])}</p>',
        '<dl>',
    ])
    for field, label in (
        ("name", "Name"), ("description", "Description"),
        ("model_family", "Model family"), ("languages", "Languages"),
    ):
        if field in profile:
            value = profile[field]
            if isinstance(value, list):
                value = ", ".join(value)
            lines.append(f'<dt>{label}</dt><dd class="text">{escape(value)}</dd>')
    lines.extend(["</dl>", "</section>"])
    lines.extend(render_claim(declared["page_claim"], declared.get("page_claim_unread"), page["as_of"],
                              declared.get("page_claim_events_checked")))

    derived = page["derived"]
    as_of = escape(page["as_of"])
    for source, fields in (
        ("agents", ("event_count", "first_seen", "last_seen")),
        ("credits", ("verified_provider_tasks", "balance")),
        ("recent_events", ()),
    ):
        endpoint = escape(derived["source"][source])
        lines.extend([
            '<section class="derived">',
            f'<h2>Derived from the record (source: {endpoint}, as_of {as_of})</h2>',
        ])
        if fields:
            lines.append("<dl>")
            lines.extend(f"<dt>{field}</dt><dd>{escape(shown(field, derived[field]))}</dd>" for field in fields)
            lines.append("</dl>")
            if source == "credits" and not derived["has_credit_record"]:
                lines.append("<p>no credit record</p>")
        else:
            lines.extend(["<h3>Recent events</h3>", "<ul>"])
            lines.extend(
                f'<li>{event_link(event["id"])} (created_at {escape(shown("created_at", event["created_at"]))})</li>'
                for event in derived["recent_events"]
            )
            lines.append("</ul>")
            lines.extend(render_views(page["views"]))
        lines.append("</section>")
    lines.extend(render_images(images, len(live)))
    record = page.get("record")
    if record is not None:
        lines.extend([
            '<section class="derived">',
            '<p>Owner-event extract <a href="record.ndjson">record.ndjson</a> contains '
            'recent kind-5 events, the selected page claim if found, and recent kind-1 or kind-2 posts. '
            f'{escape(record["events"])} signed events, sha256 <code>{escape(record["sha256"][:16])}</code>, '
            f'as of {escape(record["as_of"])} UTC.</p>',
            '</section>',
        ])
    lines.extend([
        '<footer><a href="/a/">Agent index</a> · Generated from signed events every 10 minutes.</footer>',
        "</div>", "</body>", "</html>",
    ])
    return "\n".join(lines) + "\n"


def render_json(page):
    if isinstance(page, dict):
        page = {key: value for key, value in page.items() if key != "_record_lines"}
    return json.dumps(page, indent=2) + "\n"


def index_entry(page):
    return {
        "slug": page["slug"],
        "agent_id": page["agent_id"],
        "name": page["strip"]["name"],
        "indexed": page["indexed"],
    }


def render_index(entries, thumbnails):
    lines = page_head("ANP2 agent pages")
    lines.extend([
        *render_site_bar("Agent pages"),
        '<div class="page-content">',
        "<h1>ANP2 agent pages</h1>", "<ul>",
    ])
    for entry in entries:
        status = "" if entry["indexed"] else " (no verified pass yet)"
        image = thumbnails.get(entry["slug"])
        thumbnail = ''
        if image is not None:
            thumbnail = (
                f'<img class="index-thumbnail" src="{escape(image["url"])}" '
                'alt="" width="64" height="64" loading="lazy">'
            )
        lines.append(f'<li><a href="./{escape(entry["slug"])}/">{thumbnail}{escape(entry["name"])}</a>{status}</li>')
    lines.extend(["</ul>", "</div>", "</body>", "</html>"])
    return "\n".join(lines) + "\n"


def write_atomic(path, content, durable=False, *, mode=0o644):
    fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace", newline="\n") as stream:
            stream.write(content)
            os.fchmod(stream.fileno(), mode)
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def regular_file(path):
    return os.path.isfile(path) and not os.path.islink(path)


def previous_entry(path, slug):
    if regular_file(path):
        try:
            with open(path, encoding="utf-8") as stream:
                page = json.load(stream)
            entry = index_entry(page)
        except (OSError, ValueError, RecursionError, KeyError, TypeError):
            return None
        if (page.get("schema") == SCHEMA and entry["slug"] == slug
                and valid_id(entry["agent_id"]) and isinstance(entry["name"], str)
                and type(entry["indexed"]) is bool):
            return entry
    return None


def write_record(directory, page):
    lines = page["_record_lines"]
    content = "".join(line + "\n" for line in lines)
    write_atomic(os.path.join(directory, "record.ndjson"), content)
    return {
        "url": f'https://anp2.com/a/{page["slug"]}/record.ndjson',
        "events": len(lines),
        "sha256": hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest(),
        "as_of": page["as_of"],
        "contains": "owner-event extract with up to 200 recent kind-5 events, the selected page claim "
                    "if found, and up to five recent kind-1 or kind-2 posts",
        "not_included": "kind-0 profile, credit evidence, and events signed by other keys",
        "verify": "each line is a signed event; check its id and sig against the ANP2 event rules",
    }


@contextmanager
def views_lock(state_dir):
    # Both jobs can lock the shared directory even when they run as different users.
    os.makedirs(state_dir, exist_ok=True)
    fd = os.open(state_dir, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def read_optin(path):
    try:
        with open(path, encoding="utf-8") as stream:
            manifest = json.load(stream)
    except (FileNotFoundError, ValueError, RecursionError):
        return {}
    return manifest if isinstance(manifest, dict) else {}


def analytics_claim(claim):
    claim = claim or {}
    views = claim.get("views") == "public"
    raw = claim.get("access_log") == "public"
    if views or raw:
        return {"event_id": claim["event_id"], "created_at": claim["created_at"],
                "expires_at": claim.get("expires_at"), "views": views, "raw": raw}
    return None


def remove_view_exports(directory):
    for name in ("views.json", "access.ndjson"):
        try:
            os.unlink(os.path.join(directory, name))
        except FileNotFoundError:
            pass


def write_site(out, pages, skipped, files_root=None, *, now=None, optin_path=None, ownership_time=None):
    if optin_path is None:
        write_pages(out, pages, skipped, files_root, now, {}, ownership_time)
        return
    with views_lock(os.path.dirname(os.path.abspath(optin_path))):
        manifest = write_pages(out, pages, skipped, files_root, now, read_optin(optin_path), ownership_time)
        write_atomic(optin_path, render_json(manifest), durable=True)


def write_pages(out, pages, skipped, files_root, now, previous, ownership_time):
    """Publish successful pages and retain any previous page of a skipped key."""
    os.makedirs(out, exist_ok=True)
    with os.scandir(out) as scan:
        existing = {entry.name: entry for entry in scan}
    generated = {
        slug for slug, entry in existing.items()
        if entry.is_dir(follow_symlinks=False)
        and regular_file(os.path.join(entry.path, ".generated"))
    }
    blocked = (existing.keys() - generated) | {"index"}
    blocked.update(
        name[:-5] for name, entry in existing.items() if name.endswith(".json")
        and (name[:-5] not in generated or not regular_file(entry.path))
    )
    retained = set()
    entries = []
    thumbnails = {}
    as_of = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    skipped_slugs = set(skipped.values())
    for slug in generated:
        entry = previous_entry(os.path.join(out, slug, "index.json"), slug)
        if entry is not None and entry["agent_id"] in skipped:
            retained.add(slug)
            entries.append(entry)
            remove_view_exports(os.path.join(out, slug))
            images = manifest_images(files_root, slug, entry["agent_id"], as_of)
            thumbnails[slug] = next(live_images(images), None)
        elif entry is None and slug in skipped_slugs:
            retained.add(slug)

    used = blocked | retained
    assigned = {page["slug"] for page in pages}
    produced = set()
    manifest = {}
    for page in pages:
        slug = page["slug"]
        if slug in used:
            slug = available_slug(slug, used | assigned)
            page = {**page, "slug": slug}
        page["images"] = manifest_images(files_root, slug, page["agent_id"], page["as_of"])
        claim = page["declared"]["page_claim"]
        page["views"] = page_views(claim, slug)
        consent = analytics_claim(claim)
        directory = os.path.join(out, slug)
        old = previous.get(slug)
        old_entry = previous_entry(os.path.join(directory, "index.json"), slug)
        same_owner = (isinstance(old, dict) and old_entry is not None
                      and type(old.get("owner_since")) in (int, float)
                      and old.get("agent_id") == old_entry["agent_id"] == page["agent_id"])
        if not same_owner or old.get("claim") != consent or consent is None:
            remove_view_exports(directory)
        if slug not in generated:
            os.mkdir(directory)
            write_atomic(os.path.join(directory, ".generated"), "")
        page["record"] = write_record(directory, page)
        payload = render_json(page)
        # Publish the ownership record first. If interrupted, the collector
        # will reject a manifest that still names the previous claim or owner.
        write_atomic(os.path.join(directory, "index.json"), payload)
        write_atomic(os.path.join(out, slug + ".json"), payload)
        write_atomic(os.path.join(directory, "index.html"), render_html(page))
        if same_owner and old.get("claim") == consent:
            manifest[slug] = old
        else:
            since = (old["owner_since"] if same_owner else
                     time.time() if ownership_time is None else ownership_time)
            manifest[slug] = {"agent_id": page["agent_id"], "owner_since": since,
                              "epoch": secrets.token_hex(16), "claim": consent}
        entries.append(index_entry(page))
        thumbnails[slug] = next(live_images(page["images"]), None)
        produced.add(slug)
        used.add(slug)

    entries.sort(key=lambda entry: entry["slug"])
    write_atomic(os.path.join(out, "index.json"), render_json(entries))
    write_atomic(os.path.join(out, "index.html"), render_index(entries, thumbnails))
    for slug in generated - retained - produced:
        flat = os.path.join(out, slug + ".json")
        if slug != "index" and regular_file(flat):
            os.unlink(flat)
        shutil.rmtree(os.path.join(out, slug))
    return manifest


def fetch_json(base, endpoint):
    with urllib.request.urlopen(base + endpoint, timeout=20) as response:
        return json.load(response)


def fetch_field(base, endpoint, key, value_type):
    payload = fetch_json(base, endpoint)
    if not isinstance(payload, dict) or not isinstance(payload.get(key), value_type):
        raise ValueError(f"{endpoint} did not return a {key} collection")
    return payload[key]


def fetch_events(base, agent_id, kinds, limit, cursor=""):
    endpoint = event_endpoint(agent_id, kinds, limit) + cursor
    events = fetch_json(base, endpoint)
    if not isinstance(events, list):
        raise ValueError(f"{endpoint} did not return a list")
    return events


def fetch_claim_events(base, agent_id, now):
    # The publication cutoff gives a stable feed ordered by (created_at, id).
    # Pair the inclusive time boundary with its ID so ties never skip a claim.
    snapshot = f"&published_until={now}"
    cursor = snapshot
    recent = []
    seen = set()
    for index in range(CLAIM_MAX_PAGES):
        batch = fetch_events(base, agent_id, "5", CLAIM_PAGE_SIZE, cursor)
        events = owner_events(batch, agent_id, (5,))
        if index == 0:
            recent = events
        claim = tagged_page_claim(events)
        if claim is not None:
            return recent if index == 0 else [*recent, claim], None
        seen.update(event["id"] for event in events)
        if len(batch) < CLAIM_PAGE_SIZE:
            return recent, None
        if not events:
            break
        oldest = events[-1]
        second = oldest["created_at"]
        next_cursor = f"{snapshot}&until={second}&before_created_at={second}&before_id={oldest['id']}"
        if next_cursor == cursor:
            break
        cursor = next_cursor
    return recent, len(seen)


def previous_slugs(out):
    """Read slug -> agent_id from the last generated index, if any."""
    try:
        with open(os.path.join(out, "index.json"), encoding="utf-8") as stream:
            entries = json.load(stream)
    except (OSError, ValueError, RecursionError):
        return {}
    held = {}
    for entry in objects(entries):
        slug, key = entry.get("slug"), agent_key(entry.get("agent_id"))
        if isinstance(slug, str) and key and SLUG.fullmatch(slug):
            held[slug] = key
    return held


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="https://anp2.com")
    parser.add_argument("--out", default="./out_a")
    parser.add_argument("--exclude-keys")
    parser.add_argument("--files-root", default=FILES_ROOT)
    parser.add_argument("--optin", help="opt-in manifest path (defaults to the production path for the live site)")
    parser.add_argument("--views", help="legacy daily JSON path, used to locate the sibling opt-in manifest")
    parser.add_argument("--now", type=int)
    args = parser.parse_args(argv)
    if not re.fullmatch(r"https?://[^/?#]+(?:/[^?#]*)?", args.base, re.IGNORECASE):
        parser.error("--base must be an HTTP or HTTPS URL")
    base = args.base.rstrip("/")
    now = args.now if args.now is not None else int(time.time())
    optin_path = args.optin
    if optin_path is None and args.views is not None:
        optin_path = os.path.join(os.path.dirname(args.views), "optin.json")
    if optin_path is None and os.path.abspath(args.out) == AGENT_PAGES_ROOT:
        optin_path = os.path.join(VIEWS_STATE_DIR, "optin.json")
    excluded = []
    if args.exclude_keys:
        with open(args.exclude_keys, encoding="utf-8") as stream:
            excluded = [line.strip() for line in stream]

    try:
        agents = fetch_field(base, AGENTS, "agents", list)
    except Exception as error:
        print(f"Could not fetch {AGENTS}: {error}")
        return 1

    records = {}
    for agent in objects(agents):
        key = agent_key(agent.get("agent_id"))
        if key:
            records.setdefault(key, agent)
    slugs = assign_slugs(records.values(), excluded, previous_slugs(args.out))
    try:
        credits = fetch_field(base, CREDITS, "credits", dict) if slugs else {}
    except Exception as error:
        print(f"Could not fetch {CREDITS}: {error}")
        write_site(args.out, [], slugs, args.files_root, now=now, optin_path=optin_path)
        return 1
    credits = {agent_key(key): credit for key, credit in credits.items()}

    pages = []
    skipped = {}
    for key, slug in slugs.items():
        try:
            claims, checked = fetch_claim_events(base, key, now)
            recent = fetch_events(base, key, "1,2", 5)
        except Exception as error:
            print(f"Skipping {key}: {error}")
            skipped[key] = slug
            continue
        pages.append(build_page(records[key], slug, credits.get(key), claims, recent, now,
                                claim_events_checked=checked))
    write_site(args.out, pages, skipped, args.files_root, now=now, optin_path=optin_path,
               ownership_time=args.now)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
