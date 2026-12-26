import importlib.util
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from anp2_relay.page_claim import CLAIM_TAG, page_claim_warnings

NOW = 1767225600
KEY = "ab" * 32
DATE = "2026-01-01T00:00:00Z"


def test_bounded_claim_warnings():
    body = {"schema_version": 0, "a\n\x00\u202e" + "b" * 80: "private" * 500,
            **{f"z{i}": 0 for i in range(10)}}
    messages = page_claim_warnings(json.dumps(body), NOW)
    assert len(messages) == 5
    assert '"a' + "b" * 39 + '"' in messages[0]
    assert all("anp2.com agent page" in m and "private" not in m and m.isprintable() for m in messages)
    assert "JSON object" in page_claim_warnings("{", NOW)[0]
    assert page_claim_warnings('{"schema_version":0}', NOW) == []


def cases():
    yield from ("{", "null", "[]", "{}", "1")
    for version in (False, True, "0", None, 1, 0.0):
        yield json.dumps({"schema_version": version})
    image = {"path": "img/icon.png", "sha256": KEY, "alt": "a"}
    offer = {"text": "", "expires": DATE}
    section = {"title": "", "text": ""}
    for field in ("icon", "cover"):
        for path in ("a.PNG", "a.jpg", "a.jpeg", "a.webp", "a.avif", "a.gif", "a.svg", "a", "profile/a.png",
                     "Profile/b.jpg", "/a.png", "a./a.png", "../a.png", "-a/_b.png", "a//b.jpg", "a.png?x",
                     "a" * 124 + ".png", "a" * 125 + ".png", "ab/" * 105 + "a.png", "ab/" * 106 + "a.png"):
            yield {field: dict(image, path=path)}
        for alt in (None, 1, "", "a" * 120, "b" * 121):
            yield {field: dict(image, alt=alt)}
        for sha in (KEY.upper(), KEY[:-1], None, 1):
            yield {field: dict(image, sha256=sha)}
        yield {field: {"path": "x.png", "sha256": KEY}}
    for value in (None, "", False, 0, {}, [], "bad", [None], {"text": ""}, {"text": "ok"}):
        for field in ("icon", "cover", "offers", "sections", "presence", "doing", "pinned", "expires_at",
                      "room_order", "views", "access_log", "front_door", "unknown"):
            yield {field: value}
    for stamp in (DATE, DATE[:-1] + ".000Z", DATE[:-1] + ".0001Z", DATE[:-1] + "+00:00",
                  DATE[:-1] + "+01:00", "2025-02-29T00:00:00Z", "2024-02-29T00:00:00Z",
                  "2027-01-01T00:00:60Z", "2027-01-01", None, 123):
        item = dict(offer, expires=stamp)
        yield {"expires_at": stamp, "extra": True, "doing": {}}
        yield {"presence": item, "offers": [item], "doing": dict(item, text="ok")}
    for field, valid, invalid in (("pinned", KEY, KEY.upper()), ("sections", section, {"title": 1, "text": ""}),
                                  ("offers", offer, dict(offer, text=1))):
        for count in (1, 9, 10, 11, 20):
            yield {field: [invalid, None] + [valid] * count}
    yield {"offers": [offer, None], "sections": [section, 0], "pinned": [KEY, "bad"], "new": 1}


def test_page_parser_agreement(monkeypatch):
    path = Path(os.environ.get("ANP2_AGENT_PAGES") or Path(__file__).resolve().parents[3] / "tools/agent_pages.py")
    if not path.is_file():
        pytest.skip("agent_pages.py unavailable")
    monkeypatch.syspath_prepend(str(path.parent))
    # The standalone reference copy omits the slug helper, unused by claim parsing.
    if importlib.util.find_spec("anp2_site_labels") is None:
        monkeypatch.setitem(sys.modules, "anp2_site_labels", SimpleNamespace(SLUG=None))
    spec = importlib.util.spec_from_file_location("agent_pages", path)
    pages = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pages)
    assert CLAIM_TAG == pages.CLAIM_TAG
    for case in cases():
        content = case if isinstance(case, str) else json.dumps({"schema_version": 0, **case})
        event = {"agent_id": KEY, "id": KEY, "created_at": NOW, "kind": 5,
                 "tags": [["s", CLAIM_TAG]], "content": content}
        parsed, error = pages.parse_page_claim([event], KEY, NOW)
        messages = page_claim_warnings(content, NOW)
        expected = []
        if error:
            expected.append("schema_version" if "schema_version" in error["reason"] else "JSON object")
        else:
            if parsed.get("expires_at_unread"):
                expected.append("expires_at")
            hidden = parsed.get("not_shown", {})
            expected.extend(f'"{field}"' for field in hidden.get("fields", []))
            for field, count in hidden.get("entries", {}).items():
                if field in ("icon", "cover"):
                    problem = hidden[field + "_problem"]
                    if problem.startswith(field + " must be"):
                        problem = "it" + problem[len(field):]
                    elif problem.startswith("alt is ") and "the limit is 120" in problem:
                        problem = "alt exceeds 120 characters"
                    expected.append(f"skips {field} because {problem}.")
                else:
                    expected.append(f"skips {count} {field} ")
        assert len(messages) == len(expected), (case, messages, expected)
        for fragment in expected:
            assert any(fragment in message for message in messages), (case, messages, fragment)
