"""Drive actual Wrangler/Miniflare D1 and R2 bindings over loopback HTTP."""
import json
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

WORKER = Path(__file__).resolve().parents[1]
TOOLS = WORKER.parents[1] / "tools"
sys.path.insert(0, str(TOOLS))

from anp2_tray import (  # noqa: E402
    TrayClient, base_multiple, chunk_root, describe_file, digest, expand, signed_event,
)

CHUNK = 256 * 1024
EVENTS = {}
TIER_ONE = set()
GATE_REACHED = threading.Event()
GATE_RELEASE = threading.Event()
GATE_LOCK = threading.Lock()
BLOCK_FIRST_SECOND_CHUNK = True


class Relay(BaseHTTPRequestHandler):
    def reply(self, code, value):
        body = json.dumps(value).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        global BLOCK_FIRST_SECOND_CHUNK
        if self.path == "/api/test/upload-gate":
            with GATE_LOCK:
                block, BLOCK_FIRST_SECOND_CHUNK = BLOCK_FIRST_SECOND_CHUNK, False
            if block:
                GATE_REACHED.set()
                GATE_RELEASE.wait(30)
            self.reply(409 if block else 200, {})
        elif self.path.startswith("/api/agents/"):
            agent, route = self.path.split("/")[-2:]
            value = {"agent_id": agent, "eligible": True} if route == "tray-eligibility" else {"agent_id": agent, "tier": int(agent in TIER_ONE)}
            self.reply(200, value)
        elif self.path.startswith("/api/events/"):
            event = EVENTS.get(self.path.rsplit("/", 1)[1])
            self.reply(200 if event else 404, event or {})
        else:
            self.reply(404, {})

    def do_POST(self):
        event = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        EVENTS[event["id"]] = event
        self.reply(200, {"id": event["id"], "accepted": True})

    def log_message(self, *_):
        pass


def expect_http(code, action):
    try:
        with action():
            pass
    except HTTPError as response:
        try:
            assert response.code == code, response.read()
        finally:
            response.close()
    else:
        raise AssertionError(f"Expected HTTP {code}")


def wait_ready(client, process, log):
    for _ in range(100):
        if process.poll() is not None:
            break
        try:
            client.json(client.tray, "/api/limits")
            return
        except (URLError, OSError):
            time.sleep(0.1)
    raise RuntimeError(log.read_text(errors="replace"))


def test_service(client, directory):
    seed = bytes(range(32))
    seed_file = directory / "placer.seed"
    seed_file.write_bytes(seed)
    local = directory / "notes.txt"
    payload = b"a" * CHUNK + b"b" * CHUNK + b"final chunk\n"
    local.write_bytes(payload)
    recovery = directory / "resume.json"
    cli = [sys.executable, str(TOOLS / "anp2_tray.py"), "--tray", client.tray, "--relay", client.relay,
           "--allow-loopback-http", "--seed", str(seed_file)]
    place = subprocess.Popen([*cli, "place", "--mode", "public", "--title", "Native resume",
                              "--max-pickups", "2", "--chunk-size", str(CHUNK),
                              "--recovery", str(recovery), str(local)])
    try:
        assert GATE_REACHED.wait(20), "CLI did not reach the second chunk."
        record = json.loads(recovery.read_text())
        tray_id = record["manifest"]["id"]
        assert recovery.stat().st_mode & 0o777 == 0o600
        assert client.status(tray_id, record["token"])["files"][0]["present"] == [0]
        place.kill()
        assert place.wait(timeout=10) != 0
    finally:
        GATE_RELEASE.set()
        if place.poll() is None:
            place.kill()
            place.wait(timeout=10)
    subprocess.run([*cli, "resume", str(recovery)], check=True, timeout=60)
    assert not recovery.exists()
    path = f"/t/{tray_id}/0"
    expect_http(502, lambda: client.open(client.tray, path, headers={"X-Tray-Native-Test": "read-failure"}))
    assert client.json(client.tray, f"/api/trays/{tray_id}")["files"][0]["state"] == "available"
    downloaded = directory / "native-full.txt"
    assert client.fetch(tray_id, 0, downloaded)[0] == "public"
    assert downloaded.read_bytes() == payload
    with client.open(client.tray, path, headers={"Range": f"bytes={CHUNK-3}-{CHUNK+2}"}) as response:
        assert response.status == 206 and response.read() == b"aaabbb"
        assert response.headers["Content-Length"] == "6"
        assert response.headers["Content-Range"] == f"bytes {CHUNK-3}-{CHUNK+2}/{len(payload)}"
        session = response.headers["X-Tray-Session"]
    expect_http(410, lambda: client.open(client.tray, path))
    with client.open(client.tray, path, headers={"X-Tray-Session": session, "Range": f"bytes={2*CHUNK}-"}) as response:
        assert response.read() == b"final chunk\n"
    assert client.mutation(seed, tray_id, "revoke", {})["ok"]
    expect_http(410, lambda: client.open(client.tray, path, headers={"X-Tray-Session": session}))

    recipient = bytes(range(1, 33))
    recipient_key = base_multiple(expand(recipient)[0]).hex()
    nonce = "01" * 32
    commitment = digest(f"{recipient_key}\n{nonce}".encode())
    empty = directory / "empty.txt"
    empty.touch()
    first = describe_file(empty, int(time.time()) + 7200)
    big = directory / "large.txt"
    with big.open("wb") as output:
        for _ in range(64):
            output.write(b"x" * 1024 * 1024)
    second = describe_file(big, int(time.time()) + 7200)
    handover = client.publish(signed_event(seed, "", {
        "title": "Native integrity", "mode": "keys", "recipients_commit": commitment, "files": [first, second],
    }))
    token = "ab" * 32
    plan = client.reserve(seed, handover, token, recipients=[recipient_key], nonce=nonce)
    small = plan["files"][0]["chunks"][0]
    large = plan["files"][1]["chunks"][0]
    auth = {"Authorization": "Bearer " + token}
    expect_http(411, lambda: client.open(client.tray, small["url"], "PUT", b"x",
                                         {**auth, "Content-Length": "1", "X-Chunk-Sha256": small["sha256"]}))
    def wrong_bytes():
        for _ in range(64):
            yield b"y" * 1024 * 1024
    expect_http(422, lambda: client.open(client.tray, large["url"], "PUT", wrong_bytes(), {
        **auth, "Content-Length": str(large["size"]), "X-Chunk-Sha256": large["sha256"],
    }))
    client.upload(plan, [empty, big], token)
    output = directory / "received.txt"
    mode, root = client.fetch(handover, 1, output, seed=recipient, expected_placer=base_multiple(expand(seed)[0]).hex())
    assert output.stat().st_mode & 0o777 == 0o600 and output.stat().st_size == big.stat().st_size and mode == "keys"
    with output.open("rb") as received, big.open("rb") as original:
        while expected := original.read(1024 * 1024):
            assert received.read(len(expected)) == expected
        assert not received.read(1)
    assert client.mutation(recipient, handover, "receipt", {"file_index": 1, "root": root, "ok": True})["ok"]
    empty_output = directory / "received-empty.txt"
    client.fetch(handover, 0, empty_output, seed=recipient)
    assert empty_output.stat().st_size == 0
    assert client.mutation(seed, handover, "revoke", {})["ok"]
    with client.open(client.tray, "/__scheduled?cron=*/15+*+*+*+*") as response:
        assert response.status in (200, 204), response.read()

    interrupted = directory / "interrupted.txt"
    interrupted.write_bytes(b"z" * (4 * CHUNK))
    partial_file = describe_file(interrupted, int(time.time()) + 7200)
    partial_id = client.publish(signed_event(seed, "", {
        "title": "Native disconnect", "mode": "public", "files": [partial_file],
    }))
    partial_plan = client.reserve(seed, partial_id, token)
    part = partial_plan["files"][0]["chunks"][0]
    address = urlsplit(client.tray)
    with socket.create_connection((address.hostname, address.port), timeout=5) as connection:
        connection.sendall((f'PUT {part["url"]} HTTP/1.1\r\nHost: {address.netloc}\r\n'
            f'Authorization: Bearer {token}\r\nContent-Length: {part["size"]}\r\n'
            f'X-Chunk-Sha256: {part["sha256"]}\r\nConnection: close\r\n\r\n').encode())
        connection.sendall(b"z" * CHUNK)
    assert client.status(partial_id, token)["files"][0]["present"] == []
    assert client.mutation(seed, partial_id, "revoke", {})["ok"]


def test_native_admission(client):
    now = int(time.time())
    expires = now + 7200
    mib = 1024 * 1024
    def descriptor(size):
        chunks = ["23" * 32] * ((size + 64 * mib - 1) // (64 * mib))
        return dict(name="quota.txt", type="text/plain", size=size, chunk_size=64 * mib,
                    chunks=chunks, root=chunk_root(chunks), expires_at=expires)

    def prepare(seed, spec, parent=None):
        return seed, client.publish(signed_event(seed, "", spec)), parent

    def attempt(record):
        seed, tray_id, parent = record
        try:
            client.reserve(seed, tray_id, "84" * 32, request_id=parent)
        except HTTPError as error:
            return error.code, json.load(error).get("error"), seed, tray_id
        return 201, None, seed, tray_id

    def concurrent(records):
        with ThreadPoolExecutor(max_workers=len(records)) as jobs:
            return list(jobs.map(attempt, records))

    def release(records):
        for status, _, seed, tray_id in records:
            if status == 201:
                client.mutation(seed, tray_id, "revoke", {})
        for _ in range(4):
            with client.open(client.tray, "/__scheduled?cron=*/15+*+*+*+*") as response:
                response.read()

    seeds = [bytes([x]) * 32 for x in range(4, 7)]
    TIER_ONE.update(base_multiple(expand(seed)[0]).hex() for seed in seeds)
    # Two 2 GiB placements fit under 5 GB with earlier files still live. Three exceed it.
    global_results = concurrent([prepare(seed, dict(title=f"Global {i}", mode="public",
        files=[descriptor(2048*mib)])) for i, seed in enumerate(seeds)])
    assert sorted((code, reason or "") for code, reason, *_ in global_results) == [
        (201, ""), (201, ""), (507, "global_live_limit"),
    ]
    release(global_results)

    # Together these exceed the 4 GiB key cap while staying below the global cap.
    key_results = concurrent([prepare(seeds[0], dict(title=f"Key {i}", mode="public",
        files=[descriptor(2048*mib), descriptor(128*mib)])) for i in range(2)])
    assert sorted((code, reason or "") for code, reason, *_ in key_results) == [(201, ""), (429, "key_live_limit")]
    release(key_results)

    intake = dict(mode="request", senders="open", expires_at=expires, max_files=1,
                  max_bytes_per_file=100, max_total_bytes=100)
    opener = bytes([7]) * 32
    daily_results = concurrent([prepare(opener, {"title": f"Day {i}", **intake}) for i in range(6)])
    assert sorted(code for code, *_ in daily_results) == [201] * 5 + [429]
    assert [reason for code, reason, *_ in daily_results if code == 429] == ["daily_tray_limit"]
    parent = next(tray_id for code, _, _, tray_id in daily_results if code == 201)
    request_results = concurrent([prepare(seed, dict(title=f"Intake {i}", mode="public",
        files=[descriptor(10)]), parent) for i, seed in enumerate(seeds[:2])])
    assert sorted((code, reason or "") for code, reason, *_ in request_results) == [(201, ""), (409, "request_limit")]


def main():
    with tempfile.TemporaryDirectory(prefix="anp2-tray-native-") as temp:
        directory = Path(temp)
        env = {**os.environ, "CI": "1", "WRANGLER_SEND_METRICS": "false",
               "WRANGLER_LOG_PATH": str(directory / "wrangler-debug.log")}
        config = directory / "wrangler.toml"
        source = (WORKER / "wrangler.toml").read_text()
        source = source.replace('main = "src/index.ts"', f'main = "{WORKER / "test/native-entry.ts"}"')
        source = "\n".join(line for line in source.splitlines() if not line.startswith("routes = "))
        source = source.replace("workers_dev = false", "workers_dev = true")
        source = source.replace('database_name = "anp2-tray"', f'database_name = "anp2-tray"\nmigrations_dir = "{WORKER / "migrations"}"')
        config.write_text(source)
        wrangler = ["npx", "--no-install", "wrangler"]
        common = ["--config", str(config), "--local", "--persist-to", str(directory / "state")]
        # Start the real Wrangler migration before reserving a loopback socket,
        # so environments that reject native runtime startup report its error.
        subprocess.run([*wrangler, "d1", "migrations", "apply", "anp2-tray", *common],
                       cwd=WORKER, env=env, check=True, timeout=40)
        with ThreadingHTTPServer(("127.0.0.1", 0), Relay) as relay:
            threading.Thread(target=relay.serve_forever, daemon=True).start()
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            relay_url = f"http://127.0.0.1:{relay.server_port}/api"
            client = TrayClient(f"http://127.0.0.1:{port}", relay_url, allow_loopback_http=True)
            log = directory / "wrangler.log"
            with log.open("w") as output:
                worker = subprocess.Popen([*wrangler, "dev", *common, "--ip", "127.0.0.1",
                   "--port", str(port), "--test-scheduled", "--var", f"RELAY_BASE:{relay_url}",
                   "--var", "PASSPHRASE_PEPPER:local-integration-pepper-not-a-secret"],
                   cwd=WORKER, env=env, stdout=output, stderr=subprocess.STDOUT)
                try:
                    wait_ready(client, worker, log)
                    test_service(client, directory)
                    test_native_admission(client)
                except Exception:
                    print(log.read_text(errors="replace"), file=sys.stderr)
                    raise
                finally:
                    worker.terminate()
                    try:
                        worker.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        worker.kill()
                        worker.wait(timeout=10)
                    relay.shutdown()
    print("Native Tray flow passed.")


if __name__ == "__main__":
    main()
