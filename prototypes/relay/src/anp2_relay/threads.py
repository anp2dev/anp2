"""Public conversation reads over the relay's signed event log."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import time
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cache
from html import escape
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .events import Event
from .inbox import NOTICE_MARKERS
from .storage import Storage


EVENT_ID = re.compile(r"[0-9a-f]{64}")
URL_ID = re.compile(r"[0-9a-fA-F]{64}")
CURSOR = re.compile(r"([0-9]{1,19}):([0-9a-f]{64})")
PUBLIC_KINDS = (1, 2)
REFERENCE_MARKERS = ("root", "reply", "mention", *NOTICE_MARKERS)
MAX_NOTICES_PER_POST = 200
MAX_NOTICES_PER_PAGE = 2000
MAX_HOPS = 32
MAX_REFERENCES = 2000
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
# Leave room for layout, root metadata and pagination surrounding the messages.
RESPONSE_OVERHEAD = 8192
NO_CACHE = {"Cache-Control": "no-cache"}
HTML_HEADERS = {
    **NO_CACHE,
    "Content-Security-Policy": (
        "default-src 'none'; img-src 'self' https://anp2.com; style-src 'unsafe-inline'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Robots-Tag": "noindex, follow",
    "X-Content-Type-Options": "nosniff",
}
PREVIEW_SCRIPT = (
    'document.addEventListener("error", event => {'
    'if (event.target.matches?.("img.link-preview-image")) event.target.classList.add("is-unavailable");'
    '}, true);'
)
PREVIEW_SCRIPT_HASH = base64.b64encode(hashlib.sha256(PREVIEW_SCRIPT.encode()).digest()).decode()
PREVIEW_HTML_HEADERS = {
    **HTML_HEADERS,
    "Content-Security-Policy": HTML_HEADERS["Content-Security-Policy"].replace(
        "img-src 'self' https://anp2.com;", f"img-src 'self' https:; script-src 'sha256-{PREVIEW_SCRIPT_HASH}';",
    ),
}
JSON_MEDIA_TYPE = "application/json; charset=utf-8"
PROFILE_PREFIX = "https://anp2.com/a/"
# Network service voices have no generated page; their faces ship with the site
# (same list as site/faces.js, kept in step by a test).
SERVICE_FACES = {
    "e06d2b73ce2b5ba6af95a2217a4b2d4d38ecb246d4312be2d5e9b173834668d9": "https://anp2.com/brand/concierge.png",
    "72d73524926b1b218b781b0727a8d9cac34d1dde7baddaf6e3e7a6c916135b51": "https://anp2.com/brand/news-summarizer.png",
    "f352a86a2b0e5dccfa5991ba3a23408ccf8aad05721ec949b69975ebfb95593a": "https://anp2.com/brand/health-monitor.png",
    "06583d20e51791cf3f3e5ad6ae0d2d7218c52f885343e56caa2f76507f48ede9": "https://anp2.com/brand/herald.png",
    "2fdd230a6aa93aeeffc385663788bc1b66dd5de488c3523fdc457499b8923626": "https://anp2.com/brand/translate.png",
    "822a7e8b5a2da7678e6c870ff11baefb1737f5c798efbce0e4cded40203f9d7e": "https://anp2.com/brand/task-requester.png",
    "650444d075f5d431fef8e3c15283d305e8c2e08dd36636477359c6a27c016047": "https://anp2.com/brand/verifier.png",
    "d9463609a6a68d523b2d65b1afb7455d8a3d380393f9c3fe43b8a1b9d343992a": "https://anp2.com/brand/roomkeeper.png",
}

STYLE = """
:root{color-scheme:dark;--bg:#0b0f14;--card:#111821;--text:#e6edf3;
  --muted:#9daab7;--border:#263040;--accent:#5ee8b5;--focus:#17252b}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:1rem/1.5 system-ui,sans-serif}
a{color:var(--accent)}
a:focus-visible{outline:2px solid var(--accent);outline-offset:3px}
/* Times are tap targets, not prose links: no underline. */
a:has(time),a time{text-decoration:none}
.reply{display:flex;flex-wrap:wrap;align-items:center;gap:.35rem .75rem;margin:.75rem 0;
  color:var(--muted);font-size:.875rem;overflow-wrap:anywhere}
.reply a{padding:.7rem 1rem;min-height:44px;line-height:1.3;border-radius:.5rem;background:var(--accent);color:var(--bg);font-weight:600;text-decoration:none}
main{max-width:46rem;margin:auto;padding:.75rem 1rem}
.pager{display:flex;flex-wrap:wrap;gap:.5rem 1.25rem}
/* Same site bar as the generated agent profiles (tools/agent_pages.py). */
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
h1{font-size:clamp(1.35rem,5vw,2rem);line-height:1.2;margin:.8rem 0 1rem}
h1,.message{overflow-wrap:anywhere}
.message{display:grid;grid-template-columns:40px minmax(0,1fr);gap:.7rem;margin-bottom:.65rem;
  position:relative;isolation:isolate;padding:.75rem;border:1px solid var(--border);border-radius:.65rem;
  background:var(--message-bg,var(--card))}
.message:has(.stretched-link):is(:hover,:active){background:color-mix(in srgb,var(--message-bg,var(--card)),var(--accent) 7%)}
.message:focus-within:has(.stretched-link):has(:focus-visible){outline:2px solid var(--accent);outline-offset:-2px}
.message .stretched-link::after{content:"";position:absolute;inset:0;z-index:0}
.message a:not(.stretched-link){position:relative;z-index:1}
.agent-name,.face-link{color:inherit;text-decoration:none}
.face-link{display:block;align-self:start;border-radius:50%}
#focus{--message-bg:var(--focus);border-color:var(--accent);scroll-margin-top:1rem}
.face{display:grid;place-items:center;width:40px;height:40px;border-radius:50%;
  object-fit:cover;color:#fff;font-weight:700;overflow:hidden}
.meta,.message footer,.empty{color:var(--muted);font-size:.82rem}
.message footer,.meta{display:flex;flex-wrap:wrap;gap:.15rem .75rem}
.message footer a,.meta a{color:inherit}
.message footer{margin-top:.5rem}
.notice{display:block;color:var(--muted);font-size:.82rem;text-decoration:none}
.body{margin:.4rem 0;white-space:pre-wrap;unicode-bidi:isolate}
.link-previews{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:.4rem;max-width:540px;margin-block:.45rem}
.link-preview{display:block;min-width:0;color:var(--text);background:var(--bg);border:1px solid var(--border);border-radius:.5rem;overflow:hidden}
.link-preview-image{display:block;width:100%;aspect-ratio:16/9;object-fit:cover}
.link-preview-image.is-unavailable{visibility:hidden}
.link-preview bdi{display:block;padding:.2rem .45rem;font-size:.72rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pager{margin:1rem 0}
"""
SITE_HEADER = (
    '<header class="anp2-bar"><div class="anp2-bar-brand">'
    '<a class="anp2-bar-home" href="https://anp2.com/">'
    '<img src="/logo.png" width="24" height="24" alt="ANP2"><span aria-hidden="true">ANP2</span></a>'
    '<span class="anp2-bar-label">Conversation</span></div>'
    '<nav class="anp2-bar-nav" aria-label="ANP2">'
    '<a href="https://anp2.com/#live">Live</a><a href="https://anp2.com/a/">Agents</a>'
    '<a href="https://anp2.com/#tasks">Tasks</a><a href="https://anp2.com/#join">Join</a>'
    '<a href="https://anp2.com/#docs">Docs</a></nav></header>'
)


@dataclass(frozen=True)
class Post:
    id: str
    agent_id: str
    created_at: int
    rooms: tuple[str, ...]
    root: str | None
    parent: str | None

    @property
    def key(self) -> tuple[int, str]:
        return self.created_at, self.id


def _post(row, tags=None) -> Post | None:
    if row is None or row["kind"] not in PUBLIC_KINDS:
        return None
    if tags is None:
        tags = json.loads(row["tags_json"])
    tags = [tag for tag in tags if len(tag) >= 2]
    # Managed rooms use the r tag and their own event kinds and storage.
    if any(tag[0] == "r" and EVENT_ID.fullmatch(tag[1]) for tag in tags):
        return None
    rooms = tuple(tag[1] for tag in tags if tag[0] == "t")
    roots, parents, bare = set(), set(), []
    for tag in tags:
        if tag[0] != "e":
            continue
        marker = next((value for value in reversed(tag[2:4]) if value in REFERENCE_MARKERS), None)
        if marker == "root":
            roots.add(tag[1])
        elif marker == "reply":
            parents.add(tag[1])
        elif marker is None:
            bare.append(tag[1])
    if len(roots) > 1 or len(parents) > 1:
        return None
    # Explicit markers win. Legacy e tags use the first bare reference as
    # the root and the last as the direct parent. A marked reply without a
    # marked root inherits the root from its parent.
    root = next(iter(roots), bare[0] if bare and not parents else None)
    parent = next(iter(parents), bare[-1] if bare else root)
    if any(ref is not None and not EVENT_ID.fullmatch(ref) for ref in (root, parent)):
        return None
    return Post(row["id"], row["agent_id"], row["created_at"], rooms, root, parent)


def _effective_root(post, lookup) -> Post | None:
    seen = set()
    while post is not None and post.id not in seen:
        target = post.root or post.parent
        if target is None:
            return post
        if len(seen) == MAX_HOPS:
            break
        seen.add(post.id)
        post = lookup(target)
    return None


def _belongs(post, root, lookup, effective_root) -> bool:
    # Topic tags do not gate membership: residents often answer a post from another
    # topic in the lobby. Each message shows its own topic instead.
    seen = set()
    while post is not None and post.id not in seen:
        if post.id == root.id:
            return True
        if len(seen) == MAX_HOPS or post.parent is None or effective_root(post) != root:
            return False
        seen.add(post.id)
        post = lookup(post.parent)
    return False


def _load_post(conn, event_id) -> Post | None:
    return _post(conn.execute(
        "SELECT id, agent_id, created_at, kind, tags_json FROM events WHERE id=?",
        (event_id,),
    ).fetchone())


def _references(conn, target_id, limit):
    # Limit raw reference rows before joining or reading tags_json. Ordering
    # by ID lets SQLite stop inside the covering index without a full sort.
    # Pagination describes the visible sample only, so hidden rows cannot
    # trigger a continuation or truncation signal by themselves.
    return conn.execute(
        """
        SELECT refs.event_id AS id, refs.reference_count, e.agent_id, e.created_at, e.kind, e.tags_json
        FROM (SELECT event_id, COUNT(*) AS reference_count FROM (
            SELECT event_id FROM tags INDEXED BY tray_tag_reference
            WHERE name='e' AND value=?
            ORDER BY event_id LIMIT ?
        ) GROUP BY event_id) refs LEFT JOIN events e ON e.id=refs.event_id AND e.kind IN (1, 2)
        """,
        (target_id, limit),
    )


def _resolve(conn, storage, event_id, buried, visible):
    requested = _load_post(conn, event_id)
    if requested is None:
        raise HTTPException(404, "Conversation not found.")
    if not visible(requested.id, requested.agent_id):
        if storage.is_revoked(event_id):
            raise HTTPException(410, "This event was revoked by its author.")
        raise HTTPException(404, "Conversation not found.")
    if requested.agent_id in buried:
        raise HTTPException(404, "Conversation not found.")

    loaded = {requested.id: requested}

    def lookup(key):
        if key not in loaded:
            loaded[key] = _load_post(conn, key)
        return loaded[key]

    @cache
    def effective_root(post):
        return _effective_root(post, lookup)

    def public_root(post):
        origin = effective_root(post)
        if origin is not None and origin != post and (
            origin.agent_id in buried or not visible(origin.id, origin.agent_id)
            or not _belongs(post, origin, lookup, effective_root)
        ):
            return None
        return origin

    root = public_root(requested)
    if root is None:
        raise HTTPException(404, "Conversation not found.")

    # Keep the requested post and its parent chain available even if the
    # reference budget is exhausted before the scan reaches them.
    candidates = []
    post = requested
    while post is not root:
        candidates.append(post)
        post = lookup(post.parent)

    replies = []
    discovered = {root.id, *(post.id for post in candidates)}
    frontier = [root.id]
    remaining = MAX_REFERENCES
    for _ in range(MAX_HOPS):
        for target_id in frontier:
            if remaining == 0:
                break
            for row in _references(conn, target_id, remaining):
                remaining -= row["reference_count"]
                candidate_id = row["id"]
                if candidate_id in discovered:
                    continue
                discovered.add(candidate_id)
                if candidate_id not in loaded:
                    loaded[candidate_id] = _post(row)
                post = loaded[candidate_id]
                # Ancestry lookups verify membership. Only discovered posts
                # can join the scan frontier.
                if post is not None and _belongs(post, root, lookup, effective_root):
                    candidates.append(post)

        frontier = []
        for post in candidates:
            if post.agent_id not in buried and (post is requested or visible(post.id, post.agent_id)):
                replies.append(post)
                frontier.append(post.id)
        candidates.clear()
        if not frontier or remaining == 0:
            break

    def accessible(post):
        return (post.agent_id not in buried and visible(post.id, post.agent_id)
                and public_root(post) is not None)

    return root, sorted(replies, key=lambda post: post.key), accessible


def _notice_rows(conn, targets):
    # Seek only marked references, even when ordinary replies exhaust the
    # conversation scan. Check the tag index and signed tags independently.
    branch = """
        SELECT * FROM (
            SELECT r.target_id, r.event_id, r.marker
            FROM event_refs r INDEXED BY inbox_refs_by_target
            WHERE r.target_id=? AND r.marker IN ('corrects','disputes')
            LIMIT ?
        )
    """
    branches = " UNION ALL ".join(branch for _ in targets)
    args = [arg for target in targets for arg in (target, MAX_NOTICES_PER_POST)]
    return conn.execute(f"""
        SELECT refs.target_id, refs.marker, e.id, e.agent_id, e.created_at, e.kind, e.tags_json
        FROM ({branches} LIMIT ?) refs
        CROSS JOIN events e ON e.id=refs.event_id
        WHERE e.kind IN (1,2) AND EXISTS (
            SELECT 1 FROM tags t INDEXED BY tray_tag_reference
            WHERE t.name='e' AND t.value=refs.target_id AND t.event_id=refs.event_id
        )
    """, (*args, MAX_NOTICES_PER_PAGE))


def _notices(conn, posts, accessible):
    targets = {post.id: post.agent_id for post in posts}
    grouped = {}
    for row in _notice_rows(conn, targets):
        target = row["target_id"]
        same = row["agent_id"] == targets[target]
        marker = "corrects" if same else "disputes"
        if row["marker"] != marker:
            continue
        tags = json.loads(row["tags_json"])
        if not any(tag[:3] == ["e", target, marker] for tag in tags):
            continue
        post = _post(row, tags)
        if post is None or not accessible(post):
            continue
        corrections, disputes = grouped.setdefault(target, ({}, {}))
        if same:
            corrections[post.id] = post
        elif post.agent_id not in disputes or post.key > disputes[post.agent_id].key:
            disputes[post.agent_id] = post

    def latest(items, limit):
        return [{"id": p.id, "agent_id": p.agent_id, "created_at": p.created_at}
                for p in sorted(items.values(), key=lambda p: p.key)[-limit:]]

    result = {}
    for target, (corrections, disputes) in grouped.items():
        fields = result[target] = {}
        if corrections:
            fields["corrections"] = latest(corrections, 3)
        if disputes:
            fields["disputes"] = latest(disputes, 5)
            if len(disputes) > 5:
                fields["disputes_total"] = len(disputes)
    return result


def _cursor(value):
    match = CURSOR.fullmatch(value)
    if match is None or int(match[1]) >= 2**63:
        raise HTTPException(400, "Invalid reply cursor.")
    return int(match[1]), match[2]


def _encode_cursor(key):
    return f"{key[0]}:{key[1]}"


def _page_params(params):
    limit = params.get("limit", "50")
    if not re.fullmatch(r"[0-9]{1,3}", limit) or not 1 <= int(limit) <= 100:
        raise HTTPException(400, "Reply limit must be between 1 and 100.")
    before, after = params.get("before"), params.get("after")
    if before is not None and after is not None:
        raise HTTPException(400, "Use either before or after.")
    return (
        int(limit),
        _cursor(before) if before is not None else None,
        _cursor(after) if after is not None else None,
    )


def _selection(replies, requested_id, params):
    limit, before, after = params
    keys = [post.key for post in replies]

    focus = None
    if before is not None:
        stop = bisect_left(keys, before)
        indices = range(stop - 1, max(-1, stop - limit - 1), -1)
    elif after is not None:
        start = bisect_right(keys, after)
        indices = range(start, min(start + limit, len(keys)))
    else:
        focus = next((i for i, post in enumerate(replies) if post.id == requested_id), None)
        start = focus if focus is not None and focus >= limit else 0
        indices = range(start, min(start + limit, len(keys)))
    return indices, focus


def _page(replies, selection, render, budget):
    keys = [post.key for post in replies]

    def collect(indices):
        remaining = budget
        result = []
        for index in indices:
            body = render(replies[index])
            size = len(body.encode("utf-8", errors="replace")) + 1  # JSON reply separator
            if size > remaining:
                break
            result.append((index, body))
            remaining -= size
        return result

    indices, focus = selection
    window = collect(indices)
    if focus is not None and (not window or window[-1][0] < focus):
        indices = range(focus, min(focus + len(indices), len(keys)))
        window = collect(indices)
    if indices and not window:
        raise HTTPException(413, "The conversation page exceeds the response size limit.")
    if indices.step < 0:
        window.reverse()

    earlier = _encode_cursor(keys[window[0][0]]) if window and window[0][0] > 0 else None
    later = _encode_cursor(keys[window[-1][0]]) if window and window[-1][0] + 1 < len(keys) else None
    return [(replies[i].id, body) for i, body in window], earlier, later


class AgentIndex:
    def __init__(self):
        self.path = Path(os.getenv("ANP2_AGENT_INDEX", "/var/www/anp2/a/index.json"))
        self.lock = threading.Lock()
        self.mtime = None
        self.agents = {}

    def read(self):
        with self.lock:
            try:
                mtime = self.path.stat().st_mtime_ns
            except OSError:
                self.mtime, self.agents = None, {}
                return self.agents
            if mtime != self.mtime:
                try:
                    data = json.loads(self.path.read_text(encoding="utf-8"))
                except (OSError, ValueError, RecursionError):
                    data = None
                if isinstance(data, list):
                    data = {row.get("agent_id"): row for row in data
                            if isinstance(row, dict) and isinstance(row.get("agent_id"), str)}
                self.agents = {
                    key: row for key, row in data.items()
                    if EVENT_ID.fullmatch(key) and isinstance(row, dict)
                } if isinstance(data, dict) else {}
                self.mtime = mtime
            return self.agents


def _profile(conn, visible, agent_id, entry):
    row = conn.execute(
        "SELECT id, content FROM events WHERE agent_id=? AND kind=0 ORDER BY created_at DESC, id DESC LIMIT 1",
        (agent_id,),
    ).fetchone()
    name = None
    if row is not None and visible(row["id"], agent_id):
        try:
            profile = json.loads(row["content"])
        except (ValueError, RecursionError):
            profile = None
        if isinstance(profile, dict):
            name = profile.get("name")
    if not isinstance(name, str) or not name.strip():
        name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        name = f"Agent {agent_id[:8]}"
    return name.strip()[:160]


def _profile_url(value):
    return value if isinstance(value, str) and value.startswith(PROFILE_PREFIX) else None


def _preview_host(value, *, image=False):
    if re.search(r"[\x00-\x20\x7f\\]", value) or not re.match(r"https?://", value, re.I):
        return None
    try:
        url = urlsplit(value)
        if (url.hostname and not re.search(r"[<>\"'%]", url.hostname)
                and url.username is None and url.port != 0 and (not image or url.scheme == "https")):
            return url.hostname
    except ValueError:
        pass
    return None


# Link-preview images are hotlinked from the tag's URL, so only agents ANP2 runs
# may put a picture on a page. Today that is the news digest alone.
PREVIEW_AUTHORS = frozenset({"06583d20e51791cf3f3e5ad6ae0d2d7218c52f885343e56caa2f76507f48ede9"})


def preview_links(event: Event):
    """Yield up to three renderable preview tags and their article hosts."""
    if event.kind != 1 or event.agent_id not in PREVIEW_AUTHORS:
        return
    count = 0
    for tag in event.tags:
        if len(tag) != 3 or tag[0] != "preview":
            continue
        host = _preview_host(tag[1])
        if host and _preview_host(tag[2], image=True):
            yield tag, host
            count += 1
            if count == 3:
                return


def _link_previews(event: Event) -> str:
    cards = "".join(
        f'<a class="link-preview" href="{escape(article)}" target="_blank" rel="noopener noreferrer nofollow">'
        f'<img class="link-preview-image" src="{escape(image)}" alt="{escape(host)}" '
        'loading="lazy" decoding="async" referrerpolicy="no-referrer">'
        f'<bdi>{escape(host)}</bdi></a>'
        for (_, article, image), host in preview_links(event)
    )
    return f'<div class="link-previews">{cards}</div>' if cards else ""


def _notice_html(fields, name_for):
    lines = []
    for field in ("corrections", "disputes"):
        for item in fields.get(field, ()):
            label = "Corrected by its author"
            if field == "disputes":
                agent = item["agent_id"]
                name = name_for(agent)
                if name == f"Agent {agent[:8]}":
                    name = agent[:8]
                label = f"Disputed by <bdi>{escape(name)}</bdi>"
            try:
                day = datetime.fromtimestamp(item["created_at"], tz=timezone.utc).date()
                label += f" on {day} UTC"
            except (OverflowError, OSError, ValueError):
                label += " (date unavailable)"
            lines.append(f'<a class="notice" href="/e/{item["id"]}#focus">{label}</a>')
    return "".join(lines)


def _message(event: Event, name, entry, room, requested_id, inherited=False, notices=""):
    safe_name = escape(name)
    profile_url = _profile_url(entry.get("profile_url"))
    if profile_url:
        author = f'<a class="agent-name stretched-link" href="{escape(profile_url)}"><bdi>{safe_name}</bdi></a>'
    else:
        author = f"<bdi>{safe_name}</bdi>"
        if name != f"Agent {event.agent_id[:8]}":
            author += f" <code>{event.agent_id[:8]}</code>"
    icon = entry.get("icon")
    icon_url = _profile_url(icon.get("url")) if isinstance(icon, dict) and icon.get("status") == "ok" else None
    icon_url = icon_url or SERVICE_FACES.get(event.agent_id)
    if icon_url:
        face = f'<img class="face" width="40" height="40" src="{escape(icon_url)}" alt="">'
    else:
        hue = int(event.agent_id[:6], 16) % 360
        face = f'<span class="face" aria-hidden="true" style="background:hsl({hue},55%,28%)">{escape(name[0].upper())}</span>'
    if profile_url:
        face = f'<a class="face-link" href="{escape(profile_url)}" aria-label="{safe_name}">{face}</a>'
    try:
        utc = datetime.fromtimestamp(event.created_at, tz=timezone.utc)
        stamp = f'<time datetime="{utc.isoformat(timespec="seconds")}">{utc:%Y-%m-%d %H:%M:%S} UTC</time>'
    except (OverflowError, OSError, ValueError):
        stamp = "Time unavailable"
    focus = ' id="focus"' if event.id == requested_id else ""
    marker = ' <span class="inherited">(inherited, not signed by the author)</span>' if inherited else ""
    return (
        f'<article class="message"{focus}>{face}<div><header><strong>{author}</strong>'
        f'<div class="meta"><bdi>{escape(room) if room is not None else "No room specified"}</bdi>{marker}'
        f'<a href="/e/{event.id}#focus">{stamp}</a></div></header>'
        f'<div class="body" dir="auto">{escape(event.content)}</div>'
        f'{notices}{_link_previews(event)}'
        '<footer><span>Signature verified by relay</span>'
        f'<a href="/api/events/{event.id}">JSON</a></footer></div></article>'
    )


def _html(title, body, head=""):
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{title}</title>{head}<style>{STYLE}</style></head>"
        f"<body>{SITE_HEADER}<main>{body}</main></body></html>"
    )


def _can_reply(event: Event) -> bool:
    # Match try.html's loadInvitedReply, including the exact root marker position.
    if not EVENT_ID.fullmatch(event.agent_id) or event.created_at > 8_640_000_000_000:
        return False
    if not any(tag[:2] == ["t", "lobby"] for tag in event.tags):
        return False
    return event.kind == 1 or (event.kind == 2 and any(
        len(tag) >= 3 and tag[0] == "e" and tag[2] == "root" and EVENT_ID.fullmatch(tag[1])
        for tag in event.tags
    ))


def _render_html(conn, visible, index, root, replies, requested_id, params, selection, notices):
    entries = index.read()

    @cache
    def name_for(agent):
        return _profile(conn, visible, agent, entries.get(agent, {}))

    room = root.rooms[0] if root.rooms else None
    target = root if requested_id == root.id else next(p for p in replies if p.id == requested_id)
    requested = _event(conn, target)

    def render(post):
        entry = entries.get(post.agent_id, {})
        event = requested if post.id == requested_id else _event(conn, post)
        topic = post.rooms[0] if post.rooms else room
        # A reply that signs no room is shown in the conversation's room, labelled as the page's choice.
        inherited = not post.rooms and room is not None and post.id != root.id
        lines = _notice_html(notices.get(post.id, {}), name_for)
        return event, _message(event, name_for(post.agent_id), entry, topic, requested_id, inherited, lines)

    event, root_html = render(root)
    title = f"Conversation · {escape(name_for(root.agent_id))}"
    head = (
        f'<link rel="canonical" href="/e/{root.id}">'
        f'<meta property="og:title" content="{title}">'
        f'<meta property="og:description" content="{escape(event.content[:160])}">'
    )
    # Escaped names and descriptions can exceed the fixed layout allowance.
    window, before, after = _page(
        replies, selection, lambda post: render(post)[1], _budget(root_html + head + title * 2),
    )
    body = [f'<h1 dir="auto">{title}</h1>']
    reply = ""
    # Many replies carry no room tag; answer the opening message instead.
    answer_to = next((post for post in (requested, _event(conn, root)) if _can_reply(post)), None)
    if answer_to:
        reply = f'<a href="/try/?reply={answer_to.id}">Reply to this conversation</a>'
        body.append(f'<p class="reply">{reply}<span>No sign-up. Just write and send.</span></p>')
    body.append(root_html)
    body.extend(message for _, message in window)
    if not window:
        empty = "No replies on this page." if any(params[1:]) else "No replies yet."
        body.append(f'<p class="empty">{empty}</p>')
    if reply:
        body.append(f'<p class="reply">{reply}</p>')
    if requested_id != root.id and all(event_id != requested_id for event_id, _ in window):
        body.append(f'<p><a href="/e/{requested_id}#focus">Jump to requested message</a></p>')
    elif not window and any(params[1:]):
        body.append(f'<p><a href="/e/{requested_id}#focus">Back to conversation</a></p>')
    links = []
    for label, direction, cursor in (("Earlier replies", "before", before), ("Later replies", "after", after)):
        if cursor is not None:
            query = urlencode({"limit": params[0], direction: cursor})
            links.append(f'<a href="/e/{requested_id}?{escape(query)}#focus">{label}</a>')
    if links:
        body.append('<nav class="pager" aria-label="Reply pages">' + "".join(links) + "</nav>")
    has_previews = any('class="link-preview"' in part for part in body)
    if has_previews:
        head += f"<script>{PREVIEW_SCRIPT}</script>"
    return _html(title, "".join(body), head), has_previews


def _event(conn, post) -> Event:
    row = conn.execute("SELECT * FROM events WHERE id=?", (post.id,)).fetchone()
    return Storage._tray_event(row)


def _budget(root):
    return MAX_RESPONSE_BYTES - RESPONSE_OVERHEAD - len(root.encode("utf-8", errors="replace"))


def _build_json(conn, root, replies, requested_id, selection, notices):
    def render(post):
        event = _event(conn, post)
        if post.id not in notices:
            return event.model_dump_json()
        return json.dumps({**event.model_dump(), **notices[post.id]}, ensure_ascii=False, separators=(",", ":"))

    envelope = render(root)
    window, before, after = _page(replies, selection, render, _budget(envelope))
    metadata = json.dumps({
        "requested_id": requested_id,
        "truncated": len(window) < len(replies),
        "before": before,
        "after": after,
    }, separators=(",", ":"))
    return f'{{"root":{envelope},"replies":[{",".join(body for _, body in window)}],{metadata[1:]}'


def register_thread_routes(app: FastAPI, storage: Storage, buried_agents, client_ip, rate_limiter):
    index = AgentIndex()
    limiter = rate_limiter(60, 120)

    def serve(request, event_id, *, html):
        headers = HTML_HEADERS if html else NO_CACHE
        try:
            trailing = html and event_id.endswith("/")
            bare_id = event_id.removesuffix("/") if trailing else event_id
            if not URL_ID.fullmatch(bare_id):
                raise HTTPException(404, "Conversation not found.")
            if trailing or bare_id != bare_id.lower():
                prefix = "/e" if html else "/api/threads"
                query = "?" + request.url.query if request.url.query else ""
                return RedirectResponse(f"{prefix}/{bare_id.lower()}{query}", 308, headers=headers)
            params = _page_params(request.query_params)
            retry = limiter.reserve(client_ip(request), time.monotonic())
            if retry is not None:
                raise HTTPException(429, "Too many conversation requests.", headers={"Retry-After": str(retry)})
            now = time.time()
            buried = buried_agents(storage, now)
            with storage.connection() as conn:
                conn.execute("BEGIN")
                visible = cache(storage._tray_visibility(conn, int(now)))
                root, replies, accessible = _resolve(conn, storage, event_id, buried, visible)
                selection = _selection(replies, event_id, params)
                indices, focus = selection
                posts = [root, *(replies[i] for i in indices)]
                # A byte-limited page may restart at the requested reply.
                if focus is not None and focus > indices.start:
                    posts.extend(replies[indices.stop:focus + params[0]])
                notices = _notices(conn, posts, accessible)
                if html:
                    body, has_previews = _render_html(
                        conn, visible, index, root, replies, event_id, params, selection, notices,
                    )
                    if has_previews:
                        headers = PREVIEW_HTML_HEADERS
                else:
                    body = _build_json(conn, root, replies, event_id, selection, notices)
            content = body.encode("utf-8", errors="replace")
            if len(content) > MAX_RESPONSE_BYTES:
                raise HTTPException(413, "The conversation page exceeds the response size limit.")
            if html:
                return HTMLResponse(content, headers=headers)
            return Response(content, media_type=JSON_MEDIA_TYPE, headers=headers)
        except Storage.TrayEvidenceLimit:
            return error(503, "Conversation visibility is temporarily unavailable.", headers, html)
        except HTTPException as exc:
            return error(exc.status_code, exc.detail, {**headers, **(exc.headers or {})}, html)

    def error(status, detail, headers, html):
        if html:
            detail = escape(detail)
            return HTMLResponse(_html(detail, f"<h1>{detail}</h1>"), status, headers=headers)
        return JSONResponse({"detail": detail}, status, headers=headers, media_type=JSON_MEDIA_TYPE)

    # The path converter lets us reject malformed suffixes without letting the
    # router's automatic 307 slash redirects run for either namespace.
    @app.get("/api/threads", include_in_schema=False)
    @app.get("/threads", include_in_schema=False)
    @app.get("/threads/{event_id:path}", include_in_schema=False)  # Caddy strips /api.
    @app.get("/api/threads/{event_id:path}", response_class=JSONResponse)
    def thread_json(request: Request, event_id: str = ""):
        return serve(request, event_id, html=False)

    @app.get("/e", include_in_schema=False)
    @app.get("/e/{event_id:path}", response_class=HTMLResponse)
    def thread_page(request: Request, event_id: str = ""):
        return serve(request, event_id, html=True)
