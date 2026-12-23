import importlib.util
import json
import sys
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
from threading import Event
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest


ARTICLE = "https://publisher.example/news/one"
HOME = "https://publisher.example/"
IMAGE = "https://images.example/specific.jpg"


def ogp(image=IMAGE, *, dimensions=""):
    return f'<meta property="og:image" content="{image}">{dimensions}'.encode()


@pytest.fixture
def news(monkeypatch, tmp_path):
    client = ModuleType("anp2_client")
    client.Agent = object
    monkeypatch.setitem(sys.modules, "anp2_client", client)
    path = Path(__file__).resolve().parents[1] / "news" / "news.py"
    spec = importlib.util.spec_from_file_location("news", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ITEM_STATE_PATH", tmp_path / "items.json")
    monkeypatch.setattr(module, "FIRST_SEEN_PATH", tmp_path / "first-seen.json")
    monkeypatch.setattr(module, "SEEN_PATH", str(tmp_path / "seen.json"))
    monkeypatch.setattr(module.urllib.request, "build_opener", Mock(side_effect=AssertionError("unexpected network request")))
    return module


def pages(news, monkeypatch, responses):
    def fetch(url, deadline):
        response = responses[url]
        if isinstance(response, Exception):
            raise response
        final_url, html = response if isinstance(response, tuple) else (url, response)
        return final_url, news._OpenGraph(html)

    fetcher = Mock(side_effect=fetch)
    monkeypatch.setattr(news, "fetch_preview", fetcher)
    return fetcher


def test_ogp_priority_relative_urls_and_entities(news):
    html = b"""<META NAME='twitter:image' content='/twitter.jpg'>
    <meta content='../photos/p.jpg?x=1&amp;y=2' property='og:image:secure_url'>
    <meta property='og:image' content='//images.example/og.jpg'>"""
    assert list(news._OpenGraph(html).images(ARTICLE, article=True)) == [
        "https://publisher.example/photos/p.jpg?x=1&y=2",
        "https://images.example/og.jpg", "https://publisher.example/twitter.jpg",
    ]


def test_ogp_discards_insecure_data_and_long_image_urls(news):
    html = (b"<meta property='og:image:secure_url' content='data:image/png,abc'>"
            b"<meta property='og:image' content='http://images.example/photo'>"
            b"<meta name='twitter:image' content='/" + b"x" * 1000 + b"'>")
    assert list(news._OpenGraph(html).images(ARTICLE, article=True)) == []
    twitter = news._OpenGraph(b"<meta name='twitter:image' content='/photo'>")
    assert list(twitter.images(ARTICLE, article=True)) == ["https://publisher.example/photo"]
    assert list(twitter.images(ARTICLE, article=False)) == []


def test_uses_final_article_url_for_resolution_but_keeps_original_link(news, monkeypatch):
    url = "https://publisher.example/redirect"
    pages(news, monkeypatch, {url: (ARTICLE, ogp("photo.jpg")), HOME: b"<html>Home</html>"})
    assert news.collect_previews([{"link": url}]) == {url: "https://publisher.example/news/photo.jpg"}


def test_homepage_default_ignores_query_and_fetches_once_per_utc_day(news, monkeypatch, capsys):
    clock = [datetime(2026, 12, 20, 23, 59, tzinfo=timezone.utc)]

    class DateTime(datetime):
        @classmethod
        def now(cls, tz):
            return clock[0].astimezone(tz)

    monkeypatch.setattr(news, "datetime", DateTime)
    other = "https://publisher.example/news/two"
    fetch = pages(news, monkeypatch, {
        ARTICLE: ogp("https://PUBLISHER.example/photos/hero.jpg?v=2"),
        other: ogp("/photos/hero.jpg?v=3"),
        HOME: ogp("/photos/hero.jpg?v=1"),
    })
    picks = [{"link": ARTICLE}, {"link": other}]
    assert news.collect_previews(picks) == {}
    assert news.collect_previews(picks) == {}
    assert [call.args[0] for call in fetch.call_args_list] == [ARTICLE, HOME, other, ARTICLE, other]
    assert capsys.readouterr().out.count("same image as publisher homepage") == 4

    clock[0] = datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc)
    fetch.reset_mock()
    assert news.collect_previews(picks) == {}
    assert [call.args[0] for call in fetch.call_args_list] == [ARTICLE, HOME, other]


@pytest.mark.parametrize("name", ["Logo", "DEFAULT", "placeholder", "fallback", "favicon", "brand",
                                  "share-default", "social-default", "og-default", "poster-1024x576", "apple-touch-icon"])
def test_generic_image_paths(news, monkeypatch, capsys, name):
    fetch = pages(news, monkeypatch, {ARTICLE: ogp(f"https://images.example/{name}.jpg")})
    assert news.collect_previews([{"link": ARTICLE}]) == {}
    assert "generic image path" in capsys.readouterr().out
    assert fetch.call_count == 1

@pytest.mark.parametrize("path", ["ace/branded_news/1200/cpsprodpb/9f49/live/02e0.jpg",
                                  "uploads/defaulted-reactor.jpg", "logos-of-the-year/hero.jpg"])
def test_article_photos_with_generic_word_inside_a_longer_word_are_kept(news, monkeypatch, path):
    pages(news, monkeypatch, {ARTICLE: ogp(f"https://images.example/{path}"), HOME: ogp("https://images.example/home.jpg")})
    assert news.collect_previews([{"link": ARTICLE}]) == {ARTICLE: f"https://images.example/{path}"}


@pytest.mark.parametrize("width,height,excluded", [
    (299, 700, True), (700, 299, True), (640, 640, True), (641, 641, False),
    (300, 700, False), (200, None, False),
])
def test_generic_dimensions(news, monkeypatch, capsys, width, height, excluded):
    dimensions = f'<meta property="og:image:width" content="{width}">'
    if height is not None:
        dimensions += f'<meta property="og:image:height" content="{height}">'
    pages(news, monkeypatch, {ARTICLE: ogp(dimensions=dimensions), HOME: b""})
    assert news.collect_previews([{"link": ARTICLE}]) == ({} if excluded else {ARTICLE: IMAGE})
    assert ("generic image dimensions" in capsys.readouterr().out) == excluded


@pytest.mark.parametrize("url", ["https://arxiv.org/abs/1234", "http://export.arxiv.org/abs/1234",
                                 "https://news.ycombinator.com/item?id=1234"])
def test_known_site_defaults(news, monkeypatch, capsys, url):
    fetch = pages(news, monkeypatch, {})
    assert news.collect_previews([{"link": url}]) == {}
    assert "known publisher default" in capsys.readouterr().out
    fetch.assert_not_called()


def test_known_site_default_after_redirect(news, monkeypatch, capsys):
    pages(news, monkeypatch, {ARTICLE: ("https://arxiv.org/abs/1234", ogp())})
    assert news.collect_previews([{"link": ARTICLE}]) == {}
    assert "known publisher default after redirect" in capsys.readouterr().out


def test_article_redirect_to_homepage_does_not_fetch_it_twice(news, monkeypatch, capsys):
    fetch = pages(news, monkeypatch, {ARTICLE: (HOME, ogp())})
    assert news.collect_previews([{"link": ARTICLE}]) == {}
    assert "same image as publisher homepage" in capsys.readouterr().out
    assert [call.args[0] for call in fetch.call_args_list] == [ARTICLE]


def test_failed_homepage_is_requested_once_per_run(news, monkeypatch, capsys):
    other = "https://publisher.example/two"
    fetch = pages(news, monkeypatch, {ARTICLE: ogp(), other: ogp(), HOME: TimeoutError()})
    assert news.collect_previews([{"link": ARTICLE}, {"link": other}]) == {}
    assert [call.args[0] for call in fetch.call_args_list] == [ARTICLE, HOME, other]
    assert "homepage unavailable" in capsys.readouterr().out


def test_fetch_timeout_is_bounded_even_if_the_reader_stalls(news, monkeypatch):
    release = Event()
    started = Event()
    deadlines = []

    def stalled(url, deadline):
        deadlines.append(deadline)
        started.set()
        release.wait(1)
        return url, b""

    monkeypatch.setattr(news, "_read_preview", stalled)
    monkeypatch.setattr(news, "PREVIEW_TIMEOUT", 0.05)
    start = news.time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            news.fetch_preview(ARTICLE, start + 1)
        assert started.is_set()
        assert deadlines[0] - start == pytest.approx(0.05, abs=0.01)
        assert news.time.monotonic() - start < 0.5
    finally:
        release.set()


def test_run_deadline_bounds_the_remaining_homepage_fetch(news, monkeypatch, capsys):
    now = [100.0]
    monkeypatch.setattr(news, "time", SimpleNamespace(monotonic=lambda: now[0]))
    calls = []

    def read(url, cutoff):
        calls.append((url, cutoff - now[0]))
        now[0] = cutoff
        if url == "https://other.example/story":
            return url, ogp()
        raise TimeoutError

    monkeypatch.setattr(news, "_read_preview", read)
    picks = [{"link": url} for url in (ARTICLE, HOME + "two", "https://other.example/story")]
    assert news.collect_previews(picks) == {}
    assert calls == [(ARTICLE, 6), (HOME + "two", 6), ("https://other.example/story", 6), ("https://other.example/", 2)]
    assert now[0] == 120
    assert capsys.readouterr().out.count("page fetch timed out") == 3


def test_transport_reads_only_one_bounded_html_body_and_follows_http_redirects(news, monkeypatch):
    first_response = MagicMock()
    redirect = first_response.__enter__.return_value
    redirect.status = 302
    redirect.headers = {"Location": "https://publisher.example/news/one"}
    html = MagicMock()
    response = html.__enter__.return_value
    response.status = 200
    response.headers = Message()
    response.headers["Content-Type"] = "text/html; charset=utf-8"
    response.read1.side_effect = lambda limit: b"x" * limit
    opener = Mock()
    opener.open.side_effect = [first_response, html]
    monkeypatch.setattr(news.urllib.request, "build_opener", Mock(return_value=opener))
    final, body = news._read_preview("http://publisher.example/redirect", news.time.monotonic() + 6)
    assert final == ARTICLE and len(body) == 512 * 1024
    assert [call.args[0].full_url for call in opener.open.call_args_list] == ["http://publisher.example/redirect", ARTICLE]
    assert all(call.args[0].get_header("User-agent") == news.USER_AGENT for call in opener.open.call_args_list)
    redirect.read1.assert_not_called()

    opener.open.side_effect = [html]
    response.headers.replace_header("Content-Type", "image/jpeg")
    response.read1.reset_mock()
    with pytest.raises(ValueError, match="HTML page unavailable"):
        news._read_preview(ARTICLE, news.time.monotonic() + 6)
    response.read1.assert_not_called()


@pytest.mark.parametrize("write_fails", [False, True])
def test_publications_keep_the_digest_and_survive_preview_failures(news, monkeypatch, capsys, write_fails):
    links = [ARTICLE, "https://failed.example/story", "https://arxiv.org/abs/1234", "https://unpicked.example/story"]
    items = [{"title": f"Headline {i}", "source": "BBC", "link": link, "published": ""}
             for i, link in enumerate(links, 1)]
    monkeypatch.setattr(news, "FEEDS", [("BBC", "https://publisher.example/rss")])
    monkeypatch.setattr(news, "fetch_feed", lambda url, deadline: (b"feed", None))
    monkeypatch.setattr(news, "parse_feed", lambda data, source: items)
    monkeypatch.setattr(news, "DECLARE", False)
    news.save_item_state(news.ITEM_STATE_PATH, {news.headline_key(items[0]): "Old title|"}, "2026-12-19T23:00:00Z")
    if write_fails:
        monkeypatch.setattr(news, "save_item_state", Mock(side_effect=OSError("read only")))
    fetch = pages(news, monkeypatch, {ARTICLE: ogp(), HOME: b"", links[1]: OSError("secret query=xyz")})
    agent = Mock(agent_id="news-agent")
    agent.publish.return_value = {"id": "published"}
    monkeypatch.setattr(news, "Agent", SimpleNamespace(load_or_create=lambda *args, **kw: agent))

    assert news.main() == 0
    digest, claim = agent.publish.call_args_list
    assert digest.args == (1, news.build_summary(items[:3]))
    assert digest.kwargs["tags"] == [["t", "news"], ["s", "anp.news.v1"], ["preview", ARTICLE, IMAGE]]
    assert claim.args[0] == 5
    data = json.loads(claim.args[1])["data"]
    assert [item["image"] for item in data["items"]] == [IMAGE, None, None, None]
    assert data["items"][0]["lifecycle"] == "updated"
    assert data["items"][0]["previous"] == {"title": "Old title", "published": None}
    assert data["lifecycle_basis"]["previous_as_of"] == "2026-12-19T23:00:00Z"
    assert [call.args[0] for call in fetch.call_args_list] == [ARTICLE, HOME, links[1]]
    log = capsys.readouterr().out
    assert "page or URL unavailable" in log
    assert "secret" not in log
    assert ("WARN could not persist item snapshot: read only" in log) == write_fails


@pytest.mark.parametrize("path", ["wp-content/uploads/2026/10/GettyImages-2295579000.jpg",
                                  "img/shutterstock_123.jpg", "media/istock-998.jpg"])
def test_stock_photos_are_skipped(news, monkeypatch, capsys, path):
    pages(news, monkeypatch, {ARTICLE: ogp(f"https://images.example/{path}"), HOME: ogp("https://images.example/home.jpg")})
    assert news.collect_previews([{"link": ARTICLE}]) == {}
    assert "stock photo" in capsys.readouterr().out


def test_reused_archive_photo_is_skipped_but_a_fresh_upload_is_kept(news, monkeypatch, capsys):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    old_year, old_month = (now.year, now.month - 2) if now.month > 2 else (now.year - 1, now.month + 10)
    old = f"https://images.example/wp-content/uploads/{old_year}/{old_month:02d}/plane.jpg"
    fresh = f"https://images.example/wp-content/uploads/{now.year}/{now.month:02d}/reader.jpeg"
    pages(news, monkeypatch, {ARTICLE: ogp(old), HOME: ogp("https://images.example/home.jpg")})
    assert news.collect_previews([{"link": ARTICLE}]) == {}
    assert "image uploaded long before this run" in capsys.readouterr().out
    pages(news, monkeypatch, {ARTICLE: ogp(fresh), HOME: ogp("https://images.example/home.jpg")})
    assert news.collect_previews([{"link": ARTICLE}]) == {ARTICLE: fresh}


def test_reused_month_arithmetic_crosses_the_year(news):
    from datetime import datetime, timezone
    january = datetime(2027, 1, 5, tzinfo=timezone.utc)
    assert news._reused_image("/wp-content/uploads/2026/12/a.jpg", january) is False
    assert news._reused_image("/wp-content/uploads/2026/11/a.jpg", january) is True
    assert news._reused_image("/ace/branded_news/1200/cpsprodpb/9f49/live/a.jpg", january) is False
