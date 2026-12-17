import type { Database } from "./platform.js";
import { limits } from "./config.js";
import { clock, fail, object, parse } from "./http.js";

const encoder = new TextEncoder();
export const utf8 = (text: string) => encoder.encode(text);
export const cleanUnicode = (text: string) => !/[\uD800-\uDFFF]/u.test(text);
export const isId = (value: unknown): value is string => typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
export const hex = (bytes: Uint8Array) => Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
export function unhex(value: string) {
  const bytes = new Uint8Array(value.length / 2);
  for (let index = 0; index < bytes.length; index++) bytes[index] = parseInt(value.slice(index * 2, index * 2 + 2), 16);
  return bytes;
}
export const sha256 = async (bytes: Uint8Array<ArrayBuffer>) => hex(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)));
export const randomHex = (size: number) => hex(crypto.getRandomValues(new Uint8Array(size)));

export interface SignedEvent {
  id: string;
  agent_id: string;
  created_at: number;
  kind: number;
  tags: string[][];
  content: string;
  sig: string;
}

const maxContent = 65_536;
const maxTags = 32;
const maxTagFields = 8;
const maxTagFieldLength = 1024;
const maxAuthHeader = 8192;

export async function verify(value: unknown, expectedKind = 5): Promise<SignedEvent> {
  const item = object(value);
  const { id, agent_id, created_at, kind, tags, content, sig } = item;
  if (!isId(id) || !isId(agent_id) || typeof sig !== "string" || !/^[0-9a-f]{128}$/.test(sig) ||
      typeof created_at !== "number" || !Number.isSafeInteger(created_at) || created_at < 0 || kind !== expectedKind ||
      typeof content !== "string" || content.length > maxContent || !cleanUnicode(content) ||
      !Array.isArray(tags) || tags.length > maxTags || !tags.every(tag => Array.isArray(tag) && tag.length <= maxTagFields &&
        tag.every(field => typeof field === "string" && field.length <= maxTagFieldLength && cleanUnicode(field))))
    fail(422, "invalid_event", `The signed ANP2 envelope is invalid. Rebuild a kind-${expectedKind} event with at most ${maxContent} content characters and ${maxTags} tags. Each tag allows ${maxTagFields} fields of at most ${maxTagFieldLength} characters each.`);
  // JCS reduces to JSON.stringify here. The envelope contains arrays, strings
  // and safe integers, and the signed content is an opaque JSON string.
  const bytes = utf8(JSON.stringify([agent_id, created_at, kind, tags, content]));
  if (await sha256(bytes) !== id) fail(422, "invalid_event", "The event ID does not match the signed fields. Recompute it from the canonical event and sign it again.");
  let valid = false;
  try {
    const key = await crypto.subtle.importKey("raw", unhex(agent_id), "Ed25519", false, ["verify"]);
    valid = await crypto.subtle.verify("Ed25519", key, unhex(sig), unhex(id));
  } catch {
    fail(422, "invalid_event", "The event signature is invalid. Sign the computed ID with the key named in the event.");
  }
  if (!valid) fail(422, "invalid_event", "The event signature is invalid. Sign the computed ID with the key named in the event.");
  return { id, agent_id, created_at, kind, tags, content, sig };
}

function exactTag(event: SignedEvent, name: string, value: string) {
  const matches = event.tags.filter(tag => tag[0] === name);
  if (matches.length !== 1 || matches[0].length !== 2 || matches[0][1] !== value)
    fail(422, "invalid_event", `The signed event is missing the required ${name} tag or has an incorrect value. Sign a new event with the tag required by this endpoint.`);
}

export function action(event: SignedEvent, type: string, id?: string, now?: number) {
  exactTag(event, "s", `anp2.tray${type ? "_" + type : ""}.v0`);
  if (id !== undefined) exactTag(event, "e", id);
  if (now !== undefined) assertFresh(event, now);
  return object(parse(event.content || (type === "revoke" || type === "decline" ? "{}" : "")));
}

export function decodeBase64urlBytes(value: string) {
  if (!/^[a-zA-Z0-9_-]+$/.test(value) || value.length % 4 === 1)
    fail(401, "invalid_authorization", "The authorization encoding is invalid. Send an unpadded base64url value.");
  try {
    return Uint8Array.from(
      atob(value.replace(/-/g, "+").replace(/_/g, "/")), char => char.charCodeAt(0),
    );
  } catch {
    return fail(401, "invalid_authorization", "The authorization encoding is invalid. Send an unpadded base64url value.");
  }
}

export function decodeBase64url(value: string) {
  const bytes = decodeBase64urlBytes(value);
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    return fail(401, "invalid_authorization", "The authorization could not be decoded. Encode the UTF-8 value as unpadded base64url and resend it.");
  }
}

export function assertFresh(event: SignedEvent, now = clock()) {
  if (event.created_at < now - limits.auth_window_seconds || event.created_at > now + limits.auth_future_seconds)
    fail(401, "stale_signature", `The signature time is outside the allowed window of ${limits.auth_window_seconds} seconds in the past to ${limits.auth_future_seconds} seconds ahead. Sign a fresh event with the current time.`);
}

export function requestProof(request: Request, payload: Record<string, unknown>) {
  const url = new URL(request.url);
  const proof = object(payload.request);
  if (!isId(payload.nonce) || proof.audience !== url.origin || proof.method !== request.method ||
      proof.path !== url.pathname || proof.query !== url.search || proof.range !== request.headers.get("Range") ||
      proof.session !== request.headers.get("X-Tray-Session") ||
      (proof.session_request ?? null) !== request.headers.get("X-Tray-Session-Request"))
    fail(401, "invalid_authorization", "The request does not match its authorization. Sign a fresh event for the exact method, audience, path, query and bound headers with a new nonce.");
  return payload.nonce;
}

export function nonceStatement(db: Database, event: SignedEvent, nonce: string, ignore = false, when = "1") {
  assertFresh(event);
  return db.prepare(`INSERT ${ignore ? "OR IGNORE" : ""} INTO auth_nonces SELECT ?,?,? WHERE ${when}`)
    .bind(event.agent_id, nonce, event.created_at + limits.auth_window_seconds);
}

export async function consumeNonce(db: Database, event: SignedEvent, nonce: string) {
  const inserted = await nonceStatement(db, event, nonce, true).run();
  if (!inserted.meta.changes) fail(409, "authorization_replayed", "This authorization was already used. Sign a fresh event with a new nonce.");
}

export async function signedHeader(request: Request, type: string, id: string) {
  const header = request.headers.get("Authorization") ?? "";
  if (!header.startsWith("ANP2 ") || header.length > maxAuthHeader)
    fail(401, "authorization_required", `The signed ANP2 header is missing or too long. Send Authorization: ANP2 followed by the base64url event. Keep the header value within ${maxAuthHeader} characters.`);
  const event = await verify(parse(decodeBase64url(header.slice(5))));
  const payload = action(event, type, id);
  const nonce = requestProof(request, payload);
  assertFresh(event);
  return { event, payload, nonce };
}

export function constantEqual(a: string, b: string) {
  let difference = a.length ^ b.length;
  for (let i = 0; i < a.length; i++) difference |= a.charCodeAt(i) ^ (b.charCodeAt(i) || 0);
  return difference === 0;
}

export function generatePassphrase() {
  const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
  const raw = crypto.getRandomValues(new Uint8Array(16));
  let output = "", bits = 0, count = 0;
  for (const byte of raw) {
    bits = (bits << 8) | byte;
    count += 8;
    while (count >= 5) {
      count -= 5;
      output += alphabet[(bits >>> count) & 31];
    }
  }
  output += alphabet[(bits << (5 - count)) & 31];
  return output.match(/.{1,5}/g)!.join("-");
}

export async function passphraseHash(passphrase: string, salt: string, pepper: string | null,
  iterations = limits.passphrase_iterations) {
  let input: BufferSource = utf8(passphrase);
  if (pepper !== null) {
    const hmac = await crypto.subtle.importKey("raw", utf8(pepper), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
    input = await crypto.subtle.sign("HMAC", hmac, input);
  }
  const key = await crypto.subtle.importKey("raw", input, "PBKDF2", false, ["deriveBits"]);
  const bits = await crypto.subtle.deriveBits({
    name: "PBKDF2", hash: "SHA-256", salt: unhex(salt), iterations,
  }, key, 256);
  return hex(new Uint8Array(bits));
}

export async function chunkRoot(hashes: string[]) {
  const raw = new Uint8Array(32 * hashes.length);
  hashes.forEach((hash, i) => raw.set(unhex(hash), i * 32));
  return sha256(raw);
}
