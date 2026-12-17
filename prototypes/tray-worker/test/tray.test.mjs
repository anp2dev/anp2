import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import ts from "typescript";
import worker from "../dist/index.js";
import { DAY, HOUR, limits, MINUTE } from "../dist/config.js";
import { action, verify } from "../dist/crypto.js";
import { checkFileType, inspectPrefix } from "../dist/file-types.js";
import { manifest } from "../dist/manifest.js";
import { range } from "../dist/transfers.js";
import { checkErrorDetails } from "./error-details.mjs";
import { bearer, commitment, event, expectStatus, hash, identity, nonce, now, setup, signed, spec, token } from "./harness.mjs";

const data = Buffer.from("Handover notes.\n");
const note = settings => spec("notes.txt", [data], settings);
const tray = (files = [note()], settings = {}) => ({ title: "Handover", mode: "public", files, ...settings });
const withPass = value => ({ Authorization: "Passphrase " + Buffer.from(value).toString("base64url") });

async function available(h, owner, descriptor = tray(), options, chunks = [data]) {
  const { id, response } = await h.place(owner, descriptor, options);
  await expectStatus(response, 201);
  for (const [index, chunk] of chunks.entries())
    await expectStatus(await h.put(id, descriptor.files[0], index, chunk), 200);
  await expectStatus(await h.complete(id), 200);
  return id;
}

test("every Tray error call supplies a detail and limit errors give numeric bounds", () => {
  checkErrorDetails(ts, new URL("../src/", import.meta.url));
});

test("Tray rate limits match the platform and include Retry-After", async t => {
  const config = readFileSync(new URL("../wrangler.toml", import.meta.url), "utf8");
  for (const [binding, limit] of [["PERIMETER", limits.perimeter_per_minute], ["ACCOUNTS", limits.key_per_minute]]) {
    const configured = config.split(`name = "${binding}"`)[1].match(/simple = \{ limit = (\d+), period = (\d+)/);
    assert.deepEqual(configured.slice(1).map(Number), [limit, MINUTE]);
  }
  const h = setup(t);
  h.env.PERIMETER.limit = async () => ({ success: false });
  const response = await h.call("/api/trays", { method: "POST", body: {} });
  assert.equal(Number(response.headers.get("Retry-After")), MINUTE);
  assert.match(await expectStatus(response, 429, "rate_limit"), new RegExp(`${limits.perimeter_per_minute} requests per IP`));
});


test("verifies Python relay RFC 8785 and Ed25519 vectors, rejecting tampering", async () => {
  const vectors = JSON.parse(readFileSync(new URL("./fixtures/events.json", import.meta.url)));
  for (const vector of vectors) {
    const signed = vector.event;
    assert.equal(hash(vector.canonical_utf8), signed.id);
    assert.equal((await verify(signed)).id, signed.id);
    await assert.rejects(verify({ ...signed, content: signed.content + " " }), { code: "invalid_event" });
    await assert.rejects(verify({ ...signed, sig: "0".repeat(128) }), { code: "invalid_event" });
  }
  assert.deepEqual(action(await verify(vectors[3].event), "revoke", "12".repeat(32)), {});
});

test("placement requires receive-time age, three distinct posts, and a signed token commitment", async t => {
  const h = setup(t);
  const owner = identity();
  const unverified = await h.call("/api/trays", { method: "POST", body: { manifest_id: "a".repeat(64), upload_token: token } });
  await expectStatus(unverified, 401, "authorization_required");
  for (const setting of [{ first_seen: h.clock - DAY + 1 }, { backdated: true }, { posts: 2 }]) {
    const fresh = identity();
    h.profiles.set(fresh.key, setting);
    const result = await h.place(fresh, tray());
    await expectStatus(result.response, 403, "ineligible");
  }
  const first = await h.place(owner, tray());
  await expectStatus(first.response, 201);
  assert.ok(h.calls.some(url => url.pathname.endsWith("/tray-eligibility")));
  h.calls.length = 0;
  await expectStatus((await h.place(owner, tray([note()], { title: "Second" }))).response, 201);
  assert.deepEqual(h.calls.map(url => url.pathname.slice(0, 12)), ["/api/events/"]);
});

test("per-file expiry and byte caps use tier bounds including the exact edges", async () => {
  const date = now();
  const base = note({ expires_at: date + HOUR });
  const other = note({ expires_at: date + 7 * DAY });
  assert.equal((await manifest(tray([base, other]), 0, date)).files[1].expires_at, date + 7 * DAY);
  for (const expiry of [date + HOUR - 1, date + 7 * DAY + 1])
    await assert.rejects(manifest(tray([note({ expires_at: expiry })]), 0, date), { code: "invalid_limit" });
  const size = 2 * 1024 ** 3;
  const chunks = Array(32).fill(hash(data));
  const large = { ...base, size, chunk_size: 64 * 1024 ** 2, chunks,
    root: hash(Buffer.concat(chunks.map(digest => Buffer.from(digest, "hex")))), expires_at: date + 30 * DAY };
  await assert.rejects(manifest(tray([large]), 0, date), { code: "invalid_limit" });
  assert.equal((await manifest(tray([large, large]), 1, date)).files.length, 2);
  await assert.rejects(manifest(tray([large, large, base]), 1, date), { code: "tray_limit" });
});

test("historical signed passing verdict permits Tier 1, while a self-issued verdict is inadequate", async t => {
  const h = setup(t);
  const owner = identity();
  const neutral = identity();
  const requester = identity();
  const task = event(requester, "", {}, null, h.clock, 50);
  const delivery = event(owner, "", { task_id: task.id }, null, h.clock, 52, [["e", task.id, "result"]]);
  const tags = [["e", delivery.id, "result"]];
  const verdict = event(neutral, "", { task_id: task.id, verdict: "passed" }, null, h.clock, 53, tags);
  const self = event(owner, "", { task_id: task.id, verdict: "passed" }, null, h.clock, 53, tags);
  for (const item of [task, delivery, verdict, self]) h.events.set(item.id, item);
  h.taskEvaluation.set(verdict.id, { task_id: task.id, verdict_id: verdict.id, qualifies: true,
    provider: owner.key, result_id: delivery.id });
  const specs = tray([note({ expires_at: h.clock + 29 * DAY })]);
  await expectStatus((await h.place(owner, specs, { verdict_id: self.id })).response, 422, "invalid_verdict");
  await expectStatus((await h.place(owner, specs, { verdict_id: verdict.id })).response, 201);
  await expectStatus((await h.place(owner, { ...specs, title: "Tier cached" })).response, 201);
});

test("R2 checksum failure leaves no ready chunk, verified retries resume, and ranges cross chunks", async t => {
  const h = setup(t);
  const owner = identity();
  const first = Buffer.alloc(limits.min_multichunk_bytes, "a");
  const last = Buffer.from("last words");
  const file = spec("notes.txt", [first, last]);
  const { id, response } = await h.place(owner, tray([file]));
  await expectStatus(response, 201);
  const statusPath = `/api/trays/${id}/status`;
  await expectStatus(await h.call(statusPath), 401, "upload_authorization");
  await expectStatus(await h.complete(id), 409, "missing_chunks");
  await expectStatus(await h.put(id, file, 1, last), 409, "inspect_first");
  assert.deepEqual((await (await h.call(statusPath, { headers: bearer() })).json()).files[0].present, []);
  await expectStatus(await h.put(id, file, 0, first), 200);
  await expectStatus(await h.put(id, file, 1, Buffer.from("last sword"), file.chunks[1]), 422, "chunk_hash_mismatch");
  await expectStatus(await h.put(id, file, 1, last), 200);
  assert.deepEqual((await (await h.call(statusPath, { headers: bearer() })).json()).files[0].present, [0,1]);
  const writes = h.env.TRAY.writes.length;
  assert.equal((await (await h.put(id, file, 0, first)).json()).idempotent, true);
  assert.equal(h.env.TRAY.writes.length, writes);
  assert.equal(h.env.TRAY.writes[0].sha256, file.chunks[0]);
  await expectStatus(await h.complete(id), 200);
  const responseRange = await h.call(`/t/${id}/0`, { headers: { Range: `bytes=${first.length - 3}-${first.length + 3}` } });
  assert.equal(responseRange.status, 206);
  assert.equal(await responseRange.text(), "aaalast");
  assert.equal(responseRange.headers.get("Content-Range"), `bytes ${first.length - 3}-${first.length + 3}/${file.size}`);
  assert.match(responseRange.headers.get("Content-Disposition"), /^attachment;/);
  assert.equal(responseRange.headers.get("Content-Security-Policy"), "sandbox");
  await h.flush();
  assert.deepEqual(range("bytes=-2", 6), { start: 4, end: 5, partial: true });
  assert.throws(() => range("bytes=0-1,3-4", 6), { code: "invalid_range" });
  const unsatisfied = await h.call(`/t/${id}/0`, { headers: { Range: "bytes=99999999-" } });
  assert.equal(unsatisfied.headers.get("Content-Range"), `bytes */${file.size}`);
  await expectStatus(unsatisfied, 416, "invalid_range");
});

test("continuations share a pickup and final-cap cleanup waits for signed file expiry", async t => {
  const h = setup(t);
  const owner = identity();
  const id = await available(h, owner, tray([note()], { max_pickups: 2 }));
  const path = `/t/${id}/0`;
  let session;
  for (let i = 0; i < 2; i++) {
    const response = await h.call(path, { headers: { ...(session && {"X-Tray-Session": session}), Range: "bytes=0-2" } });
    session = response.headers.get("X-Tray-Session");
    assert.equal(await response.text(), "Han");
    await h.flush();
  }
  assert.equal((await h.ownerState(id, owner)).files[0].pickup_count, 1);
  assert.equal((await h.publicState(id)).files[0].pickup_band, undefined);
  const last = await h.call(path, { ip: "192.0.2.2" });
  assert.equal(last.status, 200);
  assert.equal(h.env.TRAY.objects.size, 1);
  await expectStatus(await h.call(path), 410);
  assert.equal(await last.text(), data.toString());
  await h.flush();
  const state = await h.publicState(id);
  assert.equal(state.status, "closed");
  assert.equal(state.files[0].state, "picked_up");
  assert.equal(state.files[0].pickup_band, "1-4");
  assert.equal(h.env.TRAY.objects.size, 1);
  h.advance(2 * HOUR);
  await worker.scheduled({ scheduledTime: Date.now() }, h.env);
  assert.equal(h.env.TRAY.objects.size, 0);
});

test("keys-mode sender and authorization checks, private receipt, replay safety, and banded state", async t => {
  const h = setup(t);
  const owner = identity(), key = identity(), extra = identity();
  const files = [note()];
  const listing = [key.key, extra.key];
  const descriptor = tray(files, { mode: "keys", recipients_commit: commitment(listing), max_pickups: 1 });
  await expectStatus((await h.place(owner, descriptor, { recipients: [key.key], nonce })).response, 422, "invalid_recipients");
  const id = await available(h, owner, descriptor, { recipients: listing, nonce });
  const path = `/t/${id}/0`;
  const publicState = await h.publicState(id);
  for (const recipient of listing) assert.ok(!JSON.stringify(publicState).includes(recipient));
  await expectStatus(await h.call(path), 401, "authorization_required");
  await expectStatus(await h.call(path, { headers: signed(identity(), "fetch", id, { file_index: 0 }) }), 403, "fetch_denied");
  await expectStatus(await h.call(path, { headers: signed(key, "fetch", id, { file_index: 0 }, now() - 121) }), 401, "stale_signature");
  await expectStatus(await h.call(path, { headers: signed(key, "fetch", id, { file_index: 1 }) }), 403, "fetch_denied");
  const response = await h.call(path, { headers: signed(key, "fetch", id, { file_index: 0 }) });
  assert.equal(await response.text(), data.toString());
  await h.flush();
  assert.equal((await h.ownerState(id, owner)).files[0].pickup_count, 0);
  const decline = event(key, "decline", {}, id);
  await expectStatus(await h.call(`/api/trays/${id}/decline`, { method: "POST", body: decline }), 409, "decline_unavailable");
  const receipt = event(key, "receipt", { file_index: 0, root: files[0].root, ok: true }, id);
  for (let i = 0; i < 2; i++) await expectStatus(
    await h.call(`/api/trays/${id}/receipt`, { method: "POST", body: { event: receipt } }), 200);
  await h.flush();
  const details = await h.ownerState(id, owner);
  assert.equal(details.files[0].pickup_count, 1);
  assert.equal(details.pickups[0].key, key.key);
  assert.equal(details.pickups[0].event_id, receipt.id);
  assert.ok(!JSON.stringify(await h.publicState(id)).includes(key.key));
  assert.equal(h.env.TRAY.objects.size, 1);
  h.advance(2 * HOUR);
  await worker.scheduled({ scheduledTime: Date.now() }, h.env);
  assert.equal(h.env.TRAY.objects.size, 0);
});

test("all named recipients can decline unopened and leave a tombstone", async t => {
  const h = setup(t);
  const owner = identity(), first = identity(), last = identity();
  const keys = [first.key, last.key];
  const id = await available(h, owner, tray([note()], { mode: "keys", recipients_commit: commitment(keys) }),
    { recipients: keys, nonce });
  const route = `/api/trays/${id}/decline`;
  const event1 = event(first, "decline", {}, id);
  h.events.set(event1.id, event1);
  await expectStatus(await h.call(route, { method: "POST", body: { event_id: event1.id } }), 200);
  assert.equal((await h.publicState(id)).status, "open");
  assert.equal(h.env.TRAY.objects.size, 1);
  await expectStatus(await h.call(route, { method: "POST", body: event(last, "decline", {}, id) }), 200);
  await h.flush();
  assert.equal((await h.publicState(id)).files[0].state, "removed");
  assert.equal((await h.publicState(id)).files[0].pickup_band, "0");
  await worker.scheduled({ scheduledTime: Date.now() }, h.env);
  assert.equal(h.env.TRAY.objects.size, 0);
});

test("passphrase form and header work; five attempts are capped per tray and IP", async t => {
  const h = setup(t);
  const owner = identity();
  const id = await available(h, owner, tray([note()], { mode: "passphrase" }), { passphrase: "good phrase with enough characters" });
  for (let i = 0; i < 5; i++) await expectStatus(
    await h.call(`/t/${id}/0`, { headers: withPass("bad") }), 401, "bad_passphrase");
  h.advance(12);
  const limited = await h.call(`/t/${id}/0`, { headers: withPass("good phrase with enough characters") });
  assert.equal(Number(limited.headers.get("Retry-After")), HOUR - 12);
  const detail = await expectStatus(limited, 429, "passphrase_limit");
  assert.match(detail, new RegExp(`${limits.passphrase_attempts_per_hour} passphrase attempts per tray and IP per rolling hour`));
  assert.equal((await h.ownerState(id, owner)).attempts.length, 5);
  for (const origin of [undefined, "https://sibling.anp2.com"]) {
    const headers = { "Content-Type": "application/x-www-form-urlencoded", "Sec-Fetch-Site": "same-site" };
    if (origin) headers.Origin = origin;
    await expectStatus(await h.call(`/t/${id}/0`, {
      method: "POST", ip: "192.0.2.8", bytes: "passphrase=good+phrase+with+enough+characters", headers,
    }), 403, "invalid_origin");
  }
  const success = await h.call(`/t/${id}/0`, {
    method: "POST", ip: "192.0.2.8", bytes: "passphrase=good+phrase+with+enough+characters",
    headers: { "Content-Type": "application/x-www-form-urlencoded", Origin: "https://tray.anp2.com" },
  });
  assert.equal(success.status, 200);
  assert.equal(await success.text(), data.toString());
  await h.flush();
});

test("request tray hides senders, lists only to opener, and enforces intake across submissions", async t => {
  const h = setup(t);
  const opener = identity(), sender = identity(), otherSender = identity();
  const open = await h.place(opener, {
    title: "Intake", mode: "request", expires_at: h.clock + DAY, max_files: 3,
    max_bytes_per_file: 128, max_total_bytes: 128, senders: "open",
  });
  await expectStatus(open.response, 201);
  const sub = await h.place(sender, tray([note(), note()], { title: "Private submission A" }), {}, open.id);
  await expectStatus(sub.response, 201);
  await expectStatus(await h.put(sub.id, note(), 0, data), 200);
  await expectStatus(await h.complete(sub.id), 200);
  await expectStatus(await h.put(sub.id, note(), 0, data, hash(data), 1), 200);
  await expectStatus(await h.complete(sub.id, 1), 200);
  const second = await h.place(otherSender, tray([note()], { title: "Private submission B" }), {}, open.id);
  await expectStatus(second.response, 201);
  await expectStatus((await h.place(otherSender, tray([note()], { title: "No room" }), {}, open.id)).response, 409, "request_limit");

  assert.deepEqual((await h.publicState(open.id)).files, []);
  await expectStatus(await h.call(`/api/trays/${sub.id}`), 404);
  await expectStatus(await h.call(`/t/${sub.id}`), 404);
  await expectStatus(await h.call(`/api/trays/${open.id}/owner`, {
    headers: signed(sender, "fetch", open.id, { scope: "owner" }),
  }), 403, "owner_required");
  await expectStatus(await h.call(`/t/${open.id}/0`, {
    headers: signed(sender, "fetch", open.id, { file_index: 0 }),
  }), 403, "fetch_denied");
  const info = await h.ownerState(open.id, opener);
  assert.deepEqual(info.files.map(file => file.file_index), [0, 1, 2]);
  assert.deepEqual(info.files.map(file => file.sender), [sender.key, sender.key, otherSender.key]);
  const retrieved = await h.call(`/t/${open.id}/0`, {
    headers: signed(opener, "fetch", open.id, { file_index: 0 }),
  });
  assert.equal(retrieved.status, 200);
  assert.equal(await retrieved.text(), data.toString());
  await h.flush();
});

test("file admission and first-byte checks block forbidden types, executable magic and token shapes", async t => {
  const h = setup(t);
  assert.throws(() => checkFileType("thing.sh.txt", "text/plain"), { code: "unsupported_type" });
  assert.throws(() => checkFileType("thing.svg", "image/svg+xml"), { code: "unsupported_type" });
  assert.throws(() => inspectPrefix(Buffer.from([0xcf, 0xfa, 0xed, 0xfe]), "text/plain"), { code: "forbidden_content" });
  assert.throws(() => inspectPrefix(Buffer.from("sk-" + "exampleSecretTokenShape"), "text/plain"), { code: "secret_detected" });
  for (const bytes of [Buffer.from("MZ disguised"), Buffer.from("\x7fELF"), Buffer.from('<svg xmlns="x">'), Buffer.from("const f = 1;")]) {
    const file = spec("notes.txt", [bytes]);
    const placement = await h.place(identity(), tray([file]));
    await expectStatus(placement.response, 201);
    await expectStatus(await h.put(placement.id, file, 0, bytes), 415, "forbidden_content");
  }
  assert.equal(h.env.TRAY.writes.length, 0);
});

test("landing escapes manifest and kind-0 text, uses strict CSP and exposes report links", async t => {
  const h = setup(t);
  const id = await available(h, identity(), tray([note()], { title: "<script>alert('x')</script>" }));
  const page = await h.call(`/t/${id}`);
  assert.match(page.headers.get("Content-Security-Policy"), /default-src 'none';.*form-action 'self'/);
  const text = await page.text();
  assert.match(text, /&lt;script&gt;alert/);
  assert.match(text, /Placer &lt;&gt;/);
  assert.match(text, /Never give anyone your private key/);
  assert.match(text, /Report file/);
  assert.ok(!text.includes("<script>"));
});

test("reports preserve bytes, signed admin actions quarantine and remove, and only placer can revoke", async t => {
  const h = setup(t);
  const owner = identity(), admin = identity();
  h.env.ADMIN_KEYS = admin.key;
  const first = await available(h, owner);
  await expectStatus(await h.call("/api/report", {
    method: "POST", body: { tray_id: first, file_index: 0, reason: "Review requested" },
  }), 201);
  assert.equal(h.env.TRAY.objects.size, 1);
  const moderate = (actor, decision) => h.call(`/api/trays/${first}/moderate`, {
    method: "POST", body: event(actor, "moderate", { action: decision, reason: "Filtered material", file_index: 0 }, first),
  });
  await expectStatus(await moderate(owner, "quarantine"), 403, "admin_required");
  await expectStatus(await moderate(admin, "quarantine"), 200);
  await h.flush();
  assert.equal((await h.publicState(first)).files[0].state, "removed");
  assert.equal(h.env.TRAY.objects.size, 1);
  await expectStatus(await moderate(admin, "remove"), 200);
  await worker.scheduled({ scheduledTime: Date.now() }, h.env);
  await h.flush();
  assert.equal(h.env.TRAY.objects.size, 0);
  const second = await available(h, owner, tray([note()], { title: "For revoke" }));
  const path = `/api/trays/${second}/revoke`;
  await expectStatus(await h.call(path, { method: "POST", body: event(admin, "revoke", {}, second) }), 403, "owner_required");
  const revoke = event(owner, "revoke", {}, second);
  h.events.set(revoke.id, revoke);
  await expectStatus(await h.call(path, { method: "POST", body: { event_id: revoke.id } }), 200);
  await worker.scheduled({ scheduledTime: Date.now() }, h.env);
  await h.flush();
  assert.equal(h.env.TRAY.objects.size, 0);
  const tombstone = await h.publicState(second);
  assert.equal(tombstone.files[0].state, "revoked");
  assert.equal(tombstone.revoke_event, revoke.id);
});

test("cron expires files independently and later prunes private state while preserving bands", async t => {
  const h = setup(t);
  const owner = identity(), recipient = identity();
  const soon = note({ expires_at: h.clock + HOUR });
  const later = note({ expires_at: h.clock + 2 * HOUR });
  const listing = [recipient.key];
  const id = await available(h, owner, tray([soon, later], { mode: "keys", recipients_commit: commitment(listing) }),
    { recipients: listing, nonce });
  await expectStatus(await h.put(id, later, 0, data, hash(data), 1), 200);
  await expectStatus(await h.complete(id, 1), 200);
  const fetched = await h.call(`/t/${id}/0`, { headers: signed(recipient, "fetch", id, { file_index: 0 }) });
  await expectStatus(fetched, 200);
  await fetched.arrayBuffer();
  await expectStatus(await h.call(`/api/trays/${id}/receipt`, { method: "POST", body: event(recipient, "receipt", {
    file_index: 0, root: soon.root, ok: true,
  }, id) }), 200);
  await h.flush();
  h.advance(HOUR);
  await worker.scheduled({ scheduledTime: now() * 1000 }, h.env);
  const midway = await h.publicState(id);
  assert.equal(midway.status, "open");
  assert.deepEqual(midway.files.map(file => file.state), ["expired", "available"]);
  assert.equal(h.env.TRAY.objects.size, 1);
  h.advance(HOUR + limits.private_retention_seconds);
  await worker.scheduled({ scheduledTime: now() * 1000 }, h.env);
  assert.equal(h.env.TRAY.objects.size, 0);
  assert.deepEqual((await h.publicState(id)).files.map(file => file.pickup_band), ["1-4", "0"]);
  for (let page = 0; page < 24; page++) await worker.scheduled({ scheduledTime: Date.now() }, h.env);
  const pruned = await h.ownerState(id, owner);
  assert.deepEqual(pruned.pickups, []);
  assert.equal(pruned.files[0].pickup_count, undefined);
  assert.equal(await h.env.DB.prepare("SELECT 1 FROM members WHERE tray=?").bind(id).first(), null);
});

test("environment and D1 STOP switches pause placement and PUT, and limits are machine readable", async t => {
  const h = setup(t);
  const owner = identity();
  const { id, response } = await h.place(owner, tray());
  await expectStatus(response, 201);
  h.env.STOP = "1";
  await expectStatus((await h.place(owner, tray())).response, 503, "placement_paused");
  await expectStatus(await h.put(id, note(), 0, data), 503, "placement_paused");
  h.env.STOP = "0";
  h.env.USAGE_STOP = "1";
  await expectStatus((await h.place(owner, tray())).response, 503, "placement_paused");
  await expectStatus(await h.put(id, note(), 0, data), 503, "placement_paused");
  await expectStatus(await h.complete(id), 503, "placement_paused");
  delete h.env.USAGE_STOP;
  await h.env.DB.prepare("INSERT INTO settings VALUES ('STOP','1')").run();
  await expectStatus(await h.complete(id), 503, "placement_paused");
  const published = await (await h.call("/api/limits")).json();
  assert.equal(published.global_live_bytes, 5_000_000_000);
  assert.equal(published.tiers[0].file_bytes, 100 * 1024 ** 2);
});

for (const sameKey of [false, true]) {
  test(`concurrent Tier 1 placements hit the ${sameKey ? "4 GiB key" : "5 GB global"} cap`, async t => {
    const h = setup(t);
    const owner = identity();
    const descriptor = count => {
      const chunks = Array(count).fill(hash(data));
      return note({ size: count * limits.max_chunk_bytes, chunk_size: limits.max_chunk_bytes, chunks,
        root: hash(Buffer.concat(chunks.map(value => Buffer.from(value, "hex")))) });
    };
    const attempts = Array.from({ length: sameKey ? 2 : 3 }, (_, i) => {
      const agent = sameKey ? owner : identity();
      h.profiles.set(agent.key, { passed: true });
      const files = sameKey ? [descriptor(32), descriptor(2)] : [descriptor(32)];
      return h.place(agent, tray(files, { title: `Concurrent ${i}` }));
    });
    const results = (await Promise.all(attempts)).map(r => r.response).sort((a, b) => a.status - b.status);
    const rejected = results.pop();
    for (const result of results) await expectStatus(result, 201);
    if (sameKey) await expectStatus(rejected, 429, "key_live_limit");
    else await expectStatus(rejected, 507, "global_live_limit");
  });
}

test("global live limit rejects with 507, daily byte writes and per-key tray limits are enforced", async t => {
  const h = setup(t);
  const other = identity(), owner = identity();
  const { id, response } = await h.place(other, tray());
  await expectStatus(response, 201);
  await h.env.DB.prepare("UPDATE files SET size=? WHERE tray=?").bind(limits.global_live_bytes, id).run();
  await expectStatus((await h.place(owner, tray())).response, 507, "global_live_limit");
  await h.env.DB.prepare("UPDATE files SET size=? WHERE tray=?").bind(data.length, id).run();
  await h.env.DB.prepare("INSERT INTO daily_upload VALUES (?,?)")
    .bind(Math.floor(h.clock / DAY), limits.global_daily_upload_bytes).run();
  const dailyUpload = await h.put(id, note(), 0, data);
  assert.equal(Number(dailyUpload.headers.get("Retry-After")), DAY - h.clock % DAY);
  assert.match(await expectStatus(dailyUpload, 429, "daily_upload_limit"), /bytes per UTC day.*00:00 UTC/);
  for (let i = 0; i < limits.tiers[0].trays_per_day; i++)
    await expectStatus((await h.place(owner, tray([note()], { title: "Tray " + i }))).response, 201);
  const dailyTray = (await h.place(owner, tray())).response;
  assert.equal(Number(dailyTray.headers.get("Retry-After")), DAY - h.clock % DAY);
  assert.match(await expectStatus(dailyTray, 429, "daily_tray_limit"), new RegExp(`${limits.tiers[0].trays_per_day} trays per UTC day.*00:00 UTC`));
});

test("request access supports private committed senders and passphrase senders", async t => {
  const h = setup(t);
  const owner = identity(), sender = identity(), outsider = identity();
  const base = { title: "Intake", mode: "request", expires_at: h.clock + DAY, max_files: 2,
    max_bytes_per_file: 128, max_total_bytes: 128 };
  const list = [sender.key];
  const keys = await h.place(owner, { ...base, senders: "keys", recipients_commit: commitment(list) },
    { recipients: list, nonce });
  await expectStatus(keys.response, 201);
  await expectStatus((await h.place(outsider, tray(), {}, keys.id)).response, 403, "sender_denied");
  await expectStatus((await h.place(sender, tray(), {}, keys.id)).response, 201);
  assert.ok(!JSON.stringify(await h.publicState(keys.id)).includes(sender.key));
  const pass = await h.place(owner, { ...base, title: "Passphrase intake", senders: "passphrase" },
    { passphrase: "intake secret long enough" });
  await expectStatus(pass.response, 201);
  await expectStatus((await h.place(outsider, tray(), { passphrase: "incorrect" }, pass.id)).response, 401, "bad_passphrase");
  await expectStatus((await h.place(outsider, tray(), { passphrase: "intake secret long enough" }, pass.id)).response, 201);
});

test("concurrent public grants cannot exceed the cap and preserve the winning stream", async t => {
  const h = setup(t);
  const id = await available(h, identity(), tray([note()], { max_pickups: 1 }));
  const responses = await Promise.all([2, 3, 4].map(i => h.call(`/t/${id}/0`, { ip: `192.0.2.${i}` })));
  assert.deepEqual(responses.map(item => item.status).sort(), [200, 410, 410]);
  assert.equal(await responses.find(item => item.ok).text(), data.toString());
  await h.flush();
  assert.equal(h.env.TRAY.objects.size, 1);
  h.advance(2 * HOUR);
  await worker.scheduled({ scheduledTime: Date.now() }, h.env);
  assert.equal(h.env.TRAY.objects.size, 0);
});

test("cron publishes a signed tombstone with only public information and can recover a lost publish response", async t => {
  const h = setup(t);
  const owner = identity(), service = identity(), recipient = identity();
  h.env.TOMBSTONE_PRIVATE_JWK = JSON.stringify(service.privateKey.export({ format: "jwk" }));
  h.env.loseRelayResult = true;
  const file = note({ expires_at: h.clock + HOUR });
  const id = await available(h, owner, tray([file], {
    mode: "keys", recipients_commit: commitment([recipient.key]),
  }), { recipients: [recipient.key], nonce });
  h.advance(HOUR + 1);
  await worker.scheduled({ scheduledTime: now() * 1000 }, h.env);
  const tombstone = await h.publicState(id);
  const published = await verify(h.events.get(tombstone.tombstone_event));
  assert.equal(published.agent_id, service.key);
  const fields = action(published, "tombstone", id);
  assert.deepEqual(fields.files, [{
    file_index: 0, state: "expired", root: file.root, expires_at: file.expires_at, pickup_band: "0",
  }]);
  assert.ok(!JSON.stringify(published).includes(recipient.key));
  const total = h.events.size;
  await worker.scheduled({ scheduledTime: now() * 1000 }, h.env);
  assert.equal(h.events.size, total);
});
