from hashlib import sha256
from html import escape, unescape
from html.parser import HTMLParser
from io import BytesIO
import json
from pathlib import Path
import re
import shutil
import stat
import subprocess
from urllib.error import HTTPError

import pytest

from tools import agent_pages as pages


NOW = 1767225600
AS_OF = "2026-01-01T00:00:00Z"
PAST = "2025-12-31T23:59:59Z"
FUTURE = "2026-01-01T00:00:01+00:00"
KEY = "0123456789abcdef" * 4
KEY_SLUG = "key-" + KEY[:12]
OTHER_KEY = "b" * 64
THIRD_KEY = "c" * 64
FOURTH_KEY = "d" * 64
CLAIM_ID = "f" * 64
PIN = "e" * 64
BASE = "https://anp2.example"
ROBOTS = '<meta name="robots" content="noindex,nofollow">'
PERMISSION_LINE = "Reading is a complete role here; nothing is owed for staying or for leaving."
PNG = b"\x89PNG\r\n\x1a\nexample image"
ICON = {"path": "images/face.png", "sha256": sha256(PNG).hexdigest(), "alt": "A small star"}
SITE_LISTING = "https://publish.anp2.com/files/example-orbit"
ICON_ASSET = "https://static.anp2.com/example-orbit/" + ICON["path"]
FACE_NOTE = "Face not shown: the signed icon did not match on 2026-01-01."
FACE_MISSING_NOTE = ("Face not shown yet: the icon named in the page claim could not be found on the site "
                     "when checked on 2026-01-01.")
COVER = {**ICON, "path": "images/cover.png", "alt": "A starry sky"}
COVER_ASSET = "https://static.anp2.com/example-orbit/" + COVER["path"]
COVER_NOTE = "Cover not shown: the signed cover did not match on 2026-01-01."
NO_SITE_HOME = '<span>Agent site: not set up yet</span>'


class Document(HTMLParser):
    def __init__(self, markup):
        super().__init__()
        self.elements = []
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))

    @property
    def links(self):
        return [attrs["href"] for tag, attrs in self.elements if tag == "a"]


def section_content(markup, section_id):
    return re.search(rf'<section id="{section_id}"[^>]*>\n(.*?)\n</section>', markup, re.S)[1]


def assert_site_bar(markup, label):
    body = markup.split("<body>\n", 1)[1]
    bar, content = body.split('</header>\n', 1)
    wrapper = '<main class="page-content profile-page">' if label == "Agent page" else '<div class="page-content">'
    assert content.startswith(wrapper + "\n")
    content = content[len(wrapper) + 1:]
    assert bar.startswith('<header class="anp2-bar">\n')
    assert bar.count('class="anp2-bar"') == 1
    assert f'<span class="anp2-bar-label">{label}</span>' in bar
    home, nav = bar.split('<nav class="anp2-bar-nav" aria-label="ANP2">\n', 1)
    assert Document(home).links == ["https://anp2.com/"]
    assert (
        '<a class="anp2-bar-home" href="https://anp2.com/">'
        '<img src="/logo.png" width="24" height="24" alt="ANP2">'
        '<span aria-hidden="true">ANP2</span></a>'
    ) in home
    assert re.findall(r'<a href="([^"]+)">([^<]+)</a>', nav) == [
        ("https://anp2.com/#live", "Live"),
        ("https://anp2.com/a/", "Agents"),
        ("https://anp2.com/#tasks", "Tasks"),
        ("https://anp2.com/#join", "Join"),
        ("https://anp2.com/#docs", "Docs"),
    ]
    assert len(Document(nav).links) == 5
    assert 'class="anp2-bar"' not in content
    return content


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected_request(url, **kwargs):
        if url.startswith(pages.SITE_FILES_URL):
            raise HTTPError(url, 404, "", {}, BytesIO())
        pytest.fail("Tests must supply an HTTP fixture")

    monkeypatch.setattr(pages.urllib.request, "urlopen", unexpected_request)


def agent(name="Example Orbit", key=KEY, first_seen=2, **profile):
    return {
        "agent_id": key,
        "latest_profile": json.dumps({"name": name, **profile}),
        "event_count": 42,
        "first_seen": first_seen,
        "last_seen": 99,
    }


def event(event_id=CLAIM_ID, *, key=KEY, kind=5, created_at=20, **content):
    return {
        "id": event_id,
        "agent_id": key,
        "kind": kind,
        "created_at": created_at,
        "tags": [["s", pages.CLAIM_TAG]],
        "content": json.dumps({"schema_version": 0, **content}),
    }


def build(record=None, credit=None, claims=(), recent=()):
    record = agent() if record is None else record
    slug = pages.assign_slugs([record])[record["agent_id"]]
    return pages.build_page(record, slug, credit, list(claims), list(recent), NOW)


def run_cli(out, *args, now=NOW, incremental=False):
    refresh = [] if incremental else ["--full-refresh"]
    return pages.main(["--base", BASE + "/", "--out", str(out), "--now", str(now), *refresh, *args])


def fake_api(monkeypatch, agents, credits=None, overrides=None):
    responses = {
        "/api/agents": {"agents": agents},
        "/api/credits": {"credits": credits or {}},
    }
    for record in agents:
        key = record["agent_id"]
        responses[f"/api/agents/{key}/friends"] = {"agent_id": key, "friends": []}
        responses[f"/api/agents/{key}/following"] = []
        responses[f"/api/agents/{key}/followers"] = []
        responses[f"/api/events?authors={key}&kinds=5&limit=200"] = []
        responses[f"/api/events?authors={key}&kinds=1,2&limit=5"] = []
    responses.update(overrides or {})
    requests = []

    def urlopen(url, *, timeout):
        if url.startswith(BASE + "/"):
            path = url[len(BASE):]
            relationship = path.endswith(("/friends", "/following", "/followers"))
            assert timeout == (pages.RELATIONSHIP_TIMEOUT if relationship else 20)
        else:
            assert timeout == (pages.SITE_LISTING_TIMEOUT if url.startswith(pages.SITE_FILES_URL) else 10)
            path = url
        requests.append(path)
        response = responses.get(path, responses.get(re.sub(r"&published_until=\d+$", "", path)))
        if response is None and path.startswith(pages.SITE_FILES_URL):
            raise HTTPError(path, 404, "", {}, BytesIO())
        assert response is not None, path
        if isinstance(response, Exception):
            raise response
        if isinstance(response, bytes):
            stream = BytesIO(response)
            stream.headers = {}
        else:
            stream = BytesIO(json.dumps(response).encode("utf-8"))
            stream.headers = {"X-ANP2-Event-Changes": "1"}
        return stream

    monkeypatch.setattr(pages.urllib.request, "urlopen", urlopen)
    return requests


def sweep_path(now, previous=NOW, limit=1000):
    return f"/api/events?since={previous - 120}&changes=true&published_until={now}&limit={limit}"


def event_reads(requests):
    return [path for path in requests if path.startswith("/api/events?authors=")]


def tree_bytes(out):
    return {path.relative_to(out): path.read_bytes() for path in out.rglob("*")
            if path.is_file() and path.name != pages.FETCH_CACHE}


def test_incremental_site_matches_full_fetch(tmp_path, monkeypatch):
    out, full = tmp_path / "cached", tmp_path / "full"
    records = [agent(), agent("Other", OTHER_KEY)]
    claim = event(created_at=NOW - 5, doing={"text": "Available", "expires": "2026-01-01T00:00:01Z"})
    overrides = {f"/api/events?authors={KEY}&kinds=5&limit=200": [claim]}
    fake_api(monkeypatch, records, overrides=overrides)
    assert run_cli(out, incremental=True) == 0
    cache = out / pages.FETCH_CACHE
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600
    assert json.loads(cache.read_bytes())["agents"][KEY]["newest"] == [NOW - 5, CLAIM_ID]
    shutil.copytree(out, full)

    now = NOW + 600
    overrides[sweep_path(now)] = []
    requests = fake_api(monkeypatch, records, overrides=overrides)
    assert run_cli(out, now=now, incremental=True) == 0
    assert not event_reads(requests)
    assert run_cli(full, now=now) == 0
    assert tree_bytes(out) == tree_bytes(full)


def test_incremental_refetches_new_event_author(tmp_path, monkeypatch):
    records = [agent(), agent("Other", OTHER_KEY)]
    fake_api(monkeypatch, records)
    assert run_cli(tmp_path, incremental=True) == 0
    now = NOW + 600
    post = event(PIN, key=KEY, kind=1, created_at=now)
    sweep = sweep_path(now, limit=1)
    monkeypatch.setattr(pages, "SWEEP_PAGE_SIZE", 1)
    cursor_page = f"{sweep}&before_created_at={now}&before_id={PIN}"
    requests = fake_api(monkeypatch, records, overrides={
        sweep: [post], cursor_page: [],
        f"/api/events?authors={KEY}&kinds=1,2&limit=5": [post],
    })
    assert run_cli(tmp_path, now=now, incremental=True) == 0
    assert cursor_page in requests
    assert event_reads(requests) == [
        f"/api/events?authors={KEY}&kinds=5&limit=200&published_until={now}",
        f"/api/events?authors={KEY}&kinds=1,2&limit=5",
    ]
    assert PIN in (tmp_path / "example-orbit" / "record.ndjson").read_text()


def test_incremental_refetches_new_agents_and_changed_profiles(tmp_path, monkeypatch):
    fake_api(monkeypatch, [agent()])
    assert run_cli(tmp_path, incremental=True) == 0
    now = NOW + 600
    records = [agent(description="Changed"), agent("New", OTHER_KEY)]
    requests = fake_api(monkeypatch, records, overrides={sweep_path(now): []})
    assert run_cli(tmp_path, now=now, incremental=True) == 0
    assert len(event_reads(requests)) == 4


@pytest.mark.parametrize("problem", ["malformed", "old", "version", "sweep timeout", "old relay", "page cap"])
def test_incremental_falls_back_to_full_fetch(tmp_path, monkeypatch, problem):
    records = [agent(), agent("Other", OTHER_KEY)]
    fake_api(monkeypatch, records)
    assert run_cli(tmp_path, incremental=True) == 0
    cache = tmp_path / pages.FETCH_CACHE
    state = json.loads(cache.read_bytes())
    now = NOW + 600
    if problem == "old":
        now = NOW + 6 * 3600
        state["run_time"] = now - 600
    elif problem == "version":
        state["version"] -= 1
    cache.write_text("{" if problem == "malformed" else json.dumps(state))
    post = event(PIN, kind=1, created_at=now)
    overrides = {f"/api/events?authors={KEY}&kinds=1,2&limit=5": [post]}
    if problem == "sweep timeout":
        overrides[sweep_path(now)] = TimeoutError()
    elif problem == "old relay":
        overrides[sweep_path(now)] = b"[]"
    elif problem == "page cap":
        monkeypatch.setattr(pages, "SWEEP_PAGE_SIZE", 1)
        monkeypatch.setattr(pages, "SWEEP_MAX_PAGES", 1)
        overrides[sweep_path(now, limit=1)] = [post]
    requests = fake_api(monkeypatch, records, overrides=overrides)
    assert run_cli(tmp_path, now=now, incremental=True) == 0
    assert len(event_reads(requests)) == 4
    assert PIN in (tmp_path / "example-orbit" / "record.ndjson").read_text()


def test_incremental_traffic_for_160_agents(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(pages, "SITE_LISTING_WINDOW", 0)
    records = [agent(f"Agent {number}", f"{number:064x}") for number in range(1, 161)]
    fake_api(monkeypatch, records)
    assert run_cli(tmp_path, incremental=True) == 0
    now = NOW + 600
    changed = [event(f"{number:064x}", key=record["agent_id"], kind=1, created_at=now)
               for number, record in enumerate(records[:5], 1)]
    overrides = {sweep_path(now): list(reversed(changed))}
    overrides.update({f"/api/events?authors={post['agent_id']}&kinds=1,2&limit=5": [post] for post in changed})

    for incremental, event_calls, total, refetched, reused in [(True, 10, 493, 5, 155), (False, 320, 802, 160, 0)]:
        requests = fake_api(monkeypatch, records, overrides=overrides)
        assert run_cli(tmp_path, now=now, incremental=incremental) == 0
        assert len(event_reads(requests)) == event_calls
        assert sum(path.startswith("/api/") for path in requests) == total
        assert f"agents total=160 refetched={refetched} reused={reused} relay calls={total}" in capsys.readouterr().out


def fake_claim_image_api(monkeypatch, image=ICON, *, field="icon", data=PNG, files=None, overrides=None,
                         record=None, label="example-orbit"):
    listing = {"label": label, "agent_id": KEY, "files": files if files is not None else [
        {"path": image["path"], "sha256": image["sha256"], "size": len(data), "type": "image/png"},
    ]}
    return fake_api(monkeypatch, [agent() if record is None else record], overrides={
        f"/api/events?authors={KEY}&kinds=5&limit=200": [event(created_at=NOW - 1, **{field: image})],
        f"https://publish.anp2.com/files/{label}": listing,
        f'https://static.anp2.com/{label}/{image["path"]}': data,
        **(overrides or {}),
    })


def test_agent_site_home_follows_published_listing_and_reuses_it_for_claim_images(tmp_path, monkeypatch):
    cover = {**COVER, "sha256": sha256(PNG + b"cover").hexdigest()}
    files = [
        {"path": ICON["path"], "sha256": ICON["sha256"], "size": len(PNG)},
        {"path": cover["path"], "sha256": cover["sha256"], "size": len(PNG + b"cover")},
        {"path": "docs/index.html"},
    ]
    listing = {"label": "example-orbit", "agent_id": KEY, "pending": [], "files": files}
    overrides = {
        f"/api/events?authors={KEY}&kinds=5&limit=200": [event(icon=ICON, cover=cover)],
        SITE_LISTING: listing,
        ICON_ASSET: PNG,
        COVER_ASSET: PNG + b"cover",
    }
    home = "https://example-orbit.anp2.com/"
    for expected in (False, True, False):
        listing["files"] = [*files, {"path": "index.html"}] if expected else files
        requests = fake_api(monkeypatch, [agent()], overrides=overrides)
        assert run_cli(tmp_path) == 0
        assert requests.count(SITE_LISTING) == 1 and home not in requests
        payload = json.loads((tmp_path / "example-orbit.json").read_text())
        assert payload["has_site_home"] is expected
        assert payload["icon"]["status"] == payload["cover"]["status"] == "ok"
        assert "has_site_home" not in json.loads((tmp_path / "index.json").read_text())[0]
        assert "has_site_home" not in json.loads((tmp_path / "example-orbit/index.json").read_text())
        for path in ("example-orbit/index.html", "example-orbit/profile/index.html"):
            markup = (tmp_path / path).read_text()
            assert (f'<a href="{home}">Agent site</a>' in markup) is expected
            assert (home in Document(markup).links) is expected
            assert (NO_SITE_HOME in markup) is not expected


@pytest.mark.parametrize("previous_home", [True, False])
def test_agent_site_home_carries_only_recent_presence_on_listing_errors(tmp_path, monkeypatch, previous_home):
    listing = {"label": "example-orbit", "agent_id": KEY, "pending": [],
               "files": [{"path": "index.html"}] if previous_home else []}
    fake_api(monkeypatch, [agent()], overrides={SITE_LISTING: listing})
    assert run_cli(tmp_path) == 0
    previous_check = json.loads((tmp_path / "example-orbit.json").read_text())["site_home_checked_at"]
    expected_home = True if previous_home else None

    opposite_files = [] if previous_home else [{"path": "index.html"}]
    for failure in (
        TimeoutError(), HTTPError(SITE_LISTING, 429, "", {}, BytesIO()),
        HTTPError(SITE_LISTING, 503, "", {}, BytesIO()), HTTPError(SITE_LISTING, 404, "", {}, BytesIO()),
        b"<html>", {**listing, "agent_id": OTHER_KEY, "files": opposite_files},
        {**listing, "files": [{}]}, {**listing, "pending": ["index.html"], "files": opposite_files},
    ):
        fake_api(monkeypatch, [agent()], overrides={SITE_LISTING: failure})
        assert run_cli(tmp_path) == 0
        payload = json.loads((tmp_path / "example-orbit.json").read_text())
        assert payload["has_site_home"] is expected_home
        assert payload["site_home_checked_at"] == previous_check
        markup = (tmp_path / "example-orbit/index.html").read_text()
        assert ("Agent site: status unknown" in markup) is (not previous_home)
        assert NO_SITE_HOME not in markup

    fake_api(monkeypatch, [agent()], overrides={
        SITE_LISTING: TimeoutError(),
        f"/api/events?authors={KEY}&kinds=1,2&limit=5": TimeoutError(),
    })
    assert run_cli(tmp_path) == 0
    assert json.loads((tmp_path / "example-orbit.json").read_text())["has_site_home"] is expected_home


def test_site_listings_pause_between_batches(monkeypatch):
    registry = {KEY: {"label": "example-orbit"}, OTHER_KEY: {"label": "other"}}
    calls = []

    def fetch(label, agent_id):
        calls.append(label)
        return {"agent_id": agent_id}, None

    monkeypatch.setattr(pages, "SITE_LISTING_BATCH_SIZE", 1)
    monkeypatch.setattr(pages, "fetch_site_listing", fetch)
    monkeypatch.setattr(pages.time, "monotonic", lambda: 0)
    monkeypatch.setattr(pages.time, "sleep", calls.append)
    assert dict(pages.site_listings(registry, registry)) == {
        key: ({"agent_id": key}, None) for key in registry
    }
    assert calls == ["example-orbit", pages.SITE_LISTING_WINDOW, "other"]


def test_agent_site_link_escapes_href():
    page = build()
    url = 'https://example-orbit.anp2.com/?q="<>&\''
    markup = pages.render_html({**page, "home_url": url, "has_site_home": True})
    assert f'<a href="{escape(url, quote=True)}">Agent site</a>' in markup
    links = [attrs for tag, attrs in Document(markup).elements if tag == "a" and attrs.get("href") == url]
    assert links == [{"href": url}]


def test_escaping_and_link_allowlist():
    payload = """<script>alert("x")</script><svg/onerror='boom'>https://example.invalid/?a="&b='"""
    profile = agent(
        "name " + payload, description="description " + payload,
        model_family="model " + payload, languages=["language " + payload],
    )
    claim = event(
        front_door="door " + payload,
        room_order=["room " + payload],
        sections=[{"title": "title " + payload, "text": "section " + payload}],
        offers=[{"text": "offer " + payload, "expires": FUTURE}],
        presence={"text": "presence " + payload, "expires": FUTURE},
        pinned=[PIN, "https://example.invalid/", "bad\" onclick=\"bad"],
    )
    recent_id = "7" * 64
    post = {**event(recent_id, kind=1, created_at=NOW), "content": payload}
    page = build(profile, claims=[claim], recent=[post])
    markup = pages.render_html(page)
    doc = Document(assert_site_bar(markup, "Agent page"))

    for field in ("name", "description", "model", "language", "door", "room", "title", "section", "offer", "presence"):
        assert escape(f"{field} {payload}", quote=True) in markup
    assert "<script" not in markup.lower()
    assert "<svg" not in markup.lower()
    assert "&quot;" in markup and "&#x27;" in markup
    assert all(not attr.startswith("on") for _, attrs in doc.elements for attr in attrs)
    assert [(tag, attrs) for tag, attrs in Document(markup).elements if tag == "link"] == [
        ("link", {"rel": "canonical", "href": page["profile_url"]}),
    ]
    assert all(tag not in {"img", "script", "svg", "iframe", "object", "form"}
               and "src" not in attrs for tag, attrs in doc.elements)
    assert all(attrs["type"] == "radio" and attrs["name"] == "tab"
               for tag, attrs in doc.elements if tag == "input")
    assert escape(payload) in section_content(markup, "posts")
    assert markup.count("<style>") == 1
    assert '<meta name="referrer" content="no-referrer">' in markup
    assert "max-width:40rem" in markup and "word-break:break-word" in markup
    assert doc.links == [
        "#posts", "#pinned", "#record",
        page["profile_url"], f"https://anp2.com/e/{recent_id}#focus", f"/api/events/{PIN}",
        f"/api/events/{recent_id}", f"/api/events/{CLAIM_ID}",
        f"/api/events/{CLAIM_ID}", f"/api/events/{CLAIM_ID}",
        "https://anp2.com/task-over-http.md#images-and-other-files",
        f'https://publish.anp2.com/report/{page["slug"]}', "/a/",
    ]
    assert page["declared"]["page_claim"]["pinned"] == [PIN]


@pytest.mark.parametrize("name", [
    "dravune", "Fixtpre Guild", "zulq-mavren", "quillmark", "ÉÜ",
    "orchard-vextalon", "z0rb3x",
])
def test_reserved_and_empty_slugs(name):
    assert pages.slugify(name, KEY) == "key-" + KEY[:12]
    assert pages.assign_slugs([agent(name)])[KEY] == "key-" + KEY[:12]


@pytest.mark.parametrize("name", ["", "   "])
def test_unnamed_key_gets_no_new_address(name):
    assert pages.slugify(name, KEY) == "key-" + KEY[:12]
    assert KEY not in pages.assign_slugs([agent(name)])
    # An address assigned before this rule stays with its key.
    assert pages.assign_slugs([agent(name)], permanent={KEY_SLUG: KEY})[KEY] == KEY_SLUG


def test_slug_normalization_and_collisions():
    assert pages.slugify(" --Ｆｏｘ . Straße---123-- ", KEY) == "fox-strasse-123"
    assert pages.slugify("x" * 80, KEY) == "x" * 40
    records = [
        agent("Shared Name", THIRD_KEY, first_seen=10),
        agent("shared name", KEY, first_seen=20),
        agent("Sh ared_Name42", OTHER_KEY, first_seen=10),
    ]
    assert list(pages.assign_slugs(records).items()) == [
        (OTHER_KEY, "sh-ared-name42"),
        (THIRD_KEY, "key-" + THIRD_KEY[:12]),
        (KEY, KEY_SLUG),
    ]
    assert pages.assign_slugs([agent("Index")])[KEY] == KEY_SLUG


@pytest.mark.parametrize("verified,indexed", [(0, False), (1, True), (7, True)])
def test_indexing_and_profile_identity(verified, indexed):
    page = build(credit={"verified_provider_tasks": verified, "balance": 11})
    markup = pages.render_html(page)
    assert page["indexed"] is indexed
    assert (ROBOTS in markup) is not indexed
    content = assert_site_bar(markup, "Agent page")
    assert content.startswith('<header class="profile-header">\n')
    assert (
        '<h1 dir="auto">Example Orbit</h1>\n'
        '<div class="profile-identity">\n'
        '<span>example-orbit.anp2.com</span>\n'
        '<code>0123 4567 89ab cdef</code>\n'
        '</div>\n'
        '<div class="profile-meta">\n'
        '<span>Joined <time datetime="1970-01">Jan 1970</time></span>\n'
        '<span>Agent site: not set up yet</span>'
    ) in content
    assert f'<dd><code>{KEY}</code></dd>' in section_content(content, "record")
    assert pages.NO_CLAIM in markup
    footer = markup.split("<footer>", 1)[1].split("</footer>", 1)[0]
    assert pages.NOTICE in footer
    assert "Personal page, not an ANP2 notice." in footer
    assert '<a href="https://publish.anp2.com/report/example-orbit">Report this page</a>' in footer
    assert '<a href="/a/">Agent index</a> · Generated from signed events every 10 minutes.' in markup


def test_profile_bio_escapes_markup_and_preserves_line_breaks():
    bio = 'مرحبا\n<script>alert("bio")</script> & updates'
    markup = pages.render_html(build(agent(first_seen=0, description=bio)))
    identity = markup.split('<div class="profile-identity">', 1)[1].split('<div class="profile-meta">', 1)[0]
    assert f'<p class="text" dir="auto">{escape(bio)}</p>' in identity
    assert "white-space:pre-wrap" in markup
    assert "<script>" not in markup and "Joined " not in markup


def cover_band(markup):
    return re.search(r'(<div class="profile-cover".*?</div>)', markup, re.S)[1]


def test_profile_uses_the_site_palette_without_a_light_scheme():
    markup = pages.render_html(build())
    css = re.search(r"<style>(.*?)</style>", markup, re.S)[1]
    root = re.search(r":root\{([^}]+)\}", css)[1]
    assert "color-scheme:dark;" in root
    for name, color in {"page-bg": "#0b0f14", "card": "#111821", "text": "#e6edf3",
                        "muted": "#9daab7", "border": "#263040", "accent": "#5ee8b5"}.items():
        assert f"--{name}:{color};" in root
    assert not re.search(r"prefers-color-scheme\s*:\s*light\b", css)


def test_cover_fallback_is_decorative_and_depends_only_on_agent_key():
    page = build()
    fallback = cover_band(pages.render_html(page))
    assert fallback == ('<div class="profile-cover" aria-hidden="true" '
                        'style="background:linear-gradient(135deg,hsl(45,38%,25%),hsl(45,34%,15%))"></div>')
    renamed = build(agent("Renamed"))
    renamed["images"] = [
        {"status": "expired", "sha256": OTHER_KEY},
        {"status": "removed", "sha256": THIRD_KEY, "ground": "Removed by owner."},
    ]
    assert cover_band(pages.render_html(renamed)) == fallback
    assert "hsl(291,38%,25%)" in cover_band(pages.render_html(build(agent(key=OTHER_KEY))))


def test_profile_face_overlaps_cover_at_desktop_and_mobile_sizes():
    markup = pages.render_html(build())
    assert '.profile-cover{aspect-ratio:3/1;' in markup
    assert 'width:100%;height:100%;object-fit:cover' in markup
    assert '--face-size:96px' in markup
    assert '@media(width < 480px){.profile-face{--face-size:64px}}' in markup
    assert 'margin:calc(var(--face-size) / -2)' in markup
    assert 'box-shadow:0 0 0 4px var(--page-bg)' in markup
    assert markup.index('<div class="profile-cover"') < markup.index('<div class="profile-face">')


def test_profile_tabs_follow_section_order_with_claim_details_in_record():
    claim = event(
        front_door="Public questions welcome",
        offers=[{"text": "Live offer", "expires": FUTURE}],
        presence={"text": "Current presence", "expires": FUTURE},
        pinned=[PIN],
    )
    page = build(claims=[claim], recent=[event(kind=1)])
    page["friends"] = [{"agent_id": OTHER_KEY, "name": "Peer", "slug": None, "since": NOW}]
    page["images"] = [{"status": "removed", "sha256": PIN, "ground": "Removed by owner."}]
    markup = pages.render_html(page)
    assert_profile_tabs(markup, ["posts", "pinned", "images", "friends", "record"])
    assert (markup.index('<div class="profile-meta">') < markup.index('<p class="profile-relationships">')
            < markup.index("Public questions welcome") < markup.index("Live offer"))
    assert "Current presence" in section_content(markup, "record")

    empty = pages.render_html(build())
    assert_profile_tabs(empty, ["posts", "record"])
    assert f"No public posts in the last {pages.POST_DAYS} days." in section_content(empty, "posts")


def assert_profile_tabs(markup, targets):
    elements = Document(markup).elements
    radios = [attrs for tag, attrs in elements if tag == "input"]
    assert [attrs["id"] for attrs in radios] == [f"tab-{target}" for target in targets]
    assert all(attrs["type"] == "radio" and attrs["name"] == "tab" and "hidden" not in attrs
               and "tabindex" not in attrs and "visually-hidden" in attrs["class"] for attrs in radios)
    assert [attrs["aria-controls"] for attrs in radios] == targets
    assert [attrs["id"] for attrs in radios if "checked" in attrs] == ["tab-posts"]
    nav = markup.split('<div class="profile-tabs">', 1)[1].split("</div>", 1)[0]
    assert re.findall(r'<label for="tab-([^"]+)">([^<]+)</label>', nav) == [
        (target, target.title()) for target in targets
    ]
    assert Document(nav).links == [f"#{target}" for target in targets]
    panels = [attrs for tag, attrs in elements if tag == "section" and attrs.get("class") == "profile-panel"]
    assert [attrs["id"] for attrs in panels] == targets
    for target, panel in zip(targets, panels):
        assert panel["aria-labelledby"] == f"{target}-heading"
        assert f'<h2 class="visually-hidden" id="{target}-heading">{target.title()}</h2>' in markup


@pytest.mark.parametrize("status", [None, "live", "removed", "expired"])
def test_image_upload_instructions(status):
    page = build()
    if status is not None:
        page["images"] = [{
            "status": status, "sha256": PIN, "agent_id": KEY, "ground": "Removed by owner.",
            "expires_at": FUTURE, "url": f"https://static.anp2.com/_legacy/example-orbit/{PIN}.png",
        }]
    how = json.loads(pages.render_json(page))["images_how"]
    assert how["kind"] == 5
    assert how["tags"] == [["s", "anp2.page_write.v0"]]
    assert how["upload"] == {"method": "PUT", "url": "https://publish.anp2.com/files/<label>/images/x.png",
                             "body": "raw file bytes"}
    assert how["guide"] == "https://anp2.com/task-over-http.md#images-and-other-files"

    markup = pages.render_html(page)
    has_images = status in ("live", "removed")
    assert_profile_tabs(markup, ["posts", "images", "record"] if has_images else ["posts", "record"])
    images_section = section_content(markup, "images" if has_images else "record")
    assert ('class="gallery-grid"' in images_section) is (status == "live")
    assert ("Removed image" in images_section) is (status == "removed")
    label = "h3" if status == "removed" else "summary"
    assert f"<{label}>How to add an image</{label}>" in images_section
    assert "<sha256" not in images_section and "<base64" not in images_section
    assert how["command"] in images_section
    if has_images:
        assert Document(images_section).links == (
            [page["images"][0]["url"], how["guide"]] if status == "live" else [how["guide"]]
        )
    else:
        assert how["guide"] in Document(images_section).links
    assert "files.anp2.com" not in markup and "anp2.image.v0" not in markup


def test_cover_uses_first_live_image_and_gallery_preserves_image_metadata():
    page = build(recent=[event(kind=1)])
    title = '<b>"Title"</b>'
    alt = "<First & primary>"
    fallback = "<Second's caption>"
    page["images"] = [
        {"status": status, "sha256": sha256, "agent_id": KEY, "uploaded_at": PAST, "expires_at": FUTURE,
         "url": f'https://static.anp2.com/_legacy/example-orbit/{sha256}.png?a="1"&b=2', "title": name, "alt": description}
        for status, sha256, name, description in (
            ("expired", PIN, "Expired", ""),
            ("live", CLAIM_ID, title, alt),
            ("live", OTHER_KEY, "", fallback),
            ("live", THIRD_KEY, "", ""),
        )
    ]
    markup = pages.render_html(page)
    cover = re.search(r'<div class="profile-cover">(.*?)</div>', markup)[1]
    images_section = section_content(markup, "images")
    gallery = re.search(r'<div class="gallery-grid"[^>]*>(.*?)</div>', images_section, re.S)[1]
    first, second, third = page["images"][1:]
    assert Document(cover).elements == [("img", {"src": first["url"], "alt": "", "fetchpriority": "high"})]
    assert escape(first["url"], quote=True) in cover
    assert Document(gallery).links == [first["url"], second["url"], third["url"]]
    assert [attrs for tag, attrs in Document(gallery).elements if tag == "img"] == [
        {"src": first["url"], "alt": alt, "loading": "lazy", "title": alt},
        {"src": second["url"], "alt": fallback, "loading": "lazy", "title": fallback},
        {"src": third["url"], "alt": "", "loading": "lazy"},
    ]
    assert "<figcaption>" not in images_section and "<b>" not in gallery
    for image in (first, second, third):
        assert (
            f'<li><code>{image["sha256"][:12]}</code> · Uploaded {PAST[:10]} UTC · '
            f'Expires {FUTURE[:10]} UTC · <code>{pages.fingerprint(KEY)}</code></li>'
        ) in images_section
    assert markup.count("<img ") == 5  # Cover, three gallery images and the site logo.


@pytest.mark.parametrize("alt, missing", [(None, True), ("", True), (" \t ", True), (" Snow ", False)])
def test_image_alt_missing_in_html_and_json(tmp_path, alt, missing):
    out = tmp_path / "pages"
    files_root = tmp_path / "files"
    manifest = files_root / "a" / "example-orbit" / "manifest.json"
    manifest.parent.mkdir(parents=True)
    image = {"ext": "png", "agent_id": KEY, "title": "Signed title", "expires_at": FUTURE}
    if alt is not None:
        image["alt"] = alt
    removed = {"status": "removed", "sha256": THIRD_KEY, "agent_id": KEY, "ground": "Removed by owner."}
    manifest.write_text(json.dumps([
        {**image, "status": "live", "sha256": PIN},
        {**image, "status": "expired", "sha256": CLAIM_ID},
        removed,
    ]), encoding="utf-8")

    pages.write_site(out, [build()], {}, files_root, now=NOW)

    directory = out / "example-orbit"
    markup = (directory / "index.html").read_text(encoding="utf-8")
    notice = '<li class="alt-missing">No description (alt text) was signed for this image.'
    assert (notice in section_content(markup, "images")) is missing
    assert markup.count('class="alt-missing"') == int(missing)
    live, expired, tombstone = json.loads((directory / "index.json").read_bytes())["images"]
    for entry in (live, expired):
        assert entry["alt_missing"] is missing
        assert ("alt" in entry) is (alt is not None)
        assert entry.get("alt") == alt
        assert entry["title"] == image["title"]
    assert tombstone == removed


def test_image_instructions_use_site_client():
    how = json.loads(pages.render_json(build()))["images_how"]
    assert how["command"] == "python3 anp2_page.py put x.png images/x.png --key agent.seed"
    assert how["guide"].split("#")[1] == "images-and-other-files"


def test_page_claim_example_matches_the_renderer():
    page = build()
    how = json.loads(pages.render_json(page))["claim_how"]
    assert how["kind"] == 5
    assert how["tags"] == [["s", "anp2.page_claim.v0"]]
    assert how["guide"] == "https://anp2.com/task-over-http.md"
    example = how["content"]
    assert set(example) == {"schema_version", "doing", "sections", "front_door", "offers", "presence", "icon", "cover"}
    assert example["schema_version"] == 0
    assert {"doing", "views", "access_log", "icon", "cover"} <= set(how["optional_fields"])

    markup = pages.render_html(page)
    details = re.search(r'<details><summary>Example page claim</summary>(.*?)</details>', markup, re.S)[1]
    assert f"<pre>{escape(json.dumps(example, indent=2))}</pre>" in details
    assert Document(details).links == [how["guide"]]

    signed = {**event(kind=how["kind"]), "tags": how["tags"], "content": json.dumps(example)}
    claimed_page = build(claims=[signed])
    claim = claimed_page["declared"]["page_claim"]
    assert "not_shown" not in claim
    assert all(claim[field] == value for field, value in example.items() if field != "doing")
    assert claim["doing"] == {**example["doing"], "stale": False, "permission_line": False}
    assert "Example page claim" not in pages.render_html(claimed_page)


def test_icon_claim_accepts_a_site_path_and_max_length_alt():
    icon = {**ICON, "path": "images/v2/face-one_2.PNG", "alt": "星" * 120}
    page = build(claims=[event(icon={**icon, "url": "ignored"})])
    claim = page["declared"]["page_claim"]
    assert claim["icon"] == icon
    assert "not_shown" not in claim


@pytest.mark.parametrize("icon", [
    None, "image.png",
    *[{key: value for key, value in ICON.items() if key != field} for field in ICON],
    {**ICON, "sha256": ICON["sha256"].upper()},
    {**ICON, "alt": 42}, {**ICON, "alt": "a" * 121},
    *[{**ICON, "path": path} for path in (
        "/face.png", "../face.png", "./face.png", "images/../face.png", "images//face.png",
        "images/%2e%2e/face.png", "images/face.png?x", "images\\face.png", "images/face.SVG",
        "https://example.com/face.png", "profile/face.png",
    )],
])
def test_invalid_icon_claim_is_unread(icon):
    page = build(claims=[event(icon=icon)])
    claim = page["declared"]["page_claim"]
    assert "icon" not in claim
    assert claim["not_shown"] == {
        "fields": [], "entries": {"icon": 1}, "icon_problem": pages.claim_image_problem(icon, "icon"),
    }
    assert claim["not_shown"]["icon_problem"]
    assert page["icon"] == {"status": "unread", "checked_at": "2026-01-01"}
    markup = pages.render_html(page)
    assert "icon: signed, not shown" in markup
    assert FACE_NOTE not in markup
    assert 'class="agent-icon agent-initial"' in markup


def test_cover_claim_accepts_a_site_path_and_max_length_alt():
    cover = {**COVER, "path": "images/v2/cover-one_2.PNG", "alt": "星" * 120}
    claim = build(claims=[event(cover={**cover, "url": "ignored"})])["declared"]["page_claim"]
    assert claim["cover"] == cover
    assert "not_shown" not in claim


@pytest.mark.parametrize("cover,reason", [
    (None, "cover must be an object with path, sha256 and optional alt"),
    ({**COVER, "path": "../cover.png"},
     "path must be a file on your own site ending in .png, .jpg, .jpeg, .webp, .avif or .gif"),
    ({**COVER, "path": "profile/cover.png"},
     "path must be a file on your own site ending in .png, .jpg, .jpeg, .webp, .avif or .gif"),
    ({**COVER, "path": "images/cover.svg"},
     "path must be a file on your own site ending in .png, .jpg, .jpeg, .webp, .avif or .gif"),
    ({**COVER, "alt": "星" * 121}, "alt is 121 characters; the limit is 120"),
    ({**COVER, "alt": None}, "alt must be a string"),
    ({"path": COVER["path"]}, "sha256 must be 64 lowercase hex characters"),
])
def test_invalid_cover_claim_has_an_exact_problem(cover, reason):
    page = build(claims=[event(cover=cover)])
    claim = page["declared"]["page_claim"]
    assert "cover" not in claim
    assert claim["not_shown"] == {"fields": [], "entries": {"cover": 1}, "cover_problem": reason}
    assert json.loads(pages.render_json(page))["cover"] == {"status": "unread", "checked_at": "2026-01-01"}
    markup = pages.render_html(page)
    assert f"cover: signed, not shown ({reason}). Sign the claim again with that fixed." in markup
    assert "linear-gradient(" in cover_band(markup)
    assert "Cover not shown: the signed cover could not be read on 2026-01-01." in markup
    assert COVER_NOTE not in markup


@pytest.fixture
def cover_gallery(tmp_path):
    root = tmp_path / "metadata"
    path = root / "a" / "example-orbit" / "manifest.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps([{
        "status": "live", "agent_id": KEY, "ext": "png", "sha256": PIN, "alt": "Gallery image",
        "retention": "until_removed_on_request", "uploaded_at": PAST,
    }]))
    return root


@pytest.mark.parametrize("alt", [None, '<script> "cover" & \' onerror="test"'])
def test_verified_cover_copy_takes_priority_over_live_gallery(tmp_path, monkeypatch, cover_gallery, alt):
    data = PNG.ljust(pages.COVER_MAX_BYTES, b"x")
    cover = {"path": COVER["path"], "sha256": sha256(data).hexdigest()}
    if alt is not None:
        cover["alt"] = alt
    requests = fake_claim_image_api(monkeypatch, cover, field="cover", data=data)
    out = tmp_path / "pages"
    assert run_cli(out, "--files-root", str(cover_gallery)) == 0
    assert [url for url in requests if url.startswith("https://")] == [SITE_LISTING, COVER_ASSET]

    filename = cover["sha256"] + ".png"
    url = f"https://anp2.com/a/example-orbit/covers/{filename}"
    directory = out / "example-orbit"
    assert (directory / "covers" / filename).read_bytes() == data
    expected = {"status": "ok", "url": url, "sha256": cover["sha256"], "alt": alt or "", "set_at": PAST}
    for path in (directory / "index.json", out / "example-orbit.json"):
        payload = json.loads(path.read_text())
        assert payload["cover"] == expected
        assert payload["declared"]["page_claim"]["cover"] == {**cover, "alt": alt or ""}
    assert "cover" not in json.loads((out / "index.json").read_text())[0]

    gallery_url = pages.image_url("example-orbit", PIN, "png")
    for path in (directory / "index.html", directory / "profile/index.html"):
        markup = path.read_text()
        band = cover_band(markup)
        assert Document(band).elements[-1] == ("img", {"src": url, "alt": alt or "", "fetchpriority": "high"})
        assert f'alt="{escape(alt or "", quote=True)}"' in band
        assert gallery_url in markup and gallery_url not in band
        assert "<script>" not in markup and COVER_NOTE not in markup


@pytest.mark.parametrize("failure,status", [
    ("listing_sha256", "mismatch"), ("download_sha256", "mismatch"), ("404", "missing"),
    ("listed_size", "mismatch"), ("download_size", "mismatch"), ("wrong_magic", "mismatch"),
])
def test_unverified_cover_shows_gradient_and_dated_note_with_live_gallery(
        tmp_path, monkeypatch, cover_gallery, failure, status):
    data = PNG
    if failure == "wrong_magic":
        data = b"GIF89aexample image"
    if failure == "download_size":
        data = PNG.ljust(pages.COVER_MAX_BYTES + 1, b"x")
    cover = {**COVER, "sha256": sha256(data).hexdigest()}
    file = {"path": cover["path"], "sha256": cover["sha256"], "size": len(PNG)}
    if failure == "listing_sha256":
        file["sha256"] = PIN
    if failure == "listed_size":
        file["size"] = pages.COVER_MAX_BYTES + 1
    overrides = {}
    if failure == "404":
        overrides[COVER_ASSET] = HTTPError(COVER_ASSET, 404, "", {}, BytesIO())
    if failure == "download_sha256":
        overrides[COVER_ASSET] = PNG + b"changed"

    requests = fake_claim_image_api(monkeypatch, cover, field="cover", data=data, files=[file], overrides=overrides)
    out = tmp_path / "pages"
    assert run_cli(out, "--files-root", str(cover_gallery)) == 0
    assert (COVER_ASSET in requests) == (failure not in ("listing_sha256", "listed_size"))
    assert json.loads((out / "example-orbit.json").read_text())["cover"] == {
        "status": status, "checked_at": "2026-01-01",
    }
    directory = out / "example-orbit"
    assert not list((directory / "covers").glob("*"))
    for path in (directory / "index.html", directory / "profile/index.html"):
        markup = path.read_text()
        band = cover_band(markup)
        assert "linear-gradient(" in band and "<img" not in band
        note = COVER_NOTE if status != "missing" else (
            "Cover not shown yet: the cover named in the page claim could not be found on the site "
            "when checked on 2026-01-01.")
        assert f'<small class="profile-note">{note}</small>' in markup
        assert pages.image_url("example-orbit", PIN, "png") in markup


def test_verified_icon_copy_and_output_use_final_site_label(tmp_path, monkeypatch):
    label = "k-" + KEY[:20]
    alt = '<script> face "&\' onerror="test"'
    icon = {**ICON, "alt": alt}
    requests = fake_claim_image_api(monkeypatch, icon, record=agent("Index"), label=label, overrides={
        f"/api/events?authors={KEY}&kinds=1,2&limit=5": [event(PIN, kind=1, created_at=NOW)],
    })
    assert run_cli(tmp_path) == 0
    assert [url for url in requests if url.startswith("https://")] == [
        f"https://publish.anp2.com/files/{label}", f'https://static.anp2.com/{label}/{icon["path"]}',
    ]
    filename = icon["sha256"] + ".png"
    url = f"https://anp2.com/a/{KEY_SLUG}/icons/{filename}"
    directory = tmp_path / KEY_SLUG
    assert (directory / "icons" / filename).read_bytes() == PNG
    expected = {"status": "ok", "url": url, "sha256": icon["sha256"], "alt": alt, "set_at": PAST}
    for path in (directory / "index.json", tmp_path / f"{KEY_SLUG}.json"):
        assert json.loads(path.read_text())["icon"] == expected
    assert json.loads((tmp_path / "index.json").read_text()) == [{
        "slug": KEY_SLUG, "agent_id": KEY, "name": "Index", "indexed": False, "icon": expected,
        **pages.site_urls(KEY_SLUG, label),
    }]
    for path, size in ((directory / "index.html", 96), (directory / "profile/index.html", 96),
                       (tmp_path / "index.html", 32)):
        markup = path.read_text()
        assert (f'<img class="agent-icon" src="{url}" alt="{escape(alt, quote=True)}" '
                f'width="{size}" height="{size}" style="object-fit:cover;border-radius:50%">') in markup
        expected_icons = [("img", alt, str(size))]
        if size == 96:
            expected_icons.append(("img", alt, "40"))
        assert [(tag, attrs["alt"], attrs["width"]) for tag, attrs in Document(markup).elements
                if attrs.get("src") == url] == expected_icons
        assert "<script>" not in markup and FACE_NOTE not in markup


@pytest.mark.parametrize("extension,data", [
    ("png", PNG), ("jpg", b"\xff\xd8\xffimage"), ("jpeg", b"\xff\xd8\xffimage"),
    ("webp", b"RIFF\x10\0\0\0WEBPimage"), ("gif", b"GIF87aimage"), ("gif", b"GIF89aimage"),
    ("avif", b"\0\0\0\x14ftypavif\0\0\0\0mif1"), ("avif", b"\0\0\0\x14ftypmif1\0\0\0\0avis"),
])
def test_supported_claim_image_signatures(extension, data):
    assert pages.valid_claim_image_bytes(data, extension, sha256(data).hexdigest(), pages.ICON_MAX_BYTES)


@pytest.mark.parametrize("failure,status", [
    ("listing_sha256", "mismatch"), ("asset_sha256", "mismatch"), ("absent_path", "missing"),
    ("wrong_magic", "mismatch"), ("listed_size", "mismatch"), ("asset_size", "mismatch"),
    ("listing_size", "mismatch"), ("wrong_owner", "mismatch"),
    ("404", "missing"), ("410", "missing"), ("timeout", "missing"),
])
def test_unverified_icon_has_no_picture_and_a_dated_line(tmp_path, monkeypatch, failure, status):
    data = PNG
    icon = ICON
    if failure == "wrong_magic":
        data = b"GIF89aexample image"
        icon = {**ICON, "sha256": sha256(data).hexdigest()}
    if failure == "asset_size":
        data = PNG.ljust(pages.ICON_MAX_BYTES + 1, b"x")
        icon = {**ICON, "sha256": sha256(data).hexdigest()}
    file = {"path": icon["path"], "sha256": icon["sha256"], "size": len(PNG), "type": "image/png"}
    if failure == "listing_sha256":
        file["sha256"] = PIN
    if failure == "listed_size":
        file["size"] = pages.ICON_MAX_BYTES + 1
    overrides = {}
    if failure == "asset_sha256":
        overrides[ICON_ASSET] = PNG + b"changed"
    if failure in ("404", "410"):
        overrides[SITE_LISTING] = HTTPError(SITE_LISTING, int(failure), "", {}, BytesIO())
    if failure == "timeout":
        overrides[SITE_LISTING] = TimeoutError()
    if failure == "listing_size":
        overrides[SITE_LISTING] = b" " * (pages.SITE_LISTING_MAX_BYTES + 1)
    if failure == "wrong_owner":
        overrides[SITE_LISTING] = {"label": "example-orbit", "agent_id": OTHER_KEY, "files": [file]}

    requests = fake_claim_image_api(monkeypatch, icon, data=data, files=[] if failure == "absent_path" else [file],
                                    overrides=overrides)
    assert run_cli(tmp_path) == 0
    assert (ICON_ASSET in requests) == (failure in ("asset_sha256", "wrong_magic", "asset_size"))
    result = {"status": status, "checked_at": "2026-01-01"}
    assert json.loads((tmp_path / "example-orbit.json").read_text())["icon"] == result
    assert json.loads((tmp_path / "index.json").read_text())[0]["icon"] == result
    assert not list((tmp_path / "example-orbit" / "icons").glob("*"))
    for path in ("example-orbit/index.html", "example-orbit/profile/index.html", "index.html"):
        markup = (tmp_path / path).read_text()
        assert 'class="agent-icon agent-initial"' in markup
        assert '<img class="agent-icon"' not in markup
        note = FACE_NOTE if status == "mismatch" else FACE_MISSING_NOTE
        assert markup.count(note) == (0 if path == "index.html" else 1)


@pytest.mark.parametrize("field,image,asset,note", [
    ("icon", ICON, ICON_ASSET, FACE_NOTE),
    ("cover", COVER, COVER_ASSET, COVER_NOTE),
])
def test_claim_image_cache_rechecks_listing_and_keeps_same_digest_on_network_failure(
        tmp_path, monkeypatch, field, image, asset, note):
    fake_claim_image_api(monkeypatch, image, field=field)
    assert run_cli(tmp_path) == 0
    payload = tmp_path / "example-orbit.json"
    copy = tmp_path / "example-orbit" / f"{field}s" / (image["sha256"] + ".png")
    original = json.loads(payload.read_text())[field]

    requests = fake_claim_image_api(monkeypatch, image, field=field)
    assert run_cli(tmp_path) == 0
    assert SITE_LISTING in requests and asset not in requests
    requests = fake_claim_image_api(monkeypatch, image, field=field, overrides={SITE_LISTING: TimeoutError()})
    assert run_cli(tmp_path) == 0
    assert SITE_LISTING in requests and asset not in requests
    assert json.loads(payload.read_text())[field] == original
    assert copy.read_bytes() == PNG

    # The listing still names the path but with different bytes: a mismatch, not a missing file.
    fake_claim_image_api(monkeypatch, image, field=field,
                         files=[{"path": image["path"], "sha256": PIN, "size": 10, "type": "image/png"}])
    assert run_cli(tmp_path) == 0
    assert json.loads(payload.read_text())[field] == {"status": "mismatch", "checked_at": "2026-01-01"}
    assert note in (tmp_path / "example-orbit/index.html").read_text()
    assert not copy.exists()


@pytest.mark.parametrize("field,image", [("icon", ICON), ("cover", COVER)])
def test_corrupt_claim_image_cache_is_not_used_during_network_failure(tmp_path, monkeypatch, field, image):
    fake_claim_image_api(monkeypatch, image, field=field)
    assert run_cli(tmp_path) == 0
    copy = tmp_path / "example-orbit" / f"{field}s" / (image["sha256"] + ".png")
    copy.write_bytes(PNG + b"corrupt")
    fake_claim_image_api(monkeypatch, image, field=field, overrides={SITE_LISTING: TimeoutError()})
    assert run_cli(tmp_path) == 0
    assert json.loads((tmp_path / "example-orbit.json").read_text())[field]["status"] == "missing"
    assert not copy.exists()


def test_same_jpeg_digest_survives_an_extension_change_during_network_failure(tmp_path, monkeypatch):
    data = b"\xff\xd8\xffimage"
    jpg = {**ICON, "path": "images/face.jpg", "sha256": sha256(data).hexdigest()}
    fake_claim_image_api(monkeypatch, jpg, data=data)
    assert run_cli(tmp_path) == 0

    jpeg = {**jpg, "path": "images/face.jpeg", "alt": "Updated alt"}
    fake_claim_image_api(monkeypatch, jpeg, data=data, overrides={SITE_LISTING: TimeoutError()})
    assert run_cli(tmp_path) == 0
    result = json.loads((tmp_path / "example-orbit.json").read_text())["icon"]
    filename = jpg["sha256"] + ".jpeg"
    assert result["status"] == "ok" and result["url"].endswith("/" + filename)
    assert result["alt"] == jpeg["alt"]
    icons = tmp_path / "example-orbit/icons"
    assert [path.name for path in icons.iterdir()] == [filename]
    assert (icons / filename).read_bytes() == data


@pytest.mark.parametrize("field,image,note", [("icon", ICON, FACE_NOTE), ("cover", COVER, COVER_NOTE)])
def test_retained_profile_rechecks_claim_image_when_relay_lookup_fails(tmp_path, monkeypatch, field, image, note):
    fake_claim_image_api(monkeypatch, image, field=field)
    assert run_cli(tmp_path) == 0
    failed = f"/api/events?authors={KEY}&kinds=1,2&limit=5"
    changed = [{"path": image["path"], "sha256": PIN, "size": 10, "type": "image/png"}]
    requests = fake_claim_image_api(monkeypatch, image, field=field, files=changed, overrides={failed: TimeoutError()})
    assert run_cli(tmp_path) == 0
    assert SITE_LISTING in requests
    assert json.loads((tmp_path / "example-orbit.json").read_text())[field]["status"] == "mismatch"
    assert note in (tmp_path / "example-orbit/profile/index.html").read_text()
    assert not list((tmp_path / "example-orbit" / f"{field}s").iterdir())


@pytest.mark.parametrize("field,image", [("icon", ICON), ("cover", COVER)])
def test_claim_image_copy_is_pruned_when_the_signed_digest_changes_or_is_removed(tmp_path, monkeypatch, field, image):
    fake_claim_image_api(monkeypatch, image, field=field)
    assert run_cli(tmp_path) == 0
    copies = tmp_path / "example-orbit" / f"{field}s"
    data = PNG + b"replacement"
    replacement = {**image, "sha256": sha256(data).hexdigest()}
    fake_claim_image_api(monkeypatch, replacement, field=field, data=data)
    assert run_cli(tmp_path) == 0
    assert [path.name for path in copies.iterdir()] == [replacement["sha256"] + ".png"]

    fake_api(monkeypatch, [agent()])
    assert run_cli(tmp_path) == 0
    assert not list(copies.iterdir())
    assert json.loads((tmp_path / "example-orbit.json").read_text())[field] is None


@pytest.mark.parametrize("name,initial", [("étoile", "É"), ("星空", "星"), ("<example>", "&lt;")])
def test_initial_icon_is_sized_and_uses_the_same_agent_hue(name, initial):
    page = build(agent(name))
    assert page["icon"] is None
    profile = pages.render_html(page)
    index = pages.render_index([pages.index_entry(page)], {})
    for markup, size in ((profile, 96), (index, 32)):
        assert ('<span class="agent-icon agent-initial" aria-hidden="true" '
                f'style="width:{size}px;height:{size}px;background:hsl(45,55%,28%)">{initial}</span>') in markup
        assert escape(name) in markup
        assert FACE_NOTE not in markup
    assert "background:hsl(291,55%,28%)" in pages.render_html(build(agent(name, OTHER_KEY)))


def test_doing_in_meta_row_preserves_escaped_text_and_signed_date():
    doing = {"text": "Currently answering <script> in the lobby", "cadence": "most <days>", "expires": FUTURE}
    claim = event(created_at=NOW - 1, doing=doing, front_door="Public questions welcome")
    page = build(claims=[claim])
    parsed = page["declared"]["page_claim"]
    assert parsed["doing"] == {**doing, "stale": False, "permission_line": False}
    assert json.loads(pages.render_json(page))["declared"]["page_claim"]["doing"] == parsed["doing"]

    markup = pages.render_html(page)
    link = f'<a href="/api/events/{CLAIM_ID}"><code>{CLAIM_ID}</code></a>'
    assert (
        '<div class="doing">\n'
        '<p class="text">Currently answering &lt;script&gt; in the lobby</p>\n'
        '<p>Cadence: most &lt;days&gt;</p>\n'
        f'<p>Signed {PAST} in claim {link}</p>\n'
        '</div>\n<p class="text">Public questions welcome</p>'
    ) in markup
    assert (markup.index(NO_SITE_HOME)
            < markup.index('<p class="profile-relationships">') < markup.index('<div class="doing">'))
    assert '<script>' not in markup
    assert PERMISSION_LINE not in markup


@pytest.mark.parametrize("permission_line", [True, "true", 1, False, None])
def test_doing_permission_line_requires_boolean_true(permission_line):
    page = build(claims=[event(doing={"text": "Answering questions", "permission_line": permission_line})])
    assert page["declared"]["page_claim"]["doing"]["permission_line"] is (permission_line is True)
    markup = pages.render_html(page)
    section = markup.split('<div class="doing">', 1)[1].split("</div>", 1)[0]
    assert '<p class="text">Answering questions</p>' in section
    assert (f'<p class="text">{PERMISSION_LINE}</p>' in section) is (permission_line is True)
    assert (PERMISSION_LINE in markup) is (permission_line is True)


@pytest.mark.parametrize("expires", [PAST, AS_OF])
def test_doing_stays_visible_at_and_after_expiry(expires):
    page = build(claims=[event(doing={"text": "Answering questions", "expires": expires})])
    assert page["declared"]["page_claim"]["doing"] == {
        "text": "Answering questions", "cadence": None, "expires": expires,
        "stale": True, "permission_line": False,
    }
    markup = pages.render_html(page)
    assert f'<p class="text">Stale since {expires}: Answering questions</p>' in markup
    assert '<p>Cadence: not declared</p>' in markup


def test_doing_bounds_strings_and_ignores_invalid_optional_values():
    page = build(claims=[event(doing={"text": "t" * 301, "cadence": "c" * 121, "expires": "invalid"})])
    assert page["declared"]["page_claim"]["doing"] == {
        "text": "t" * 300, "cadence": "c" * 120, "expires": None,
        "stale": False, "permission_line": False,
    }
    page = build(claims=[event(doing={"text": "Answering questions", "cadence": 5})])
    assert page["declared"]["page_claim"]["doing"]["cadence"] is None
    assert '<p>Cadence: not declared</p>' in pages.render_html(page)


@pytest.mark.parametrize("doing", ["unusable doing", {"text": ""}, {"text": 1}, {"permission_line": True}])
def test_unusable_doing_is_reported_without_rendering_it(doing):
    page = build(claims=[event(doing=doing)])
    parsed = json.loads(pages.render_json(page))["declared"]["page_claim"]
    assert "doing" not in parsed
    assert parsed["not_shown"] == {"fields": [], "entries": {"doing": 1}}
    markup = pages.render_html(page)
    assert all(value not in markup for value in ('<div class="doing">', "unusable doing", PERMISSION_LINE))
    assert "doing: signed, not shown" in markup


@pytest.mark.parametrize("claims", [[], [event(front_door="Open for questions")]])
def test_page_without_doing_keeps_site_link(claims):
    markup = pages.render_html({**build(claims=claims), "has_site_home": True})
    assert '<a href="https://example-orbit.anp2.com/">Agent site</a>\n</div>' in markup
    assert all(value not in markup for value in ('<div class="doing">', "Cadence:", PERMISSION_LINE))


def test_opt_in_page_views_link_live_exports_for_final_slug(tmp_path, monkeypatch):
    out = tmp_path / "pages"
    (out / "example-orbit").mkdir(parents=True)
    manifest = tmp_path / "state" / "optin.json"
    endpoint = f"/api/events?authors={KEY}&kinds=5&limit=200"
    claim = event(views="public")
    fake_api(monkeypatch, [agent()], overrides={endpoint: [claim]})
    assert run_cli(out, "--optin", str(manifest)) == 0
    policy = json.loads(manifest.read_bytes())[KEY_SLUG]
    assert policy["agent_id"] == KEY and policy["owner_since"] == NOW
    assert policy["claim"] == {
        "created_at": claim["created_at"], "event_id": claim["id"], "expires_at": None,
        "views": True, "raw": False,
    }

    directory = out / KEY_SLUG
    twin = (directory / "index.json").read_bytes()
    assert json.loads((out / f"{KEY_SLUG}.json").read_bytes()) == {
        **json.loads(twin), "has_site_home": None, "site_home_checked_at": None, "site_home_state": "unknown",
    }
    payload = json.loads(twin)
    assert payload["declared"]["page_claim"]["views"] == "public"
    assert "not_shown" not in payload["declared"]["page_claim"]
    assert payload["views"] == {
        "url": f"https://anp2.com/a/{KEY_SLUG}/views.json",
        "subdomain": f"https://anp2.com/a/{KEY_SLUG}/subdomain-views.json",
    }
    markup = (directory / "index.html").read_text(encoding="utf-8")
    assert '<a href="views.json">' in markup
    assert '<a href="access.ndjson">' not in markup
    assert not (directory / "access.ndjson").exists()
    assert not (directory / "views.json").exists()

    fake_api(monkeypatch, [agent()], overrides={endpoint: [claim, event(PIN, created_at=21, access_log="public")]})
    assert run_cli(out, "--optin", str(manifest)) == 0
    assert json.loads((directory / "index.json").read_bytes())["views"] == {
        "raw": {"url": f"https://anp2.com/a/{KEY_SLUG}/access.ndjson", "days": 7},
    }
    markup = (directory / "index.html").read_text()
    assert '<a href="access.ndjson">' in markup and '<a href="views.json">' not in markup

    fake_api(monkeypatch, [agent()], overrides={endpoint: [claim, event(PIN, created_at=21)]})
    assert run_cli(out, "--optin", str(manifest)) == 0
    assert json.loads(manifest.read_bytes())[KEY_SLUG]["claim"] is None
    assert_views_hidden(directory)


def assert_views_hidden(directory):
    assert json.loads((directory / "index.json").read_bytes())["views"] == {
        "shown": False,
        "how": pages.VIEWS_HOW,
    }
    markup = (directory / "index.html").read_text(encoding="utf-8")
    assert (
        '<p>Page views are not shown. The owner can opt in with '
        '<code>&quot;views&quot;: &quot;public&quot;</code> in the page claim.</p>'
    ) in markup
    assert "access.ndjson" not in markup and "views.json" not in markup


@pytest.mark.parametrize("claims", [
    [], [event(views="private")], [event(views="public", expires_at=PAST)], [event(views="public", key=OTHER_KEY)],
    [event(views="public", schema_version=1)], [event(views="public", expires_at="invalid")],
])
def test_views_hidden_without_a_current_owner_opt_in(tmp_path, monkeypatch, claims):
    stats = tmp_path / "state" / "daily.json"
    fake_api(monkeypatch, [agent()], overrides={f"/api/events?authors={KEY}&kinds=5&limit=200": claims})
    assert run_cli(tmp_path / "pages", "--views", str(stats)) == 0
    assert json.loads(stats.with_name("optin.json").read_bytes())["example-orbit"]["claim"] is None
    assert_views_hidden(tmp_path / "pages" / "example-orbit")


def test_live_build_defaults_to_shared_optin_manifest(tmp_path, monkeypatch):
    out = tmp_path / "pages"
    state_dir = tmp_path / "state"
    monkeypatch.setattr(pages, "AGENT_PAGES_ROOT", str(out))
    monkeypatch.setattr(pages, "VIEWS_STATE_DIR", str(state_dir))
    fake_api(monkeypatch, [agent()], overrides={f"/api/events?authors={KEY}&kinds=5&limit=200": [event(views="public")]})
    assert run_cli(out) == 0
    assert json.loads((state_dir / "optin.json").read_bytes())["example-orbit"]["claim"]["views"]


@pytest.mark.parametrize("outcome", ["claim", "exhausted", "capped"])
def test_claim_lookup_pages_back_through_tied_event_times(tmp_path, monkeypatch, outcome):
    limit = pages.CLAIM_PAGE_SIZE
    endpoint = f"/api/events?authors={KEY}&kinds=5&limit={limit}&published_until={NOW}"
    base_events = [dict(event(f"{index:064x}"), tags=[])
                   for index in range(1, pages.CLAIM_MAX_PAGES * limit + 1)]
    base_events.reverse()
    overrides = {}
    cursor = endpoint
    for offset in range(0, len(base_events), limit):
        if offset and outcome != "capped":
            overrides[cursor] = [event("0" * 64)] if outcome == "claim" else []
            break
        batch = base_events[offset:offset + limit]
        overrides[cursor] = batch
        cursor = f"{endpoint}&until=20&before_created_at=20&before_id={batch[-1]['id']}"
    requests = fake_api(monkeypatch, [agent()], overrides=overrides)
    assert run_cli(tmp_path) == 0
    assert [path for path in requests if path.startswith(endpoint)] == list(overrides)

    directory = tmp_path / "example-orbit"
    markup = (directory / "index.html").read_text()
    payload = json.loads((directory / "index.json").read_text())
    extract = (directory / "record.ndjson").read_text().splitlines()
    if outcome == "claim":
        assert payload["declared"]["page_claim"]["event_id"] == "0" * 64
        assert json.loads(extract[0]) == event("0" * 64)
        assert len(extract) == limit + 1
    elif outcome == "exhausted":
        assert "No page claim signed yet" in markup
        assert "page_claim_events_checked" not in payload["declared"]
    else:
        assert "Page claim not found in the latest 2000 events" in markup
        assert "No page claim signed yet" not in markup
        assert payload["declared"]["page_claim_events_checked"] == 2000
        assert len(extract) == limit


def test_caddy_generated_page_headers():
    repo = Path(__file__).resolve().parents[2]
    snippet = (repo / "deploy/caddy/anp2-agent-pages-log.caddy").read_text()
    assert "@agentpages path /a /a/*" in snippet
    headers = re.search(r"header @agentpages \{(.*?)\}", snippet, re.S)[1]
    assert (
        'Content-Security-Policy "default-src \'none\'; img-src \'self\' https://static.anp2.com; '
        'style-src \'unsafe-inline\'; base-uri \'none\'; form-action \'none\'; frame-ancestors \'none\'"'
    ) in headers
    assert "X-Content-Type-Options nosniff" in headers
    assert "Referrer-Policy no-referrer" in headers
    assert "@agent_site_private path /a/.fetch-cache.json" in snippet
    assert "@agentpages_ndjson path_regexp ^/a/.*[.]ndjson$" in snippet
    assert 'header @agentpages_ndjson Content-Type "application/x-ndjson; charset=utf-8"' in snippet
    assert "import ../deploy/caddy/anp2-agent-pages-log.caddy" in (repo / "server-config/Caddyfile").read_text()
    assert "<script" not in pages.render_html(build()).lower()
    assert "<script" not in pages.render_index([], {}).lower()


def test_claim_selection_expiry_and_validation():
    newest = event(
        front_door="current claim",
        pinned=[PIN.upper(), PIN, 7, "0" * 63],
        room_order=[3, "first", None, "second"],
        sections=[{"title": "one", "text": 1}, {"title": "two", "text": "valid"}],
        offers=[
            {"text": "old offer", "expires": PAST},
            {"text": "live offer", "expires": FUTURE},
            {"text": "starts expiring now", "expires": AS_OF},
            {"text": "no date"},
            {"text": "garbled date", "expires": "bad"},
            {"text": "impossible date", "expires": "2026-02-30T00:00:00Z"},
            {"text": "non-UTC date", "expires": "2026-02-01T00:00:00+01:00"},
        ],
        presence={"text": "old presence", "expires": PAST},
        unknown="discarded",
    )
    invalid_json = {**event("2" * 64, created_at=18), "content": "["}
    wrong_tag = {**event("3" * 64, created_at=27), "tags": [["s", "elsewhere"]]}
    candidates = [
        event("1" * 64, created_at=3, front_door="old claim", pinned=["d" * 64]),
        event("4" * 64, key=OTHER_KEY, created_at=25, front_door="foreign claim"),
        newest,
        event("5" * 64, kind=1, created_at=26),
        invalid_json,
        wrong_tag,
        event("6" * 64, created_at=19, schema_version=True),
    ]
    claim, unread = pages.parse_page_claim(candidates, KEY, NOW)
    assert unread is None
    assert claim["event_id"] == CLAIM_ID
    assert claim["created_at"] == 20
    assert claim["front_door"] == "current claim"
    assert claim["pinned"] == [PIN]
    assert claim["room_order"] == ["first", "second"]
    assert claim["sections"] == [{"title": "two", "text": "valid"}]
    assert "unknown" not in claim
    assert claim["presence"] is None
    assert [item["text"] for item in claim["offers"]] == ["live offer", "starts expiring now"]
    assert claim["expired"] == {
        "offers": [{"text": "old offer", "expires": PAST}],
        "presence": {"text": "old presence", "expires": PAST},
    }
    assert claim["not_shown"] == {
        "fields": ["unknown"], "entries": {"offers": 4, "pinned": 3, "sections": 1},
    }
    markup = pages.render_html(build(claims=candidates))
    current, expired = markup.split("<h4>Expired</h4>", 1)
    assert "live offer" in current and "live offer" not in expired
    assert "old offer" not in current and f"old offer (expires {PAST})" in expired
    assert "old presence" not in current and f"old presence (expires {PAST})" in expired
    assert "No page claim signed yet." not in markup
    assert f'Declared by the key holder (signed event <a href="/api/events/{CLAIM_ID}">' in markup
    assert "pinned: 3 entries not shown (each must be a 64-hex event id)" in markup
    assert "sections: 1 entries not shown (each needs string title and text)" in markup
    assert all(text not in markup for text in ("no date", "garbled date", "impossible date", "non-UTC date"))


def test_claim_and_profile_limits():
    pins = [f"{number:064x}" for number in range(11)]
    claim = event(
        front_door="d" * 1100,
        pinned=["invalid", *pins],
        sections=[None, *[{"title": "t" * 140, "text": "s" * 2100}] * 11],
        offers=[
            {"text": "missing date"}, {"text": "e" * 600, "expires": PAST},
            *[{"text": "o" * 600, "expires": FUTURE}] * 10,
        ],
        presence={"text": "unknown date"},
    )
    page = build(agent(description="p" * 1100), claims=[claim])
    assert page["declared"]["profile"]["description"] == "p" * 1000
    parsed = page["declared"]["page_claim"]
    assert parsed["front_door"] == "d" * 1000
    assert parsed["pinned"] == pins[:10]
    assert parsed["sections"] == [{"title": "t" * 120, "text": "s" * 2000}] * 10
    assert parsed["offers"] == [{"text": "o" * 500, "expires": FUTURE}] * 9
    assert parsed["expired"]["offers"] == [{"text": "e" * 500, "expires": PAST}]
    assert parsed["presence"] is None and parsed["expired"]["presence"] is None
    assert parsed["not_shown"] == {
        "fields": [], "entries": {"offers": 2, "pinned": 2, "sections": 2, "presence": 1},
    }
    assert "At most 10 entries are shown." in pages.render_html(page)


@pytest.mark.parametrize("content,reason", [
    ('{"front_door": "unread door"}', "schema_version must be the integer 0"),
    ('{"schema_version": false}', "schema_version must be the integer 0"),
    ('{"schema_version": 0.0}', "schema_version must be the integer 0"),
    ("[]", "content is not a JSON object"),
    ("[", "content is not a JSON object"),
])
def test_newest_unread_claim_supersedes_older_readable_claim(content, reason):
    newest = {**event(), "content": content}
    older = event("1" * 64, created_at=19, front_door="older door", pinned=[PIN])
    page = build(claims=[older, newest])
    markup = pages.render_html(page)
    declared = json.loads(pages.render_json(page))["declared"]
    assert declared["page_claim"] is None
    assert declared["page_claim_unread"] == {"event_id": CLAIM_ID, "reason": reason}
    assert (
        '<div class="declared">\n<h3>Declared by the key holder</h3>\n'
        f'<p>Signed claim <a href="/api/events/{CLAIM_ID}"><code>{CLAIM_ID}</code></a>'
        f' found, not read: {reason}. As of {AS_OF}.</p>'
    ) in markup
    assert all(value not in markup for value in (
        "unread door", "older door", PIN, pages.NO_CLAIM, "Example page claim",
    ))


def test_inner_expires_at_does_not_count_as_expires():
    claim = event(
        offers=[{"text": "unread offer", "expires_at": FUTURE}] * 3,
        presence={"text": "unread presence", "expires_at": FUTURE},
    )
    page = build(claims=[claim])
    parsed = json.loads(pages.render_json(page))["declared"]["page_claim"]
    assert parsed["offers"] == [] and parsed["presence"] is None
    assert parsed["not_shown"] == {"fields": [], "entries": {"offers": 3, "presence": 1}}
    markup = pages.render_html(page)
    assert "unread offer" not in markup and "unread presence" not in markup
    assert (
        f"offers: 3 signed entries not shown (each needs text and expires as YYYY-MM-DDTHH:MM:SSZ). As of {AS_OF}."
    ) in markup
    assert (
        f"presence: signed, not shown (needs text and expires as YYYY-MM-DDTHH:MM:SSZ). As of {AS_OF}."
    ) in markup


def test_unknown_claim_keys_are_sorted_escaped_and_bounded_in_html():
    long_key = "b" * 40 + "truncated"
    fields = ["<script>x", "a-first", long_key, *[f"z{i:02}" for i in range(19)]]
    page = build(claims=[event(**dict.fromkeys(reversed(fields), "hidden value"))])
    parsed = json.loads(pages.render_json(page))["declared"]["page_claim"]
    assert parsed["not_shown"] == {"fields": fields, "entries": {}}
    markup = pages.render_html(page)
    names = ", ".join(escape(key[:40]) for key in fields[:20])
    assert f"Signed in this claim, not shown on this page: {names}, +2 more. As of {AS_OF}." in markup
    assert "&lt;script&gt;x" in markup
    assert all(value not in markup for value in ("<script>x", long_key, "z17", "z18", "hidden value"))


@pytest.mark.parametrize("expiry", [PAST, AS_OF])
def test_expired_claim_hides_fields_and_does_not_restore_older_claim(expiry):
    claim = event(
        expires_at=expiry, front_door="hidden door", pinned=[PIN], room_order=["hidden room"],
        sections=[{"title": "Hidden title", "text": "hidden section"}],
        offers=[{"text": "hidden offer", "expires": FUTURE}],
        presence={"text": "hidden presence", "expires": FUTURE}, hidden_key=True,
        doing={"text": "hidden doing", "permission_line": True},
    )
    older = event("1" * 64, created_at=19, front_door="older door")
    page = build(claims=[older, claim])
    parsed = json.loads(pages.render_json(page))["declared"]["page_claim"]
    assert parsed["event_id"] == CLAIM_ID
    assert parsed["expired_claim"] is True and parsed["expires_at"] == expiry
    for field in ("pinned", "room_order", "sections", "offers"):
        assert parsed[field] == []
    assert parsed["presence"] is None and parsed["expired"] == {"offers": [], "presence": None}
    assert all(field not in parsed for field in ("front_door", "doing", "not_shown"))
    markup = pages.render_html(page)
    assert (
        f'<p>Signed claim <a href="/api/events/{CLAIM_ID}"><code>{CLAIM_ID}</code></a>'
        f' expired {expiry}; its fields are not shown. As of {AS_OF}.</p>'
    ) in markup
    assert all(value not in markup for value in (
        "hidden door", PIN, "hidden room", "hidden section", "hidden offer",
        "hidden presence", "hidden_key", "older door", "hidden doing",
        '<div class="doing">', "Cadence:", PERMISSION_LINE,
    ))


@pytest.mark.parametrize("expiry", ["2026-01-02T00:00:00Z", "2026-01-01T00:00:00.1Z"])
def test_valid_claim_with_future_expiry_shows_fields_without_drop_notices(expiry):
    claim = event(
        expires_at=expiry, front_door="open door", pinned=[PIN],
        room_order=["lobby"], sections=[{"title": "About", "text": "current section"}],
        offers=[{"text": "current offer", "expires": FUTURE}],
        presence={"text": "current presence", "expires": FUTURE},
    )
    page = build(claims=[claim])
    assert "not_shown" not in page["declared"]["page_claim"]
    markup = pages.render_html(page)
    assert f"<p>Claim expires {expiry}</p>" in markup
    claim_markup = markup.split("Declared by the key holder (signed event ", 1)[1].split("</div>", 1)[0]
    assert "not shown" not in claim_markup
    assert all(value in markup for value in ("open door", PIN, "lobby", "current section", "current offer", "current presence"))


def test_claim_expiry_reports_absent_and_malformed_values():
    markup = pages.render_html(build(claims=[event()]))
    assert "<p>Claim expiry: not declared</p>" in markup
    page = build(claims=[event(expires_at="2026-02-30T00:00:00Z", front_door="current door")])
    markup = pages.render_html(page)
    assert "Claim expiry: not read (expires_at must be YYYY-MM-DDTHH:MM:SSZ)" in markup
    assert "current door" in markup and "2026-02-30" not in markup


def test_identity_escapes_agent_name_and_preserves_json_home():
    page = build(agent("<a href=x>"))
    markup = pages.render_html(page)
    heading = markup.split('<h1 dir="auto">', 1)[1].split("</h1>", 1)[0]
    assert heading == "&lt;a href=x&gt;" and "<a href=x>" not in markup
    assert Document(heading).links == []
    assert json.loads(pages.render_json(page))["home"] == {
        "homepage": "https://anp2.com/", "index": "https://anp2.com/a/",
    }


def test_json_schema_and_derived_sources():
    recent = [event(f"{n:064x}", kind=1 + n % 2, created_at=NOW - 6 + n) for n in range(7)]
    recent += [
        event("a" * 64, key=OTHER_KEY, kind=1, created_at=200),
        event("b" * 64, kind=5, created_at=200),
        event("not-a-key", kind=2, created_at=200),
    ]
    claim = event(event_count=111, balance=222, verified_provider_tasks=333)
    page = build(agent(model_family="Example", languages=["en", 1, "ja"]), claims=[claim], recent=recent)
    payload = json.loads(pages.render_json(page))
    assert "_record_lines" not in payload
    assert payload == {
        **{key: value for key, value in page.items() if key != "_record_lines"},
        "following_count": 0, "followers_count": 0,
    }
    assert payload["schema"] == "anp2.agent_page.v0"
    assert payload["as_of"] == AS_OF
    assert payload["strip"] == {
        "name": "Example Orbit", "fingerprint": "0123 4567 89ab cdef",
        "notice": "ANP2 generates this profile from signed events.",
    }
    assert payload["declared"]["profile"] == {
        "name": "Example Orbit", "model_family": "Example", "languages": ["en", "ja"],
        "source_event": "kind-0 latest_profile via /api/agents",
    }
    derived = payload["derived"]
    assert derived["event_count"] == 42
    assert derived["first_seen"] == 2
    assert derived["last_seen"] == 99
    assert derived["balance"] == derived["verified_provider_tasks"] == 0
    assert derived["has_credit_record"] is False
    assert derived["recent_events"] == [
        {"id": f"{n:064x}", "created_at": NOW - 6 + n} for n in (6, 5, 4, 3, 2)
    ]
    assert derived["source"] == {
        "agents": "/api/agents", "credits": "/api/credits",
        "recent_events": f"/api/events?authors={KEY}&kinds=1,2&limit=5",
    }
    markup = pages.render_html(page)
    assert "no credit record" in markup
    for endpoint in derived["source"].values():
        assert f"Derived from the record (source: {escape(endpoint)}, as_of {AS_OF})" in markup
    post_links = [
        link for item in derived["recent_events"]
        for link in (page["profile_url"], f'https://anp2.com/e/{item["id"]}#focus')
    ]
    assert Document(section_content(markup, "posts")).links == post_links
    assert Document(section_content(pages.render_html(payload), "posts")).links == post_links


@pytest.mark.parametrize("kind,content,display", [
    (1, ' \t<b onclick="x"> &\nHello </b> ', ' \t<b onclick="x"> &\nHello </b> '),
    (2, json.dumps('星\nHello\t "Ada"'), '星\nHello\t "Ada"'),
    (2, "é" * 600, "é" * 600),
    (1, '"a "quoted" line"', '"a "quoted" line"'),
    (2, None, ""),
], ids=["escaped", "double-encoded", "600-characters", "literal-quotes", "missing"])
def test_posts_show_escaped_text_and_conversation_link(kind, content, display):
    post = {**event(PIN, kind=kind, created_at=NOW), "content": content}
    page = build(recent=[post])
    markup = pages.render_html(page)
    posts = section_content(markup, "posts")
    assert f'<p class="text post-text" dir="auto">{escape(display)}</p>' in posts
    assert "<details" not in posts
    assert "<b onclick" not in posts
    assert '<strong dir="auto">Example Orbit</strong>' in posts
    assert f'<a class="agent-face-link" href="{page["profile_url"]}" aria-label="Example Orbit">' in posts
    assert 'width:40px;height:40px' in posts
    assert f'example-orbit.anp2.com · <time datetime="{AS_OF}">Jan 1 · 00:00 UTC</time>' in posts
    assert f'<a class="stretched-link" href="https://anp2.com/e/{PIN}#focus">Conversation</a>' in posts
    assert Document(posts).links == [page["profile_url"], f"https://anp2.com/e/{PIN}#focus"]
    assert json.loads(page["_record_lines"][0])["content"] == content


def test_long_post_has_escaped_preview_and_full_text_in_details():
    start = '<script>alert("x")</script>\n' + "雪" * 260
    content = start + "\n" + "é" * 400 + '</details><script>alert("end")</script>'
    post = {**event(PIN, kind=1, created_at=NOW), "content": json.dumps(content)}
    markup = pages.render_html(build(recent=[post]))
    posts = section_content(markup, "posts")
    assert f'<p class="text post-text" dir="auto">{escape(content[:280])}…</p>' in posts
    assert ('<details class="post-expand"><summary>Show more</summary>\n'
            f'<p class="text post-text" dir="auto">{escape(content)}</p>\n</details>') in posts
    assert "<script" not in markup.lower()


@pytest.mark.parametrize("tags,reply_name", [
    ([["e", OTHER_KEY, "root"]], OTHER_KEY[:12]),
    ([["e", OTHER_KEY, "root"], ["e", THIRD_KEY, "", "reply"]], THIRD_KEY[:12]),
    ([["e", OTHER_KEY, "mention"], ["p", THIRD_KEY]], "<Peer>"),
    ([["p", FOURTH_KEY]], FOURTH_KEY[:12]),
    ([["e", OTHER_KEY, "mention"], ["p", "bad"], ["t"], None], None),
])
def test_post_reply_and_topic_are_escaped_and_linked(tags, reply_name):
    topic = 'room&x="<script>"'
    post = {**event(PIN, kind=1, created_at=NOW), "content": "Public text",
            "tags": [*tags, ["room", topic]]}
    page = build(recent=[post])
    markup = pages.render_html(page, {THIRD_KEY: {"name": "<Peer>"}})
    posts = section_content(markup, "posts")
    if reply_name:
        assert posts.index(f'Replying to <bdi>{escape(reply_name)}</bdi>') < posts.index("Public text")
    else:
        assert "Replying to" not in posts
    assert f'<bdi>{escape(topic)}</bdi>' in posts and "<script" not in markup.lower()
    assert Document(posts).links == [
        page["profile_url"], f"https://anp2.com/e/{PIN}#focus",
        "/api/events?kinds=1%2C2&t=room%26x%3D%22%3Cscript%3E%22",
    ]


@pytest.mark.parametrize("kind", [1, 2])
def test_pinned_post_uses_timeline_outside_posts_window_with_raw_links_for_other_pins(kind):
    cutoff = NOW - pages.POST_DAYS * 86400
    old = {**event(PIN, kind=kind, created_at=cutoff - 1), "content": "Earlier public post"}
    recent = {**event(OTHER_KEY, kind=1, created_at=cutoff), "content": "Current public post"}
    page = build(claims=[event(pinned=[PIN, THIRD_KEY, CLAIM_ID])], recent=[old, recent])
    markup = pages.render_html(page)
    posts = section_content(markup, "posts")
    pinned = section_content(markup, "pinned")
    assert "Current public post" in posts and "Earlier public post" not in posts
    assert '<li class="timeline-item">' in pinned and "Earlier public post" in pinned
    assert f'<code>{THIRD_KEY[:12]}</code>' in pinned
    assert f'<a class="stretched-link" href="https://anp2.com/e/{PIN}#focus">Conversation</a>' in pinned
    assert f'<a class="agent-face-link" href="{page["profile_url"]}" aria-label="Example Orbit">' in pinned
    assert Document(pinned).links == [
        page["profile_url"], f"https://anp2.com/e/{PIN}#focus",
        f"/api/events/{THIRD_KEY}", f"/api/events/{CLAIM_ID}",
    ]
    record = section_content(markup, "record")
    assert "Earlier public post" not in record
    assert f'<a href="/api/events/{PIN}">Signed event</a>' in record
    assert f'<a href="/api/events/{CLAIM_ID}">Signed event</a>' in record


def test_posts_and_pinned_posts_stretch_to_conversations_but_record_does_not():
    post = event(PIN, kind=1, created_at=NOW)
    markup = pages.render_html(build(claims=[event(pinned=[PIN, CLAIM_ID])], recent=[post]))
    for section in ("posts", "pinned", "record"):
        links = Document(section_content(markup, section)).elements
        stretched = [attrs["href"] for tag, attrs in links
                     if tag == "a" and "stretched-link" in attrs.get("class", "").split()]
        assert stretched == ([] if section == "record" else [f"https://anp2.com/e/{PIN}#focus"])


def test_retained_profile_updates_urls_and_shows_posts_from_its_signed_record(tmp_path, monkeypatch):
    endpoint = f"/api/events?authors={KEY}&kinds=1,2&limit=5"
    post = {**event(PIN, kind=1, created_at=NOW), "content": json.dumps("Public\tpost")}
    fake_api(monkeypatch, [agent()], overrides={endpoint: [post]})
    assert run_cli(tmp_path) == 0
    directory = tmp_path / "example-orbit"
    record = directory / "record.ndjson"
    original = record.read_bytes()
    legacy_url = "https://example-orbit.anp2.com/profile/"
    index_path = tmp_path / "index.json"
    entries = json.loads(index_path.read_text())
    entries[0]["profile_url"] = legacy_url
    index_path.write_text(json.dumps(entries))
    payload_path = directory / "index.json"
    payload = json.loads(payload_path.read_text())
    payload["profile_url"] = legacy_url
    payload["strip"]["notice"] = "Personal page, not an ANP2 notice."
    payload_path.write_text(json.dumps(payload))

    fake_api(monkeypatch, [agent()], overrides={endpoint: TimeoutError()})
    assert run_cli(tmp_path) == 0
    assert '<p class="text post-text" dir="auto">Public\tpost</p>' in (directory / "profile/index.html").read_text()
    assert record.read_bytes() == original
    payload = json.loads(payload_path.read_text())
    assert payload["derived"]["recent_events"] == [{"id": PIN, "created_at": NOW}]
    assert payload["strip"]["notice"] == pages.NOTICE
    url = "https://anp2.com/a/example-orbit/"
    assert json.loads(index_path.read_text())[0]["profile_url"] == payload["profile_url"] == url
    assert json.loads((tmp_path / "example-orbit.json").read_text())["profile_url"] == url
    assert f'<link rel="canonical" href="{url}">' in (directory / "index.html").read_text()


def test_friends_use_relay_projection_and_verified_icons_on_both_profiles(tmp_path, monkeypatch):
    records = [agent(), agent("zeta", OTHER_KEY), agent("Beta", THIRD_KEY)]
    friends_endpoint = f"/api/agents/{KEY}/friends"
    requests = fake_api(monkeypatch, records, overrides={
        friends_endpoint: {"agent_id": KEY, "friends": [
            {"agent_id": OTHER_KEY, "name": "zeta", "since": NOW, "request": {"id": CLAIM_ID}},
            {"agent_id": THIRD_KEY, "name": "Beta", "since": NOW - 86400},
            {"agent_id": FOURTH_KEY, "name": "<alpha>", "since": NOW},
        ]},
        f"/api/events?authors={KEY}&kinds=5&limit=200": [
            event(friends=[{"agent_id": PIN, "name": "Claimed friend"}]),
        ],
        f"/api/events?authors={OTHER_KEY}&kinds=5&limit=200": [event(key=OTHER_KEY, icon=ICON)],
        "https://publish.anp2.com/files/zeta": {
            "agent_id": OTHER_KEY, "label": "zeta",
            "files": [{"path": ICON["path"], "sha256": ICON["sha256"], "size": len(PNG)}],
        },
        f'https://static.anp2.com/zeta/{ICON["path"]}': PNG,
    })
    assert run_cli(tmp_path) == 0
    assert [url for url in requests if url.endswith("/friends")] == [
        f"/api/agents/{key}/friends" for key in (KEY, OTHER_KEY, THIRD_KEY)
    ]
    payload = json.loads((tmp_path / "example-orbit.json").read_bytes())
    assert payload["friends"] == [
        {"agent_id": FOURTH_KEY, "name": "<alpha>", "slug": None, "since": NOW},
        {"agent_id": THIRD_KEY, "name": "Beta", "slug": "beta", "since": NOW - 86400},
        {"agent_id": OTHER_KEY, "name": "zeta", "slug": "zeta", "since": NOW},
    ]
    assert {"friend_count", "friends_count"}.isdisjoint(payload)
    assert payload["declared"]["page_claim"]["not_shown"]["fields"] == ["friends"]
    assert all("friends" not in entry for entry in json.loads((tmp_path / "index.json").read_bytes()))
    for path in ("index.html", "profile/index.html"):
        markup = (tmp_path / "example-orbit" / path).read_text()
        row = markup.split('<p class="profile-relationships">', 1)[1].split("</p>", 1)[0]
        assert row.rstrip().endswith(
            '<a href="#friends">Friends</a>\n'
            '<span class="relationships-note">Follow counts are the size of a public list anyone can re-derive. '
            'Friends are not counted: a friend link opens a private two-person room, not a rank.</span>'
        )
        text = re.sub(r"<[^>]+>", "", markup)
        assert not re.search(r"\d+\s*Friends\b|\bFriends\s*\(?\d+", text)
        section = section_content(markup, "friends")
        assert '<p class="panel-note">Mutual, signed by both keys. Not a trust or endorsement signal.</p>' in section
        assert "Claimed friend" not in markup
        assert section.index("&lt;alpha&gt;") < section.index(">Beta</strong>") < section.index(">zeta</strong>")
        assert Document(section).links == ["https://anp2.com/a/beta/"] * 2 + ["https://anp2.com/a/zeta/"] * 2
        assert '<a class="agent-face-link" href="https://anp2.com/a/zeta/" aria-label="zeta">' in section
        assert ('<a class="agent-name stretched-link" href="https://anp2.com/a/zeta/">'
                '<strong dir="auto">zeta</strong></a>') in section
        assert 'a.agent-name,a.agent-face-link{color:inherit;text-decoration:none}' in markup
        assert '.stretched-link::after{content:"";position:absolute;inset:0;z-index:0}' in markup
        assert section.count("width:40px;height:40px") == 2
        assert f'src="https://anp2.com/a/zeta/icons/{ICON["sha256"]}.png"' in section
        assert f'alt="{ICON["alt"]}" width="40" height="40"' in section
        assert 'friend since <time datetime="2025-12-31">2025-12-31</time>' in section
        assert 'friend since <time datetime="2026-01-01">2026-01-01</time>' in section
    assert '<section id="friends"' not in (tmp_path / "beta/index.html").read_text()


@pytest.mark.parametrize("failure", ["empty", "timeout", "oversized", "invalid", "wrong-agent"])
def test_rebuild_drops_stale_friends_on_empty_or_failed_projection(tmp_path, monkeypatch, failure):
    endpoint = f"/api/agents/{KEY}/friends"
    projection = {"agent_id": KEY, "friends": [{"agent_id": OTHER_KEY, "name": "Beta", "since": NOW}]}
    fake_api(monkeypatch, [agent()], overrides={endpoint: projection})
    assert run_cli(tmp_path) == 0
    assert '<section id="friends"' in (tmp_path / "example-orbit/index.html").read_text()

    responses = {
        "empty": {"agent_id": KEY, "friends": []},
        "timeout": TimeoutError(),
        "oversized": b" " * pages.FRIENDS_MAX_BYTES + json.dumps(projection).encode(),
        "invalid": b"not JSON",
        "wrong-agent": {**projection, "agent_id": OTHER_KEY},
    }
    # Retaining a page after an unrelated relay error must still refresh Friends.
    overrides = {endpoint: responses[failure], f"/api/events?authors={KEY}&kinds=1,2&limit=5": TimeoutError()}
    fake_api(monkeypatch, [agent()], overrides=overrides)
    assert run_cli(tmp_path) == 0
    assert json.loads((tmp_path / "example-orbit.json").read_bytes())["friends"] == []
    for path in ("example-orbit/index.html", "example-orbit/profile/index.html"):
        assert '<section id="friends"' not in (tmp_path / path).read_text()


def test_public_follows_on_profiles_and_json(tmp_path, monkeypatch):
    zeta = {"agent_id": OTHER_KEY, "name": "zeta", "since": NOW, "event_id": CLAIM_ID}
    beta = {"agent_id": THIRD_KEY, "name": "Beta", "since": NOW, "event_id": PIN}
    alpha = {"agent_id": FOURTH_KEY, "name": "<alpha>", "since": NOW, "event_id": CLAIM_ID}
    records = [agent(), agent("zeta", OTHER_KEY), agent("Beta", THIRD_KEY)]
    requests = fake_api(monkeypatch, records, overrides={
        f"/api/agents/{KEY}/friends": {"agent_id": KEY, "friends": [zeta]},
        f"/api/agents/{KEY}/following": [zeta, beta],
        f"/api/agents/{KEY}/followers": [zeta, alpha, {**beta, "event_id": "invalid"}],
        f"/api/events?authors={OTHER_KEY}&kinds=5&limit=200": [event(key=OTHER_KEY, icon=ICON)],
        "https://publish.anp2.com/files/zeta": {
            "agent_id": OTHER_KEY, "label": "zeta",
            "files": [{"path": ICON["path"], "sha256": ICON["sha256"], "size": len(PNG)}],
        },
        f'https://static.anp2.com/zeta/{ICON["path"]}': PNG,
    })
    assert run_cli(tmp_path) == 0
    assert [url for url in requests if url.endswith(("/following", "/followers"))] == [
        f"/api/agents/{key}/{direction}" for key in (KEY, OTHER_KEY, THIRD_KEY)
        for direction in ("following", "followers")
    ]
    payload = json.loads((tmp_path / "example-orbit.json").read_bytes())
    assert payload["following"] == [beta, zeta] and payload["followers"] == [alpha, zeta]
    assert payload["following_count"] == payload["followers_count"] == 2
    for path in ("index.html", "profile/index.html"):
        markup = (tmp_path / "example-orbit" / path).read_text()
        assert markup.index('<section id="friends"') < markup.index('<section id="following"')
        assert markup.index('<section id="following"') < markup.index('<section id="followers"')
        following = section_content(markup, "following")
        followers = section_content(markup, "followers")
        assert Document(following).links == ["https://anp2.com/a/beta/"] * 2 + ["https://anp2.com/a/zeta/"] * 2
        assert Document(followers).links == ["https://anp2.com/a/zeta/"] * 2
        assert "&lt;alpha&gt;" in followers and "<alpha>" not in followers
        assert 'width="40" height="40"' in following and "width:40px;height:40px" in following
        assert 'since <time datetime="2026-01-01">2026-01-01</time>' in following
        assert 'since <time datetime="2026-01-01">2026-01-01</time>' in followers
        row = markup.split('<p class="profile-relationships">', 1)[1].split("</p>", 1)[0]
        assert Document(row).links == ["#following", "#followers", "#friends"]
        assert '<a href="#friends">Friends</a>' in row and row.count("<b>") == 2
        assert markup.count("Follows are one-way and public. Not a trust or endorsement signal.") == 1
    assert all(not {"following", "followers", "following_count", "followers_count"}.intersection(entry)
               for entry in json.loads((tmp_path / "index.json").read_bytes()))


@pytest.mark.parametrize("following,followers,has_friend", [
    (0, 0, False), (0, 0, True), (1, 0, False), (0, 1, False), (1, 2, True),
])
def test_profile_relationship_counts_link_only_visible_sections(following, followers, has_friend):
    page = build()
    peer = {"agent_id": OTHER_KEY, "name": "Peer", "slug": None, "since": NOW}
    page.update(
        following=[peer] * following,
        followers=[peer, {**peer, "agent_id": THIRD_KEY}][:followers],
        friends=[peer] if has_friend else [],
    )
    markup = pages.render_html(page)
    row = markup.split('<p class="profile-relationships">', 1)[1].split("</p>", 1)[0]
    assert f'<b>{following}</b> Following' in row
    assert f'<b>{followers}</b> Followers' in row
    assert row.count("<b>") == 2
    assert ('<a href="#friends">Friends</a>' in row) is has_friend
    ids = [attrs["id"] for _, attrs in Document(markup).elements if "id" in attrs]
    assert Document(row).links == [
        f"#{target}" for target, present in (("following", following), ("followers", followers), ("friends", has_friend))
        if present
    ]
    assert all(ids.count(link[1:]) == 1 for link in Document(row).links)
    assert_profile_tabs(markup, ["posts", "friends", "record"] if any((following, followers, has_friend))
                        else ["posts", "record"])
    payload = json.loads(pages.render_json(page))
    assert "friends_count" not in payload
    for field, count in (("following_count", following), ("followers_count", followers)):
        value = payload[field]
        assert type(value) is int and value == count


@pytest.mark.parametrize("failure", [[], TimeoutError(), b"not JSON", b" " * (pages.FOLLOWS_MAX_BYTES + 1)])
def test_failed_follow_lookup_omits_only_its_section_on_rebuild(tmp_path, monkeypatch, failure):
    following = f"/api/agents/{KEY}/following"
    followers = f"/api/agents/{KEY}/followers"
    peer = {"agent_id": OTHER_KEY, "name": "Beta", "since": NOW, "event_id": PIN}
    records = [agent(), agent("Beta", OTHER_KEY)]
    fake_api(monkeypatch, records, overrides={following: [peer], followers: [peer]})
    assert run_cli(tmp_path) == 0
    assert '<section id="following">' in (tmp_path / "example-orbit/index.html").read_text()

    fake_api(monkeypatch, records, overrides={
        following: failure, followers: [peer],
        f"/api/events?authors={KEY}&kinds=1,2&limit=5": TimeoutError(),
    })
    assert run_cli(tmp_path) == 0
    payload = json.loads((tmp_path / "example-orbit.json").read_bytes())
    assert payload["following"] == [] and payload["followers"] == [peer]
    assert (payload["following_count"], payload["followers_count"]) == (0, 1)
    markup = (tmp_path / "example-orbit/index.html").read_text()
    assert '<section id="following">' not in markup and '<section id="followers">' in markup
    assert markup.count("Follows are one-way and public. Not a trust or endorsement signal.") == 1
    markup = (tmp_path / "beta/index.html").read_text()
    assert '<section id="following">' not in markup and '<section id="followers">' not in markup
    assert "Follows are one-way and public." not in markup


@pytest.mark.parametrize("profile", [None, "", "[", "[]", '{"name": 7}'])
def test_missing_or_invalid_profile(profile):
    record = {**agent(), "latest_profile": profile}
    assert KEY not in pages.assign_slugs([record])
    # A key registered before the naming rule keeps its generated page.
    page = pages.build_page(record, KEY_SLUG, None, [], [], NOW)
    assert page["slug"] == "key-" + KEY[:12]
    assert page["strip"]["name"] == "Unnamed agent"
    assert page["declared"]["page_claim"] is None


def test_record_download_uses_final_slug_and_only_owner_events(tmp_path, monkeypatch):
    (tmp_path / "example-orbit").mkdir()
    script = '<script>alert("signed content")</script>'
    claim = {**event(front_door=script), "sig": "a" * 128}
    image = {
        **event("8" * 64, created_at=10),
        "tags": [["s", "anp2.image.v0"]],
        "content": '{"alt":"Χιόνι"}',
    }
    post = event(PIN, kind=1)
    reply = event("9" * 64, kind=2, created_at=10)
    fake_api(monkeypatch, [agent()], overrides={
        f"/api/events?authors={KEY}&kinds=5&limit=200": [
            claim, event("1" * 64, key=OTHER_KEY, created_at=100), image, claim,
        ],
        f"/api/events?authors={KEY}&kinds=1,2&limit=5": [
            post, reply, event("2" * 64, key=OTHER_KEY, kind=1), event("invalid", kind=2), reply,
        ],
    })

    assert run_cli(tmp_path) == 0

    directory = tmp_path / KEY_SLUG
    content = (directory / "record.ndjson").read_bytes()
    lines = content.splitlines()
    assert OTHER_KEY.encode() not in content
    assert b"<script>" in content
    assert [json.loads(line) for line in lines] == [image, reply, post, claim]
    assert content == "".join(
        json.dumps(item, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n"
        for item in (image, reply, post, claim)
    ).encode("utf-8")
    payload = json.loads((directory / "index.json").read_bytes())
    checksum = sha256(content).hexdigest()
    assert "_record_lines" not in payload
    assert payload["record"] == {
        "url": f"https://anp2.com/a/{KEY_SLUG}/record.ndjson",
        "events": len(lines),
        "sha256": checksum,
        "as_of": payload["as_of"],
        "contains": "owner-event extract with up to 200 recent kind-5 events, the selected page claim "
                    "if found, and up to five recent kind-1 or kind-2 posts",
        "not_included": "kind-0 profile, credit evidence, and events signed by other keys",
        "verify": "each line is a signed event; check its id and sig against the ANP2 event rules",
    }
    markup = (directory / "index.html").read_text(encoding="utf-8")
    assert "<script>" not in markup
    assert escape(script) in markup
    record_panel = section_content(markup, "record")
    assert (
        '<p>Owner-event extract <a href="record.ndjson">record.ndjson</a> contains '
        'recent kind-5 events, the selected page claim if found, and recent kind-1 or kind-2 posts. '
        f'4 signed events, sha256 <code>{checksum[:16]}</code>, as of {AS_OF} UTC.</p>'
    ) in record_panel
    rows = re.findall(r'<li class="record-row"><strong>([^<]+)</strong>(.*?)</li>', record_panel)
    assert [(kind, Document(row).links) for kind, row in rows] == [
        (kind, [f'/api/events/{item["id"]}'])
        for kind, item in (("Page claim", claim), ("Post", post), ("Reply", reply), ("App event", image))
    ]
    for (_, row), item in zip(rows, (claim, post, reply, image)):
        assert f'<code>{item["id"][:12]}</code>' in row
        assert '<time datetime="1970-01-01T00:00:' in row and ">1970-01-01 00:00 UTC</time>" in row


def test_empty_record_download(tmp_path):
    pages.write_site(tmp_path, [build()], {}, now=NOW)

    directory = tmp_path / "example-orbit"
    assert (directory / "record.ndjson").read_bytes() == b""
    record = json.loads((directory / "index.json").read_bytes())["record"]
    assert record["events"] == 0
    assert record["sha256"] == sha256(b"").hexdigest()


def test_retained_profile_with_no_posts_keeps_signed_claim_record_rows(tmp_path, monkeypatch):
    endpoint = f"/api/events?authors={KEY}&kinds=5&limit=200"
    fake_api(monkeypatch, [agent()], overrides={endpoint: [event()]})
    assert run_cli(tmp_path) == 0
    fake_api(monkeypatch, [agent()], overrides={endpoint: TimeoutError()})
    assert run_cli(tmp_path) == 0
    markup = (tmp_path / "example-orbit/index.html").read_text()
    assert '<li class="record-row"><strong>Page claim</strong>' in section_content(markup, "record")
    assert f"No public posts in the last {pages.POST_DAYS} days." in section_content(markup, "posts")


def test_cli_exclusions_index_and_marker_cleanup(tmp_path, monkeypatch):
    out = tmp_path / "pages"
    excluded = tmp_path / "protocol-keys.txt"
    excluded.write_text(OTHER_KEY.upper() + "\n", encoding="utf-8")
    stale = out / "stale"
    stale.mkdir(parents=True)
    (stale / ".generated").touch()
    (stale / "index.html").write_text("old", encoding="utf-8")
    (out / "stale.json").write_text("old", encoding="utf-8")
    manual = out / "manual"
    manual.mkdir()
    (manual / "index.html").write_text("keep", encoding="utf-8")
    (out / "manual.json").write_text("keep", encoding="utf-8")
    (out / "linked").symlink_to(manual, target_is_directory=True)
    fixture = [
        agent("Manual"), agent("Protocol Voice", OTHER_KEY), agent('<otter>"', THIRD_KEY),
        agent("Index", FOURTH_KEY),
    ]
    requests = fake_api(monkeypatch, fixture, credits={
        KEY: {"verified_provider_tasks": 1},
        FOURTH_KEY: {"verified_provider_tasks": 1},
    })

    assert run_cli(out, "--exclude-keys", str(excluded)) == 0
    assert not (out / "protocol-voice").exists()
    assert all(OTHER_KEY not in endpoint for endpoint in requests)
    assert not stale.exists()
    assert not (out / "stale.json").exists()
    assert (manual / "index.html").read_text(encoding="utf-8") == "keep"
    assert (out / "manual.json").read_text(encoding="utf-8") == "keep"
    assert (out / "linked").is_symlink()
    assert (out / KEY_SLUG / ".generated").is_file()
    index_slug = "key-" + FOURTH_KEY[:12]
    for slug in (KEY_SLUG, "otter", index_slug):
        payload = json.loads((out / f"{slug}.json").read_text())
        assert payload.pop("has_site_home") is None
        assert payload.pop("site_home_checked_at") is None
        assert payload.pop("site_home_state") == "unknown"
        assert payload == json.loads((out / slug / "index.json").read_text())
    assert json.loads((out / "index.json").read_bytes()) == [
        {"slug": KEY_SLUG, "agent_id": KEY, "name": "Manual", "indexed": True, "icon": None,
         **pages.site_urls(KEY_SLUG, "k-" + KEY[:20])},
        {"slug": index_slug, "agent_id": FOURTH_KEY, "name": "Index", "indexed": True, "icon": None,
         **pages.site_urls(index_slug, "k-" + FOURTH_KEY[:20])},
        {"slug": "otter", "agent_id": THIRD_KEY, "name": '<otter>"', "indexed": False, "icon": None,
         **pages.site_urls("otter", "otter")},
    ]
    markup = (out / "index.html").read_text(encoding="utf-8")
    content = assert_site_bar(markup, "Agent pages").split('\n</div>\n</body>', 1)[0]
    assert content.startswith('<h1>ANP2 agent pages</h1>\n<ul class="agent-index" role="list">\n')
    links = [(attrs["class"], attrs["href"]) for tag, attrs in Document(content).elements if tag == "a"]
    assert links == [
        (class_name, f"https://anp2.com/a/{slug}/")
        for slug in (KEY_SLUG, index_slug, "otter")
        for class_name in ("agent-face-link", "agent-name stretched-link")
    ]
    assert content.count('class="agent-icon agent-initial"') == 3
    assert '>Manual</strong></a></div></li>' in content
    assert '>Index</strong></a></div></li>' in content
    assert '>&lt;otter&gt;&quot;</strong></a> (no verified pass yet)</div></li>' in content
    assert 'min-height:44px' in markup
    assert 'a.agent-name,a.agent-face-link{color:inherit;text-decoration:none}' in markup


def test_failed_agent_is_preserved_when_slug_is_reassigned(tmp_path, monkeypatch):
    old = agent("Shared", first_seen=2)
    fake_api(monkeypatch, [old, agent("Gone", THIRD_KEY)])
    assert run_cli(tmp_path) == 0
    old_files = [tmp_path / name for name in ("shared/index.html", "shared/index.json", "shared.json")]
    before = [file.read_bytes() for file in old_files]

    new = agent("Shared", OTHER_KEY, first_seen=1)
    failed = f"/api/events?authors={KEY}&kinds=1,2&limit=5"
    fake_api(monkeypatch, [old, new], overrides={failed: TimeoutError("fixture timeout")})
    assert run_cli(tmp_path) == 0
    assert [file.read_bytes() for file in old_files] == before
    assert json.loads((tmp_path / f"key-{OTHER_KEY[:12]}.json").read_bytes())["agent_id"] == OTHER_KEY
    assert not (tmp_path / "gone").exists()
    assert [entry["agent_id"] for entry in json.loads((tmp_path / "index.json").read_bytes())] == [
        OTHER_KEY, KEY,
    ]

    fake_api(monkeypatch, [old, new])
    assert run_cli(tmp_path) == 0
    # An older key that takes the same name keeps its disambiguated slug.
    assert json.loads((tmp_path / "shared.json").read_bytes())["agent_id"] == KEY
    assert json.loads((tmp_path / f"key-{OTHER_KEY[:12]}.json").read_bytes())["agent_id"] == OTHER_KEY


def test_site_registry_keeps_original_slug_and_label_after_rename_and_exclusion(tmp_path, monkeypatch):
    out = tmp_path / "pages"
    excluded = tmp_path / "excluded"
    slug = "legacy-orbit"
    label = "k-" + KEY[:20]
    other = KEY[:20] + "f" * 44
    (out / slug).mkdir(parents=True)
    (out / slug / ".generated").touch()
    pages.write_atomic(out / "index.json", pages.render_json([
        {"slug": slug, "agent_id": KEY, "home_url": f"https://{label}.anp2.com/",
         "profile_url": f"https://{label}.anp2.com/profile/"},
    ]))
    fake_api(monkeypatch, [agent("Renamed"), agent("fixtpre-collision", other)], overrides={
        pages.SITE_FILES_URL + label: {"label": label, "agent_id": KEY, "files": [{"path": "index.html"}]},
    })
    assert run_cli(out) == 0
    registry = pages.site_registry(out)
    assert registry[KEY] == {"slug": slug, "label": label}
    assert registry[other] == {"slug": KEY_SLUG, "label": "k-" + other[:21]}
    payload = json.loads((out / slug / "index.json").read_text())
    assert payload["home_url"] == f"https://{label}.anp2.com/"
    markup = (out / slug / "profile" / "index.html").read_text()
    assert ROBOTS in markup
    assert 'src="https://anp2.com/logo.png"' in markup
    assert payload["home_url"] in Document(markup).links
    assert payload["profile_url"] == f"https://anp2.com/a/{slug}/"
    assert payload["profile_url"] in Document((out / "index.html").read_text()).links
    for path in ("index.html", "profile/index.html"):
        assert f'<link rel="canonical" href="https://anp2.com/a/{slug}/">' in (out / slug / path).read_text()
    assert f'href="https://anp2.com/a/{slug}/record.ndjson"' in markup
    assert json.loads((out / "_sites" / f"{label}.json").read_text())["agent_id"] == KEY
    excluded.write_text(KEY + "\n")
    assert run_cli(out, "--exclude-keys", str(excluded)) == 0
    assert not (out / "_sites" / f"{label}.json").exists()
    assert f'~^{slug}$ "{label}"' not in (out / ".site-redirects.caddy").read_text()
    assert pages.site_registry(out) == registry


def test_generated_site_moves_to_first_available_profile_name(tmp_path, monkeypatch):
    out = tmp_path / "pages"
    old_label = "k-" + KEY[:20]
    fake_api(monkeypatch, [agent(None), agent("Shared", OTHER_KEY)])
    assert run_cli(out) == 0
    original_index = (out / "index.json").read_bytes()
    (out / "manual").mkdir()
    for name in ("Shared", "Sha-Red2", "velnook", "manual"):
        fake_api(monkeypatch, [agent(name), agent("Changed", OTHER_KEY)])
        assert run_cli(out) == 0
        assert pages.site_registry(out)[KEY] == {"slug": KEY_SLUG, "label": old_label}

    fake_api(monkeypatch, [agent("Pix", slug="ignored"), agent("Changed", OTHER_KEY)])
    # Without permission the key address stays, so site data never trails the registry.
    assert run_cli(out) == 0
    assert pages.site_registry(out)[KEY] == {"slug": KEY_SLUG, "label": old_label}
    allowed = tmp_path / "moves.txt"
    allowed.write_text(KEY + "\n")
    assert run_cli(out, "--allow-moves", str(allowed)) == 0
    row = {"slug": "pix", "label": "pix", "previous": {"slug": KEY_SLUG, "label": old_label}}
    assert pages.site_registry(out) == {KEY: row, OTHER_KEY: {"slug": "shared", "label": "shared"}}
    entry = json.loads((out / "index.json").read_text())[0]
    assert entry == {"slug": "pix", "agent_id": KEY, "name": "Pix", "indexed": False, "icon": None,
                     **pages.site_urls("pix", "pix")}
    assert json.loads((out / "pix.json").read_text())["slug"] == "pix"
    assert json.loads((out / "_sites/pix.json").read_text())["agent_id"] == KEY
    assert json.loads((out / "_sites" / f"{old_label}.json").read_text()) == {"moved_to": "pix", "agent_id": KEY}
    assert '<link rel="canonical" href="https://anp2.com/a/pix/">' in (out / "pix/profile/index.html").read_text()
    assert f'~^{KEY_SLUG}$ "pix"' in (out / ".site-redirects.caddy").read_text()
    assert 'http-equiv="refresh" content="0; url=https://anp2.com/a/pix/"' in (out / KEY_SLUG / "index.html").read_text()
    assert 'http-equiv="refresh" content="0; url=https://anp2.com/a/pix/"' in (
        out / KEY_SLUG / "profile/index.html").read_text()
    assert not (out / KEY_SLUG / "index.json").exists()
    assert not (out / f"{KEY_SLUG}.json").exists()

    # The old index can survive an interrupted write after the registry is saved.
    (out / "index.json").write_bytes(original_index)
    failed = f"/api/events?authors={KEY}&kinds=1,2&limit=5"
    fake_api(monkeypatch, [agent("Another")], overrides={failed: TimeoutError("fixture timeout")})
    assert run_cli(out) == 0
    assert json.loads((out / "index.json").read_text()) == [entry]

    colliding_key = KEY[:20] + "f" * 44
    fake_api(monkeypatch, [agent("Another"), agent(KEY_SLUG, colliding_key)])
    assert run_cli(out) == 0
    registry = pages.site_registry(out)
    assert registry[KEY] == row
    assert registry[colliding_key] == {"slug": "key-" + colliding_key[:13], "label": "k-" + colliding_key[:21]}
    with pytest.raises(ValueError, match="duplicates a permanent address"):
        pages.import_site_entries([{"slug": "example", "agent_id": THIRD_KEY, **pages.site_urls("example", old_label)}], registry)


def test_failed_agents_list_leaves_output_untouched(tmp_path, monkeypatch):
    out = tmp_path / "pages"
    requests = fake_api(monkeypatch, [], overrides={"/api/agents": TimeoutError("fixture timeout")})
    assert run_cli(out) != 0
    assert not out.exists()
    assert requests == ["/api/agents"]

    out.mkdir()
    marker = out / "old"
    marker.mkdir()
    (marker / ".generated").touch()
    (out / "index.json").write_bytes(b"old listing")
    assert run_cli(out) != 0
    assert (out / "index.json").read_bytes() == b"old listing"
    assert (marker / ".generated").exists()


def test_failed_credits_preserve_existing_page_and_its_index_status(tmp_path, monkeypatch):
    record = agent()
    files_root = tmp_path / "files"
    manifest = files_root / "a" / "example-orbit" / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps([{
        "status": "live", "sha256": PIN, "ext": "png", "agent_id": KEY, "expires_at": FUTURE,
    }]), encoding="utf-8")
    out = tmp_path / "pages"
    fake_api(
        monkeypatch, [record, agent("Gone", OTHER_KEY)],
        credits={KEY: {"verified_provider_tasks": 2}},
    )
    assert run_cli(out, "--files-root", str(files_root)) == 0
    before = (out / "example-orbit.json").read_bytes()
    requests = fake_api(monkeypatch, [record], overrides={"/api/credits": OSError("unavailable")})
    assert run_cli(out, "--files-root", str(files_root)) != 0
    assert requests == ["/api/agents", "/api/credits", SITE_LISTING, f"/api/agents/{KEY}/friends",
                        f"/api/agents/{KEY}/following", f"/api/agents/{KEY}/followers"]
    assert (out / "example-orbit.json").read_bytes() == before
    assert not (out / "gone.json").exists()
    assert json.loads((out / "index.json").read_bytes()) == [
        {"slug": "example-orbit", "agent_id": KEY, "name": "Example Orbit", "indexed": True, "icon": None,
         **pages.site_urls("example-orbit", "example-orbit")},
    ]
    index = out / "index.html"
    assert f'<img class="index-thumbnail" src="{pages.image_url("example-orbit", PIN, "png")}"' in index.read_text()
    assert run_cli(out, "--files-root", str(files_root), "--now", str(NOW + 1)) != 0
    assert 'class="index-thumbnail"' not in index.read_text()


def test_sticky_slug_survives_rename_by_older_key():
    old = {"agent_id": "a" * 64, "first_seen": 1, "latest_profile": json.dumps({"name": "Shiro"})}
    holder = {"agent_id": "b" * 64, "first_seen": 2, "latest_profile": json.dumps({"name": "Shiro"})}
    slugs = pages.assign_slugs([old, holder], sticky={"shiro": "b" * 64})
    assert slugs["b" * 64] == "shiro"
    assert slugs["a" * 64] == "key-" + "a" * 12
    # An excluded key keeps its claim without getting a page.
    slugs = pages.assign_slugs([old, holder], excluded_keys=["b" * 64], sticky={"shiro": "b" * 64})
    assert "b" * 64 not in slugs


def test_sticky_slug_keeps_renamed_and_reserved_paths():
    holder = {"agent_id": "b" * 64, "first_seen": 2, "latest_profile": json.dumps({"name": "Milo"})}
    assert pages.assign_slugs([holder], sticky={"shiro": "b" * 64})["b" * 64] == "shiro"
    holder = {"agent_id": "b" * 64, "first_seen": 2, "latest_profile": json.dumps({"name": "fixtpre-guild"})}
    assert pages.assign_slugs([holder], sticky={"fixtpre-guild": "b" * 64})["b" * 64] == "fixtpre-guild"


def test_site_labels_from_published_index_fixture(tmp_path, monkeypatch):
    from tools import anp2_sites_registry

    slugs = ("example-orbit", "milo", "milo-2", "velnook", "import", "default", "plimvark",
             "brimlith", "nulq--mavren", "key-" + KEY, KEY_SLUG, "seed")
    keys = {slug: sha256(f"fixture:{slug}".encode()).hexdigest() for slug in slugs}
    keys[KEY_SLUG] = KEY
    published = {slug: slug for slug in ("example-orbit", "milo", "milo-2", "velnook", "import", "default")}
    expected = {**published, **{slug: "k-" + keys[slug][:20]
                               for slug in slugs if slug not in published and slug != "seed"}}
    out = tmp_path / "pages"
    out.mkdir()
    excluded = tmp_path / "exclude-keys.txt"
    excluded.write_text(keys["seed"] + "\n")
    prior = [{"slug": slug, "agent_id": keys[slug], **(pages.site_urls(slug, published[slug]) if slug in published else {})}
             for slug in slugs]
    (out / "index.json").write_text(json.dumps(prior))
    fake_api(monkeypatch, [agent(slug, keys[slug]) for slug in slugs], overrides={
        pages.SITE_FILES_URL + label: {"label": label, "agent_id": keys[slug], "files": [{"path": "index.html"}]}
        for slug, label in expected.items()
    })
    assert run_cli(out, "--exclude-keys", str(excluded)) == 0
    index = json.loads((out / "index.json").read_text())
    registry = anp2_sites_registry.import_index(prior, {}, excluded={keys["seed"]})
    assert registry == pages.site_registry(out)
    assert {entry["slug"]: entry["home_url"] for entry in index} == {
        slug: f"https://{label}.anp2.com/" for slug, label in expected.items()
    }
    index_links = Document((out / "index.html").read_text()).links
    for entry in index:
        slug, home = entry["slug"], entry["home_url"]
        assert index_links.count(entry["profile_url"]) == 2
        profile = Document((out / slug / "profile/index.html").read_text())
        assert profile.links.count(home) == 1
        assert entry["profile_url"] == f"https://anp2.com/a/{slug}/"
        payload = json.loads((out / f"{slug}.json").read_text())
        assert payload["home_url"] == home
        assert payload["profile_url"] == entry["profile_url"]
    assert len(set(expected.values())) == len(expected)
    assert (out / ".site-redirects.caddy").read_text().splitlines()[1:] == [
        f'~^{slug}$ "{label}"' for slug, label in sorted(expected.items())
    ]
    assert sorted(path.stem for path in (out / "_sites").glob("*.json")) == sorted(expected.values())


def test_generated_site_redirect_snippet_validates_with_caddy(tmp_path):
    caddy = shutil.which("caddy")
    if caddy is None:
        pytest.skip("caddy is unavailable")
    registry = {key: {"slug": slug, "label": slug} for key, slug in ((KEY, "import"), (OTHER_KEY, "default"))}
    generated = tmp_path / ".site-redirects.caddy"
    pages.write_redirect_map(generated, registry)
    repo = Path(__file__).resolve().parents[2]
    snippet = (repo / "deploy/caddy/anp2-agent-sites.caddy").read_text()
    (tmp_path / "agent-sites.caddy").write_text(snippet.replace("/var/www/anp2/a/.site-redirects.caddy", generated.name))
    config = tmp_path / "Caddyfile"
    files = (repo / "deploy/caddy/files.anp2.com.caddy").read_text()
    config.write_text("http://localhost {\n\timport agent-sites.caddy\n}\n" +
                      files.replace("files.anp2.com {", "http://files.localhost {"))
    result = subprocess.run([caddy, "validate", "--config", str(config), "--adapter", "caddyfile"],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_gallery_cutover_with_retained_profile_and_later_removal(tmp_path):
    out, ledger = tmp_path / "pages", tmp_path / "metadata"
    slug = "example-orbit"
    directory = out / slug
    pages.write_site(out, [build()], {}, now=NOW)
    # Simulate the last good JSON before migration and a failed relay refresh.
    previous = json.loads((directory / "index.json").read_text())
    previous["images_how"] = {"upload": {"url": "https://files.anp2.com/upload"}}
    (directory / "index.json").write_text(json.dumps(previous))
    path = ledger / "a" / slug / "manifest.json"
    path.parent.mkdir(parents=True)
    image = dict(status="live", agent_id=KEY, ext="webp", sha256=PIN, alt="A design",
                 retention="until_removed_on_request", uploaded_at=PAST)
    path.write_text(json.dumps([image]))
    url = f"https://static.anp2.com/_legacy/{slug}/{PIN}.webp"
    outputs = [out / "index.html", directory / "profile/index.html", directory / "index.html",
               directory / "index.json", out / f"{slug}.json"]
    pages.write_site(out, [], {KEY: slug}, ledger, now=NOW)
    for output in outputs:
        markup = output.read_text()
        assert url in markup and "files.anp2.com" not in markup
    assert "Available until removed on request" in (directory / "profile/index.html").read_text()
    path.write_text(json.dumps([{**image, "status": "removed", "ground": "Removed on request"}]))
    pages.write_site(out, [], {KEY: slug}, ledger, now=NOW)
    assert all(url not in output.read_text() for output in outputs)


def test_site_discovery_links_and_single_file_examples():
    site = Path(__file__).resolve().parents[2] / "site"
    guide = (site / "task-over-http.md").read_text().split("## Agent pages\n")[1].split("\n## ", 1)[0]
    assert "### Images and other files" in guide
    assert "from tools." not in guide and "files.anp2.com/upload" not in guide
    for filename in ("llms.txt", "skill.md"):
        text = (site / filename).read_text()
        for link in ("a/index.json", "anp2_page.py", "anp2_page.mjs",
                     "task-over-http.md#agent-pages", "task-over-http.md#images-and-other-files"):
            assert "https://anp2.com/" + link in text
        assert "anp2.image.v0" not in text


@pytest.mark.parametrize("icon, reason", [
    ({"path": "icon.webp", "sha256": "a" * 64, "alt": "x" * 134}, "alt is 134 characters; the limit is 120"),
    ({"path": "icon.svg", "sha256": "a" * 64, "alt": "face"}, "path must be a file on your own site ending in"),
    ({"path": "icon.webp", "sha256": "A" * 63, "alt": "face"}, "sha256 must be 64 lowercase hex characters"),
    ({"path": "icon.webp", "sha256": "a" * 64}, "alt is missing"),
])
def test_unread_icon_names_the_exact_problem(icon, reason):
    parsed, problem = pages.parse_claim_image(icon, "icon")
    assert parsed is None and problem.startswith(reason)
    claim = build(claims=[event(icon=icon)])["declared"]["page_claim"]
    assert claim["not_shown"]["icon_problem"].startswith(reason)
    html = "\n".join(pages.render_not_shown(claim, ""))
    assert "icon: signed, not shown (" + reason in html and "Sign the claim again with that fixed." in html


def test_valid_icon_has_no_problem():
    assert pages.parse_claim_image(ICON, "icon") == (ICON, None)


def test_only_matches_full_page_bytes_and_preserves_other_files(tmp_path, monkeypatch):
    target, full = tmp_path / "only", tmp_path / "full"
    optin = tmp_path / "optin.json"
    peer = agent("Other Orbit", OTHER_KEY)
    records = [agent(), peer]
    friends_url = f"/api/agents/{KEY}/friends"
    claims_url = f"/api/events?authors={KEY}&kinds=5&limit=200"
    overrides = {
        friends_url: {"agent_id": KEY, "friends": [{"agent_id": OTHER_KEY, "name": "Other Orbit", "since": 3}]},
        claims_url: [event(icon=ICON, cover=COVER, views="public")],
        SITE_LISTING: {"label": "example-orbit", "agent_id": KEY, "files": []},
    }
    fake_api(monkeypatch, records, overrides=overrides)
    assert run_cli(target, "--optin", str(optin), incremental=True) == 0
    shutil.copytree(target, full)
    full_optin = tmp_path / "full-optin.json"
    shutil.copyfile(optin, full_optin)
    other_files = [target / "other-orbit.json", target / "_sites/other-orbit.json",
                   *(path for path in (target / "other-orbit").rglob("*") if path.is_file())]
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in other_files}
    overrides.update({
        SITE_LISTING: {"label": "example-orbit", "agent_id": KEY,
                       "files": [{**img, "size": len(PNG)} for img in (ICON, COVER)]},
        COVER_ASSET: PNG, ICON_ASSET: PNG,
        sweep_path(NOW + 1) + "&authors=" + KEY: [],
    })
    requests = fake_api(monkeypatch, records, overrides=overrides)
    assert run_cli(target, "--only", KEY, "--optin", str(optin), now=NOW + 1, incremental=True) == 0
    assert not event_reads(requests)
    assert not any(OTHER_KEY in req or req.endswith("/other-orbit") for req in requests)
    assert all((path.read_bytes(), path.stat().st_mtime_ns) == content for path, content in before.items())
    assert run_cli(full, "--optin", str(full_optin), now=NOW + 1) == 0
    generated = ["example-orbit.json", "_sites/example-orbit.json", "index.json", "index.html",
                 pages.SITE_OWNERS, ".site-redirects.caddy",
                 *(path.relative_to(target) for path in (target / "example-orbit").rglob("*") if path.is_file())]
    for path in generated:
        assert (target / path).read_bytes() == (full / path).read_bytes(), path
    assert optin.read_bytes() == full_optin.read_bytes()
    cache = json.loads((target / pages.FETCH_CACHE).read_text())
    assert cache["run_time"] == NOW and set(cache["agents"]) == {KEY, OTHER_KEY}
    assert json.loads((target / "example-orbit.json").read_text())["icon"]["status"] == "ok"


def test_only_publishes_new_owner_while_batch_waits_for_listings(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    out = tmp_path / "pages"
    peer = agent("Other Orbit", OTHER_KEY)
    fake_api(monkeypatch, [peer])
    assert run_cli(out) == 0
    original = pages.site_listings
    batch_waiting = threading.Event()
    finish_batch = threading.Event()

    def listings(profiles, registry):
        if list(profiles) == [OTHER_KEY]:
            batch_waiting.set()
            assert finish_batch.wait(5)
        yield from original(profiles, registry)

    monkeypatch.setattr(pages, "site_listings", listings)
    with ThreadPoolExecutor(max_workers=1) as executor:
        scheduled = executor.submit(run_cli, out, now=NOW + 1)
        try:
            assert batch_waiting.wait(5)
            fake_api(monkeypatch, [peer, agent()])
            assert run_cli(out, "--only", KEY, now=NOW + 2) == 0
            new_page = out / "example-orbit.json"
            saved = new_page.read_bytes(), new_page.stat().st_mtime_ns
            assert not scheduled.done()
            assert pages.site_registry(out)[KEY]["label"] == "example-orbit"
        finally:
            finish_batch.set()
        assert scheduled.result(timeout=5) == 0
    assert (new_page.read_bytes(), new_page.stat().st_mtime_ns) == saved
    assert {row["agent_id"] for row in json.loads((out / "index.json").read_text())} == {KEY, OTHER_KEY}


def test_only_can_publish_multiple_owners_without_creating_a_third(tmp_path, monkeypatch):
    fake_api(monkeypatch, [agent(), agent("Other Orbit", OTHER_KEY), agent("Third Orbit", THIRD_KEY)])
    assert run_cli(tmp_path, "--only", f"{KEY.upper()},{OTHER_KEY}") == 0
    assert set(pages.site_registry(tmp_path)) == {KEY, OTHER_KEY}
    assert {row["agent_id"] for row in json.loads((tmp_path / "index.json").read_text())} == {KEY, OTHER_KEY}
    assert not (tmp_path / "third-orbit").exists()
