import { createHash, generateKeyPairSync, randomBytes, sign } from "node:crypto";
import { spawn } from "node:child_process";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import { readdirSync } from "node:fs";
import { once } from "node:events";
import assert from "node:assert/strict";
import worker from "../dist/index.js";
import { limits } from "../dist/config.js";

globalThis.FixedLengthStream ??= class {};
globalThis.caches ??= {};

const path = relative => fileURLToPath(new URL(relative, import.meta.url));
export const hash = bytes => createHash("sha256").update(bytes).digest("hex");
export const now = () => Math.floor(Date.now() / 1000);
export const token = "12".repeat(32);
export const nonce = "34".repeat(32);
export const commitment = keys => hash([...keys].sort().join("\n") + "\n" + nonce);
export const bearer = (value = token) => ({ Authorization: "Bearer " + value });

export function identity() {
  const pair = generateKeyPairSync("ed25519");
  const key = pair.publicKey.export({ format: "der", type: "spki" }).subarray(-32).toString("hex");
  return { key, privateKey: pair.privateKey };
}

export function bound(path, method, content, headers = {}) {
  const url = new URL(path, "https://tray.anp2.com");
  const source = new Headers(headers);
  return { ...content, nonce: randomBytes(32).toString("hex"), request: {
    method, audience: url.origin, path: url.pathname, query: url.search,
    range: source.get("Range"), session: source.get("X-Tray-Session"), session_request: source.get("X-Tray-Session-Request"),
  } };
}

export function event(identity, type, content, target, at = now(), kind = 5, tags = []) {
  const fullTags = [...tags];
  if (kind === 5) fullTags.push(["s", "anp2.tray" + (type ? "_" + type : "") + ".v0"]);
  if (target) fullTags.push(["e", target]);
  if (kind === 5 && ["receipt", "decline", "revoke", "moderate"].includes(type) && !content.request)
    content = bound(`/api/trays/${target}/${type}`, "POST", content);
  const encoded = JSON.stringify(content);
  const id = hash(JSON.stringify([identity.key, at, kind, fullTags, encoded]));
  return { id, agent_id: identity.key, created_at: at, kind, tags: fullTags, content: encoded,
    sig: sign(null, Buffer.from(id, "hex"), identity.privateKey).toString("hex") };
}

export function signed(identity, type, target, content, at, options = {}) {
  const path = options.path ?? (type === "place" ? "/api/trays" :
    content.scope === "owner" ? `/api/trays/${target}/owner` : `/t/${target}/0`);
  const method = options.method ?? (type === "place" ? "POST" : "GET");
  const signed = event(identity, type, target && !content.request ? bound(path, method, content, options.headers) : content, target, at);
  return { Authorization: "ANP2 " + Buffer.from(JSON.stringify(signed)).toString("base64url") };
}

export function spec(name, chunks, settings = {}) {
  const hashes = chunks.map(hash);
  return {
    name, type: "text/plain", size: chunks.reduce((total, bytes) => total + bytes.length, 0),
    chunk_size: Math.max(1, chunks[0].length), chunks: hashes,
    root: hash(Buffer.concat(hashes.map(value => Buffer.from(value, "hex")))),
    expires_at: now() + 2 * limits.min_expiry_seconds, ...settings,
  };
}

class Db {
  constructor() {
    const migrations = readdirSync(path("../migrations")).filter(name => name.endsWith(".sql")).sort();
    this.child = spawn("python3", [path("sqlite.py"), ...migrations.map(name => path("../migrations/" + name))], {
      stdio: ["pipe", "pipe", "inherit"],
    });
    this.pending = [];
    this.calls = 0;
    createInterface({ input: this.child.stdout }).on("line", line => {
      const { resolve, reject } = this.pending.shift();
      const result = JSON.parse(line);
      if (result.error) reject(new Error(result.error)); else resolve(result.results);
    });
  }
  prepare(sql) {
    const db = this;
    return {
      sql, args: [],
      bind(...args) { return { ...this, args }; },
      async all() { return (await db.batch([this]))[0]; },
      async first() { return (await this.all()).results[0] ?? null; },
      run() { return this.all(); },
    };
  }
  batch(statements) {
    this.calls++;
    return new Promise((resolve, reject) => {
      this.pending.push({ resolve, reject });
      this.child.stdin.write(JSON.stringify(statements.map(({ sql, args }) => [sql, args])) + "\n");
    });
  }
  async close() {
    this.child.stdin.end();
    await once(this.child, "exit");
  }
}

class R2 {
  objects = new Map();
  writes = [];
  deletes = [];
  async put(key, stream, options) {
    this.writes.push({ key, sha256: options.sha256 });
    const bytes = stream instanceof Uint8Array ? Buffer.from(stream) : Buffer.from(await new Response(stream).arrayBuffer());
    if (hash(bytes) !== options.sha256) throw new Error("BadDigest (10037)");
    this.objects.set(key, bytes);
  }
  async get(key, options) {
    if (!this.objects.has(key)) return null;
    const full = this.objects.get(key);
    const { offset, length } = options?.range ?? { offset: 0, length: full.length };
    return { body: new Response(full.subarray(offset, offset + length)).body };
  }
  async head(key) { return this.objects.has(key) ? { key } : null; }
  async delete(keys) {
    this.deletes.push(...keys);
    for (const key of keys) this.objects.delete(key);
  }
}

export function setup(t) {
  const DB = new Db();
  const TRAY = new R2();
  const allow = { async limit() { return { success: true }; } };
  const env = { DB, TRAY, PERIMETER: { ...allow }, ACCOUNTS: { ...allow }, PASSPHRASE_PEPPER: "test-pepper".repeat(4) };
  const events = new Map();
  const profiles = new Map();
  const taskEvaluation = new Map();
  const calls = [];
  const deferred = [];
  const clock = now();
  let current = clock;
  t.mock.method(Date, "now", () => current * 1000);
  const cacheEntries = new Map();
  const savedCache = globalThis.caches.default;
  globalThis.caches.default = {
    async match(key) {
      const item = cacheEntries.get(key.url);
      return item && item.expires > now() ? item.response.clone() : undefined;
    },
    async put(key, response) {
      const ttl = Number(/^max-age=(\d+)$/.exec(response.headers.get("Cache-Control"))?.[1]);
      assert.ok(ttl > 0 && ttl <= 300);
      cacheEntries.set(key.url, { response, expires: now() + ttl });
    },
  };
  t.after(() => { globalThis.caches.default = savedCache; });
  t.after(() => DB.close());
  t.mock.method(globalThis, "fetch", async (input, init) => {
    const url = new URL(input);
    assert.equal(url.origin, "https://anp2.com");
    calls.push(url);
    const [, , route, id] = url.pathname.split("/");
    const author = url.searchParams.get("authors");
    if (route === "events" && init?.method === "POST") {
      const envelope = JSON.parse(init.body);
      if (env.rejectTombstones?.has(JSON.parse(envelope.content).manifest_id))
        return Response.json({}, { status: 503 });
      events.set(envelope.id, envelope);
      if (env.loseRelayResult) throw new Error("Relay response lost after publish");
      return Response.json({ id: envelope.id, accepted: true });
    }
    if (route === "events" && id) return Response.json(events.get(id) ?? {}, { status: events.has(id) ? 200 : 404 });
    if (route === "task") return Response.json(taskEvaluation.get(url.searchParams.get("verdict_id")) ??
      { task_id: id, verdict_id: url.searchParams.get("verdict_id"), qualifies: false });
    if (route === "agents" && url.pathname.endsWith("/tray-tier")) {
      const profile = profiles.get(id) ?? {};
      if (profile.tierFailure) return Response.json({}, { status: 502 });
      return Response.json({ agent_id: id, tier: profile.passed ? 1 : 0 });
    }
    if (route === "agents" && url.pathname.endsWith("/tray-eligibility")) {
      const profile = profiles.get(id) ?? {};
      const eligible = !profile.backdated && (profile.first_seen ?? clock - 86401) <= clock - 86400 &&
        (profile.posts ?? 3) >= 3;
      return Response.json({ agent_id: id, eligible, name: "Placer <>" });
    }
    if (route === "agents") {
      const profile = profiles.get(id) ?? {};
      return Response.json({ agent_id: id, first_seen: clock - 86401, name: "Placer <>", ...profile });
    }
    if (route === "events") {
      const settings = profiles.get(author) ?? {};
      const old = !url.searchParams.has("kinds") && Number(url.searchParams.get("published_until")) <= clock - 86400;
      const count = old ? (settings.backdated ? 0 : 1) :
        url.searchParams.get("kinds") === "1,2" ? settings.posts ?? 3 : 0;
      return Response.json(Array.from({ length: count }, (_, idx) => ({
        id: hash(String(idx)), agent_id: author, kind: 1, created_at: clock - 86401,
      })));
    }
    if (route === "home") {
      const author = url.searchParams.get("agent_id");
      return Response.json({ agent_id: author,
        your_account: { verified_provider_tasks: profiles.get(author)?.passed ? 1 : 0 } });
    }
    throw new Error("Unexpected relay route " + url.pathname);
  });
  t.mock.method(globalThis, "FixedLengthStream", class {
    constructor(length) {
      let count = 0;
      const stream = new TransformStream({
        transform(chunk, controller) {
          count += chunk.length;
          if (count > length) throw new Error("FixedLengthStream overflow");
          controller.enqueue(chunk);
        },
        flush() { if (count !== length) throw new Error("FixedLengthStream underflow"); },
      });
      this.readable = stream.readable;
      this.writable = stream.writable;
    }
  }, { getter: false });

  async function call(pathname, { method = "GET", headers, body, bytes, ip = "192.0.2.1" } = {}) {
    const header = new Headers(headers);
    header.set("CF-Connecting-IP", ip);
    if (body !== undefined) {
      header.set("Content-Type", "application/json");
      bytes = JSON.stringify(body);
    }
    if (bytes !== undefined && !header.has("Content-Length"))
      header.set("Content-Length", String(Buffer.byteLength(bytes)));
    return worker.fetch(new Request("https://tray.anp2.com" + pathname, {
      method, headers: header, body: bytes,
    }), env, { waitUntil: promise => deferred.push(promise) });
  }

  async function flush() {
    while (deferred.length) await Promise.all(deferred.splice(0));
  }

  async function place(owner, manifest, body = {}, target) {
    const signedManifest = event(owner, "", manifest);
    events.set(signedManifest.id, signedManifest);
    const uploadToken = body.upload_token ?? token;
    const auth = signed(owner, "place", signedManifest.id, {
      upload_token_hash: hash(uploadToken), ...(target ? { request_id: target } : {}),
    });
    const response = await call("/api/trays", {
      method: "POST", headers: auth, body: { manifest_id: signedManifest.id, upload_token: uploadToken, ...body },
    });
    return { id: signedManifest.id, response };
  }

  async function put(id, file, idx, bytes, digest = hash(bytes), fileIndex = 0, uploadToken = token) {
    return call(`/api/trays/${id}/files/${fileIndex}/chunks/${idx}`, {
      method: "PUT", body: undefined, bytes, headers: { ...bearer(uploadToken), "X-Chunk-Sha256": digest ?? file.chunks[idx] },
    });
  }

  const complete = (id, idx = 0) => call(`/api/trays/${id}/files/${idx}/complete`, { method: "POST", headers: bearer() });
  const publicState = async id => (await call("/api/trays/" + id)).json();
  const ownerState = async (id, owner) => (await call(`/api/trays/${id}/owner`, {
    headers: signed(owner, "fetch", id, { scope: "owner" }),
  })).json();
  return { env, events, cacheEntries, profiles, taskEvaluation, calls, call, flush, place, put, complete, publicState, ownerState, clock, advance: seconds => { current += seconds; } };
}

export async function expectStatus(response, status, code) {
  assert.equal(response.status, status, response.status !== status ? await response.text() : undefined);
  if (code) {
    const body = await response.json();
    assert.equal(body.error, code);
    assert.ok(body.detail.trim(), code);
    assert.equal(body.message, body.detail);
    if ([413, 429, 507].includes(status) || code === "request_limit")
      assert.match(body.detail, /\d/, code);
    return body.detail;
  }
}
