import ast
import base64
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import random
import re
import struct
from threading import Event
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, ProxyHandler, build_opener
from urllib.response import addinfourl
import zlib

from PIL import Image, PngImagePlugin
import pytest

from tools import agent_pages as pages
from tools import anp2_files as files


KEY = "0123456789abcdef" * 4
OTHER = "b" * 64
BASE = "https://example.test"
SLUG = "key-" + KEY[:12]
NOW = 1_767_225_600
TEXT = '<svg onload="alert(1)">&\''


def image_bytes(fmt="PNG", size=(16, 16), color=(30, 60, 90), **options):
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, format=fmt, **options)
    return output.getvalue()


def test_every_upload_error_defines_a_detail_with_numeric_limits():
    source = ast.parse(Path(files.__file__).read_text())
    for call in ast.walk(source):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                and call.func.id == "UploadError"):
            continue
        status, code, detail = call.args
        # Render constants and f-strings with representative request-local values.
        values = dict(vars(files), field="x", limit=files.MAX_BODY, length=1,
                      next_expiry=NOW, retry_after=1)
        rendered = eval(compile(ast.Expression(detail), files.__file__, "eval"), values)
        assert rendered.strip(), f"Missing detail at line {call.lineno}"
        if status.value in (413, 429, 507) or getattr(code, "value", "") in {"invalid_metadata", "ineligible"}:
            assert re.search(r"[0-9]", rendered), f"Missing numeric limit at line {call.lineno}"


@pytest.mark.parametrize(("fmt", "ext"), [("PNG", "png"), ("JPEG", "jpg"), ("WEBP", "webp")])
def test_formats_resize_and_reencode(fmt, ext):
    original = image_bytes(fmt, (4096, 25))
    assert files.sniff(original) == fmt
    assert files.FORMATS[fmt][1] == ext
    encoded = files.encode_image(original, fmt)
    with Image.open(io.BytesIO(encoded)) as image:
        assert image.format == fmt
        assert image.mode == "RGB"
        assert max(image.size) == 2048


@pytest.mark.parametrize("data", [b"<svg/>", b"GIF89a", b"<html>", b"%PDF-1.7", b""])
def test_unsupported_magic(data):
    with pytest.raises(files.UploadError, match="Use PNG"):
        files.sniff(data)


def test_magic_alone_does_not_make_an_image():
    forged = b"\x89PNG\r\n\x1a\n<html>"
    assert files.sniff(forged) == "PNG"
    with pytest.raises(files.UploadError) as error:
        files.encode_image(forged, "PNG")
    assert error.value.code == "bad_image"


@pytest.mark.filterwarnings("error::PIL.Image.DecompressionBombWarning")
@pytest.mark.parametrize("height", [4_001, 8_001])
def test_pillow_decompression_bomb(height):
    width = 10_000
    original = bytearray(image_bytes())
    original[16:24] = struct.pack(">II", width, height)
    original[29:33] = struct.pack(">I", zlib.crc32(original[12:29]))
    assert files.sniff(original) == "PNG"
    assert Image.MAX_IMAGE_PIXELS == 40_000_000
    with pytest.raises(files.UploadError) as error:
        files.encode_image(original, "PNG")
    assert error.value.code == "too_many_pixels"


def test_metadata_stripped_and_only_first_frame():
    exif = Image.Exif()
    exif[0x010E] = "private EXIF text"
    jpeg = image_bytes("JPEG", exif=exif, icc_profile=b"ICC marker")
    with Image.open(io.BytesIO(jpeg)) as original:
        assert original.getexif() and "icc_profile" in original.info
    with Image.open(io.BytesIO(files.encode_image(jpeg, "JPEG"))) as encoded:
        assert not encoded.getexif()
        assert "icc_profile" not in encoded.info

    output = io.BytesIO()
    png_info = PngImagePlugin.PngInfo()
    png_info.add_text("comment", "private PNG text")
    first = Image.new("RGBA", (12, 10), (1, 2, 3, 100))
    second = Image.new("RGBA", first.size, (20, 30, 40, 200))
    first.save(output, "PNG", pnginfo=png_info, save_all=True, append_images=[second])
    with Image.open(io.BytesIO(files.encode_image(output.getvalue(), "PNG"))) as encoded:
        assert encoded.n_frames == 1
        assert encoded.getpixel((0, 0)) == first.getpixel((0, 0))
        assert not encoded.info


def test_encoded_size_cap_resizes_and_can_reject(monkeypatch):
    assert files.MAX_STORED == 1_000_000
    noise = random.Random(27).randbytes(640 * 640 * 3)
    original = io.BytesIO()
    Image.frombytes("RGB", (640, 640), noise).save(original, "PNG")
    stored = files.encode_image(original.getvalue(), "PNG")
    assert original.tell() > files.MAX_STORED >= len(stored)
    with Image.open(io.BytesIO(stored)) as encoded:
        assert max(encoded.size) < 640
    monkeypatch.setattr(files, "MAX_STORED", 1)
    with pytest.raises(files.UploadError) as error:
        files.encode_image(image_bytes(), "PNG")
    assert error.value.code == "image_too_large"


class InMemorySocket:
    def __init__(self, request):
        self.input = io.BytesIO(request)
        self.output = bytearray()

    def settimeout(self, timeout):
        self.timeout = timeout

    def setblocking(self, blocking):
        self.settimeout(None if blocking else 0)

    def makefile(self, mode, buffering):
        assert mode == "rb"
        return self.input

    def sendall(self, data):
        self.output.extend(data)

    def shutdown(self, how):
        pass

    def close(self):
        pass


class Service:
    def __init__(self, tmp_path, monkeypatch):
        self.clock = NOW
        monkeypatch.setattr(files, "time", SimpleNamespace(
            time=lambda: self.clock, monotonic=lambda: self.clock,
        ))
        self.root = tmp_path / "files"
        self.pages_root = tmp_path / "pages"
        self.exclude_keys = tmp_path / "exclude-keys"
        self.exclude_keys.touch()
        self.stop_file = tmp_path / "STOP"
        self.store = files.ImageStore(self.root)
        config = SimpleNamespace(base=BASE, pages_root=self.pages_root,
                                 exclude_keys=self.exclude_keys, stop_file=self.stop_file)
        self.server = SimpleNamespace(config=config, store=self.store, limiter=files.IPLimiter())
        self.agents = {
            KEY: {"agent_id": KEY, "latest_profile": '{"name":"Example"}',
                  "first_seen": NOW - files.DAY, "event_count": 99},
            OTHER: {"agent_id": OTHER, "latest_profile": '{"name":"Other"}',
                    "first_seen": NOW - files.DAY, "event_count": 99},
        }
        self.api = {}
        self.calls = []
        self.age_verified = True
        for key, agent in self.agents.items():
            self.api[f"/api/agents/{key}"] = agent
            self.api[pages.event_endpoint(key, "1,2", 3)] = [
                {"agent_id": key, "kind": kind, "id": f"{index + 1:064x}", "created_at": NOW}
                for index, kind in enumerate((1, 2, 1))
            ]
        self.api.update({"/api/agents": {"agents": list(self.agents.values())}, "/api/credits": {"credits": {}}})
        for key in self.agents:
            self.api[pages.event_endpoint(key, "1,2", 5)] = []
            self.api[pages.event_endpoint(key, "5", 200)] = []

        def urlopen(url, timeout):
            if url.startswith(pages.SITE_FILES_URL):
                raise HTTPError(url, 404, "Not found", None, None)
            assert url.startswith(BASE + "/") and 0 < timeout <= 20
            endpoint = url[len(BASE):]
            self.calls.append(endpoint)
            if f"&limit=1&published_until={self.clock - files.DAY}&as_of={self.clock}" in endpoint:
                key = endpoint.split("authors=", 1)[1].split("&", 1)[0]
                records = [{"id": "f" * 64, "agent_id": key}] if self.age_verified else []
                return io.BytesIO(json.dumps(records).encode("utf-8"))
            endpoint = endpoint.removesuffix(f"&published_until={self.clock}")
            if endpoint not in self.api:
                raise HTTPError(url, 404, "Not found", None, None)
            return io.BytesIO(json.dumps(self.api[endpoint]).encode("utf-8"))

        monkeypatch.setattr(pages.urllib.request, "urlopen", urlopen)
        monkeypatch.setattr(files.RELAY_OPENER, "open", urlopen)
        (self.pages_root / "example").mkdir(parents=True)  # Stage 1 reserves this manual page.
        self.generate_pages()

    def generate_pages(self):
        assert pages.main(["--base", BASE, "--out", str(self.pages_root),
                           "--files-root", str(self.root), "--now", str(self.clock)]) == 0

    def rename(self, key, name):
        self.agents[key]["latest_profile"] = json.dumps({"name": name})

    def legacy_slug_owner(self, owner):
        """Present a pre-registry ownership change to the independent image service."""
        index = self.pages_root / "index.json"
        entries = [entry for entry in json.loads(index.read_text()) if entry["slug"] != SLUG]
        twin = self.pages_root / f"{SLUG}.json"
        if owner is None:
            twin.unlink()
        else:
            page = json.loads(twin.read_text())
            page["agent_id"] = owner
            entries = [entry for entry in entries if entry["agent_id"] != owner]
            entries.append(pages.index_entry(page))
            twin.write_text(pages.render_json(page))
        index.write_text(pages.render_json(entries))

    def cleanup(self):
        assert files.main(["--base", BASE, "--root", str(self.root),
                           "--pages-root", str(self.pages_root), "--exclude-keys", str(self.exclude_keys),
                           "cleanup"]) == 0

    def declare(self, number=1, data=None, key=KEY, content=None, **changes):
        if data is None:
            data = image_bytes(color=(number % 256, 60, 90))
        event_id = f"{number:064x}"
        self.api[f"/api/events/{event_id}"] = {
            "id": event_id, "agent_id": key, "kind": 5,
            "tags": [["s", files.IMAGE_TAG], ["x", files.digest(data)], ["m", "image/png"]],
            "content": content if content is not None else "",
            **changes,
        }
        return {"event_id": event_id, "data_b64": base64.b64encode(data).decode("ascii")}

    def request(self, payload=None, *, method="POST", path="/upload", body=None,
                ip="192.0.2.1", content_type="application/json", length=None, handler=files.LegacyUploadHandler):
        if body is None:
            body = json.dumps(payload).encode("utf-8")
        if length is None:
            length = len(body)
        headers = (f"{method} {path} HTTP/1.1\r\nHost: files.anp2.com\r\n"
                   f"Content-Type: {content_type}\r\nContent-Length: {length}\r\n"
                   f"X-Anp2-Client-IP: {ip}\r\n\r\n").encode("ascii")
        stream = InMemorySocket(headers + body)
        handler(stream, ("127.0.0.1", 12345), self.server)
        headers, response = bytes(stream.output).split(b"\r\n\r\n", 1)
        assert b"Content-Type: application/json" in headers
        self.response_headers = dict(line.decode("ascii").split(": ", 1) for line in headers.split(b"\r\n")[1:])
        return int(headers.split()[1]), json.loads(response)

    def upload(self, number=1, **options):
        status, result = self.request(self.declare(number, **options))
        assert status == 200, result
        return result

    def manifest(self, slug=SLUG):
        return json.loads((self.root / "a" / slug / "manifest.json").read_text())

    def file(self, sha256, slug=SLUG):
        return self.root / "a" / slug / (sha256 + ".png")


@pytest.fixture
def service(tmp_path, monkeypatch):
    return Service(tmp_path, monkeypatch)


def test_upload_uses_published_slug_and_stored_hash(service, capsys):
    data = image_bytes()
    content = json.dumps({"alt": TEXT, "title": "Signed title"})
    response = service.upload(data=data, content=content)
    sha256 = response["sha256"]
    assert response == {"ok": True, "sha256": sha256, "expires_at": files.utc(NOW + files.LIFETIME),
                        "url": f"https://files.anp2.com/a/{SLUG}/{sha256}.png"}
    assert files.digest(service.file(sha256).read_bytes()) == sha256 != files.digest(data)
    assert service.manifest() == [{
        "sha256": sha256, "ext": "png", "url": response["url"], "original_x": files.digest(data),
        "event_id": f"{1:064x}", "agent_id": KEY, "uploaded_at": files.utc(NOW),
        "expires_at": files.utc(NOW + files.LIFETIME), "alt": TEXT, "title": "Signed title", "status": "live",
    }]
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == [
        {"time": files.utc(NOW), "slug": SLUG, "result": "ok"},
    ]


@pytest.mark.parametrize(("changes", "code"), [
    ({"kind": 1}, "invalid_event"),
    ({"tags": []}, "invalid_event"),
    ({"content": "[]"}, "invalid_metadata"),
    ({"content": json.dumps({"alt": "x" * 301})}, "invalid_metadata"),
    ({"content": json.dumps({"title": "x" * 121})}, "invalid_metadata"),
])
def test_invalid_signed_event(service, changes, code):
    status, payload = service.request(service.declare(**changes))
    assert status == 422 and payload["error"] == code
    assert not service.root.exists()


@pytest.mark.parametrize(("tag_index", "value", "code"), [
    (1, "a" * 64, "hash_mismatch"),
    (2, "image/jpeg", "mime_mismatch"),
])
def test_signed_bytes_and_type_must_match(service, tag_index, value, code):
    payload = service.declare()
    service.api["/api/events/" + payload["event_id"]]["tags"][tag_index][1] = value
    status, result = service.request(payload)
    assert status == 422 and result["error"] == code


def test_missing_event(service):
    status, result = service.request({"event_id": "d" * 64, "data_b64": "iVBORw0KGgo="})
    assert status == 404 and result["error"] == "event_not_found"


def test_age_and_actual_post_count(service):
    service.agents[KEY]["first_seen"] += 1
    status, result = service.request(service.declare())
    assert status == 403 and result["error"] == "ineligible"
    service.agents[KEY]["first_seen"] -= 1
    service.age_verified = False
    status, result = service.request(service.declare())
    assert status == 403 and result["error"] == "ineligible"
    service.age_verified = True
    endpoint = pages.event_endpoint(KEY, "1,2", 3)
    post = service.api[endpoint][0]
    service.api[endpoint] = [post, post.copy(), {**post, "kind": 5, "id": "5" * 64}]
    status, result = service.request(service.declare())
    assert status == 403 and result["error"] == "ineligible"
    assert endpoint + f"&published_until={service.clock}" in service.calls


def test_excluded_key_and_no_page(service):
    service.exclude_keys.write_text(OTHER.upper() + "\n")
    status, result = service.request(service.declare(key=OTHER))
    assert status == 403 and result["error"] == "excluded_key"
    (service.pages_root / f"{SLUG}.json").unlink()
    status, result = service.request(service.declare())
    assert status == 403 and result["error"] == "no_page"


def test_live_limit_across_days_and_renewal(service):
    limit = files.MAX_LIVE
    for number in range(1, limit + 1):
        service.upload(number)
        if number % files.MAX_DAILY == 0:
            service.clock += files.DAY
    service.clock += files.DAY
    status, result = service.request(service.declare(limit + 1))
    assert status == 429 and result["error"] == "live_limit"
    assert f"{limit} live images" in result["detail"]
    assert int(service.response_headers["Retry-After"]) == NOW + files.LIFETIME - service.clock
    image = image_bytes(color=(1, 60, 90))
    renewed = service.upload(limit + 2, data=image)
    assert renewed["expires_at"] == files.utc(service.clock + files.LIFETIME)
    assert len(service.manifest()) == limit
    service.upload(limit + 3, key=OTHER)


def test_daily_limit_counts_renewals_but_allows_retry(service):
    shared = image_bytes()
    first = service.upload(data=shared)
    service.clock += 30
    assert service.request(service.declare(data=shared)) == (200, first)
    limit = files.MAX_DAILY
    for number in range(2, limit + 1):
        service.upload(number, data=shared)
    assert len(service.manifest()) == 1
    status, result = service.request(service.declare(limit + 1, data=shared))
    assert status == 429 and result["error"] == "daily_limit"
    assert f"{limit} uploads per UTC day" in result["detail"]
    assert "00:00 UTC" in result["detail"]
    assert int(service.response_headers["Retry-After"]) == files.DAY - 30
    status, result = service.request(service.declare(data=shared))
    assert status == 409 and result["error"] == "event_used"
    service.clock = NOW + files.DAY
    service.upload(limit + 1, data=shared)


def test_total_storage_cap_across_keys(service, monkeypatch):
    assert files.MAX_TOTAL == 2_000_000_000
    first = service.upload()
    monkeypatch.setattr(files, "MAX_TOTAL", service.file(first["sha256"]).stat().st_size)
    status, result = service.request(service.declare(2, key=OTHER))
    assert status == 507 and result["error"] == "storage_limit"


def test_stop_file_short_circuits_upload(service):
    service.stop_file.touch()
    service.calls.clear()
    status, result = service.request(body=b"")
    assert status == 503 and result["error"] == "uploads_paused"
    assert service.calls == []


def test_ip_rate_and_request_limits(service):
    for _ in range(files.IP_LIMIT):
        status, result = service.request(body=b"{}", length=files.MAX_BODY + 1)
        assert status == 413 and result["error"] == "body_too_large"
    service.clock += 15
    status, result = service.request(body=b"{}")
    assert status == 429 and result["error"] == "ip_limit"
    assert f"{files.IP_LIMIT} requests per rolling hour" in result["detail"]
    assert int(service.response_headers["Retry-After"]) == files.HOUR - 15
    assert service.request(body=b"{}", ip="192.0.2.2")[1]["error"] == "bad_upload"
    assert service.request(body=b"{}", length=3, ip="192.0.2.2")[1]["error"] == "incomplete_body"
    service.clock += files.HOUR
    assert service.request(content_type="text/plain")[1]["error"] == "content_type"


def test_ip_limiter_bounds_distinct_addresses_and_expires_slots(service, monkeypatch):
    monkeypatch.setattr(files, "IP_MAX_TRACKED", 2)
    limiter = service.server.limiter
    assert limiter.allow("192.0.2.1")
    assert limiter.allow("192.0.2.2")
    monkeypatch.setattr(files, "IP_OVERFLOW_LIMIT", 2)
    assert limiter.allow("192.0.2.3")
    assert limiter.allow("192.0.2.4")
    assert not limiter.allow("192.0.2.5")
    assert set(limiter.counts) == {"192.0.2.1", "192.0.2.2", files.OVERFLOW_SOURCE}
    service.clock += files.HOUR
    assert limiter.allow("192.0.2.3")
    assert len(limiter.requests) == 1 and set(limiter.counts) == {"192.0.2.3"}


def test_ip_limiter_groups_ipv6_by_64(service, monkeypatch):
    monkeypatch.setattr(files, "IP_LIMIT", 2)
    limiter = service.server.limiter
    assert limiter.allow("2001:db8:1:2::1")
    assert limiter.allow("2001:db8:1:2::ffff")
    assert not limiter.allow("2001:db8:1:2:abcd::9")
    assert limiter.allow("2001:db8:1:3::1")
    assert limiter.allow("::ffff:192.0.2.9")
    assert "192.0.2.9" in limiter.counts


def test_authorization_uses_one_deadline_across_lookups(service, monkeypatch):
    request = service.declare()
    original = files.RELAY_OPENER.open
    timeouts = []

    def slow_relay(url, timeout):
        timeouts.append(timeout)
        response = original(url, timeout)
        service.clock += 6
        return response

    monkeypatch.setattr(files.RELAY_OPENER, "open", slow_relay)
    status, result = service.request(request)
    assert status == 502 and result["error"] == "relay_error"
    assert timeouts == [files.AUTHORIZATION_TIMEOUT, files.AUTHORIZATION_TIMEOUT - 6]


def test_authorization_times_out_while_relay_headers_are_stalled(service, monkeypatch):
    request = service.declare()
    entered, release, finished = Event(), Event(), Event()

    def stall(*args, **kwargs):
        entered.set()
        try:
            assert release.wait(2)
            return io.BytesIO(b"{}")
        finally:
            finished.set()

    monkeypatch.setattr(files, "AUTHORIZATION_TIMEOUT", 0.1)
    monkeypatch.setattr(files.RELAY_OPENER, "open", stall)
    try:
        status, result = service.request(request)
        assert entered.is_set() and not finished.is_set()
        assert status == 502 and result["error"] == "relay_error"
    finally:
        release.set()
    assert finished.wait(2)


def test_relay_response_read_is_bounded(service, monkeypatch):
    request = service.declare()
    monkeypatch.setattr(files, "MAX_RELAY_RESPONSE", 80)

    class OversizeResponse(io.BytesIO):
        def read1(self, size):
            reads.append(size)
            return super().read1(size)

    reads = []
    monkeypatch.setattr(files.RELAY_OPENER, "open",
                        lambda *args, **kwargs: OversizeResponse(b" " * 500))
    status, result = service.request(request)
    assert status == 502 and result["error"] == "relay_error"
    assert reads == [81]


@pytest.mark.parametrize("status_code", [301, 302, 303, 307, 308])
def test_relay_redirects_are_rejected(service, monkeypatch, status_code):
    request = service.declare()
    requests = []

    class FixtureRelay(HTTPSHandler):
        def https_open(self, request):
            requests.append(request.full_url)
            headers = Message()
            headers["Location"] = "https://redirect.example/relay-record"
            response = addinfourl(io.BytesIO(b""), headers, request.full_url, status_code)
            response.msg = "Redirect"
            return response

    monkeypatch.setattr(files, "RELAY_OPENER",
                        build_opener(ProxyHandler({}), files.NoRelayRedirects(), FixtureRelay()))
    status, result = service.request(request)
    assert status == 502 and result["error"] == "relay_error"
    assert len(requests) == 1 and requests[0].startswith(BASE + "/api/events/")


def test_upload_reads_multiple_chunks(service, monkeypatch):
    monkeypatch.setattr(files, "BODY_CHUNK_SIZE", 32)
    assert service.upload()["ok"]


def test_upload_body_has_one_deadline_across_short_reads(service, monkeypatch):
    timeouts = []

    def makefile(stream, mode, buffering):
        class SlowBody(io.BytesIO):
            def read1(self, size):
                timeouts.append(stream.timeout)
                service.clock += min(12, stream.timeout)
                return super().read1(1)

        return SlowBody(stream.input.getvalue())

    monkeypatch.setattr(InMemorySocket, "makefile", makefile)
    service.calls.clear()
    status, result = service.request(body=b"{} ")
    assert status == 408 and result["error"] == "body_timeout"
    assert timeouts == [20, 18, 6]
    assert service.calls == []


def test_server_rejects_excess_requests_and_reuses_slot(monkeypatch):
    monkeypatch.setattr(files, "MAX_REQUESTS", 1)
    started = Event()
    release = Event()
    completed = Event()

    def handler(request, client_address, server):
        started.set()
        assert release.wait(5)
        request.sendall(b"handled")

    with files.UploadServer(("127.0.0.1", 0), handler, bind_and_activate=False) as server:
        process_thread = server.process_request_thread

        def complete(request, address):
            process_thread(request, address)
            completed.set()

        monkeypatch.setattr(server, "process_request_thread", complete)
        address = ("127.0.0.1", 12345)
        first, second, third = (InMemorySocket(b"") for _ in range(3))
        server.process_request(first, address)
        try:
            assert started.wait(5)
            server.process_request(second, address)
            headers, body = second.output.split(b"\r\n\r\n", 1)
            assert headers.startswith(b"HTTP/1.0 503 ")
            assert json.loads(body)["error"] == "server_busy"
            assert second.timeout == 0
        finally:
            release.set()
        assert completed.wait(5)
        assert first.output == b"handled"
        completed.clear()
        server.process_request(third, address)
        assert completed.wait(5)
        assert third.output == b"handled"


def test_cleanup_expires_file_and_new_event_can_restore_it(service):
    result = service.upload()
    sha256 = result["sha256"]
    service.clock += files.LIFETIME - 1
    assert service.store.cleanup() == 0
    service.clock += 1
    service.cleanup()
    assert not service.file(sha256).exists()
    assert service.manifest()[0]["status"] == "expired"
    assert service.request(service.declare())[1]["error"] == "event_used"
    renewed = service.upload(2, data=image_bytes(color=(1, 60, 90)))
    assert renewed["sha256"] == sha256 and service.file(sha256).exists()


def test_cleanup_revokes_excluded_key_and_preserves_tombstone(service):
    revoked = service.upload()
    retained = service.upload(2, key=OTHER)
    service.exclude_keys.write_text(f"  {KEY.upper()}\n")
    service.clock += 1
    service.cleanup()
    tombstone, = service.manifest()
    assert tombstone["status"] == "removed" and tombstone["ground"] == "key excluded"
    assert tombstone["removed_at"] == files.utc(service.clock)
    assert not service.file(revoked["sha256"]).exists()
    assert service.file(retained["sha256"], "other").is_file()
    service.exclude_keys.write_text("")
    service.clock += 1
    service.cleanup()
    assert service.manifest() == [tombstone]


@pytest.mark.parametrize("reassign", [False, True])
def test_cleanup_revokes_images_at_stale_slug(service, reassign):
    revoked = service.upload()
    expected_owner = OTHER if reassign else None
    service.legacy_slug_owner(expected_owner)
    assert pages.previous_slugs(service.pages_root).get(SLUG) == expected_owner
    service.cleanup()
    tombstone, = service.manifest()
    assert tombstone["agent_id"] == KEY and tombstone["status"] == "removed"
    assert tombstone["ground"] == "page name moved to another key"
    assert not service.file(revoked["sha256"]).exists()


def test_cleanup_revokes_exclusions_but_not_moves_when_relay_is_unreachable(service, monkeypatch):
    expired = service.upload()
    service.clock += 1
    stale = service.upload(2)
    excluded = service.upload(3, key=OTHER)
    service.clock = NOW + files.LIFETIME
    service.legacy_slug_owner(None)
    service.exclude_keys.write_text(OTHER)

    def unreachable(url, timeout):
        raise URLError("relay unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(files.RELAY_OPENER, "open", unreachable)
        service.cleanup()
    assert {entry["status"] for entry in service.manifest()} == {"live", "expired"}
    other = service.manifest("other")[0]
    assert other["status"] == "removed" and other["ground"] == "key excluded"
    assert service.file(stale["sha256"]).is_file()
    assert not service.file(excluded["sha256"], "other").exists()
    assert not service.file(expired["sha256"]).exists()


def test_first_upload_after_reassignment_revokes_previous_owners_images(service):
    original = image_bytes()
    revoked = [service.upload(data=original), service.upload(2)]
    retained = service.upload(3, key=OTHER)
    service.legacy_slug_owner(OTHER)

    replacement = service.upload(4, key=OTHER)
    index = {entry["sha256"]: entry for entry in service.manifest()}
    assert index[replacement["sha256"]]["status"] == "live"
    assert index[replacement["sha256"]]["agent_id"] == OTHER
    for result in revoked:
        sha256 = result["sha256"]
        assert index[sha256]["status"] == "removed"
        assert index[sha256]["ground"] == "page name moved to another key"
        assert not service.file(sha256).exists()
    assert service.file(retained["sha256"], "other").is_file()
    assert service.request(service.declare(5, data=original, key=OTHER))[1]["error"] == "image_removed"


def test_remove_and_rendering_with_escaped_alt_and_tombstone(service):
    service.upload(content=json.dumps({"alt": TEXT, "title": TEXT}))
    removed = service.upload(2)
    expired = service.upload(3)
    service.clock += files.LIFETIME - 1
    older_live = service.upload(7)
    service.clock += 1
    live = service.upload(4, data=image_bytes(color=(1, 60, 90)),
                          content=json.dumps({"alt": TEXT, "title": TEXT}))
    assert files.main(["--root", str(service.root), "remove", "--slug", SLUG,
                       "--sha256", removed["sha256"], "--ground", TEXT]) == 0
    index = {item["sha256"]: item for item in service.manifest()}
    tombstone = index[removed["sha256"]]
    assert tombstone["ground"] == TEXT
    assert tombstone["status"] == "removed" and tombstone["removed_at"] == files.utc(service.clock)
    assert index[expired["sha256"]]["status"] == "expired"
    assert not service.file(removed["sha256"]).exists()
    assert service.request(service.declare(5, data=image_bytes(color=(2, 60, 90))))[1]["error"] == "image_removed"
    other = service.upload(6, key=OTHER)

    service.generate_pages()
    markup = (service.pages_root / SLUG / "index.html").read_text()
    assert "<h2>Images</h2>" in markup and "Removed image" in markup
    assert "<svg" not in markup
    assert markup.count(pages.escape(TEXT)) == 4
    assert f'Uploaded {files.utc(service.clock)[:10]} UTC' in markup
    assert f'Expires {live["expires_at"][:10]} UTC' in markup
    assert f'<small><code>{live["sha256"][:12]}</code>' in markup
    assert pages.fingerprint(KEY) in markup

    class Images(HTMLParser):
        def __init__(self):
            super().__init__()
            self.images = []

        def handle_starttag(self, tag, attrs):
            if tag == "img":
                self.images.append(dict(attrs))

    document = Images()
    document.feed(markup)
    logo = {"src": "/logo.png", "width": "24", "height": "24", "alt": "ANP2"}
    assert document.images == [
        logo,
        {"src": pages.image_url(SLUG, live["sha256"], "png"), "alt": TEXT, "title": TEXT, "loading": "eager", "fetchpriority": "high"},
        {"src": pages.image_url(SLUG, older_live["sha256"], "png"), "alt": "", "loading": "lazy"},
    ]
    page = json.loads((service.pages_root / f"{SLUG}.json").read_text())
    assert {entry["status"] for entry in page["images"]} == {"live", "removed", "expired"}

    index = Images()
    index.feed((service.pages_root / "index.html").read_text())
    assert index.images == [logo] + [
        {"class": "index-thumbnail", "src": pages.image_url(slug, result["sha256"], "png"),
         "alt": "", "width": "64", "height": "64", "loading": "lazy"}
        for slug, result in ((SLUG, live), ("other", other))
    ]
    assert json.loads((service.pages_root / "index.json").read_text()) == [
        {"slug": SLUG, "agent_id": KEY, "name": "Example", "indexed": False, **pages.site_urls(SLUG, "k-" + KEY[:20])},
        {"slug": "other", "agent_id": OTHER, "name": "Other", "indexed": False, **pages.site_urls("other", "other")},
    ]


def test_recovery_resumes_committed_publication(service, monkeypatch):
    payload = service.declare()
    real_write = pages.write_atomic

    def fail(path, content, *, durable=False):
        raise OSError("publication interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(pages, "write_atomic", fail)
        status, result = service.request(payload)
    assert status == 500 and result["error"] == "service_error"
    assert pages.write_atomic is real_write
    assert not (service.root / "a" / SLUG / "manifest.json").exists()
    service.clock += 30
    status, result = service.request(payload)
    assert status == 200 and result["expires_at"] == files.utc(NOW + files.LIFETIME)
    assert service.file(result["sha256"]).exists()
    assert len(service.manifest()) == 1


def test_concurrent_uploads_share_quota(service, monkeypatch):
    monkeypatch.setattr(files, "MAX_LIVE", 1)
    requests = [service.declare(1), service.declare(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = sorted(pool.map(service.request, requests))
    assert [status for status, _ in results] == [200, 429]
    assert results[1][1]["error"] == "live_limit"
    assert len(service.manifest()) == 1


def test_retired_post_does_not_create_files(service):
    status, result = service.request(body=b"ignored", handler=files.UploadHandler)
    assert status == 410 and result["error"] == "image_uploads_moved"
    assert "images/x.png" in result["detail"] and "#agent-pages" in result["detail"]
    assert not service.root.exists()


def test_caddy_public_files_allowlist():
    snippet = Path(__file__).resolve().parents[2] / "deploy/caddy/files.anp2.com.caddy"
    content = snippet.read_text()
    pattern = re.search(r"path_regexp legacy (\S+)", content)[1]
    sha256 = "a" * 64
    for name in (f"{sha256}.png", f"{sha256}.jpg", f"{sha256}.webp", "manifest.json"):
        assert re.fullmatch(pattern, f"/a/my-slug/{name}")
    for name in (f"{sha256}.gif", f"{sha256}.html", f"{sha256}.jpeg", f"{sha256}.svg",
                 f"{sha256}.json", f"{sha256}.png/", "manifest.json.bak", ""):
        assert not re.fullmatch(pattern, f"/a/my-slug/{name}")
    assert not re.fullmatch(pattern, f"/.state/{sha256}.png")
    assert not re.fullmatch(pattern, f"/a/../{sha256}.png")
    assert "file_server" not in content and "reverse_proxy" not in content
    assert "method GET HEAD" in content
    assert "redir https://static.anp2.com/_legacy/{re.legacy.1}/{re.legacy.2} 301" in content
    assert "respond 404" in content
    assert "method POST" in content and "path /upload" in content
    response = json.loads(re.search(r"respond `(.*?)` 410", content)[1])
    assert response["error"] == "image_uploads_moved"
    assert "images/x.png" in response["detail"] and "#agent-pages" in response["detail"]
    assert "-Set-Cookie" in content
