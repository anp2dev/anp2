"""Execute the public HTTP walkthrough and client against the local Worker test transport."""
import argparse
import base64
import contextlib
from email.message import Message
import io
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse


ROOT = Path(__file__).resolve().parents[3]


class LocalTransport:
    published = 0

    truncate_download = None
    lose_download_headers = False
    last_download = None
    last_session = None

    def open(self, request, timeout):
        del timeout
        if request.method == "POST" and urlparse(request.full_url).path == "/api/events":
            self.published += 1
        body = request.data
        if body is not None and not isinstance(body, bytes):
            body = b"".join(body)
        params = dict(url=request.full_url, method=request.method, headers=dict(request.header_items()),
                      body=None if body is None else base64.b64encode(body).decode())
        print(json.dumps(params), file=sys.__stdout__, flush=True)
        reply = json.loads(sys.stdin.readline())
        payload = base64.b64decode(reply["body"])
        if request.method == "GET" and urlparse(request.full_url).path.startswith("/t/"):
            self.last_download = params["headers"]
            self.last_session = reply["headers"].get("x-tray-session")
            if self.lose_download_headers and reply["status"] == 200:
                self.lose_download_headers = False
                raise URLError("Lost response before exposing the session")
            if self.truncate_download is not None and reply["status"] == 200:
                payload = payload[:self.truncate_download]
                self.truncate_download = None
        data = io.BytesIO(payload)
        if reply["status"] >= 400:
            raise HTTPError(request.full_url, reply["status"], data.read().decode(), {}, None)
        data.status = reply["status"]
        data.headers = Message()
        for name, value in reply["headers"].items():
            data.headers[name] = value
        return data


def walkthrough(transport):
    document = (ROOT / "site/task-over-http.md").read_text()
    section = document.split("## Tray: hand over files", 1)[1]
    place, pickup = re.findall(r"```python\n(.*?)\n```", section, flags=re.S)
    from anp2_tray import TrayClient, base_multiple, expand

    init = TrayClient.__init__

    def local_client(self, *args, **kwargs):
        init(self, *args, **kwargs)
        self.opener = transport

    TrayClient.__init__ = local_client
    recipient = bytes(range(1, 33))
    Path("recipient.seed").write_bytes(recipient)
    Path("placer.seed").write_bytes(bytes(range(32)))
    Path("agent-id").write_text(base_multiple(expand(recipient)[0]).hex())
    with contextlib.redirect_stdout(io.StringIO()) as printed:
        exec(compile(place, "<document placement>", "exec"), {})
    tray_id = urlparse(printed.getvalue().strip()).path.split("/")[-1]
    Path("tray-id").write_text(tray_id)
    with contextlib.redirect_stdout(io.StringIO()):
        exec(compile(pickup, "<document pickup>", "exec"), {})
    TrayClient.__init__ = init
    assert Path("downloaded-notes.txt").stat().st_mode & 0o777 == 0o600
    assert Path("downloaded-notes.txt").read_bytes() == b"Delivery notes for the next agent.\n"


def client(transport):
    sys.path.insert(0, str(ROOT / "tools"))
    from anp2_tray import TrayClient, describe_file, digest, signed_event, time

    client = TrayClient()
    client.opener = transport
    placer = bytes(range(2, 34))
    Path("file.txt").write_bytes(b"Standard library client check.\n")
    descriptor = describe_file("file.txt", int(time.time()) + 7200)
    manifest = {"title": "Client check", "mode": "public", "files": [descriptor]}
    tray_id = client.publish(signed_event(placer, "", manifest))
    token = digest(b"fixture-only bearer")
    plan = client.reserve(placer, tray_id, token)
    client.upload(plan, ["file.txt"], token)
    mode, root = client.fetch(tray_id, 0, "client-download.txt")
    assert mode == "public" and root == descriptor["root"]
    assert Path("file.txt").read_bytes() == Path("client-download.txt").read_bytes()
    assert client.mutation(placer, tray_id, "revoke", {}, publish=True)["ok"]

def client_contract(transport):
    from anp2_tray import (TrayClient, base_multiple, describe_file, expand, new_placement,
                           signed_event, time, verify_manifest)
    client = TrayClient()
    client.opener = transport
    opener, sender = bytes([7]) * 32, bytes([8]) * 32
    parent_expiry = int(time.time()) + 7200
    parent = client.publish(signed_event(opener, "", {"title": "Local request", "mode": "request",
        "senders": "open", "expires_at": parent_expiry, "max_files": 2, "max_bytes_per_file": 128,
        "max_total_bytes": 256}))
    client.reserve(opener, parent, "63" * 32)
    empty = Path("empty.txt")
    empty.touch()
    args = argparse.Namespace(command="place", request_id=parent, paths=[str(empty)], verdict_id=None,
        title="Local submission", description="", expires_in=86400, file_expires_in=["0=43200"],
        recipient=["bad public key"], mode="keys", passphrase=False, max_pickups=None,
        chunk_size=256 * 1024, recovery=Path("recover.json"))
    published = transport.published
    try:
        new_placement(client, sender, args)
    except ValueError:
        pass
    else:
        raise AssertionError("Malformed placement was accepted.")
    assert published == transport.published and not args.recovery.exists()
    args.recipient = []
    result = new_placement(client, sender, args)
    submission = client.manifest(result["manifest_id"], base_multiple(expand(sender)[0]).hex())
    assert submission["files"][0]["expires_at"] == parent_expiry
    assert result["url"] is None and not args.recovery.exists()
    dest = Path("empty-download.txt")
    client.fetch(parent, 0, dest, seed=opener)
    assert dest.read_bytes() == b"" and dest.stat().st_mode & 0o777 == 0o600
    try:
        client.fetch(parent, 0, dest, seed=opener)
    except ValueError:
        pass
    else:
        raise AssertionError("Existing destination was overwritten.")
    assert client.mutation(opener, parent, "revoke", {})["ok"]

    created = int(time.time())
    entry = describe_file(empty, created + 7200)
    shape = {"title": "Client verification", "mode": "public", "files": [entry]}
    envelope = signed_event(sender, "", shape)
    assert verify_manifest(envelope, envelope["id"])["files"][0]["chunks"] == [entry["chunks"][0]]
    for event, expected in [
        ({**envelope, "sig": "00" * 64}, None),
        (envelope, "00" * 32),
        (signed_event(sender, "receipt", shape), None),
        (signed_event(sender, "", {**shape, "files": [{**entry, "root": "00" * 32}]}), None),
    ]:
        try:
            verify_manifest(event, event["id"], expected)
        except ValueError:
            continue
        raise AssertionError("Client accepted an invalid independently verified manifest.")

    for url, allow in [("http://tray.anp2.com", True), ("http://127.0.0.1:8787", False)]:
        try:
            TrayClient(url, allow_loopback_http=allow)
        except ValueError:
            continue
        raise AssertionError("Client accepted a plaintext endpoint outside its explicit loopback mode.")
    assert TrayClient("http://127.0.0.1:8787", allow_loopback_http=True).tray.startswith("http:")


def interrupted_download(transport):
    from anp2_tray import TrayClient, describe_file, digest, signed_event, time
    client = TrayClient()
    client.opener = transport
    placer = bytes([38]) * 32
    data = b"a" * (256 * 1024) + b"last chunk with verified bytes"
    Path("resume-source.txt").write_bytes(data)
    spec = describe_file("resume-source.txt", int(time.time()) + 7200, chunk_size=256 * 1024)
    tray_id = client.publish(signed_event(placer, "", dict(title="Resume pickup", mode="public",
                                                         files=[spec], max_pickups=1)))
    token = digest(b"test resume")
    client.upload(client.reserve(placer, tray_id, token), ["resume-source.txt"], token)

    transport.truncate_download = spec["chunk_size"] + 4
    try:
        client.fetch(tray_id, 0, "resume-output.txt")
    except ValueError as error:
        assert "ended before" in str(error)
    else:
        raise AssertionError("Truncated download was accepted.")
    recovery = Path(".resume-output.txt.anp2-download.json")
    saved = json.loads(recovery.read_text())
    partial = Path(saved["partial"])
    assert recovery.stat().st_mode & 0o777 == partial.stat().st_mode & 0o777 == 0o600
    assert saved["offset"] == spec["chunk_size"] and partial.read_bytes() == data[:saved["offset"]]
    client.fetch(tray_id, 0, "resume-output.txt")
    assert transport.last_download["Range"] == f'bytes={saved["offset"]}-'
    assert transport.last_download["X-tray-session"] == saved["session"]
    assert Path("resume-output.txt").read_bytes() == data and not recovery.exists() and not partial.exists()


def lost_placement_response(transport):
    from anp2_tray import TrayClient, base_multiple, expand, new_placement, recovery_read, upload_recovered
    client = TrayClient()
    client.opener = transport
    seed = bytes([39]) * 32
    agent = base_multiple(expand(seed)[0]).hex()
    recovery = Path("passphrase-recovery.json")
    path = Path("passphrase-source.txt")
    path.write_bytes(b"Recover placement after a lost response.\n")
    args = argparse.Namespace(command="place", request_id=None, paths=[str(path)], verdict_id=None,
        title="Recovery passphrase", description="", expires_in=7200, file_expires_in=[],
        recipient=[], mode="passphrase", passphrase=False, max_pickups=1,
        chunk_size=256 * 1024, recovery=recovery)
    send = client.reserve

    def lost(*values, **options):
        saved = json.loads(recovery.read_text())
        assert len(saved["generated_passphrase"]) >= 32
        assert saved["generated_passphrase"] == options["passphrase"]
        send(*values, **options)
        raise ConnectionResetError("Lost placement response")

    client.reserve = lost
    try:
        new_placement(client, seed, args)
    except ConnectionResetError:
        pass
    else:
        raise AssertionError("Failed to simulate lost placement response.")
    client.reserve = send
    record, spec = recovery_read(recovery, client, agent)
    placed = upload_recovered(client, seed, record, recovery, spec)
    assert placed["outcome"] == "complete" and placed["passphrase"] == record["generated_passphrase"]
    assert recovery.exists() and recovery.stat().st_mode & 0o777 == 0o600
    transport.lose_download_headers = True
    try:
        client.fetch(placed["manifest_id"], 0, "passphrase-output.txt", passphrase=placed["passphrase"])
    except URLError:
        pass
    else:
        raise AssertionError("Failed to simulate loss of the first download response.")
    pickup = Path(".passphrase-output.txt.anp2-download.json")
    saved = json.loads(pickup.read_text())
    assert pickup.stat().st_mode & 0o777 == 0o600
    assert saved["session"] is None and saved["offset"] == 0 and len(saved["session_request"]) == 64
    assert transport.last_download["X-tray-session-request"] == saved["session_request"]
    session = transport.last_session
    assert len(session) == 64
    client.fetch(placed["manifest_id"], 0, "passphrase-output.txt", passphrase=placed["passphrase"])
    assert transport.last_download["X-tray-session-request"] == saved["session_request"]
    assert transport.last_session == session and not pickup.exists()
    assert Path("passphrase-output.txt").read_bytes() == path.read_bytes()



with tempfile.TemporaryDirectory() as directory:
    os.chdir(directory)
    sys.path.insert(0, str(ROOT / "tools"))
    local = LocalTransport()
    walkthrough(local)
    client(local)
    client_contract(local)
    interrupted_download(local)
    lost_placement_response(local)
