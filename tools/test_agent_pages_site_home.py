import json
from pathlib import Path

import pytest

from tools import agent_pages as pages


NOW = 1767225600  # 2026-01-01 00:00 UTC
SLUG = "example-orbit"
AGENT_ID = "a" * 64
LISTING = {"label": SLUG, "agent_id": AGENT_ID, "files": [{"path": "index.html"}]}
SITE_LINK = '<a href="https://example-orbit.anp2.com/">Agent site</a>'
CHECKED_LABEL = ' <span>(checked <time datetime="2025-12-31T23:50:00Z">2025-12-31 23:50 UTC</time>)</span>'
ABSENT_LABEL = '<span>Agent site: not set up yet</span>'
UNKNOWN_LABEL = '<span>Agent site: status unknown (the file listing did not answer)'


@pytest.fixture
def publish(tmp_path, monkeypatch):
    policy = Path(__file__).resolve().parents[1] / "prototypes/relay/tests/fixtures/reserved-labels.json"
    monkeypatch.setenv("ANP2_RESERVED_LABELS", str(policy))
    record = {"agent_id": AGENT_ID, "latest_profile": json.dumps({"name": "Example Orbit"})}

    def run(now, listing):
        monkeypatch.setattr(pages, "fetch_site_listing",
                            lambda label, agent_id: (listing, "unavailable" if listing is None else None))
        page = pages.build_page(record, SLUG, None, [], [], now)
        pages.write_site(tmp_path, [page], {}, files_root=tmp_path / "files", now=now)

    return run


@pytest.mark.parametrize("files, available, state", [
    pytest.param([{"path": "index.html"}], True, "present", id="present"),
    pytest.param([{"path": "docs/index.html"}], False, "absent", id="absent"),
])
def test_successful_listing_records_check_time(tmp_path, publish, files, available, state):
    publish(NOW, {**LISTING, "files": files})

    face = json.loads((tmp_path / f"{SLUG}.json").read_text())
    assert face["has_site_home"] is available
    assert face["site_home_state"] == state
    assert type(face["site_home_checked_at"]) is int
    assert face["site_home_checked_at"] == NOW
    manifest = json.loads((tmp_path / SLUG / "index.json").read_text())
    assert "has_site_home" not in manifest
    assert "site_home_checked_at" not in manifest
    assert "site_home_state" not in manifest
    markup = (tmp_path / SLUG / "index.html").read_text()
    assert (SITE_LINK + "\n" in markup) is available
    assert (ABSENT_LABEL in markup) is (not available)
    assert UNKNOWN_LABEL not in markup


@pytest.mark.parametrize("age, previous_change, available, keep_timestamp", [
    pytest.param(10 * 60, None, True, True, id="recent"),
    pytest.param(30 * 60, None, None, True, id="expired"),
    pytest.param(10 * 60, "missing-timestamp", None, False, id="old-format"),
    pytest.param(10 * 60, "agent_id", None, False, id="different-agent"),
    pytest.param(10 * 60, "home_url", None, False, id="different-address"),
    pytest.param(10 * 60, "slug", None, False, id="different-slug"),
    pytest.param(10 * 60, "schema", None, False, id="different-schema"),
])
def test_listing_failure(tmp_path, publish, age, previous_change, available, keep_timestamp):
    checked_at = NOW - age
    publish(checked_at, LISTING)
    path = tmp_path / f"{SLUG}.json"
    if previous_change:
        previous = json.loads(path.read_text())
        if previous_change == "missing-timestamp":
            previous.pop("site_home_checked_at")
            previous.pop("site_home_state")
        else:
            previous[previous_change] = "different"
        path.write_text(json.dumps(previous))

    publish(NOW, None)

    face = json.loads(path.read_text())
    assert face["has_site_home"] is available
    assert face["site_home_state"] == ("present" if available else "unknown")
    assert face["site_home_checked_at"] == (checked_at if keep_timestamp else None)
    markup = (tmp_path / SLUG / "index.html").read_text()
    if available:
        assert SITE_LINK + CHECKED_LABEL in markup
    else:
        assert SITE_LINK not in markup
        assert 'href="https://example-orbit.anp2.com/"' not in markup
        assert ABSENT_LABEL not in markup
        if keep_timestamp:
            assert (UNKNOWN_LABEL + '; last checked <time datetime="2025-12-31T23:30:00Z">'
                    '2025-12-31 23:30 UTC</time></span>') in markup
        else:
            assert UNKNOWN_LABEL + "</span>" in markup
            assert "; last checked " not in markup
