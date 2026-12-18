import { handle as sites } from "../src/index";
import { collect } from "../src/gc";
import { hex, randomHex, sha256, unhex, utf8 } from "../../tray-worker/src/crypto";

const origin = "https://publish.anp2.com", root = "/files/sample-orbit";
const assert = (ok, message) => { if (!ok) throw new Error(message); };

export default { async test(_, bindings, ctx) {
  const db = bindings.DB;
  const batchSql = statements => db.batch(statements.map(sql => db.prepare(sql)));
  await batchSql(MIGRATIONS);
  const run = sql => db.prepare(sql).run();
  // Exercise 0006 on a database already running the 0005 schema.
  await run("INSERT INTO daily VALUES (0,7000,2000), (1,42,7)");
  const dailyRows = async () => JSON.stringify((await db.prepare("SELECT day,writes,puts FROM daily ORDER BY day").all()).results);
  const attemptKey = async () => (await db.prepare("SELECT name FROM pragma_table_info('attempts') WHERE pk>0 ORDER BY pk").all())
    .results.map(column => column.name).join(",");
  const oldDaily = await dailyRows();
  await run(`INSERT INTO attempts VALUES (1,'upgrade',23,'{"a":99}','{}')`);
  await batchSql(D1_BUDGET);
  await batchSql(OWNER_ATTEMPTS);
  assert(await attemptKey() === "owner,day", "owner-first attempts key");
  const upgrade = await db.prepare("SELECT * FROM attempts").first();
  assert(upgrade.count === 23 && JSON.parse(upgrade.seen).a === 99, "owner counts and replay state");
  await run("DELETE FROM attempts");
  assert(await dailyRows() === oldDaily, "D1 migration must preserve every counter");
  await run("DELETE FROM daily");
  const key = await crypto.subtle.generateKey("Ed25519", true, ["sign", "verify"]);
  const agent_id = hex(new Uint8Array(await crypto.subtle.exportKey("raw", key.publicKey)));
  const foreign = await crypto.subtle.generateKey("Ed25519", true, ["sign", "verify"]);
  const foreignId = hex(new Uint8Array(await crypto.subtle.exportKey("raw", foreign.publicKey)));
  let eligible = true, profile = true;
  globalThis.fetch = async url => Response.json(String(url).includes("purge_cache") ?
    { success: true } : { agent_id: profile ? agent_id : foreignId, eligible, slug: "sample-orbit" });
  globalThis.caches = undefined;
  let rows = 0, reads = 0, trace = [];
  const raw = new WeakMap();
  function record(sql, { meta }) {
    rows += meta.rows_written;
    reads += meta.rows_read;
    trace.push(sql.trim().split(/\s+/).slice(0, 3).join(" ").split("(")[0] + "=" + meta.rows_written + "/" + meta.rows_read);
  }
  const DB = {
    prepare(sql) {
      function wrap(stmt) {
        const entry = {
          bind: (...args) => wrap(stmt.bind(...args)),
          async first() { return (await this.all()).results[0] ?? null; },
          async all() { const result = await stmt.all(); record(sql, result); return result; },
          async run() { const result = await stmt.run(); record(sql, result); return result; },
        };
        raw.set(entry, { stmt, sql });
        return entry;
      }
      return wrap(db.prepare(sql));
    },
    async batch(statements) {
      try {
        const results = await db.batch(statements.map(s => raw.get(s).stmt));
        results.forEach((result, i) => record(raw.get(statements[i]).sql, result));
        return results;
      } catch (e) {
        trace.push("rollback (no meta)");
        throw e;
      }
    },
  };
  let classA = 0, classB = 0, deletes = 0, invocations = 0;
  const handle = (...args) => { invocations++; return sites(...args); };
  const instrument = bucket => ({
    put(...args) { classA++; return bucket.put(...args); },
    list(...args) { classA++; return bucket.list(...args); },
    get(...args) { classB++; return bucket.get(...args); },
    head(...args) { classB++; return bucket.head(...args); },
    delete(keys) { deletes += Array.isArray(keys) ? keys.length : 1; return bucket.delete(keys); },
  });
  const env = { SITES: instrument(bindings.SITES), STATIC: instrument(bindings.STATIC), DB, CF_ZONE_ID: "zone", CF_CACHE_PURGE_TOKEN: "local", ADMIN_KEYS: agent_id };
  async function send(path, method, body, expected, overrides = {}, options = {}) {
    const created_at = Math.floor(Date.now() / 1000) + (options.offset ?? 0);
    const tags = [["s", "anp2.page_write.v0"]];
    const content = JSON.stringify({ method, path, audience: origin, nonce: randomHex(32),
      sha256: options.digest ?? await sha256(body), size: options.size ?? body.length, ...overrides });
    const signer = options.foreign ? foreignId : agent_id;
    const id = await sha256(utf8(JSON.stringify([signer, created_at, 5, tags, content])));
    const sig = hex(new Uint8Array(await crypto.subtle.sign("Ed25519", options.foreign ? foreign.privateKey : key.privateKey, unhex(id))));
    const encoded = btoa(JSON.stringify({ id, sig, agent_id: signer, created_at, kind: 5, tags, content }))
      .replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
    const headers = { Authorization: "ANP2 " + encoded, "Content-Length": String(options.size ?? body.length), ...options.headers };
    const response = await handle(new Request(origin + path, { method, headers,
      signal: options.signal, body: options.omitBody ? null : options.size || body.length ? body : null }), env, ctx);
    const result = await response.text();
    assert(response.ok ? expected === response.status : JSON.parse(result).error === expected,
      path + " expected " + expected + ", got " + response.status + " " + result);
  }
  const put = (name, expected = 200, overrides, options) =>
    send(root + "/" + name, "PUT", utf8("test"), expected, overrides, options);
  async function measure(label, action) {
    rows = reads = classA = classB = deletes = invocations = 0;
    trace = [];
    await action();
    console.log(label + " " + rows + "/" + reads + " A/B=" + classA + "/" + classB + " calls=" + invocations + " deleted=" + deletes + " | " + trace.join(", "));
  }
  const nonce = randomHex(32);
  await measure("first binding + asset", () => put("first.css"));
  await measure("asset create", () => put("x.css", 200, { nonce }));
  assert(rows === 6 && classA === 1 && !classB, "single new asset cost");
  await measure("replay", () => put("x.css", "authorization_replayed", { nonce }));
  await measure("asset overwrite", () => put("x.css"));
  await measure("HTML create", () => put("x.html"));
  await measure("HTML overwrite", () => put("x.html"));
  const ls = async () => {
    const reply = await handle(new Request(origin + root), env, ctx);
    assert(reply.ok && (await reply.json()).files.length === 3, "listing");
  };
  const html = utf8('<body><link rel="stylesheet" href="./x.css?v=2#anchor"></body>');
  await send(root + "/x.html", "PUT", html, 200);
  const view = async () => {
    const page = await handle(new Request("https://sample-orbit.anp2.com/x.html"), env, ctx);
    const body = await page.text();
    const match = body.match(/https:\/\/static\.anp2\.com\/sample-orbit\/x\.css\?v=2#anchor/);
    assert(page.ok && match && body.includes("Site publisher"), "committed URL and strip " + body);
    return match[0];
  };
  const cache = new Map();
  globalThis.caches = { async open() { return {
    async match(key) { return cache.get(key.url)?.clone(); },
    async put(key, response) { cache.set(key.url, response); },
  }; } };
  let first;
  await measure("HTML cold view", async () => { first = await view(); });
  assert(invocations === 1 && !rows && !classA && classB === 1, "one document GET");
  await measure("direct stylesheet (origin)", async () => {
    const target = new URL(first);
    assert(target.host === "static.anp2.com", "bypass the page Worker");
    assert(await (await env.STATIC.get(target.pathname.slice(1))).text() === "test", "stylesheet bytes");
  });
  assert(!invocations && !reads && !rows && !classA && classB === 1, "direct asset bypass");
  await measure("HTML warm view", async () => { assert(await view() === first, "warm HTML"); });
  assert(invocations === 1 && !rows && !classA && !classB, "cached document and asset paths");
  await put("x.css");
  let second;
  await measure("HTML after asset edit", async () => { second = await view(); });
  globalThis.caches = undefined;
  assert(first === second && await env.STATIC.head("sample-orbit/x.css"), "same URL after asset edit");
  await send(root + "/x.html", "PUT", utf8("test"), 200);
  await measure("listing", ls);
  const baseline = reads;
  await run(`WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<1000)
    INSERT INTO attempts(day,owner,count) SELECT 0,printf('zzidle%04d',i),1 FROM n`);
  await measure("listing +1000", ls);
  assert(reads <= baseline + 1, "pending listing must use owner index");
  await measure("HTML overwrite +1000", () => put("x.html"));
  assert(rows === 5 && reads < 100, "indexed HTML edit");
  await measure("asset overwrite +1000", () => put("x.css"));
  assert(rows === 6 && reads < 100, "indexed asset edit");
  await measure("retention +1000", () => collect(env));
  assert(rows === 101, "bounded attempts retention");
  await run("DELETE FROM attempts WHERE day=0");
  // Hold one replacement open to exercise independent accounting on another.
  const storage = env.STATIC;
  let unblock, entered;
  const gate = new Promise(resolve => { unblock = resolve; });
  const ready = new Promise(resolve => { entered = resolve; });
  env.STATIC = {
    async put(...args) { entered(); await gate; return storage.put(...args); },
    head: key => storage.head(key),
  };
  const held = put("first.css");
  await ready;
  env.STATIC = storage;
  try {
    const debit = async () => (await db.prepare("SELECT writes FROM daily").first()).writes;
    const before = await debit();
    await measure("concurrent asset overwrite", () => put("x.css"));
    assert(rows === 6 && await debit() - before === rows, "concurrent replacement");
  } finally {
    unblock();
    await held;
  }
  await measure("missing precondition", () => put("x.css", "version_conflict", { expect_sha256: null }));
  await measure("digest precondition", () => put("x.css", "version_conflict", { expect_sha256: randomHex(32) }));
  await measure("asset delete", () => send(root + "/x.css", "DELETE", utf8(""), 204));
  assert(deletes === 1 && !classA && !classB, "physical asset delete");
  await measure("HTML delete", () => send(root + "/x.html", "DELETE", utf8(""), 204));
  assert(deletes === 1 && !classA && !classB, "physical HTML delete");
  await measure("missing delete", () => send(root + "/missing.css", "DELETE", utf8(""), 204));
  await measure("bad path", () => put("x.svg", "invalid_path"));
  await measure("bad auth", () => put("x.css", "invalid_authorization", { audience: "other" }));
  await measure("missing auth", () => put("x.css", "authorization_required", {}, { headers: { Authorization: "" } }));
  await measure("stale", () => put("x.css", "stale_signature", {}, { offset: -125 }));
  await measure("origin", () => put("x.css", "invalid_origin", {}, { headers: { Origin: "https://other.test" } }));
  await measure("query", () => put("x.css?x", "invalid_query"));
  await measure("wrong owner", () => send(root + "/x.css", "PUT", utf8("test"), "owner_mismatch", {}, { foreign: true }));
  await measure("reserved", () => send("/files/velnook/x.css", "PUT", utf8("test"), "not_found"));
  env.ACCOUNTS = { limit: async () => ({ success: false }) };
  await measure("rate", () => put("x.css", "rate_limited"));
  delete env.ACCOUNTS;
  env.STOP = "1";
  await measure("STOP", () => put("x.css", "publishing_stopped"));
  delete env.STOP;
  await measure("missing body", () => put("x.css", "incomplete_body", {}, { omitBody: true }));
  await measure("length", () => put("x.css", "file_length", { size: 5 }));
  await measure("oversize", () => put("x.css", "file_too_large", { size: 99614721 }));
  await measure("bad digest", () => put("x.css", "hash_mismatch", { sha256: randomHex(32) }));
  profile = false;
  await measure("profile", () => put("x.css", "profile_required"));
  profile = true;
  eligible = false;
  await measure("eligibility", () => put("x.css", "not_eligible"));
  await batchSql(EARLY_ICONS);
  await batchSql(EARLY_COVERS);
  const writesToday = async () => (await db.prepare("SELECT writes FROM daily WHERE day=unixepoch()/86400").first()).writes;
  const png = unhex("89504e470d0a1a0a");
  for (const slot of ["icon", "cover"]) {
    const before = await writesToday();
    const path = `${root}/${slot}.png`;
    await measure(`early ${slot}`, () => send(path, "PUT", png, 200));
    assert(rows === 8 && classA === 1 && await writesToday() - before === rows, `early ${slot} write and budget cost`);
    await measure(`early ${slot} cooldown`, () => send(path, "DELETE", utf8(""), "rate_limited"));
    assert(!rows && !deletes, "cooldown leaves storage unchanged");
  }
  eligible = true;
  await send(root + "/icon.png", "DELETE", utf8(""), 204);
  await send(root + "/cover.png", "DELETE", utf8(""), 204);
  for (const [error, before, after] of [
    ["publishing_stopped", "INSERT INTO settings VALUES ('STOP','1')", "DELETE FROM settings"],
    ["pilot_owner_required", "INSERT INTO settings VALUES ('PILOT_OWNERS','')", "DELETE FROM settings"],
    ["key_quota", "UPDATE attempts SET count=300", "UPDATE attempts SET count=1"],
    ["d1_budget", "UPDATE daily SET writes=71000", "UPDATE daily SET writes=200"],
    ["r2_budget", "UPDATE daily SET puts=2000", "UPDATE daily SET puts=10"],
    ["storage_full", "UPDATE inventory SET bytes=5000000000", "UPDATE inventory SET bytes=4"],
    ["site_quota", "UPDATE files SET size=300000000", "UPDATE files SET size=4"],
    ["site_disabled", "UPDATE sites SET disabled_at=1", "UPDATE sites SET disabled_at=NULL"],
  ]) {
    await run(before);
    await measure(error, () => put("x.css", error));
    await run(after);
  }
  const bucket = env.STATIC;
  env.STATIC = { ...bucket, async put(...args) { await bucket.put(...args); throw new Error("simulated lost response"); } };
  await measure("uncertain", () => put("x.css", "storage_error"));
  env.STATIC = bucket;
  await measure("busy", () => put("x.css", "file_busy"));
  const sweep = () => collect(env, Math.floor(Date.now()/1000) + 601);
  await measure("confirm lost PUT", sweep);
  assert(!classA && classB === 1 && !deletes, "recovery reads metadata");
  env.STATIC = { ...bucket, async delete(key) { await bucket.delete(key); throw new Error("simulated lost response"); } };
  await measure("lost DELETE", () => send(root + "/x.css", "DELETE", utf8(""), "storage_error"));
  env.STATIC = bucket;
  await measure("confirm lost DELETE", sweep);
  assert(!classA && classB === 1 && !deletes, "recovery observes absence");
  const abort = new AbortController();
  abort.abort();
  await measure("interrupted", () => put("abandoned.css", "upload_interrupted", {}, { signal: abort.signal }));
  await measure("release absent PUT", sweep);
  assert(!classA && classB === 1 && !deletes, "recovery releases absent PUT with one read");
  assert(await bucket.head("sample-orbit/abandoned.css") === null, "absent object stays absent");
  await measure("clean GC", sweep);
  await put("last.html");
  await measure("moderate + purge", () => send("/moderate/sample-orbit", "POST", utf8(""), 200, { reason: "test" }));
  assert(classA === 2 && !classB && deletes === 2, "one listing per bucket, two physical deletes");
  assert(!await bucket.head("sample-orbit/first.css") && !await env.SITES.head("sample-orbit/last.html"), "prefixes cleared");
  await run("UPDATE sites SET disabled_at=NULL");
  // Generate and hash a 90 MiB stream with bounded memory in workerd.
  const block = new Uint8Array(1024 ** 2).fill(118);
  function video() {
    let remaining = 90;
    return new ReadableStream({ pull(controller) {
      controller.enqueue(block);
      if (!--remaining) controller.close();
    } });
  }
  const hasher = new crypto.DigestStream("SHA-256");
  await video().pipeTo(hasher);
  const digest = hex(new Uint8Array(await hasher.digest));
  await measure("90 MiB", () => send(root + "/video.mp4", "PUT", video(), 200, {},
    { digest, size: 90 * block.length }));
  assert(rows === 6, "large upload cost");
  await measure("static range (origin)", async () => {
    const tail = await bucket.get("sample-orbit/video.mp4", { range: { suffix: 4 } });
    assert(await new Response(tail.body).text() === "vvvv", "R2 byte range");
  });
  assert(!invocations && !reads && !rows && !classA && classB === 1, "direct R2 origin cost");

  const videoManifest = JSON.stringify([{ method: "PUT", path: "video.mp4", size: 90 * block.length,
    sha256: digest, expect_sha256: digest }]);
  await measure("90 MiB batch overwrite", async () => send("/batch/sample-orbit", "POST", video(), 200, {},
    { digest: await sha256(utf8(videoManifest)), size: 90 * block.length, headers: {
      "X-ANP2-Manifest": btoa(videoManifest).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, ""),
    } }));
  assert(rows === 6, "large batch cost");
  await bucket.delete("sample-orbit/video.mp4");
  for (const count of [1, 10, 50, 256]) {
    const previous = (await bucket.list({ prefix: "sample-orbit/sync" })).objects.map(o => o.key);
    if (previous.length) await bucket.delete(previous);
    await run("DELETE FROM files");
    await run("DELETE FROM daily");
    await run("DELETE FROM attempts");
    await run("UPDATE inventory SET bytes=10000000");
    await measure("sync " + count, async () => {
      for (let i = 0; i < count; i += 32) {
        const n = Math.min(count - i, 32);
        const digest = await sha256(utf8("test"));
        const manifest = JSON.stringify(Array.from({ length: n }, (_, j) => ({
          method: "PUT", path: "sync" + (i+j) + ".css", sha256: digest, size: 4, expect_sha256: null,
        })));
        const encoded = btoa(manifest).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
        await send("/batch/sample-orbit", "POST", utf8("test".repeat(n)), 200,
          { sha256: await sha256(utf8(manifest)) }, { headers: { "X-ANP2-Manifest": encoded } });
      }
    });
    const daily = await db.prepare("SELECT writes,puts FROM daily").first();
    assert(classA === count && !classB && daily.writes === rows && daily.puts === count, JSON.stringify(daily));
    if (count === 256) assert(rows === 296, "256-file sync cost");
    assert((await db.prepare("SELECT bytes FROM inventory").first()).bytes === 10000000 + count * 4, "inventory");
    assert((await db.prepare("SELECT count(*) AS n FROM files").first()).n === count, "sync listing");
  }
  await run("INSERT INTO attempts(day,owner,count) VALUES (0,'old',1)");
  await run("UPDATE nonces SET expires=0");
  await run("INSERT INTO daily(day,writes,puts) VALUES (0,0,0)");
  await measure("retention GC", () => collect(env));
  assert(rows === 6, "retention cleanup");
  await run("UPDATE daily SET writes=77600");
  await run("INSERT INTO daily(day,writes,puts) VALUES (1,42,7)");
  await run("UPDATE sites SET purge=1");
  assert(await batchSql(ROLLBACK_OWNER_ATTEMPTS).then(() => false, () => true), "rollback guard for unfinished takedown");
  await run("UPDATE sites SET purge=NULL");
  const ownerState = async () => JSON.stringify(await db.prepare("SELECT day,owner,count,seen,active FROM attempts").first());
  const beforeRollback = await ownerState();
  await batchSql(ROLLBACK_OWNER_ATTEMPTS);
  assert(await attemptKey() === "day,owner", "rollback restores attempts key");
  assert(await ownerState() === beforeRollback, "rollback preserves replay state");
  await batchSql(ROLLBACK_D1_BUDGET);
  const { results: counters } = await db.prepare("SELECT writes,puts FROM daily ORDER BY day").all();
  assert(counters.length === 2 && counters[0].writes === 42 && counters[0].puts === 7
    && counters[1].writes === 7000 && counters[1].puts === 256, "rollback preserves exhausted state and PUT counts");
  const overCap = await run("UPDATE daily SET writes=7001 WHERE day=1").then(() => false, () => true);
  assert(overCap, "rollback restores the old total cap");
  await run("UPDATE daily SET writes=6396 WHERE day>1");
  const refusedAdmission = await run(`INSERT INTO admission SELECT 'sample-orbit','${agent_id}','sample-orbit',
    1,'${randomHex(32)}',unixepoch(),'test','[{"listed":1,"bytes":0,"delta":0}]',0`)
    .then(() => false, error => String(error).includes("writes <= 7000"));
  assert(refusedAdmission, "rollback restores the old publishing cap");
  const rollback = () => batchSql(ROLLBACK);
  const refused = await rollback().then(() => false, () => true);
  assert(refused, "rollback must refuse unexpired authorizations");
  await run("UPDATE attempts SET seen='{}'");
  await rollback();
  assert((await db.prepare("SELECT count FROM attempts").first()).count === 256, "rollback key count");
  assert((await db.prepare("SELECT count(*) n FROM files").first()).n === 256, "rollback files");
}};
