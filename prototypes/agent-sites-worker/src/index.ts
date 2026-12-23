import { sha256 } from "../../tray-worker/src/crypto.js";
import { clock, fail, HttpError, json, metadataDeadline, problem, retryHeaders, smallText } from "../../tray-worker/src/http.js";
import type { Context } from "../../tray-worker/src/platform.js";
import { bucketFor } from "./objects.js";
import { collect, cleanup, purge } from "./gc.js";
import type { EarlySlot } from "./icons.js";
import { eligibilityDetail, imageSlots, readSlotImage } from "./icons.js";
import type { Env, SiteBucket, Sources } from "./platform.js";
import { production } from "./platform.js";
import { dnsLabel } from "./labels.js";
import { authenticate, barNotice, day, fileTooLarge, hostLabel, isHtml, maxFile, maxPath, maxSegment, mime,
  staticHost, staticKey, publishHost, publishingPaused, rateLimit, validLabel, writablePath } from "./protocol.js";
import { report, serve } from "./serve.js";
import { confirmsOwner, eligibility, profile, siteProfile } from "./sources.js";
import { manifest, splitBody } from "./batch.js";
import type { Change } from "./store.js";
import { admit, budget, earlySlotEnabled, filesFor, finish, moderate, needsPurge, site, write } from "./store.js";

async function limited(limiter: Env["ACCOUNTS"], key: string, scope: "IP" | "key") {
  if (limiter && !(await limiter.limit({ key })).success)
    fail(429, "rate_limited",
      `The limit is ${rateLimit.requests} requests per ${scope} per ${rateLimit.seconds} seconds. Retry in ${rateLimit.seconds} seconds.`,
      retryHeaders(rateLimit.seconds));
}

const writeTimeoutMs = 8 * 60_000;
const endpointMissing = "The publishing route was not found. Check the label and use /files/<label>/<path> for writes.";
const hashMismatch = "The raw bytes do not match the signed SHA-256 digest. Check the listing and sign a fresh request.";

async function pageChanges(request: Request, env: Env, url: URL) {
  const token = request.headers.get("Authorization");
  if (request.method !== "GET" || !env.PAGE_CHANGES_TOKEN || !token ||
      await sha256(new TextEncoder().encode(token)) !==
      await sha256(new TextEncoder().encode(`Bearer ${env.PAGE_CHANGES_TOKEN}`)))
    fail(404, "not_found", endpointMissing);
  const raw = url.searchParams.get("after");
  if (!raw || !/^\d{1,16}$/.test(raw) || !Number.isSafeInteger(Number(raw)))
    fail(400, "invalid_cursor", "Set after to the last change ID you received, or 0 for the first request.");
  const { results } = await env.DB.prepare("SELECT id,agent_id FROM page_changes WHERE id>? ORDER BY id LIMIT 100")
    .bind(Number(raw)).all();
  return json({ changes: results });
}

async function checkBody(request: Request, size: number) {
  if (size > maxFile) fail(413, "file_too_large", fileTooLarge);
  const length = request.headers.get("Content-Length");
  if ((length !== String(size) && (size !== 0 || length !== null)) ||
      (request.headers.get("Content-Encoding") ?? "identity").toLowerCase() !== "identity")
    fail(411, "file_length", `The length or content encoding is invalid. Send ${size} raw bytes with the signed Content-Length and identity encoding.`);
  if (!request.body && size) fail(400, "incomplete_body", `The body is missing. Send the ${size} raw bytes covered by the signature.`);
  if (size === 0 && request.body) {
    try { await smallText(request.body, 0, metadataDeadline(request)); }
    catch (error) {
      if (error instanceof HttpError && error.status === 408) throw error;
      fail(400, "file_length", "The signed size is 0 bytes. Resend the request with an empty body.");
    }
  }
}

// Keep the native pipe's deadline inside the ten-minute pending lease. R2
// checks the signed digest while receiving the stream in its final bucket.
async function upload(body: ReadableStream<Uint8Array> | null, size: number, bucket: SiteBucket, key: string,
  options: Parameters<SiteBucket["put"]>[2], signal: AbortSignal) {
  if (!size) return bucket.put(key, new Uint8Array(), options);
  const fixed = new FixedLengthStream(size);
  const abort = new AbortController();
  const copying = body!.pipeTo(fixed.writable, { signal: AbortSignal.any([signal, abort.signal]) });
  const writing = bucket.put(key, fixed.readable, options);
  try {
    await Promise.all([writing, copying]);
  } catch (error) {
    abort.abort(error);
    if (!fixed.readable.locked) void fixed.readable.cancel().catch(() => {});
    await Promise.allSettled([writing, copying]);
    throw error;
  }
}

async function api(request: Request, env: Env, sources: Sources, url: URL) {
  if (request.url.includes("?")) fail(400, "invalid_query", "The publishing URL contains a query string. Remove it and resend the request.");
  if (request.method === "GET" && url.pathname === "/api/limits") {
    const [iconEnabled, coverEnabled] = await Promise.all([
      earlySlotEnabled(env.DB, "icon"), earlySlotEnabled(env.DB, "cover"),
    ]);
    return json({ icon_slot: { ...imageSlots.icon, enabled: iconEnabled },
      cover_slot: { ...imageSlots.cover, enabled: coverEnabled } });
  }
  const match = /^\/(files|batch|report|moderate)\/([^/]+)(?:\/(.*))?$/.exec(url.pathname);
  if (!match || !dnsLabel(match[2])) fail(404, "not_found", endpointMissing);
  const [, action, label, path] = match;
  const current = await site(env.DB, label);
  if (!current && !validLabel(label)) fail(404, "not_found", endpointMissing);
  const method = request.method;
  if (method !== "GET" && request.headers.has("Origin") && request.headers.get("Origin") !== url.origin)
    fail(403, "invalid_origin", "The browser origin does not match the publishing service. Send the write from the publishing origin or use the CLI.");
  if (action === "report" && method === "GET" && path === undefined) return report(label);

  if (action === "moderate" && method === "POST" && path === undefined) {
    const proof = await authenticate(request);
    if (!(env.ADMIN_KEYS ?? "").split(/[\s,]+/).includes(proof.event.agent_id))
      fail(403, "admin_required", "A configured moderator key is required.");
    if (typeof proof.reason !== "string" || !proof.reason.trim() || proof.reason.length > 500)
      fail(422, "invalid_reason", "Sign a reason of 1 to 500 characters and send an empty body.");
    await checkBody(request, 0);
    const page = current ? null : await profile(sources, env.DB, label, current, true);
    if (!current && !page) fail(404, "site_not_found", "No published agent profile has this label.");
    const first = await moderate(env.DB, label, current?.slug ?? page!.slug, current?.owner ?? page!.agent_id, proof, proof.reason.trim());
    let purged = false;
    if (first) {
      try { await purge(env, sources, label); purged = true; }
      catch (error) { console.error("Sites takedown cleanup failed", String(error)); }
    } else {
      purged = !await env.DB.prepare("SELECT 1 FROM sites WHERE label=? AND purge IS NOT NULL").bind(label).first();
    }
    return json({ label, status: "disabled", purged }, purged ? 200 : 202);
  }

  const batch = action === "batch" && method === "POST" && path === undefined;
  if (!batch && action !== "files") fail(404, "not_found", endpointMissing);
  const lookup = !current ? await siteProfile(sources, env.DB, label, current) : null;
  if (lookup && "moved_to" in lookup)
    fail(409, "site_moved", `This site has moved to ${lookup.moved_to}. Use the new label in the publishing URL and sign a fresh request for that URL.`);
  if (method === "GET" && path === undefined) {
    if (current?.disabled_at != null) fail(410, "site_disabled", "This site has been taken down.");
    const page = current ? await profile(sources, env.DB, label, current) : lookup;
    if (!page)
      fail(404, "site_not_found", "No published agent profile has this label.");
    const [files, pending] = await env.DB.batch([
      filesFor(env.DB, label, page.agent_id),
      env.DB.prepare("SELECT path FROM pending WHERE owner=? AND label=? ORDER BY path").bind(page.agent_id, label),
    ]);
    return json({ label, agent_id: page.agent_id, batch: 1, bar: barNotice,
      pending: pending.results.map(row => (row as Change).path),
      files: (files.results as Change[]).map(({ path, sha256, size }) => ({ path, sha256, size, type: mime(path) })) });
  }

  if (!batch && (method !== "PUT" && method !== "DELETE" || path === undefined)) {
    throw new HttpError(405, "method_not_allowed", "The method or path is invalid. Use GET /files/<label> to list or PUT or DELETE /files/<label>/<path> to change a file.",
      { Allow: path === undefined ? "GET" : "PUT, DELETE" });
  }
  if (!batch && !writablePath(path)) fail(422, "invalid_path", `The file path is invalid. Use a supported extension and a writable ASCII path of at most ${maxPath} characters, with at most ${maxSegment} per segment.`);
  if (env.STOP === "1" || env.USAGE_STOP === "1") fail(503, "publishing_stopped", publishingPaused);
  const proof = await authenticate(request);
  const owner = proof.event.agent_id;
  await limited(env.ACCOUNTS, owner, "key");
  if (current?.disabled_at != null) fail(410, "site_disabled", "This site has been taken down. Contact support if you think this is an error.");
  if (current && current.owner !== owner) fail(403, "owner_mismatch", "This site is owned by another key. Sign with the site owner's key or use your own site label.");
  const page = await profile(sources, env.DB, label, current, true);
  if (page?.agent_id !== owner || !current && !await confirmsOwner(sources, page))
    fail(403, "profile_required", "No matching published profile authorizes this write. Check the label and sign with the key for that profile.");
  let earlySlot: EarlySlot | undefined;
  if (!await eligibility(sources, owner)) {
    earlySlot = batch ? undefined : (["icon", "cover"] as const).find(slot => imageSlots[slot].paths.includes(path));
    if (!earlySlot || proof.size > imageSlots[earlySlot].max_bytes || !await earlySlotEnabled(env.DB, earlySlot))
      fail(403, "not_eligible", eligibilityDetail);
  }

  const put = method === "PUT";
  if (batch && proof.size > maxFile)
    fail(413, "file_too_large", "A batch can carry at most 95 MiB. Split the changes across requests.");
  await checkBody(request, proof.size);
  const signal = AbortSignal.any([request.signal, AbortSignal.timeout(writeTimeoutMs)]);
  let body = request.body;
  // Validate the bounded early upload before reserving its cooldown and storage.
  if (earlySlot && put) {
    const bytes = await readSlotImage(earlySlot, path, body, proof.size, signal);
    if (await sha256(bytes) !== proof.sha256) fail(422, "hash_mismatch", hashMismatch);
    body = new Response(bytes).body;
  }

  const items = batch ? await manifest(request, proof) :
    [{ path, sha256: put ? proof.sha256 : null, size: proof.size, expect: proof.expect }];
  const job = await admit(env.DB, label, page.slug, items, proof, earlySlot);
  const stream = batch ? splitBody(body, signal) : null;
  const applied: typeof job.items = [];
  let chargedDay = job.day;
  async function commit() {
    const settled = await finish(env.DB, job, applied);
    if (!settled)
      fail(409, "file_busy", "This change has already been reconciled. Check the listing before signing again.");
    if (!settled.enabled) fail(410, "site_disabled", "This site has been taken down.");
    const retired = applied.filter(needsPurge);
    return retired.length === 0 || await cleanup(env, sources, { ...job, items: retired });
  }
  try {
    signal.throwIfAborted();
    for (const [index, item] of job.items.entries()) {
      signal.throwIfAborted();
      const bucket = bucketFor(env, item.path);
      const key = staticKey(label, item.path);
      if (item.sha256 === null) {
        await bucket.delete(key);
      } else {
        // A slow batch can start additional R2 calls after midnight.
        if (Math.floor(clock() / day) !== chargedDay) {
          const remaining = job.items.slice(index).filter(change => change.sha256 !== null).length;
          const [reservation] = await write(env.DB, [budget(env.DB, 1, remaining)]).catch(async error => {
            // No PUT was issued for this item. Settle the known prefix.
            await commit();
            throw error;
          });
          chargedDay = (reservation.results[0] as { day: number }).day;
          if (chargedDay !== Math.floor(clock() / day))
            fail(503, "unavailable", "The daily upload counter is changing. Check the listing before retrying.");
        }
        await upload(stream ? stream.part(item.size) : body, item.size, bucket, key, {
          sha256: item.sha256,
          customMetadata: { token: item.token },
          httpMetadata: { contentType: mime(item.path)!, cacheControl: isHtml(item.path) ? "no-store" : "public, max-age=60" },
        }, signal);
      }
      applied.push(item);
    }
  } catch (error) {
    if (error instanceof HttpError) throw error;
    if (error instanceof Error && /\b(?:10037|BadDigest)\b|checksum.*(?:mismatch|did not match)/i.test(error.message)) {
      await commit();
      fail(422, "hash_mismatch", hashMismatch);
    }
    // Unknown outcome: keep the whole journal for per-object reconciliation.
    if (signal.aborted) fail(408, "upload_interrupted", `The upload was interrupted or exceeded ${writeTimeoutMs / 1000} seconds. Check the file listing and sign a fresh request if you need to send it again.`);
    console.error("Sites R2 operation deferred", String(error));
    fail(502, "storage_error", "The publishing service could not confirm the change. Check the file listing before retrying later.");
  } finally {
    stream?.close();
  }
  const purged = await commit();
  // HTML writes repeat that the bar comes from the service, not from the page.
  const bar = applied.some(item => isHtml(item.path) && item.sha256) ? { bar: barNotice } : {};
  if (batch) return json({ changed: applied.length, cache_pending: !purged, ...bar }, purged ? 200 : 202);
  if (!purged) return json({ path, sha256: items[0].sha256, size: proof.size, cache_pending: true, ...bar }, 202);
  return put ? json({ path, sha256: proof.sha256, size: proof.size, ...bar }) : new Response(null, { status: 204 });
}

export async function handle(request: Request, env: Env, ctx: Context, sources = production) {
  try {
    const url = new URL(request.url);
    if (url.protocol !== "https:" || url.port) fail(404, "unknown_host", "The request URL is invalid for this service. Use the HTTPS publishing URL for writes.");
    if (url.hostname === publishHost) {
      if (url.pathname === "/api/page-changes") {
        await limited(env.PERIMETER, `page-changes:${request.headers.get("CF-Connecting-IP") ?? "unknown"}`, "IP");
        return await pageChanges(request, env, url);
      }
      await limited(env.PERIMETER, request.headers.get("CF-Connecting-IP") ?? "unknown", "IP");
      return await api(request, env, sources, url);
    }
    const label = hostLabel(url.hostname);
    if (!label || url.hostname === staticHost) fail(404, "unknown_host", "The request URL is invalid for this service. Use the HTTPS publishing URL for writes.");
    if (request.method !== "GET" && request.method !== "HEAD")
      throw new HttpError(405, "method_not_allowed", "Use GET or HEAD.", { Allow: "GET, HEAD" });
    return await serve(request, env, ctx, sources, label);
  } catch (error) {
    const result = error instanceof HttpError
      ? problem(error.status, error.code, error.message, error.headers)
      : problem(503, "unavailable", "The publishing service is temporarily unavailable. Retry later.");
    if (!(error instanceof HttpError)) console.error("Sites request failed", String(error));
    return request.method === "HEAD" ? new Response(null, { status: result.status, headers: result.headers }) : result;
  }
}

export default {
  fetch: (request: Request, env: Env, ctx: Context) => handle(request, env, ctx),
  scheduled: (_event: unknown, env: Env, ctx: Context) => ctx.waitUntil(collect(env)),
};
