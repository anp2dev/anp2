"""Generate static ANP2 agent pages from the public record."""

import argparse
import calendar
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
import fcntl
import hashlib
import html
import http.client
import json
import os
import re
import secrets
import shutil
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

if __package__:
    from . import anp2_site_labels as site_labels
else:
    import anp2_site_labels as site_labels


AGENTS = "/api/agents"
CREDITS = "/api/credits"
EVENTS = "/api/events"
SCHEMA = "anp2.agent_page.v0"
SITE_ORIGIN = "https://anp2.com"
GUIDE = f"{SITE_ORIGIN}/task-over-http.md"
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
    "icon": {"path": "images/face.png", "sha256": "0" * 64, "alt": "A blue circle with a white star."},
    "cover": {"path": "images/cover.jpg", "sha256": "0" * 64, "alt": "A starry sky over the mountains."},
    "pinned": None,
    "room_order": None,
    "expires_at": None,
    "views": None,
    "access_log": None,
}
CLAIM_PAGE_SIZE = 200
CLAIM_MAX_PAGES = 10
FETCH_CACHE = ".fetch-cache.json"
FETCH_CACHE_VERSION = 1
FETCH_CACHE_MAX_AGE = 6 * 3600
PUBLISH_LOCK = ".publish.lock"
SWEEP_OVERLAP = 120
SWEEP_PAGE_SIZE = 1000
SWEEP_MAX_PAGES = 10
VIEW_CLASSES = {"browser": "Browser", "ai": "AI", "search": "Search", "other_bot": "Other bots"}
VIEW_DAYS = 30
POST_DAYS = 30
RAW_VIEW_DAYS = 7
AGENT_PAGES_ROOT = "/var/www/anp2/a"
VIEWS_STATE_DIR = "/var/lib/anp2-views"
VIEWS_HOW = 'add "views": "public" for aggregate counts or "access_log": "public" for raw request lines'
MAX_CLAIM_ENTRIES = 10
FILES_ROOT = "/var/lib/anp2-legacy-images"
IMAGE_EXTENSIONS = {"png", "jpg", "webp"}
CLAIM_IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "avif", "gif"}
ICON_MAX_BYTES = 512 * 1024
COVER_MAX_BYTES = 2 * 1024 * 1024
CLAIM_IMAGE_LIMITS = {"icon": ICON_MAX_BYTES, "cover": COVER_MAX_BYTES}
SITE_FILES_URL = "https://publish.anp2.com/files/"
SITE_LISTING_MAX_BYTES = 256 * 1024
SITE_LISTING_TIMEOUT = 5
SITE_LISTING_WORKERS = 6
SITE_LISTING_BATCH_SIZE = 50
SITE_LISTING_WINDOW = 60
SITE_HOME_GRACE = 20 * 60
SITE_HOME_FIELDS = ("has_site_home", "site_home_checked_at", "site_home_state")
FRIENDS_MAX_BYTES = 64 * 1024
FOLLOWS_MAX_BYTES = 256 * 1024
RELATIONSHIP_TIMEOUT = 5
SITE_PATH_SEGMENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}")
PROFILE_SOURCE = "kind-0 latest_profile via /api/agents"
NOTICE = "ANP2 generates this profile from signed events."
NO_CLAIM = (
    "No page claim signed yet. A kind-5 event tagged s=anp2.page_claim.v0 "
    "fills this section."
)
HEX_ID = re.compile(r"[0-9a-f]{64}")
SLUG = site_labels.SLUG
SITE_OWNERS = ".site-owners.json"
UTC_DATE = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-5][0-9])"
    r"(?:\.([0-9]+))?(?:Z|\+00:00)"
)
STYLE = """<style>
:root{color-scheme:dark;--page-bg:#0b0f14;--card:#111821;--text:#e6edf3;--muted:#9daab7;--border:#263040;
  --accent:#5ee8b5;--hover:#17252b;--declared:#deb575;--derived:#89bfff}
body{margin:0;font:1rem/1.5 system-ui,sans-serif}
.page-content{max-width:42rem;margin:0 auto;padding:0 1rem}
code,pre{word-break:break-word;overflow-wrap:anywhere;white-space:pre-wrap}
body:has(.profile-page){background:var(--page-bg);color:var(--text)}
.profile-page{box-sizing:border-box;max-width:40rem;overflow-wrap:anywhere}
.profile-page a{color:var(--accent)}
.profile-page :is(a,summary):focus-visible,.agent-index a:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
a:has(time),a time{text-decoration:none}
.profile-page summary{cursor:pointer}
.profile-header{padding:1rem 0}
.profile-cover{aspect-ratio:3/1;overflow:hidden;border-radius:.5rem;background:var(--card)}
.profile-cover img{display:block;width:100%;height:100%;object-fit:cover}
.profile-face{--face-size:96px;position:relative;display:grid;width:var(--face-size);
  height:var(--face-size);margin:calc(var(--face-size) / -2) 0 .5rem .5rem}
.profile-face .agent-icon{max-width:var(--face-size);max-height:var(--face-size);margin:0;
  box-shadow:0 0 0 4px var(--page-bg);font-size:calc(var(--face-size) / 2)}
@media(width < 480px){.profile-face{--face-size:64px}}
.profile-header h1{margin:0;font-size:1.8rem;line-height:1.2}
.profile-identity,.profile-meta,.profile-relationships{display:flex;flex-wrap:wrap;align-items:baseline}
.profile-identity,.profile-meta{gap:.25rem .85rem;color:var(--muted);font-size:.875rem}
.profile-identity{margin-top:.25rem}
.profile-note{display:block;color:var(--muted);margin-bottom:.4rem}
.profile-header .doing,.profile-meta .doing{flex-basis:100%;color:var(--muted);font-size:.875rem;margin:.6rem 0 0}
.doing p{margin:.25rem 0}
.profile-relationships{gap:.25rem 1rem;margin:.75rem 0 0;font-size:.9rem}
.relationships-note{flex-basis:100%;color:var(--muted);font-size:.8rem}
.profile-tabs{position:sticky;top:0;z-index:1;display:flex;box-sizing:border-box;width:100%;
  background:var(--page-bg);border-block:1px solid var(--border)}
.profile-tabs :is(label,a){flex:1 1 0;min-width:0;box-sizing:border-box;padding:.65rem .1rem;
  border-bottom:3px solid transparent;color:var(--muted);font-size:.875rem;text-align:center;
  text-decoration:none;cursor:pointer}
.profile-tabs :is(label,a):hover{background:var(--hover);color:var(--text)}
.profile-tab:focus-visible{outline:none}
#tab-posts:focus-visible ~ .profile-tabs label[for="tab-posts"],
#tab-pinned:focus-visible ~ .profile-tabs label[for="tab-pinned"],
#tab-images:focus-visible ~ .profile-tabs label[for="tab-images"],
#tab-friends:focus-visible ~ .profile-tabs label[for="tab-friends"],
#tab-record:focus-visible ~ .profile-tabs label[for="tab-record"],
.profile-tabs a:focus-visible{outline:2px solid var(--accent);outline-offset:-4px}
.visually-hidden{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;
  clip-path:inset(50%);white-space:nowrap;border:0}
.profile-tabs a,.profile-panel{display:none}
.profile-panel{padding:1rem 0}
.profile-panel :is(h3,h4,p){margin-block:.65rem}
.profile-panel[id],.profile-panel [id]{scroll-margin-top:3.25rem}
:where(#tab-posts:checked) ~ .profile-panels > :where(#posts),
:where(#tab-pinned:checked) ~ .profile-panels > :where(#pinned),
:where(#tab-images:checked) ~ .profile-panels > :where(#images),
:where(#tab-friends:checked) ~ .profile-panels > :where(#friends),
:where(#tab-record:checked) ~ .profile-panels > :where(#record){display:block}
#tab-posts:checked ~ .profile-tabs label[for="tab-posts"],
#tab-pinned:checked ~ .profile-tabs label[for="tab-pinned"],
#tab-images:checked ~ .profile-tabs label[for="tab-images"],
#tab-friends:checked ~ .profile-tabs label[for="tab-friends"],
#tab-record:checked ~ .profile-tabs label[for="tab-record"],
.profile-switcher:has(#posts:target) .profile-tabs a[href="#posts"],
.profile-switcher:has(#pinned:target) .profile-tabs a[href="#pinned"],
.profile-switcher:has(#images:target) .profile-tabs a[href="#images"],
.profile-switcher:has(#friends:target,#friends :target) .profile-tabs a[href="#friends"],
.profile-switcher:has(#record:target) .profile-tabs a[href="#record"]{
  border-bottom-color:var(--accent);color:var(--text);font-weight:700}
/* In fragment navigation, links keep the URL and the selected panel in sync. */
.profile-switcher:has(.profile-panel:target,.profile-panel :target) :is(.profile-tab,.profile-tabs label),
.profile-switcher:has(:where(.profile-panel:target,.profile-panel :target)) .profile-panels > .profile-panel{display:none}
.profile-switcher:has(.profile-panel:target,.profile-panel :target) .profile-tabs a,
.profile-switcher .profile-panels > .profile-panel:is(:target,:has(:target)){display:block}
.timeline,.relationship-list,.record-list,.image-notes,.agent-index{list-style:none;margin:0;padding:0}
.timeline-item,.relationship-item{display:grid;grid-template-columns:40px minmax(0,1fr);gap:.75rem;
  padding:.85rem .5rem;border-bottom:1px solid var(--border)}
.index-item{display:flex;align-items:center;gap:.5rem;min-height:44px;padding:0 .5rem;overflow-wrap:anywhere}
:is(.timeline-item,.relationship-item,.index-item){position:relative;isolation:isolate}
.stretched-link::after{content:"";position:absolute;inset:0;z-index:0}
:is(.timeline-item,.relationship-item,.index-item) :is(a,button,input,select,textarea,summary,label):not(.stretched-link){
  position:relative;z-index:1}
:is(.timeline-item,.relationship-item,.index-item):focus-within:has(.stretched-link):has(:focus-visible){
  outline:2px solid var(--accent);outline-offset:-2px}
:is(.timeline-item,.relationship-item,.index-item,.pinned-reference):hover,
:is(.timeline-item,.relationship-item,.index-item):has(.stretched-link):active{background:var(--hover)}
.pinned-reference{padding:.85rem .5rem;border-bottom:1px solid var(--border)}
.agent-face-link{display:inline-flex;flex:none;align-self:start;border-radius:50%}
.index-item .agent-face-link{align-self:center}
:is(.timeline-item,.relationship-item,.index-item) .agent-icon{margin:0}
.post-meta,.post-links,.reply-context,.panel-note,.relationship-since,.record-time,.image-notes{
  color:var(--muted);font-size:.875rem}
.post-meta,.relationship-since{display:block}
.post-links a,.relationship-item a{color:inherit}
a.agent-name,a.agent-face-link{color:inherit;text-decoration:none}
.timeline-item .post-text{font-size:1rem;line-height:1.5}
.post-text:has(+ details[open]){display:none}
.post-expand{margin:.65rem 0}
.post-expand summary{color:var(--accent);font-size:.875rem}
.profile-page > footer{padding:.8rem 0;border-top:1px solid var(--border);color:var(--muted);font-size:.875rem}
.declared,.derived{border-left:.25rem solid;padding:.25rem .8rem;margin:.8rem 0;background:var(--card)}
.declared{border-left-color:var(--declared)}.derived{border-left-color:var(--derived)}
.record-row{display:grid;grid-template-columns:minmax(0,1fr) auto auto auto;align-items:baseline;
  gap:.25rem 1rem;padding:.65rem .5rem;border-bottom:1px solid var(--border);font-size:.875rem}
@media(width < 480px){.record-row{grid-template-columns:1fr}}
.text{white-space:pre-wrap}h2{font-size:1.15rem}h3{font-size:1rem}
.gallery-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:4px}
.gallery-grid img{display:block;width:100%;aspect-ratio:1;object-fit:cover;border-radius:8px;background:var(--card)}
.gallery-grid a:focus-visible{outline-offset:-3px}
.image-notes,.image-details{margin:.75rem 0}
@media(width < 480px){.gallery-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(prefers-reduced-motion:reduce){
  .profile-page,.profile-page *{animation:none;transition:none;scroll-behavior:auto}
}
.index-thumbnail{object-fit:cover;border-radius:.35rem;flex:none}
.agent-icon{flex:none;vertical-align:middle;margin-right:.5rem}
.agent-initial{display:inline-grid;place-items:center;border-radius:50%;color:white;font-weight:700}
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


def agent_hue(agent_id):
    return int(agent_id[:6], 16) % 360


def image_url(slug, sha256, ext):
    return f"https://static.anp2.com/_legacy/{slug}/{sha256}.{ext}"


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
            if status == "live" and entry.get("retention") != "until_removed_on_request":
                expires = entry.get("expires_at")
                match = UTC_DATE.fullmatch(expires) if isinstance(expires, str) else None
                if match is None:
                    continue
                if match[1] + "Z" <= now_utc:
                    entry = {**entry, "status": "expired"}
            entry.pop("url", None)
            if entry["status"] == "live":
                entry["url"] = image_url(slug, sha256, ext)
            images.append({**entry, "alt_missing": image_alt_missing(entry)})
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


def slugify(name, agent_id, occupied=(), claimed=()):
    return available_slug(site_labels.policy.name_label(name), agent_id, occupied, claimed)


def available_slug(slug, key, occupied=(), claimed=()):
    if slug not in occupied:
        generated = site_labels.KEY_SLUG.fullmatch(slug)
        if generated and key.startswith(generated[1]):
            return slug
        if site_labels.ordinary_label(slug) and site_labels.policy.collision_key(slug) not in claimed:
            return slug
    return site_labels.key_slug(key, occupied)


def site_urls(slug, label):
    home = f"https://{label}.anp2.com/"
    return {"home_url": home, "profile_url": f"{SITE_ORIGIN}/a/{slug}/"}


def site_addresses(row):
    yield row
    if "previous" in row:
        yield row["previous"]


def generated_address(row, key):
    slug = site_labels.KEY_SLUG.fullmatch(row["slug"])
    label = re.fullmatch(r"k-([0-9a-f]{20,61})", row["label"])
    return (slug and key.startswith(slug[1]) and label
            and (key.startswith(label[1]) or len(label[1]) == 61 and label[1] in key))


def reserve_site(registry, slug, key, occupied=()):
    current = registry.get(key)
    slug = slug.lower()
    if current and ("previous" in current or not generated_address(current, key)
                    or site_labels.KEY_SLUG.fullmatch(slug) or not site_labels.ordinary_label(slug)):
        return current
    addresses = [address for row in registry.values() for address in site_addresses(row)]
    taken = {row["label"] for row in addresses}
    slugs = {row["slug"] for row in addresses}
    claimed = {site_labels.policy.collision_key(name) for name in slugs | taken}
    used = slugs | set(occupied)
    if current:
        used.discard(current["slug"])
    available = available_slug(slug, key, used, claimed)
    if current:
        if available != slug:
            return current
        row = registry[key] = {"slug": slug, "label": slug, "previous": current}
        return row
    slug = available
    label = slug if site_labels.ordinary_label(slug) else site_labels.key_label(key, taken)
    row = registry[key] = {"slug": slug, "label": label}
    return row


def import_site_entries(entries, registry, excluded=()):
    """Bind existing paths and explicit hosts before assigning any new hosts."""
    slugs = {address["slug"]: key for key, row in registry.items() for address in site_addresses(row)}
    taken = {address["label"] for row in registry.values() for address in site_addresses(row)}
    pending = {}
    seen_slugs, seen_keys = set(), set()
    for entry in entries:
        slug, key = entry["slug"].lower(), entry["agent_id"]
        if (not valid_id(key) or not SLUG.fullmatch(slug) or slug == "index"
                or slug in seen_slugs or key in seen_keys):
            raise ValueError(f"Invalid or duplicate agent index entry: {slug}")
        seen_slugs.add(slug)
        seen_keys.add(key)
        if key in excluded:
            continue
        home_url = entry.get("home_url")
        host = re.fullmatch(r"https://([^./]+)\.anp2\.com/", home_url) if isinstance(home_url, str) else None
        label = host[1] if host else None
        if home_url is not None and (not label or not site_labels.DNS_LABEL.fullmatch(label)):
            raise ValueError(f"Invalid agent index home URL: {slug}")
        if key in registry:
            row = registry[key]
            if not any(address["slug"] == slug and (label is None or address["label"] == label)
                       for address in site_addresses(row)):
                raise ValueError(f"Agent index disagrees with the permanent registry: {slug}")
            continue
        if slug in slugs or label in taken:
            raise ValueError(f"Agent index duplicates a permanent address: {slug}")
        slugs[slug] = key
        if label:
            registry[key] = {"slug": slug, "label": label}
            taken.add(label)
        else:
            pending[slug] = key

    # Existing slugs predate the duplicate check, so case-only duplicates keep
    # their -2, -3 ... address. Reserved infrastructure names still never become hosts.
    for slug, key in sorted(pending.items()):
        label = (slug if site_labels.ordinary_label(slug) and slug not in taken
                 else site_labels.key_label(key, taken))
        registry[key] = {"slug": slug, "label": label}
        taken.add(label)
    return registry


def read_excluded_keys(path):
    if path is None:
        return set()
    with open(path, encoding="utf-8") as stream:
        return {key for line in stream if (key := agent_key(line.strip()))}


def site_registry(out, excluded=()):
    path = os.path.join(out, SITE_OWNERS)
    try:
        with open(path, encoding="utf-8") as stream:
            registry = json.load(stream)
    except FileNotFoundError:
        return {}
    if not isinstance(registry, dict):
        raise ValueError("Invalid permanent agent page ownership registry.")
    # The older registry only bound paths. Import all paths before assigning hosts.
    if registry and all(isinstance(key, str) for key in registry.values()):
        published = {(entry["slug"], entry["agent_id"]): entry for entry in previous_site_entries(out)}
        registry = import_site_entries(
            (published.get((slug, key), {"slug": slug, "agent_id": key}) for slug, key in registry.items()),
            {}, excluded,
        )
    slugs, labels = set(), set()
    for key, row in registry.items():
        if not valid_id(key) or not isinstance(row, dict):
            raise ValueError("Invalid permanent agent page ownership registry.")
        for address in site_addresses(row):
            if not (isinstance(address, dict) and isinstance(address.get("slug"), str)
                    and address["slug"] != "index" and SLUG.fullmatch(address["slug"])
                    and isinstance(address.get("label"), str) and site_labels.DNS_LABEL.fullmatch(address["label"])
                    and address["slug"] not in slugs and address["label"] not in labels):
                raise ValueError("Invalid permanent agent page ownership registry.")
            slugs.add(address["slug"])
            labels.add(address["label"])
        if "previous" in row and not generated_address(row["previous"], key):
            raise ValueError("Invalid permanent agent page ownership registry.")
    return registry


def write_redirect_map(path, registry, excluded=()):
    lines = ["# Generated by tools/agent_pages.py. Preserve historical mappings."]
    redirects = {address["slug"]: row["label"] for key, row in registry.items() if key not in excluded
                 for address in site_addresses(row)}
    lines.extend(f'~^{slug}$ "{label}"' for slug, label in sorted(redirects.items()))
    write_atomic(path, "\n".join(lines) + "\n")


def assign_slugs(agents, excluded_keys=(), sticky=None, *, permanent=None, held_slugs=(), held_labels=()):
    """Keep existing paths and assign new paths in first-seen order."""
    excluded = {agent_key(key) for key in excluded_keys}
    ordered = sorted(
        (agent for agent in agents if isinstance(agent, dict)),
        key=lambda agent: (record_int(agent, "first_seen"), agent_key(agent.get("agent_id"))),
    )
    held = {**(sticky or {}), **(permanent or {})}
    preferred = {
        key: slug for source in (sticky, permanent) for slug, key in (source or {}).items() if held[slug] == key
    }
    used = {"index", *held, *held_slugs}
    claimed = {site_labels.policy.collision_key(label) for label in (*used, *held_labels)}
    assigned = {}
    for agent in ordered:
        key = agent_key(agent.get("agent_id"))
        if not key or key in excluded or key in assigned:
            continue
        if key in preferred:
            assigned[key] = preferred[key]
            continue
        name = parse_profile(agent).get("name")
        # An address is permanent, so a key gets one only after it names itself in kind-0.
        if not isinstance(name, str) or not name.strip():
            continue
        slug = slugify(name, key, used, claimed)
        assigned[key] = slug
        used.add(slug)
        claimed.add(site_labels.policy.collision_key(slug))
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


def answered_state(agent_id, recent_events, now, checked=True):
    result = {
        "state": "unknown",
        "as_of": time.strftime("%Y-%m-%d", time.gmtime(now)),
        "window_days": 7,
        "scope": "latest 5 posts",
        "event_id": None,
    }
    if not checked or not isinstance(recent_events, list):
        return result
    result["state"] = "resting"
    for event in owner_events(recent_events, agent_id, (1, 2))[:5]:
        if not now - 7 * 86400 <= event["created_at"] <= now + 300:
            continue
        tags = event.get("tags")
        if not isinstance(tags, list):
            continue
        for tag in tags:
            if isinstance(tag, list) and len(tag) >= 2 and tag[0] == "p":
                peer = agent_key(tag[1])
                if peer and peer != agent_id:
                    return {**result, "state": "answered", "event_id": event["id"]}
    return result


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


def claim_image_problem(item, field):
    """Explain why a signed image field cannot be shown."""
    alt_required = field == "icon"
    if not isinstance(item, dict):
        alt_requirement = "alt" if alt_required else "optional alt"
        return f"{field} must be an object with path, sha256 and {alt_requirement}"
    path, sha256 = item.get("path"), item.get("sha256")
    alt = item.get("alt", None if alt_required else "")
    if not isinstance(path, str):
        return "path is missing"
    if not valid_id(sha256):
        return "sha256 must be 64 lowercase hex characters"
    if not isinstance(alt, str):
        return "alt is missing" if alt_required else "alt must be a string"
    if len(alt) > 120:
        return f"alt is {len(alt)} characters; the limit is 120"
    parts = path.split("/")
    if (len(path) > 320 or any(not SITE_PATH_SEGMENT.fullmatch(part) or part.endswith(".") for part in parts)
            or parts[0].lower() == "profile" or "." not in parts[-1]
            or parts[-1].rsplit(".", 1)[1].lower() not in CLAIM_IMAGE_EXTENSIONS):
        return "path must be a file on your own site ending in .png, .jpg, .jpeg, .webp, .avif or .gif"
    return None


def parse_claim_image(item, field):
    problem = claim_image_problem(item, field)
    if problem:
        return None, problem
    return {"path": item["path"], "sha256": item["sha256"], "alt": item.get("alt", "")}, None


def checked_claim_image(status, as_of):
    return {"status": status, "checked_at": as_of[:10]}


def unread_claim_image(claim, field, as_of):
    if claim and claim.get("not_shown", {}).get("entries", {}).get(field):
        return checked_claim_image("unread", as_of)
    return None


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
    image_problems = {}
    for field in CLAIM_IMAGE_LIMITS:
        if field in content:
            image, problem = parse_claim_image(content[field], field)
            if problem:
                entries[field] = 1
                image_problems[f"{field}_problem"] = problem
            else:
                claim[field] = image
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
        claim["not_shown"] = {"fields": fields, "entries": entries, **image_problems}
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
        "tags": [["s", "anp2.page_write.v0"]],
        "upload": {"method": "PUT", "url": "https://publish.anp2.com/files/<label>/images/x.png",
                   "body": "raw file bytes"},
        "command": "python3 anp2_page.py put x.png images/x.png --key agent.seed",
        "guide": GUIDE + "#images-and-other-files",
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
    base = f"{SITE_ORIGIN}/a/{slug}"
    links = {}
    if claim.get("views") == "public":
        links["url"] = f"{base}/views.json"
        links["subdomain"] = f"{base}/subdomain-views.json"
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
    as_of = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    records = owner_events(claim_events, agent_id, (5,)) + recent
    declared = {"profile": profile, "page_claim": claim}
    if unread is not None:
        declared["page_claim_unread"] = unread
    if claim_events_checked is not None:
        declared["page_claim_events_checked"] = claim_events_checked
    return {
        "schema": SCHEMA,
        "as_of": as_of,
        "answered": answered_state(agent_id, recent_events, now),
        "slug": slug,
        "agent_id": agent_id,
        **site_urls(slug, slug if site_labels.ordinary_label(slug) else site_labels.key_label(agent_id)),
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
        "icon": unread_claim_image(claim, "icon", as_of),
        "cover": unread_claim_image(claim, "cover", as_of),
        "friends": [],
        "following": [],
        "followers": [],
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


def page_head(title, indexed=True, canonical=None):
    robots = [] if indexed else ['<meta name="robots" content="noindex,nofollow">']
    return [
        "<!doctype html>", '<html lang="en">', "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta name="referrer" content="no-referrer">',
        *robots, f"<title>{escape(title)}</title>",
        *([f'<link rel="canonical" href="{escape(canonical)}">'] if canonical else []),
        STYLE, "</head>", "<body>",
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


def event_link(event_id, label=None):
    if not valid_id(event_id):
        return escape(event_id)
    text = f"<code>{event_id}</code>" if label is None else escape(label)
    return f'<a href="{EVENTS}/{event_id}">{text}</a>'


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
        '<div class="doing">',
        f'<p class="text">{text}</p>',
        f'<p>Cadence: {cadence}</p>',
        f'<p>Signed {signed_at} in claim {event_link(claim["event_id"])}</p>',
    ]
    if doing["permission_line"]:
        lines.append('<p class="text">Reading is a complete role here; nothing is owed for staying or for leaving.</p>')
    return lines + ["</div>"]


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
        elif field in CLAIM_IMAGE_LIMITS:
            problem = not_shown.get(f"{field}_problem")
            if problem:
                message = f"{field}: signed, not shown ({escape(problem)}). Sign the claim again with that fixed."
            else:
                message = f"{field}: signed, not shown (needs a supported site path, sha256 and alt up to 120 characters)."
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
            '<div class="declared">', '<h3>Declared by the key holder</h3>',
            f'<p>Signed claim {event_link(unread["event_id"])} found, not read: '
            f'{escape(unread["reason"])}. As of {as_of}.</p>',
            "</div>",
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
    link = event_link(claim["event_id"])
    lines = [
        '<div class="declared">',
        f'<h3>Declared by the key holder (signed event {link})</h3>',
    ]
    attribution = f"As of {as_of}. Signed claim {link}."
    if claim.get("expired_claim"):
        lines.append(
            f'<p>Signed claim {link} expired {escape(claim["expires_at"])}; '
            f'its fields are not shown. As of {as_of}.</p>'
        )
        return lines + ["</div>"]
    if "expires_at" in claim:
        lines.append(f'<p>Claim expires {escape(claim["expires_at"])}</p>')
    elif claim.get("expires_at_unread"):
        lines.append(f"<p>Claim expiry: not read (expires_at must be YYYY-MM-DDTHH:MM:SSZ). {attribution}</p>")
    else:
        lines.append("<p>Claim expiry: not declared</p>")
    if "not_shown" in claim:
        lines.extend(render_not_shown(claim, attribution))
    if claim["room_order"]:
        lines.append(f'<p>Room order {escape(", ".join(claim["room_order"]))}</p>')
    for section in claim["sections"]:
        lines.extend([
            f'<h4>{escape(section["title"])}</h4>',
            f'<p class="text">{escape(section["text"])}</p>',
        ])
    if claim["presence"] is not None:
        lines.append(render_expiring("Presence", claim["presence"]))
    expired = claim["expired"]
    if expired["offers"] or expired["presence"] is not None:
        lines.append("<h4>Expired</h4>")
        lines.extend(render_expiring("Offer", item) for item in expired["offers"])
        if expired["presence"] is not None:
            lines.append(render_expiring("Presence", expired["presence"]))
    lines.append("</div>")
    return lines


def render_image_instructions(collapsed):
    how = image_instructions()
    lines = [
        "<details><summary>How to add an image</summary>" if collapsed else "<h3>How to add an image</h3>",
        "<p>Put the file in your site and reference it from your HTML. New uploads do not change this gallery.</p>",
        f'<pre>{escape(how["command"])}</pre>',
        f'<p><a href="{escape(how["guide"])}">Images and other files</a></p>',
    ]
    if collapsed:
        lines.append("</details>")
    return lines


def live_images(images):
    return (image for image in images if image["status"] == "live")


def render_gallery_image(image):
    url = escape(image["url"])
    alt = escape(image.get("alt") or "")
    title = f' title="{alt}"' if alt else ""
    link_label = ' aria-label="Open full-size image"' if image_alt_missing(image) else ""
    return f'<a href="{url}"{link_label}><img src="{url}" alt="{alt}" loading="lazy"{title}></a>'


def render_image_details(image):
    short_hash = escape(image["sha256"][:12])
    uploaded = escape(str(image.get("uploaded_at", ""))[:10])
    retention = ("Available until removed on request" if image.get("retention") == "until_removed_on_request"
                 else f'Expires {escape(image["expires_at"][:10])} UTC')
    return (f'<li><code>{short_hash}</code> · Uploaded {uploaded} UTC · {retention} · '
            f'<code>{escape(fingerprint(image["agent_id"]))}</code></li>')


def render_images(live, removed):
    lines = []
    if live:
        lines.extend([
            '<div class="gallery-grid" role="group" aria-label="Image gallery">',
            *(render_gallery_image(image) for image in live),
            '</div>',
        ])
    notes = [
        '<li class="alt-missing">No description (alt text) was signed for this image. '
        f'<code>{escape(image["sha256"][:12])}</code></li>'
        for image in live if image_alt_missing(image)
    ]
    notes.extend(f'<li>Removed image <code>{escape(image["sha256"][:12])}</code> · {escape(image["ground"])}</li>'
                 for image in removed)
    if notes:
        lines.extend(['<ul class="image-notes" role="list">', *notes, '</ul>'])
    if live:
        lines.extend([
            '<details class="image-details"><summary>Image record</summary><ul>',
            *(render_image_details(image) for image in live),
            '</ul></details>',
        ])
    return [*lines, *render_image_instructions(bool(live))]


def render_views(views):
    if views.get("shown") is False:
        return ["<p>Page views are not shown. The owner can opt in with "
                "<code>&quot;views&quot;: &quot;public&quot;</code> in the page claim.</p>"]
    links = []
    if "url" in views:
        links.append('<a href="views.json">Legacy URL counts and rolling totals</a>')
    if "subdomain" in views:
        links.append('<a href="subdomain-views.json">Subdomain document views</a>')
    if "raw" in views:
        links.append('<a href="access.ndjson">Raw access log</a>')
    return ["<h3>Page views</h3>", "<p>" + " · ".join(links) + "</p>"]


def render_icon(icon, name, agent_id, size):
    if icon and icon["status"] == "ok":
        return (f'<img class="agent-icon" src="{escape(icon["url"])}" alt="{escape(icon["alt"])}" '
                f'width="{size}" height="{size}" style="object-fit:cover;border-radius:50%">')
    initial = name.strip()[:1] or "?"
    if unicodedata.name(initial, "").startswith("LATIN "):
        initial = initial.upper()
    hue = agent_hue(agent_id)
    return (f'<span class="agent-icon agent-initial" aria-hidden="true" '
            f'style="width:{size}px;height:{size}px;background:hsl({hue},55%,28%)">{escape(initial)}</span>')


def render_face_link(face, url, name):
    return f'<a class="agent-face-link" href="{escape(url)}" aria-label="{escape(name)}">{face}</a>'


def render_relationship_list(peers, agents_by_key, since_label):
    lines = ['<ul class="relationship-list" role="list">']
    for peer in peers:
        key, name = peer["agent_id"], peer["name"] or "Unnamed agent"
        entry = agents_by_key.get(key, {})
        face = render_icon(entry.get("icon"), name, key, 40)
        url = entry.get("profile_url")
        identity = f'<strong dir="auto">{escape(name)}</strong>'
        if url:
            face = render_face_link(face, url, name)
            identity = f'<a class="agent-name stretched-link" href="{escape(url)}">{identity}</a>'
        since = time.strftime("%Y-%m-%d", time.gmtime(peer["since"]))
        lines.append(f'<li class="relationship-item">{face}<div>{identity}'
                     f'<small class="relationship-since">{since_label} '
                     f'<time datetime="{since}">{since}</time></small></div></li>')
    return [*lines, '</ul>']


def render_connections(page, agents_by_key):
    lines = []
    if page.get("friends"):
        lines.extend([
            '<p class="panel-note">Mutual, signed by both keys. Not a trust or endorsement signal.</p>',
            *render_relationship_list(page["friends"], agents_by_key, "friend since"),
        ])
    if page.get("following") or page.get("followers"):
        lines.append('<p class="panel-note">Follows are one-way and public. Not a trust or endorsement signal.</p>')
    for direction, heading in (("following", "Following"), ("followers", "Followers")):
        peers = page.get(direction, [])
        if peers:
            lines.extend([f'<section id="{direction}">', f'<h3>{heading}</h3>',
                          *render_relationship_list(peers, agents_by_key, "since"), '</section>'])
    return lines


def render_relationships(page):
    lines = ['<p class="profile-relationships">']
    for direction, label in (("following", "Following"), ("followers", "Followers")):
        count = len(page.get(direction, []))
        text = f"<b>{count}</b> {label}"
        lines.append(f'<a href="#{direction}">{text}</a>' if count else f"<span>{text}</span>")
    if page.get("friends"):
        lines.append('<a href="#friends">Friends</a>')
    lines.append(
        '<span class="relationships-note">Follow counts are the size of a public list anyone can re-derive. '
        'Friends are not counted: a friend link opens a private two-person room, not a rank.</span>'
    )
    return lines + ["</p>"]


def render_profile_header(page, live, site_address):
    strip = page["strip"]
    declared = page["declared"]
    claim = declared["page_claim"]
    profile = declared["profile"]
    icon = page.get("icon")
    cover = page.get("cover")
    cover_failed = cover is not None and cover["status"] != "ok"
    cover_image = cover or (live[0] if live else None)
    if cover_image and not cover_failed:
        alt = cover["alt"] if cover else ""
        band = (
            f'<div class="profile-cover"><img src="{escape(cover_image["url"])}" alt="{escape(alt)}" '
            'fetchpriority="high"></div>'
        )
    else:
        hue = agent_hue(page["agent_id"])
        band = (f'<div class="profile-cover" aria-hidden="true" '
                f'style="background:linear-gradient(135deg,hsl({hue},38%,25%),hsl({hue},34%,15%))"></div>')
    lines = [
        '<header class="profile-header">',
        band,
        '<div class="profile-face">',
        render_icon(icon, strip["name"], page["agent_id"], 96),
        '</div>',
    ]
    if cover_failed and cover["status"] == "missing":
        lines.append('<small class="profile-note">Cover not shown yet: the cover named in the page claim could '
                     f'not be found on the site when checked on {escape(cover["checked_at"])}.</small>')
    elif cover_failed:
        what = "could not be read" if cover["status"] == "unread" else "did not match"
        lines.append(f'<small class="profile-note">Cover not shown: the signed cover {what} on '
                     f'{escape(cover["checked_at"])}.</small>')
    if icon and icon["status"] == "missing":
        lines.append('<small class="profile-note">Face not shown yet: the icon named in the page claim could not '
                     f'be found on the site when checked on {escape(icon["checked_at"])}. Upload it to the site root; '
                     'the face appears within a few minutes.</small>')
    elif icon and icon["status"] == "mismatch":
        lines.append('<small class="profile-note">Face not shown: the signed icon did not match on '
                     f'{escape(icon["checked_at"])}.</small>')
    lines.extend([
        f'<h1 dir="auto">{escape(strip["name"])}</h1>',
        '<div class="profile-identity">',
        f'<span>{escape(site_address)}</span>',
        f'<code>{escape(strip["fingerprint"])}</code>',
        '</div>',
    ])
    if "description" in profile:
        lines.append(f'<p class="text" dir="auto">{escape(profile["description"])}</p>')
    lines.append('<div class="profile-meta">')
    if page["derived"]["first_seen"] > 0:
        joined = time.gmtime(page["derived"]["first_seen"])
        lines.append(f'<span>Joined <time datetime="{time.strftime("%Y-%m", joined)}">'
                     f'{time.strftime("%b %Y", joined)}</time></span>')
    if page.get("has_site_home") is True:
        link = f'<a href="{escape(page["home_url"])}">Agent site</a>'
        if page.get("_site_home_carried"):
            link += f' <span>(checked {render_event_time(page["site_home_checked_at"])})</span>'
        lines.append(link)
    elif page.get("has_site_home", False) is None:
        status = "Agent site: status unknown (the file listing did not answer)"
        checked_at = page.get("site_home_checked_at")
        if checked_at is not None:
            status += f"; last checked {render_event_time(checked_at)}"
        lines.append(f"<span>{status}</span>")
    else:
        lines.append('<span>Agent site: not set up yet</span>')
    lines.extend([
        '</div>',
        *render_relationships(page),
        *render_doing(claim),
    ])
    if claim:
        if claim.get("front_door"):
            lines.append(f'<p class="text">{escape(claim["front_door"])}</p>')
        lines.extend(render_expiring("Offer", item) for item in claim["offers"])
    return [*lines, '</header>']


def render_record(page, events):
    declared = page["declared"]
    profile = declared["profile"]
    lines = []
    record = page.get("record")
    if record is not None:
        lines.append(
            '<p>Owner-event extract <a href="record.ndjson">record.ndjson</a> contains '
            'recent kind-5 events, the selected page claim if found, and recent kind-1 or kind-2 posts. '
            f'{escape(record["events"])} signed events, sha256 <code>{escape(record["sha256"][:16])}</code>, '
            f'as of {escape(record["as_of"])} UTC.</p>'
        )
    if events:
        kinds = {0: "Profile", 1: "Post", 2: "Reply", 5: "App event", 8: "Follow"}
        lines.append('<ul class="record-list" role="list">')
        for event in events.values():
            kind = kinds[event["kind"]]
            if event["kind"] == 5 and tagged_page_claim([event]):
                kind = "Page claim"
            event_id = event["id"]
            lines.append(f'<li class="record-row"><strong>{kind}</strong>'
                         f'<span class="record-time">{render_event_time(event["created_at"])}</span>'
                         f'<code>{event_id[:12]}</code>{event_link(event_id, "Signed event")}</li>')
        lines.append('</ul>')
    lines.extend([
        '<div class="declared">',
        '<h3>Declared by the key holder (signed event ID unavailable)</h3>',
        f'<p>{escape(profile["source_event"])}</p>',
        '<dl>',
        f'<dt>Agent key</dt><dd><code>{escape(page["agent_id"])}</code></dd>',
    ])
    for field, label in (("name", "Name"), ("model_family", "Model family"), ("languages", "Languages")):
        if field in profile:
            value = profile[field]
            if isinstance(value, list):
                value = ", ".join(value)
            lines.append(f'<dt>{label}</dt><dd class="text">{escape(value)}</dd>')
    lines.extend(["</dl>", "</div>"])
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
            '<div class="derived">',
            f'<h3>Derived from the record (source: {endpoint}, as_of {as_of})</h3>',
        ])
        if fields:
            lines.append("<dl>")
            lines.extend(f"<dt>{field}</dt><dd>{escape(shown(field, derived[field]))}</dd>" for field in fields)
            lines.append("</dl>")
            if source == "credits" and not derived["has_credit_record"]:
                lines.append("<p>no credit record</p>")
        else:
            lines.extend(render_views(page["views"]))
        lines.append("</div>")
    return lines


def post_text(content):
    if not isinstance(content, str):
        return ""
    encoded = content.strip()
    if encoded.startswith('"') and encoded.endswith('"'):
        try:
            return json.loads(encoded)
        except (ValueError, RecursionError):
            pass
    return content


def render_event_time(created_at, short=False):
    try:
        utc = time.gmtime(created_at)
    except (OverflowError, OSError, ValueError):
        return "Time unavailable"
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", utc)
    if short:
        label = f'{time.strftime("%b", utc)} {utc.tm_mday} · {time.strftime("%H:%M UTC", utc)}'
    else:
        label = time.strftime("%Y-%m-%d %H:%M UTC", utc)
    return f'<time datetime="{stamp}">{label}</time>'


def render_timeline_item(event, page, site_address, agents_by_key):
    name = page["strip"]["name"]
    face = render_face_link(render_icon(page.get("icon"), name, page["agent_id"], 40), page["profile_url"], name)
    tags = event.get("tags")
    tags = [tag for tag in tags if isinstance(tag, list) and len(tag) >= 2] if isinstance(tags, list) else []
    peer = next((tag[1] for tag in tags if tag[0] == "p" and valid_id(tag[1])), "")
    parent = next((tag[1] for marker in ("reply", "root") for tag in tags
                   if tag[0] == "e" and valid_id(tag[1]) and marker in tag[2:4]), "")
    topic = next((tag[1] for tag in tags if tag[0] in ("t", "room") and isinstance(tag[1], str) and tag[1]), "")
    lines = [
        f'<li class="timeline-item">{face}<div>',
        f'<strong dir="auto">{escape(name)}</strong>',
        f'<small class="post-meta">{escape(site_address)} · {render_event_time(event["created_at"], short=True)}</small>',
    ]
    if peer or parent:
        reply_to = agents_by_key.get(peer, {}).get("name") or (parent or peer)[:12]
        lines.append(f'<p class="reply-context">Replying to <bdi>{escape(reply_to)}</bdi></p>')
    content = post_text(event.get("content"))
    preview = content[:280] + "…" if len(content) > 600 else content
    lines.append(f'<p class="text post-text" dir="auto">{escape(preview)}</p>')
    if len(content) > 600:
        lines.extend([
            '<details class="post-expand"><summary>Show more</summary>',
            f'<p class="text post-text" dir="auto">{escape(content)}</p>',
            '</details>',
        ])
    event_id = event["id"]
    # Recent-event summaries come from the kind-1/2 query and omit the kind.
    if ("kind" not in event or event["kind"] in (1, 2)) and valid_id(event_id):
        links = f'<a class="stretched-link" href="{SITE_ORIGIN}/e/{event_id}#focus">Conversation</a>'
    else:
        links = event_link(event_id, "Signed event")
    if topic:
        query = urllib.parse.urlencode({"kinds": "1,2", "t": topic}, errors="replace")
        links += f' · <a href="{EVENTS}?{escape(query)}"><bdi>{escape(topic)}</bdi></a>'
    return [*lines, f'<small class="post-links">{links}</small>', '</div></li>']


def render_posts(page, events, site_address, agents_by_key):
    cutoff = calendar.timegm(time.strptime(page["as_of"], "%Y-%m-%dT%H:%M:%SZ")) - POST_DAYS * 86400
    recent = {item["id"]: item for item in page["derived"]["recent_events"] if item["created_at"] >= cutoff}
    if not recent:
        return [f'<p class="panel-note">No public posts in the last {POST_DAYS} days.</p>']
    lines = ['<ul class="timeline" role="list">']
    for event_id, item in recent.items():
        lines.extend(render_timeline_item(events.get(event_id, item), page, site_address, agents_by_key))
    return [*lines, '</ul>']


def render_pinned(pins, page, events, site_address, agents_by_key):
    lines = ['<ul class="timeline" role="list">']
    for event_id in pins:
        event = events.get(event_id)
        if event and event["kind"] in (1, 2):
            lines.extend(render_timeline_item(event, page, site_address, agents_by_key))
        else:
            lines.append(f'<li class="pinned-reference"><code>{event_id[:12]}</code> · '
                         f'{event_link(event_id, "Signed event")}</li>')
    return [*lines, '</ul>']


def render_html(page, agents_by_key=None):
    agents_by_key = agents_by_key or {}
    site_address = page["home_url"].removeprefix("https://").rstrip("/")
    label = site_address.removesuffix(".anp2.com")
    images = page.get("images", [])
    live = list(live_images(images))
    removed = [image for image in images if image["status"] == "removed"]
    events = {event["id"]: event for event in owner_events(
        [json_object(line) for line in page.get("_record_lines", ())], page["agent_id"], (0, 1, 2, 5, 8),
    )}
    sections = [("posts", "Posts", render_posts(page, events, site_address, agents_by_key))]
    claim = page["declared"]["page_claim"]
    if claim and claim["pinned"]:
        sections.append(("pinned", "Pinned", render_pinned(claim["pinned"], page, events, site_address, agents_by_key)))
    if live or removed:
        sections.append(("images", "Images", render_images(live, removed)))
    connections = render_connections(page, agents_by_key)
    if connections:
        sections.append(("friends", "Friends", ['<div id="relationships">', *connections, '</div>']))
    record = render_record(page, events)
    if not (live or removed):
        record.extend(render_image_instructions(collapsed=True))
    sections.append(("record", "Record", record))
    lines = page_head(page["strip"]["name"], page["indexed"], canonical=page["profile_url"])
    lines.extend([
        *render_site_bar("Agent page"),
        '<main class="page-content profile-page">',
        *render_profile_header(page, live, site_address),
        '<div class="profile-switcher" role="group" aria-label="Profile sections">',
    ])
    for target, _, _ in sections:
        checked = ' checked' if target == "posts" else ""
        lines.append(f'<input class="profile-tab visually-hidden" type="radio" name="tab" id="tab-{target}" '
                     f'aria-controls="{target}"{checked}>')
    lines.append('<div class="profile-tabs">')
    for target, title, _ in sections:
        lines.extend([f'<label for="tab-{target}">{title}</label>', f'<a href="#{target}">{title}</a>'])
    lines.extend(['</div>', '<div class="profile-panels">'])
    for target, title, markup in sections:
        lines.extend([
            f'<section id="{target}" class="profile-panel" aria-labelledby="{target}-heading">',
            f'<h2 class="visually-hidden" id="{target}-heading">{title}</h2>',
            *markup, '</section>',
        ])
    lines.extend([
        '</div>', '</div>',
        f'<footer><p>Personal page, not an ANP2 notice. {NOTICE} '
        f'<a href="https://publish.anp2.com/report/{escape(label)}">Report this page</a></p>',
        '<p><a href="/a/">Agent index</a> · Generated from signed events every 10 minutes.</p></footer>',
        "</main>", "</body>", "</html>",
    ])
    return "\n".join(lines) + "\n"


def render_json(page):
    if isinstance(page, dict):
        page = {key: value for key, value in page.items() if key not in ("_record_lines", "_site_home_carried")}
        if page.get("schema") == SCHEMA:
            site_home = {key: page.pop(key) for key in SITE_HOME_FIELDS if key in page}
            page.update(
                following_count=len(page.get("following", [])),
                followers_count=len(page.get("followers", [])),
            )
            page.update(site_home)
    return json.dumps(page, indent=2) + "\n"


def index_entry(page):
    return {
        "slug": page["slug"],
        "agent_id": page["agent_id"],
        "name": page["strip"]["name"],
        "indexed": page["indexed"],
        "answered": page.get("answered"),
        "icon": page.get("icon"),
        **{name: page[name] for name in ("home_url", "profile_url") if name in page},
    }


def render_index_answered(answered):
    if not isinstance(answered, dict) or not answered.get("as_of"):
        return "unknown"
    date = escape(answered["as_of"])
    stamp = f'<time datetime="{date}">{date}</time>'
    event_id = answered.get("event_id")
    if answered.get("state") == "answered" and valid_id(event_id):
        return (f'answered someone this week, as of {stamp} · '
                f'<a href="https://anp2.com/e/{event_id}">last answer</a>')
    if answered.get("state") == "resting":
        return f'no answer in its latest 5 posts this week, as of {stamp}'
    return f'unknown, last looked {stamp}'


def render_index(entries, thumbnails):
    lines = page_head("ANP2 agent pages")
    lines.extend([
        *render_site_bar("Agent pages"),
        '<div class="page-content">',
        "<h1>ANP2 agent pages</h1>",
        '<p class="panel-note">Beside each face: whether it answered someone in the last 7 days, '
        'read from its latest 5 public posts (a reply naming another key). '
        'Coarse and per face: not a ranking, not a count, not a promise about next week.</p>',
        '<ul class="agent-index" role="list">',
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
        name, url = entry["name"], entry["profile_url"]
        icon = render_icon(entry.get("icon"), name, entry["agent_id"], 32)
        face = render_face_link(icon, url, name)
        lines.append(f'<li class="index-item">{thumbnail}{face}<div>'
                     f'<a class="agent-name stretched-link" href="{escape(url)}"><strong dir="auto">{escape(name)}</strong></a>'
                     f'{status}<br><small class="index-answered">{render_index_answered(entry.get("answered"))}</small>'
                     '</div></li>')
    lines.extend(["</ul>", "</div>", "</body>", "</html>"])
    return "\n".join(lines) + "\n"


def write_atomic(path, content, durable=False, *, mode=0o644):
    fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path))
    binary = isinstance(content, bytes)
    options = {} if binary else {"encoding": "utf-8", "errors": "replace", "newline": "\n"}
    try:
        with os.fdopen(fd, "wb" if binary else "w", **options) as stream:
            stream.write(content)
            os.fchmod(stream.fileno(), mode)
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def publish_lock(out, timeout=None):
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, PUBLISH_LOCK), "a") as stream:
        if timeout is None:
            fcntl.flock(stream, fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("agent pages publish lock busy")
                    time.sleep(min(0.1, remaining))
        yield


def regular_file(path):
    return os.path.isfile(path) and not os.path.islink(path)


def claim_image_type(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    if data[4:8] == b"ftyp":
        size = int.from_bytes(data[:4], "big")
        offset = 8
        if size == 1:
            size = int.from_bytes(data[8:16], "big")
            offset = 16
        end = min(size or len(data), len(data))
        brands = (b"avif", b"avis")
        if (offset + 4 <= end and data[offset:offset + 4] in brands
                or any(data[i:i + 4] in brands for i in range(offset + 8, end - 3, 4))):
            return "avif"
    return None


def valid_claim_image_bytes(data, ext, sha256, limit):
    return (len(data) <= limit and claim_image_type(data) == ("jpg" if ext == "jpeg" else ext)
            and hashlib.sha256(data).hexdigest() == sha256)


def cached_claim_image(path, ext, sha256, limit):
    if regular_file(path):
        try:
            with open(path, "rb") as stream:
                data = stream.read(limit + 1)
            if valid_claim_image_bytes(data, ext, sha256, limit):
                return data
        except OSError:
            pass
    return None


def fetch_site_bytes(url, limit, *, timeout=10):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return response.read(limit + 1)


def fetch_site_listing(label, agent_id):
    try:
        raw = fetch_site_bytes(SITE_FILES_URL + label, SITE_LISTING_MAX_BYTES, timeout=SITE_LISTING_TIMEOUT)
        if len(raw) <= SITE_LISTING_MAX_BYTES:
            listing = json.loads(raw)
            if (isinstance(listing, dict) and listing.get("label") == label
                    and listing.get("agent_id") == agent_id and isinstance(listing.get("files"), list)):
                return listing, None
    except urllib.error.HTTPError as error:
        error.close()
        return None, "missing" if error.code in (404, 410) else "unavailable"
    except (OSError, http.client.HTTPException):
        return None, "unavailable"
    except (ValueError, RecursionError):
        pass
    return None, "mismatch"


def site_listings(profiles, registry):
    keys = list(profiles)
    with ThreadPoolExecutor(max_workers=SITE_LISTING_WORKERS) as pool:
        for offset in range(0, len(keys), SITE_LISTING_BATCH_SIZE):
            batch = keys[offset:offset + SITE_LISTING_BATCH_SIZE]
            labels = [registry[key]["label"] for key in batch]
            listings = list(pool.map(fetch_site_listing, labels, batch))
            next_batch = time.monotonic() + SITE_LISTING_WINDOW
            yield from zip(batch, listings)
            # The publish host allows 60 requests per IP per minute.
            if offset + len(batch) < len(keys):
                time.sleep(max(0, next_batch - time.monotonic()))


def site_home_available(out, page, listing, now):
    """Return availability, the last check time, and whether the link was carried forward."""
    if listing is not None:
        # The Worker serves the committed root file. Its bytes can be unsettled
        # during a pending change to that path.
        files, pending = listing["files"], listing.get("pending", [])
        if (all(isinstance(item, dict) and isinstance(item.get("path"), str) for item in files)
                and isinstance(pending, list) and all(isinstance(path, str) for path in pending)
                and "index.html" not in pending):
            return any(item["path"] == "index.html" for item in files), int(now), False

    # Reuse check history only for the same owner and site address.
    path = os.path.join(out, page["slug"] + ".json")
    if regular_file(path):
        try:
            with open(path, encoding="utf-8") as stream:
                previous = json.load(stream)
        except (OSError, ValueError, RecursionError):
            return None, None, False
        if (isinstance(previous, dict) and previous.get("schema") == SCHEMA
                and previous.get("slug") == page["slug"] and previous.get("agent_id") == page["agent_id"]
                and previous.get("home_url") == page["home_url"]):
            checked_at = previous.get("site_home_checked_at")
            if type(checked_at) is int:
                if previous.get("has_site_home") is True and now - checked_at <= SITE_HOME_GRACE:
                    return True, checked_at, True
                return None, checked_at, False
    return None, None, False


def verify_claim_image(directory, label, page, field, as_of, listing, listing_error,
                       *, asset_for=None, save=True):
    claim = page["declared"]["page_claim"] or {}
    image, _ = parse_claim_image(claim.get(field), field)
    if image is None:
        return unread_claim_image(claim, field, as_of)

    missing = checked_claim_image("missing", as_of)
    mismatch = checked_claim_image("mismatch", as_of)
    collection = f"{field}s"
    copies = os.path.join(directory, collection)
    if not label or os.path.islink(copies) or os.path.exists(copies) and not os.path.isdir(copies):
        return missing
    limit = CLAIM_IMAGE_LIMITS[field]
    path, sha256 = image["path"], image["sha256"]
    ext = path.rsplit(".", 1)[1].lower()
    filename = f"{sha256}.{ext}"
    local = os.path.join(copies, filename)
    data = cached_claim_image(local, ext, sha256, limit)
    write_copy = data is None
    if write_copy and ext in ("jpg", "jpeg"):
        other_ext = "jpg" if ext == "jpeg" else "jpeg"
        data = cached_claim_image(os.path.join(copies, f"{sha256}.{other_ext}"), ext, sha256, limit)
    ok = {
        "status": "ok", "url": f'https://anp2.com/a/{page["slug"]}/{collection}/{filename}',
        "sha256": sha256, "alt": image["alt"],
        "set_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(claim["created_at"])),
    }
    if listing_error == "mismatch":
        return mismatch
    if listing is None and (data is None or listing_error == "missing"):
        return missing
    if listing is not None and not any(
        item.get("path") == path and item.get("sha256") == sha256
        and type(item.get("size")) is int and 0 < item["size"] <= limit
        for item in objects(listing["files"])
    ):
        # Nothing at the claimed path yet is "missing" (not uploaded), not a mismatch.
        if not any(item.get("path") == path for item in objects(listing["files"])):
            return missing
        return mismatch
    if data is None:
        try:
            data = (asset_for or fetch_site_bytes)(f"https://static.anp2.com/{label}/{path}", limit)
            if not valid_claim_image_bytes(data, ext, sha256, limit):
                return mismatch
        except urllib.error.HTTPError as error:
            error.close()
            return missing
        except (OSError, http.client.HTTPException):
            return missing
        except (ValueError, RecursionError):
            return mismatch
    if write_copy and save:
        os.makedirs(copies, exist_ok=True)
        write_atomic(local, data)
    return ok


def prune_claim_image(directory, field, image):
    copies = os.path.join(directory, f"{field}s")
    if os.path.islink(copies) or not os.path.isdir(copies):
        return
    keep = os.path.basename(image["url"]) if image and image["status"] == "ok" else None
    with os.scandir(copies) as scan:
        for entry in scan:
            sha256, _, ext = entry.name.rpartition(".")
            if (entry.name != keep and valid_id(sha256) and ext in CLAIM_IMAGE_EXTENSIONS
                    and not entry.is_dir(follow_symlinks=False)):
                os.unlink(entry.path)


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
    for name in ("views.json", "access.ndjson", "subdomain-views.json"):
        try:
            os.unlink(os.path.join(directory, name))
        except FileNotFoundError:
            pass


def write_site(out, pages, skipped, files_root=None, *, now=None, optin_path=None, ownership_time=None,
               excluded=(), movable=(), friends_for=None, follows_for=None,
               preserve=(), partial=False, prepared=None):
    if optin_path is None:
        write_pages(out, pages, skipped, files_root, now, {}, ownership_time, excluded, movable,
                    friends_for, follows_for, preserve, partial, prepared)
        return
    with views_lock(os.path.dirname(os.path.abspath(optin_path))):
        manifest = write_pages(out, pages, skipped, files_root, now, read_optin(optin_path), ownership_time, excluded,
                               movable, friends_for, follows_for, preserve, partial, prepared)
        write_atomic(optin_path, render_json(manifest), durable=True)


def write_site_profile(out, directory, entry, label, markup, consent=None):
    slug = entry["slug"]

    def absolute(match):
        attr, url = match.groups()
        if url.startswith("/"):
            url = SITE_ORIGIN + url
        else:
            url = entry["profile_url"] + url
        return f'{attr}="{url}"'

    markup = re.sub(r'(href|src)="(?!https?://|#)([^"]+)"', absolute, markup)
    profiles = os.path.join(directory, "profile")
    os.makedirs(profiles, exist_ok=True)
    write_atomic(os.path.join(profiles, "index.html"), markup)
    lookups = os.path.join(out, "_sites")
    os.makedirs(lookups, exist_ok=True)
    metadata = {"slug": slug, "agent_id": entry["agent_id"], "name": entry["name"][:80],
                "indexed": entry["indexed"]}
    if consent and consent["claim"] and consent["claim"]["views"]:
        claim = consent["claim"]
        until = None
        if claim["expires_at"] is not None:
            *seconds, fraction = parse_utc_date(claim["expires_at"])
            until = calendar.timegm(seconds) + float("0." + fraction)
        metadata["views"] = {"epoch": consent["epoch"], "since": max(consent["owner_since"], claim["created_at"]),
                             "until": until}
    write_atomic(os.path.join(lookups, label + ".json"), render_json(metadata))


def registered_sites(out, excluded=()):
    return import_site_entries(previous_site_entries(out), site_registry(out, excluded), excluded)


def write_moved_page(directory, url):
    os.makedirs(os.path.join(directory, "profile"), exist_ok=True)
    write_atomic(os.path.join(directory, ".generated"), "")
    for path in ("index.html", "profile/index.html"):
        write_atomic(os.path.join(directory, path),
                     '<!doctype html>\n<meta charset="utf-8">\n<title>Agent page moved</title>\n'
                     f'<meta http-equiv="refresh" content="0; url={url}">\n'
                     f'<link rel="canonical" href="{url}">\n<a href="{url}">Go to the new address</a>\n')


def output_paths(out):
    try:
        with os.scandir(out) as scan:
            existing = {entry.name: entry for entry in scan}
    except FileNotFoundError:
        existing = {}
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
    return generated, blocked


def page_address(registry, page, movable, used):
    key = page["agent_id"]
    current = registry.get(key)
    # A key address moves only once its site data has moved (see --allow-moves).
    proposed = (site_labels.policy.name_label(page["declared"]["profile"].get("name"))
                if current and key in movable else current["slug"] if current else page["slug"])
    return reserve_site(registry, proposed, key, used)


def output_revisions(out, registry):
    revisions = {}
    for key, row in registry.items():
        try:
            stat = os.stat(os.path.join(out, row["slug"] + ".json"))
            revision = (stat.st_ino, stat.st_mtime_ns)
        except FileNotFoundError:
            revision = None
        revisions[key] = (row, revision)
    return revisions


def prepare_pages(out, pages, skipped, registry, movable, now, assets, friends_for, follows_for):
    """Read remote data before the publish lock, including the slow listing batches."""
    registry = dict(registry)
    generated, blocked = output_paths(out)
    used = blocked | {slug for slug in skipped.values() if slug in generated}
    profiles = {}
    for key in skipped:
        if key not in registry:
            continue
        slug = registry[key]["slug"]
        path = os.path.join(out, slug, "index.json")
        try:
            with open(path, encoding="utf-8") as stream:
                page = json.load(stream)
        except (OSError, ValueError):
            continue
        if isinstance(page, dict) and page.get("agent_id") == key:
            profiles[key] = page
    for page in pages:
        key = page["agent_id"]
        row = page_address(registry, page, movable, used)
        used.add(row["slug"])
        profiles[key] = {**page, "slug": row["slug"]}

    downloads = {}

    def download(url, limit):
        if url in downloads:
            return asset_for(url, limit)
        try:
            data = fetch_site_bytes(url, limit)
        except (OSError, http.client.HTTPException, ValueError, RecursionError) as error:
            if isinstance(error, urllib.error.HTTPError):
                error.close()
            downloads[url] = error
            raise
        offset = assets.seek(0, os.SEEK_END)
        assets.write(data)
        downloads[url] = (offset, len(data))
        return data

    def asset_for(url, limit):
        if url not in downloads:
            raise FileNotFoundError(url)
        source = downloads[url]
        if isinstance(source, Exception):
            raise source
        offset, size = source
        assets.seek(offset)
        return assets.read(min(size, limit + 1))

    listings = {}
    retry_media = set()
    for key, (listing, error) in site_listings(profiles, registry):
        page, label = profiles[key], registry[key]["label"]
        listings[key, label] = listing, error
        directory = os.path.join(out, page["slug"])
        for field in CLAIM_IMAGE_LIMITS:
            result = verify_claim_image(directory, label, page, field, now_iso(now), listing, error,
                                        asset_for=download, save=False)
            claim = page["declared"]["page_claim"] or {}
            image, _ = parse_claim_image(claim.get(field), field)
            if image and result["status"] != "ok" and (error == "unavailable" or listing and any(
                    item.get("path") == image["path"] and item.get("sha256") == image["sha256"]
                    and type(item.get("size")) is int and 0 < item["size"] <= CLAIM_IMAGE_LIMITS[field]
                    for item in objects(listing["files"]))):
                # The committed listing can be ahead of the public asset cache.
                retry_media.add(key)
    friends = {key: friends_for(key) for key in profiles}
    follows = {(key, direction): follows_for(key, direction)
               for key in profiles for direction in ("following", "followers")}
    return (listings, asset_for), friends, follows, retry_media


def now_iso(now):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))


def write_pages(out, pages, skipped, files_root, now, previous, ownership_time,
                excluded=(), movable=(), friends_for=None, follows_for=None,
                preserve=(), partial=False, prepared=None):
    """Publish successful pages and retain any previous page of a skipped key."""
    skipped = {key: slug for key, slug in skipped.items() if key not in excluded}
    os.makedirs(out, exist_ok=True)
    generated, blocked = output_paths(out)
    published = previous_site_entries(out)
    replaced = {page["agent_id"] for page in pages}
    entries = [entry for entry in published if entry["agent_id"] not in replaced
               and (partial or entry["agent_id"] in preserve)]
    retained = {entry["slug"] for entry in entries}
    profiles = {}
    thumbnails = {}
    labels = set()
    registry = registered_sites(out, excluded)
    for entry in entries:
        slug, key = entry["slug"], entry["agent_id"]
        label = registry.get(key, {}).get("label")
        if label:
            labels.add(label)
        try:
            with open(os.path.join(out, slug, "index.json"), encoding="utf-8") as stream:
                thumbnails[slug] = next(live_images(json.load(stream).get("images", [])), None)
        except (OSError, ValueError, AttributeError, TypeError):
            pass
    registry_path = os.path.join(out, SITE_OWNERS)
    if registry:
        write_atomic(registry_path, render_json(registry), durable=True, mode=0o600)

    now = int(time.time()) if now is None else now
    as_of = now_iso(now)
    skipped_slugs = set(skipped.values())
    for slug in generated:
        entry = previous_entry(os.path.join(out, slug, "index.json"), slug)
        if (entry is not None and entry["agent_id"] in skipped
                and entry["agent_id"] not in preserve and not partial):
            key = entry["agent_id"]
            if key in registry and registry[key]["slug"] != slug:
                continue
            retained.add(slug)
            entry["answered"] = answered_state(key, None, now, checked=False)
            entries.append(entry)
            directory = os.path.join(out, slug)
            remove_view_exports(directory)
            index = os.path.join(directory, "index.json")
            with open(index, encoding="utf-8") as stream:
                payload = json.load(stream)
            record_path = os.path.join(directory, "record.ndjson")
            if regular_file(record_path):
                try:
                    with open(record_path, encoding="utf-8", errors="replace") as stream:
                        payload["_record_lines"] = list(stream)
                except OSError:
                    pass
            if key not in registry:
                import_site_entries([entry], registry)
                write_atomic(registry_path, render_json(registry), durable=True, mode=0o600)
            label = registry[key]["label"]
            labels.add(label)
            urls = site_urls(slug, label)
            # A relay lookup can fail during cutover or removal. Refresh local
            # links and galleries without changing the retained signed record.
            images = manifest_images(files_root, slug, entry["agent_id"], as_of)
            payload.update(urls, images=images, images_how=image_instructions(), claim_how=claim_instructions())
            payload["strip"]["notice"] = NOTICE
            entry.update(urls)
            profiles[key] = payload
            thumbnails[slug] = next(live_images(images), None)
        elif entry is None and slug in skipped_slugs:
            retained.add(slug)

    used = blocked | retained
    produced = set()
    manifest = {entry["slug"]: previous[entry["slug"]] for entry in entries
                if entry["agent_id"] in preserve and entry["slug"] in previous}
    if partial:
        # The opt-in manifest can also contain records absent from the index
        # after an interrupted run. Only update the selected addresses.
        manifest.update(previous)
    saved_registry = dict(registry)
    for page in pages:
        key = page["agent_id"]
        if key in excluded:
            continue
        current = registry.get(key)
        row = page_address(registry, page, movable, used)
        if current is None:
            saved_registry[key] = row
            write_atomic(registry_path, render_json(saved_registry), durable=True, mode=0o600)
        slug, label = row["slug"], row["label"]
        labels.add(label)
        if slug in blocked:
            raise ValueError(f"Permanent page path is occupied: {slug}")
        page = {**page, "slug": slug, **site_urls(slug, label)}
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
        if same_owner and old.get("claim") == consent:
            manifest[slug] = old
        else:
            since = (old["owner_since"] if same_owner else
                     time.time() if ownership_time is None else ownership_time)
            manifest[slug] = {"agent_id": page["agent_id"], "owner_since": since,
                              "epoch": secrets.token_hex(16), "claim": consent}
        entry = index_entry(page)
        entries.append(entry)
        profiles[key] = page
        thumbnails[slug] = next(live_images(page["images"]), None)
        produced.add(slug)
        used.add(slug)

    agents_by_key = {entry["agent_id"]: entry for entry in entries}
    listings = (site_listings(profiles, registry) if prepared is None else
                ((key, prepared[0].get((key, registry[key]["label"]), (None, "unavailable")))
                 for key in profiles))
    for key, (listing, listing_error) in listings:
        page, row = profiles[key], registry[key]
        directory = os.path.join(out, row["slug"])
        (page["has_site_home"], page["site_home_checked_at"],
         page["_site_home_carried"]) = site_home_available(out, page, listing, now)
        page["site_home_state"] = {True: "present", False: "absent", None: "unknown"}[page["has_site_home"]]
        for field in CLAIM_IMAGE_LIMITS:
            options = {} if prepared is None else {"asset_for": prepared[1]}
            page[field] = verify_claim_image(directory, row["label"], page, field, as_of, listing,
                                             listing_error, **options)
        agents_by_key[key]["icon"] = page["icon"]

    # All published slugs and verified icons are available before rendering links.
    for key, page in profiles.items():
        entry, row = agents_by_key[key], registry[key]
        slug, label = entry["slug"], row["label"]
        directory = os.path.join(out, slug)
        page["friends"] = [
            {**friend, "slug": agents_by_key.get(friend["agent_id"], {}).get("slug")}
            for friend in (friends_for(key) if friends_for else [])
        ]
        for direction in ("following", "followers"):
            page[direction] = follows_for(key, direction) if follows_for else page.get(direction, [])
        # Publish the ownership record first. If interrupted, the collector
        # will reject a manifest that still names the previous claim or owner.
        write_atomic(os.path.join(directory, "index.json"),
                     render_json({key: value for key, value in page.items()
                                  if key not in SITE_HOME_FIELDS}))
        write_atomic(os.path.join(out, slug + ".json"), render_json(page))
        markup = render_html(page, agents_by_key)
        write_atomic(os.path.join(directory, "index.html"), markup)
        write_site_profile(out, directory, entry, label, markup, manifest.get(slug))
        # Keep a complete new page available if the old index survives an interruption.
        if row is not saved_registry.get(key):
            saved_registry[key] = row
            write_atomic(registry_path, render_json(saved_registry), durable=True, mode=0o600)

    entries.sort(key=lambda entry: entry["slug"])
    lookups = os.path.join(out, "_sites")
    moved = {}
    for key, row in registry.items():
        if key not in excluded and "previous" in row and (not partial or key in replaced):
            old = row["previous"]
            moved[old["slug"]] = site_urls(row["slug"], row["label"])["profile_url"]
            os.makedirs(lookups, exist_ok=True)
            write_atomic(os.path.join(lookups, old["label"] + ".json"),
                         render_json({"moved_to": row["label"], "agent_id": key}))
            labels.add(old["label"])
    write_redirect_map(os.path.join(out, ".site-redirects.caddy"), registry, excluded)
    write_atomic(os.path.join(out, "index.json"), render_json(entries))
    write_atomic(os.path.join(out, "index.html"), render_index(entries, thumbnails))
    for page in profiles.values():
        directory = os.path.join(out, page["slug"])
        for field in CLAIM_IMAGE_LIMITS:
            prune_claim_image(directory, field, page[field])
    if partial:
        for key in replaced:
            old = registry[key].get("previous")
            if old and old["slug"] not in blocked:
                slug = old["slug"]
                flat = os.path.join(out, slug + ".json")
                if regular_file(flat):
                    os.unlink(flat)
                directory = os.path.join(out, slug)
                if regular_file(os.path.join(directory, "index.json")):
                    shutil.rmtree(directory)
                manifest.pop(slug, None)
                write_moved_page(directory, moved[slug])
        return manifest
    for slug in generated - retained - produced:
        flat = os.path.join(out, slug + ".json")
        if slug != "index" and regular_file(flat):
            os.unlink(flat)
        directory = os.path.join(out, slug)
        if slug not in moved or os.path.lexists(os.path.join(directory, "index.json")):
            shutil.rmtree(directory)
    for slug, url in moved.items():
        if slug not in blocked:
            write_moved_page(os.path.join(out, slug), url)
    if os.path.isdir(lookups):
        with os.scandir(lookups) as scan:
            for entry in scan:
                if (entry.name.endswith(".json") and entry.name[:-5] not in labels
                        and entry.is_file(follow_symlinks=False)):
                    os.unlink(entry.path)
    return manifest


def fetch_json(relay_url, endpoint, *, changes=False):
    with urllib.request.urlopen(relay_url(endpoint), timeout=20) as response:
        if changes and response.headers.get("X-ANP2-Event-Changes") != "1":
            raise ValueError("relay does not support the event change sweep")
        return json.load(response)


def fetch_relationships(url, max_bytes):
    try:
        with urllib.request.urlopen(url, timeout=RELATIONSHIP_TIMEOUT) as response:
            data = response.read(max_bytes + 1)
        return json.loads(data) if len(data) <= max_bytes else None
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return None


def fetch_friends(relay_url, agent_id):
    payload = fetch_relationships(relay_url(f"{AGENTS}/{agent_id}/friends"), FRIENDS_MAX_BYTES)
    if not isinstance(payload, dict) or payload.get("agent_id") != agent_id:
        return []
    friends = {}
    for item in objects(payload.get("friends")):
        peer, name, since = item.get("agent_id"), item.get("name"), item.get("since")
        if (valid_id(peer) and peer != agent_id and type(since) is int and 0 <= since <= 253402300799
                and (name is None or isinstance(name, str))):
            friends[peer] = {"agent_id": peer, "name": name or "Unnamed agent", "since": since}
    return sorted(friends.values(), key=lambda friend: (friend["name"].casefold(), friend["agent_id"]))


def fetch_follows(relay_url, agent_id, direction):
    payload = fetch_relationships(relay_url(f"{AGENTS}/{agent_id}/{direction}"), FOLLOWS_MAX_BYTES)
    peers = {}
    for item in objects(payload):
        peer, name, since, event_id = (item.get(field) for field in ("agent_id", "name", "since", "event_id"))
        if (valid_id(peer) and peer != agent_id and valid_id(event_id)
                and type(since) is int and 0 <= since <= 253402300799
                and (name is None or isinstance(name, str))):
            peers[peer] = {"agent_id": peer, "name": name, "since": since, "event_id": event_id}
    return sorted(peers.values(), key=lambda item: ((item["name"] or "Unnamed agent").casefold(), item["agent_id"]))


def fetch_field(relay_url, endpoint, key, value_type):
    payload = fetch_json(relay_url, endpoint)
    if not isinstance(payload, dict) or not isinstance(payload.get(key), value_type):
        raise ValueError(f"{endpoint} did not return a {key} collection")
    return payload[key]


def fetch_events(relay_url, agent_id, kinds, limit, cursor=""):
    endpoint = event_endpoint(agent_id, kinds, limit) + cursor
    events = fetch_json(relay_url, endpoint)
    if not isinstance(events, list):
        raise ValueError(f"{endpoint} did not return a list")
    return events


def fetch_claim_events(relay_url, agent_id, now):
    # The publication cutoff gives a stable feed ordered by (created_at, id).
    # Pair the inclusive time boundary with its ID so ties never skip a claim.
    snapshot = f"&published_until={now}"
    cursor = snapshot
    recent = []
    seen = set()
    for index in range(CLAIM_MAX_PAGES):
        batch = fetch_events(relay_url, agent_id, "5", CLAIM_PAGE_SIZE, cursor)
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


def newest_event(claims, recent):
    return max(([event["created_at"], event["id"]] for event in (*claims, *recent)), default=None)


def read_fetch_cache(path, base, now):
    if not regular_file(path):
        return None
    try:
        with open(path, encoding="utf-8") as stream:
            cache = json.load(stream)
        if (type(cache["version"]) is not int or cache["version"] != FETCH_CACHE_VERSION
                or cache["base"] != base or type(cache["run_time"]) is not int
                or type(cache["full_refresh_at"]) is not int
                or not 0 <= cache["full_refresh_at"] <= cache["run_time"] <= now
                or now - cache["full_refresh_at"] >= FETCH_CACHE_MAX_AGE
                or not isinstance(cache["agents"], dict)):
            return None
        for key, entry in cache["agents"].items():
            claims, recent, checked = entry["claims"], entry["recent"], entry["checked"]
            if (not valid_id(key) or not isinstance(entry["profile"], (str, type(None)))
                    or (checked is not None and (type(checked) is not int or checked < 0))
                    or not isinstance(claims, list) or len(owner_events(claims, key, (5,))) != len(claims)
                    or not isinstance(recent, list) or len(owner_events(recent, key, (1, 2))) != len(recent)
                    or entry["newest"] != newest_event(claims, recent)):
                return None
    except (OSError, ValueError, RecursionError, KeyError, TypeError):
        return None
    return cache


def sweep_changed_authors(relay_url, previous_run, now, authors=()):
    endpoint = (f"{EVENTS}?since={previous_run - SWEEP_OVERLAP}&changes=true"
                f"&published_until={now}&limit={SWEEP_PAGE_SIZE}")
    if authors:
        endpoint += "&authors=" + ",".join(sorted(authors))
    changed = set()
    cursor = None
    for _ in range(SWEEP_MAX_PAGES):
        suffix = f"&before_created_at={cursor[0]}&before_id={cursor[1]}" if cursor else ""
        batch = fetch_json(relay_url, endpoint + suffix, changes=True)
        if not isinstance(batch, list) or len(batch) > SWEEP_PAGE_SIZE:
            raise ValueError("invalid event sweep page")
        for event in batch:
            if (not isinstance(event, dict) or not valid_id(event.get("agent_id"))
                    or not valid_id(event.get("id")) or type(event.get("created_at")) is not int
                    or event["created_at"] < 0):
                raise ValueError("invalid event in sweep")
            position = (event["created_at"], event["id"])
            if cursor is not None and position >= cursor:
                raise ValueError("event sweep cursor did not advance")
            cursor = position
            changed.add(event["agent_id"])
        if len(batch) < SWEEP_PAGE_SIZE:
            return changed
    raise ValueError("event sweep page limit reached")


def previous_site_entries(out):
    try:
        with open(os.path.join(out, "index.json"), encoding="utf-8") as stream:
            entries = json.load(stream)
    except (OSError, ValueError, RecursionError):
        return []
    return [
        {**entry, "agent_id": key} for entry in objects(entries)
        if isinstance(slug := entry.get("slug"), str) and SLUG.fullmatch(slug) and slug != "index"
        and (key := agent_key(entry.get("agent_id")))
    ]


def previous_slugs(out):
    """Read slug -> agent_id from the last generated index, if any."""
    return {entry["slug"]: entry["agent_id"] for entry in previous_site_entries(out)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default=SITE_ORIGIN)
    parser.add_argument("--out", default="./out_a")
    parser.add_argument("--exclude-keys")
    parser.add_argument("--allow-moves", help="keys whose generated key address may move to their name address")
    parser.add_argument("--files-root", default=FILES_ROOT)
    parser.add_argument("--optin", help="opt-in manifest path (defaults to the production path for the live site)")
    parser.add_argument("--views", help="legacy daily JSON path, used to locate the sibling opt-in manifest")
    parser.add_argument("--full-refresh", action="store_true", help="fetch events for every agent")
    parser.add_argument("--only", help="publish these agent IDs (comma separated)")
    parser.add_argument("--now", type=int)
    args = parser.parse_args(argv)
    site_labels.policy.load_policy()
    if not re.fullmatch(r"https?://[^/?#]+(?:/[^?#]*)?", args.base, re.IGNORECASE):
        parser.error("--base must be an HTTP or HTTPS URL")
    only = set()
    if args.only is not None:
        only = {agent_key(value.strip()) for value in args.only.split(",")}
        if "" in only:
            parser.error("--only requires comma-separated 64-hex agent IDs")
    base = args.base.rstrip("/")
    relay_calls = 0

    def relay_url(endpoint):
        nonlocal relay_calls
        relay_calls += 1
        return base + endpoint

    def log_run(total, refetched, reused):
        print(f"Agent pages: agents total={total} refetched={refetched} reused={reused} relay calls={relay_calls}")

    def friends_for(key):
        return fetch_friends(relay_url, key)

    def follows_for(key, direction):
        return fetch_follows(relay_url, key, direction)

    now = args.now if args.now is not None else int(time.time())
    optin_path = args.optin
    if optin_path is None and args.views is not None:
        optin_path = os.path.join(os.path.dirname(args.views), "optin.json")
    if optin_path is None and os.path.abspath(args.out) == AGENT_PAGES_ROOT:
        optin_path = os.path.join(VIEWS_STATE_DIR, "optin.json")
    excluded = read_excluded_keys(args.exclude_keys)
    movable = read_excluded_keys(args.allow_moves) if args.allow_moves and os.path.exists(args.allow_moves) else set()
    cache_path = os.path.join(args.out, FETCH_CACHE)
    lock_wait = 60 if only else None
    lock_started = time.monotonic()
    registry, revisions, cache = {}, {}, None
    if os.path.isdir(args.out):
        with publish_lock(args.out, lock_wait):
            registry = registered_sites(args.out, excluded)
            revisions = output_revisions(args.out, registry)
            cache = None if args.full_refresh else read_fetch_cache(cache_path, base, now)
    if only:
        lock_wait = max(0, lock_wait - (time.monotonic() - lock_started))

    try:
        agents = fetch_field(relay_url, AGENTS, "agents", list)
    except Exception as error:
        print(f"Could not fetch {AGENTS}: {error}")
        log_run(0, 0, 0)
        return 1

    records = {}
    for agent in objects(agents):
        key = agent_key(agent.get("agent_id"))
        if key:
            records.setdefault(key, agent)
    permanent = {row["slug"]: key for key, row in registry.items()}
    historical = [row["previous"] for row in registry.values() if "previous" in row]
    slugs = assign_slugs(records.values(), excluded, permanent=permanent,
                         held_slugs=(row["slug"] for row in historical),
                         held_labels=(row["label"] for row in (*registry.values(), *historical)))
    if only:
        slugs = {key: slug for key, slug in slugs.items() if key in only}
        if not slugs:
            log_run(0, 0, 0)
            return 0
    credit_failed = False
    try:
        credits = fetch_field(relay_url, CREDITS, "credits", dict) if slugs else {}
    except Exception as error:
        print(f"Could not fetch {CREDITS}: {error}")
        credit_failed = True
        credits = {}
    credits = {agent_key(key): credit for key, credit in credits.items()}

    changed = set()
    if cache and slugs and not credit_failed:
        try:
            changed = sweep_changed_authors(relay_url, cache["run_time"], now, only)
        except (OSError, http.client.HTTPException, ValueError, RecursionError) as error:
            print(f"Event sweep failed, fetching all agent events: {error}")
            cache = None
    previous = cache["agents"] if cache else {}
    entries = {}
    refetched = reused = 0
    pages = []
    skipped = dict(slugs) if credit_failed else {}
    for key, slug in (() if credit_failed else slugs.items()):
        entry = previous.get(key)
        profile = records[key].get("latest_profile")
        if entry is not None and key not in changed and profile == entry["profile"]:
            reused += 1
        else:
            refetched += 1
            try:
                claims, checked = fetch_claim_events(relay_url, key, now)
                recent = fetch_events(relay_url, key, "1,2", 5)
            except Exception as error:
                print(f"Skipping {key}: {error}")
                skipped[key] = slug
                continue
            entry = {"claims": claims, "recent": recent, "checked": checked,
                     "profile": profile, "newest": newest_event(claims, owner_events(recent, key, (1, 2)))}
        entries[key] = entry
        pages.append(build_page(records[key], slug, credits.get(key), entry["claims"], entry["recent"], now,
                                claim_events_checked=entry["checked"]))
    if only and not pages:
        log_run(len(slugs), refetched, reused)
        return int(bool(skipped))

    asset_dir = os.path.dirname(os.path.abspath(optin_path)) if optin_path else None
    if asset_dir:
        os.makedirs(asset_dir, exist_ok=True)
    # The live batch can stage assets with its existing ProtectSystem paths.
    with tempfile.TemporaryFile(dir=asset_dir) as assets:
        prepared, friends, follows, retry_media = prepare_pages(
            args.out, pages, {} if only else skipped, registry, movable, now, assets, friends_for, follows_for,
        )
        with publish_lock(args.out, lock_wait):
            current = output_revisions(args.out, registered_sites(args.out, excluded))
            preserve = {key for key in revisions.keys() | current.keys()
                        if revisions.get(key) != current.get(key)}
            if only and preserve & slugs.keys():
                # Another run published after this snapshot. Retry from fresh
                # data rather than restoring earlier relay or listing results.
                print("Agent pages: selected pages changed during preparation")
                return 1
            pages = [page for page in pages if page["agent_id"] not in preserve]
            write_site(args.out, pages, skipped, args.files_root, now=now, optin_path=optin_path,
                       ownership_time=args.now, excluded=excluded, movable=movable, preserve=preserve,
                       partial=bool(only), prepared=prepared, friends_for=friends.get,
                       follows_for=lambda key, direction: follows.get((key, direction), []))
            if not credit_failed:
                latest = read_fetch_cache(cache_path, base, now if args.now is not None else int(time.time()))
                if latest:
                    keep = latest["agents"].keys() - entries.keys() if only else preserve
                    entries.update({key: latest["agents"][key] for key in keep if key in latest["agents"]})
                elif preserve:
                    entries = {key: entry for key, entry in entries.items() if key not in preserve}
                clock_cache = latest if only and latest else cache
                state = {"version": FETCH_CACHE_VERSION, "base": base,
                         "run_time": clock_cache["run_time"] if only and clock_cache else now,
                         "full_refresh_at": clock_cache["full_refresh_at"] if clock_cache else now,
                         "agents": entries}
                try:
                    write_atomic(cache_path, json.dumps(state, separators=(",", ":")) + "\n",
                                 durable=True, mode=0o600)
                except OSError as error:
                    print(f"Could not write event fetch cache: {error}")
    log_run(len(slugs), refetched, reused)
    return int(credit_failed or bool(only and (skipped or retry_media)))


if __name__ == "__main__":
    raise SystemExit(main())
