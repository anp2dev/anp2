from hashlib import sha256
import json
from pathlib import Path

import pytest

from tools import agent_pages, migrate_site_images as migration


def frozen(root):
    directory = root / "a/aoi"
    directory.mkdir(parents=True)
    owner = "b" * 64
    entries = []
    for ext in ("png", "jpg", "webp"):
        data = f"stored {ext} bytes".encode()
        digest = sha256(data).hexdigest()
        (directory / f"{digest}.{ext}").write_bytes(data)
        entries.append(dict(status="live", agent_id=owner, ext=ext, sha256=digest, alt="Signed title",
                            expires_at="2099-01-01T00:00:00Z", url="https://files.anp2.com/old"))
    for status in ("removed", "expired"):
        entries.append(dict(status=status, agent_id=owner, ext="jpg", ground="removed",
                            sha256=sha256(status.encode()).hexdigest(), url="https://files.anp2.com/old"))
    (directory / "manifest.json").write_text(json.dumps(entries))
    return directory


def test_verified_manifest_only_ledger_and_generator(tmp_path, monkeypatch):
    directory = frozen(tmp_path)
    ledger = tmp_path / "ledger"
    remote, reads = {}, []

    def run(command, check):
        assert check and "--remote" in command
        assert command[:3] == ["wrangler", "r2", "object"]
        key = command[4]
        assert key.startswith("anp2-sites-static/_legacy/aoi/")
        path = Path(command[command.index("--file") + 1])
        if command[3] == "put":
            if key.endswith(".json"):
                assert len(reads) == 3
            assert command[-2:] == ["--cache-control", "public, max-age=60"]
            remote[key] = path.read_bytes()
        else:
            assert command[3] == "get"
            reads.append(key)
            path.write_bytes(remote[key])

    monkeypatch.setattr(migration.subprocess, "run", run)
    migration.main([str(tmp_path)])
    assert not remote and not reads
    migration.main([str(tmp_path), "--apply", "--ledger", str(ledger)])
    assert len(remote) == 4 and set(reads) == remote.keys()
    migration.main([str(tmp_path), "--verify"])
    assert len(reads) == 8
    manifest = ledger / "a/aoi/manifest.json"
    assert [path for path in ledger.rglob("*") if path.is_file()] == [manifest]
    assert manifest.read_bytes() == remote["anp2-sites-static/_legacy/aoi/manifest.json"]
    assert "files.anp2.com" in (directory / "manifest.json").read_text()
    assert "files.anp2.com" not in manifest.read_text()
    entries = agent_pages.manifest_images(ledger, "aoi", "b" * 64, "2100-01-01T00:00:00Z")
    assert len(entries) == 5
    for image in entries[:3]:
        assert image["status"] == "live" and "expires_at" not in image
        assert image["url"].startswith("https://static.anp2.com/_legacy/aoi/")
        assert "Available until removed on request" in "".join(agent_pages.render_gallery_image(image))
    assert all("url" not in entry for entry in entries[3:])
    assert not agent_pages.manifest_images(ledger, "aoi", "c" * 64, "2100-01-01T00:00:00Z")


@pytest.mark.parametrize("problem", ["missing", "orphan", "mismatch", "symlink", "expired", "invalid_ext"])
def test_local_validation_fails_before_remote_changes(tmp_path, monkeypatch, problem):
    directory = frozen(tmp_path)
    image = next(directory.glob("*.png"))
    manifest = directory / "manifest.json"
    if problem == "missing":
        image.unlink()
    elif problem == "orphan":
        (directory / "orphan.png").write_bytes(b"unknown")
    elif problem == "mismatch":
        image.write_bytes(b"changed")
    elif problem == "symlink":
        image.unlink()
        image.symlink_to(manifest)
    else:
        entries = json.loads(manifest.read_text())
        entries[0].update({"expires_at": "2020-01-01T00:00:00Z"} if problem == "expired" else {"ext": "../html"})
        manifest.write_text(json.dumps(entries))
    monkeypatch.setattr(migration.subprocess, "run", lambda *a, **kw: pytest.fail("Unexpected transfer"))
    with pytest.raises(SystemExit, match="1"):
        migration.main([str(tmp_path), "--apply"])


def test_remote_digest_failure_stops_before_manifests(tmp_path, monkeypatch):
    frozen(tmp_path)
    ledger = tmp_path / "ledger"

    def corrupt(command, check):
        assert not command[4].endswith(".json")
        if command[3] == "get":
            Path(command[-1]).write_bytes(b"wrong bytes")

    monkeypatch.setattr(migration.subprocess, "run", corrupt)
    with pytest.raises(SystemExit, match="1"):
        migration.main([str(tmp_path), "--apply", "--ledger", str(ledger)])
    assert not ledger.exists()
