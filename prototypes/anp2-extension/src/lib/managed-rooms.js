import * as ed from "@noble/ed25519";
import { bytesToHex, hexToBytes, mintPow, signEvent, verifyEvent } from "./anp2.js";

const idPattern = /^[a-f0-9]{64}$/;
const fragmentPattern = /^#?([a-f0-9]{64})\.([A-Za-z0-9_-]{42}[AEIMQUYcgkosw048])$/;
export const PUBLICATION_NOTICE = "Room settings can change later, and each message keeps the publication time set when it was written as its original deadline.";

export function sameRoomConsent(before, after) {
  return ["room_id", "invite_id", "link_id", "title", "description", "role", "visibility",
    "reveal_days", "require_approval", "expires_at", "encrypted", "share_history", "settings_id"].every(field => before[field] === after[field]) &&
    before.guide?.text === after.guide?.text;
}

export const canManageRoom = (role) => role === "owner" || role === "admin";
export const canWriteRoom = (role) => canManageRoom(role) || role === "member";
export const canRemoveFromRoom = (role, targetRole) =>
  canManageRoom(role) && targetRole !== "owner" && (role === "owner" || targetRole !== "admin");

export function roomAssistantText(item, allowLocked = false) {
  if (item?.type !== "message") return null;
  // Only use this with verified items from the authenticated member feed.
  // Missing publication metadata is treated as locked.
  if (!Number.isInteger(item.published_at) && allowLocked !== true) return null;
  return item.decrypted?.text ?? JSON.parse(item.event.content).text ?? null;
}

export const roomAssistantKey = (agentId, ai, roomId) => `managedRoomAI:${agentId}:${ai}:${roomId}`;

export function roomSettingsInput({ title, description, welcome, listed, visibility, reveal_days, join_mode, members_can_invite, show_stub_author, encrypted, share_history }) {
  return { title: title.trim(), description, ...(welcome === undefined ? {} : { welcome }), listed, visibility,
    reveal_days: visibility === "timed" ? Number(reveal_days) : null,
    join_mode, members_can_invite, show_stub_author,
    ...(encrypted && { encrypted: true, share_history: share_history !== false }) };
}

export function importRoomLink(text, origin) {
  let fragment = text.trim();
  if (fragment.includes("/")) {
    const url = new URL(fragment);
    if (url.origin !== origin || url.username || url.password || url.pathname !== "/rooms/join" || url.search) {
      throw new Error("Invalid ANP2 room link.");
    }
    fragment = url.hash;
  }
  const match = fragmentPattern.exec(fragment);
  if (!match) throw new Error("Invalid ANP2 room link.");
  return { roomId: match[1], code: match[2] };
}

async function hash(bytes) {
  return bytesToHex(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)));
}

function domain(...parts) {
  return hash(new TextEncoder().encode(JSON.stringify(parts)));
}

function roomPath(id) {
  if (!idPattern.test(id)) throw new Error("Invalid ANP2 room ID.");
  return "/" + id;
}

export class RoomHTTPError extends Error {
  constructor(status, code, retryAfter) {
    super(`Room request failed (HTTP ${status}).`);
    this.name = "RoomHTTPError";
    this.status = status;
    this.code = code;
    this.retryAfter = retryAfter;
  }
}

export class RoomReadBackoff {
  until = 0;
  #delay = 20000;
  #path;

  check() {
    if (Date.now() < this.until) {
      throw new RoomHTTPError(429, "room_rate_limit", (this.until - Date.now()) / 1000);
    }
  }

  wait(retryAfter, path) {
    this.until = Math.max(this.until, Date.now() + Math.max(1000, (retryAfter ?? this.#delay / 1000) * 1000));
    this.#delay = Math.min(this.#delay * 2, 300000);
    this.#path = path;
  }

  success(started, path) {
    if (path === this.#path && started >= this.until) {
      this.#delay = 20000;
      this.#path = undefined;
    }
  }
}

export function roomPoll(document, backoff) {
  let timer;
  let next;
  let due;
  function arm() {
    clearTimeout(timer);
    if (!next || document.hidden) return;
    timer = setTimeout(() => {
      if (document.hidden || Date.now() < Math.max(due, backoff.until)) return arm();
      const run = next;
      next = undefined;
      run?.();
    }, Math.min(2 ** 31 - 1, Math.max(0, due - Date.now(), backoff.until - Date.now())));
  }
  document.addEventListener("visibilitychange", arm);
  return {
    schedule(run, delay) {
      next = run;
      due = Date.now() + delay;
      arm();
    },
    clear() { next = undefined; clearTimeout(timer); },
    close() {
      this.clear();
      document.removeEventListener("visibilitychange", arm);
    },
  };
}

// One shared inbox per signing key serves both the badge and the room screens.
export class RoomInvitations {
  #entries = new Map();
  #lastPoll = -Infinity;

  constructor(relay, backoff) {
    this.relay = relay;
    this.backoff = backoff;
  }

  update(identities, active) {
    const keys = new Set(identities.map(({ identity }) => identity.agentId));
    for (const [id, entry] of this.#entries) {
      if (!keys.has(id)) {
        entry.controller.abort();
        entry.client.clear();
        this.#entries.delete(id);
      }
    }
    for (const { identity, label } of identities) {
      const previous = this.#entries.get(identity.agentId);
      if (previous) {
        previous.label = label;
        continue;
      }
      const controller = new AbortController();
      const client = new ManagedRooms(this.relay, identity, controller.signal, { backoff: this.backoff });
      this.#entries.set(identity.agentId, { label, client, controller, at: -Infinity });
    }
    this.active = this.#entries.get(active);
  }

  get entries() { return [...this.#entries.values()]; }
  get invitations() {
    return this.entries.flatMap(entry => (entry.data?.invitations ?? [])
      .filter(invite => !invite.expires_at || invite.expires_at * 1000 > Date.now())
      .map(invite => ({ invite, entry })));
  }

  invalidate(entry) {
    entry.at = -Infinity;
    entry.pending = undefined;
  }

  read(entry, maxAge = 0) {
    if (entry.data && Date.now() - entry.at < maxAge) return Promise.resolve(entry.data);
    if (entry.pending) return entry.pending;
    const pending = entry.client.mine(entry.controller.signal).then(data => {
      if (entry.pending === pending) entry.data = data;
      return data;
    }).finally(() => {
      if (entry.pending === pending) {
        entry.at = Date.now();
        entry.pending = undefined;
      }
    });
    entry.pending = pending;
    return pending;
  }

  async poll() {
    const now = Date.now();
    if (now - this.#lastPoll < 25000 || this.backoff.until > now) return;
    const inactive = this.entries.filter(entry => entry !== this.active && !entry.pending && now - entry.at >= 120000)
      .sort((a, b) => a.at - b.at)[0];
    const active = this.active;
    const activeDue = active && !active.pending && now - active.at >= (inactive ? 50000 : 25000);
    const entry = activeDue ? active : inactive;
    if (!entry) return;
    this.#lastPoll = now;
    await this.read(entry);
  }
}

export class ManagedRooms {
  #token;
  #expiry = 0;
  #generation = 0;
  #invalidToken;
  #lastLinkSecond;
  #mode = new Map();

  #auth;

  constructor(relay, identity, signal, { tokenStore, backoff = new RoomReadBackoff() } = {}) {
    this.relay = relay;
    this.identity = identity;
    this.origin = new URL(relay.url).origin;
    this.signal = signal;
    this.tokenStore = tokenStore;
    this.backoff = backoff;
  }

  clear() {
    this.#token = undefined;
    this.#expiry = 0;
    this.#generation++;
    this.#auth = undefined;
  }

  async request(path, { body, authorization, signal } = {}) {
    signal?.throwIfAborted();
    const read = !body || path.startsWith("/auth/");
    if (read) this.backoff.check();
    const started = Date.now();
    const headers = new Headers();
    if (authorization) headers.set("Authorization", authorization);
    if (body) headers.set("Content-Type", "application/json");
    const response = await this.relay.fetch(this.relay.url + "/rooms" + path, {
      method: body ? "POST" : "GET", headers, body: body ? JSON.stringify(body) : undefined,
      signal, cache: "no-store", credentials: "omit", redirect: "error", referrerPolicy: "no-referrer",
    });
    if (!response.ok) {
      const data = await response.json().catch(() => undefined);
      const header = response.headers.get("Retry-After");
      const seconds = /^\d+$/.test(header ?? "") ? Number(header) : (Date.parse(header) - Date.now()) / 1000;
      const retryAfter = Number.isFinite(seconds) ? Math.max(0, seconds) : undefined;
      if (read && response.status === 429) this.backoff.wait(retryAfter, path);
      throw new RoomHTTPError(response.status, data?.detail?.code, retryAfter);
    }
    if (read) this.backoff.success(started, path);
    return response.json();
  }

  async bearer(signal) {
    signal?.throwIfAborted();
    if (this.#token && this.#expiry > Date.now() / 1000 + 5) return this.#token;
    const auth = this.#auth ??= this.authorize(this.signal ?? signal);
    try {
      const token = await auth;
      signal?.throwIfAborted();
      return token;
    } finally {
      if (this.#auth === auth) this.#auth = undefined;
    }
  }

  async authorize(signal) {
    const generation = this.#generation;
    if (!this.identity) throw new Error("Select a signing identity to read member rooms.");
    const agent_id = this.identity.agentId;
    const cached = this.tokenStore && await this.tokenStore.get();
    signal?.throwIfAborted();
    if (generation !== this.#generation) throw new DOMException("Room read ended", "AbortError");
    if (cached?.agentId === agent_id && cached.token && cached.token !== this.#invalidToken && cached.expiry > Date.now() / 1000 + 5) {
      this.#token = cached.token;
      this.#expiry = cached.expiry;
      return this.#token;
    }
    const challenge = await this.request("/auth/challenge", { body: { agent_id }, signal });
    if (challenge.origin !== this.origin) throw new Error("Room challenge origin mismatch.");
    const signed = await domain("ANP2 room auth v1", this.origin, agent_id, challenge.nonce, challenge.expires_at);
    const sig = bytesToHex(await ed.signAsync(hexToBytes(signed), hexToBytes(this.identity.keypair.privateKeyHex)));
    const result = await this.request("/auth/token", { body: { agent_id, nonce: challenge.nonce, sig }, signal });
    if (signal?.aborted || generation !== this.#generation) throw new DOMException("Room read ended", "AbortError");
    this.#token = result.access_token;
    this.#expiry = result.expires_at;
    await this.tokenStore?.set({ agentId: agent_id, token: this.#token, expiry: this.#expiry });
    return this.#token;
  }

  async read(path, signal) {
    this.backoff.check();
    const token = await this.bearer(signal);
    const request = value => this.request(path, { authorization: "Bearer " + value, signal });
    try {
      return await request(token);
    } catch (error) {
      if (error.status !== 401) throw error;
      if (this.#token === token) {
        this.#invalidToken = token;
        this.clear();
        await this.tokenStore?.remove();
      }
      const renewed = await this.bearer(signal);
      try {
        return await request(renewed);
      } catch (error) {
        if (error.status === 401 && this.#token === renewed) {
          this.#invalidToken = renewed;
          this.clear();
          await this.tokenStore?.remove();
        }
        throw error;
      }
    }
  }

  directory(signal) { return this.request("", { signal }); }
  commonGuide(signal) { return this.request("/guide", { signal }); }
  guide(room, member, signal) {
    const path = roomPath(room) + "/guide";
    return member ? this.read(path, signal) : this.request(path, { signal });
  }
  mine(signal) { return this.read("/mine", signal); }
  async header(room, signal) {
    const value = await this.read(roomPath(room), signal);
    const sealed = value.settings?.encrypted === true;
    if (value.room_id !== room || sealed !== Boolean(value.encryption)
        || (this.#mode.has(room) && this.#mode.get(room) !== sealed)) {
      throw new RoomHTTPError(409, "room_conflict");
    }
    return value;
  }
  members(room, signal) { return this.read(roomPath(room) + "/members", signal); }
  admissions(room, signal) { return this.read(roomPath(room) + "/admissions", signal); }
  message(room, id, signal) { return this.read(roomPath(room) + "/messages" + roomPath(id), signal); }
  feed(room, before, signal) {
    return this.read(roomPath(room) + "/feed" + (before ? "?before=" + before : ""), signal);
  }
  history(room, before, signal) {
    return this.read(roomPath(room) + "/history" + (before ? "?before=" + before : ""), signal);
  }
  publicFeed(room, before, signal) {
    return this.request(roomPath(room) + "/public-feed" + (before ? "?before=" + before : ""), { signal });
  }

  async linkPreview(link, signal) {
    const preview = await this.request("/invite-preview", { authorization: "RoomInvite " + link.code, signal });
    if (preview.room_id !== link.roomId) throw new Error("This invitation does not match the link.");
    return preview;
  }

  async signed(kind, commitment, content, signal, stateHead) {
    if (!this.identity) throw new Error("Select a signing identity first.");
    // Mutations advance a relay-ordered (second, ID) tuple. Use a fresh
    // second when the header already shows a mutation in the current one.
    const now = Math.floor(Date.now() / 1000);
    const issuingLink = kind === 73 && content.action === "link";
    if (kind === 74 || stateHead?.created_at === now || (issuingLink && this.#lastLinkSecond === now)) {
      await new Promise(resolve => setTimeout(resolve, 1000 - Date.now() % 1000));
    }
    signal?.throwIfAborted();
    const unsigned = {
      agent_id: this.identity.agentId, created_at: Math.floor(Date.now() / 1000),
      kind, tags: kind === 70 ? [] : [[kind === 82 ? "e" : "r", commitment]], content: JSON.stringify(content),
    };
    if (issuingLink) this.#lastLinkSecond = unsigned.created_at;
    return signEvent(kind === 70 ? mintPow(unsigned) : unsigned, this.identity.keypair.privateKeyHex);
  }

  submit(event, routing, signal) {
    return this.request("/events", { body: { event, ...routing }, signal });
  }

  async write(kind, commitment, content, routing, signal, stateHead) {
    return this.submit(await this.signed(kind, commitment, content, signal, stateHead), routing, signal);
  }

  control(kind, room, content, signal, stateHead) {
    roomPath(room);
    return this.write(kind, room, content, {}, signal, stateHead);
  }

  create(settings, signal) {
    return this.write(70, undefined, { settings }, {}, signal);
  }

  settings(room, settings, signal) {
    return this.control(71, room.room_id, {
      settings, previous_settings_id: room.settings_id, reveal_existing: false,
    }, signal, room.state_head);
  }

  join(room, action, consent, signal, revision) {
    if (consent !== true || !["open", "request"].includes(action)) throw new Error("Room join requires consent.");
    return this.control(74, room, { action, ...(action === "request" && { role: "member" }),
      ...(revision && { expected_settings_id: revision }) }, signal);
  }

  async issueLink(room, options, signal) {
    const { code } = await this.control(73, room, { action: "link", ...options }, signal);
    if (!code) throw new Error("Invite link could not be recovered.");
    return `${this.origin}/rooms/join#${room}.${code}`;
  }

  decide(room, requestId, decision, signal) {
    return this.control(75, room.room_id, { request_id: requestId, decision }, signal, room.state_head);
  }

  leave(room, signal) {
    return this.control(76, room.room_id, { action: "leave" }, signal, room.state_head);
  }

  remove(room, target, signal) {
    return this.control(76, room.room_id, { action: "remove", target }, signal, room.state_head);
  }

  async accept(preview, link, consent, signal) {
    if (consent !== true) throw new Error("Review and accept the invitation before signing.");
    roomPath(preview.room_id);
    const revision = preview.encrypted ? { expected_settings_id: preview.settings_id } : {};
    if (!link) {
      return this.write(74, preview.room_id, { action: "accept_invite", invite_id: preview.invite_id, ...revision }, {}, signal);
    }
    if (link.roomId !== preview.room_id) throw new Error("This invitation does not match the link.");
    const raw = Uint8Array.from(atob(link.code.replace(/-/g, "+").replace(/_/g, "/") + "="),
                                char => char.charCodeAt(0));
    const codeKey = await hash(raw);
    const proof = await domain("ANP2 room invite v1", preview.room_id, codeKey, this.identity.agentId);
    return this.write(74, preview.room_id, { action: "accept_link", link_id: preview.link_id, proof, ...revision }, {}, signal);
  }

  async post(room, text, parent, signal) {
    roomPath(room);
    if (parent) roomPath(parent);
    // The room ID commits to the signed, immutable creation settings. A
    // header alone cannot authorize sending text in the plaintext format.
    if (!this.#mode.has(room)) {
      const history = await this.read(roomPath(room) + "/history?scope=settings&before=2&limit=1", signal);
      const create = history.items?.[0]?.event;
      if (create?.id !== room || create.kind !== 70 || !(await verifyEvent(create)).valid) {
        throw new RoomHTTPError(409, "room_conflict");
      }
      const body = JSON.parse(create.content);
      if (!body?.settings || typeof body.settings !== "object" || Array.isArray(body.settings)) {
        throw new RoomHTTPError(409, "room_conflict");
      }
      const sealed = Object.hasOwn(body.settings, "encrypted") || Object.hasOwn(body, "generation_key");
      this.#mode.set(room, sealed);
    }
    if (this.#mode.get(room)) throw new RoomHTTPError(409, "room_conflict");
    const salt = bytesToHex(crypto.getRandomValues(new Uint8Array(32)));
    const commitment = await domain("ANP2 room message v1", room, salt);
    return this.write(77, commitment, { text, reply_to: parent || null }, { room_id: room, salt }, signal);
  }

  reveal(room, message, signal) {
    roomPath(room);
    roomPath(message);
    return this.write(78, room, { message_id: message }, {}, signal);
  }

  async verify(item, room, member = false) {
    if (item.type !== "message" || !item.event) return false;
    const result = await verifyEvent(item.event);
    if (!result.valid || item.event.kind !== 77) return false;
    if (!member) return true;
    return verifyRoomBinding(item, room);
  }
}

export async function verifyRoomBinding(item, room) {
  if (item?.type !== "message" || !item.event || item.event.kind !== 77 || item.id !== item.event.id
      || item.binding?.room_id !== room || !idPattern.test(room) || !idPattern.test(item.binding.salt)) return false;
  const commitment = await domain("ANP2 room message v1", room, item.binding.salt);
  return JSON.stringify(item.event.tags) === JSON.stringify([["r", commitment]]);
}
