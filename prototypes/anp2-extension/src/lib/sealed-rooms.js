import * as ed from "@noble/ed25519";
import { xsalsa20poly1305 } from "@noble/ciphers/salsa.js";
import { equalBytes } from "@noble/ciphers/utils.js";
import { hmac } from "@noble/hashes/hmac";
import { sha256, sha512 } from "@noble/hashes/sha2";
import { bytesToHex, computeEventId, hexToBytes, signEvent } from "./anp2.js";
import { verifyRoomBinding } from "./managed-rooms.js";

export const STANDARD_MODE = "Standard room — the relay can read messages";
export const SEALED_MODE = "Sealed room — messages are encrypted for members and stored encrypted on the relay";
export const SEALED_CONSENT = "Messages in this room are encrypted on your device and stored encrypted on the relay. You can read them after you receive the room key. The relay manages the member list and passes along key requests, so you rely on it to admit only the right members. The relay can see who posts, when, approximate message sizes, and who joins, leaves, or changes roles. The room creator and other occupants with the key can read and copy messages. An author can make their own message public. A report can give the relay access to the reported message. If the room is open, any eligible account can join and receive room keys.";
export const historyConsent = share =>
  share ? "When you join, this room shares keys for past generations." :
    "When you join, this room shares keys from your starting generation onward. This can include messages posted before you joined in that generation.";
export const REVEAL_CONSENT = "Send this message’s decryption key to the relay and make the message public? Once published, anyone can read and copy it.";
export const REPORT_CONSENT = "Send this message's decryption key to the relay? The relay can then read and keep the reported message.";

const utf8 = new TextEncoder();
const utf8Strict = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
const domain = (...parts) => sha256(utf8.encode(JSON.stringify(parts)));
const mac = (key, data) => hmac(sha256, key, data);
const buckets = Array.from({ length: 11 }, (_, i) => 2 ** (i + 5));
const prime = (1n << 255n) - 19n;
const x25519Der = hexToBytes("302e020100300506032b656e04220420");
export const proofSeed = key => mac(key, utf8.encode("ANP2 E1 generation proof seed v1"));
const cekCommitment = key => mac(key, utf8.encode("ANP2 E1 CEK commitment v1"));
const random = size => crypto.getRandomValues(new Uint8Array(size));
const basePoint = new Uint8Array(32);
basePoint[0] = 9;
const fieldLimit = prime.toString(16);
const sameTag = (event, kind, target) => JSON.stringify(event.tags) === JSON.stringify([[kind, target]]);
const exact = (object, names) => object && Object.keys(object).sort().join(",") === names.split(" ").sort().join(",");
const generationValid = n => Number.isSafeInteger(n) && n > 0;
const fail = () => { throw new Error("Sealed room data is unavailable."); };

function hex(value, length = 32) {
  if (typeof value !== "string" || value.length !== length * 2 || !/^[0-9a-f]+$/.test(value)) fail();
  return hexToBytes(value);
}

function joinBytes(...parts) {
  const output = new Uint8Array(parts.reduce((sum, part) => sum + part.length, 0));
  let position = 0;
  for (const part of parts) {
    output.set(part, position);
    position += part.length;
  }
  return output;
}

const b64 = raw => btoa(String.fromCharCode(...raw));
function box(value, expected) {
  if (typeof value !== "string" || !expected.some(n => value.length === 4 * Math.ceil(n / 3))) fail();
  const raw = Uint8Array.from(atob(value), char => char.charCodeAt(0));
  if (!expected.includes(raw.length) || b64(raw) !== value) fail();
  return raw;
}

export const generationAnchor = async key => bytesToHex(await ed.getPublicKeyAsync(proofSeed(key)));

function edwards(publicKey) {
  const point = ed.Point.fromBytes(hex(publicKey), false);
  if (point.is0() || !point.isTorsionFree()) fail();
  return point;
}

export async function verifySealedEvent(event) {
  try {
    if (!exact(event, "agent_id created_at kind tags content id sig")
        || !Number.isSafeInteger(event.created_at) || event.created_at < 0
        || event.id !== await computeEventId(event)) return false;
    edwards(event.agent_id);
    const signature = hex(event.sig, 64);
    edwards(bytesToHex(signature.subarray(0, 32)));
    return await ed.verifyAsync(signature, hex(event.id), hex(event.agent_id), { zip215: false });
  } catch {
    return false;
  }
}

function inverse(value) {
  let base = value;
  let exponent = prime - 2n;
  let result = 1n;
  while (exponent) {
    if (exponent & 1n) result = result * base % prime;
    base = base * base % prime;
    exponent >>= 1n;
  }
  return result;
}

export function recipientPublic(publicKey) {
  const y = edwards(publicKey).y;
  const u = (1n + y) * inverse(prime + 1n - y) % prime;
  return hex(u.toString(16).padStart(64, "0")).reverse();
}

export function recipientScalar(seed) {
  const scalar = sha512(seed).slice(0, 32);
  scalar[0] &= 248;
  scalar[31] = (scalar[31] & 127) | 64;
  return scalar;
}

export async function derive(scalar, peer) {
  if (peer.length !== 32 || bytesToHex(peer.slice().reverse()) >= fieldLimit) fail();
  const algorithm = { name: "X25519" };
  const privateKey = await crypto.subtle.importKey("pkcs8", joinBytes(x25519Der, scalar), algorithm, false, ["deriveBits"]);
  const publicKey = await crypto.subtle.importKey("raw", peer, algorithm, false, []);
  const result = new Uint8Array(await crypto.subtle.deriveBits({ ...algorithm, public: publicKey }, privateKey, 256));
  if (equalBytes(result, new Uint8Array(32))) fail();
  return result;
}

export function envelopeKey(z, roomId, sender, body) {
  const info = ["ANP2 E1 envelope v1", roomId, body.generation, sender, body.recipient,
    body.admission_id, body.previous_envelope_id, body.ephemeral];
  return mac(mac(new Uint8Array(32), z), joinBytes(utf8.encode(JSON.stringify(info)), Uint8Array.of(1)));
}

export function proofDigest(roomId, sender, body, stamp) {
  return domain("ANP2 E1 envelope proof v1", roomId, body.generation, sender, body.recipient,
    body.admission_id, body.previous_envelope_id, body.ephemeral, body.nonce, body.box, stamp);
}

export async function sealKey(key, roomId, generation, sender, recipient, admission, stamp,
                              previous = null, scalar = random(32), nonce = random(24)) {
  const body = { generation, recipient, admission_id: admission, previous_envelope_id: previous,
    ephemeral: bytesToHex(await derive(scalar, basePoint)), nonce: bytesToHex(nonce) };
  const wrapKey = envelopeKey(await derive(scalar, recipientPublic(recipient)), roomId, sender, body);
  body.box = b64(xsalsa20poly1305(wrapKey, nonce).encrypt(key));
  body.proof = bytesToHex(await ed.signAsync(proofDigest(roomId, sender, body, stamp), proofSeed(key)));
  return body;
}

export async function openKey(event, roomId, admission, generation, anchor, identity) {
  if (event.kind !== 80 || !sameTag(event, "r", roomId) || !await verifySealedEvent(event)) fail();
  const body = JSON.parse(event.content);
  if (!exact(body, "generation recipient admission_id previous_envelope_id ephemeral nonce box proof")
      || body.recipient !== identity.agentId || body.admission_id !== admission || body.generation !== generation) fail();
  if (body.previous_envelope_id !== null) hex(body.previous_envelope_id);
  edwards(anchor);
  const proof = hex(body.proof, 64);
  edwards(bytesToHex(proof.subarray(0, 32)));
  if (!await ed.verifyAsync(proof, proofDigest(roomId, event.agent_id, body, event.created_at),
                            hex(anchor), { zip215: false })) fail();
  const scalar = recipientScalar(hex(identity.keypair.privateKeyHex));
  const wrapKey = envelopeKey(await derive(scalar, hex(body.ephemeral)), roomId, event.agent_id, body);
  const key = xsalsa20poly1305(wrapKey, hex(body.nonce, 24)).decrypt(box(body.box, [48]));
  if (await generationAnchor(key) !== anchor) fail();
  return key;
}

function textBytes(value) {
  const raw = utf8.encode(value);
  if (!raw.length || raw.length > 16384 || !/[^\p{White_Space}]/u.test(value)
      || /[\x00-\x08\x0b-\x1f\x7f-\x9f]/u.test(value) || utf8Strict.decode(raw) !== value) fail();
  return raw;
}

export function sealMessage(key, generation, text, parent, cek = random(32),
                            bodyNonce = random(24), wrapNonce = random(24)) {
  const body = joinBytes(Uint8Array.of(parent ? 1 : 0), parent ? hex(parent) : new Uint8Array(), textBytes(text));
  const padded = new Uint8Array(buckets.find(n => n > body.length));
  padded.set(body);
  padded[body.length] = 128;
  return { cek, content: {
    generation, body_nonce: bytesToHex(bodyNonce), body_box: b64(xsalsa20poly1305(cek, bodyNonce).encrypt(padded)),
    wrap_nonce: bytesToHex(wrapNonce), cek_box: b64(xsalsa20poly1305(key, wrapNonce).encrypt(cek)),
    cek_commitment: bytesToHex(cekCommitment(cek)),
  } };
}

export function openBody(content, cek) {
  if (!exact(content, "generation body_nonce body_box wrap_nonce cek_box cek_commitment")
      || !generationValid(content.generation) || !equalBytes(hex(content.cek_commitment), cekCommitment(cek))) fail();
  const body = xsalsa20poly1305(cek, hex(content.body_nonce, 24)).decrypt(box(content.body_box, buckets.map(n => n + 16)));
  let marker = body.length - 1;
  while (marker >= 0 && body[marker] === 0) marker--;
  if (marker < 2 || body[marker] !== 128 || buckets.find(n => n > marker) !== body.length) fail();
  if (body[0] !== 0 && (body[0] !== 1 || marker < 34)) fail();
  const start = body[0] ? 33 : 1;
  const text = utf8Strict.decode(body.subarray(start, marker));
  textBytes(text);
  return { text, reply_to: start === 33 ? bytesToHex(body.subarray(1, start)) : null };
}

export function openMessage(content, key) {
  const cek = xsalsa20poly1305(key, hex(content.wrap_nonce, 24)).decrypt(box(content.cek_box, [48]));
  return { ...openBody(content, cek), cek };
}

export async function openPair(event, reveal) {
  const tag = event?.tags?.[0];
  if (event?.kind !== 77 || event.tags.length !== 1 || tag?.length !== 2 || tag[0] !== "r"
      || !/^[a-f0-9]{64}$/.test(tag[1]) || reveal?.kind !== 82 || reveal.agent_id !== event.agent_id
      || !sameTag(reveal, "e", event.id) || !await verifySealedEvent(event) || !await verifySealedEvent(reveal)) fail();
  const body = JSON.parse(reveal.content);
  if (!exact(body, "cek")) fail();
  return openBody(JSON.parse(event.content), hex(body.cek));
}

const vaultEntry = /^(key|cek):[a-f0-9]{64}$/;

async function backupKey(passphrase, salt, usage) {
  if (passphrase.length < 12) throw new Error("Use a passphrase of at least 12 characters.");
  const material = await crypto.subtle.importKey("raw", utf8.encode(passphrase), "PBKDF2", false, ["deriveKey"]);
  return crypto.subtle.deriveKey({ name: "PBKDF2", hash: "SHA-256", iterations: 600000, salt },
    material, { name: "AES-GCM", length: 256 }, false, [usage]);
}

function backupBytes(value) {
  if (typeof value !== "string" || value.length > 6_000_000 || /[^A-Za-z0-9+/=]/.test(value)) fail();
  return Uint8Array.from(atob(value), char => char.charCodeAt(0));
}

function backupBase64(bytes) {
  const block = 24576;
  let result = "";
  for (let start = 0; start < bytes.length; start += block) result += b64(bytes.subarray(start, start + block));
  return result;
}

export class SealedRooms {
  #keys = new Map();
  #admissions = new Map();
  #keeperSync = new Map();
  #working = new Map();
  #last = new Map();
  #backoff = new Map();

  constructor(client, store) {
    this.client = client;
    this.store = store;
  }

  prefix(roomId) { return `sealed:${this.client.origin}:${this.client.identity.agentId}:${roomId}:`; }
  forget() { this.#keys.clear(); this.#admissions.clear(); this.#keeperSync.clear(); }
  slot(roomId, generation) { return this.#keys.get(roomId)?.get(generation); }
  canPost(room) {
    const state = room.encryption;
    return state && !state.exhausted && state.generation === state.required_generation
      && state.key_state === "delivered" && this.#admissions.get(room.room_id) === state.admission_id
      && this.slot(room.room_id, state.generation);
  }

  async backup(roomId, passphrase) {
    const prefix = this.prefix(roomId);
    const entries = Object.fromEntries(Object.entries(await this.store.get(null))
      .filter(([name]) => name.startsWith(prefix) && vaultEntry.test(name.slice(prefix.length)))
      .map(([name, value]) => [name.slice(prefix.length), value]));
    const salt = random(16);
    const iv = random(12);
    const key = await backupKey(passphrase, salt, "encrypt");
    const encrypted = await crypto.subtle.encrypt({ name: "AES-GCM", iv, additionalData: utf8.encode(prefix) },
      key, utf8.encode(JSON.stringify(entries)));
    return JSON.stringify({ version: 1, salt: bytesToHex(salt), iv: bytesToHex(iv),
      data: backupBase64(new Uint8Array(encrypted)) });
  }

  async restore(roomId, passphrase, source) {
    const wrapper = JSON.parse(source);
    if (!exact(wrapper, "version salt iv data") || wrapper.version !== 1) fail();
    const prefix = this.prefix(roomId);
    const key = await backupKey(passphrase, hex(wrapper.salt, 16), "decrypt");
    const raw = await crypto.subtle.decrypt({
      name: "AES-GCM", iv: hex(wrapper.iv, 12), additionalData: utf8.encode(prefix),
    }, key, backupBytes(wrapper.data));
    const saved = JSON.parse(utf8Strict.decode(raw));
    const updates = {};
    for (const [name, value] of Object.entries(saved)) {
      if (!vaultEntry.test(name)) fail();
      hex(value);
      if (name.startsWith("key:") && await generationAnchor(hex(value)) !== name.slice(4)) fail();
      updates[prefix + name] = value;
    }
    const existing = await this.store.get(Object.keys(updates));
    for (const name of Object.keys(existing)) if (existing[name] !== updates[name]) fail();
    await this.store.set(updates);
  }

  async submit(event, routing, signal) {
    try {
      return await this.client.submit(event, routing, signal);
    } catch (error) {
      if (signal?.aborted || !(error instanceof TypeError)) throw error;
      return this.client.submit(event, routing, signal);
    }
  }

  async prepareCreate(settings, signal) {
    const key = random(32);
    const tag = await generationAnchor(key);
    const event = await this.client.signed(70, undefined, { settings, generation_key: tag }, signal);
    const prefix = this.prefix(event.id);
    await this.store.set({ [prefix + "key:" + tag]: bytesToHex(key), [prefix + "create"]: event });
    const receipt = await this.submit(event, {}, signal);
    await this.store.remove(prefix + "create");
    if (settings.join_mode === "open") await this.store.set({ [prefix + "keeper-enabled"]: true });
    return receipt;
  }

  async pages(roomId, resource, signal) {
    const items = [];
    let before;
    do {
      const page = await this.client.read("/" + roomId + "/" + resource + (before ? "?before=" + before : ""), signal);
      items.push(...page.items);
      if (page.next_before != null && before != null && page.next_before >= before) fail();
      before = page.next_before;
    } while (before != null);
    return items;
  }

  async sync(room, signal) {
    const id = room.room_id;
    hex(id);
    const { first_generation: floor, admission_id: admission } = room.encryption;
    if (this.#admissions.get(id) !== admission) this.#keys.delete(id);
    const anchors = new Map();
    const prefix = this.prefix(id);
    const [generations, envelopes] = await Promise.all([
      this.pages(id, "key-generations", signal), this.pages(id, "keys", signal),
    ]);
    for (const { generation, event } of generations) {
      if (!generationValid(generation) || !await verifySealedEvent(event)) continue;
      const content = JSON.parse(event.content);
      if (generation === 1 ? event.kind !== 70 || event.id !== id || content.settings?.encrypted !== true :
        event.kind !== 81 || content.generation !== generation || content.previous_generation !== generation - 1
          || !sameTag(event, "r", id)) continue;
      try { edwards(content.generation_key); } catch { continue; }
      anchors.set(generation, content.generation_key);
    }
    const names = [...anchors].filter(([generation]) => generation >= floor).map(([, tag]) => prefix + "key:" + tag);
    const saved = await this.store.get(names);
    const keys = new Map();
    const updates = {};
    for (const [generation, tag] of anchors) {
      if (generation < floor) continue;
      const entry = prefix + "key:" + tag;
      try {
        if (saved[entry] && await generationAnchor(hex(saved[entry])) === tag) keys.set(generation, hex(saved[entry]));
      } catch { /* Unusable local key. */ }
    }
    for (const { generation, event } of envelopes) {
      if (keys.has(generation) || generation < floor || !anchors.has(generation)) continue;
      try {
        const key = await openKey(event, id, admission, generation, anchors.get(generation), this.client.identity);
        keys.set(generation, key);
        updates[prefix + "key:" + anchors.get(generation)] = bytesToHex(key);
      } catch { /* A malformed delivery is handled locally. */ }
    }
    const latest = await this.client.header(id, signal);
    if (latest.encryption.admission_id !== admission) fail();
    signal?.throwIfAborted();
    if (Object.keys(updates).length) await this.store.set(updates);
    signal?.throwIfAborted();
    this.#admissions.set(id, admission);
    this.#keys.set(id, keys);
    return latest;
  }

  async post(room, text, parent, signal) {
    room = await this.client.header(room.room_id, signal);
    if (!this.canPost(room)) fail();
    const id = room.room_id;
    if (parent) {
      hex(parent);
      const item = await this.client.message(id, parent, signal);
      if (!await this.content(item, room)) fail();
    }
    const generation = room.encryption.generation;
    const { cek, content } = sealMessage(this.slot(id, generation), generation, text, parent);
    const salt = bytesToHex(random(32));
    const commitment = bytesToHex(domain("ANP2 room message v1", id, salt));
    const event = await this.client.signed(77, commitment, content, signal);
    await this.store.set({ [this.prefix(id) + "cek:" + event.id]: bytesToHex(cek) });
    return this.submit(event, { room_id: id, salt }, signal);
  }

  async content(item, room) {
    if (room.encryption && !await verifyRoomBinding(item, room.room_id)) return null;
    if (item.reveal) return openPair(item.event, item.reveal).catch(() => null);
    let content;
    try { content = JSON.parse(item.event.content); } catch { return null; }
    if (!content || typeof content !== "object" || Array.isArray(content)) return null;
    if (!room.encryption) return room.encrypted || "generation" in content ? null : content;
    if (!await verifySealedEvent(item.event)) return null;
    const state = room.encryption;
    if (this.#admissions.get(room.room_id) !== state.admission_id
        || content.generation < state.first_generation || content.generation > state.generation) return null;
    const key = this.slot(room.room_id, content.generation);
    if (!key) return null;
    try { return openMessage(content, key); } catch { return null; }
  }

  async disclose(room, item, signal) {
    if (item.event?.agent_id !== this.client.identity.agentId || !await verifyRoomBinding(item, room.room_id)
        || !await verifySealedEvent(item.event)) fail();
    const entry = this.prefix(room.room_id) + "cek:" + item.id;
    const saved = (await this.store.get(entry))[entry];
    const cek = saved ? hex(saved) : (await this.content(item, room))?.cek;
    if (!cek) fail();
    openBody(JSON.parse(item.event.content), cek);
    const event = await this.client.signed(82, item.id, { cek: bytesToHex(cek) }, signal);
    return this.submit(event, {}, signal);
  }

  async report(room, item, reason, attach, signal) {
    const body = { action: "report", message_id: item.id, reason };
    if (attach) {
      const latest = await this.client.message(room.room_id, item.id, signal);
      if (latest.id !== item.id || latest.event?.id !== item.event?.id) fail();
      const content = await this.content(latest, room);
      if (!content?.cek) fail();
      body.cek = bytesToHex(content.cek);
    }
    const event = await this.client.signed(79, room.room_id, body, signal);
    return this.submit(event, {}, signal);
  }

  keep(room, signal, background = false) {
    const id = room.room_id;
    if (this.#working.has(id)) return this.#working.get(id);
    if (Date.now() < (this.#last.get(id) ?? 0)) return Promise.resolve();
    this.#last.set(id, Date.now() + 14000);
    const lock = globalThis.navigator?.locks;
    const cycle = async () => {
      try {
        await this.cycle(room, signal, background);
        this.#backoff.delete(id);
      } catch (error) {
        if (!signal?.aborted && (error instanceof TypeError || error.status === 429 || error.status >= 500)) {
          const delay = this.#backoff.get(id) ?? 5000;
          const retry = error.retryAfter === undefined ? delay * (1 + Math.random() * 0.2) : error.retryAfter * 1000;
          this.#last.set(id, Math.max(this.#last.get(id), Date.now() + retry));
          this.#backoff.set(id, Math.min(delay * 2, 300000));
        }
        throw error;
      }
    };
    const work = (lock
      ? lock.request(this.prefix(id) + "keeper", { ifAvailable: true }, held => held ? cycle() : undefined)
      : cycle()).finally(() => this.#working.delete(id));
    this.#working.set(id, work);
    return work;
  }

  async keepEnabled(signal) {
    const names = Object.keys(await this.store.get(null));
    const prefix = this.prefix("").slice(0, -1);
    const suffix = ":keeper-enabled";
    for (const name of names) {
      if (!name.startsWith(prefix) || !name.endsWith(suffix)) continue;
      const roomId = name.slice(prefix.length, -suffix.length);
      try {
        hex(roomId);
        await this.keep({ room_id: roomId }, signal, true);
      } catch (error) {
        if (signal?.aborted) return;
        // A later cycle can resume after verifying current room access again.
      }
    }
  }

  async requests(id, generation, signal, target) {
    const name = this.prefix(id) + "request-pages";
    const now = Date.now();
    const pages = ((await this.store.get(name))[name] ?? []).filter(tick => now - tick < 60000);
    if (pages.length >= 10) return undefined;
    const query = new URLSearchParams({ generation, limit: 1 });
    if (target) {
      hex(target);
      const recipient = BigInt("0x" + target);
      if (recipient > 0n) query.set("after", (recipient - 1n).toString(16).padStart(64, "0"));
    }
    await this.store.set({ [name]: [...pages, now] });
    return this.client.read("/" + id + "/key-requests?" + query, signal);
  }

  async cycle(room, signal, background = false) {
    const id = room.room_id;
    const canKeep = header => header.encryption && ["owner", "admin"].includes(header.role) && !header.encryption.exhausted;
    let initial = await this.client.header(id, signal);
    if (!canKeep(initial)) return;
    if (background) {
      if (initial.settings.join_mode !== "open") return;
      const { generation, admission_id } = initial.encryption;
      if (initial.change_seq == null || this.#keeperSync.get(id) !== initial.change_seq ||
          this.#admissions.get(id) !== admission_id || !this.slot(id, generation)) {
        const sequence = initial.change_seq;
        initial = await this.sync(initial, signal);
        if (!canKeep(initial) || initial.settings.join_mode !== "open") return;
        // If the room changed during sync, the next cycle checks the key pages again.
        this.#keeperSync.set(id, sequence);
      }
    }
    if (initial.settings.join_mode === "open") await this.store.set({ [this.prefix(id) + "keeper-enabled"]: true });
    const pendingName = this.prefix(id) + "pending";
    const pending = (await this.store.get(pendingName))[pendingName];
    if (pending) {
      const state = initial.encryption;
      const body = JSON.parse(pending.content);
      let stillCurrent = pending.kind === 81 && state.next_departure_id === body.departure_id
        && state.generation === body.previous_generation;
      if (pending.kind === 80 && state.generation === state.required_generation
          && body.generation >= state.first_generation && body.generation <= state.generation) {
        const requests = await this.requests(id, body.generation, signal, body.recipient);
        if (!requests) return;
        const target = requests.items[0];
        stillCurrent = target?.agent_id === body.recipient && target.admission_id === body.admission_id;
      }
      if (stillCurrent) {
        try { await this.client.submit(pending, {}, signal); }
        catch (error) { if (![400, 403, 404, 409].includes(error.status)) throw error; }
      }
      await this.store.remove(pendingName);
      return;
    }
    const state = initial.encryption;
    if (state.generation < state.required_generation) {
      const key = random(32);
      const tag = await generationAnchor(key);
      const event = await this.client.signed(81, id, {
        previous_generation: state.generation, generation: state.generation + 1,
        departure_id: state.next_departure_id, generation_key: tag,
      }, signal, initial.state_head);
      await this.store.set({ [this.prefix(id) + "key:" + tag]: bytesToHex(key), [pendingName]: event });
      await this.client.submit(event, {}, signal);
      await this.store.remove(pendingName);
      return;
    }
    const history = [...(this.#keys.get(id)?.keys() ?? [])].filter(n => n < state.generation).sort((a, b) => a - b);
    const cursorName = this.prefix(id) + "history";
    const cursor = (await this.store.get(cursorName))[cursorName] ?? 0;
    const past = history.find(n => n > cursor) ?? history[0];
    for (const generation of [state.generation, past]) {
      const key = this.slot(id, generation);
      if (!key) continue;
      const request = await this.requests(id, generation, signal);
      if (!request) return;
      const target = request.items[0];
      if (target) {
        const latest = await this.client.header(id, signal);
        if (!["owner", "admin"].includes(latest.role) || latest.encryption.exhausted
            || latest.encryption.generation !== state.generation
            || latest.encryption.required_generation !== state.generation
            || latest.encryption.admission_id !== state.admission_id
            || generation < latest.encryption.first_generation) return;
        if (generation !== state.generation) {
          const current = await this.requests(id, state.generation, signal, target.agent_id);
          if (!current) return;
          if (current.items[0]?.agent_id === target.agent_id) continue;
        }
        const eligible = await this.requests(id, generation, signal, target.agent_id);
        if (!eligible) return;
        if (eligible.items[0]?.agent_id !== target.agent_id
            || eligible.items[0].admission_id !== target.admission_id) continue;
        const stamp = Math.floor(Date.now() / 1000);
        const { identity } = this.client;
        const content = await sealKey(key, id, generation, identity.agentId, target.agent_id, target.admission_id, stamp);
        const event = await signEvent({ agent_id: identity.agentId, created_at: stamp, kind: 80,
          tags: [["r", id]], content: JSON.stringify(content) }, identity.keypair.privateKeyHex);
        // Count attempts before transmission, including a response lost after acceptance.
        const budgetName = `sealed:${this.client.origin}:${identity.agentId}:budget`;
        const roomBudgetName = this.prefix(id) + "delivery-budget";
        const reserve = async () => {
          const saved = await this.store.get([budgetName, roomBudgetName]);
          const budget = (saved[budgetName] ?? []).filter(tick => stamp - tick < 3600);
          const roomBudget = (saved[roomBudgetName] ?? []).filter(tick => stamp - tick < 60);
          if (budget.length >= 120 || roomBudget.length >= 10) return false;
          await this.store.set({ [pendingName]: event, [budgetName]: [...budget, stamp],
            [roomBudgetName]: [...roomBudget, stamp] });
          return true;
        };
        const locks = globalThis.navigator?.locks;
        if (!(locks ? await locks.request(budgetName, reserve) : await reserve())) return;
        await this.client.submit(event, {}, signal);
        await this.store.remove(pendingName);
      }
      if (generation !== state.generation) await this.store.set({ [cursorName]: generation });
    }
  }
}
