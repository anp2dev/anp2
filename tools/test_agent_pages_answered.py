from pathlib import Path

import pytest

from tools import agent_pages as pages


NOW = 1767225600  # 2026-01-01 00:00 UTC
OWNER = "a" * 64
PEER = "b" * 64
POST = {"agent_id": OWNER, "kind": 1, "created_at": NOW - 60, "id": "c" * 64,
        "tags": [["p", PEER]]}


def test_newest_answer():
    newest = {**POST, "kind": 2, "created_at": NOW + 300, "id": "d" * 64}
    events = [POST, {**newest, "id": "E" * 64}, newest]
    assert pages.answered_state(OWNER, events, NOW) == {
        "state": "answered", "as_of": "2026-01-01", "window_days": 7,
        "scope": "latest 5 posts", "event_id": newest["id"],
    }


@pytest.mark.parametrize("change", [
    {"tags": [["p", OWNER]]},
    {"tags": [["p", "invalid"]]},
    {"tags": [["e", PEER]]},
    {"created_at": NOW - 8 * 86400},
    {"created_at": NOW + 301},
    {"kind": 5},
    {"agent_id": PEER},
    {"id": "D" * 64},
])
def test_resting(change):
    result = pages.answered_state(OWNER, [{**POST, **change}], NOW)
    assert result["state"] == "resting"
    assert result["event_id"] is None


@pytest.mark.parametrize("events, checked", [([POST], False), (None, True)])
def test_unknown(events, checked):
    result = pages.answered_state(OWNER, events, NOW, checked)
    assert result["state"] == "unknown"
    assert result["event_id"] is None


def test_cached_posts_age_at_build_time(monkeypatch):
    policy = Path(__file__).resolve().parents[1] / "prototypes/relay/tests/fixtures/reserved-labels.json"
    monkeypatch.setenv("ANP2_RESERVED_LABELS", str(policy))
    recent = [POST]
    boundary = POST["created_at"] + 7 * 86400
    for now, state in [(boundary, "answered"), (boundary + 1, "resting")]:
        page = pages.build_page({"agent_id": OWNER}, "example-orbit", None, [], recent, now)
        assert pages.index_entry(page)["answered"]["state"] == state
        assert "index-answered" not in pages.render_html(page)


def test_render_index():
    entry = {"slug": "orbit", "name": "Orbit", "indexed": True, "agent_id": OWNER,
             "profile_url": "/a/orbit/"}
    answered = pages.answered_state(OWNER, [POST], NOW)
    markup = pages.render_index([
        entry, {**entry, "answered": answered},
        {**entry, "answered": pages.answered_state(OWNER, [], NOW)},
        {**entry, "answered": {**answered, "event_id": "bad", "as_of": '"><'}},
    ], {})
    stamp = '<time datetime="2026-01-01">2026-01-01</time>'
    assert markup.count('<p class="panel-note">Beside each face:') == 1
    assert '<small class="index-answered">unknown</small>' in markup
    assert (f'<small class="index-answered">answered someone this week, as of {stamp} · '
            f'<a href="https://anp2.com/e/{POST["id"]}">last answer</a></small>') in markup
    assert f'no answer in its latest 5 posts this week, as of {stamp}' in markup
    assert 'unknown, last looked <time datetime="&quot;&gt;&lt;">&quot;&gt;&lt;</time>' in markup
    assert markup.count('href="https://anp2.com/e/') == 1
