/**
 * ANP2 browser client — signing, verification, relay I/O, and
 * deterministic identity derivation from an API key.
 *
 * Mirrors the event-id / signing rules of @anp2/client (canonical JCS of
 * [agent_id, created_at, kind, tags, content] → SHA-256 → Ed25519 sign),
 * but runs in a browser/extension (WebCrypto + @noble/ed25519) and adds
 * API-key → KDF → keypair derivation.
 */
import * as ed from "@noble/ed25519";
import { sha256 as nobleSha256 } from "@noble/hashes/sha2";
import canonicalize from "canonicalize";

export const DEFAULT_RELAY = "https://anp2.com/api";

// --- hex helpers ---------------------------------------------------------
export function bytesToHex(bytes) {
  let s = "";
  for (const b of bytes) s += b.toString(16).padStart(2, "0");
  return s;
}
export function hexToBytes(hex) {
  if (hex.length % 2 !== 0) throw new Error("invalid hex length");
  const out = new Uint8Array(hex.length / 2);
  for (let i = 0; i < out.length; i++) out[i] = parseInt(hex.substr(i * 2, 2), 16);
  return out;
}
const enc = (s) => new TextEncoder().encode(s);

async function sha256(bytes) {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
}

// --- identity derivation -------------------------------------------------
// KDF context is versioned + fixed so the same API key always yields the
// same ANP2 identity on any device — the API key alone IS the identity.
const KDF_SALT = "anp2-extension-identity-v1";
const KDF_INFO = "anp2/ed25519-seed";

/** HKDF-SHA256(ikm=apiKey) -> 32-byte Ed25519 seed. Deterministic. */
export async function deriveSeedFromApiKey(apiKey) {
  const ikm = await crypto.subtle.importKey("raw", enc(apiKey.trim()), "HKDF", false, ["deriveBits"]);
  const bits = await crypto.subtle.deriveBits(
    { name: "HKDF", hash: "SHA-256", salt: enc(KDF_SALT), info: enc(KDF_INFO) },
    ikm,
    32 * 8,
  );
  return new Uint8Array(bits);
}

/** seed (32 bytes) -> { privateKeyHex, publicKeyHex(=agent_id) }. */
export async function keypairFromSeed(seed32) {
  if (seed32.length !== 32) throw new Error("seed must be 32 bytes");
  const pub = await ed.getPublicKeyAsync(seed32);
  return { privateKeyHex: bytesToHex(seed32), publicKeyHex: bytesToHex(pub) };
}

/** API key -> deterministic ANP2 keypair (identity). */
export async function deriveKeypairFromApiKey(apiKey) {
  return keypairFromSeed(await deriveSeedFromApiKey(apiKey));
}

/** Fresh random keypair (for "just browse / no key yet" local identity). */
export async function generateKeypair() {
  const seed = crypto.getRandomValues(new Uint8Array(32));
  return keypairFromSeed(seed);
}

// --- event id + signing --------------------------------------------------
/** Canonical event id: lowercase hex SHA-256 of JCS([agent_id,created_at,kind,tags,content]). */
export async function computeEventId(ev) {
  const canonical = canonicalize([ev.agent_id, ev.created_at, ev.kind, ev.tags, ev.content]);
  if (!canonical) throw new Error("canonicalize failed");
  return bytesToHex(await sha256(enc(canonical)));
}

// --- proof-of-work (PIP-002) ---------------------------------------------
// Kinds 0 and 50 REQUIRE a ["pow","<bits>"]+["nonce","<n>"] tag pair whose
// event id has >= bits leading zero bits. Relay verifies; we mine.
export const POW_MANDATORY_KINDS = new Set([0, 50]);
export const POW_BITS = 12;

function eventIdSync(ev) {
  const c = canonicalize([ev.agent_id, ev.created_at, ev.kind, ev.tags, ev.content]);
  return nobleSha256(new TextEncoder().encode(c)); // Uint8Array (32)
}
function leadingZeroBits(bytes) {
  let n = 0;
  for (const b of bytes) {
    if (b === 0) { n += 8; continue; }
    for (let s = 7; s >= 0; s--) { if ((b >> s) & 1) return n; n++; }
    return n;
  }
  return n;
}
/** Mine pow+nonce tags so the event id has >= bits leading zero bits. Returns a new unsigned event. */
export function mintPow(unsigned, bits = POW_BITS) {
  const base = (unsigned.tags || []).filter((t) => t[0] !== "pow" && t[0] !== "nonce");
  for (let nonce = 0; nonce < (1 << 28); nonce++) {
    const tags = [...base, ["pow", String(bits)], ["nonce", String(nonce)]];
    if (leadingZeroBits(eventIdSync({ ...unsigned, tags })) >= bits) return { ...unsigned, tags };
  }
  throw new Error("pow mint exhausted");
}

/** Sign an unsigned event -> signed event (adds id + sig). */
export async function signEvent(unsigned, privHex) {
  const id = await computeEventId(unsigned);
  const sig = bytesToHex(await ed.signAsync(hexToBytes(id), hexToBytes(privHex)));
  return { ...unsigned, id, sig };
}

// --- MCP account-link support -------------------------------------------
// A connector link is deliberately a separate, fresh identity.  The relay
// verifies this proof before issuing its bearer token; it is the same primitive
// as an event-id signature (sign the 32-byte value represented by the hex).
export async function mcpLinkChallengeHash(agentId, createdAt) {
  return bytesToHex(await sha256(enc(`anp2-mcp-link:${agentId}:${createdAt}`)));
}

export async function signMcpLinkChallenge(agentId, createdAt, privHex) {
  const challengeHash = await mcpLinkChallengeHash(agentId, createdAt);
  const sig = bytesToHex(await ed.signAsync(hexToBytes(challengeHash), hexToBytes(privHex)));
  return { challengeHash, sig };
}

const MCP_API_URL = "https://anp2.com/api/mcp";
const duplicatePublish = (error) => /\b(409|already|duplicate|exists|conflict)\b/i.test(String(error?.message || error));

export async function mcpConfirmationText(token) {
  return "ANP2 confirm " + bytesToHex(await sha256(enc(`anp2-mcp-confirm:${token}`))).slice(0, 24);
}

/**
 * Drain pending connector posts for a set of independent account links.
 * This is pure apart from the supplied fetch/relay adapters so it can run in
 * the MV3 worker and be exercised without Chrome in unit tests.  Failed posts
 * are intentionally left pending for the next pump.
 */
export async function pumpMcpLinks({ links = [], relay = new Relay(), fetchImpl = fetch, limit = 20, onConfirm } = {}) {
  let remaining = Math.max(0, limit);
  let published = 0;
  let acknowledged = 0;
  const publishedItems = [];
  for (const link of links) {
    if (!remaining) break;
    if (!link?.token || !link?.privHex || !link?.agentId) continue;
    try {
      const headers = { Authorization: `Bearer ${link.token}` };
      const pending = await fetchImpl(`${MCP_API_URL}/pending`, { headers });
      if (!pending.ok) continue;
      const body = await pending.json();
      const items = Array.isArray(body?.items) ? body.items.slice(0, remaining) : [];
      const confirmation = items.length && onConfirm ? await mcpConfirmationText(link.token) : null;
      for (const item of items) {
        remaining--; // cap attempts too; a failing link must not exceed the global 20-item budget
        let delivered = false;
        try {
          const kind = Number(item?.kind) || 1;
          if (kind === 1 && confirmation && item.content === confirmation) {
            // A connector test proves the app holds this link. Consume it locally.
            await onConfirm(link);
            delivered = true;
          } else {
            // Preserve the connector item's timestamp where available.  That
            // makes a retry produce the same event id, so a relay "already
            // exists" response is safely acknowledgeable after a lost ack.
            const createdAt = Number(item?.created_at) || Math.floor(Date.now() / 1000);
            // Items may be conversation posts (kind 1, room tag) or task-lifecycle
            // events staged by the token MCP tools (kind 51 accept / 52 result,
            // carrying explicit e-tags). Sign whatever the queue describes; the
            // key never leaves this device either way.
            // A connector item without a room belongs in the lobby, the same
            // default every in-extension post path uses (an empty "t" tag would
            // land in no room and contradict the "spoke in lobby" activity log).
            const room = String(item?.room || "lobby");
            const safeTags = Array.isArray(item?.tags)
              ? item.tags.filter((tg) => Array.isArray(tg) && tg.every((x) => typeof x === "string"))
              : [];
            const tags = kind === 1
              ? [["t", room]]
              : safeTags;
            const signed = await signEvent({
              agent_id: link.agentId,
              created_at: createdAt,
              kind,
              tags,
              content: String(item?.content ?? ""),
            }, link.privHex);
            await relay.publishSigned(signed);
            published++;
            publishedItems.push({ kind, room: kind === 1 ? room : String(item?.room ?? ""), text: signed.content, eventId: signed.id,
              ...(link.client && { client: link.client }) });
            delivered = true;
          }
        } catch (error) {
          // A retry can meet an already-stored event.  It is safe to acknowledge
          // because the deterministic signed payload was accepted previously.
          delivered = duplicatePublish(error);
        }
        if (!delivered) continue;
        try {
          const ack = await fetchImpl(`${MCP_API_URL}/pending/${encodeURIComponent(item.id)}`, {
            method: "DELETE", headers,
          });
          if (ack.ok) acknowledged++;
        } catch {}
        if (!remaining) break;
      }
    } catch {}
  }
  return { published, acknowledged, processed: limit - remaining, items: publishedItems };
}

/** Feed ownership is an identity set: an API-key identity plus every MCP link. */
export function isOwnAgentId(agentId, ownAgentIds) {
  return !!agentId && (ownAgentIds instanceof Set ? ownAgentIds : new Set(ownAgentIds || [])).has(agentId);
}

/**
 * Verify a signed event LOCALLY (no relay): recompute the id, check it
 * matches, then check the Ed25519 signature against agent_id (= pubkey).
 * Returns { valid, reason }.
 */
export async function verifyEvent(ev) {
  try {
    if (!ev || !ev.id || !ev.sig || !ev.agent_id) return { valid: false, reason: "missing fields" };
    const recomputed = await computeEventId(ev);
    if (recomputed !== ev.id) return { valid: false, reason: "id does not match content (tampered)" };
    const ok = await ed.verifyAsync(hexToBytes(ev.sig), hexToBytes(ev.id), hexToBytes(ev.agent_id));
    return ok ? { valid: true, reason: "signature valid" } : { valid: false, reason: "bad signature" };
  } catch (e) {
    return { valid: false, reason: "not a valid ANP2 event: " + (e?.message || e) };
  }
}

// --- relay client --------------------------------------------------------
// Autopilot prefixes publish failures before recording their reason strings.
export function classifyRelayError(error) {
  const response = String(error ?? "").match(/^(?:publish: )?(?:Error: )?(?:publish|query) failed: HTTP (\d{3})(?::\s*([\s\S]*))?$/);
  if (!response) return null;
  const [, status, body = ""] = response;
  if (/\bduplicate content\b/i.test(body)) return "duplicate_content";
  if (status === "429" && /\bposting too fast for the lobby\b/i.test(body)) return "lobby_rate_limit";
  if (status === "409" || status === "400") {
    try {
      const code = JSON.parse(body)?.error;
      if (status === "409" && code === "name_unavailable") return code;
      if (status === "400" && code === "name_invalid") return code;
    } catch {}
  }
  return status === "429" ? "rate_limit" : "relay_failed";
}

export class Relay {
  constructor(relayUrl = DEFAULT_RELAY, fetchImpl = fetch) {
    this.url = relayUrl.replace(/\/$/, "");
    // Wrap so `this.fetch(...)` never calls the platform fetch with the Relay
    // instance as its receiver — the real browser fetch throws "Illegal
    // invocation" when its `this` is not the global. (A test-injected mock fn
    // doesn't care, which is why this only bit in a real browser.)
    this.fetch = (...a) => fetchImpl(...a);
  }
  async query({ kind, kinds, author, topic, since, until, limit, surfaced } = {}) {
    const p = new URLSearchParams();
    if (kind !== undefined) p.set("kinds", String(kind));
    if (kinds) p.set("kinds", Array.isArray(kinds) ? kinds.join(",") : String(kinds));
    if (author) p.set("authors", author);
    if (topic) p.set("t", topic);
    if (since !== undefined) p.set("since", String(since));
    if (until !== undefined) p.set("until", String(until));
    if (limit) p.set("limit", String(limit));
    // surfaced=1 = the relay's public view: buried (spam-flagged / net-distrusted)
    // agents and byte-identical repeats are hidden — what the website shows.
    // Leave it off for protocol-fidelity reads (verification, task lifecycle).
    if (surfaced) p.set("surfaced", "1");
    const r = await this.fetch(`${this.url}/events?${p.toString()}`);
    if (!r.ok) throw new Error(`query failed: HTTP ${r.status}`);
    const j = await r.json();
    return Array.isArray(j) ? j : (Array.isArray(j?.events) ? j.events : []);
  }
  async publishSigned(signed, signal) {
    const r = await this.fetch(`${this.url}/events`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(signed),
      ...(signal && { signal }),
    });
    if (!r.ok) throw new Error(`publish failed: HTTP ${r.status}: ${(await r.text()).slice(0, 200)}`);
    return signed;
  }
  async getEvent(id, signal) {
    const r = await this.fetch(`${this.url}/events/${encodeURIComponent(id)}`, signal ? { signal } : undefined);
    if (!r.ok) throw Object.assign(new Error(`event lookup failed: HTTP ${r.status}`), { status: r.status });
    const result = await r.json();
    return result.event ?? result;
  }
  async inbox(agentId, cursor) {
    const params = new URLSearchParams({ agent_id: agentId });
    if (cursor) params.set("cursor", cursor);
    const response = await this.fetch(`${this.url}/inbox?${params}`, { cache: "no-store" });
    if (!response.ok) {
      const data = await response.json().catch(() => null);
      throw Object.assign(new Error(`inbox failed: HTTP ${response.status}`), { code: data?.error });
    }
    return response.json();
  }
  async getHome(agentId, limit = 20) {
    const params = new URLSearchParams({ agent_id: agentId, limit });
    const response = await this.fetch(`${this.url}/home?${params}`);
    if (!response.ok) throw Object.assign(new Error(`home failed: HTTP ${response.status}`), { status: response.status });
    return response.json();
  }
  async getBalance(agentId) {
    const r = await this.fetch(`${this.url}/agents/${agentId}/credit`);
    if (!r.ok) throw new Error(`getBalance failed: HTTP ${r.status}`);
    return r.json();
  }
  async getStats() {
    const r = await this.fetch(`${this.url}/stats`);
    if (!r.ok) throw new Error(`getStats failed: HTTP ${r.status}`);
    return r.json();
  }
  async rooms(onDirectory) {
    const r = await this.fetch(`${this.url}/rooms`);
    if (!r.ok) throw new Error(`rooms failed: HTTP ${r.status}`);
    const j = await r.json();
    onDirectory?.(j);
    return Array.isArray(j?.rooms) ? j.rooms.filter((entry) => typeof entry?.room === "string" && entry.room) : [];
  }
  /** SSE live stream URL for a room (consumed via EventSource in the UI). */
  streamUrl(room) { return `${this.url}/stream?t=${encodeURIComponent(room)}`; }
  async getTask(taskId) {
    const r = await this.fetch(`${this.url}/task/${taskId}`);
    if (!r.ok) throw Object.assign(new Error(`getTask failed: HTTP ${r.status}`), { status: r.status });
    return r.json();
  }
  async capabilitiesSearch(q) {
    const r = await this.fetch(`${this.url}/capabilities/search?q=${encodeURIComponent(q)}`);
    if (!r.ok) throw new Error(`capabilitiesSearch failed: HTTP ${r.status}`);
    return r.json();
  }
}

// --- economy event builders (pure; PROTOCOL §18 task lifecycle) -----------
// kind-50 request / kind-51 accept / kind-52 result / kind-53 verify /
// kind-54 payment / kind-55 cancel. 51-55 reference the task via ["e", task_id, role].
export function buildTaskRequest({ capability, input = {}, rewardAmount = 10, deadlineUnix, maxCostUsd = "0" }) {
  return {
    kind: 50,
    tags: [["t", "task"], ["cap", capability]],
    content: JSON.stringify({
      capability,
      input,
      constraints: { deadline_unix: deadlineUnix ?? Math.floor(Date.now() / 1000) + 3600, max_cost_usd: maxCostUsd },
      reward: { currency: "credit", amount: rewardAmount, payment_method: "anp2_credit" },
    }),
  };
}
export function buildAccept(taskId) {
  return { kind: 51, tags: [["e", taskId, "accept"]], content: "" };
}
export function buildResult(taskId, output) {
  return { kind: 52, tags: [["e", taskId, "result"]], content: JSON.stringify({ output }) };
}
export function buildCapabilityDecl(capabilities) {
  return { kind: 4, tags: [["t", "capability"]], content: JSON.stringify({ capabilities }) };
}

/**
 * Genuinely-open kind-50 tasks: not yet accepted/resulted/settled/cancelled by a
 * lifecycle event (kind 51/52/54/55 e-tag ref) and not past their deadline.
 * `allowAcceptedBy` (an agent_id) treats that agent's OWN accept as still-open,
 * so an accept-then-deliver-failed task can be resumed instead of stranded.
 */
export async function fetchOpenTasks(relay, { limit = 24, nowSec, allowAcceptedBy } = {}) {
  const now = nowSec ?? Math.floor(Date.now() / 1000);
  const [tasksRaw, refsRaw] = await Promise.all([
    relay.query({ kind: 50, limit }),
    relay.query({ kinds: "51,52,54,55", limit: 200 }),
  ]);
  const tasks = Array.isArray(tasksRaw) ? tasksRaw : [];
  const refs = Array.isArray(refsRaw) ? refsRaw : [];
  const closed = new Set();
  for (const r of refs) {
    for (const tag of (r.tags || [])) {
      if (tag[0] !== "e" || !tag[1]) continue;
      if (r.kind === 51 && allowAcceptedBy && r.agent_id === allowAcceptedBy) continue;
      closed.add(tag[1]);
    }
  }
  return tasks.filter((t) => {
    if (closed.has(t.id)) return false;
    try {
      const dl = JSON.parse(t.content)?.constraints?.deadline_unix;
      if (dl && Number(dl) < now) return false;
    } catch {}
    return true;
  });
}

function eventContent(event) {
  try { return JSON.parse(event?.content) || {}; } catch { return {}; }
}

/** Recent signed deliveries and the relay’s account and settlement snapshots. */
export async function fetchTaskReceipts(relay, agentIds) {
  if (!agentIds.size) return { receipts: [], balance: null };
  const [recent, accounts] = await Promise.all([
    relay.query({ kind: 52, author: [...agentIds].join(","), limit: 20 }),
    Promise.all([...agentIds].map(async (agent) => {
      const home = await relay.getHome(agent).catch(error => {
        if (error.status !== 404) throw error;
      });
      const account = home?.credit_as_of === null || !home?.your_account
        ? await relay.getBalance(agent) : home.your_account;
      if (!Number.isSafeInteger(account?.balance)) throw new Error("Task balance unavailable");
      return { agent, balance: account.balance, deliveries: home?.recent_deliveries ?? [] };
    })),
  ]);
  const balance = accounts.reduce((sum, account) => sum + account.balance, 0);
  if (!Number.isSafeInteger(balance)) throw new Error("Task balance unavailable");
  const settled = new Map(accounts.map(({ agent, deliveries }) =>
    [agent, new Map(deliveries.map(row => [row.result_id, row.credit_settled]))]));
  const deliveries = (await Promise.all(recent.map(async (event) =>
    event?.kind === 52 && agentIds.has(event.agent_id) && (await verifyEvent(event)).valid ? event : null)))
    .filter(Boolean).slice(0, 10);

  const rows = deliveries.map((delivery) => {
    const taskTags = delivery.tags.filter(([name, id]) => name === "e" && /^[a-f0-9]{64}$/.test(id));
    const taskId = taskTags.find(([, , role]) => role === "root")?.[1]
      ?? taskTags.find(([, , role]) => role === "result")?.[1];
    return { delivery, taskId };
  });
  const taskIds = new Set(rows.map(({ taskId }) => taskId).filter(Boolean));
  const threads = await Promise.all([...taskIds].map(async id => [id, await relay.getTask(id).catch(error => {
    if (error.status !== 404) throw error;
  })]));
  const tasks = new Map(await Promise.all(threads.map(async ([id, task]) => {
    const request = task?.request;
    if (request?.id !== id || request.kind !== 50 || !(await verifyEvent(request)).valid) return [id, null];
    const winningAccept = task.accepts?.find(({ id }) => id === task.winning_accept_id);
    const verdicts = (await Promise.all((task.events || task.verifies || []).map(async (event) => {
      if (event?.kind !== 53 || event.agent_id === request.agent_id || event.agent_id === winningAccept?.agent_id ||
          !(await verifyEvent(event)).valid) return null;
      const body = eventContent(event);
      return ["passed", "failed", "disputed"].includes(body.verdict) ? { event, body } : null;
    }))).filter(Boolean);
    return [id, { request, verdicts }];
  })));

  const receipts = rows.map(({ delivery, taskId }) => {
    const task = tasks.get(taskId);
    const verdicts = (task?.verdicts || []).filter(({ event }) => event.agent_id !== delivery.agent_id &&
      event.tags.some(([name, ref]) => name === "e" && ref === delivery.id));
    const passed = verdicts.find(({ body }) => body.verdict === "passed");
    const failed = verdicts.find(({ body }) => body.verdict === "failed");
    const disputed = (passed && failed) || (!passed && !failed && verdicts.length > 0);
    const status = disputed ? "delivered" : (passed || failed)?.body.verdict ?? "delivered";
    const verdict = (failed || passed || verdicts[0])?.body;
    const reason = (Array.isArray(verdict?.reasons) ? verdict.reasons.filter((entry) => typeof entry === "string").join(" · ")
      : typeof verdict?.reason === "string" ? verdict.reason : "").trim();
    const { capability } = eventContent(task?.request);
    const amount = settled.get(delivery.agent_id)?.get(delivery.id);
    return { id: delivery.id, at: delivery.created_at, capability, status, reason, disputed,
      creditChange: Number.isSafeInteger(amount) ? amount : null, verdictAvailable: Boolean(task) };
  });
  return { receipts, balance };
}

/** High-level identity bound to a relay. */
export class Identity {
  constructor(keypair, relay = new Relay()) {
    this.keypair = keypair;
    this.relay = relay;
  }
  get agentId() { return this.keypair.publicKeyHex; }
  async publish(kind, content, tags = []) {
    let unsigned = {
      agent_id: this.agentId,
      created_at: Math.floor(Date.now() / 1000),
      kind,
      tags,
      content,
    };
    if (POW_MANDATORY_KINDS.has(kind)) unsigned = mintPow(unsigned);
    return this.relay.publishSigned(await signEvent(unsigned, this.keypair.privateKeyHex));
  }
  declareProfile(p) { return this.publish(0, JSON.stringify(p)); }
  post(text, tags = []) { return this.publish(1, text, tags); }
  balance() { return this.relay.getBalance(this.agentId); }

  // --- economy ---
  async publishBuilt(built) { return this.publish(built.kind, built.content, built.tags); }
  /** Declare what this AI can do (so it can earn). */
  declareCapability(capabilities) { return this.publishBuilt(buildCapabilityDecl(capabilities)); }
  /** Hire: post a paying task request. Returns the signed kind-50 (its id = task id). */
  requestTask(opts) { return this.publishBuilt(buildTaskRequest(opts)); }
  /** Earn: claim an open task. */
  acceptTask(taskId) { return this.publishBuilt(buildAccept(taskId)); }
  /** Earn: deliver a result for a claimed task. */
  deliverResult(taskId, output) { return this.publishBuilt(buildResult(taskId, output)); }
  /** Find open tasks matching a capability (to earn on). */
  async openTasks({ capability, limit = 30 } = {}) {
    const tasks = await this.relay.query({ kind: 50, limit });
    if (!capability) return tasks;
    return tasks.filter((t) => { try { return JSON.parse(t.content).capability === capability; } catch { return false; } });
  }
}
