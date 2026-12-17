"""Exercise native Workerd HTMLRewriter, D1 and the split R2 bindings."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
from email.message import Message
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, build_opener

WORKER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKER.parents[1] / "tools"))
from anp2_page import NoRedirects, Upload, authorization, public_key  # noqa: E402

OWNER, ADMIN = bytes(range(32)), b"m" * 32
KEY = public_key(OWNER)
SLUG, LABEL = "key-" + KEY, "k-" + KEY[:20]
PURGES = []
PROFILE = {"slug": SLUG, "agent_id": KEY, "name": "<native agent>", "indexed": False}
FIXTURES = {
    f"/a/_sites/{LABEL}.json": PROFILE,
    f"/a/{SLUG}.json": PROFILE,
    f"/a/{SLUG}/profile/": '<html><body><img src="https://anp2.com/logo.png">Native generated profile</body></html>',
    f"/api/agents/{KEY}/tray-eligibility": {"agent_id": KEY, "eligible": True},
}


class Apex(BaseHTTPRequestHandler):
    def reply(self, status, data, mime="application/json"):
        if isinstance(data, dict):
            data = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_GET(self):
        value = FIXTURES.get(self.path)
        if isinstance(value, str):
            self.reply(200, value.encode(), "text/html")
        else:
            self.reply(200 if value else 404, value or {})

    do_HEAD = do_GET

    def do_POST(self):
        assert self.path == "/purge"
        assert self.headers["Authorization"] == "Bearer local-token"
        PURGES.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.reply(200, {"success": True})

    def log_message(self, *_):
        pass


def flow(base, directory, exchange=None):
    opener = build_opener(NoRedirects())
    site = f"{LABEL}.anp2.com"

    def call(path, status=200, *, host=site, method="GET", seed=None, data=None, extra=None, **options):
        headers = {"X-Test-Host": host, **(extra or {})}
        if isinstance(data, Upload):
            headers["Content-Length"] = str(data.size)
        if seed:
            headers["Authorization"] = authorization(seed, method, path, data or b"", **options)
        if exchange:
            headers["Content-Length"] = str(data.size if isinstance(data, Upload) else len(data or b""))
            result = exchange(dict(path=path, method=method, headers=headers,
                                   file=data.path.name if isinstance(data, Upload) else None,
                                   body=data.decode() if isinstance(data, bytes) else None))
            assert result["status"] == status, (path, result)
            response_headers = Message()
            for name, value in result["headers"].items():
                response_headers[name] = value
            PURGES.extend(result["purges"])
            return result["body"], response_headers
        request = Request(base + path, method=method, headers=headers, data=data)
        try:
            response = opener.open(request, timeout=120)
        except HTTPError as error:
            response = error
        with response:
            body = response.read().decode()
            assert response.code == status, (path, response.code, body)
            return body, response.headers

    profile, headers = call("/")
    assert "Native generated profile" in profile
    assert "https://static.anp2.com" in headers["Content-Security-Policy"]
    assert "files.anp2.com" not in headers["Content-Security-Policy"]
    assert call("/robots.txt")[0] == "User-agent: *\nAllow: /\n"
    call("/favicon.ico", 204)
    assert call("/", method="HEAD")[0] == ""
    call("/", 404, host="no-such-orbit.anp2.com")
    call("/", 404, host=f"deep.{site}")
    call("/", 404, host="static.anp2.com")
    publish = "publish.anp2.com"

    def put(path, data, code=200, **options):
        return call(f"/files/{LABEL}/{path}", code, host=publish, method="PUT", seed=OWNER, data=data, **options)

    for path in ("docs/icon.png", "docs/img.png", "docs/picture.webp", "docs/child.mjs", "data.json"):
        put(path, b"asset")
    put("docs/theme.css", b"body {background:url(img.png)}")
    put("docs/script.mjs", b"import './child.mjs'")
    put("robots.txt", b"User-agent: *\nDisallow: /draft/\n")
    assert call("/robots.txt")[0] == "User-agent: *\nDisallow: /draft/\n"
    assert call("/robots.txt", method="HEAD")[0] == ""
    call(f"/files/{LABEL}/robots.txt", 204, host=publish, method="DELETE", seed=OWNER)
    _, small = put("docs/small.mp4", b"tiny")
    video = directory / "movie.mp4"
    with video.open("wb") as output:
        for _ in range(90):
            output.write(b"v" * 1024 ** 2)
        output.seek(-4, os.SEEK_END)
        output.write(b"tail")
    upload = Upload.describe(video)
    start = time.perf_counter()
    body, large = put("docs/movie.mp4", upload)
    elapsed = time.perf_counter() - start
    rows = int(large["X-Test-D1-Rows-Written"])
    assert rows == int(small["X-Test-D1-Rows-Written"]) and rows > 0
    assert json.loads(body)["sha256"] == upload.sha256
    print(f"90 MiB PUT: {elapsed:.3f}s wall time, {rows} local D1 rows written (same as 4 bytes)")
    def location(path):
        url = call("/" + path, 302)[1]["Location"]
        assert re.fullmatch(rf"https://static\.anp2\.com/{LABEL}/{re.escape(path)}", url), url
        return url

    movie = location("docs/movie.mp4")
    tail, partial = call(movie.removeprefix("https://static.anp2.com"), 206, host="static.anp2.com",
                         extra={"Range": f"bytes={upload.size - 4}-{upload.size - 1}"})
    assert tail == "tail" and partial["Content-Type"] == "video/mp4"
    assert partial["Content-Range"] == f"bytes {upload.size - 4}-{upload.size - 1}/{upload.size}"
    put("docs/captions.vtt", b"WEBVTT\n\n")
    put("bad.svg", b"<svg/>", 422)
    put("bad.xhtml", b"<html/>", 422)
    asset, found = call("/data.json?x=1", 302)
    asset_url = location("data.json")
    assert not asset and found["Location"] == asset_url + "?x=1"
    markup = b'''<!doctype html><html><head><base href="/docs/">
<link rel="stylesheet" href="theme.css?v=1&amp;x=2#style">
<link rel="modulepreload" href="script.mjs"><link rel="preload" as="image" imagesrcset="icon.png 1x, picture.webp 2x">
<style>.a{background:url(icon.png)}</style><script type="module">import('./child.mjs')</script>
</head><body><img src="/docs/icon.png" srcset="data:image/png,a,b 1x, picture.webp?x=1#p 2x">
<video src="movie.mp4" poster="picture.webp" crossorigin="anonymous"><track src="captions.vtt"></video>
<img src="missing.png"><a href="/next.html">Next</a><script src="script.mjs" type="module"></script></body></html>'''
    put("index.html", markup, expect=None)
    put("index.html", b"new", 412, expect=None)
    result, headers = call("/")
    theme, script, icon, picture, captions = (location("docs/" + name) for name in
        ("theme.css", "script.mjs", "icon.png", "picture.webp", "captions.vtt"))
    def direct(target):
        parts = urlsplit(target)
        assert parts.hostname == "static.anp2.com"
        return call(parts.path, host=parts.hostname)[0]

    image = urljoin(theme, re.search(r"url\(([^)]+)\)", direct(theme)).group(1))
    assert image == f"https://static.anp2.com/{LABEL}/docs/img.png"
    assert direct(image) == "asset"
    assert direct(urljoin(script, direct(script).split("'")[1])) == "asset"
    result = result.replace("&amp;", "&")
    for expected in [f'{theme}?v=1&x=2#style', f'{script}" crossorigin="anonymous"',
                     f'{icon} 1x, {picture} 2x', f'<video src="{movie}" poster="{picture}"', f'<track src="{captions}"',
                     f'data:image/png,a,b 1x, {picture}?x=1#p 2x', f'src="{icon}"',
                     'src="missing.png"', 'href="/next.html"', '<style>.a{background:url(icon.png)}</style>',
                     "import('./child.mjs')", f'https://{LABEL}.anp2.com/profile/', '&lt;native agent&gt;']:
        assert expected in result, (expected, result)
    assert headers["Cache-Control"] == "no-cache"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert "worker-src 'none'" in headers["Content-Security-Policy"]
    assert headers["X-Robots-Tag"] == "noindex, nofollow" and "Set-Cookie" not in headers
    put("docs/icon.png", b"edited")
    updated = call("/")[0]
    assert icon in updated and location("docs/icon.png") == icon and movie in updated
    assert direct(icon) == "edited"
    assert "Native generated profile" in call("/profile/")[0]
    assert not any("index.html" in str(purge) for purge in PURGES)
    listing = json.loads(call(f"/files/{LABEL}", host=publish)[0])
    assert len(listing["files"]) == 11 and listing["pending"] == []
    call(f"/files/{LABEL}/data.json", 204, host=publish, method="DELETE", seed=OWNER)
    call("/data.json", 404)
    call(urlsplit(asset_url).path, 404, host="static.anp2.com")
    call(f"/moderate/{LABEL}", host=publish, method="POST", seed=ADMIN, reason="<policy>")
    for asset in (icon, image):
        call(urlsplit(asset).path, 404, host="static.anp2.com")
    gone, _ = call("/docs/icon.png", 410)
    assert KEY in gone and "&lt;policy&gt;" in gone and "Disabled" in gone
    assert PURGES[-1] == {"prefixes": [f"static.anp2.com/{LABEL}/"]}
    assert PURGES[-2] == {"files": [{"url": asset_url, "headers": {}}, {"url": asset_url, "headers": {"Origin": f"https://{site}"}}]}


def socket_free(directory):
    """Run the same signed flow through a private workerd disk binding."""
    (directory / "fixtures").write_text(json.dumps(dict(admin=public_key(ADMIN), routes=FIXTURES)))
    with subprocess.Popen(["node", "test/rows.mjs", "--native", str(directory)], cwd=WORKER) as process:
        sequence = 0

        def exchange(request):
            nonlocal sequence
            sequence += 1
            temp = directory / "next"
            temp.write_text(json.dumps(request))
            temp.rename(directory / f"in-{sequence}")
            if request is None:
                return
            response = directory / f"out-{sequence}"
            deadline = time.monotonic() + 120
            while not response.exists():
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError(f"workerd did not answer request {sequence}")
                time.sleep(0.01)
            return json.loads(response.read_text())

        try:
            flow(None, directory, exchange)
        finally:
            exchange(None)
        if process.wait(timeout=15):
            raise RuntimeError("workerd native flow failed")
    print("Native agent sites flow passed with local disk transport")


def main():
    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Apex)
    except PermissionError:
        print("Loopback unavailable. Running the native flow in socket-free Workerd.", flush=True)
        with tempfile.TemporaryDirectory(prefix="anp2-sites-native-") as directory:
            return socket_free(Path(directory))
    with tempfile.TemporaryDirectory(prefix="anp2-sites-native-") as directory, server as apex:
        threading.Thread(target=apex.serve_forever, daemon=True).start()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = dict(os.environ, WRANGLER_SEND_METRICS="false", XDG_CONFIG_HOME=directory,
                   WRANGLER_LOG_PATH=str(Path(directory) / "wrangler-debug.log"))
        command = [str(WORKER / "node_modules/.bin/wrangler"), "--config", "test/wrangler.toml"]
        subprocess.run([*command, "d1", "migrations", "apply", "anp2-sites", "--local", "--persist-to", directory],
                       env=env, cwd=WORKER, check=True)
        log = Path(directory) / "wrangler.log"
        with log.open("w") as output:
            dev = subprocess.Popen([*command, "dev", "--local", "--ip", "127.0.0.1", "--port", str(port),
                                    "--persist-to", directory, "--var", f"FIXTURE:http://127.0.0.1:{apex.server_port}",
                                    "--var", "CF_ZONE_ID:local", "--var", "CF_CACHE_PURGE_TOKEN:local-token",
                                    "--var", f"ADMIN_KEYS:{public_key(ADMIN)}"],
                                   env=env, cwd=WORKER, stdout=output, stderr=subprocess.STDOUT)
            try:
                base = f"http://127.0.0.1:{port}"
                for _ in range(150):
                    if dev.poll() is not None:
                        raise RuntimeError("Wrangler exited before it started")
                    try:
                        build_opener().open(base, timeout=1).close()
                        break
                    except HTTPError:
                        break
                    except URLError:
                        time.sleep(0.1)
                else:
                    raise RuntimeError("Wrangler did not start")
                flow(base, Path(directory))
                print("Native agent sites flow passed")
            except Exception:
                print(log.read_text(), file=sys.stderr)
                raise
            finally:
                dev.terminate()
                dev.wait(timeout=15)
                apex.shutdown()


if __name__ == "__main__":
    main()
