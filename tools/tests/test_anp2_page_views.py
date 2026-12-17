from collections import Counter
from datetime import datetime, timedelta, timezone
import gzip
from hashlib import sha256
import io
import json
import stat

import pytest

from tools import anp2_page_views as views


NOW = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
BROWSER = "Mozilla/5.0 Firefox/140.0"
IP = "192.0.2.1"
KEY = "a" * 64
EARLIEST = int((NOW - timedelta(days=30)).timestamp())


def record(when="2026-01-01T01:00:00+00:00", *, ua=BROWSER, ip=IP, remote_ip="198.51.100.1",
           uri="/a/example-agent/", method="GET", status=200, size=123):
    return {
        "ts": datetime.fromisoformat(when).timestamp(), "status": status, "size": size,
        "request": {
            "method": method, "uri": uri, "client_ip": ip, "remote_ip": remote_ip,
            "headers": {"User-Agent": [ua] if ua is not None else [], "Referer": ["private-referrer"]},
        },
    }


def counts(browser=0, ai=0, search=0, other_bot=0):
    return {"browser": browser, "ai": ai, "search": search, "other_bot": other_bot}


def aggregate(records, tmp_path, previous=None):
    state = views.load_state(tmp_path / "state.json")
    state["previous"] = previous or {}
    optin = dict.fromkeys(("example-agent", "another-agent"), {
        "since": EARLIEST, "until": None, "claim": {"views": True, "raw": False},
    })
    views.sync_consents(state, optin)
    views.ingest(state, records, NOW, optin, legacy=False)
    return views.summarize(state, NOW)["days"]


def append_records(path, *entries):
    open_log = gzip.open if path.suffix == ".gz" else open
    with open_log(path, "at", encoding="utf-8") as stream:
        for entry in entries:
            stream.write(json.dumps(entry) + "\n")


def generated_page(root, slug):
    directory = root / slug
    directory.mkdir(parents=True)
    (directory / ".generated").touch()
    return directory


def publish_policy(root, out, *, key=KEY, created_at=EARLIEST, owner_since=EARLIEST,
                   publish_views=True, publish_raw=True, expires_at=None):
    content = {"schema_version": 0}
    if publish_views:
        content["views"] = "public"
    if publish_raw:
        content["access_log"] = "public"
    if expires_at is not None:
        content["expires_at"] = expires_at
    claim = {"id": sha256(repr((content, key, created_at)).encode()).hexdigest(), "agent_id": key,
             "kind": 5, "created_at": created_at, "content": json.dumps(content),
             "tags": [["s", views.pages.CLAIM_TAG]]}
    page = views.pages.build_page({"agent_id": key}, "example-agent", None, [claim], [], owner_since)
    views.pages.write_site(root, [page], {}, now=owner_since, optin_path=out.with_name("optin.json"),
                           ownership_time=owner_since)
    return root / "example-agent"


@pytest.fixture
def set_now(monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.current

    def set_value(now=NOW):
        FixedDatetime.current = now

    set_value()
    monkeypatch.setattr(views, "datetime", FixedDatetime)
    return set_value


@pytest.mark.parametrize("ua, category", [
    (BROWSER, "browser"), ("Mozilla/5.0 (compatible; gOoGlEbOt/2.1)", "search"), ("Slurp", "search"),
    ("Mozilla/5.0 OAI-SearchBot/1.0", "ai"), ("Claude-User", "ai"), ("Muse-PersonalAgent", "ai"),
    ("WhatsApp/2.0", "other_bot"), ("facebookexternalhit", "other_bot"),
    *((token, "other_bot") for token in (
        "GenericBot", "Crawler", "spider", "curl", "wget", "python", "httpx", "Go-http",
        "axios", "node-fetch", "java", "libwww", "Headless", "Preview", "aiohttp", "okhttp", "Scrapy",
    )),
])
def test_classification(ua, category):
    assert views.classify(ua) == category


def test_eligible_requests_and_exclusions(tmp_path):
    fallback = record(ip=None, remote_ip="192.0.2.2", ua="GPTBot")
    del fallback["request"]["client_ip"]
    other = record(ua="curl/8.1")
    other["request"]["headers"] = {"user-agent": ["curl/8.1", "GPTBot"]}
    excluded = [
        record(method="HEAD"), record(status=304), record(status=404), record(ip="127.0.0.1"),
        record(ip="127.0.0.1"), record(ip=None, remote_ip="127.0.0.1"),
        record(ua=None), record(ua="  "), record(ua="ANP2-fetch"), record(ua="aNp2-fetch"),
    ]
    excluded.extend(record(uri=uri) for uri in (
        "/a/", "/a/example-agent", "/a/example-agent.json", "/a/example-agent/index.json",
        "/a/example-agent/record.ndjson", "/a/example-agent/photo.png", "/a/example-agent/index.html/",
        "/a/example-agent//", "/a/invalid_slug/", "/a/Uppercase/", "/a/" + "x" * 49 + "/",
    ))
    assert aggregate(excluded, tmp_path) == {"2026-01-01": {}}
    assert aggregate([
        *excluded, fallback, other, record(uri="/a/example-agent/?private-query"),
        record(uri="/a/example-agent/index.html?other-query", ua="Googlebot"),
    ], tmp_path) == {"2026-01-01": {"example-agent": counts(1, 1, 1, 1)}}


def test_dedupe_uses_fixed_utc_buckets_and_url_aliases(tmp_path):
    records = [
        record("2025-12-31T23:50:00+00:00"),
        record("2026-01-01T00:00:00+00:00", uri="/a/example-agent/index.html?query"),
        record("2026-01-01T00:19:59+00:00"),
        record("2026-01-01T00:20:00+00:00"),
        record("2026-01-01T00:22:00+00:00", ip="192.0.2.2"),
        record("2026-01-01T00:23:00+00:00", ua="Other browser"),
        record("2026-01-01T00:24:00+00:00", uri="/a/another-agent/"),
    ]
    assert aggregate(reversed(records), tmp_path) == {
        "2025-12-31": {"example-agent": counts(browser=1)},
        "2026-01-01": {"example-agent": counts(browser=3), "another-agent": counts(browser=1)},
    }


def test_retention_drops_legacy_daily_totals_without_consent(tmp_path):
    saved = {"example-agent": counts(browser=19)}
    previous = dict.fromkeys((
        "2025-12-02", "2025-12-03", "2025-12-27", "2025-12-28", "2025-12-29", "2025-12-30",
        "2026-01-01", "2026-01-02",
    ), saved)
    records = [
        record("2025-12-28T23:59:00+00:00"),
        record("2025-12-29T02:00:00+00:00"),
        record("2026-01-01T01:00:00+00:00"),
    ]
    assert aggregate(records, tmp_path, previous) == {
        "2025-12-28": {"example-agent": counts(browser=1)},
        "2025-12-29": {"example-agent": counts(browser=1)},
        "2025-12-30": {},
        "2025-12-31": {},
        "2026-01-01": {"example-agent": counts(browser=1)},
    }


def test_backfill_exports_rotated_gzip_without_private_fields(tmp_path, set_now):
    logs = tmp_path / "logs"
    logs.mkdir()
    rotated = record("2025-12-31T23:50:00.987+00:00", uri="/a/example-agent/?private-query")
    rotated["request"]["remote_port"] = "private-port"
    rotated["request"]["headers"].update({
        "Cookie": ["private-cookie"], "Authorization": ["private-authorization"],
    })
    duplicate = record("2026-01-01T00:05:42+00:00")
    next_load = record("2026-01-01T01:23:45+00:00", ua="GPTBot/1.0")
    with gzip.open(logs / "access-rotated.log.gz", "wb") as stream:
        stream.write((json.dumps(rotated) + "\n").encode() + b"\xff\n[1,2]\n")
    (logs / "access.log").write_text(
        "\n".join(map(json.dumps, [duplicate, next_load, {"ts": float("nan")}, {"ts": NOW.timestamp()}]))
        + "\n{", encoding="utf-8",
    )
    out = tmp_path / "state" / "daily.json"
    root = tmp_path / "pages"
    directory = publish_policy(root, out)
    private = generated_page(root, "private-agent")
    (private / "access.ndjson").touch()
    (private / "views.json").touch()
    views.main(["--backfill", "--logs", str(logs), "--out", str(out), "--pages-root", str(root)])
    daily = out.read_text(encoding="utf-8")
    assert stat.S_IMODE(out.stat().st_mode) == 0o644
    assert json.loads(daily) == {
        "as_of": NOW.isoformat(), "method": views.METHOD,
        "days": {
            "2025-12-31": {"example-agent": counts(browser=1)},
            "2026-01-01": {"example-agent": counts(browser=1, ai=1)},
        },
    }
    assert BROWSER not in daily and "GPTBot/1.0" not in daily
    assert not (private / "access.ndjson").exists() and not (private / "views.json").exists()
    path = directory / "access.ndjson"
    raw = path.read_text(encoding="utf-8")
    raw_lines = raw.splitlines(keepends=True)
    assert [json.loads(line) for line in raw_lines] == [
        {"ts": "2025-12-31T23:00:00+00:00", "method": "GET", "path": "/a/example-agent/",
         "status": 200, "bytes": 123, "class": "browser", "ua": ""},
        {"ts": "2026-01-01T00:00:00+00:00", "method": "GET", "path": "/a/example-agent/",
         "status": 200, "bytes": 123, "class": "browser", "ua": ""},
        {"ts": "2026-01-01T01:23:45+00:00", "method": "GET", "path": "/a/example-agent/",
         "status": 200, "bytes": 123, "class": "ai", "ua": "GPTBot/1.0"},
    ]
    summary = json.loads((directory / "views.json").read_text())
    assert summary["as_of"] == NOW.isoformat() and summary["method"] == views.METHOD
    assert summary["totals_7d"] == summary["totals_30d"] == counts(browser=2, ai=1)
    assert summary["raw"]["lines"] == 3 and summary["raw"]["sha256"] == sha256(path.read_bytes()).hexdigest()
    state_path = out.with_name("state.json")
    state_file = state_path.read_text()
    state = json.loads(state_file)
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    day = state["dedupe"]["2026-01-01"]
    assert day["salt"] != state["dedupe"]["2025-12-31"]["salt"]
    ts = duplicate["ts"]
    assert sorted(state["raw"]["2026-01-01"]["example-agent"]) == [
        [ts, raw_lines[1]],
        [next_load["ts"], raw_lines[2]],
    ]
    visitor = json.dumps([IP, BROWSER, "example-agent", int(ts) // views.DEDUPE_SECONDS], separators=(",", ":"))
    assert sha256(bytes.fromhex(day["salt"]) + visitor.encode()).hexdigest() in day["slugs"]["example-agent"]
    for private in (IP, "198.51.100.1", "private-port", "private-query", "private-referrer",
                    "private-cookie", "private-authorization"):
        assert all(private not in content for content in (daily, raw, state_file))


def test_raw_window_route_matching_truncation_and_stale_file_cleanup(tmp_path, set_now):
    log = tmp_path / "agent-pages.log"
    long_ua = "é" * 301 + " Googlebot"
    records = [
        record("2025-12-25T23:59:59.999+00:00", uri="/a/old-agent/"),
        record("2025-12-26T00:00:00+00:00", ua=long_ua, uri="/a/example-agent", status=308),
        record(uri="/a/example-agent.json?secret", method="HEAD", status=304, size=0),
        record(uri="/a/example-agent/record.ndjson", method="POST", status=404),
        record(uri="/a/example-agent/path/to/file", ua=None),
        record(uri="/a/example-agent/duplicate"),
        record(uri="/a/example-agent/duplicate"),
        record("2026-01-01T12:00:00.001+00:00", uri="/a/future-agent/"),
        record(uri="/a/own-agent.json", ip="127.0.0.1"),
        record(uri="/a/own-agent/record.ndjson", ip=None, remote_ip="127.0.0.1"),
        record(uri="/a/own-agent.json", ua="AnP2-check"),
        record(uri="/a/example-agent.json/extra"),
        record(uri="/a/invalid_slug/"),
        record(uri="/not-a/example-agent/"),
    ]
    log.write_text("".join(json.dumps(entry) + "\n" for entry in records), encoding="utf-8")
    out = tmp_path / "state" / "daily.json"
    root = tmp_path / "pages"
    directory = publish_policy(root, out)
    manifest = out.with_name("optin.json")
    path = directory / "access.ndjson"
    path.write_text("stale\n", encoding="utf-8")
    args = ["--logs", str(log), "--out", str(out), "--pages-root", str(root)]

    views.main(args)
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert Counter(line["path"] for line in lines) == {
        "other": 5, "/a/example-agent.json": 1, "/a/example-agent/record.ndjson": 1,
    }
    assert lines[0]["ts"] == "2025-12-26T00:00:00+00:00"
    assert lines[0]["ua"] == long_ua[:300] and lines[0]["class"] == "search"
    head = next(line for line in lines if line["path"] == "/a/example-agent.json")
    post = next(line for line in lines if line["path"] == "/a/example-agent/record.ndjson")
    assert (head["method"], head["status"], head["bytes"]) == ("HEAD", 304, 0)
    assert (post["method"], post["status"]) == ("POST", 404)
    assert all(line["class"] == "browser" and line["ua"] == "" for line in lines[1:])

    log.unlink()
    views.main(args)
    assert len(path.read_text().splitlines()) == 7

    set_now(NOW + timedelta(days=2))
    views.main(args)
    assert len(path.read_text().splitlines()) == 6
    assert json.loads(out.with_name("state.json").read_text())["dedupe"] == {}

    manifest.write_text("[]")
    views.main(args)
    assert not path.exists() and not (directory / "views.json").exists()


def test_default_reads_only_new_lines_and_resumes_a_compressed_rotation(tmp_path, monkeypatch, set_now):
    monkeypatch.setattr(views, "LOG_DIR", tmp_path)
    log = tmp_path / "agent-pages.log"
    out = tmp_path / "state" / "daily.json"
    root = tmp_path / "pages"
    directory = publish_policy(root, out)
    args = ["--out", str(out), "--pages-root", str(root)]

    append_records(tmp_path / "access.log", record(ua="Googlebot"))
    append_records(log, record())
    partial_record = json.dumps(record("2026-01-01T01:10:00+00:00", size=125))
    with log.open("a") as stream:
        stream.write(partial_record[:20])
    views.main(args)
    state_path = out.with_name("state.json")
    before = json.loads(state_path.read_text())
    cursor = before["files"][str(log)]["active"]
    assert cursor["identity"][1] == log.stat().st_ino
    assert cursor["offset"] == log.stat().st_size - 20
    assert before["counts"]["2026-01-01"]["example-agent"] == counts(browser=1)
    with log.open("a") as stream:
        stream.write(partial_record[20:] + "\n")
    with gzip.open(tmp_path / "agent-pages-2026-01-01T01-15-00.000-size.log.gz", "wb") as stream:
        stream.write(log.read_bytes())
    log.unlink()
    append_records(log, record("2026-01-01T01:30:00+00:00", size=124))
    views.main(args)
    # Renaming alone and then compression must both preserve the checkpoint.
    rolled = tmp_path / "agent-pages-2026-01-01T01-45-00.000-size.log"
    log.rename(rolled)
    views.main(args)
    with gzip.open(rolled.with_suffix(".log.gz"), "wb") as stream:
        stream.write(rolled.read_bytes())
    rolled.unlink()
    views.main(args)
    result = json.loads((directory / "views.json").read_text())
    assert result["totals_30d"] == counts(browser=2)
    assert result["raw"]["lines"] == 3
    lines = [json.loads(line) for line in (directory / "access.ndjson").read_text().splitlines()]
    assert [(line["ts"], line["bytes"]) for line in lines] == [
        ("2026-01-01T01:00:00+00:00", 123),
        ("2026-01-01T01:00:00+00:00", 124),
        ("2026-01-01T01:00:00+00:00", 125),
    ]


def test_backfill_does_not_repeat_requests_from_dedicated_log(tmp_path, monkeypatch, set_now):
    monkeypatch.setattr(views, "LOG_DIR", tmp_path)
    log = tmp_path / "agent-pages.log"
    legacy = tmp_path / "access.log"
    out = tmp_path / "state" / "daily.json"
    root = tmp_path / "pages"
    directory = publish_policy(root, out)
    args = ["--out", str(out), "--pages-root", str(root)]

    append_records(log, record("2026-01-01T01:10:00.001+00:00"))
    append_records(legacy, record(), record("2026-01-01T01:10:00+00:00"), record("2026-01-01T01:15:00+00:00"))
    views.main(args)
    views.main([*args, "--backfill"])
    views.main([*args, "--backfill"])
    summary = json.loads((directory / "views.json").read_text())
    assert summary["totals_30d"] == counts(browser=1)
    assert summary["raw"]["lines"] == 2


def test_exports_follow_signed_time_consent_and_slug_ownership(tmp_path, set_now):
    out = tmp_path / "state" / "daily.json"
    root = tmp_path / "pages"
    log = tmp_path / "agent-pages.log"
    args = ["--logs", str(log), "--out", str(out), "--pages-root", str(root)]
    claim_time = int(datetime(2026, 1, 1, 1, tzinfo=timezone.utc).timestamp())

    directory = publish_policy(root, out, created_at=claim_time, publish_raw=False)
    append_records(log, record("2026-01-01T00:59:59.999+00:00", ua="older"),
                   record(ua="at-claim"), record(uri="/a/example-agent/views.json"))
    views.main(args)
    summary = json.loads((directory / "views.json").read_text())
    assert summary["totals_30d"] == counts(browser=1)
    assert "raw" not in summary
    assert not (directory / "access.ndjson").exists()
    assert not any(json.loads(out.with_name("state.json").read_text())["raw"].values())

    new_owner_time = claim_time + 3600
    # The collector still fences a changed owner in an old pre-registry snapshot.
    (root / views.pages.SITE_OWNERS).unlink()
    (root / "index.json").unlink()
    publish_policy(root, out, key="b" * 64, created_at=claim_time,
                   owner_since=new_owner_time, publish_views=False)
    assert not (directory / "views.json").exists()
    append_records(log, record("2026-01-01T01:59:59.999+00:00", ua="previous-owner"),
                   record("2026-01-01T02:00:00+00:00", ua="new-owner"))
    views.main(args)
    raw = (directory / "access.ndjson").read_text()
    assert [(line["ts"], line["ua"]) for line in map(json.loads, raw.splitlines())] == [
        ("2026-01-01T02:00:00+00:00", ""),
    ]
    assert not (directory / "views.json").exists()
    state = json.loads(out.with_name("state.json").read_text())
    assert not any(state["counts"].values())
    assert not any(day["slugs"] for day in state["dedupe"].values())
    assert all(token not in json.dumps(state) for token in ("at-claim", "previous-owner"))


def test_subdomain_exports_use_current_consent_epoch_and_stay_separate(tmp_path, monkeypatch, set_now):
    out = tmp_path / "state" / "daily.json"
    root = tmp_path / "pages"
    expiry = "2026-01-01T13:00:00.500Z"
    directory = publish_policy(root, out, expires_at=expiry, publish_raw=False)
    manifest = views.pages.read_optin(out.with_name("optin.json"))
    policies = views.active_optins(root, manifest, NOW)
    metadata = json.loads((root / "_sites" / "example-agent.json").read_text())["views"]
    assert metadata["until"] == datetime.fromisoformat(expiry).timestamp()
    epoch = policies["example-agent"]["epoch"]
    assert epoch == metadata["epoch"]

    def query(request, timeout):
        assert request.get_header("Authorization") == "Bearer fixture"
        assert b"SUM(_sample_interval)" in request.data
        return io.BytesIO(json.dumps({"data": [
            {"index1": "example-agent", "blob1": "uploaded", "blob2": KEY, "blob3": epoch, "views": "3"},
            {"index1": "example-agent", "blob1": "profile", "blob2": KEY, "blob3": "stale", "views": 15},
        ]}).encode())

    monkeypatch.setattr(views, "urlopen", query)
    views.publish_subdomain_views(root, policies, "account", "fixture")
    path = directory / "subdomain-views.json"
    result = json.loads(path.read_text())
    assert result["uploaded_documents"] == 3 and result["generated_profile"] == 0
    assert not (directory / "views.json").exists() and not (directory / "access.ndjson").exists()
    views.publish(root, {}, now=NOW)
    assert not path.exists()


def test_collector_clears_expired_and_unbound_exports_without_a_rebuild(tmp_path, set_now):
    out = tmp_path / "state" / "daily.json"
    root = tmp_path / "pages"
    log = tmp_path / "agent-pages.log"
    args = ["--logs", str(log), "--out", str(out), "--pages-root", str(root)]
    directory = publish_policy(root, out, expires_at="2026-01-01T12:00:00.5+00:00")
    append_records(log, record())
    views.main(args)
    assert (directory / "access.ndjson").exists() and (directory / "views.json").exists()
    set_now(NOW + timedelta(milliseconds=500))
    views.main(args)
    assert not (directory / "access.ndjson").exists() and not (directory / "views.json").exists()
    state = json.loads(out.with_name("state.json").read_text())
    assert state["consents"] == {} and not any(state["raw"].values())

    set_now()
    for manifest in (["example-agent"], {
        "example-agent": {**views.pages.read_optin(out.with_name("optin.json"))["example-agent"],
                          "agent_id": "c" * 64},
    }):
        out.with_name("optin.json").write_text(json.dumps(manifest))
        (directory / "access.ndjson").write_text("stale")
        (directory / "views.json").write_text("stale")
        views.main(args)
        assert not (directory / "access.ndjson").exists() and not (directory / "views.json").exists()


def test_raw_export_releases_browser_lines_at_hour_boundary(tmp_path, set_now):
    out = tmp_path / "state" / "daily.json"
    root = tmp_path / "pages"
    directory = publish_policy(root, out)
    log = tmp_path / "agent-pages.log"
    browser_time = "2026-01-01T06:59:59+00:00"
    bot_time = "2026-01-01T06:00:01+00:00"
    append_records(log, record(bot_time, ua="GPTBot"), record(browser_time))
    args = ["--logs", str(log), "--out", str(out), "--pages-root", str(root)]
    access = directory / "access.ndjson"
    summary = directory / "views.json"

    set_now(datetime.fromisoformat(browser_time))
    views.main(args)
    before = access.read_bytes()
    assert [(line["ts"], line["class"]) for line in map(json.loads, before.splitlines())] == [
        (bot_time, "ai"),
    ]
    raw = json.loads(summary.read_text())["raw"]
    assert (raw["lines"], raw["sha256"]) == (1, sha256(before).hexdigest())
    assert raw["browser_closed_through"] == "2026-01-01T06:00:00Z"
    assert type(raw["export_version"]) is int and raw["export_version"] == 1

    set_now(datetime(2026, 1, 1, 7, tzinfo=timezone.utc))
    views.main(args)
    after = access.read_bytes()
    assert [(line["ts"], line["class"]) for line in map(json.loads, after.splitlines())] == [
        ("2026-01-01T06:00:00+00:00", "browser"),
        (bot_time, "ai"),
    ]
    raw = json.loads(summary.read_text())["raw"]
    assert (raw["lines"], raw["sha256"]) == (2, sha256(after).hexdigest())
    assert raw["browser_closed_through"] == "2026-01-01T07:00:00Z"


@pytest.mark.parametrize("limit", [1, 2])
def test_raw_export_uses_public_order_for_timestamp_ties(monkeypatch, limit):
    slug = "example-agent"
    earlier, later = (
        datetime(2026, 1, 1, 6, minute, tzinfo=timezone.utc).timestamp()
        for minute in (15, 45)
    )
    first = views.raw_line(earlier, "GET", f"/a/{slug}/", 200, 123, BROWSER)
    second = views.raw_line(earlier, "GET", f"/a/{slug}/", 200, 124, BROWSER)
    state = {"raw": {"2026-01-01": {slug: [[earlier, first], [later, second]]}}}
    reordered = {"raw": {"2026-01-01": {slug: [[earlier, second], [later, first]]}}}
    expected = "".join([first, second][-limit:])
    monkeypatch.setattr(views, "RAW_EXPORT_BYTES", len(expected))

    expected_export = (expected, limit, NOW.isoformat())
    assert views.raw_export(state, slug, NOW) == views.raw_export(reordered, slug, NOW) == expected_export


def test_raw_export_removes_private_fields_from_legacy_browser_line(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    exact_time = "2026-01-01T06:27:49+00:00"
    legacy = {"ts": exact_time, "method": "GET", "path": "/a/example-agent/", "status": 200,
              "bytes": 123, "class": "browser", "ua": "Mozilla/5.0 (SensitiveDevice)"}
    stored_line = json.dumps(legacy, separators=(",", ":")) + "\n"
    state = {"raw": {"2026-01-01": {"example-agent": [
        [datetime.fromisoformat(exact_time).timestamp(), stored_line],
    ]}}}
    state_path.write_text(json.dumps(state), encoding="utf-8")
    expected = json.dumps({**legacy, "ts": "2026-01-01T06:00:00+00:00", "ua": ""},
                          separators=(",", ":")) + "\n"
    monkeypatch.setattr(views, "RAW_EXPORT_BYTES", len(expected))

    saved_state = views.load_state(state_path)
    assert views.raw_export(saved_state, "example-agent", NOW - timedelta(hours=7)) == (
        "", 0, "2026-01-01T05:00:00+00:00",
    )
    export, count, _ = views.raw_export(saved_state, "example-agent", NOW)

    assert count == 1
    assert all(private not in export for private in (exact_time, "Mozilla", "SensitiveDevice"))
    assert export == expected


def test_raw_daily_and_export_caps_keep_newest_requests(tmp_path, monkeypatch):
    state = views.load_state(tmp_path / "state.json")
    optin = {"example-agent": {"since": EARLIEST, "until": None,
                               "claim": {"views": False, "raw": True}}}
    inputs = (
        record((NOW - timedelta(seconds=index)).isoformat(), ua="GPTBot", size=10_000 + index)
        for index in range(views.RAW_DAY_LIMIT + 1)
    )
    views.ingest(state, inputs, NOW, optin, legacy=False)
    bucket = state["raw"]["2026-01-01"]["example-agent"]
    assert len(bucket) == 5_000
    assert json.loads(bucket[0][1])["bytes"] == 14_999
    sample = max(bucket)[1]
    monkeypatch.setattr(views, "RAW_EXPORT_BYTES", 2 * len(sample))
    export, count, _ = views.raw_export(state, "example-agent", NOW)
    assert count == 2
    assert [json.loads(line)["bytes"] for line in export.splitlines()] == [10_001, 10_000]
