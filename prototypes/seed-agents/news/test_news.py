import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest


PREVIOUS_AS_OF = "2026-12-09T00:00:00Z"
CURRENT_AS_OF = "2026-12-09T01:00:00Z"


@pytest.fixture
def news(monkeypatch):
    fake_client = ModuleType("anp2_client")
    fake_client.Agent = object
    monkeypatch.setitem(sys.modules, "anp2_client", fake_client)

    spec = importlib.util.spec_from_file_location("news", Path(__file__).with_name("news.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def item():
    return {
        "title": "Original headline",
        "source": "BBC",
        "link": "https://example.com/article",
        "published": PREVIOUS_AS_OF,
    }


def test_summary_shows_publication_time_in_utc_beside_each_outlet(news):
    picks = [
        {"source": "BBC", "title": "RSS headline", "published": "Wed, 09 Dec 2026 01:34:56 +0200"},
        {"source": "HN", "title": "Atom headline", "published": "2026-12-09T20:45:59-05:00"},
        {"source": "arXiv", "title": "Undated headline"},
    ]

    assert news.build_summary(picks) == (
        "ANP2 news snapshot: [BBC 23:34Z] RSS headline / [HN 01:45Z] Atom headline / "
        "[arXiv time n/a] Undated headline"
    )


@pytest.mark.parametrize("published", [None, "", "yesterday", "2026-12-09T01:00:00"])
def test_summary_shows_time_na_without_a_usable_publication_time(news, item, published):
    assert "[BBC time n/a]" in news.build_summary([{**item, "published": published}])


def test_missing_snapshot_marks_item_new(news, item, tmp_path):
    previous, previous_as_of = news.load_item_state(tmp_path / "missing.json")
    annotated, snapshot = news.annotate_items([item], previous)

    assert previous_as_of is None
    assert annotated == [{**item, "lifecycle": "new", "status": "reported"}]
    assert "previous" not in annotated[0]
    assert snapshot == {news.headline_key(item): f"Original headline|{PREVIOUS_AS_OF}"}
    assert "lifecycle" not in item and "status" not in item


def test_unchanged_item_is_never_new(news, item):
    _, previous = news.annotate_items([item], {})
    cosmetically_changed = {**item, "title": "  Original\t headline\n"}
    annotated, snapshot = news.annotate_items([item, cosmetically_changed], previous)

    assert [entry["lifecycle"] for entry in annotated] == ["unchanged", "unchanged"]
    assert all("previous" not in entry for entry in annotated)
    assert snapshot == previous


@pytest.mark.parametrize("changes", [{"title": "Revised headline"}, {"published": CURRENT_AS_OF}])
@pytest.mark.parametrize("old_published", [PREVIOUS_AS_OF, None])
def test_same_key_with_changed_fingerprint_is_updated(news, item, changes, old_published):
    item = {**item, "title": "Original | headline", "published": old_published}
    _, previous = news.annotate_items([item], {})
    changed = {**item, **changes}
    annotated, snapshot = news.annotate_items([changed], previous)

    assert annotated == [{
        **changed,
        "lifecycle": "updated",
        "status": "reported",
        "previous": {"title": "Original | headline", "published": old_published},
    }]
    assert snapshot == {news.headline_key(item): f"{changed['title']}|{changed['published'] or ''}"}


def test_status_is_always_reported(news, item, tmp_path):
    new = {**item, "link": "https://example.com/new", "status": "confirmed"}
    changed = {**item, "link": "https://example.com/changed", "status": "rejected"}
    unchanged = {**item, "status": "verified"}
    _, previous = news.annotate_items([unchanged], {})
    previous[news.headline_key(changed)] = "confirmed"
    path = tmp_path / "state.json"
    path.write_text(
        json.dumps({"items": previous, "as_of": PREVIOUS_AS_OF, "status": "verified"}),
        encoding="utf-8",
    )

    previous, _ = news.load_item_state(path)
    annotated, _ = news.annotate_items([new, changed, unchanged], previous)

    assert [entry["lifecycle"] for entry in annotated] == ["new", "updated", "unchanged"]
    assert {entry["status"] for entry in annotated} == {"reported"}
    assert annotated[1]["previous"] == {"title": "confirmed", "published": None}


@pytest.mark.parametrize("contents", [
    b"{",
    b"\xff",
    b"[]",
    b'{"items": {"l:example": "Headline|"}, "as_of": "yesterday"}',
])
def test_corrupt_snapshot_marks_all_items_new(news, item, tmp_path, contents):
    path = tmp_path / "state.json"
    path.write_bytes(contents)
    previous, previous_as_of = news.load_item_state(path)
    another = {**item, "link": "https://example.com/another"}
    annotated, _ = news.annotate_items([item, another], previous)

    assert previous == {}
    assert previous_as_of is None
    assert [entry["lifecycle"] for entry in annotated] == ["new", "new"]


def test_snapshot_keeps_the_most_recent_200_keys(news, item, tmp_path):
    items = [{**item, "link": f"https://example.com/{index}"} for index in range(201)]
    _, snapshot = news.annotate_items([*items, items[0]], {})
    path = tmp_path / "state.json"
    news.save_item_state(path, snapshot, CURRENT_AS_OF)

    loaded, as_of = news.load_item_state(path)
    assert len(loaded) == 200
    assert list(loaded) == [news.headline_key(entry) for entry in [*items[2:], items[0]]]
    assert as_of == CURRENT_AS_OF


@pytest.mark.parametrize("write_fails", [False, True])
def test_publish_reports_lifecycle_even_if_state_write_fails(
    news, item, tmp_path, monkeypatch, capsys, write_fails,
):
    path = tmp_path / "state.json"
    key = news.headline_key(item)
    previous = {key: f"Old title|{PREVIOUS_AS_OF}", "l:expired": "Expired|"}
    news.save_item_state(path, previous, PREVIOUS_AS_OF)
    monkeypatch.setattr(news, "ITEM_STATE_PATH", path)
    monkeypatch.setattr(news, "FIRST_SEEN_PATH", str(tmp_path / "first_seen.json"))
    monkeypatch.setattr(news, "SEEN_PATH", str(tmp_path / "seen.json"))
    monkeypatch.setattr(news, "FEEDS", [("BBC", "https://example.com/rss")])
    monkeypatch.setattr(news, "fetch_feed", lambda url, deadline: (b"feed", None))
    monkeypatch.setattr(news, "parse_feed", lambda raw, source: [item])
    monkeypatch.setattr(news.time, "strftime", lambda fmt, date: CURRENT_AS_OF)
    if write_fails:
        monkeypatch.setattr(news, "save_item_state", Mock(side_effect=OSError("read only")))

    agent = Mock(agent_id="news-agent")
    agent.has_recent_event.return_value = True
    agent.post.return_value = {"id": "digest"}

    def publish(kind, content, *, tags):
        assert kind == 5
        data = json.loads(content)["data"]
        assert data["items"] == [{
            **item,
            "lifecycle": "updated",
            "status": "reported",
            "previous": {"title": "Old title", "published": PREVIOUS_AS_OF},
            "first_seen": None,
        }]
        assert data["lifecycle_basis"] == {
            "previous_as_of": PREVIOUS_AS_OF,
            "rule": (
                "an updated item is reported again until re-checked; "
                "an updated item carries previous {title, published} from the prior snapshot; "
                "first_seen is the as_of of this bot's earliest snapshot holding the item "
                "(snapshots run about hourly, so it can trail the true appearance by up to an hour; "
                "null means the item was already present when first_seen tracking began); "
                "status is always reported from this bot"
            ),
        }
        if write_fails:
            assert news.load_item_state(path) == (previous, PREVIOUS_AS_OF)
        else:
            assert news.load_item_state(path) == (
                {key: f"Original headline|{PREVIOUS_AS_OF}"}, CURRENT_AS_OF,
            )
        return {"id": "claim"}

    agent.publish.side_effect = publish
    monkeypatch.setattr(news, "Agent", SimpleNamespace(load_or_create=Mock(return_value=agent)))

    assert news.main() == 0
    agent.post.assert_called_once_with(
        "ANP2 news snapshot: [BBC 00:00Z] Original headline",
        tags=[("t", "news"), ("s", "anp.news.v1")],
    )
    agent.publish.assert_called_once()
    assert ("WARN could not persist item snapshot: read only" in capsys.readouterr().out) == write_fails


def test_first_seen_marks_new_known_and_pretracking_items(news):
    a = {"title": "A", "link": "https://x/a", "published": "p1"}
    b = {"title": "B", "link": "https://x/b", "published": "p2"}
    prev = {news.headline_key(a): "A|p1"}
    items = [dict(a), dict(b)]
    state = news.track_first_seen(items, prev, None, "T1")
    assert [i["first_seen"] for i in items] == [None, "T1"]
    items = [dict(a), dict(b, published="p3")]
    news.track_first_seen(items, prev, state, "T2")
    assert [i["first_seen"] for i in items] == [None, "T1"]
