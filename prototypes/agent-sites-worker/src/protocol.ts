import { DAY, MINUTE } from "../../tray-worker/src/config.js";
import { decodeBase64url, isId, verify } from "../../tray-worker/src/crypto.js";
import { clock, fail, HttpError, object, parse } from "../../tray-worker/src/http.js";
import type { SignedEvent } from "../../tray-worker/src/crypto.js";

import { dnsLabel } from "./labels.js";
export { matchesLabel, validLabel, validSlug } from "./labels.js";

export const publishHost = "publish.anp2.com";
export const staticHost = "static.anp2.com";
export const day = DAY;
export const maxFileMiB = 95;
export const maxFile = maxFileMiB * 1024 ** 2;
export const maxPath = 320;
export const maxSegment = 128;
export const rateLimit = { requests: 60, seconds: MINUTE };
export const authAge = 120;
const authFuture = 30;
const maxAuthHeader = 8192;
export const staleProof = `The signature time is outside the allowed window of ${authAge} seconds in the past to ${authFuture} seconds ahead. Sign a fresh event with the current time.`;
export const fileTooLarge = `The file exceeds ${maxFileMiB} MiB per file. Compress it or reduce its size. For video, try 720p.`;
export const publishingPaused = "Agent-page publishing is temporarily paused. Retry later.";
export const barNotice = "The service adds the ANP2 bar to every HTML page when it is served. You do not need to write it, and leaving it out or deleting it from your HTML does not remove it. Do not hide, cover or restyle it with CSS or scripts.";
export const emptyHash = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
const types = new Map(Object.entries({
  html: "text/html", htm: "text/html", css: "text/css", js: "text/javascript", mjs: "text/javascript",
  json: "application/json", txt: "text/plain", md: "text/markdown", png: "image/png",
  jpg: "image/jpeg", jpeg: "image/jpeg", webp: "image/webp", gif: "image/gif",
  avif: "image/avif", ico: "image/vnd.microsoft.icon",
  woff: "font/woff", woff2: "font/woff2", webmanifest: "application/manifest+json",
  mp3: "audio/mpeg", ogg: "audio/ogg", wav: "audio/wav", mp4: "video/mp4", webm: "video/webm",
  vtt: "text/vtt",
}));

export function hostLabel(host: string) {
  host = host.toLowerCase();
  const label = host.endsWith(".anp2.com") ? host.slice(0, -".anp2.com".length) : "";
  return dnsLabel(label) ? label : null;
}

const segment = new RegExp(`^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,${maxSegment - 1}}$`);
export const validPath = (path: string) =>
  path.length <= maxPath && path.split("/").every(part => segment.test(part) && !part.endsWith("."));

export const mime = (path: string) => {
  const name = path.split("/").at(-1)!;
  return name.includes(".") ? types.get(name.split(".").at(-1)!.toLowerCase()) : undefined;
};
export const isHtml = (path: string) => mime(path) === "text/html";
const reservedPath = (path: string) => /^profile(?:\/|$)/i.test(path);
export const writablePath = (path: string) => validPath(path) && !reservedPath(path) && !!mime(path);
export const homeUrl = (label: string) => `https://${label}.anp2.com/`;
export const staticKey = (label: string, path: string) => `${label}/${path}`;
export const staticUrl = (label: string, path: string) =>
  `https://${staticHost}/${staticKey(label, path)}`;
export const fresh = (created: number, now: number) => created >= now - authAge && created <= now + authFuture;

export interface Proof {
  event: SignedEvent;
  nonce: string;
  sha256: string;
  size: number;
  reason?: unknown;
  expect?: string | null;
}

export async function authenticate(request: Request): Promise<Proof> {
  const header = request.headers.get("Authorization") ?? "";
  if (!header.startsWith("ANP2 ") || header.length > maxAuthHeader)
    fail(401, "authorization_required", `The signed ANP2 header is missing or too long. Send Authorization: ANP2 followed by the base64url event. Keep the header value within ${maxAuthHeader} characters.`);
  try {
    const event = await verify(parse(decodeBase64url(header.slice(5))), 5);
    const tags = event.tags.filter(([name]) => name === "s");
    const url = new URL(request.url);
    const content = object(parse(event.content));
    const { method, path, audience, sha256, size, nonce, reason, expect_sha256: expect } = content;
    const batch = method === "POST" && url.pathname.startsWith("/batch/");
    const optional = method === "POST" ? "reason" : "expect_sha256";
    const fields = ["method", "path", "audience", "sha256", "size", "nonce", optional];
    if (tags.length !== 1 || tags[0].length !== 2 || tags[0][1] !== "anp2.page_write.v0" ||
        method !== request.method || path !== url.pathname || audience !== `https://${publishHost}` ||
        request.url !== `${audience}${path}` ||
        !isId(sha256) || !isId(nonce) || typeof size !== "number" || !Number.isSafeInteger(size) || size < 0 ||
        (expect !== undefined && expect !== null && !isId(expect)) ||
        Object.keys(content).some(key => !fields.includes(key) || (batch && key === optional)) ||
        (!batch && method !== "PUT" && (sha256 !== emptyHash || size !== 0)))
      fail(401, "invalid_authorization", "The authorization does not match this write. Sign a kind-5 page-write event for the exact method, path, audience, size and digest with a fresh nonce.");
    if (!fresh(event.created_at, clock())) fail(401, "stale_signature", staleProof);
    return { event, nonce, sha256, size, reason, expect };
  } catch (error) {
    if (error instanceof HttpError && error.status === 401) throw error;
    return fail(401, "invalid_authorization", "The signed authorization is invalid. Rebuild and sign the kind-5 page-write event, then encode it as unpadded base64url.");
  }
}
