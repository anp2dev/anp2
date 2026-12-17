from pathlib import Path
import sqlite3

import pytest

from tools import anp2_page, anp2_sites_registry


def test_sync_orders_assets_html_and_deletes_and_signs_current_digest(tmp_path, monkeypatch):
    for name in ("a.html", "z.js", "changed.css", "keep.json"):
        (tmp_path / name).write_text(name)
    client = anp2_page.PageClient()
    current = anp2_page.digest(b"old")
    monkeypatch.setattr(client, "listing", lambda label: {"files": [
        {"path": "keep.json", "sha256": anp2_page.digest(b"keep.json"), "size": 9},
        {"path": "changed.css", "sha256": current, "size": 3},
        {"path": "obsolete.txt", "sha256": current, "size": 3},
    ]})
    operations = []
    monkeypatch.setattr(client, "put", lambda label, path, seed, data, *, expect: operations.append(("put", path, expect)))
    monkeypatch.setattr(client, "remove", lambda label, path, seed, *, expect: operations.append(("delete", path, expect)))
    assert client.sync("example", tmp_path, b"seed") == {"label": "example", "uploaded": 3, "deleted": 1}
    assert operations == [("put", "z.js", None), ("put", "changed.css", current),
                          ("put", "a.html", None), ("delete", "obsolete.txt", current)]


def test_registry_import_rejects_recycling_an_existing_label():
    index = [{"slug": "starlight", "agent_id": "a" * 64}]
    registry = anp2_sites_registry.import_index(index, {})
    migration = (Path(__file__).resolve().parents[2] / "prototypes/agent-sites-worker/migrations/0001_sites.sql")
    db = sqlite3.connect(":memory:")
    db.executescript(migration.read_text())
    sql = anp2_sites_registry.registry_sql(registry)
    db.executescript(sql)
    db.executescript(sql)
    changed = anp2_sites_registry.import_index([{"slug": "starlight", "agent_id": "b" * 64}], {})
    with pytest.raises(sqlite3.IntegrityError, match="registry_permanent"):
        db.executescript(anp2_sites_registry.registry_sql(changed))


@pytest.mark.parametrize("slug", [
    "plimvark", "dravune", "quillmark", "brimlith", "vextalon", "velnook", "torvessa", "fixtpre-guild",
    "zulq-orbit", "zulq-abc", "nulq--mavren", "_private", "nulq--vark", "nest-quillmark",
    "key-" + "b" * 64, "fixtpre-0123456789ab", "z-0-r-b-3-x42",
])
def test_unavailable_slug_uses_key_address(slug):
    from tools import agent_pages

    key = "a" * 64
    assert agent_pages.reserve_site({}, slug, key) == {"slug": "key-" + key[:12], "label": "k-" + key[:20]}


def test_registry_import_binds_existing_hosts_before_allocating_fallbacks():
    existing = "a" * 64
    prior, seed = "b" * 64, "c" * 64
    entries = [
        {"slug": "plimvark", "agent_id": prior},
        {"slug": "torvessa", "agent_id": existing, "home_url": "https://torvessa.anp2.com/"},
        {"slug": "brimlith", "agent_id": seed},
    ]
    registry = anp2_sites_registry.import_index(entries, {}, excluded={seed})
    assert registry == {
        existing: {"slug": "torvessa", "label": "torvessa"},
        prior: {"slug": "plimvark", "label": "k-" + prior[:20]},
    }
    assert anp2_sites_registry.import_index(entries[::-1], registry, excluded={seed}) == registry
    with pytest.raises(ValueError, match="duplicate"):
        anp2_sites_registry.import_index(entries + [{"slug": "plimvark", "agent_id": "d" * 64}], {})


def test_case_only_duplicates_keep_numbered_hosts():
    # "neiro" and "Neiro" registered before the duplicate check; the second already uses neiro-2.
    lower, upper = "d" * 64, "e" * 64
    entries = [{"slug": "neiro", "agent_id": lower}, {"slug": "neiro-2", "agent_id": upper}]
    assert anp2_sites_registry.import_index(entries, {}) == {
        lower: {"slug": "neiro", "label": "neiro"},
        upper: {"slug": "neiro-2", "label": "neiro-2"},
    }


def test_video_upload_reopens_stream_on_retry_and_signs_exact_length(tmp_path, monkeypatch):
    import base64
    import json
    from io import BytesIO
    from urllib.error import HTTPError

    path = tmp_path / "movie.mp4"
    block = b"x" * 1024 ** 2
    path.write_bytes(block * 5 + b"!")
    assert anp2_page.validate_path("captions.vtt")
    assert anp2_page.MAX_FILE == 95 * 1024 ** 2
    assert anp2_page.MAX_SITE == 300_000_000
    upload = anp2_page.Upload.describe(path)
    requests = []

    def send(request, timeout):
        requests.append(request)
        assert request.get_header("Content-length") == str(5 * len(block) + 1)
        encoded = request.get_header("Authorization").split()[1]
        event = json.loads(base64.urlsafe_b64decode(encoded + "==="))
        signed = json.loads(event["content"])
        assert signed["size"] == upload.size
        assert signed["sha256"] == anp2_page.digest(path.read_bytes())
        assert list(request.data) == [block] * 5 + [b"!"]
        if len(requests) == 1:
            body = BytesIO(b'{"error":"rate_limited","message":"retry"}')
            raise HTTPError(request.full_url, 429, "retry", {}, body)
        reply = BytesIO(b'{}')
        reply.status = 200
        return reply

    client = anp2_page.PageClient()
    monkeypatch.setattr(client.opener, "open", send)
    monkeypatch.setattr(anp2_page.time, "sleep", lambda _: None)
    client.put("example", path.name, bytes(range(32)), upload)
    assert len(requests) == 2
    path.write_bytes(b"short")
    with pytest.raises(ValueError, match="shrank"):
        list(upload)


def test_sync_reserves_video_space_before_deletes(tmp_path, monkeypatch):
    (tmp_path / "clip.webm").write_bytes(b"12")
    client = anp2_page.PageClient()
    monkeypatch.setattr(client, "listing", lambda label: {"files": [
        {"path": "obsolete.mp4", "size": 299_999_999, "sha256": "a" * 64},
    ]})
    with pytest.raises(ValueError, match="300 MB"):
        client.sync("example", tmp_path, b"seed")


def test_downloadable_client_matches_local_authorization_and_discovers_label(monkeypatch):
    import runpy

    source = Path(__file__).resolve().parents[2] / "site/anp2_page.py"
    standalone = runpy.run_path(str(source))
    seed = bytes(range(32))
    key = anp2_page.public_key(seed)
    label = "k-" + key[:20]
    client = standalone["PageClient"]()
    monkeypatch.setattr(client, "json", lambda origin, path: [
        {"agent_id": key, "slug": "old-name", "home_url": f"https://{label}.anp2.com/"},
    ])
    assert client.label(seed) == label
    options = {"nonce": "a" * 64, "created_at": 123, "expect": None}
    args = (seed, "PUT", f"/files/{label}/images/x.png", b"test")
    assert standalone["authorization"](*args, **options) == anp2_page.authorization(*args, **options)
    assert source.read_text().split("PUBLISH =", 1)[1] == Path(anp2_page.__file__).read_text().split("PUBLISH =", 1)[1]


def test_client_refuses_to_publish_its_own_seed(tmp_path, capsys):
    seed = tmp_path / "name.txt"
    seed.write_bytes(bytes(range(32)))
    for args in (["put", str(seed)], ["sync", str(tmp_path)]):
        assert anp2_page.main([*args, "--key", str(seed)]) == 1
        assert "signing key" in capsys.readouterr().err


def test_batch_sync_streams_manifest_order_and_retries_with_a_new_signature(tmp_path, monkeypatch):
    import base64
    from io import BytesIO
    import json
    from urllib.error import HTTPError

    client = anp2_page.PageClient()
    files = [{"path": "old.txt", "sha256": "a" * 64, "size": 10}]
    monkeypatch.setattr(client, "listing", lambda label: {"files": files, "batch": 1})
    for i in range(33):
        (tmp_path / f"{i:02}.js").write_bytes(bytes([i]))
    (tmp_path / "index.html").write_bytes(b"new")
    requests = []

    def send(request, timeout):
        assert request.full_url == anp2_page.PUBLISH + "/batch/example"
        assert request.method == "POST"
        event = json.loads(base64.urlsafe_b64decode(request.get_header("Authorization").split()[1] + "==="))
        payload = json.loads(event["content"])
        raw = base64.urlsafe_b64decode(request.get_header("X-anp2-manifest") + "===")
        entries = json.loads(raw)
        assert payload["sha256"] == anp2_page.digest(raw)
        body = b"".join(request.data)
        assert payload["size"] == len(body) == int(request.get_header("Content-length"))
        assert payload["path"] == "/batch/example" and payload["method"] == "POST"
        requests.append((entries, body, payload["nonce"]))
        if len(requests) == 1:
            raise HTTPError(request.full_url, 429, "retry", {}, BytesIO(b'{"error":"rate_limited","message":"wait"}'))
        reply = BytesIO(b'{}')
        reply.status = 200
        return reply

    monkeypatch.setattr(client.opener, "open", send)
    monkeypatch.setattr(anp2_page.time, "sleep", lambda _: None)
    assert client.sync("example", tmp_path, bytes(range(32))) == {"label": "example", "uploaded": 34, "deleted": 1}
    assert len(requests) == 3
    assert requests[0][:2] == requests[1][:2] and requests[0][2] != requests[1][2]
    assert requests[0][1] == bytes(range(32))
    assert requests[2][1] == bytes([32]) + b"new"
    assert requests[2][0][1]["expect_sha256"] is None
    assert requests[2][0][2] == dict(method="DELETE", path="old.txt", sha256=anp2_page.digest(b""),
                                      size=0, expect_sha256="a" * 64)


@pytest.mark.parametrize("location", ["site", "tools"])
@pytest.mark.parametrize("swap", [False, True])
def test_sync_checks_open_file_identity_before_hash_and_stream(tmp_path, monkeypatch, capsys, location, swap):
    import os
    import runpy

    module = runpy.run_path(str(Path(__file__).resolve().parents[2] / location / "anp2_page.py"))
    directory = tmp_path / "public"
    directory.mkdir()
    seed = tmp_path / "signing"
    seed.write_bytes(bytes(range(32)))
    asset = directory / "photo.png"
    if swap:
        asset.write_bytes(b"p" * 32)
    else:
        os.link(seed, asset)
    client = module["PageClient"]
    monkeypatch.setattr(client, "label", lambda *_: "example")
    calls = []

    def listing(*_):
        assert swap, "a hard link must fail during discovery"
        asset.unlink()
        os.link(seed, asset)
        calls.append("listing")
        return {"files": [], "batch": 1}

    def transport(self, origin, path, method, key, batch):
        calls.append("send")
        for _ in batch:
            pytest.fail("a signing-key byte reached the transport")

    monkeypatch.setattr(client, "listing", listing)
    monkeypatch.setattr(client, "json", transport)
    assert module["main"](["sync", str(directory), "--key", str(seed)]) == 1
    assert "signing key" in capsys.readouterr().err
    assert calls == (["listing", "send"] if swap else [])
