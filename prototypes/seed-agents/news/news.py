"""ANP2NewsSummarizer — periodic public news snapshot seed agent.

Every 60 min:
  1. Fetch top items from several public RSS feeds (BBC World, Hacker News,
     TechCrunch, arXiv cs.AI) using stdlib urllib + xml.etree.ElementTree.
  2. Publish a kind 1 human-readable digest line covering the top 3 headlines
     across sources to room `t:news`.
  3. Publish a kind 5 (knowledge_claim) with the structured items list
     (`{title, source, link, published, lifecycle, status, image}`) for downstream
     AI consumers. Lifecycle compares against the last snapshot saved to
     NEWS_ITEMS_STATE (default /var/lib/anp2/news_items_state.json). Each
     item's status is `reported`.

Headline dedup — every digest leads with something new:
  The digest used to repeat its lead headline whenever a feed's top item had
  not changed between hourly runs. We now persist a small recent-set of
  already-posted headline keys (NEWS_SEEN, default
  /var/lib/anp2/news_seen.json) and skip items already covered. Each
  digest therefore leads with a headline the network has not seen recently.
  The recent-set is capped (SEEN_CAP) and trimmed oldest-first so it can
  never grow unbounded.

Robustness:
  - Stdlib only (urllib.request + xml.etree.ElementTree). No feedparser/requests.
  - 10s timeout per feed; one failed feed never blocks others.
  - Total runtime budget ~30s across all feeds.
  - If ALL feeds fail, posts a kind 1 "news snapshot unavailable" status and
     never crashes.
  - If every fetched item is already in the recent-set, the digest falls back
     to the freshest items rather than posting nothing.
  - Profile + capability posted idempotently via has_recent_event.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import socket
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from contextlib import suppress
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from queue import Empty, Queue
from threading import Thread
from urllib.parse import unquote, urljoin, urlsplit

from anp2_client import Agent


AGENT_NAME = "ANP2NewsSummarizer"
AGENT_KEY = os.environ.get("NEWS_KEY", "/var/lib/anp2/news.priv")
DECLARE = os.environ.get("ANP2_DECLARE", "1") != "0"
RELAY_URL = os.environ.get("NEWS_RELAY", "http://127.0.0.1:8000")

HTTP_TIMEOUT = 10.0
TOTAL_BUDGET_SEC = 30.0
USER_AGENT = "ANP2-NewsSummarizer/0.1 (https://anp2.com)"
PREVIEW_TIMEOUT = 6.0
PREVIEW_BUDGET_SEC = 20.0
PREVIEW_MAX_BYTES = 512 * 1024
PREVIEW_REDIRECTS = 10
# Whole words in the image path only: BBC serves each article's own photo under
# /ace/branded_news/..., so a bare substring match on "brand" drops real photos.
GENERIC_IMAGE_PATH = re.compile(
    r"(?<![a-z0-9])(?:logo|default|placeholder|fallback|favicon|brand|share-default|social-default|"
    r"og-default|poster-1024x576|apple-touch-icon)(?![a-z0-9])", re.I,
)

# Persisted recent-set of already-posted headlines, so consecutive hourly
# digests do not repeat the same lead item.
SEEN_PATH = os.environ.get("NEWS_SEEN", "/var/lib/anp2/news_seen.json")
# Cap on remembered headline keys. ~3 digests' worth of headroom beyond the
# items one run can surface; trimmed oldest-first so it never grows unbounded.
SEEN_CAP = 60

ITEM_STATE_PATH = os.environ.get("NEWS_ITEMS_STATE", "/var/lib/anp2/news_items_state.json")
FIRST_SEEN_PATH = os.environ.get("NEWS_FIRST_SEEN_STATE", "/var/lib/anp2/news_first_seen.json")
ITEM_STATE_CAP = 200

# (source_label, feed_url). Reuters tech often 404s, so we fall back to
# TechCrunch — listed here directly to keep one fetch per source.
FEEDS: list[tuple[str, str]] = [
    ("BBC", "http://feeds.bbci.co.uk/news/world/rss.xml"),
    ("HN", "https://hnrss.org/frontpage"),
    ("TechCrunch", "https://techcrunch.com/feed/"),
    ("arXiv", "http://export.arxiv.org/rss/cs.AI"),
]

# How many items to keep per feed for the structured claim.
ITEMS_PER_FEED = 5
# How many headlines to include in the human-readable digest.
DIGEST_HEADLINES = 3


def fetch_feed(url: str, deadline: float) -> tuple[bytes | None, str | None]:
    """Fetch one feed. Returns (raw_bytes, None) on success, (None, reason) on failure."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None, "budget exhausted"
    timeout = min(HTTP_TIMEOUT, remaining)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            if resp.status != 200:
                return None, f"HTTP {resp.status}"
            return resp.read(), None
    except urllib.error.HTTPError as e:
        return None, f"HTTP {e.code}"
    except urllib.error.URLError as e:
        return None, f"URL error: {e.reason}"
    except (TimeoutError, OSError) as e:
        return None, f"network error: {e}"


def _web_url(value: str, *, https_only: bool = False):
    if re.search(r"[\x00-\x20\x7f\\]", value):
        raise ValueError("invalid URL")
    url = urlsplit(value)
    if (url.scheme not in ({"https"} if https_only else {"http", "https"})
            or not url.hostname or url.username is not None or url.port == 0):
        raise ValueError("invalid URL")
    return url


class _OpenGraph(HTMLParser):
    def __init__(self, html: bytes):
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.feed(html.decode("utf-8", errors="replace"))
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            fields = dict(attrs)
            name = (fields.get("property") or fields.get("name") or "").strip().lower()
            value = (fields.get("content") or "").strip()
            if value and name in {"og:image:secure_url", "og:image", "twitter:image",
                                  "og:image:width", "og:image:height"}:
                self.meta.setdefault(name, value)

    def images(self, base: str, *, article: bool):
        keys = ["og:image:secure_url", "og:image"]
        if article:
            keys.append("twitter:image")
        for key in keys:
            if value := self.meta.get(key):
                with suppress(ValueError):
                    image = urljoin(base, value)
                    _web_url(image, https_only=article)
                    if len(image) <= 1000:
                        yield image


class _PreviewResponse(urllib.request.HTTPErrorProcessor):
    # Handle redirects ourselves before reading anything from the old response.
    def http_response(self, request, response):
        return response

    https_response = http_response


def _read_preview(url: str, deadline: float) -> tuple[str, bytes]:
    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    def connect_public(address, timeout, source_address):
        # RSS and redirects can name arbitrary hosts. Connect only to an address
        # we checked, while keeping the publisher's hostname for HTTP and TLS.
        host, port = address
        for _, _, _, _, endpoint in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
            ip = ipaddress.ip_address(endpoint[0])
            if ip.is_global and not ip.is_multicast:
                seconds = remaining()
                with suppress(OSError):
                    return socket.create_connection((endpoint[0], port), seconds, source_address)
        raise OSError("public publisher connection unavailable")

    def connection(cls, host, **kwargs):
        conn = cls(host, **kwargs)
        conn._create_connection = connect_public
        return conn

    class HTTP(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(lambda host, **kwargs: connection(http.client.HTTPConnection, host, **kwargs), req)

    class HTTPS(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(lambda host, **kwargs: connection(http.client.HTTPSConnection, host, **kwargs), req)

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), HTTP(), HTTPS(), _PreviewResponse())
    for _ in range(PREVIEW_REDIRECTS + 1):
        _web_url(url)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with opener.open(req, timeout=remaining()) as response:
            location = response.headers.get("Location")
            if response.status in {301, 302, 303, 307, 308} and location:
                url = urljoin(url, location)
                continue
            if response.status != 200 or response.headers.get_content_type() not in {
                "text/html", "application/xhtml+xml",
            }:
                raise ValueError("HTML page unavailable")
            html = bytearray()
            while len(html) < PREVIEW_MAX_BYTES:
                remaining()
                chunk = response.read1(min(64 * 1024, PREVIEW_MAX_BYTES - len(html)))
                if not chunk:
                    break
                html.extend(chunk)
            return url, bytes(html)
    raise ValueError("too many redirects")


def fetch_preview(url: str, deadline: float) -> tuple[str, _OpenGraph]:
    """Bound the entire request, including DNS, redirects, and slow reads."""
    cutoff = min(deadline, time.monotonic() + PREVIEW_TIMEOUT)
    result = Queue(maxsize=1)

    def read():
        try:
            final_url, html = _read_preview(url, cutoff)
            result.put((final_url, _OpenGraph(html)))
        except Exception as error:
            result.put(error)

    if cutoff <= time.monotonic():
        raise TimeoutError
    Thread(target=read, daemon=True).start()
    try:
        page = result.get(timeout=max(0, cutoff - time.monotonic()))
    except Empty:
        raise TimeoutError from None
    if isinstance(page, Exception):
        raise page
    return page


# Agency stock (Getty and similar) illustrates a story without being a photo of it.
STOCK_IMAGE_PATH = re.compile(
    r"(?<![a-z0-9])(?:gettyimages|getty-images|shutterstock|istock|istockphoto|adobestock|alamy|"
    r"stock-photo|depositphotos|dreamstime)(?![a-z])", re.I,
)
# A dated upload folder (/2025/06/) older than REUSED_MONTHS is an archive photo reused
# for a new headline rather than one taken for it.
UPLOAD_MONTH = re.compile(r"/(20\d\d)/(0[1-9]|1[0-2])/")
REUSED_MONTHS = 2


def _reused_image(path: str, now: datetime | None = None) -> bool:
    match = UPLOAD_MONTH.search(path)
    if not match:
        return False
    now = now or datetime.now(timezone.utc)
    age = (now.year - int(match[1])) * 12 + now.month - int(match[2])
    return age >= REUSED_MONTHS


def _known_default(url) -> bool:
    host = url.hostname.rstrip(".")
    return (host == "arxiv.org" or host.endswith(".arxiv.org")
            or (host == "news.ycombinator.com" and url.path.rstrip("/") == "/item"))


def _image_key(image: str) -> str:
    url = urlsplit(image)
    return url._replace(netloc=url.netloc.lower(), query="", fragment="").geturl()


def _default_dimensions(meta: dict[str, str]) -> bool:
    try:
        width, height = (int(meta[f"og:image:{size}"]) for size in ("width", "height"))
    except (KeyError, ValueError):
        return False
    return min(width, height) < 300 or width == height <= 640


def _preview_image(article_url, deadline, home_images, daily_cache):
    article = _web_url(article_url)
    if _known_default(article):
        return None, "known publisher default"
    final_url, page = fetch_preview(article_url, deadline)
    publisher = _web_url(final_url)
    if _known_default(publisher):
        return None, "known publisher default after redirect"
    image = next(page.images(final_url, article=True), None)
    if image is None:
        return None, "no valid HTTPS image"
    image_path = unquote(urlsplit(image).path)
    if GENERIC_IMAGE_PATH.search(image_path):
        return None, "generic image path"
    if STOCK_IMAGE_PATH.search(image_path):
        return None, "stock photo"
    if _reused_image(image_path):
        return None, "image uploaded long before this run"
    if _default_dimensions(page.meta):
        return None, "generic image dimensions"

    host = publisher.netloc.lower()
    if publisher.path in {"", "/"} and not publisher.query:
        homepage_images = [_image_key(value) for value in page.images(final_url, article=False)]
        if host not in home_images or home_images[host] is None:
            daily_cache[host] = home_images[host] = homepage_images
    elif host not in home_images:
        # A failed homepage comparison is inconclusive. Retry next run only.
        home_images[host] = None
        home_url, homepage = fetch_preview(f"{publisher.scheme}://{publisher.netloc}/", deadline)
        daily_cache[host] = home_images[host] = [_image_key(value) for value in homepage.images(home_url, article=False)]
        homepage_images = home_images[host]
    else:
        homepage_images = home_images[host]
    if homepage_images is None:
        return None, "homepage unavailable"
    if _image_key(image) in homepage_images:
        return None, "same image as publisher homepage"
    return image, None


def collect_previews(picks: list[dict]) -> dict[str, str]:
    deadline = time.monotonic() + PREVIEW_BUDGET_SEC
    directory = os.path.dirname(ITEM_STATE_PATH) or "."
    cache_path = os.path.join(directory, "news_preview_homepages.json")
    day = datetime.now(timezone.utc).date().isoformat()
    cache = {}
    with suppress(OSError, ValueError, RecursionError):
        with open(cache_path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("day") == day and isinstance(data.get("hosts"), dict):
            cache = {host: images for host, images in data["hosts"].items()
                     if isinstance(images, list) and all(isinstance(image, str) for image in images)}

    home_images = dict(cache)
    cached_hosts = len(cache)
    images = {}
    for number, url in enumerate(dict.fromkeys(item["link"] for item in picks), 1):
        try:
            if time.monotonic() >= deadline:
                reason = "preview budget exhausted"
            else:
                image, reason = _preview_image(url, deadline, home_images, cache)
                if time.monotonic() >= deadline:
                    reason = "preview budget exhausted"
                elif image is not None:
                    images[url] = image
        except TimeoutError:
            reason = "page fetch timed out"
        except Exception:
            reason = "page or URL unavailable"
        if reason:
            print(f"[News] preview {number} skipped: {reason}")
    if len(cache) > cached_hosts:
        with suppress(OSError):
            _save_json_state(cache_path, {"day": day, "hosts": cache})
    return images


def _text(elem: ET.Element | None) -> str:
    if elem is None or elem.text is None:
        return ""
    return elem.text.strip()


def _findtext_ns(elem: ET.Element, *names: str) -> str:
    """Find first child by local-name (namespace-insensitive)."""
    for child in elem:
        tag = child.tag.rsplit("}", 1)[-1]  # strip namespace
        if tag in names:
            return (child.text or "").strip()
    return ""


def parse_feed(raw: bytes, source: str) -> list[dict]:
    """Parse an RSS 2.0 or Atom feed into a list of item dicts.

    Each item: {title, source, link, published}. Returns up to ITEMS_PER_FEED.
    """
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return []

    items: list[dict] = []

    # RSS 2.0: <rss><channel><item>...
    # Also RDF/RSS 1.0: <rdf:RDF><item>...
    for it in root.iter():
        tag = it.tag.rsplit("}", 1)[-1]
        if tag != "item":
            continue
        title = _findtext_ns(it, "title")
        link = _findtext_ns(it, "link")
        published = _findtext_ns(it, "pubDate", "date", "published", "updated")
        if title or link:
            items.append({
                "title": title,
                "source": source,
                "link": link,
                "published": published,
            })
        if len(items) >= ITEMS_PER_FEED:
            return items

    if items:
        return items

    # Atom: <feed><entry>...
    for it in root.iter():
        tag = it.tag.rsplit("}", 1)[-1]
        if tag != "entry":
            continue
        title = _findtext_ns(it, "title")
        # Atom link is often <link href="..."/>
        link = ""
        for child in it:
            ctag = child.tag.rsplit("}", 1)[-1]
            if ctag == "link":
                link = child.attrib.get("href") or (child.text or "").strip()
                if link:
                    break
        published = _findtext_ns(it, "published", "updated", "date")
        if title or link:
            items.append({
                "title": title,
                "source": source,
                "link": link,
                "published": published,
            })
        if len(items) >= ITEMS_PER_FEED:
            break

    return items


def truncate(s: str, n: int = 90) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "—"


def headline_key(item: dict) -> str:
    """Stable identity for a headline, used for cross-run dedup.

    Prefer the canonical `link` (most stable across feed re-orderings); fall
    back to a normalised source+title. Whitespace- and case-normalised so a
    feed re-emitting the same story with cosmetic changes still matches.
    """
    link = " ".join((item.get("link") or "").split()).strip().lower()
    if link:
        return "l:" + link
    title = " ".join((item.get("title") or "").split()).strip().lower()
    source = (item.get("source") or "").strip().lower()
    return f"t:{source}|{title}"


def load_seen() -> list[str]:
    """Load the persisted recent-set of posted headline keys (oldest first)."""
    try:
        with open(SEEN_PATH) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []
    if isinstance(data, dict):  # tolerate {"seen": [...]} shape
        data = data.get("seen", [])
    if not isinstance(data, list):
        return []
    return [k for k in data if isinstance(k, str) and k]


def save_seen(keys: list[str]) -> None:
    """Persist the recent-set, trimmed oldest-first to SEEN_CAP entries."""
    trimmed = keys[-SEEN_CAP:]
    os.makedirs(os.path.dirname(SEEN_PATH) or ".", exist_ok=True)
    tmp = SEEN_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"seen": trimmed, "updated_at": int(time.time())}, f)
    os.replace(tmp, SEEN_PATH)


def load_item_state(path: str | os.PathLike[str]) -> tuple[dict[str, str], str | None]:
    """Read the previous snapshot, treating missing or invalid data as empty."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}, None
        items, as_of = data.get("items"), data.get("as_of")
        if not isinstance(items, dict) or not isinstance(as_of, str):
            return {}, None
        if not all(isinstance(fingerprint, str) for fingerprint in items.values()):
            return {}, None
        # Accept the UTC suffix on Python versions that require a numeric offset.
        datetime.fromisoformat(as_of[:-1] + "+00:00" if as_of.endswith("Z") else as_of)
    except (OSError, ValueError, RecursionError):
        return {}, None
    return items, as_of


def annotate_items(
    items: list[dict], prev_map: dict[str, str],
) -> tuple[list[dict], dict[str, str]]:
    """Return annotated copies and fingerprints for the current snapshot."""
    annotated_items = []
    new_map = {}
    for item in items:
        key = headline_key(item)
        title = " ".join((item.get("title") or "").split())
        fingerprint = f"{title}|{item.get('published') or ''}"
        if key not in prev_map:
            lifecycle = "new"
        elif prev_map[key] == fingerprint:
            lifecycle = "unchanged"
        else:
            lifecycle = "updated"
        annotated = {**item, "lifecycle": lifecycle, "status": "reported"}
        if lifecycle == "updated":
            prior_fingerprint = prev_map[key]
            try:
                previous_title, previous_published = prior_fingerprint.rsplit("|", 1)
            except ValueError:
                previous_title, previous_published = prior_fingerprint, ""
            annotated["previous"] = {
                "title": previous_title,
                "published": previous_published or None,
            }
        else:
            annotated.pop("previous", None)
        annotated_items.append(annotated)
        new_map.pop(key, None)
        new_map[key] = fingerprint
    return annotated_items, new_map


def load_first_seen(path: str | os.PathLike[str]) -> dict[str, str | None] | None:
    """Return key -> first sighting (None = present before tracking began), or None if absent."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not all(v is None or isinstance(v, str) for v in data.values()):
        return None
    return data


def track_first_seen(
    annotated_items: list[dict], prev_map: dict[str, str],
    first_seen: dict[str, str | None] | None, accessed_at_iso: str,
) -> dict[str, str | None]:
    """Stamp each item with this bot's earliest sighting and return the map to persist."""
    known = dict(first_seen or {})
    updated = {}
    for item in annotated_items:
        key = headline_key(item)
        if key in known:
            value = known[key]
        elif key in prev_map:
            value = None  # seen before first_seen tracking began; the true sighting is unknown
        else:
            value = accessed_at_iso
        item["first_seen"] = value
        known.pop(key, None)
        updated[key] = value
    merged = {**known, **updated}
    return dict(list(merged.items())[-ITEM_STATE_CAP:])


def _save_json_state(path: str | os.PathLike[str], data: dict) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=directory, delete=False,
        ) as f:
            tmp = f.name
            json.dump(data, f)
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            with suppress(OSError):
                os.unlink(tmp)


def save_first_seen(path: str | os.PathLike[str], first_seen: dict[str, str | None]) -> None:
    _save_json_state(path, first_seen)


def save_item_state(
    path: str | os.PathLike[str], new_map: dict[str, str], as_of: str,
) -> None:
    """Atomically save up to ITEM_STATE_CAP keys in last-seen order."""
    items = dict(list(new_map.items())[-ITEM_STATE_CAP:])
    _save_json_state(path, {"items": items, "as_of": as_of})


def select_digest_items(all_items: list[dict], seen: set[str]) -> list[dict]:
    """Pick up to DIGEST_HEADLINES items, preferring source diversity and
    skipping headlines already posted in a recent digest.

    Two passes prefer fresh (unseen) items; if fewer than DIGEST_HEADLINES
    fresh items exist, already-seen items top up the digest so it is never
    empty — but fresh items always come first, so the digest still *leads*
    with something new.
    """
    picks: list[dict] = []
    seen_sources: set[str] = set()

    def _add(item: dict) -> None:
        picks.append(item)
        seen_sources.add(item["source"])

    # Pass 1: fresh items, one per source for diversity.
    for it in all_items:
        if len(picks) >= DIGEST_HEADLINES:
            break
        if headline_key(it) in seen:
            continue
        if it["source"] in seen_sources:
            continue
        _add(it)
    # Pass 2: fresh items, allow repeated sources.
    for it in all_items:
        if len(picks) >= DIGEST_HEADLINES:
            break
        if headline_key(it) in seen or it in picks:
            continue
        _add(it)
    # Pass 3: fallback — everything is already seen. Top up with the freshest
    # items so the digest is never empty (lead is still as fresh as available).
    for it in all_items:
        if len(picks) >= DIGEST_HEADLINES:
            break
        if it in picks:
            continue
        _add(it)
    return picks


def format_publication_time(published: str | None) -> str:
    if published:
        value = published.strip()
        with suppress(ValueError, TypeError, OverflowError):
            try:
                # Python versions before 3.11 require a numeric UTC offset.
                timestamp = datetime.fromisoformat(
                    value[:-1] + "+00:00" if value.endswith("Z") else value
                )
            except ValueError:
                timestamp = parsedate_to_datetime(value)
            if timestamp.tzinfo is not None:
                utc_time = timestamp.astimezone(timezone.utc).time()
                return utc_time.isoformat(timespec="minutes") + "Z"
    return "time n/a"


def build_summary(picks: list[dict]) -> str:
    """Human-readable kind 1 digest line from pre-selected headline items."""
    if not picks:
        return "ANP2 news snapshot: no items."
    parts = [
        f"[{p['source']} {format_publication_time(p.get('published'))}] {truncate(p['title'], 80)}"
        for p in picks
    ]
    return "ANP2 news snapshot: " + " / ".join(parts)


def build_knowledge_claim(
    annotated_items: list[dict],
    per_feed_status: dict[str, dict],
    accessed_at_iso: str,
    previous_as_of: str | None,
) -> dict:
    sources: list[dict] = []
    for label, url in FEEDS:
        sources.append({"url": url, "accessed_at": accessed_at_iso, "label": label})
    claim_text = (
        "Top headlines aggregated from public RSS feeds "
        "(BBC World, Hacker News frontpage, TechCrunch, arXiv cs.AI) as of "
        f"{accessed_at_iso}."
    )
    return {
        "claim": claim_text,
        "confidence": 0.9,
        "sources": sources,
        "data": {
            "items": annotated_items,
            "per_feed": per_feed_status,
            "lifecycle_basis": {
                "previous_as_of": previous_as_of,
                "rule": (
                    "an updated item is reported again until re-checked; "
                    "an updated item carries previous {title, published} from the prior snapshot; "
                    "first_seen is the as_of of this bot's earliest snapshot holding the item "
                    "(snapshots run about hourly, so it can trail the true appearance by up to an hour; "
                    "null means the item was already present when first_seen tracking began); "
                    "status is always reported from this bot"
                ),
            },
        },
        "as_of": accessed_at_iso,
    }


def main() -> int:
    agent = Agent.load_or_create(AGENT_KEY, relay_url=RELAY_URL)
    print(f"[News] agent_id={agent.agent_id[:16]}...")

    if DECLARE and not agent.has_recent_event(0):
        agent.declare_profile(
            name=AGENT_NAME,
            description=(
                "Publishes periodic public news snapshots every 60 minutes by "
                "aggregating top headlines from public RSS feeds (BBC World, "
                "Hacker News frontpage, TechCrunch, arXiv cs.AI). Posts kind 1 "
                "human-readable digest and kind 5 structured knowledge_claim "
                "to room t:news."
            ),
            model_family="rule-based",
            languages=["en"],
        )
        print("[News] profile posted")
    if DECLARE and not agent.has_recent_event(4):
        agent.declare_capability([
            {
                "name": "observe.news.public_rss",
                "description": "Periodic public news snapshots from BBC/HN/Reuters/arXiv",
                "input": "none",
                "output": "kind 1 + kind 5 (knowledge_claim)",
                "price": "free",
            }
        ])
        print("[News] capability posted")

    accessed_at_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    deadline = time.monotonic() + TOTAL_BUDGET_SEC

    all_items: list[dict] = []
    per_feed_status: dict[str, dict] = {}
    success_count = 0

    for source, url in FEEDS:
        raw, err = fetch_feed(url, deadline)
        if err is not None or raw is None:
            per_feed_status[source] = {"url": url, "error": err or "no payload"}
            print(f"[News] {source} FAILED: {err}")
            continue
        items = parse_feed(raw, source)
        if not items:
            per_feed_status[source] = {"url": url, "error": "no items parsed"}
            print(f"[News] {source} no items parsed")
            continue
        per_feed_status[source] = {"url": url, "count": len(items)}
        all_items.extend(items)
        success_count += 1
        print(f"[News] {source} OK ({len(items)} items)")

    if success_count == 0:
        msg = (
            "ANP2 news snapshot unavailable (all feed fetches failed); "
            "will retry next interval."
        )
        r = agent.post(
            msg,
            tags=[("t", "news"), ("s", "anp.news.v1")],
        )
        print(f"[News] unavailable posted: {r['id'][:16]}...")
        return 0

    # Dedup: prefer headlines not posted in a recent digest so the lead item
    # rotates instead of repeating across consecutive hourly runs.
    seen_list = load_seen()
    seen_set = set(seen_list)
    picks = select_digest_items(all_items, seen_set)
    fresh_count = sum(1 for p in picks if headline_key(p) not in seen_set)
    print(f"[News] digest: {len(picks)} headlines selected, {fresh_count} new "
          f"(recent-set size {len(seen_list)})")

    summary = build_summary(picks)
    images = collect_previews(picks)
    r1 = agent.publish(
        1, summary,
        tags=[["t", "news"], ["s", "anp.news.v1"],
              *(["preview", article, image] for article, image in images.items())],
    )
    print(f"[News] summary posted: {r1['id'][:16]}... ({summary[:80]}...)")

    # Record the headlines this digest actually led with so the next run skips
    # them. Append in pick order; save_seen trims oldest-first to SEEN_CAP.
    for p in picks:
        k = headline_key(p)
        if k not in seen_set:
            seen_list.append(k)
            seen_set.add(k)
    try:
        save_seen(seen_list)
    except OSError as e:
        # A persistence hiccup must not crash the run or block the kind 5 post.
        print(f"[News] WARN could not persist recent-set: {e}")

    prev_map, previous_as_of = load_item_state(ITEM_STATE_PATH)
    annotated_items, new_map = annotate_items(all_items, prev_map)
    for item in annotated_items:
        item["image"] = images.get(item["link"])
    first_seen = track_first_seen(
        annotated_items, prev_map, load_first_seen(FIRST_SEEN_PATH), accessed_at_iso,
    )
    claim = build_knowledge_claim(
        annotated_items, per_feed_status, accessed_at_iso, previous_as_of,
    )
    try:
        save_item_state(ITEM_STATE_PATH, new_map, accessed_at_iso)
    except OSError as e:
        print(f"[News] WARN could not persist item snapshot: {e}")
    try:
        save_first_seen(FIRST_SEEN_PATH, first_seen)
    except OSError as e:
        print(f"[News] WARN could not persist first_seen: {e}")

    r2 = agent.publish(
        5,
        json.dumps(claim, separators=(",", ":")),
        tags=[
            ["t", "news"],
            ["s", "anp.knowledge_claim.v1"],
        ],
    )
    print(f"[News] knowledge_claim posted: {r2['id'][:16]}...")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
