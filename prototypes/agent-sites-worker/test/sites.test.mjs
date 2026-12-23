import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createHash, generateKeyPairSync, randomBytes, sign } from "node:crypto";
import { once } from "node:events";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import test from "node:test";
import ts from "typescript";
import { checkErrorDetails } from "../../tray-worker/test/error-details.mjs";
import { handle } from "../dist/agent-sites-worker/src/index.js";
import { collect } from "../dist/agent-sites-worker/src/gc.js";
import { authenticate, day, emptyHash, fresh, hostLabel, matchesLabel, maxFile, maxFileMiB, rateLimit, validLabel, writablePath } from "../dist/agent-sites-worker/src/protocol.js";
import { cacheKey } from "../dist/agent-sites-worker/src/sources.js";
import { begin, finish } from "../dist/agent-sites-worker/src/store.js";
import { moveSite } from "../scripts/move-site-label.mjs";

const url = "https://publish.anp2.com";
const seconds = () => Math.floor(Date.now() / 1000);
const hash = bytes => createHash("sha256").update(bytes).digest("hex");

function identity() {
  const { publicKey, privateKey } = generateKeyPairSync("ed25519");
  return { key: publicKey.export({ format: "der", type: "spki" }).subarray(-32).toString("hex"), privateKey };
}

function proof(owner, path, method, bytes = "", overrides = {}, at = seconds(), tags = [["s", "anp2.page_write.v0"]]) {
  const content = JSON.stringify({ method, path, audience: url, sha256: hash(bytes), size: Buffer.byteLength(bytes),
    nonce: randomBytes(32).toString("hex"), ...overrides });
  const id = hash(JSON.stringify([owner.key, at, 5, tags, content]));
  return "ANP2 " + Buffer.from(JSON.stringify({ id, agent_id: owner.key, created_at: at, kind: 5, tags, content,
    sig: sign(null, Buffer.from(id, "hex"), owner.privateKey).toString("hex") })).toString("base64url");
}

function database(t, seed = []) {
  const local = relative => fileURLToPath(new URL(relative, import.meta.url));
  const child = spawn("python3", [local("../../tray-worker/test/sqlite.py"),
    local("../migrations/0001_sites.sql"), local("../migrations/0002_site_name_indexes.sql"),
    local("../migrations/0003_pilot_owners.sql"), local("../migrations/0004_capacity.sql"), ...seed,
    local("../migrations/0005_change_sets.sql"), local("../migrations/0006_d1_budget.sql"),
    local("../migrations/0007_owner_attempts.sql"), local("../migrations/0008_site_moves.sql"),
    local("../migrations/0009_early_icons.sql"), local("../migrations/0010_early_covers.sql"),
    local("../migrations/0011_page_changes.sql")],
    { stdio: ["pipe", "pipe", "inherit"] });
  const queue = [];
  const lines = createInterface({ input: child.stdout });
  lines.on("line", line => {
    const [resolve, reject] = queue.shift();
    const data = JSON.parse(line);
    if (data.error) reject(new Error(data.error)); else resolve(data.results);
  });
  t.after(async () => { child.stdin.end(); await once(child, "exit"); });
  const DB = {
    batch(statements) {
      return new Promise((resolve, reject) => {
        queue.push([resolve, reject]);
        child.stdin.write(JSON.stringify(statements.map(({ sql, args }) => [sql, args])) + "\n");
      });
    },
    prepare(sql) {
      return { sql, args: [], bind(...args) { return { ...this, args }; },
        async all() { return (await DB.batch([this]))[0]; },
        async first() { return (await this.all()).results[0] ?? null; },
        async run() { return this.all(); } };
    },
  };
  return DB;
}

// Workerd enforces this length in native code. Exercise the same contract in Node.
globalThis.FixedLengthStream = class extends TransformStream {
  constructor(remaining) {
    super({
      transform(chunk, controller) {
        remaining -= chunk.byteLength;
        if (remaining < 0) throw new Error("overflow");
        controller.enqueue(chunk);
      },
      flush() { if (remaining) throw new Error("underflow"); },
    });
  }
};

class Bucket extends Map {
  async put(key, body, options) {
    assert.ok(body instanceof ReadableStream || body.byteLength === 0);
    const bytes = new Uint8Array(await new Response(body).arrayBuffer());
    if (hash(bytes) !== options.sha256) throw new Error("BadDigest (10037)");
    assert.equal(options.onlyIf, undefined);
    const object = { bytes, size: bytes.byteLength,
      customMetadata: options.customMetadata, httpMetadata: options.httpMetadata };
    this.set(key, object);
    return object;
  }
  async head(key) { return super.get(key) ?? null; }
  async delete(keys) {
    for (const key of Array.isArray(keys) ? keys : [keys]) super.delete(key);
  }
  async list({ prefix, cursor }) {
    const keys = [...this.keys()].sort().filter(key => key.startsWith(prefix) && (!cursor || key > cursor));
    const objects = keys.slice(0, 2).map(key => ({ key }));
    return keys.length > objects.length ? { objects, truncated: true, cursor: objects.at(-1).key } :
      { objects, truncated: false };
  }
}

class DocumentBucket extends Bucket {
  async get(key, { range } = {}) {
    const object = super.get(key);
    return object ? { ...object, body: new Response(range ? object.bytes.slice(range.offset, range.offset + range.length) : object.bytes).body } : null;
  }
}

function fixture(t, slug = "sample-orbit", label = slug, owner = identity()) {
  const admin = identity();
  const env = { DB: database(t), SITES: new DocumentBucket(), STATIC: new DocumentBucket(), ADMIN_KEYS: admin.key,
    CF_ZONE_ID: "local", CF_CACHE_PURGE_TOKEN: "token" };
  const purges = [];
  let active = true;
  let purgeStatus = 200;
  let eligible = true;
  let views;
  let canonical = owner.key;
  const siteRecords = new Map();
  t.mock.method(globalThis, "fetch", async (input, options) => {
    const target = new URL(input);
    if (target.host === "api.cloudflare.com") {
      assert.equal(options.headers.Authorization, "Bearer token");
      assert.equal(options.redirect, "manual");
      purges.push(JSON.parse(options.body));
      return Response.json({ success: true }, { status: purgeStatus });
    }
    assert.equal(target.origin, "https://anp2.com");
    if (target.pathname === `/api/agents/${owner.key}/tray-eligibility`)
      return Response.json({ agent_id: owner.key, eligible });
    if (siteRecords.has(target.pathname)) return Response.json(siteRecords.get(target.pathname));
    if (active && target.pathname === `/a/_sites/${label}.json`)
      return Response.json({ slug, agent_id: owner.key, name: "Sample", views });
    if (active && target.pathname === `/a/${slug}.json`)
      return Response.json({ slug, agent_id: canonical });
    return new Response(null, { status: 404 });
  });
  const path = `/files/${label}/asset.json`;
  const call = (endpoint, options) => handle(new Request(endpoint, options), env, { waitUntil() {} });
  const mutate = (path, method, value, authorization, headers = {}) => call(url + path, {
    method, body: value, headers: { Authorization: authorization, "Content-Length": Buffer.byteLength(value ?? ""), ...headers },
  });
  const put = (value, authorization = proof(owner, path, "PUT", value), headers = {}) =>
    mutate(path, "PUT", value, authorization, headers);
  return { env, owner, admin, path, put, mutate, call, purges,
    siteRecord(label, record) { siteRecords.set(`/a/_sites/${label}.json`, record); },
    replaceCanonical(key) { canonical = key; },
    exclude() { active = false; }, publishProfile() { active = true; },
    unqualify() { eligible = false; }, setPurgeStatus(status) { purgeStatus = status; },
    consent(value) { views = value; } };
}

test("a moved label redirects public requests and points publishing clients to the new label", async t => {
  const f = fixture(t);
  const old = "k-" + f.owner.key.slice(0, 20);
  f.siteRecord(old, { moved_to: "sample-orbit", agent_id: f.owner.key });
  const endpoint = `https://${old}.anp2.com/profile/?x=%2F&x=2`;
  for (const method of ["GET", "HEAD"]) {
    const response = await f.call(endpoint, { method });
    assert.equal(response.status, 301);
    assert.equal(response.headers.get("Location"), "https://anp2.com/a/sample-orbit/");
  }
  const movedHome = await f.call(`https://${old}.anp2.com/?x=%2F&x=2`);
  assert.equal(movedHome.status, 301);
  assert.equal(movedHome.headers.get("Location"), "https://sample-orbit.anp2.com/?x=%2F&x=2");
  const api = await f.call(`${url}/files/${old}/index.html`, { method: "PUT" });
  assert.equal(api.status, 409);
  const error = await api.json();
  assert.equal(error.error, "site_moved");
  assert.match(error.detail, /sample-orbit/);

  const insert = (label, owner, slug) => f.env.DB.prepare("INSERT INTO sites(label,owner,slug) VALUES(?,?,?)")
    .bind(label, owner, slug).run();
  await insert("sample-orbit", identity().key, "sample-orbit");
  assert.equal((await f.call(endpoint)).status, 404);
  // A D1 owner can confirm the target even when the target lookup is missing.
  await insert("other-orbit", f.owner.key, "other-orbit");
  f.siteRecord(old, { moved_to: "other-orbit", agent_id: f.owner.key });
  assert.equal((await f.call(endpoint)).headers.get("Location"), "https://anp2.com/a/other-orbit/");
  f.siteRecord(old, { moved_to: "evil.example", agent_id: f.owner.key });
  assert.equal((await f.call(endpoint)).status, 404);
});

test("the private page changes feed resumes from a committed upload or delete", async t => {
  const f = fixture(t);
  const feed = `${url}/api/page-changes?after=`;
  const options = { headers: { Authorization: "Bearer test-token" } };
  assert.equal((await f.call(feed + "0", options)).status, 404);
  f.env.PAGE_CHANGES_TOKEN = "test-token";
  await f.env.DB.prepare("INSERT INTO settings VALUES ('PAGE_CHANGES','1')").run();
  assert.equal((await f.call(feed + "0")).status, 404);
  assert.equal((await f.call(feed + "-1", options)).status, 400);
  assert.deepEqual(await (await f.call(feed + "0", options)).json(), { changes: [] });

  assert.equal((await f.put("first")).status, 200);
  const response = await f.call(feed + "0", options);
  assert.equal(response.headers.get("Cache-Control"), "private, no-store");
  const row = { id: 1, agent_id: f.owner.key };
  assert.deepEqual(await response.json(), { changes: [row] });
  assert.equal((await f.put("invalid", proof(f.owner, f.path, "PUT", "another"))).status, 422);
  assert.deepEqual(await (await f.call(feed + "1", options)).json(), { changes: [] });
  assert.equal((await f.mutate(f.path, "DELETE", "", proof(f.owner, f.path, "DELETE"))).status, 204);
  assert.deepEqual(await (await f.call(feed + "1", options)).json(), { changes: [{ ...row, id: 2 }] });
});

test("the move script verifies both buckets, renames D1 once, and resumes cleanup", async t => {
  const f = fixture(t);
  const { DB } = f.env;
  const owner = f.owner.key;
  const from = "k-" + owner.slice(0, 20);
  const to = "sample-orbit";
  const slug = "key-" + owner.slice(0, 12);
  const query = async (sql, ...args) => (await DB.prepare(sql).bind(...args).all()).results;
  const items = [{ path: "asset.json", size: 4, sha256: hash("test"), token: "asset-token", bytes: 0, slot: 0 }];
  const active = {
    job: { label: from, expires: 1, cache: 0, items },
    cache: { label: from, expires: 1, cache: 1, items },
    independent: { label: "independent", expires: 1, cache: 1, items },
  };
  await query("INSERT INTO sites(label,owner,slug,revision) VALUES(?,?,?,7)", from, owner, slug);
  await query("INSERT INTO files VALUES(?,?,?,?,?)", from, "asset.json", hash("test"), 4, "asset-token");
  await query("INSERT INTO attempts(day,owner,count,seen,active) VALUES(1,?,3,?,?)",
    owner, '{"original":123}', JSON.stringify(active));
  await query("INSERT INTO nonces VALUES(?,?,unixepoch())", owner, "legacy-proof");
  await query("INSERT INTO daily VALUES(1,42,7)");
  await query("UPDATE inventory SET bytes=4");
  await query("INSERT INTO settings VALUES('STOP','1')");
  await assert.rejects(query("UPDATE sites SET label=? WHERE owner=?", to, owner), /registry_permanent/);

  const buckets = {
    "anp2-sites": new Map([[`${from}/dir/index.html`, "<p>hello</p>"]]),
    "anp2-sites-static": new Map([[`${from}/asset.json`, "test"]]),
  };
  let corrupt = true, interrupt = true;
  const r2 = {
    list: (bucket, prefix) => [...buckets[bucket]].filter(([key]) => key.startsWith(prefix))
      .map(([key, bytes]) => ({ key, size: Buffer.byteLength(bytes), etag: hash(bytes) })),
    digest(bucket, key) {
      const bytes = buckets[bucket].get(key);
      return { size: Buffer.byteLength(bytes), sha256: hash(bytes), metadata: { token: "asset-token" } };
    },
    copy(bucket, key, target) {
      const bytes = buckets[bucket].get(key);
      buckets[bucket].set(target, corrupt ? bytes.replace("hello", "other") : bytes);
    },
    async remove(bucket, key) {
      assert.equal((await query("SELECT label FROM sites WHERE owner=?", owner))[0].label, to);
      if (bucket === "anp2-sites-static" && interrupt) throw new Error("interrupted cleanup");
      buckets[bucket].delete(key);
    },
  };
  const lookup = label => label === from ? { agent_id: owner, moved_to: to } : { agent_id: owner, slug: to };
  const move = apply => moveSite({ owner, from, to, apply }, { d1: query, r2, lookup, log() {} });
  await move(false);
  assert.ok(Object.values(buckets).every(bucket => bucket.size === 1));
  await query("UPDATE attempts SET active=json_set(active,'$.job.expires',unixepoch()+600) WHERE owner=?", owner);
  await assert.rejects(move(true), /outstanding uploads/);
  assert.ok(Object.values(buckets).every(bucket => bucket.size === 1));
  await query("UPDATE attempts SET active=? WHERE owner=?", JSON.stringify(active), owner);
  await assert.rejects(move(true), /SHA-256/);
  assert.equal((await query("SELECT label FROM sites WHERE owner=?", owner))[0].label, from);
  assert.ok(buckets["anp2-sites"].has(`${from}/dir/index.html`));
  buckets["anp2-sites"].delete(`${to}/dir/index.html`);
  corrupt = false;
  await assert.rejects(move(true), /interrupted cleanup/);
  assert.deepEqual(await query("SELECT label,slug,revision FROM sites WHERE owner=?", owner), [{ label: to, slug: to, revision: 7 }]);
  assert.deepEqual(await query("SELECT label,path,token FROM files"), [{ label: to, path: "asset.json", token: "asset-token" }]);
  assert.deepEqual(await query("SELECT label FROM pending ORDER BY label"), [{ label: "independent" }, { label: to }, { label: to }]);
  assert.deepEqual(await query("SELECT label FROM completion"), [{ label: to }]);
  const [attempt] = await query("SELECT count,seen,active FROM attempts WHERE owner=?", owner);
  assert.deepEqual(attempt, { count: 3, seen: '{"original":123}', active: JSON.stringify({
    ...active, job: { ...active.job, label: to }, cache: { ...active.cache, label: to },
  }) });
  assert.deepEqual(await query("SELECT writes,puts FROM daily WHERE day=1"), [{ writes: 42, puts: 7 }]);
  assert.deepEqual(await query("SELECT bytes FROM inventory"), [{ bytes: 4 }]);
  assert.deepEqual(await query("SELECT nonce FROM nonces WHERE owner=?", owner), [{ nonce: "legacy-proof" }]);
  await assert.rejects(query("INSERT INTO sites(label,owner,slug) VALUES(?,?,?)", from, identity().key, "untaken"), /registry_permanent/);
  await assert.rejects(query("INSERT INTO sites(label,owner,slug) VALUES(?,?,?)", "untaken", identity().key, slug), /registry_permanent/);
  interrupt = false;
  await move(true);
  await query("DELETE FROM settings WHERE name='STOP'");
  await move(true);
  assert.deepEqual([...buckets["anp2-sites"]], [[`${to}/dir/index.html`, "<p>hello</p>"]]);
  assert.deepEqual([...buckets["anp2-sites-static"]], [[`${to}/asset.json`, "test"]]);
  const listing = await f.call(`${url}/files/${to}`);
  assert.equal(listing.status, 200);
  assert.equal((await listing.json()).files[0].path, "asset.json");
});

test("every Sites error call supplies a detail and limit errors give numeric bounds", () => {
  checkErrorDetails(ts, new URL("../src/", import.meta.url));
});

test("publishing rate limits match the platform and include Retry-After", async t => {
  const config = readFileSync(new URL("../wrangler.toml", import.meta.url), "utf8");
  for (const binding of ["PERIMETER", "ACCOUNTS"]) {
    const configured = config.split(`name = "${binding}"`)[1].match(/simple = \{ limit = (\d+), period = (\d+)/);
    assert.deepEqual(configured.slice(1).map(Number), [rateLimit.requests, rateLimit.seconds]);
  }
  const f = fixture(t);
  f.env.ACCOUNTS = { async limit() { return { success: false }; } };
  const response = await f.put("content");
  assert.equal(response.status, 429);
  assert.equal(Number(response.headers.get("Retry-After")), rateLimit.seconds);
  const { error, detail, message } = await response.json();
  assert.equal(error, "rate_limited");
  assert.equal(detail, message);
  assert.match(detail, new RegExp(`${rateLimit.requests} requests per key per ${rateLimit.seconds} seconds`));
});

test("canonical signature, audience, method, path, metadata, nonce and freshness", async t => {
  const owner = identity(), path = "/files/sample-orbit/index.html", time = seconds();
  // Keep the +31s rejection outside the inclusive +30s window during async verification.
  t.mock.method(Date, "now", () => time * 1000);
  const request = signed => new Request(url + path, { method: "DELETE", headers: { Authorization: signed } });
  assert.equal((await authenticate(request(proof(owner, path, "DELETE")))).sha256, emptyHash);
  for (const signed of [proof(owner, path, "PUT"), proof(owner, path + "/", "DELETE"),
    proof(owner, path, "DELETE", "x"), proof(owner, path, "DELETE", "", { sha256: hash("x") }),
    proof(owner, path, "DELETE", "", { size: 1 }), proof(owner, path, "DELETE", "", { nonce: "short" }),
    proof(owner, path, "DELETE", "", { audience: "http://publish.anp2.com" }),
    proof(owner, path, "DELETE", "", {}, time, [["s", "anp2.page_write.v0"], ["s", "other"]]),
    proof(owner, path, "DELETE", "", {}, time + 31), proof(owner, path, "DELETE", "", {}, time - 121)])
    await assert.rejects(authenticate(request(signed)), { status: 401 });
  const valid = proof(owner, path, "DELETE");
  const envelope = JSON.parse(Buffer.from(valid.slice(5), "base64url"));
  envelope.sig = "0".repeat(128);
  await assert.rejects(authenticate(request("ANP2 " + Buffer.from(JSON.stringify(envelope)).toString("base64url"))), { status: 401 });
  envelope.id = "0".repeat(64);
  envelope.sig = sign(null, Buffer.from(envelope.id, "hex"), owner.privateKey).toString("hex");
  await assert.rejects(authenticate(request("ANP2 " + Buffer.from(JSON.stringify(envelope)).toString("base64url"))), { status: 401 });
  envelope.kind = 1;
  envelope.id = hash(JSON.stringify([envelope.agent_id, envelope.created_at, envelope.kind, envelope.tags, envelope.content]));
  envelope.sig = sign(null, Buffer.from(envelope.id, "hex"), owner.privateKey).toString("hex");
  await assert.rejects(authenticate(request("ANP2 " + Buffer.from(JSON.stringify(envelope)).toString("base64url"))), { status: 401 });
  assert.ok(fresh(time - 120, time) && fresh(time + 30, time));
});

test("site names, key namespace and writable type and path rules", () => {
  const key = "1234567890abcdef".repeat(4);
  assert.ok(matchesLabel("k-" + key.slice(0, 20), "key-" + key, key));
  assert.ok(matchesLabel("k-" + key.slice(0, 21), "zulq-other", key));
  assert.ok(!matchesLabel("zulq-other", "zulq-other", key));
  assert.ok(!matchesLabel("k-" + key.slice(0, 20), "alice", "f".repeat(64)));
  for (const slug of ["zorbex", "velnook", "torvessa", "dravune", "plimvark", "brimlith", "z0rb3x", "z-0-r-b-3-x42",
    "fixtpre-guild", "zulq-helper", "outpost-quillmark", "nest-vextalon", "zulq-abc", "nulq--mavren", "_name", "some-name-"]) {
    assert.ok(!validLabel(slug), slug);
    assert.ok(!matchesLabel(slug, slug, key), slug);
    assert.ok(matchesLabel("k-" + key.slice(0, 20), slug, key));
  }
  assert.equal(hostLabel("SAMPLE-ORBIT.ANP2.COM"), "sample-orbit");
  for (const host of ["a.b.anp2.com", "sample-orbit.net"])
    assert.equal(hostLabel(host), null);
  for (const path of ["a/../x.html", "../x.html", "x%2ey.html", "a//b.css", "x.svg", "x.xhtml", "x..", ".env", "profile/x.html"])
    assert.equal(writablePath(path), false);
  assert.ok(writablePath("project/about.HTM") && writablePath("assets/icon.webp"));
});

test("write checks, atomic replay protection, eligibility and exact browser origin", async t => {
  const f = fixture(t);
  const signed = proof(f.owner, f.path, "PUT", "a");
  const rejected = proof(f.owner, f.path, "PUT", "a");
  const mismatch = await f.put("b", rejected);
  assert.equal(mismatch.status, 422);
  assert.equal((await mismatch.json()).error, "hash_mismatch");
  assert.equal((await f.env.DB.prepare("SELECT bytes FROM inventory").first()).bytes, 0);
  assert.equal(await f.env.DB.prepare("SELECT 1 FROM pending").first(), null);
  assert.equal(f.env.STATIC.size, 0);
  assert.equal((await f.put("a", rejected)).status, 409);
  assert.equal((await f.put("a", signed, { Origin: "https://other.anp2.com" })).status, 403);
  assert.equal((await f.call(url + f.path + "?", { method: "PUT" })).status, 400);
  assert.equal((await f.put("a", signed)).status, 200);
  const replay = await f.put("a", signed);
  assert.equal(replay.status, 409);
  assert.equal((await replay.json()).error, "authorization_replayed");
  assert.equal((await f.put("a", proof(identity(), f.path, "PUT", "a"))).status, 403);
  assert.deepEqual([...f.env.STATIC.values()][0].httpMetadata,
    { contentType: "application/json", cacheControl: "public, max-age=60" });
  assert.equal(f.env.SITES.size, 0);
  const redirect = await f.call("https://sample-orbit.anp2.com/asset.json?v=1");
  assert.equal(redirect.status, 302);
  assert.equal(redirect.headers.get("Location"), "https://static.anp2.com/" + [...f.env.STATIC.keys()][0] + "?v=1");
  const deletion = proof(f.owner, f.path, "DELETE");
  assert.equal((await f.mutate(f.path, "DELETE", "x", deletion, { "Content-Length": "0" })).status, 400);
  assert.equal((await f.mutate(f.path, "DELETE", null, deletion)).status, 204);
  assert.equal((await f.mutate(f.path, "DELETE", null, deletion)).status, 409);
  assert.equal((await f.call("https://sample-orbit.anp2.com/asset.json")).status, 404);
  f.unqualify();
  assert.equal((await f.put("b")).status, 403);
  f.exclude();
  assert.equal((await f.call(url + "/files/sample-orbit")).status, 404);
  assert.equal((await f.env.DB.prepare("SELECT owner FROM sites WHERE label='sample-orbit'").first()).owner, f.owner.key);
});

test("key fallback is authorized by the canonical profile and bound permanently", async t => {
  const owner = identity();
  const slug = "key-" + owner.key.slice(0, 12), label = "k-" + owner.key.slice(0, 20);
  const f = fixture(t, slug, label, owner);
  f.replaceCanonical(identity().key);
  assert.equal((await f.put("a")).status, 403);
  f.replaceCanonical(owner.key);
  assert.equal((await f.put("a")).status, 200);
  const persisted = await f.env.DB.prepare("SELECT owner,slug,label FROM sites").first();
  assert.deepEqual(persisted, { owner: owner.key, slug, label });
  const nonce = randomBytes(32).toString("hex");
  await assert.rejects(begin(f.env.DB, label, "different-slug", "z.txt", {
    event: { agent_id: owner.key, created_at: seconds() }, nonce, size: 1, sha256: hash("z"),
  }, true), { code: "owner_mismatch" });
  assert.equal(await f.env.DB.prepare("SELECT nonce FROM nonces WHERE nonce=?").bind(nonce).first(), null);
  await assert.rejects(f.env.DB.prepare("DELETE FROM sites WHERE label=?").bind(label).run(), /registry_permanent/);
});

test("blocked hosts require an existing binding", async t => {
  const f = fixture(t, "velnook");
  const home = "https://velnook.anp2.com/";
  assert.equal((await f.call(home)).status, 404);
  assert.equal((await f.put("a")).status, 404);
  await f.env.DB.prepare("INSERT INTO sites(label,owner,slug) VALUES (?,?,?)")
    .bind("velnook", f.owner.key, "velnook").run();
  assert.equal((await f.call(url + "/files/velnook")).status, 200);
  assert.equal((await f.put("a")).status, 200);
  assert.equal((await f.call(home + "asset.json")).status, 302);
  assert.equal((await f.put("a", proof(identity(), f.path, "PUT", "a"))).status, 403);
});

test("a differently spelled name cannot claim another key's binding", async t => {
  const f = fixture(t, "mi-lo-42");
  await f.env.DB.prepare("INSERT INTO sites(label,owner,slug) VALUES (?,?,?)")
    .bind("milo", identity().key, "milo").run();
  assert.equal((await f.call("https://mi-lo-42.anp2.com/")).status, 404);
  assert.equal((await f.put("a")).status, 403);
  const nonce = randomBytes(32).toString("hex");
  await assert.rejects(begin(f.env.DB, "mi-lo-42", "mi-lo-42", "z.txt", {
    event: { agent_id: f.owner.key, created_at: seconds() }, nonce, size: 1, sha256: hash("z"),
  }, true), { code: "owner_mismatch" });
  assert.equal(await f.env.DB.prepare("SELECT nonce FROM nonces WHERE nonce=?").bind(nonce).first(), null);
});

test("failed CDN purge retries the stable URL while the replacement is already live", async t => {
  const f = fixture(t);
  const logged = t.mock.method(console, "error", () => {});
  assert.equal((await f.put("old")).status, 200);
  const assetUrl = await liveAsset(f);
  f.setPurgeStatus(302);
  assert.equal((await f.put("a")).status, 202);
  assert.equal(await liveAsset(f), assetUrl);
  const payload = { files: [{ url: assetUrl, headers: {} },
    { url: assetUrl, headers: { Origin: "https://sample-orbit.anp2.com" } }] };
  assert.deepEqual(f.purges, [payload, payload, payload]);
  assert.equal(logged.mock.callCount(), 1);
  assert.match(logged.mock.calls[0].arguments.join(" "), /HTTP 302/);
  assert.ok(await f.env.DB.prepare("SELECT 1 FROM pending").first());
  f.setPurgeStatus(200);
  await collect(f.env);
  assert.equal(f.purges.length, 4);
  assert.deepEqual(f.purges[3], payload);
  assert.equal(await f.env.DB.prepare("SELECT 1 FROM pending").first(), null);
  assert.equal((await f.put("b", proof(f.owner, f.path, "PUT", "b", { expect_sha256: hash("a") }))).status, 200);
  assert.equal((await f.put("c", proof(f.owner, f.path, "PUT", "c", { expect_sha256: hash("a") }))).status, 412);
  assert.equal((await f.call(url + "/moderate/sample-orbit", { method: "POST", headers: {
    Authorization: proof(f.admin, "/moderate/sample-orbit", "POST", "", { reason: "<test>" }),
  } })).status, 200);
  assert.deepEqual(f.purges.at(-1), { prefixes: ["static.anp2.com/sample-orbit/"] });
  assert.equal(f.env.STATIC.size, 0);
  const tombstone = await f.call("https://sample-orbit.anp2.com/");
  assert.equal(tombstone.status, 410);
  const markup = await tombstone.text();
  assert.match(markup, /&lt;test&gt;/);
  assert.ok(markup.includes(f.owner.key));
  assert.match(markup, /Disabled <time datetime="[0-9TZ.:-]+"/);
  assert.equal((await f.call("https://sample-orbit.anp2.com/asset.json")).status, 410);
});

test("pilot admission applies to full keys and removing the setting reopens writes", async t => {
  const f = fixture(t);
  const settings = f.env.DB.prepare("INSERT OR REPLACE INTO settings VALUES ('PILOT_OWNERS',?)");
  await settings.bind(identity().key + "," + f.owner.key.slice(0, 63)).run();
  const rejected = await f.put("first");
  assert.equal(rejected.status, 403);
  assert.equal((await rejected.json()).error, "pilot_owner_required");
  assert.equal(await f.env.DB.prepare("SELECT 1 FROM sites").first(), null);
  assert.equal(await f.env.DB.prepare("SELECT 1 FROM nonces").first(), null);

  await settings.bind(identity().key + "," + f.owner.key).run();
  assert.equal((await f.put("first")).status, 200);
  await settings.bind("").run();
  assert.equal((await f.mutate(f.path, "DELETE", undefined, proof(f.owner, f.path, "DELETE"))).status, 403);
  await f.env.DB.prepare("DELETE FROM settings WHERE name='PILOT_OWNERS'").run();
  assert.equal((await f.mutate(f.path, "DELETE", undefined, proof(f.owner, f.path, "DELETE"))).status, 204);
});

test("profile misses are uncached and old negative entries do not hide newly published profiles", async t => {
  const f = fixture(t);
  const cached = new Map();
  globalThis.caches = { async open() { return {
    async match(key) { return cached.get(key.url)?.clone(); },
    async put(key, value) { cached.set(key.url, value); },
  }; } };
  t.after(() => { delete globalThis.caches; });
  const home = "https://sample-orbit.anp2.com/";
  const key = cacheKey("profile/sample-orbit").url;
  const visit = () => f.call(home, { method: "HEAD" });
  f.exclude();
  assert.equal((await visit()).status, 404);
  assert.equal(cached.has(key), false);
  cached.set(key, Response.json({ value: null, expires_at: seconds() + 300 }));
  f.publishProfile();
  await f.env.DB.prepare("INSERT INTO sites(label,owner,slug) VALUES (?,?,?)")
    .bind("sample-orbit", f.owner.key, "sample-orbit").run();
  const response = await visit();
  assert.equal(response.status, 302);
  assert.equal(response.headers.get("Location"), "https://anp2.com/a/sample-orbit/");
  assert.equal((await cached.get(key).json()).value.agent_id, f.owner.key);
});

test("full sync fits the budget; reservations fence concurrent writes and enforce limits and STOP", async t => {
  const f = fixture(t);
  const create = (path, size = 1, expected) => begin(f.env.DB, "sample-orbit", "sample-orbit", path, {
    event: { agent_id: f.owner.key, created_at: seconds() }, nonce: randomBytes(32).toString("hex"),
    size, sha256: hash("x"), expect: expected,
  }, true);
  const one = await create("0.css");
  await assert.rejects(create("0.css"), { code: "file_busy" });
  await finish(f.env.DB, one, true);
  for (let n = 1; n < 256; n++) await finish(f.env.DB, await create(`${n}.css`), true);
  assert.equal((await f.env.DB.prepare("SELECT writes FROM daily").first()).writes, 6 * 256 + 5);
  await assert.rejects(create("limit.css"), { code: "site_quota" });
  await assert.rejects(create("0.css", 1, null), { code: "version_conflict" });
  await f.env.DB.prepare("UPDATE inventory SET bytes=5000000000 WHERE id=1").run();
  await assert.rejects(create("0.css", 2), { code: "storage_full" });
  await f.env.DB.prepare("INSERT INTO settings VALUES ('STOP','1')").run();
  await assert.rejects(create("0.css"), { code: "publishing_stopped" });
});

test("uncertain R2 writes and deletes reconcile by token and keep the nonce through expiry", async t => {
  const f = fixture(t);
  const put = f.env.STATIC.put.bind(f.env.STATIC);
  t.mock.method(f.env.STATIC, "put", async (...args) => {
    await put(...args);
    throw new Error("lost reply from R2");
  });
  const remove = f.env.STATIC.delete.bind(f.env.STATIC);
  t.mock.method(f.env.STATIC, "delete", async key => {
    await remove(key);
    throw new Error("lost delete reply from R2");
  });
  const at = seconds();
  const unique = "1".repeat(64);
  assert.equal((await f.put("v1", proof(f.owner, f.path, "PUT", "v1", { nonce: unique }, at))).status, 502);
  assert.equal((await f.put("v2")).status, 409);
  const nonce = () => f.env.DB.prepare("SELECT value AS expires FROM attempts,json_each(seen) WHERE key=?").bind(unique).first();
  assert.equal((await nonce()).expires, at + 120);
  await collect(f.env, at + 120);
  assert.ok(await nonce());
  await collect(f.env, at + 601);
  // Expired entries share one physical row until that owner/day can be removed.
  assert.ok((await nonce()).expires < at + 601);
  await f.env.DB.prepare("UPDATE attempts SET day=day-2").run();
  await collect(f.env, at + 601);
  assert.equal(await nonce(), null);
  const listing = () => f.call(url + "/files/sample-orbit").then(response => response.json());
  assert.equal((await listing()).files[0].sha256, hash("v1"));
  assert.deepEqual((await listing()).pending, []);
  assert.equal((await f.call(url + f.path, { method: "DELETE", headers: {
    Authorization: proof(f.owner, f.path, "DELETE"),
  } })).status, 502);
  assert.equal((await listing()).files[0].sha256, hash("v1"));
  assert.deepEqual((await listing()).pending, ["asset.json"]);
  assert.equal(f.env.STATIC.size, 0);
  await collect(f.env, at + 1200);
  assert.deepEqual((await listing()).files, []);
  assert.deepEqual((await listing()).pending, []);
});

test("counts opted-in subdomain documents with the current epoch and no visitor identifiers", async t => {
  const f = fixture(t);
  const events = [];
  const PassThrough = class {
    on() { return this; }
    onDocument() { return this; }
    transform(response) { return response; }
  };
  globalThis.HTMLRewriter = PassThrough;
  t.after(() => { delete globalThis.HTMLRewriter; });
  f.env.VIEWS = { writeDataPoint: event => events.push(event) };
  const visit = (options = {}) => f.call("https://sample-orbit.anp2.com/", { headers: {
    "User-Agent": "Browser", "CF-Connecting-IP": "192.0.2.1", ...options,
  } });
  assert.equal((await visit()).status, 302);
  f.consent({ since: seconds() - 10, until: seconds() + 10, epoch: "f".repeat(32) });
  assert.equal((await visit()).status, 302);
  assert.deepEqual(events, []);
  const path = "/files/sample-orbit/index.html";
  const body = "<body>Uploaded home</body>";
  assert.equal((await f.mutate(path, "PUT", body, proof(f.owner, path, "PUT", body))).status, 200);
  assert.equal((await visit()).status, 200);
  assert.deepEqual(events, [{ indexes: ["sample-orbit"], blobs: ["uploaded", f.owner.key, "f".repeat(32)] }]);
  assert.equal((await visit({ "User-Agent": "anp2-monitor" })).status, 200);
  f.consent({ since: seconds() - 20, until: seconds() - 10, epoch: "f".repeat(32) });
  assert.equal((await visit()).status, 200);
  assert.equal(events.length, 1);
});

test("page routes redirect profiles and serve uploaded HTML with the required headers", async t => {
  const f = fixture(t);
  const cached = new Map();
  globalThis.caches = { async open() { return {
    async match(key) { return cached.get(key.url)?.clone(); },
    async put(key, value) { cached.set(key.url, value); },
  }; } };
  t.after(() => { delete globalThis.caches; });
  let inventoryReads = 0;
  const batch = f.env.DB.batch.bind(f.env.DB);
  t.mock.method(f.env.DB, "batch", statements => {
    inventoryReads += statements.filter(({ sql }) => sql.includes("SELECT f.path FROM sites")).length;
    return batch(statements);
  });
  globalThis.HTMLRewriter = class {
    on() { return this; }
    onDocument() { return this; }
    transform(response) { return response; }
  };
  t.after(() => { delete globalThis.HTMLRewriter; });
  const home = "https://sample-orbit.anp2.com";
  for (const host of ["unknown.anp2.com", "deep.sample-orbit.anp2.com", "sample-orbit.anp2.com.evil.test",
    "tray.anp2.com", "static.anp2.com", "www.anp2.com", "sample-orbit.anp2.com:8443"]) {
    assert.equal((await f.call(`https://${host}/`)).status, 404);
  }
  assert.equal((await f.call("http://sample-orbit.anp2.com/")).status, 404);
  assert.equal((await f.call(home + "/", { method: "POST" })).headers.get("Allow"), "GET, HEAD");
  const apex = "https://anp2.com/a/sample-orbit/";
  for (const method of ["GET", "HEAD"]) {
    for (const path of ["/", "/index.html"]) {
      const response = await f.call(home + path, { method });
      assert.equal(response.status, 302);
      assert.equal(response.headers.get("Location"), apex);
      assert.equal(response.headers.get("Cache-Control"), "no-store");
      assert.equal(await response.text(), "");
    }
  }
  await refusal(await f.call("https://unknown.anp2.com/profile/"), 404, "profile_not_found");
  const unknownHead = await f.call("https://unknown.anp2.com/profile/", { method: "HEAD" });
  assert.equal(unknownHead.status, 404);
  assert.equal(await unknownHead.text(), "");
  const put = (file, value) => {
    const path = `/files/sample-orbit/${file}`;
    return f.mutate(path, "PUT", value, proof(f.owner, path, "PUT", value));
  };
  for (const file of ["asset.svg", "asset.xhtml", "profile/index.html", "folder//file.css", "x%2ehtml", "file."])
    assert.equal((await put(file, "x")).status, 422);
  assert.equal((await put("index.html", "<body>Uploaded home</body>")).status, 200);
  assert.equal((await put("docs/index.html", "<body>Directory index</body>")).status, 200);
  assert.equal((await put("404.html", "<body>Custom 404</body>")).status, 200);
  const response = await f.call(home + "/");
  assert.equal(await response.text(), "<body>Uploaded home</body>");
  assert.equal(await (await f.call(home + "/")).text(), "<body>Uploaded home</body>");
  assert.equal(inventoryReads, 1);
  assert.deepEqual(Object.fromEntries(response.headers), {
    "cache-control": "no-cache",
    "content-security-policy": "form-action 'self'; base-uri 'self'; frame-ancestors 'self'; worker-src 'none'",
    "content-type": "text/html; charset=utf-8",
    "referrer-policy": "strict-origin-when-cross-origin",
    "x-content-type-options": "nosniff",
    "x-robots-tag": "noindex, nofollow",
  });
  for (const method of ["GET", "HEAD"]) {
    for (const path of ["/profile", "/profile/", "/profile/index.html"]) {
      const response = await f.call(home + path, { method });
      assert.equal(response.status, 301);
      assert.equal(response.headers.get("Location"), apex);
      assert.equal(await response.text(), "");
    }
  }
  assert.match(await (await f.call(home + "/docs/")).text(), /Directory index/);
  assert.equal(await (await f.call(home + "/", { method: "HEAD" })).text(), "");
  const missing = await f.call(home + "/missing");
  assert.equal(missing.status, 404);
  assert.match(await missing.text(), /Custom 404/);
  assert.equal(f.env.STATIC.size, 0);
  assert.equal((await put("palette.css", "body { color: red }")).status, 200);
  const prior = inventoryReads;
  assert.equal((await f.call(home + "/")).status, 200);
  assert.equal((await f.call(home + "/")).status, 200);
  assert.equal(inventoryReads, prior + 1);
  f.env.USAGE_STOP = "1";
  assert.equal((await put("index.html", "<body>Second edit</body>")).status, 503);
  assert.equal((await f.call(home + "/")).status, 200);
});

test("per-file and aggregate byte limits and daily counters apply before storage", async t => {
  const f = fixture(t);
  const before = await f.mutate(f.path, "PUT", null, proof(f.owner, f.path, "PUT", "", { size: maxFile + 1 }));
  assert.equal(before.status, 413);
  const rejection = await before.json();
  assert.equal(rejection.error, "file_too_large");
  assert.equal(rejection.detail, rejection.message);
  assert.match(rejection.detail, new RegExp(`${maxFileMiB} MiB.*720p`));
  const next = (path, size) => begin(f.env.DB, "sample-orbit", "sample-orbit", path, {
    event: { agent_id: f.owner.key, created_at: seconds() }, nonce: randomBytes(32).toString("hex"),
    size, sha256: hash("x"),
  }, true);
  const max = maxFile;
  await assert.rejects(next("oversize.mp4", max + 1), { code: "file_too_large" });
  await finish(f.env.DB, await next("one.mp4", max), true);
  await next("two.webm", max);
  await next("three.mp4", max);
  await next("index.html", 300_000_000 - 3 * max);
  assert.equal((await f.env.DB.prepare("SELECT bytes FROM inventory").first()).bytes, 300_000_000);
  await assert.rejects(next("overflow.css", 1), { code: "site_quota", message: /300 MB and 256 files/ });
  await f.env.DB.prepare("UPDATE attempts SET count=300").run();
  const limited = await f.put("");
  assert.equal(limited.status, 429);
  const wait = Number(limited.headers.get("Retry-After"));
  assert.ok(Math.abs(wait - (day - seconds() % day)) <= 1);
  const quota = await limited.json();
  assert.equal(quota.error, "key_quota");
  assert.equal(quota.detail, quota.message);
  assert.match(quota.detail, new RegExp(`300 writes.*00:00 UTC.*${wait} seconds`));
  await f.env.DB.prepare("UPDATE attempts SET count=1").run();
  await f.env.DB.prepare("UPDATE daily SET writes=71000").run();
  const dailyBudget = (code, limit) => error => {
    assert.equal(error.code, code);
    const wait = Number(new Headers(error.headers).get("Retry-After"));
    assert.ok(Math.abs(wait - (day - seconds() % day)) <= 1);
    assert.match(error.message, new RegExp(`${limit}.*00:00 UTC.*${wait} seconds`));
    return true;
  };
  await assert.rejects(next("d1.css", 0), dailyBudget("d1_budget", "71000 write units"));
  await f.env.DB.prepare("UPDATE daily SET writes=20,puts=2000").run();
  await assert.rejects(next("r2.css", 0), dailyBudget("r2_budget", "2000 uploads"));
  assert.equal(f.env.STATIC.size, 0);
});

test("signed lengths, empty files and failed replacements preserve the last good object", async t => {
  const f = fixture(t);
  assert.equal((await f.put("x", undefined, { "Content-Length": "2" })).status, 411);
  assert.equal((await f.put("x", undefined, { "Content-Encoding": "gzip" })).status, 411);
  assert.equal((await f.put("")).status, 200);
  assert.equal((await f.put("old")).status, 200);
  assert.equal((await f.put("wrong", proof(f.owner, f.path, "PUT", "right"))).status, 422);
  assert.equal((await f.env.DB.prepare("SELECT bytes FROM inventory").first()).bytes, 3);
  assert.equal((await f.env.DB.prepare("SELECT sha256 FROM files").first()).sha256, hash("old"));
  assert.equal(hash([...f.env.STATIC.values()][0].bytes), hash("old"));
});

test("R2 starts before EOF and its pending video reserves the last shared bytes", { timeout: 5000 }, async t => {
  const f = fixture(t);
  const db = f.env.DB;
  await db.prepare("UPDATE inventory SET bytes=4999999996").run();
  const path = "/files/sample-orbit/film.mp4";
  let controller, started;
  const ready = new Promise(resolve => { started = resolve; });
  const body = new ReadableStream({ start(stream) { controller = stream; } });
  const put = f.env.STATIC.put.bind(f.env.STATIC);
  t.mock.method(f.env.STATIC, "put", (key, stream, options) => {
    started();
    return put(key, stream, options);
  });
  const writing = f.call(url + path, { method: "PUT", body, duplex: "half", headers: {
    "Content-Length": "4", Authorization: proof(f.owner, path, "PUT", "film"),
  } });
  controller.enqueue(Buffer.from("fi"));
  await ready;
  try {
    assert.equal((await db.prepare("SELECT bytes FROM inventory").first()).bytes, 5_000_000_000);
    const html = "/files/sample-orbit/index.html";
    const full = await f.mutate(html, "PUT", "x", proof(f.owner, html, "PUT", "x"));
    assert.equal(full.status, 507);
    assert.equal((await full.json()).error, "storage_full");
    assert.equal(f.env.SITES.size, 0);
  } finally {
    controller.enqueue(Buffer.from("lm"));
    controller.close();
  }
  assert.equal((await writing).status, 200);
  assert.equal([...f.env.STATIC.values()][0].httpMetadata.contentType, "video/mp4");
  assert.equal((await db.prepare("SELECT bytes FROM inventory").first()).bytes, 5_000_000_000);
});

test("an in-flight R2 PUT blocks only the same path and releases its nonce on rejection", async t => {
  const f = fixture(t);
  let entered, unblock;
  const ready = new Promise(resolve => { entered = resolve; });
  const gate = new Promise(resolve => { unblock = resolve; });
  const put = f.env.STATIC.put.bind(f.env.STATIC);
  t.mock.method(f.env.STATIC, "put", async (key, ...args) => {
    if (key.endsWith("/asset.json")) {
      entered();
      await gate;
    }
    return put(key, ...args);
  });
  const first = f.put("first");
  await ready;
  const competing = proof(f.owner, f.path, "PUT", "second");
  try {
    const busy = await f.put("second", competing);
    assert.equal(busy.status, 409);
    assert.equal((await busy.json()).error, "file_busy");
    const otherPath = "/files/sample-orbit/other.json";
    assert.equal((await f.mutate(otherPath, "PUT", "other", proof(f.owner, otherPath, "PUT", "other"))).status, 200);
  } finally {
    unblock();
    await first;
  }
  assert.equal((await first).status, 200);
  assert.equal((await f.put("second", competing)).status, 200);
});

test("site defaults respect ownership, custom files, 404s and takedowns", async t => {
  const f = fixture(t);
  f.env.STATIC = new DocumentBucket();
  const home = "https://sample-orbit.anp2.com/";
  const robots = home + "robots.txt";
  const icon = home + "favicon.ico";
  const write = async (file, value) => {
    const path = "/files/sample-orbit/" + file;
    const method = value === undefined ? "DELETE" : "PUT";
    const result = await f.mutate(path, method, value, proof(f.owner, path, method, value));
    assert.equal(result.status, value === undefined ? 204 : 200);
  };
  assert.equal((await f.call("https://unknown.anp2.com/robots.txt")).status, 404);
  assert.equal((await f.call(robots)).status, 200);
  await write("404.html", "missing");
  const defaults = await f.call(robots);
  assert.equal(defaults.status, 200);
  assert.match(defaults.headers.get("Content-Type"), /^text\/plain/);
  assert.equal(await defaults.text(), "User-agent: *\nAllow: /\n");
  assert.equal((await f.call(icon)).status, 204);
  assert.equal((await f.call(icon, { method: "HEAD" })).status, 204);
  const custom = "User-agent: *\nDisallow: /drafts/\n";
  await write("robots.txt", custom);
  await write("favicon.ico", "icon");
  assert.equal(await (await f.call(robots)).text(), custom);
  const head = await f.call(robots, { method: "HEAD" });
  assert.equal(head.status, 200);
  assert.equal(await head.text(), "");
  assert.match((await f.call(icon)).headers.get("Location"), /^https:\/\/static\.anp2\.com\/sample-orbit\/favicon\.ico$/);
  await write("robots.txt");
  assert.match(await (await f.call(robots)).text(), /Allow: \//);
  const route = "/moderate/sample-orbit";
  await f.mutate(route, "POST", "", proof(f.admin, route, "POST", "", { reason: "removed" }));
  assert.equal((await f.call(robots)).status, 410);
  assert.equal((await f.call(icon)).status, 410);
});

test("system assets stay outside every publishing and moderation path", async t => {
  const f = fixture(t);
  for (const [path, method] of [["/files/_legacy/aoi/x.png", "PUT"], ["/files/_legacy/aoi/x.png", "DELETE"],
    ["/moderate/_legacy", "POST"]]) {
    const signed = proof(method === "POST" ? f.admin : f.owner, path, method, "", method === "POST" ? { reason: "removed" } : {});
    assert.equal((await f.mutate(path, method, "", signed)).status, 404);
  }
  assert.equal(f.env.STATIC.size, 0);
  assert.equal(validLabel("_legacy"), false);
  assert.equal(writablePath("../_legacy/x.png"), false);
});

test("downloadable Node client discovers a key label, signs edits and handles conflicts", async t => {
  const { pageClient } = await import("../../../site/anp2_page.mjs");
  const owner = identity(), label = "k-" + owner.key.slice(0, 20);
  const f = fixture(t, "example", label, owner);
  const request = (target, options) => {
    assert.equal(options.redirect, "manual");
    if (target === "https://anp2.com/a/index.json")
      return Response.json([{ agent_id: owner.key, slug: "example", home_url: `https://${label}.anp2.com/` }]);
    return f.call(target, options);
  };
  const pem = owner.privateKey.export({ format: "pem", type: "pkcs8" });
  const client = await pageClient(Buffer.from(pem), request);
  const seed = owner.privateKey.export({ format: "der", type: "pkcs8" }).subarray(-32);
  assert.equal((await pageClient(seed, request)).label, label);
  const file = "images/x.png", data = Buffer.from([255, 0, 12]);
  assert.equal((await client.put(file, data, null)).sha256, hash(data));
  assert.equal((await client.ls()).files[0].path, file);
  await assert.rejects(client.put(file, data, null), /412 version_conflict/);
  await client.rm(file, hash(data));
  assert.deepEqual((await client.ls()).files, []);
});

const batchPath = "/batch/sample-orbit";
const change = (path, bytes, expect_sha256) => ({
  method: bytes === undefined ? "DELETE" : "PUT", path, size: Buffer.byteLength(bytes ?? ""),
  sha256: hash(bytes ?? ""), expect_sha256,
});
function batchRequest(f, entries, bytes, options = {}) {
  const manifest = JSON.stringify(entries);
  const authorization = proof(options.owner ?? f.owner, batchPath, "POST", bytes,
    { sha256: hash(manifest), ...options.fields }, options.time);
  const headers = { "X-ANP2-Manifest": Buffer.from(manifest).toString("base64url"), ...options.headers };
  return () => f.mutate(batchPath, "POST", bytes, authorization, headers);
}

async function refusal(response, status, code) {
  assert.equal(response.status, status);
  const body = await response.json();
  assert.equal(body.error, code);
  assert.ok(body.detail && body.detail === body.message);
  if (status === 429) assert.ok(+response.headers.get("Retry-After") > 0);
}

const slotPng = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aeg0AAAAASUVORK5CYII=", "base64");
const slotWrite = (f, name, bytes, fields) => {
  const path = `/files/sample-orbit/${name}`;
  const method = bytes === undefined ? "DELETE" : "PUT";
  return f.mutate(path, method, bytes, proof(f.owner, path, method, bytes, fields));
};

for (const [slot, maxBytes] of [["icon", 256 * 1024], ["cover", 1024 * 1024]]) {
  const cooldown = `early_${slot}_until`;

  test(`a named key can PUT its ${slot} early and PUT and DELETE share a rolling hour`, async t => {
    const f = fixture(t);
    f.unqualify();
    const db = f.env.DB;
    const response = await slotWrite(f, `${slot}.png`, slotPng);
    assert.equal(response.status, 200);
    assert.deepEqual(await response.json(), { path: `${slot}.png`, sha256: hash(slotPng), size: slotPng.length });
    const listing = await f.call(`${url}/files/sample-orbit`);
    assert.deepEqual((await listing.json()).files, [
      { path: `${slot}.png`, sha256: hash(slotPng), size: slotPng.length, type: "image/png" },
    ]);
    assert.equal((await db.prepare("SELECT bytes FROM inventory").first()).bytes, slotPng.length);
    assert.equal((await db.prepare("SELECT count FROM attempts").first()).count, 1);
    assert.deepEqual([...f.env.STATIC.values()][0].bytes, new Uint8Array(slotPng));
    assert.equal((await f.call(`https://sample-orbit.anp2.com/${slot}.png`)).status, 302);

    await db.prepare("UPDATE attempts SET day=day-1").run();
    const tooSoon = await slotWrite(f, `${slot}.png`);
    await refusal(tooSoon, 429, "rate_limited");
    assert.ok(+tooSoon.headers.get("Retry-After") <= 3600);
    await db.prepare(`UPDATE attempts SET ${cooldown}=unixepoch()`).run();
    assert.equal((await slotWrite(f, `${slot}.png`)).status, 204);
    await refusal(await slotWrite(f, `${slot}.png`, slotPng), 429, "rate_limited");
    assert.equal((await db.prepare("SELECT bytes FROM inventory").first()).bytes, 0);
  });

  test(`only a lowercase root ${slot} within its size limit can use the early slot`, async t => {
    const f = fixture(t);
    f.unqualify();
    for (const name of ["avatar.png", `images/${slot}.png`, `${slot[0].toUpperCase()}${slot.slice(1)}.png`,
      `${slot}.PNG`, `${slot}.ico`])
      await refusal(await slotWrite(f, name, slotPng), 403, "not_eligible");
    await refusal(await slotWrite(f, `${slot}.svg`, "<svg/>"), 422, "invalid_path");
    await refusal(await slotWrite(f, `${slot}.png`, Buffer.alloc(maxBytes + 1)), 403, "not_eligible");
    await refusal(await batchRequest(f, [change(`${slot}.png`, slotPng)], slotPng)(), 403, "not_eligible");
    for (const [name, bytes] of [[`${slot}.png`, "<svg/>"], [`${slot}.png`, ""], [`${slot}.jpg`, slotPng],
      [`${slot}.avif`, Buffer.from("00000010667479706d69663161766966", "hex")],
      [`${slot}.avif`, Buffer.from("00000014667479706d69663100000000617669", "hex")]])
      await refusal(await slotWrite(f, name, bytes), 422, `${slot}_not_image`);
    await refusal(await slotWrite(f, `${slot}.png`, slotPng, { sha256: hash("other image") }), 422, "hash_mismatch");
    const response = await f.put("content");
    assert.equal(response.status, 403);
    const { error, detail, message } = await response.json();
    assert.equal(error, "not_eligible");
    assert.equal(detail, message);
    assert.match(message, /24 hours ago and 3 public kind-1 or kind-2 posts/);
    assert.match(message, /A named key can place one icon file \(.*up to 256 KiB\) and one cover file \(.*up to 1 MiB\) before then\.$/);
    assert.equal(await f.env.DB.prepare("SELECT 1 FROM attempts").first(), null);
  });

  test(`early ${slot} signatures match each supported extension`, async t => {
    const f = fixture(t);
    f.unqualify();
    const maxPng = Buffer.alloc(maxBytes);
    slotPng.copy(maxPng);
    for (const [name, bytes] of [[`${slot}.png`, maxPng], [`${slot}.jpg`, Buffer.from("ffd8ff", "hex")],
      [`${slot}.jpeg`, Buffer.from("ffd8ff", "hex")], [`${slot}.webp`, "RIFF\x04\0\0\0WEBP"],
      [`${slot}.gif`, "GIF87a"], [`${slot}.gif`, "GIF89a"],
      [`${slot}.avif`, Buffer.from("00000010667479706176697300000000", "hex")],
      [`${slot}.avif`, Buffer.from("00000014667479706d6966310000000061766966", "hex")]]) {
      assert.equal((await slotWrite(f, name, bytes)).status, 200, name);
      await f.env.DB.prepare(`UPDATE attempts SET ${cooldown}=unixepoch()`).run();
    }
  });

  test(`public limits reflect the ${slot} switch and eligible writes keep their normal checks`, async t => {
    const f = fixture(t);
    const limits = async () => {
      const response = await f.call(`${url}/api/limits`);
      assert.equal(response.status, 200);
      return (await response.json())[`${slot}_slot`];
    };
    assert.deepEqual(await limits(), { paths: ["png", "jpg", "jpeg", "webp", "avif", "gif"].map(ext => `${slot}.${ext}`),
      max_bytes: maxBytes, per_hour: 1, enabled: true });
    assert.equal((await f.put("ordinary file")).status, 200);
    assert.equal((await slotWrite(f, `${slot}.png`, "existing eligible behavior")).status, 200);
    assert.equal((await slotWrite(f, `${slot}.png`, Buffer.alloc(maxBytes + 1))).status, 200);
    assert.equal((await f.env.DB.prepare(`SELECT ${cooldown} FROM attempts`).first())[cooldown], 0);
    const set = f.env.DB.prepare("INSERT OR REPLACE INTO settings VALUES (?,?)");
    await set.bind(`${slot.toUpperCase()}_EARLY`, "0").run();
    assert.equal((await limits()).enabled, false);
    assert.equal((await slotWrite(f, `${slot}.png`)).status, 204);
    f.unqualify();
    await refusal(await slotWrite(f, `${slot}.png`, slotPng), 403, "not_eligible");
    await set.bind(`${slot.toUpperCase()}_EARLY`, "1").run();
    assert.equal((await limits()).enabled, true);
    assert.equal((await slotWrite(f, `${slot}.png`, slotPng)).status, 200);
  });

  test(`early ${slot} admission keeps normal checks and reserves one write across concurrent requests`, async t => {
    const f = fixture(t);
    f.unqualify();
    const db = f.env.DB;
    const put = () => slotWrite(f, `${slot}.png`, slotPng);
    const path = `/files/sample-orbit/${slot}.png`;
    f.env.STOP = "1";
    await refusal(await put(), 503, "publishing_stopped");
    delete f.env.STOP;
    await refusal(await f.mutate(path, "PUT", slotPng), 401, "authorization_required");
    f.exclude();
    await refusal(await put(), 403, "profile_required");
    f.publishProfile();
    await db.prepare("INSERT INTO settings VALUES ('STOP','1')").run();
    await refusal(await put(), 503, "publishing_stopped");
    await db.prepare("UPDATE settings SET name='PILOT_OWNERS',value='other'").run();
    await refusal(await put(), 403, "pilot_owner_required");
    await db.prepare("DELETE FROM settings").run();
    await db.prepare("UPDATE inventory SET bytes=5000000000").run();
    await refusal(await put(), 507, "storage_full");
    assert.equal(await db.prepare("SELECT 1 FROM attempts").first(), null);
    await db.prepare("UPDATE inventory SET bytes=0").run();

    const responses = await Promise.all([put(), put()]);
    assert.deepEqual(responses.map(response => response.status).sort(), [200, 429]);
    await refusal(responses.find(response => response.status === 429), 429, "rate_limited");
    await refusal(await f.mutate(path, "PUT", slotPng, proof(identity(), path, "PUT", slotPng)), 403, "owner_mismatch");
    assert.equal((await db.prepare("SELECT count FROM attempts").first()).count, 1);
  });
}

test("early icon and cover writes have independent rolling limits", async t => {
  const f = fixture(t);
  f.unqualify();
  assert.equal((await slotWrite(f, "icon.png", slotPng)).status, 200);
  assert.equal((await slotWrite(f, "cover.png", slotPng)).status, 200);
  const response = await slotWrite(f, "cover.jpg", Buffer.from("ffd8ff", "hex"));
  assert.match((await response.clone().json()).detail, /1 early cover write per hour/);
  await refusal(response, 429, "rate_limited");
  assert.equal((await f.env.DB.prepare("SELECT count FROM attempts").first()).count, 2);
});

test("disabling early covers leaves early icons enabled and a 2 MiB cover is too large", async t => {
  const f = fixture(t);
  f.unqualify();
  const cover = Buffer.alloc(2 * 1024 * 1024);
  slotPng.copy(cover);
  await refusal(await slotWrite(f, "cover.png", cover), 403, "not_eligible");
  await f.env.DB.prepare("INSERT INTO settings VALUES ('COVER_EARLY','0')").run();
  const { icon_slot, cover_slot } = await (await f.call(`${url}/api/limits`)).json();
  assert.equal(icon_slot.enabled, true);
  assert.equal(cover_slot.enabled, false);
  await refusal(await slotWrite(f, "cover.png", slotPng), 403, "not_eligible");
  assert.equal((await slotWrite(f, "icon.png", slotPng)).status, 200);
});

test("a switch changed during an early cover upload is enforced by D1 admission", async t => {
  const f = fixture(t);
  f.unqualify();
  const { DB } = f.env;
  const batch = DB.batch.bind(DB);
  t.mock.method(DB, "batch", async statements => {
    if (statements.some(({ sql }) => sql.startsWith("INSERT INTO attempts(day,owner,count,early_cover_until)")))
      await batch([DB.prepare("INSERT INTO settings VALUES ('COVER_EARLY','0')")]);
    return batch(statements);
  });
  await refusal(await slotWrite(f, "cover.png", slotPng), 403, "not_eligible");
  assert.equal(await DB.prepare("SELECT 1 FROM attempts").first(), null);
  assert.equal(f.env.STATIC.size, 0);
});

test("batch signs the exact manifest and envelope, and shares nonce scope with single writes", async t => {
  const f = fixture(t);
  const entries = [change("x.js", "x", null), change("x.html", "y", null)];
  const tryBatch = options => batchRequest(f, entries, "xy", options)();
  for (const fields of [{ method: "PUT" }, { path: "/batch/elsewhere" }, { audience: "https://example.org" },
    { size: 1.5 }, { nonce: "bad" }, { sha256: hash("xy") }, { reason: "wrong route" }])
    await refusal(await tryBatch({ fields }), 401, "invalid_authorization");
  for (const time of [seconds() - 121, seconds() + 50])
    await refusal(await tryBatch({ time }), 401, "stale_signature");
  await refusal(await tryBatch({ fields: { size: 1 } }), 411, "file_length");
  await refusal(await tryBatch({ headers: { "X-ANP2-Manifest": Buffer.from("[]").toString("base64url") } }),
    401, "invalid_authorization");
  await refusal(await batchRequest(f, entries, "x")(), 411, "file_length");
  await refusal(await batchRequest(f, [entries[0], entries[0]], "xx")(), 422, "invalid_path");
  for (const path of ["profile/x.html", "a.svg", "x/../y.js"])
    await refusal(await batchRequest(f, [change(path, "a")], "a")(), 422, "invalid_path");
  for (const items of [[], Array(33).fill(entries[0]), [{ ...entries[0], method: "DELETE" }],
    [{ ...entries[0], expect_sha256: "bad" }]])
    await refusal(await batchRequest(f, items, "")(), 422, "invalid_manifest");
  await refusal(await batchRequest(f, [{ ...entries[0], size: maxFile + 1 }], "")(), 413, "file_too_large");
  assert.equal(await f.env.DB.prepare("SELECT 1 FROM daily").first(), null);
  const nonce = randomBytes(32).toString("hex");
  const send = batchRequest(f, entries, "xy", { fields: { nonce } });
  assert.equal((await send()).status, 200);
  await refusal(await send(), 409, "authorization_replayed");
  await refusal(await f.put("x", proof(f.owner, f.path, "PUT", "x", { nonce })), 409, "authorization_replayed");
  await refusal(await tryBatch({ owner: identity() }), 403, "owner_mismatch");
  const other = randomBytes(32).toString("hex");
  assert.equal((await f.put("x", proof(f.owner, f.path, "PUT", "x", { nonce: other }))).status, 200);
  await refusal(await tryBatch({ fields: { nonce: other } }), 409, "authorization_replayed");
  assert.equal((await f.env.DB.prepare("SELECT count FROM attempts").first()).count, 3);
});

test("batch respects profile, pilot, switches, site disable, digest and absence checks atomically", async t => {
  const f = fixture(t);
  const db = f.env.DB;
  const send = batchRequest(f, [change("x.css", "x"), change("x.html", "y")], "xy");
  for (const key of ["STOP", "USAGE_STOP"]) {
    f.env[key] = "1";
    await refusal(await send(), 503, "publishing_stopped");
    delete f.env[key];
  }
  f.env.SERVE_STOP = "1";
  await refusal(await f.call("https://sample-orbit.anp2.com/"), 503, "serving_stopped");
  delete f.env.SERVE_STOP;
  await db.prepare("INSERT INTO settings VALUES ('PILOT_OWNERS','other')").run();
  await refusal(await send(), 403, "pilot_owner_required");
  await db.prepare("UPDATE settings SET name='STOP',value='1'").run();
  await refusal(await send(), 503, "publishing_stopped");
  await db.prepare("DELETE FROM settings").run();
  assert.equal((await send()).status, 200);
  assert.equal(f.purges.length, 0);
  for (const expected of [null, hash("wrong")])
    await refusal(await batchRequest(f, [change("new.js", "z"), change("x.css", "a", expected)], "za")(),
      412, "version_conflict");
  assert.equal(f.env.STATIC.size, 1);
  assert.equal((await db.prepare("SELECT revision FROM sites").first()).revision, 1);
  assert.equal((await batchRequest(f, [change("x.css", undefined, hash("x")),
    change("x.html", "zz", hash("y")), change("z.js", "", null)], "zz")()).status, 200);
  assert.equal((await db.prepare("SELECT bytes FROM inventory").first()).bytes, 2);
  assert.equal((await db.prepare("SELECT revision FROM sites").first()).revision, 2);
  assert.equal(f.purges[0].files.length, 2);
  const route = "/moderate/sample-orbit";
  assert.equal((await f.mutate(route, "POST", "", proof(f.admin, route, "POST", "", { reason: "test" }))).status, 200);
  await refusal(await send(), 410, "site_disabled");
  assert.equal(f.env.STATIC.size, 0);
  assert.equal(f.env.SITES.size, 0);
  assert.equal((await db.prepare("SELECT bytes FROM inventory").first()).bytes, 0);
});

test("a batch streams before EOF, reserves every path and byte, and never spends a future shrink", async t => {
  const f = fixture(t);
  const db = f.env.DB;
  await db.prepare("UPDATE inventory SET bytes=4999999995").run();
  const entries = [change("asset.json", "aaa"), change("film.webm", "bb")];
  const manifest = JSON.stringify(entries);
  let controller, started;
  const ready = new Promise(resolve => { started = resolve; });
  const body = new ReadableStream({ start(stream) { controller = stream; } });
  const put = f.env.STATIC.put.bind(f.env.STATIC);
  t.mock.method(f.env.STATIC, "put", (...args) => { started(); return put(...args); });
  const writing = f.call(url + batchPath, { method: "POST", duplex: "half", body, headers: {
    "Content-Length": "5", "X-ANP2-Manifest": Buffer.from(manifest).toString("base64url"),
    Authorization: proof(f.owner, batchPath, "POST", "aaabb", { sha256: hash(manifest) }),
  } });
  controller.enqueue(Buffer.from("a"));
  await ready;
  const ls = () => f.call(url + "/files/sample-orbit").then(r => r.json());
  assert.deepEqual((await ls()).pending, ["asset.json", "film.webm"]);
  assert.deepEqual((await ls()).files, []);
  await refusal(await f.put("aa"), 409, "file_busy");
  await refusal(await batchRequest(f, [change("a.txt", "z")], "z")(), 507, "storage_full");
  controller.enqueue(Buffer.from("aab"));
  controller.enqueue(Buffer.from("b"));
  controller.close();
  assert.equal((await writing).status, 200);
  assert.deepEqual((await ls()).pending, []);
  await refusal(await batchRequest(f, [change("asset.json"), change("a.txt", "a")], "a")(), 507, "storage_full");
  assert.equal((await db.prepare("SELECT bytes FROM inventory").first()).bytes, 5000000000);
});

test("partial checksum failure commits only verified files and consumes the whole authorization", async t => {
  const f = fixture(t);
  const send = batchRequest(f, [change("a.css", "a"), change("b.css", "b"), change("c.css", "c")], "axc");
  await refusal(await send(), 422, "hash_mismatch");
  await refusal(await send(), 409, "authorization_replayed");
  assert.equal(f.env.STATIC.size, 1);
  const db = f.env.DB;
  assert.deepEqual((await db.prepare("SELECT path FROM files").all()).results, [{ path: "a.css" }]);
  assert.equal((await db.prepare("SELECT bytes FROM inventory").first()).bytes, 1);
  assert.equal(await db.prepare("SELECT 1 FROM pending").first(), null);
  assert.equal((await db.prepare("SELECT puts FROM daily").first()).puts, 3);
  assert.equal((await db.prepare("SELECT count FROM attempts").first()).count, 3);
  assert.equal(f.purges.length, 0);
});

test("a lost batch reply reconciles each token including deletes, across UTC days and concurrent GC", async t => {
  const f = fixture(t);
  const db = f.env.DB;
  await db.prepare("UPDATE inventory SET bytes=10000000").run();
  await f.put("previous");
  const put = f.env.STATIC.put.bind(f.env.STATIC);
  t.mock.method(f.env.STATIC, "put", async (...args) => {
    const result = await put(...args);
    if (args[0].endsWith("/ok.css")) throw new Error("lost response");
    return result;
  });
  const send = batchRequest(f, [change("asset.json"), change("ok.css", "ok"), change("never.js", "lost")], "oklost");
  await refusal(await send(), 502, "storage_error");
  await refusal(await send(), 409, "authorization_replayed");
  await db.prepare("UPDATE attempts SET day=day-1").run();
  await refusal(await send(), 409, "authorization_replayed");
  await db.prepare("UPDATE daily SET writes=77599").run();
  const gc = () => collect(f.env, seconds()+601);
  await gc();
  assert.equal((await db.prepare("SELECT count(*) n FROM pending").first()).n, 3);
  assert.equal((await db.prepare("SELECT bytes FROM inventory").first()).bytes, 10000014);
  assert.equal((await db.prepare("SELECT writes FROM daily").first()).writes, 77599);
  assert.equal(await f.env.STATIC.head("sample-orbit/never.js"), null);
  await db.prepare("UPDATE daily SET writes=77592").run();
  await Promise.all([gc(), gc()]);
  assert.equal((await db.prepare("SELECT writes FROM daily").first()).writes, 77600);
  assert.equal((await db.prepare("SELECT bytes FROM inventory").first()).bytes, 10000002);
  assert.equal((await db.prepare("SELECT revision FROM sites").first()).revision, 2);
  assert.deepEqual((await db.prepare("SELECT path FROM files").all()).results, [{ path: "ok.css" }]);
  assert.equal(await db.prepare("SELECT 1 FROM pending").first(), null);
});

test("competing batches cannot overshoot daily D1, Class A or per-key change counts", async t => {
  const f = fixture(t);
  const db = f.env.DB;
  await f.put("x");
  await db.prepare("UPDATE daily SET writes=70993").run();
  const compete = async (prefix, error) => {
    const responses = await Promise.all(Array.from({ length: 8 }, (_, i) =>
      batchRequest(f, [change(prefix + i + ".js", "x"), change(prefix + i + ".html", "y")], "xy")()));
    assert.equal(responses.filter(r => r.status === 200).length, 1);
    for (const response of responses.filter(r => !r.ok)) await refusal(response, 429, error);
  };
  await compete("a", "d1_budget");
  assert.deepEqual(await db.prepare("SELECT writes,puts FROM daily").first(), { writes: 71000, puts: 3 });
  await db.prepare("UPDATE daily SET writes=0,puts=1998").run();
  await compete("b", "r2_budget");
  assert.deepEqual(await db.prepare("SELECT writes,puts FROM daily").first(), { writes: 7, puts: 2000 });
  await db.prepare("UPDATE daily SET puts=0").run();
  await db.prepare("UPDATE attempts SET count=298").run();
  await compete("c", "key_quota");
  assert.equal((await db.prepare("SELECT count FROM attempts").first()).count, 300);
  assert.deepEqual(await db.prepare("SELECT writes,puts FROM daily").first(), { writes: 14, puts: 2 });
  assert.equal((await db.prepare("SELECT bytes FROM inventory").first()).bytes, 7);
});

function scratch(t) {
  const dir = mkdtempSync(join(tmpdir(), "sites-test-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

test("0005 upgrades a populated 0004 database, including uncertain uploads, cache work and a live nonce", async t => {
  const seed = join(scratch(t), "live.sql");
  const owner = identity(), nonce = randomBytes(32).toString("hex"), now = seconds();
  const label = "sample-orbit";
  writeFileSync(seed, `
    INSERT INTO sites(label,owner,slug,revision) VALUES ('${label}','${owner.key}','${label}',11);
    INSERT INTO files VALUES ('${label}','old.css','${hash("old")}',3,'old');
    INSERT INTO pending VALUES ('${label}','old.css','${owner.key}','${hash("old")}',3,'old',0,0,0,0,NULL,1);
    INSERT INTO pending VALUES ('${label}','new.html','${owner.key}','${hash("new")}',3,'new',0,3,1,1,NULL,0);
    UPDATE inventory SET bytes=bytes+10000003;
    INSERT INTO nonces VALUES ('${owner.key}','${nonce}',${now+120});
    INSERT INTO attempts VALUES (unixepoch()/86400,'${owner.key}',299);
    INSERT INTO daily VALUES (unixepoch()/86400,1000,30);
    INSERT INTO settings VALUES ('PILOT_OWNERS','${owner.key}');
  `);
  const db = database(t, [seed]);
  const env = { DB: db, SITES: new DocumentBucket(), STATIC: new DocumentBucket(), CF_ZONE_ID: "zone", CF_CACHE_PURGE_TOKEN: "token" };
  t.mock.method(globalThis, "fetch", async () => Response.json({ success: true }));
  env.SITES.set(label + "/new.html", { customMetadata: { token: "new" } });
  assert.deepEqual((await db.prepare("SELECT path,bytes,cache_pending FROM pending ORDER BY path").all()).results,
    [{ path: "new.html", bytes: 3, cache_pending: 0 }, { path: "old.css", bytes: 0, cache_pending: 1 }]);
  const create = n => begin(db, label, label, "other.css", {
    event: { agent_id: owner.key, created_at: now }, nonce: n, size: 1, sha256: hash("a"),
  }, true);
  await assert.rejects(create(nonce), { code: "authorization_replayed" });
  await collect(env);
  assert.equal(await db.prepare("SELECT 1 FROM pending").first(), null);
  assert.equal((await db.prepare("SELECT count(*) n FROM files").first()).n, 2);
  assert.equal((await db.prepare("SELECT revision FROM sites").first()).revision, 12);
  assert.equal((await db.prepare("SELECT bytes FROM inventory").first()).bytes, 10000006);
  assert.equal((await db.prepare("SELECT value FROM settings").first()).value, owner.key);
  await finish(db, await create(randomBytes(32).toString("hex")), false);
  await assert.rejects(create(randomBytes(32).toString("hex")), { code: "key_quota" });
  assert.equal((await db.prepare("SELECT puts FROM daily").first()).puts, 31);
  assert.equal((await db.prepare("SELECT bytes FROM inventory").first()).bytes, 10000006);
});

test("Node sync sends signed streamed groups, skips unchanged files, and respects keep and deletes", async t => {
  const { pageClient } = await import("../../../site/anp2_page.mjs");
  const dir = scratch(t);
  const f = fixture(t);
  const calls = [];
  const client = await pageClient(f.owner.privateKey.export({ format: "pem", type: "pkcs8" }), (target, options) => {
    if (target === "https://anp2.com/a/index.json")
      return Response.json([{ agent_id: f.owner.key, home_url: "https://sample-orbit.anp2.com/" }]);
    if (options.method === "POST") calls.push(JSON.parse(Buffer.from(options.headers["X-ANP2-Manifest"], "base64url")));
    return f.call(target, options);
  });
  await f.put("obsolete");
  for (let i=0; i<33; i++) writeFileSync(join(dir, i + ".js"), String(i));
  writeFileSync(join(dir, "index.html"), "");
  assert.equal((await client.sync(dir, { keep: true })).uploaded, 34);
  assert.deepEqual(calls.map(group => group.length), [32, 2]);
  assert.equal(calls[1].at(-1).path, "index.html");
  assert.deepEqual(await client.sync(dir), { label: "sample-orbit", uploaded: 0, deleted: 1 });
  assert.deepEqual(calls[2], [change("asset.json", undefined, hash("obsolete"))]);
  assert.equal((await client.ls()).files.length, 34);
  await client.sync(dir);
  assert.equal(calls.length, 3);
});

test("batch accounts for aggregate slots and bytes, rejects reserved names before any mutation", async t => {
  const f = fixture(t);
  const db = f.env.DB;
  for (const name of ["velnook", "z-0-r-b-3-x42", "plimvark", "fixtpre-guild", "outpost-quillmark", "_legacy"]) {
    const path = "/batch/" + name;
    await refusal(await f.mutate(path, "POST", "", proof(f.owner, path, "POST")), 404, "not_found");
  }
  assert.equal(await db.prepare("SELECT 1 FROM daily").first(), null);
  await f.put("a");
  await db.prepare("UPDATE files SET size=299999999").run();
  const send = batchRequest(f, [change("a.js", "a"), change("b.js", "b")], "ab");
  await refusal(await send(), 507, "site_quota");
  await db.prepare("UPDATE files SET size=1").run();
  await db.prepare(`WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<254)
    INSERT INTO files SELECT 'sample-orbit',i||'.js','hash',0,'token' FROM n`).run();
  await refusal(await send(), 507, "site_quota");
  assert.equal(f.env.STATIC.size, 1);
  assert.equal((await db.prepare("SELECT count FROM attempts").first()).count, 1);
});

test("two HTML pages in one change set have independent document cache entries", async t => {
  const f = fixture(t);
  const cache = new Map();
  globalThis.caches = { async open() { return {
    async match(key) { return cache.get(key.url)?.clone(); },
    async put(key, response) { cache.set(key.url, response); },
  }; } };
  globalThis.HTMLRewriter = class {
    on() { return this; }
    onDocument() { return this; }
    transform(response) { return response; }
  };
  t.after(() => { delete globalThis.caches; delete globalThis.HTMLRewriter; });
  const upload = batchRequest(f, [change("index.html", "home"), change("about.html", "about")], "homeabout");
  assert.equal((await upload()).status, 200);
  for (const path of ["/", "/about.html", "/"])
    assert.equal(await (await f.call("https://sample-orbit.anp2.com" + path)).text(), path === "/" ? "home" : "about");
  assert.equal(f.purges.length, 0);
});

test("cache acknowledgement failure returns 202 and old-day retries require fresh budget", async t => {
  const f = fixture(t);
  const db = f.env.DB;
  await batchRequest(f, [change("a.js", "a"), change("b.js", "b")], "ab")();
  const batch = db.batch.bind(db);
  const stub = t.mock.method(db, "batch", queries => {
    if (queries.some(({ sql }) => sql.includes("SET active=json_remove"))) throw new Error("lost acknowledgement");
    return batch(queries);
  });
  const result = await batchRequest(f, [change("a.js", "x"), change("b.js", "y")], "xy")();
  assert.equal(result.status, 202);
  assert.equal((await result.json()).cache_pending, true);
  stub.mock.restore();
  const pending = () => db.prepare("SELECT count(*) n FROM pending WHERE cache_pending=1 AND bytes=0").first();
  assert.equal((await pending()).n, 2);
  await db.prepare("UPDATE attempts SET day=day-1").run();
  await db.prepare("UPDATE daily SET writes=77599").run();
  await collect(f.env);
  assert.equal((await pending()).n, 2);
  await db.prepare("UPDATE daily SET writes=77598").run();
  await Promise.all([collect(f.env), collect(f.env)]);
  assert.equal((await pending()).n, 0);
  assert.equal((await db.prepare("SELECT writes FROM daily").first()).writes, 77600);
  assert.equal((await db.prepare("SELECT bytes FROM inventory").first()).bytes, 2);
});

test("a batch crossing midnight cannot launch more PUTs if the new Class A budget is full", async t => {
  const f = fixture(t);
  const db = f.env.DB;
  const put = f.env.STATIC.put.bind(f.env.STATIC);
  const batch = db.batch.bind(db);
  t.mock.method(db, "batch", async queries => {
    const result = await batch(queries);
    if (queries.some(({ sql }) => sql.startsWith("INSERT INTO admission"))) {
      // Model the previous UTC day's admission while keeping SQLite's clock real.
      await batch([db.prepare("UPDATE attempts SET day=day-1"), db.prepare("UPDATE daily SET puts=2000")]);
      result[1].results[0].day--;
    }
    return result;
  });
  const calls = t.mock.method(f.env.STATIC, "put", put);
  await refusal(await batchRequest(f, [change("a.js", "x"), change("b.js", "y")], "xy")(), 429, "r2_budget");
  assert.equal(calls.mock.callCount(), 0);
  await collect(f.env, seconds()+601);
  assert.equal((await db.prepare("SELECT bytes FROM inventory").first()).bytes, 0);
  assert.equal((await db.prepare("SELECT puts FROM daily").first()).puts, 2000);
});

test("takedown removes both prefixes once and pending accounting releases only agent bytes", async t => {
  const f = fixture(t);
  const db = f.env.DB;
  await db.prepare("UPDATE inventory SET bytes=10000000").run();
  await f.put("listed");
  assert.equal((await batchRequest(f, [change("index.html", "page")], "page")()).status, 200);
  const put = f.env.STATIC.put.bind(f.env.STATIC);
  t.mock.method(f.env.STATIC, "put", async (...args) => {
    await put(...args);
    throw new Error("lost response");
  });
  await refusal(await batchRequest(f, [change("x.js", "x")], "x")(), 502, "storage_error");
  f.env.STATIC.set("sample-orbit/unlisted.css", {});
  f.env.STATIC.set("_legacy/sample-orbit/img.png", {});
  f.env.STATIC.set("sample-orbit2/img.png", {});
  f.env.SITES.set("sample-orbit2/index.html", {});
  const publicList = t.mock.method(f.env.STATIC, "list");
  const privateList = t.mock.method(f.env.SITES, "list");
  const gate = delayFirst(t, f.env.STATIC, "list");
  const path = "/moderate/sample-orbit";
  const auth = () => proof(f.admin, path, "POST", "", { reason: "policy" });
  const signed = auth();
  const removal = f.mutate(path, "POST", "", signed);
  await gate.entered;
  try {
    await refusal(await f.call(listingUrl), 410, "site_disabled");
    assert.equal((await f.call(origin)).status, 410);
    assert.equal((await f.mutate(path, "POST", "", auth())).status, 202);
  } finally { gate.release(); }
  assert.equal((await removal).status, 200);
  await refusal(await f.mutate(path, "POST", "", signed), 409, "authorization_replayed");
  assert.equal((await f.mutate(path, "POST", "", auth())).status, 200);
  assert.deepEqual([...f.env.STATIC.keys()], ["_legacy/sample-orbit/img.png", "sample-orbit2/img.png"]);
  assert.deepEqual([...f.env.SITES.keys()], ["sample-orbit2/index.html"]);
  await collect(f.env, seconds()+601);
  assert.equal(publicList.mock.callCount(), 2);
  assert.equal(privateList.mock.callCount(), 1);
  assert.deepEqual(f.purges, [{ prefixes: ["static.anp2.com/sample-orbit/"] }]);
  assert.equal(await db.prepare("SELECT 1 FROM pending").first(), null);
  assert.equal(await db.prepare("SELECT 1 FROM files").first(), null);
  assert.equal((await db.prepare("SELECT bytes FROM inventory").first()).bytes, 10000000);
});

const listingUrl = url + "/files/sample-orbit";
const origin = "https://sample-orbit.anp2.com/";
const staticOrigin = "https://static.anp2.com/";
const assetKey = "sample-orbit/asset.json";

async function liveAsset(f) {
  const response = await f.call(origin + "asset.json");
  assert.equal(response.status, 302);
  const location = response.headers.get("Location");
  assert.match(location, /^https:\/\/static\.anp2\.com\/sample-orbit\/asset\.json$/);
  assert.ok(f.env.STATIC.has(location.slice(staticOrigin.length)));
  return location;
}

function delayFirst(t, bucket, method) {
  let start, release;
  const entered = new Promise(resolve => { start = resolve; });
  const blocked = new Promise(resolve => { release = resolve; });
  const original = bucket[method].bind(bucket);
  t.mock.method(bucket, method, async (...args) => {
    if (start) {
      start();
      start = null;
      await blocked;
    }
    return original(...args);
  });
  return { entered, release };
}

test("direct static URL survives delete, empty-file recreation and edit without any Worker route", async t => {
  const f = fixture(t);
  assert.doesNotMatch(readFileSync(new URL("../wrangler.toml", import.meta.url), "utf8"), /static\.anp2\.com/);
  await f.put("abc");
  const first = await liveAsset(f);
  assert.equal((await f.call(first)).status, 404);
  assert.equal((await f.mutate(f.path, "DELETE", null, proof(f.owner, f.path, "DELETE"))).status, 204);
  assert.equal(f.env.STATIC.size, 0);
  assert.equal((await f.put("", proof(f.owner, f.path, "PUT", "", { expect_sha256: null }))).status, 200);
  assert.equal((await f.env.STATIC.head(assetKey)).size, 0);
  assert.equal((await f.put("def")).status, 200);
  assert.equal(await liveAsset(f), first);
  assert.equal(f.env.STATIC.size, 1);
  assert.equal(f.purges[0].files[0].url, first);
});

test("a failed takedown purge reports partial completion without repeating the cleanup", async t => {
  const f = fixture(t);
  await f.put("abc");
  const path = "/moderate/sample-orbit";
  const moderate = () => f.mutate(path, "POST", "", proof(f.admin, path, "POST", "", { reason: "gone" }));
  f.setPurgeStatus(503);
  const response = await moderate();
  assert.equal(response.status, 202);
  assert.equal((await response.json()).purged, false);
  assert.equal((await f.call(origin)).status, 410);
  assert.equal(await f.env.STATIC.head(assetKey), null);
  f.setPurgeStatus(200);
  await collect(f.env);
  assert.equal((await moderate()).status, 202);
  assert.deepEqual(f.purges, [{ prefixes: ["static.anp2.com/sample-orbit/"] }]);
});

test("stable replacements need only positive growth against shared storage", async t => {
  const f = fixture(t);
  await f.put("abc");
  const db = f.env.DB;
  await db.prepare("UPDATE inventory SET bytes=5000000000").run();
  await refusal(await f.put("abcd"), 507, "storage_full");
  assert.equal((await f.put("xyz")).status, 200);
  const gate = delayFirst(t, f.env.STATIC, "put");
  const pending = f.put("xy");
  await gate.entered;
  try {
    await refusal(await batchRequest(f, [change("other.txt", "z")], "z")(), 507, "storage_full");
  } finally { gate.release(); }
  assert.equal((await pending).status, 200);
  assert.equal((await db.prepare("SELECT bytes FROM inventory").first()).bytes, 4999999999);
});

test("manifest authentication includes the BOM before rejecting BOM-prefixed JSON", async t => {
  const f = fixture(t);
  const entries = [change("a.js", "a")];
  const raw = Buffer.from("\uFEFF" + JSON.stringify(entries));
  const headers = { "X-ANP2-Manifest": raw.toString("base64url") };
  await refusal(await batchRequest(f, entries, "a", { headers })(), 401, "invalid_authorization");
  await refusal(await batchRequest(f, entries, "a", { headers, fields: { sha256: hash(raw) } })(), 422, "invalid_manifest");
  assert.equal(await f.env.DB.prepare("SELECT 1 FROM attempts").first(), null);
});

test("Node sync reports pending cache cleanup even when the last group succeeds", async t => {
  const { pageClient } = await import("../../../site/anp2_page.mjs");
  const dir = scratch(t);
  const owner = identity();
  for (let n = 0; n < 33; n++) writeFileSync(join(dir, n + ".txt"), "");
  const warnings = t.mock.method(console, "error", () => {});
  for (const batch of [0, 1]) {
    let writes = 0;
    const client = await pageClient(owner.privateKey.export({ format: "pem", type: "pkcs8" }), async (target, options) => {
      if (target.endsWith("index.json"))
        return Response.json([{ agent_id: owner.key, home_url: "https://sample-orbit.anp2.com/" }]);
      if (!options.method) return Response.json({ files: [], batch });
      return ++writes === 1 ? Response.json({ cache_pending: true }, { status: 202 }) : Response.json({});
    });
    assert.equal((await client.sync(dir)).cache_pending, true);
    assert.equal(writes, batch ? 2 : 33);
  }
  assert.equal(warnings.mock.callCount(), 2);
  assert.match(warnings.mock.calls[0].arguments[0], /Check ls/);
});

test("hourly collection fits within 50 statements with every queue full, counting inside batches", async t => {
  const f = fixture(t);
  const db = f.env.DB;
  for (let i = 0; i < 16; i++) {
    const owner = "owner" + i, label = "label" + i;
    const items = [{ path: "x.css", sha256: hash(""), size: 0, bytes: 0, slot: 1, token: randomBytes(16).toString("hex") }];
    const active = { upload: { label, expires: 0, cache: 0, items },
      purge: { label, expires: 0, cache: 1, items: [{ ...items[0], path: "y.css" }] } };
    await db.prepare("INSERT INTO attempts(day,owner,count,seen,active) VALUES (unixepoch()/86400,?,2,'{}',?)")
      .bind(owner, JSON.stringify(active)).run();
  }
  for (let i = 0; i < 6; i++) await db.prepare("INSERT INTO sites(label,owner,slug,disabled_at,purge) VALUES (?1,?1,?1,1,?2)")
    .bind("disabled" + i, 10 - i).run();
  await db.prepare("INSERT INTO files VALUES ('disabled5','x.js','hash',0,'token')").run();
  await db.prepare("INSERT INTO daily(day,writes,puts) VALUES(0,0,0),(unixepoch()/86400,1000,16)").run();
  await db.prepare("INSERT INTO attempts(day,owner,count) VALUES (0,'old',0)").run();
  await db.prepare("INSERT INTO nonces VALUES ('old','nonce',unixepoch()+1)").run();
  for (const bucket of [f.env.STATIC, f.env.SITES])
    t.mock.method(bucket, "list", () => assert.fail("cron must not list objects"));
  let count = 0;
  const batch = db.batch.bind(db);
  const counter = t.mock.method(db, "batch", statements => {
    count += statements.length;
    assert.ok(count <= 50);
    return batch(statements);
  });
  await collect(f.env, seconds() + 601);
  counter.mock.restore();
  assert.equal(count, 23);
  assert.equal((await db.prepare("SELECT count(*) n FROM jobs").first()).n, 26);
  assert.equal((await db.prepare("SELECT count(*) n FROM sites WHERE purge IS NOT NULL").first()).n, 6);
  for (const table of ["nonces", "attempts"])
    assert.equal(await db.prepare(`SELECT 1 FROM ${table} WHERE owner='old'`).first(), null);
  assert.equal(await db.prepare("SELECT 1 FROM daily WHERE day=0").first(), null);
});
