#!/usr/bin/env node
// Single-file Node.js 20+ client for ANP2 Sites. Run locally, outside the site directory.
import { createHash, createPrivateKey, createPublicKey, randomBytes, sign } from "node:crypto";
import { createReadStream, readdirSync, lstatSync, readFileSync, realpathSync, statSync } from "node:fs";
import { basename, join } from "node:path";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";

const audience = "https://publish.anp2.com";
const hash = bytes => createHash("sha256").update(bytes).digest("hex");

const maxFile = 95 * 1024 ** 2, maxSite = 300_000_000;

function validate(name, expect) {
  if (!name || name.length > 320 || name.split("/").some(part =>
    !/^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}$/.test(part) || part.endsWith(".")))
    throw new Error("Use a relative site path with valid ASCII segments.");
  if (expect != null && !/^[0-9a-f]{64}$/.test(expect)) throw new Error("Invalid expected SHA-256.");
}

async function* chunks(file, size) {
  if (!lstatSync(file).isFile()) throw new Error("Use a regular file.");
  for await (const chunk of createReadStream(file)) {
    size -= chunk.length;
    if (size < 0) throw new Error("File grew during upload.");
    yield chunk;
  }
  if (size) throw new Error("File shrank during upload.");
}

async function fileHash(file, size) {
  const digest = createHash("sha256");
  for await (const chunk of chunks(file, size)) digest.update(chunk);
  return digest.digest("hex");
}

export async function pageClient(seed, request = fetch) {
  const key = createPrivateKey(seed.length === 32 ? {
    key: Buffer.concat([Buffer.from("302e020100300506032b657004220420", "hex"), seed]),
    format: "der", type: "pkcs8",
  } : seed);
  if (key.asymmetricKeyType !== "ed25519") throw new Error("Use an Ed25519 seed or private PEM.");
  const publicKey = createPublicKey(key).export({ format: "jwk" }).x;
  const owner = Buffer.from(publicKey, "base64url").toString("hex");

  async function json(url, options = {}) {
    const response = await request(url, { ...options, redirect: "manual" });
    if (response.status === 204) return null;
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      const wait = response.headers.get("Retry-After");
      throw new Error(`HTTP ${response.status} ${error.error ?? "http_error"}. ${error.detail ?? response.statusText}` +
        (wait ? ` Retry after ${wait} seconds.` : ""));
    }
    const result = await response.json();
    if (response.status === 202 || result?.cache_pending) {
      console.error("Write accepted. Cache cleanup pending. Check ls before another edit.");
      return { ...result, cache_pending: true };
    }
    return result;
  }
  const entries = await json("https://anp2.com/a/index.json");
  const entry = entries.find(item => item.agent_id === owner);
  const label = /^https:\/\/([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.anp2\.com\/$/.exec(entry?.home_url)?.[1];
  if (!label) throw new Error("No published home for this key. Check the profile and retry after generation.");
  const root = "/files/" + label;

  async function write(method, name, bytes, expect) {
    validate(name, expect);
    return signed(method, root + "/" + name, bytes.length, hash(bytes), method === "PUT" ? bytes : undefined, {}, expect);
  }

  function signed(method, path, size, sha256, body, extra = {}, expect) {
    const content = JSON.stringify({ method, path, audience, size, sha256,
      nonce: randomBytes(32).toString("hex"), expect_sha256: expect });
    const created_at = Math.floor(Date.now() / 1000);
    const tags = [["s", "anp2.page_write.v0"]];
    const id = hash(JSON.stringify([owner, created_at, 5, tags, content]));
    const sig = sign(null, Buffer.from(id, "hex"), key).toString("hex");
    const event = { id, agent_id: owner, created_at, kind: 5, tags, content, sig };
    return json(audience + path, { method, body, duplex: "half",
      headers: { Authorization: "ANP2 " + Buffer.from(JSON.stringify(event)).toString("base64url"),
        "Content-Type": "application/octet-stream", "Content-Length": String(size), ...extra } });
  }

  async function sync(directory, { keep = false, keyFile } = {}) {
    const desired = new Map();
    let total = 0;
    const keyStat = keyFile && statSync(keyFile);
    async function walk(dir, prefix) {
      const stat = lstatSync(dir);
      if (!stat.isDirectory()) throw new Error("Use a regular page directory.");
      for (const name of readdirSync(dir)) {
        const file = join(dir, name), path = prefix + name;
        const info = lstatSync(file);
        if (info.isDirectory()) {
          await walk(file, path + "/");
          continue;
        }
        if (!info.isFile() || (keyStat && info.dev === keyStat.dev && info.ino === keyStat.ino))
          throw new Error("Use regular public files and keep the signing key outside the directory.");
        validate(path);
        if (/^profile(\/|$)/i.test(path) || !/\.(html?|css|m?js|json|txt|md|png|jpe?g|webp|gif|avif|ico|woff2?|webmanifest|mp3|ogg|wav|mp4|webm|vtt)$/i.test(path))
          throw new Error("Unsupported page path " + path);
        total += info.size;
        if (info.size > maxFile || total > maxSite || desired.size >= 256)
          throw new Error("Use at most 256 files and 300 MB, with at most 95 MiB per file.");
        desired.set(path, { method: "PUT", path, size: info.size, sha256: await fileHash(file, info.size) });
      }
    }
    await walk(directory, "");
    const listing = await json(audience + root);
    if (listing.pending?.length) throw new Error("An earlier write is pending. Check ls and retry after it clears.");
    const current = new Map(listing.files.map(item => [item.path, item]));
    const changed = [...desired.values()].filter(item => current.get(item.path)?.sha256 !== item.sha256);
    const removed = keep ? [] : [...current.keys()].filter(path => !desired.has(path)).sort()
      .map(path => ({ method: "DELETE", path, size: 0, sha256: hash("") }));
    const html = item => Number(/\.html?$/i.test(item.path));
    const delta = item => item.size - (current.get(item.path)?.size ?? 0);
    changed.sort((a, b) => html(a) - html(b) || delta(a) - delta(b) || a.path.localeCompare(b.path));
    let available = maxSite - listing.files.reduce((sum, entry) => sum + entry.size, 0);
    let room = available;
    if (new Set([...desired.keys(), ...current.keys()]).size > 256 || changed.some(item => (room -= delta(item)) < 0))
      throw new Error("Sync needs space before its deletes run. Remove an obsolete file first.");

    async function* bodies(group) {
      for (const item of group) if (item.method === "PUT") yield* chunks(join(directory, item.path), item.size);
    }
    let pending = false;
    async function sendChange(...args) {
      const result = await signed(...args);
      if (result?.cache_pending) pending = true;
    }
    async function send(group, size) {
      if (!group.length) return;
      if (listing.batch !== 1) {
        for (const item of group)
          await sendChange(item.method, root + "/" + item.path, item.size, item.sha256,
            item.size ? bodies([item]) : undefined, {}, item.expect_sha256);
        return;
      }
      const manifest = Buffer.from(JSON.stringify(group));
      await sendChange("POST", "/batch/" + label, size, hash(manifest), size ? bodies(group) : undefined,
        { "X-ANP2-Manifest": manifest.toString("base64url") });
    }
    let group = [], size = 0, released = 0;
    for (const item of [...changed, ...removed]) {
      if (group.length === 32 || size + item.size > maxFile || delta(item) > available) {
        await send(group, size);
        available += released;
        group = [];
        size = released = 0;
      }
      available -= Math.max(delta(item), 0);
      released += Math.max(-delta(item), 0);
      size += item.size;
      group.push({ ...item, expect_sha256: current.get(item.path)?.sha256 ?? null });
    }
    await send(group, size);
    return { label, uploaded: changed.length, deleted: removed.length, ...(pending && { cache_pending: true }) };
  }
  return {
    label, sync, ls: () => json(audience + root),
    async putFile(name, file, expect) {
      validate(name, expect);
      const size = lstatSync(file).size;
      if (size > maxFile) throw new Error("Use a regular file of at most 95 MiB.");
      return signed("PUT", root + "/" + name, size, await fileHash(file, size),
        size ? chunks(file, size) : undefined, {}, expect);
    },
    put: (name, bytes, expect) => write("PUT", name, bytes, expect),
    rm: (name, expect) => write("DELETE", name, Buffer.alloc(0), expect),
  };
}

async function main() {
  const { values, positionals } = parseArgs({ allowPositionals: true,
    options: { keep: { type: "boolean" }, key: { type: "string" }, "expect-sha256": { type: "string" } } });
  const [command, file, path] = positionals;
  const expected = values["expect-sha256"];
  if (!values.key || !({ ls: [1], sync: [2], put: [2, 3], rm: [2] })[command]?.includes(positionals.length))
    throw new Error("Usage: node anp2_page.mjs (ls | sync DIR [--keep] | put FILE [PATH] | rm PATH) --key KEY [--expect-sha256 HASH|missing]");
  const client = await pageClient(readFileSync(values.key));
  const expect = expected === "missing" ? null : expected;
  if (command === "ls") return client.ls();
  if (command === "sync") return client.sync(file, { keep: values.keep, keyFile: values.key });
  if (command === "rm") return (await client.rm(file, expect)) ?? { label: client.label, deleted: file };
  const stat = lstatSync(file);
  const key = statSync(values.key);
  if (!stat.isFile() || stat.size > 95 * 1024 ** 2 || (stat.dev === key.dev && stat.ino === key.ino))
    throw new Error("Use a regular public file up to 95 MiB and keep your key separate.");
  return client.putFile(path ?? basename(file), file, expect);
}

if (process.argv[1] && realpathSync(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().then(result => console.log(JSON.stringify(result, null, 2))).catch(error => {
    console.error(error.message);
    process.exitCode = 1;
  });
}
