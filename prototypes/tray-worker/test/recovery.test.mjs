import assert from "node:assert/strict";
import { test } from "node:test";
import worker from "../dist/index.js";
import { DAY, HOUR, ioLease, limits } from "../dist/config.js";
import { inspectPrefix } from "../dist/file-types.js";
import { lookupEligibility } from "../dist/relay.js";
import { chunkKey, claimChunk, getFile } from "../dist/store.js";
import { bearer, bound, commitment, event, expectStatus, hash, identity, nonce, now, setup, signed, spec, token } from "./harness.mjs";

const bytes = Buffer.from("Valid file contents\n");
const initial = Buffer.alloc(256 * 1024, "a");
const file = (chunks = [bytes], settings) => spec("notes.txt", chunks, settings);
const manifest = (files = [file()], fields = {}) => ({ title: "Recovery test", mode: "public", files, ...fields });
const scheduled = h => worker.scheduled({ scheduledTime: Date.now() }, h.env);
function elapsedCpu(start) {
  const used = process.cpuUsage(start);
  return (used.user + used.system) / 1000;
}
const mutate = (h, id, type, signer, body = {}) => {
  const proof = event(signer, type, body, id);
  return h.call(`/api/trays/${id}/${type}`, { method: "POST", body: { event: proof } });
};
const renewUpload = async (h, id, owner) => {
  const path = `/api/trays/${id}/renew`;
  const method = "POST";
  const headers = signed(owner, "renew", id, { upload_token_hash: hash(token) }, undefined, { path, method });
  await expectStatus(await h.call(path, { method, headers, body: { upload_token: token } }), 200);
};

async function placed(h, owner, options = {}) {
  const chunks = options.chunks ?? [bytes];
  const descriptor = manifest([file(chunks, options.file)], options.manifest);
  const { id, response } = await h.place(owner, descriptor, options.body);
  await expectStatus(response, 201);
  if (options.upload !== false) {
    for (const [index, chunk] of chunks.entries()) await expectStatus(await h.put(id, descriptor.files[0], index, chunk), 200);
    await expectStatus(await h.complete(id), 200);
  }
  return { id, file: descriptor.files[0], plan: await response.json() };
}

test("a failed first read rolls back the only pickup for public and passphrase files", async t => {
  const h = setup(t);
  const get = h.env.TRAY.get.bind(h.env.TRAY);
  for (const mode of ["public", "passphrase"]) {
    const owner = identity();
    const { id, plan } = await placed(h, owner, { manifest: { mode, max_pickups: 1 } });
    const headers = mode === "passphrase" ? { Authorization: "Passphrase " + Buffer.from(plan.passphrase).toString("base64url") } : {};
    const path = `/t/${id}/0`;
    t.mock.method(h.env.TRAY, "get", async () => ({
      body: new ReadableStream({ start(controller) { controller.error(new Error("injected first read")); } }),
    }));
    await expectStatus(await h.call(path, { headers }), 502, "storage_error");
    assert.equal((await h.ownerState(id, owner)).files[0].pickup_count, 0);
    assert.equal((await h.publicState(id)).files[0].state, "available");
    t.mock.method(h.env.TRAY, "get", get);
    const result = await h.call(path, { headers: { ...headers, Range: "bytes=0-2" } });
    assert.equal(await result.text(), "Val");
    const session = result.headers.get("X-Tray-Session");
    assert.equal(await (await h.call(path, { headers: { "X-Tray-Session": session, Range: "bytes=3-" } })).text(), bytes.subarray(3).toString());
    await expectStatus(await h.call(path, { headers }), 410);
    await h.flush();
  }
});

test("a capped 40-chunk pickup resumes after a later storage failure and supports suffix ranges", async t => {
  const h = setup(t);
  const owner = identity();
  const chunks = [...Array(39).fill(initial), bytes];
  const { id } = await placed(h, owner, { chunks, manifest: { max_pickups: 1 } });
  const path = `/t/${id}/0`;
  const get = h.env.TRAY.get.bind(h.env.TRAY);
  const fault = t.mock.method(h.env.TRAY, "get", (key, options) => {
    if (key.includes("/18/")) return { body: new ReadableStream({
      start(controller) { controller.error(new Error("injected later read")); },
    }) };
    return get(key, options);
  });
  const failed = await h.call(path);
  const session = failed.headers.get("X-Tray-Session");
  await assert.rejects(failed.arrayBuffer());
  await h.flush();
  fault.mock.restore();
  const restored = await h.call(path, { headers: { "X-Tray-Session": session, Range: "bytes=1-" } });
  assert.equal(restored.status, 206);
  assert.equal(hash(Buffer.from(await restored.arrayBuffer())), hash(Buffer.concat(chunks).subarray(1)));
  assert.equal((await h.ownerState(id, owner)).files[0].pickup_count, 1);
  const suffix = await h.call(path, { headers: { "X-Tray-Session": session, Range: "bytes=-4" } });
  assert.equal(await suffix.text(), bytes.subarray(-4).toString());
  await h.flush();
});

test("revocation denies the next request while an open response can finish after cron deletion", async t => {
  const h = setup(t);
  const owner = identity();
  const { id } = await placed(h, owner, { chunks: [initial, bytes], manifest: { max_pickups: 1 } });
  const path = `/t/${id}/0`;
  const response = await h.call(path);
  const session = response.headers.get("X-Tray-Session");
  await expectStatus(await mutate(h, id, "revoke", owner), 200);
  await expectStatus(await h.call(path, { headers: { "X-Tray-Session": session } }), 410, "file_closed");
  await scheduled(h);
  assert.equal(h.env.TRAY.objects.size, 0);
  assert.deepEqual(Buffer.from(await response.arrayBuffer()), Buffer.concat([initial, bytes]));
  await h.flush();
});

test("late finalized writes are fenced on revoke and cannot release storage before cleanup", async t => {
  const h = setup(t);
  const owner = identity();
  const { id, file } = await placed(h, owner, { upload: false });
  const put = h.env.TRAY.put.bind(h.env.TRAY);
  let started, release;
  const staged = new Promise(resolve => { started = resolve; });
  const wait = new Promise(resolve => { release = resolve; });
  t.mock.method(h.env.TRAY, "put", async (key, stream, options) => {
    const data = new Uint8Array(await new Response(stream).arrayBuffer());
    started();
    await wait;
    return put(key, data, options);
  });
  const pending = h.put(id, file, 0, bytes);
  await staged;
  await expectStatus(await mutate(h, id, "revoke", owner), 200);
  h.advance(ioLease + 1);
  await scheduled(h);
  await h.flush();
  assert.equal((await getFile(h.env.DB, id, 0)).released, 0);
  release();
  await expectStatus(await pending, 409, "write_lost");
  await scheduled(h);
  await h.flush();
  assert.equal(h.env.TRAY.objects.size, 0);
  assert.equal((await getFile(h.env.DB, id, 0)).released, 1);
  assert.equal((await h.env.DB.prepare("SELECT bytes FROM daily_upload").first()).bytes, 0);
});

test("an abandoned reservation refunds its original UTC day exactly once", async t => {
  const h = setup(t);
  h.advance(DAY - (h.clock % DAY) - 60);
  const at = Math.floor(Date.now() / 1000);
  const owner = identity();
  const { id, file } = await placed(h, owner, { upload: false, file: { expires_at: at + 3 * DAY } });
  assert.ok(await claimChunk(h.env.DB, await getFile(h.env.DB, id, 0), 0, at));
  h.advance(ioLease + 1);
  await expectStatus(await h.put(id, file, 0, bytes), 409, "chunk_busy");
  h.advance(2 * DAY);
  await scheduled(h);
  await renewUpload(h, id, owner);
  await expectStatus(await h.put(id, file, 0, bytes), 200);
  const { results } = await h.env.DB.prepare("SELECT bytes FROM daily_upload ORDER BY day").all();
  assert.deepEqual(results.map(item => item.bytes), [0, bytes.length]);
  assert.equal(h.env.TRAY.objects.size, 1);
});

test("a superseded writer cannot finalize or delete the winning generation", async t => {
  const h = setup(t);
  const owner = identity();
  const { id, file } = await placed(h, owner, { upload: false });
  let started, release, first = true;
  const staged = new Promise(resolve => { started = resolve; });
  const wait = new Promise(resolve => { release = resolve; });
  const put = h.env.TRAY.put.bind(h.env.TRAY);
  t.mock.method(h.env.TRAY, "put", async (key, stream, options) => {
    if (first) {
      first = false;
      const data = new Uint8Array(await new Response(stream).arrayBuffer());
      started();
      await wait;
      return put(key, data, options);
    }
    return put(key, stream, options);
  });
  const obsolete = h.put(id, file, 0, bytes);
  await staged;
  h.advance(ioLease + 1);
  await expectStatus(await h.put(id, file, 0, bytes), 409, "chunk_busy");
  release();
  await expectStatus(await obsolete, 409, "write_lost");
  await expectStatus(await h.put(id, file, 0, bytes), 200);
  assert.equal((await h.env.DB.prepare("SELECT bytes FROM live_allocations WHERE subject='*'").first()).bytes,
    2 * bytes.length);
  const winningKey = [...h.env.TRAY.objects.keys()].at(-1);
  await scheduled(h);
  await h.flush();
  assert.deepEqual([...h.env.TRAY.objects.keys()], [winningKey]);
  assert.equal((await h.env.DB.prepare("SELECT bytes FROM live_allocations WHERE subject='*'").first()).bytes,
    bytes.length);
});

test("a deletion batch retries R2 and post-delete D1 errors and overlapping runs release exactly once", async t => {
  const h = setup(t);
  const owners = [identity(), identity(), identity()];
  const a = await placed(h, owners[0], { file: { expires_at: h.clock + HOUR } });
  const b = await placed(h, owners[1], { file: { expires_at: h.clock + HOUR } });
  const c = await placed(h, owners[2], { file: { expires_at: h.clock + HOUR } });
  const remove = h.env.TRAY.delete.bind(h.env.TRAY);
  let r2Failure = true, dbFailure = true;
  t.mock.method(h.env.TRAY, "delete", async keys => {
    if (r2Failure) throw new Error("injected deletion failure");
    await remove(keys);
  });
  const batch = h.env.DB.batch.bind(h.env.DB);
  t.mock.method(h.env.DB, "batch", stmts => {
    if (dbFailure && stmts[0].sql.startsWith("DELETE FROM chunks"))
      throw new Error("injected after R2 deletion");
    return batch(stmts);
  });
  h.advance(HOUR + 1);
  await scheduled(h);
  assert.equal(h.env.TRAY.objects.size, 3);
  r2Failure = false;
  h.advance(301);
  await scheduled(h);
  assert.equal(h.env.TRAY.objects.size, 0);
  for (const { id } of [a, b, c]) assert.equal((await getFile(h.env.DB, id, 0)).released, 0);
  dbFailure = false;
  await Promise.all([scheduled(h), scheduled(h)]);
  assert.deepEqual(await h.env.DB.prepare("SELECT bytes,files FROM live_allocations WHERE subject='*'").first(), { bytes: 0, files: 0 });
});

test("private proofs bind Range, cursor, origin and nonce with asymmetric freshness", async t => {
  const h = setup(t);
  const owner = identity(), recipient = identity();
  const { id } = await placed(h, owner, {
    manifest: { mode: "keys", recipients_commit: commitment([recipient.key]) },
    body: { recipients: [recipient.key], nonce },
  });
  const download = `/t/${id}/0`;
  const range = { Range: "bytes=0-3" };
  const headers = signed(recipient, "fetch", id, { file_index: 0 }, h.clock + 30, { headers: range });
  await expectStatus(await h.call(download, { headers }), 401, "invalid_authorization");
  const valid = await h.call(download, { headers: { ...headers, ...range } });
  await expectStatus(valid, 206);
  await valid.arrayBuffer();
  await expectStatus(await h.call(download, { headers: { ...headers, ...range } }), 409, "authorization_replayed");
  await expectStatus(await h.call(download, {
    headers: signed(recipient, "fetch", id, { file_index: 0 }, h.clock + 31),
  }), 401, "stale_signature");
  const ownerUrl = `/api/trays/${id}/owner`;
  const cursor = "?pickups_after=1." + "a".repeat(32);
  const ownerProof = signed(owner, "fetch", id, { scope: "owner" }, h.clock, { path: ownerUrl + cursor });
  await expectStatus(await h.call(ownerUrl, { headers: ownerProof }), 401, "invalid_authorization");
  await expectStatus(await h.call(ownerUrl + cursor, { headers: ownerProof }), 200);
  await expectStatus(await h.call(ownerUrl + cursor, { headers: ownerProof }), 409, "authorization_replayed");
  await h.flush();
});

test("a receipt requires a committed key download and duplicate proofs return the stored ID", async t => {
  const h = setup(t);
  const owner = identity(), recipient = identity();
  const { id, file } = await placed(h, owner, {
    manifest: { mode: "keys", recipients_commit: commitment([recipient.key]) },
    body: { recipients: [recipient.key], nonce },
  });
  const payload = { file_index: 0, root: file.root, ok: true };
  await expectStatus(await mutate(h, id, "receipt", recipient, payload), 409, "receipt_unavailable");
  const fetched = await h.call(`/t/${id}/0`, { headers: signed(recipient, "fetch", id, { file_index: 0 }) });
  await fetched.arrayBuffer();
  const first = event(recipient, "receipt", payload, id);
  h.events.set(first.id, first);
  const send = body => h.call(`/api/trays/${id}/receipt`, { method: "POST", body });
  assert.deepEqual(await (await send({ event_id: first.id })).json(), { ok: true, event_id: first.id, duplicate: false });
  h.advance(121);
  const account = t.mock.method(h.env.ACCOUNTS, "limit", async () => ({ success: true }));
  assert.deepEqual(await (await send({ event_id: first.id })).json(), { ok: true, event_id: first.id, duplicate: true });
  assert.equal(account.mock.callCount(), 0);
  const [dupe, decline] = await Promise.all([mutate(h, id, "receipt", recipient, payload), mutate(h, id, "decline", recipient)]);
  assert.deepEqual(await dupe.json(), { ok: true, event_id: first.id, duplicate: true });
  await expectStatus(decline, 409, "decline_unavailable");
  await h.flush();
});

test("request submissions use local indices and unauthorized routes match a missing ID", async t => {
  const h = setup(t);
  const opener = identity(), first = identity(), second = identity();
  const request = await h.place(opener, { mode: "request", title: "Intake", senders: "open",
    expires_at: h.clock + DAY, max_files: 2, max_bytes_per_file: 1000, max_total_bytes: 1000 });
  await expectStatus(request.response, 201);
  await expectStatus((await h.place(first, manifest(), {}, request.id)).response, 201);
  const sender = await h.place(second, manifest(), {}, request.id);
  await expectStatus(sender.response, 201);
  assert.equal((await h.ownerState(sender.id, second)).files[0].file_index, 0);
  assert.equal((await h.ownerState(request.id, opener)).files[1].file_index, 1);
  for (const [method, suffix] of [["GET",""], ["GET", "/owner"], ["GET", "/status"], ["POST", "/renew"],
    ["POST", "/revoke"], ["POST", "/moderate"], ["POST", "/receipt"], ["POST", "/decline"],
    ["PUT", "/files/0/chunks/0"], ["POST", "/files/0/complete"]]) {
    const actual = await h.call(`/api/trays/${sender.id}${suffix}`, { method });
    const missing = await h.call(`/api/trays/${"a".repeat(64)}${suffix}`, { method });
    assert.deepEqual([actual.status, await actual.json()], [missing.status, await missing.json()]);
  }
});

test("upload credentials expire and can be renewed by a request-bound placer proof", async t => {
  const h = setup(t);
  const owner = identity();
  const { id } = await placed(h, owner, { upload: false, file: { expires_at: h.clock + 2 * DAY } });
  h.advance(DAY);
  const status = `/api/trays/${id}/status`;
  await expectStatus(await h.call(status, { headers: bearer() }), 401, "upload_expired");
  const path = `/api/trays/${id}/renew`;
  const replacement = "ee".repeat(32);
  const renew = signed(owner, "renew", id, { upload_token_hash: hash(replacement) }, undefined, { path, method: "POST" });
  await expectStatus(await h.call(path, { method: "POST", body: { upload_token: replacement }, headers: renew }), 200);
  await expectStatus(await h.call(status, { headers: bearer() }), 401, "upload_authorization");
  await expectStatus(await h.call(status, { headers: bearer(replacement) }), 200);
});

test("D1 admission reserve rejects new downloads and placements while revocation still works", async t => {
  const h = setup(t);
  const owner = identity();
  const { id } = await placed(h, owner);
  await h.env.DB.prepare("UPDATE d1_budget SET writes=?").bind(limits.d1_admission_rows_per_day).run();
  const busy = await h.call(`/t/${id}/0`);
  assert.equal(Number(busy.headers.get("Retry-After")), DAY - h.clock % DAY);
  assert.match(await expectStatus(busy, 503, "service_busy"), /00:00 UTC/);
  await expectStatus((await h.place(identity(), manifest())).response, 503, "service_busy");
  await expectStatus(await mutate(h, id, "revoke", owner), 200);
  await scheduled(h);
  await h.flush();
  assert.equal(h.env.TRAY.objects.size, 0);
});

test("tier lookup failures do not cache a negative and public audio requires Tier 1", async t => {
  const h = setup(t);
  const owner = identity();
  h.profiles.set(owner.key, { tierFailure: true });
  const first = await h.place(owner, manifest());
  await expectStatus(first.response, 201);
  assert.equal((await first.response.json()).tier, "unknown");
  assert.equal(h.cacheEntries.size, 0);
  const audio = spec("notes.mp3", [Buffer.from("ID3 data")], { type: "audio/mpeg", expires_at: h.clock + 3 * HOUR });
  h.profiles.set(owner.key, { passed: false });
  await expectStatus((await h.place(owner, manifest([audio]))).response, 403, "tier_required");
  h.advance(300);
  h.profiles.set(owner.key, { passed: true });
  await expectStatus((await h.place(owner, manifest([audio]))).response, 201);
});

test("short text finalizes UTF-8, inspection boundaries remain streaming, and generated passphrases are returned once", async t => {
  const h = setup(t);
  const owner = identity();
  const incomplete = Buffer.from([0x61, 0xe2, 0x82]);
  assert.throws(() => inspectPrefix(incomplete, "text/plain", true), { code: "unsupported_type" });
  assert.doesNotThrow(() => inspectPrefix(incomplete, "text/plain", false));
  assert.throws(() => inspectPrefix(Buffer.from("-----BEGIN ENCRYPTED PRIVATE KEY-----"), "text/plain"), { code: "secret_detected" });
  assert.doesNotThrow(() => inspectPrefix(Buffer.from("-----BEGIN ".repeat(20000)), "text/plain"));
  const descriptor = manifest(undefined, { mode: "passphrase" });
  await expectStatus((await h.place(owner, descriptor, { passphrase: "too short" })).response, 422, "weak_passphrase");
  const first = await h.place(owner, descriptor);
  assert.match((await first.response.json()).passphrase, /^(?:[A-Z2-7]{5}-){5}[A-Z2-7]$/);
  const next = await h.place(owner, descriptor);
  assert.equal(next.id, first.id);
  assert.equal((await next.response.json()).passphrase, undefined);
});

test("a stuck tombstone does not block another tray and corrections supersede immutable events", async t => {
  const h = setup(t);
  const owner = identity(), other = identity(), admin = identity(), service = identity();
  h.env.ADMIN_KEYS = admin.key;
  h.env.TOMBSTONE_PRIVATE_JWK = JSON.stringify(service.privateKey.export({ format: "jwk" }));
  const a = await placed(h, owner, { file: { expires_at: h.clock + HOUR } });
  const b = await placed(h, other, { file: { expires_at: h.clock + HOUR } });
  const blocked = a.id < b.id ? a : b;
  const published = blocked === a ? b : a;
  h.env.rejectTombstones = new Set([blocked.id]);
  h.advance(HOUR + 1);
  await scheduled(h);
  assert.equal(h.env.TRAY.objects.size, 0);
  assert.equal((await getFile(h.env.DB, blocked.id, 0)).released, 1);
  assert.equal((await h.publicState(blocked.id)).tombstone_event, null);
  const original = (await h.publicState(published.id)).tombstone_event;
  assert.ok(original);
  const before = JSON.stringify(h.events.get(original));
  await expectStatus(await mutate(h, published.id, "moderate", admin, {
    action: "remove", reason: "Corrected after review", file_index: 0,
  }), 200);
  assert.equal((await h.publicState(published.id)).tombstone_pending, true);
  h.env.rejectTombstones.clear();
  h.advance(301);
  await scheduled(h);
  const updated = await h.publicState(published.id);
  assert.equal(updated.tombstone_pending, false);
  assert.notEqual(updated.tombstone_event, original);
  const correction = JSON.parse(h.events.get(updated.tombstone_event).content);
  assert.equal(correction.supersedes, original);
  assert.equal(correction.files[0].state, "removed");
  assert.equal(JSON.stringify(h.events.get(original)), before);
  assert.ok((await h.publicState(blocked.id)).tombstone_event);

  const later = await placed(h, owner, { file: { expires_at: now() + HOUR } });
  h.advance(HOUR);
  await h.env.DB.prepare(`INSERT INTO reserved_d1 VALUES (?,'tombstone',517)
    ON CONFLICT(day,lane) DO UPDATE SET writes=excluded.writes`).bind(Math.floor(now() / DAY)).run();
  await scheduled(h);
  assert.equal(h.env.TRAY.objects.size, 0);
  assert.equal((await getFile(h.env.DB, later.id, 0)).released, 1);
  assert.equal((await h.publicState(later.id)).tombstone_pending, true);
});

test("quarantined bytes survive owner revocation and administrative removal releases them", async t => {
  const h = setup(t);
  const owner = identity(), admin = identity();
  h.env.ADMIN_KEYS = admin.key;
  const { id } = await placed(h, owner);
  const moderate = action => mutate(h, id, "moderate", admin, { action, reason: "Review", file_index: 0 });
  await expectStatus(await moderate("quarantine"), 200);
  await expectStatus(await mutate(h, id, "revoke", owner), 200);
  await h.flush();
  assert.equal((await getFile(h.env.DB, id, 0)).state, "quarantined");
  assert.equal(h.env.TRAY.objects.size, 1);
  await expectStatus(await moderate("remove"), 200);
  await scheduled(h);
  await h.flush();
  assert.equal((await getFile(h.env.DB, id, 0)).state, "removed");
  assert.equal(h.env.TRAY.objects.size, 0);
});

test("Unicode filenames remain escaped and download dispositions encode UTF-8", async t => {
  const h = setup(t);
  const owner = identity();
  const filename = 'Résumé "daily".txt';
  const descriptor = { ...file(), name: filename };
  const { id, response } = await h.place(owner, manifest([descriptor]));
  await expectStatus(response, 201);
  await expectStatus(await h.put(id, descriptor, 0, bytes), 200);
  await expectStatus(await h.complete(id), 200);
  const page = await h.call(`/t/${id}`);
  assert.match(await page.text(), /Résumé &quot;daily&quot;\.txt/);
  const download = await h.call(`/t/${id}/0`);
  assert.match(download.headers.get("Content-Disposition"), /filename\*=UTF-8''R%C3%A9sum%C3%A9%20%22daily%22\.txt/);
  await download.arrayBuffer();
  await h.flush();
  await expectStatus((await h.place(owner, manifest([{ ...descriptor, name: "bad\u202e.txt" }]))).response, 422, "invalid_field");
});

test("2 GiB / 32 chunks stay within constant D1 calls across a slow UTC rollover", async t => {
  const h = setup(t);
  h.advance(DAY - h.clock % DAY - 60);
  const owner = identity(), recipient = identity();
  h.profiles.set(owner.key, { passed: true });
  const chunkSize = 64 * 1024 ** 2;
  const size = chunkSize * 32;
  const hashes = Array(32).fill(hash(bytes));
  const descriptor = file([bytes], {
    size, chunk_size: chunkSize, chunks: hashes,
    root: hash(Buffer.concat(hashes.map(digest => Buffer.from(digest, "hex")))),
    expires_at: now() + 2 * DAY,
  });
  let before = h.env.DB.calls;
  const { id, response } = await h.place(owner, manifest([descriptor], {
    mode: "keys", recipients_commit: commitment([recipient.key]),
  }), { recipients: [recipient.key], nonce });
  await expectStatus(response, 201);
  assert.equal(h.env.DB.calls - before, 3, "placement");
  // The adapter supplies the R2 body lazily so this test measures D1 calls
  // without allocating a 2 GiB fixture or hashing it in the Worker.
  for (let chunk = 0; chunk < 32; chunk++) {
    await h.env.DB.prepare("INSERT INTO chunks VALUES (?,0,?,'ready',0,1,NULL)").bind(id, chunk).run();
  }
  await expectStatus(await h.complete(id), 200);
  let opened = 0;
  const block = new Uint8Array(chunkSize);
  t.mock.method(h.env.TRAY, "get", async (_key, options) => {
    opened++;
    let sent = false;
    return { body: new ReadableStream({
      pull(controller) {
        if (sent) { controller.close(); return; }
        sent = true;
        h.advance(65);
        controller.enqueue(options ? block.subarray(0, options.range.length) : block);
      },
    }, { highWaterMark: 0 }) };
  });
  const path = `/t/${id}/0`;
  before = h.env.DB.calls;
  const startDay = Math.floor(now() / DAY);
  const download = await h.call(path, { headers: signed(recipient, "fetch", id, { file_index: 0 }) });
  assert.equal(download.status, 200);
  assert.equal(download.headers.get("Content-Length"), String(size));
  const reader = download.body.getReader();
  let total = 0;
  for (let part = await reader.read(); !part.done; part = await reader.read()) total += part.value.length;
  await h.flush();
  assert.equal(total, size);
  assert.equal(opened, 32);
  assert.equal(Math.floor(now() / DAY), startDay + 1);
  assert.equal(h.env.DB.calls - before, 3, "full signed download, including stream");
  const headers = { "X-Tray-Session": download.headers.get("X-Tray-Session"), Range: `bytes=${chunkSize-2}-${chunkSize+1}` };
  before = h.env.DB.calls;
  const resumed = await h.call(path, { headers: { ...headers,
    ...signed(recipient, "fetch", id, { file_index: 0 }, undefined, { headers }) } });
  await expectStatus(resumed, 206);
  assert.equal(resumed.headers.get("Content-Range"), `bytes ${chunkSize-2}-${chunkSize+1}/${size}`);
  assert.equal((await resumed.arrayBuffer()).byteLength, 4);
  await h.flush();
  assert.equal(h.env.DB.calls - before, 2, "signed continuation");
  const upload = await placed(h, identity(), { upload: false, chunks: [initial, bytes] });
  for (const [index, data] of [initial, bytes].entries()) {
    before = h.env.DB.calls;
    await expectStatus(await h.put(upload.id, upload.file, index, data), 200);
    assert.equal(h.env.DB.calls - before, 3, `PUT chunk ${index}`);
  }
});

test("final passphrase grant survives interruption, admission exhaustion, and cron until exact file expiry", async t => {
  const h = setup(t);
  const owner = identity();
  const { id, plan, file: spec } = await placed(h, owner, { chunks: [initial, bytes],
    manifest: { mode: "passphrase", max_pickups: 1 } });
  const path = `/t/${id}/0`;
  const auth = { Authorization: "Passphrase " + Buffer.from(plan.passphrase).toString("base64url") };
  const get = h.env.TRAY.get.bind(h.env.TRAY);
  const broken = t.mock.method(h.env.TRAY, "get", (key, options) => {
    if (key.includes("/1/")) return { body: new ReadableStream({
      start(controller) { controller.error(new Error("interrupted final pickup")); },
    }) };
    return get(key, options);
  });
  const before = h.env.DB.calls;
  const result = await h.call(path, { headers: { ...auth, Range: `bytes=0-${initial.length + 4}` } });
  await expectStatus(result, 206);
  const reader = result.body.getReader();
  assert.equal((await reader.read()).value.byteLength, initial.length);
  await assert.rejects(reader.read());
  await h.flush();
  assert.equal(h.env.DB.calls - before, 4, "first passphrase download");
  const session = result.headers.get("X-Tray-Session");
  broken.mock.restore();
  h.advance(1801);
  await h.env.DB.prepare("UPDATE d1_budget SET writes=?").bind(limits.d1_admission_rows_per_day).run();
  await scheduled(h);
  assert.equal(h.env.TRAY.objects.size, 2);
  const headers = { "X-Tray-Session": session, Range: `bytes=${initial.length}-` };
  assert.equal(await (await h.call(path, { headers })).text(), bytes.toString());
  await expectStatus(await h.call(path, { headers: auth }), 410);
  h.advance(spec.expires_at - now());
  await expectStatus(await h.call(path, { headers }), 410);
  await scheduled(h);
  assert.equal(h.env.TRAY.objects.size, 0);
});

test("a public session request recovers the lost final grant once and uses continuation capacity", async t => {
  const h = setup(t);
  const { id, file } = await placed(h, identity(), { manifest: { max_pickups: 1 } });
  const path = `/t/${id}/0`;
  const headers = { "X-Tray-Session-Request": nonce };
  const first = await h.call(path, { headers });
  await expectStatus(first, 200);
  await first.body.cancel(); // The committed response never reached the client.
  await h.flush();
  const session = first.headers.get("X-Tray-Session");
  const before = h.env.DB.calls;
  await h.env.DB.prepare("UPDATE d1_budget SET writes=?").bind(limits.d1_admission_rows_per_day).run();
  const retry = await h.call(path, { headers: { ...headers, Range: "bytes=1-" } });
  await expectStatus(retry, 206);
  assert.equal(retry.headers.get("X-Tray-Session"), session);
  assert.equal(await retry.text(), bytes.subarray(1).toString());
  assert.equal(h.env.DB.calls - before - 1, 2);
  await expectStatus(await h.call(path, { headers: { "X-Tray-Session-Request": token } }), 410, "tray_closed");
  assert.equal((await getFile(h.env.DB, id, 0)).pickups, 1);
  h.advance(file.expires_at - now());
  await expectStatus(await h.call(path, { headers }), 410);
});

test("a concurrent retry shares one signed session and the proof binds its request ID", async t => {
  const h = setup(t);
  const recipient = identity(), other = identity();
  const keys = [recipient.key, other.key];
  const { id } = await placed(h, identity(), {
    manifest: { mode: "keys", recipients_commit: commitment(keys), max_pickups: 1 },
    body: { recipients: keys, nonce },
  });
  const path = `/t/${id}/0`;
  const request = { "X-Tray-Session-Request": token };
  const authorized = (key = recipient) => ({ ...request, ...signed(key, "fetch", id, { file_index: 0 }, undefined, { headers: request }) });
  await expectStatus(await h.call(path, {
    headers: { ...authorized(), "X-Tray-Session-Request": nonce },
  }), 401, "invalid_authorization");
  const get = h.env.TRAY.get.bind(h.env.TRAY);
  let arrived, release;
  const started = new Promise(resolve => { arrived = resolve; });
  const blocked = new Promise(resolve => { release = resolve; });
  const mock = t.mock.method(h.env.TRAY, "get", async (...args) => {
    arrived();
    await blocked;
    return get(...args);
  });
  const fetching = h.call(path, { headers: authorized() });
  await started;
  try {
    await expectStatus(await h.call(path, { headers: authorized() }), 409, "session_request_pending");
  } finally {
    release();
  }
  const first = await fetching;
  mock.mock.restore();
  await first.body.cancel();
  await h.flush();
  const row = await getFile(h.env.DB, id, 0);
  await expectStatus(await mutate(h, id, "receipt", recipient, { file_index: 0, root: row.root, ok: true }), 200);
  await expectStatus(await h.call(path, { headers: authorized(other) }), 410, "file_closed");
  const again = await h.call(path, { headers: authorized() });
  await expectStatus(again, 200);
  assert.equal(again.headers.get("X-Tray-Session"), first.headers.get("X-Tray-Session"));
  assert.equal(await again.text(), bytes.toString());
  assert.equal((await getFile(h.env.DB, id, 0)).pickups, 1);
});

test("browser preparation recovers public and passphrase grants without receiving the download cookie", async t => {
  const h = setup(t);
  for (const mode of ["public", "passphrase"]) {
    const { id, plan } = await placed(h, identity(), { manifest: { mode, max_pickups: 1 } });
    const landing = await h.call(`/t/${id}`);
    const cookie = landing.headers.get("Set-Cookie");
    assert.match(cookie, new RegExp(`^__Host-anp2-download-request-${id}=[0-9a-f]{64}; Path=/; Secure; HttpOnly; SameSite=Strict`));
    assert.doesNotMatch(cookie, /Domain=/i);
    const headers = { Cookie: cookie.split(";")[0] };
    const path = `/t/${id}/0`;
    let first;
    if (mode === "passphrase") {
      const requestId = (await landing.text()).match(/name="session_request" value="([0-9a-f]{64})"/)[1];
      first = await h.call(path, {
        method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" },
        bytes: new URLSearchParams({ session_request: requestId, passphrase: plan.passphrase }).toString(),
      });
    } else {
      first = await h.call(path, { headers });
    }
    await expectStatus(first, 200);
    await first.body.cancel();
    await h.flush();
    await expectStatus(await h.call(path), 410, "tray_closed");
    const reload = await h.call(`/t/${id}`, { headers });
    assert.match(await reload.text(), /Resume download/);
    assert.ok(reload.headers.get("Set-Cookie").startsWith(headers.Cookie + ";"));
    const retried = await h.call(path, { headers });
    await expectStatus(retried, 200);
    assert.equal(retried.headers.get("X-Tray-Session"), first.headers.get("X-Tray-Session"));
    assert.equal(await retried.text(), bytes.toString());
    assert.equal((await getFile(h.env.DB, id, 0)).pickups, 1);
  }
});

test("reconciliation releases absent and present unsettled generations after two days", async t => {
  const h = setup(t);
  const before = now();
  for (const present of [false, true]) {
    const { id, file: spec } = await placed(h, identity(), { upload: false, file: { expires_at: before + HOUR } });
    const token = await claimChunk(h.env.DB, await getFile(h.env.DB, id, 0), 0, before);
    if (present) await h.env.TRAY.put(`file/${id}/0/0/${token}`, bytes, { sha256: spec.chunks[0] });
  }
  h.advance(ioLease + 1);
  await scheduled(h);
  assert.equal((await h.env.DB.prepare("SELECT count(*) AS n FROM write_reservations").first()).n, 2);
  h.advance(2 * DAY);
  await scheduled(h);
  assert.equal((await h.env.DB.prepare("SELECT count(*) AS n FROM write_reservations").first()).n, 0);
  assert.equal(h.env.TRAY.objects.size, 0);
  assert.deepEqual(await h.env.DB.prepare("SELECT bytes,files FROM live_allocations WHERE subject='*'").first(), { bytes: 0, files: 0 });
});

test("a PUT error after the body was sent keeps its reservation and charge until HEAD reconciliation", async t => {
  const h = setup(t);
  const owner = identity();
  const files = await Promise.all([false, true].map(present =>
    placed(h, owner, { upload: false, file: { name: present ? "present.txt" : "absent.txt", expires_at: now() + 3 * DAY } })));
  const put = h.env.TRAY.put.bind(h.env.TRAY);
  const head = t.mock.method(h.env.TRAY, "head", h.env.TRAY.head.bind(h.env.TRAY));
  for (const [index, { id, file }] of files.entries()) {
    const failure = t.mock.method(h.env.TRAY, "put", async (key, stream, options) => {
      const data = new Uint8Array(await new Response(stream).arrayBuffer());
      assert.deepEqual(Buffer.from(data), bytes);
      if (index) await put(key, data, options);
      throw new Error("Lost PUT result after sending the whole body");
    });
    await expectStatus(await h.put(id, file, 0, bytes), 502, "storage_error");
    failure.mock.restore();
  }
  h.advance(ioLease + 1);
  await scheduled(h);
  for (const { id, file } of files) await expectStatus(await h.put(id, file, 0, bytes), 409, "chunk_busy");
  assert.equal(head.mock.callCount(), 0);
  assert.equal(h.env.TRAY.deletes.length, 0);
  assert.equal((await h.env.DB.prepare("SELECT bytes FROM daily_upload").first()).bytes, bytes.length * 2);
  assert.equal((await h.env.DB.prepare("SELECT bytes FROM live_allocations WHERE subject='*'").first()).bytes, bytes.length * 2);
  assert.equal((await h.env.DB.prepare("SELECT operations FROM r2_budget WHERE lane='put'").first()).operations, 2);
  h.advance(2 * DAY - 2);
  await scheduled(h);
  assert.equal(head.mock.callCount(), 0);
  assert.equal((await h.env.DB.prepare("SELECT bytes FROM daily_upload").first()).bytes, bytes.length * 2);
  h.advance(1);
  await scheduled(h);
  assert.equal(head.mock.callCount(), 2);
  assert.equal(h.env.TRAY.deletes.length, 1);
  assert.equal(h.env.TRAY.objects.size, 0);
  assert.equal((await h.env.DB.prepare("SELECT bytes FROM daily_upload").first()).bytes, 0);
  for (const { id, file } of files) {
    await renewUpload(h, id, owner);
    await expectStatus(await h.put(id, file, 0, bytes), 200);
  }
});

test("a deletion claim blocks concurrent quarantine before R2 deletion completes", async t => {
  const h = setup(t);
  const owner = identity(), admin = identity();
  h.env.ADMIN_KEYS = admin.key;
  const { id } = await placed(h, owner);
  await expectStatus(await mutate(h, id, "revoke", owner), 200);
  const remove = h.env.TRAY.delete.bind(h.env.TRAY);
  let reached, release;
  const started = new Promise(resolve => { reached = resolve; });
  const wait = new Promise(resolve => { release = resolve; });
  t.mock.method(h.env.TRAY, "delete", async keys => {
    reached();
    await wait;
    await remove(keys);
  });
  const deleting = scheduled(h);
  await started;
  try {
    await expectStatus(await mutate(h, id, "moderate", admin, {
      action: "quarantine", reason: "Retention check",
    }), 409, "retention_unavailable");
  } finally {
    release();
    await deleting;
  }
  assert.equal((await getFile(h.env.DB, id, 0)).state, "revoked");
  assert.equal(h.env.TRAY.objects.size, 0);
});

test("quarantine conflicts before, during, and after an administrative deletion claim", async t => {
  const h = setup(t);
  const admin = identity();
  h.env.ADMIN_KEYS = admin.key;
  const { id } = await placed(h, identity());
  const path = `/api/trays/${id}/moderate`;
  const original = event(admin, "moderate", { action: "quarantine", file_index: 0, reason: "Hold for review" }, id);
  const replay = () => h.call(path, { method: "POST", body: { event: original } });
  await expectStatus(await replay(), 200);
  await expectStatus(await mutate(h, id, "moderate", admin, { action: "remove", file_index: 0, reason: "Remove" }), 200);
  const quarantine = () => mutate(h, id, "moderate", admin, { action: "quarantine", file_index: 0, reason: "Hold" });
  assert.equal(await h.env.DB.prepare("SELECT * FROM deletion_claims").first(), null);
  await expectStatus(await quarantine(), 409, "retention_unavailable");
  await expectStatus(await replay(), 409, "retention_unavailable");
  const remove = h.env.TRAY.delete.bind(h.env.TRAY);
  let claimed, release;
  const started = new Promise(resolve => { claimed = resolve; });
  const blocked = new Promise(resolve => { release = resolve; });
  t.mock.method(h.env.TRAY, "delete", async keys => {
    claimed();
    await blocked;
    await remove(keys);
  });
  const deleting = scheduled(h);
  await started;
  try {
    await expectStatus(await quarantine(), 409, "retention_unavailable");
  } finally {
    release();
    await deleting;
  }
  await expectStatus(await quarantine(), 409, "retention_unavailable");
  assert.equal(h.env.TRAY.objects.size, 0);
});

test("idle cron uses one D1 call and pruning advances by rows with a durable cursor", async t => {
  const h = setup(t);
  let before = h.env.DB.calls;
  await scheduled(h);
  assert.equal(h.env.DB.calls - before, 1);
  const { id } = await placed(h, identity());
  h.advance(2 * HOUR);
  await scheduled(h);
  await h.env.DB.prepare(`WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<30000)
    INSERT INTO pickups(id,tray,file_idx,subject,at) SELECT printf('%064x',x),?1,0,'session',?2 FROM n`).bind(id, now()).run();
  h.advance(limits.private_retention_seconds);
  const count = async () => (await h.env.DB.prepare("SELECT count(*) AS n FROM pickups WHERE tray=?").bind(id).first()).n;
  await scheduled(h);
  assert.equal(await count(), 29968);
  assert.deepEqual(await h.env.DB.prepare("SELECT tray FROM prune_cursor").first(), { tray: id });
  await scheduled(h);
  assert.equal(await count(), 29936);
});

test("96 scheduled runs per day keep up with 40 due trays with 116 files for three days", async t => {
  const h = setup(t);
  h.env.TOMBSTONE_PRIVATE_JWK = JSON.stringify(identity().privateKey.export({ format: "jwk" }));
  h.advance(DAY - now() % DAY);
  const db = h.env.DB;
  const cpu = [], pruningCpu = [];
  const batch = db.batch.bind(db);
  t.mock.method(db, "batch", async statements => {
    if (!statements[0].sql.startsWith("INSERT INTO prune_cursor")) return batch(statements);
    const start = process.cpuUsage();
    const result = await batch(statements);
    pruningCpu.push(elapsedCpu(start));
    return result;
  });
  let maxCalls = 0, maxReserve = 0, maxDelay = 0, maxDeleteCalls = 0;
  const days = [];
  const remove = t.mock.method(h.env.TRAY, "delete");
  for (let day = 0; day < 3; day++) {
    const start = now();
    const closed = start - limits.private_retention_seconds;
    const ids = JSON.stringify(Array.from({ length: 40 }, (_, i) => hash(`prune-${day}-${i}`)));
    const expiring = Array.from({ length: 40 }, (_, i) => hash(`expiry-${day}-${i}`));
    const live = JSON.stringify(expiring.map((id, index) => [id, index < 2 ? 20 : 2]));
    const files = `WITH RECURSIVE file_indices(idx) AS (VALUES(0) UNION ALL SELECT idx+1 FROM file_indices WHERE idx<19)
      SELECT value->>0 AS tray,idx FROM json_each(?1) JOIN file_indices ON idx<value->>1`;
    await db.batch([
      db.prepare(`INSERT INTO trays(id,owner,mode,title,description,created,closed,salt,pass_hash,upload_hash)
        SELECT value,'owner','passphrase','Closed tray','',?2-3600,?2,'salt','hash','token' FROM json_each(?1)`).bind(ids, closed),
      db.prepare(`INSERT INTO files(tray,idx,owner,name,type,size,chunk_size,chunk_count,hashes,root,expiry,state,terminal,released,pickups)
        SELECT value,0,'owner','file.txt','text/plain',1,1,1,'["hash"]','root',?2,'picked_up',?2,1,1 FROM json_each(?1)`).bind(ids, closed),
      db.prepare(`INSERT INTO pickups(id,tray,file_idx,subject,at)
        SELECT value,value,0,'session',?2 FROM json_each(?1)`).bind(ids, closed),
      db.prepare(`INSERT INTO attempts(id,tray,subject,at,success)
        SELECT value,value,'ip',?2,1 FROM json_each(?1)`).bind(ids, closed - 1),
      db.prepare(`INSERT INTO trays(id,owner,mode,title,description,created)
        SELECT value->>0,'owner','public','Expiring tray','',?2-3600 FROM json_each(?1)`).bind(live, start),
      db.prepare(`INSERT INTO files(tray,idx,owner,name,type,size,chunk_size,chunk_count,hashes,root,expiry,state)
        SELECT tray,idx,'owner','file.txt','text/plain',1,1,1,'["hash"]','root',?2,'available' FROM (${files})`).bind(live, start),
      db.prepare(`INSERT INTO chunks(tray,file_idx,idx,token,deadline,ready)
        SELECT tray,idx,0,'ready',0,1 FROM (${files})`).bind(live),
    ]);
    for (const [index, id] of expiring.entries()) {
      for (let idx = 0; idx < (index < 2 ? 20 : 2); idx++) h.env.TRAY.objects.set(chunkKey(id, idx, 0), Buffer.from("a"));
    }
    assert.equal(h.env.TRAY.objects.size, 116);
    const deletesBefore = remove.mock.callCount();
    let bytesClearedAt = 0;
    for (let pass = 0; pass < 96; pass++) {
      const before = db.calls, startCpu = process.cpuUsage();
      const previousDeletes = remove.mock.callCount();
      await scheduled(h);
      cpu.push(elapsedCpu(startCpu));
      maxCalls = Math.max(maxCalls, db.calls - before);
      maxDeleteCalls = Math.max(maxDeleteCalls, remove.mock.callCount() - previousDeletes);
      if (!h.env.TRAY.objects.size && !bytesClearedAt) bytesClearedAt = (pass + 1) * 15;
      const left = await db.prepare("SELECT count(*) AS n FROM trays WHERE pruned=0 AND closed<=?").bind(closed).first();
      if (left.n > 0) maxDelay = Math.max(maxDelay, (pass + 1) * 15);
      h.advance(15 * 60);
    }
    const reserve = await db.prepare(`SELECT SUM(writes) AS writes FROM reserved_d1 WHERE day=? AND lane IN ('cleanup','tombstone')`)
      .bind(start / DAY).first();
    maxReserve = Math.max(maxReserve, reserve.writes);
    assert.deepEqual(await db.prepare("SELECT count(*) AS n FROM trays WHERE pruned=1 AND pass_hash IS NULL AND upload_hash IS NULL").first(),
      { n: 40 * (day + 1) });
    assert.equal(h.env.TRAY.objects.size, 0);
    assert.equal((await db.prepare("SELECT count(*) AS n FROM files WHERE released=0").first()).n, 0);
    assert.deepEqual(await db.prepare("SELECT bytes,files FROM live_allocations WHERE subject='*'").first(), { bytes: 0, files: 0 });
    assert.equal((await db.prepare("SELECT count(*) AS n FROM tombstone_jobs").first()).n, 0);
    assert.equal(h.events.size, 40 * (day + 1));
    days.push({ bytesClearedAt, deleteCalls: remove.mock.callCount() - deletesBefore, reserve: reserve.writes });
  }
  assert.deepEqual(await db.prepare("SELECT count(*) AS n FROM files WHERE hashes IS NULL AND pickup_band='1-4' AND pickups=0").first(), { n: 120 });
  assert.equal((await db.prepare("SELECT count(*) AS n FROM pickups").first()).n, 0);
  assert.equal((await db.prepare("SELECT count(*) AS n FROM attempts").first()).n, 0);
  assert.equal((await db.prepare("SELECT count(*) AS n FROM prune_cursor").first()).n, 0);
  assert.ok(maxCalls < 50 && maxReserve <= 3880 && maxDelay < 24 * 60);
  assert.equal(maxDeleteCalls, 1);
  const timing = values => {
    values.sort((a, b) => a - b);
    return `p95 ${values[Math.floor(values.length * 0.95)].toFixed(2)} ms, max ${values.at(-1).toFixed(2)} ms`;
  };
  t.diagnostic(`120 trays pruned within ${maxDelay + 15} min/day, 348 expired files deleted, 120 tombstones published, peak ${maxCalls} D1 calls/run, ${maxReserve} estimated scheduled writes/day`);
  t.diagnostic(`Daily byte cleanup in minutes, R2 delete calls, and estimated cleanup writes: ${JSON.stringify(days)}`);
  t.diagnostic(`Node CPU for full cron ${timing(cpu)}, pruning batch ${timing(pruningCpu)}`);
});

test("40 max-chunk files make cleanup progress under the new daily cap and retry lost results", async t => {
  const h = setup(t);
  const db = h.env.DB;
  const id = hash("bulk deletion");
  const indices = `WITH RECURSIVE indices(idx) AS (VALUES(0) UNION ALL SELECT idx+1 FROM indices WHERE idx<39)`;
  await db.batch([
    db.prepare(`INSERT INTO trays(id,owner,mode,title,description,created,closed)
      VALUES (?,'owner','public','Closed tray','',0,1)`).bind(id),
    db.prepare(`${indices} INSERT INTO files(tray,idx,owner,name,type,size,chunk_size,chunk_count,root,expiry,state,terminal)
      SELECT ?1,idx,'owner','file.txt','text/plain',40,1,40,'root',?2,'revoked',?2 FROM indices`).bind(id, now()),
    db.prepare(`${indices} INSERT INTO chunks(tray,file_idx,idx,token,deadline,ready,generation)
      SELECT ?,f.idx,c.idx,'ready',0,1,CASE WHEN c.idx=0 THEN NULL ELSE 'v3-' || c.idx END FROM indices f CROSS JOIN indices c`).bind(id),
  ]);
  for (let file = 0; file < 40; file++) {
    for (let chunk = 0; chunk < 40; chunk++) {
      h.env.TRAY.objects.set(chunkKey(id, file, chunk, chunk ? `v3-${chunk}` : null), Buffer.from("a"));
    }
  }
  const remove = h.env.TRAY.delete.bind(h.env.TRAY);
  const sizes = [];
  t.mock.method(h.env.TRAY, "delete", async keys => {
    sizes.push(keys.length);
    if (sizes.length === 2) {
      await remove(keys.slice(0, 100));
      throw new Error("lost R2 result during deletion");
    }
    await remove(keys);
  });
  const allocation = () => db.prepare("SELECT files,bytes FROM live_allocations WHERE subject='*'").first();
  const before = db.calls, startCpu = process.cpuUsage();
  await scheduled(h);
  t.diagnostic(`1440-key deletion pass used ${elapsedCpu(startCpu).toFixed(2)} ms Node CPU and ${db.calls - before} D1 calls`);
  assert.equal(db.calls - before, 4);
  assert.deepEqual(sizes, [1000, 440]);
  assert.deepEqual(await allocation(), { files: 15, bytes: 600 });
  assert.equal((await db.prepare("SELECT count(*) AS n FROM deletion_claims").first()).n, 36);
  assert.equal(h.env.TRAY.objects.size, 500);
  h.advance(299);
  await scheduled(h);
  assert.deepEqual(sizes, [1000, 440, 80]);
  assert.deepEqual(await allocation(), { files: 13, bytes: 520 });
  h.advance(DAY - now() % DAY);
  await scheduled(h);
  assert.deepEqual(sizes, [1000, 440, 80, 520]);
  assert.equal(h.env.TRAY.objects.size, 0);
  assert.deepEqual(await allocation(), { files: 0, bytes: 0 });
});

test("D1 admission and reserved lanes enforce the 19,400-unit split on inserts and updates", async t => {
  const { env: { DB: db } } = setup(t);
  const day = Math.floor(now() / DAY);
  const lanes = { continuation: 2587, terminal: 1293, cleanup: 3363, tombstone: 517 };
  const admit = (date, writes) => db.prepare(`INSERT INTO d1_budget VALUES (?,?)
    ON CONFLICT(day) DO UPDATE SET writes=writes+excluded.writes`).bind(date, writes).run();
  assert.equal(limits.d1_admission_rows_per_day, 11640);
  await admit(day, 11640);
  await assert.rejects(admit(day, 1), /tray_d1_budget/);
  await assert.rejects(admit(day + 1, 11641), /tray_d1_budget/);
  for (const [lane, cap] of Object.entries(lanes)) {
    const reserve = (date, writes) => db.prepare(`INSERT INTO reserved_d1 VALUES (?,?,?)
      ON CONFLICT(day,lane) DO UPDATE SET writes=writes+excluded.writes`).bind(date, lane, writes).run();
    await reserve(day, cap);
    await assert.rejects(reserve(day, 1), /d1_lane_budget/);
    await assert.rejects(reserve(day + 1, cap + 1), /d1_lane_budget/);
  }
  const total = await db.prepare("SELECT (SELECT writes FROM d1_budget) + sum(writes) AS n FROM reserved_d1").first();
  assert.equal(total.n, 19400);
});

test("placement and renewal consume nonces atomically and new actions are charged", async t => {
  const h = setup(t);
  const owner = identity();
  const a = await placed(h, owner, { upload: false });
  const proof = await h.env.DB.prepare("SELECT nonce FROM auth_nonces WHERE agent=?").bind(owner.key).first();
  assert.ok(proof);
  const other = event(owner, "", manifest(undefined, { title: "Other placement" }));
  h.events.set(other.id, other);
  const reused = signed(owner, "place", other.id, {
    ...bound("/api/trays", "POST", { upload_token_hash: hash(token) }), nonce: proof.nonce,
  });
  await expectStatus(await h.call("/api/trays", {
    method: "POST", headers: reused, body: { manifest_id: other.id, upload_token: token },
  }), 409, "authorization_replayed");
  const renewPath = `/api/trays/${a.id}/renew`;
  const replacement = "aa".repeat(32);
  const renew = signed(owner, "renew", a.id, {
    ...bound(renewPath, "POST", { upload_token_hash: hash(replacement) }), nonce: proof.nonce,
  });
  await expectStatus(await h.call(renewPath, {
    method: "POST", headers: renew, body: { upload_token: replacement },
  }), 409, "authorization_replayed");
  await expectStatus(await h.call(`/api/trays/${a.id}/status`, { headers: bearer() }), 200);
  const action = event(owner, "revoke", {}, a.id);
  const send = () => h.call(`/api/trays/${a.id}/revoke`, { method: "POST", body: action });
  const usage = () => h.env.DB.prepare("SELECT writes FROM reserved_d1 WHERE lane='terminal'").first();
  assert.equal(await usage(), null);
  await expectStatus(await send(), 200);
  const charged = await usage();
  assert.ok(charged.writes > 0);
  assert.equal((await (await send()).json()).duplicate, true);
  assert.deepEqual(await usage(), charged);
});

test("R2 reservations are atomic, and new-download exhaustion preserves continuation and cleanup capacity", async t => {
  const h = setup(t);
  const day = Math.floor(now() / DAY);
  const owner = identity();
  const { id, file: spec } = await placed(h, owner);
  const path = `/t/${id}/0`;
  const opened = await h.call(path, { headers: { Range: "bytes=0-1" } });
  await expectStatus(opened, 206);
  assert.equal(await opened.text(), "Va");
  const session = opened.headers.get("X-Tray-Session");
  await h.env.DB.prepare("UPDATE r2_budget SET operations=40000 WHERE day=? AND lane='download'").bind(day).run();
  await expectStatus(await h.call(path), 503, "service_busy");
  assert.equal((await h.ownerState(id, owner)).files[0].pickup_count, 1);
  const resume = await h.call(path, { headers: { Range: "bytes=2-", "X-Tray-Session": session } });
  assert.equal(await resume.text(), bytes.subarray(2).toString());
  const spare = await placed(h, owner, { upload: false, manifest: { title: "Separate upload" } });
  await h.env.DB.prepare("UPDATE r2_budget SET operations=20000 WHERE day=? AND lane='put'").bind(day).run();
  await expectStatus(await h.put(spare.id, spare.file, 0, bytes), 503, "service_busy");
  assert.equal((await h.env.DB.prepare("SELECT count(*) AS n FROM write_reservations").first()).n, 0);
  assert.equal((await h.env.DB.prepare("SELECT bytes FROM daily_upload WHERE day=?").bind(day).first()).bytes, bytes.length);
  h.advance(spec.expires_at - now());
  await scheduled(h);
  assert.equal(h.env.TRAY.objects.size, 0);
});

test("placement prices the actual number of files and recipients, including passphrase intake", async t => {
  const h = setup(t);
  const owner = identity(), sender = identity();
  const recipients = Array.from({ length: 100 }, (_, index) => hash("recipient " + index));
  const files = Array.from({ length: 20 }, () => file());
  let before = h.env.DB.calls;
  const large = await h.place(owner, manifest(files, { mode: "keys", recipients_commit: commitment(recipients) }),
    { recipients, nonce });
  await expectStatus(large.response, 201);
  assert.equal(h.env.DB.calls - before, 3, "20 files and 100 recipients");
  const cost = (await h.env.DB.prepare("SELECT writes FROM d1_budget").first()).writes;
  assert.equal(cost, 20 + 18 * 20 + 3 * 100);
  const parent = await h.place(owner, { mode: "request", title: "Private intake", senders: "passphrase",
    expires_at: now() + 2 * HOUR, max_files: 20, max_bytes_per_file: 1000, max_total_bytes: 10000 },
    { passphrase: "a private parent credential" });
  await expectStatus(parent.response, 201);
  before = h.env.DB.calls;
  await expectStatus((await h.place(sender, manifest(), { passphrase: "a private parent credential" }, parent.id)).response, 201);
  assert.equal(h.env.DB.calls - before, 4, "passphrase-protected intake");
});

test("concurrent retries into passphrase intake stay within four D1 calls each", async t => {
  const h = setup(t);
  const opener = identity(), sender = identity();
  const password = "A passphrase for concurrent placement";
  const parent = await h.place(opener, {
    title: "Intake", mode: "request", senders: "passphrase", expires_at: now() + 2 * HOUR,
    max_files: 10, max_bytes_per_file: 1000, max_total_bytes: 10000,
  }, { passphrase: password });
  await expectStatus(parent.response, 201);
  const descriptor = manifest([file([bytes], { expires_at: now() + HOUR })]);
  const batch = h.env.DB.batch.bind(h.env.DB);
  let reached = 0, release;
  const both = new Promise(resolve => { release = resolve; });
  t.mock.method(h.env.DB, "batch", async statements => {
    if (statements[0].sql.includes("THEN 'daily'") && statements[0].sql.includes("THEN 'request'")) {
      if (++reached === 2) release();
      await both;
    }
    return batch(statements);
  });
  const before = h.env.DB.calls;
  const duplicate = () => h.place(sender, descriptor, { passphrase: password }, parent.id);
  const responses = (await Promise.all([duplicate(), duplicate()])).map(result => result.response);
  assert.deepEqual(responses.map(response => response.status).sort(), [200, 201]);
  assert.equal(reached, 2);
  assert.equal(h.env.DB.calls - before, 8);
  assert.deepEqual((await responses[0].json()).files, (await responses[1].json()).files);
});

test("eligibility is refreshed at 300 seconds even if the cache serves a 589-second-old response", async t => {
  const h = setup(t);
  const { key } = identity();
  h.profiles.set(key, { passed: true });
  assert.equal((await lookupEligibility(key)).tier, 1);
  const saved = [...h.cacheEntries.values()][0].response;
  t.mock.method(caches.default, "match", async () => saved.clone());
  h.profiles.set(key, { passed: false });
  h.advance(299);
  assert.equal((await lookupEligibility(key)).tier, 1);
  h.advance(1);
  assert.equal((await lookupEligibility(key)).tier, 0);
  h.advance(289);
  assert.equal((await lookupEligibility(key)).tier, 0);
  assert.ok(h.calls.every(call => call.pathname.includes(key)));
  assert.equal(h.calls.length, 6);
});

test("explicit Tier 1 evaluation near expiry keeps the original eligibility deadline", async t => {
  const h = setup(t);
  const owner = identity();
  const task = hash("task");
  const verdict = event(identity(), "", { task_id: task, verdict: "passed" }, null, h.clock, 53);
  h.events.set(verdict.id, verdict);
  h.taskEvaluation.set(verdict.id, { task_id: task, verdict_id: verdict.id, qualifies: true,
    provider: owner.key, result_id: hash("delivery") });
  assert.equal((await lookupEligibility(owner.key)).tier, 0);
  h.profiles.set(owner.key, { posts: 2 });
  h.advance(299);
  const upgraded = await h.place(owner, manifest(), { verdict_id: verdict.id });
  await expectStatus(upgraded.response, 201);
  assert.equal((await upgraded.response.json()).tier, 1);
  assert.equal((await lookupEligibility(owner.key)).tier, 1);
  const [cached] = h.cacheEntries.values();
  assert.equal(cached.expires, h.clock + 300);
  t.mock.method(caches.default, "match", async () => cached.response.clone());
  h.advance(1);
  await expectStatus((await h.place(owner, manifest(undefined, { title: "After eligibility expires" }))).response, 403, "ineligible");
  assert.equal(h.calls.filter(call => call.pathname.endsWith("/tray-eligibility")).length, 2);
});

test("relay retries only transient failures and cancels unused response bodies", async t => {
  const { relay } = await import("../dist/relay.js");
  const measure = async (sequence, expectedCalls, success) => {
    let requests = 0;
    let cancelled = 0;
    const mock = t.mock.method(globalThis, "fetch", async (_url, options) => {
      assert.equal(options.redirect, "manual");
      assert.ok(options.signal);
      const status = sequence[requests++];
      if (!status) throw new Error("connection reset");
      if (status === 200) return Response.json({ ok: true });
      return new Response(new ReadableStream({ cancel() { cancelled++; } }), { status });
    });
    try {
      if (success) assert.deepEqual(await relay("/events/test"), { ok: true });
      else if (sequence[0] === 404 || sequence[0] === 410) assert.equal(await relay("/events/test"), null);
      else await assert.rejects(relay("/events/test"), { code: "relay_unavailable" });
      assert.equal(requests, expectedCalls);
      assert.equal(cancelled, sequence.slice(0, expectedCalls).filter(status => status && status !== 200).length);
    } finally {
      mock.mock.restore();
    }
  };
  await measure([503, 200], 2, true);
  await measure([null, 200], 2, true);
  await measure([302, 200], 1, false);
  await measure([400, 200], 1, false);
  await measure([404], 1, false);
  await measure([410], 1, false);

  const invalid = t.mock.method(globalThis, "fetch", async () => new Response(new Uint8Array([0xff])));
  await assert.rejects(relay("/events/test"), { code: "relay_unavailable" });
  assert.equal(invalid.mock.callCount(), 1);
  invalid.mock.restore();
  let reads = 0;
  t.mock.method(globalThis, "fetch", async () => ++reads === 1 ?
    new Response(new ReadableStream({
      start(controller) { controller.error(new TypeError("network lost during body read")); },
    })) : Response.json({ ok: true }));
  assert.deepEqual(await relay("/events/test"), { ok: true });
  assert.equal(reads, 2);
});
