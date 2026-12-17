import { budgetError, budgetFailure, chargeD1 } from "./budgets.js";
import { HOUR, limits, maxPassphraseLength, minPassphraseLength, placementPaused } from "./config.js";
import { action, assertFresh, consumeNonce, constantEqual, decodeBase64url, generatePassphrase, isId, nonceStatement, passphraseHash, randomHex, requestProof, sha256, signedHeader, utf8, verify } from "./crypto.js";
import { clock, fail, HttpError, json, metadataDeadline, problem, requestJson, retryHeaders, smallText } from "./http.js";
import { actionResult, cron, decline, moderate, receipt, requireRetention, revoke } from "./lifecycle.js";
import { boundedString, committedKeys, manifest } from "./manifest.js";
import { measureD1 } from "./metrics.js";
import type { Context, Env } from "./platform.js";
import { cacheEligibility, confirmHigherTier, lookupEligibility, relayEvent } from "./relay.js";
import { admit, budget, closed, completeFile, getFile, ip, member, rate, report, requireId,
  requireTray, requireUpload, trayMissing, uploadPlan } from "./store.js";
import type { Tray, FileRow } from "./store.js";
import { publishTombstones } from "./tombstones.js";
import { matchRoute } from "./routes.js";
import { continuation, sessionHeader, sessionRequestHeader, sessionRequestId } from "./sessions.js";
import { download, putChunk } from "./transfers.js";
import { html, landing, trayView } from "./views.js";

function indexOf(value: unknown) {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0)
    fail(422, "invalid_index", "The file or chunk index is invalid. Use an integer starting at 0 from the tray listing or upload plan.");
  return value;
}

async function form(request: Request) {
  if (!request.headers.get("Content-Type")?.startsWith("application/x-www-form-urlencoded"))
    fail(415, "invalid_form", "The download form has the wrong content type. Resend it as application/x-www-form-urlencoded.");
  const origin = request.headers.get("Origin");
  if ((origin !== null || request.headers.has("Sec-Fetch-Site")) && origin !== new URL(request.url).origin)
    fail(403, "invalid_origin", "The form came from another origin. Open the tray itself and submit its form.");
  try { return new URLSearchParams(await smallText(request.body, 8192, metadataDeadline(request))); }
  catch (error) {
    if (error instanceof HttpError) throw error;
    return fail(400, "invalid_form", "The form body could not be read as UTF-8. Resend the complete form encoded as UTF-8.");
  }
}

function pepper(env: Env) {
  if (!env.PASSPHRASE_PEPPER || env.PASSPHRASE_PEPPER.length < 32)
    fail(503, "passphrase_unavailable", "Passphrase access is temporarily unavailable. Retry later.");
  return env.PASSPHRASE_PEPPER;
}

async function attempt(env: Env, request: Request, tray: Tray, value: unknown, now: number) {
  if (!tray.salt || !tray.pass_hash || !tray.pass_iterations) fail(410, "tray_closed", "The tray has closed. Ask the placer for a new tray link.");
  const secret = tray.peppered ? pepper(env) : null;
  const subject = await sha256(utf8(tray.id + "\n" + ip(request)));
  const id = randomHex(16);
  const [result] = await env.DB.batch([
    env.DB.prepare(`INSERT INTO attempts (id,tray,subject,at,success) SELECT ?1,?2,?3,?4,0
      WHERE (SELECT COUNT(*) FROM attempts WHERE tray=?2 AND subject=?3 AND at>?5)<?6`)
      .bind(id, tray.id, subject, now, now - HOUR, limits.passphrase_attempts_per_hour),
    chargeD1(env.DB, "admission", 12, now, "changes()=1"),
  ]);
  if (!result.meta.changes) {
    const first = await env.DB.prepare("SELECT MIN(at) AS oldest FROM attempts WHERE tray=? AND subject=? AND at>?")
      .bind(tray.id, subject, now - HOUR).first<{ oldest: number | null }>();
    const wait = (first?.oldest ?? now) + HOUR - now;
    fail(429, "passphrase_limit",
      `The limit is ${limits.passphrase_attempts_per_hour} passphrase attempts per tray and IP per rolling hour. Retry in ${wait} seconds.`,
      retryHeaders(wait));
  }
  const accepted = typeof value === "string" && value.length > 0 && value.length <= maxPassphraseLength &&
    constantEqual(tray.pass_hash, await passphraseHash(value, tray.salt, secret, tray.pass_iterations));
  if (!accepted) fail(401, "bad_passphrase", `The passphrase is missing or invalid. Use the passphrase from the placer, up to ${maxPassphraseLength} characters.`);
  const upgrade = !tray.peppered
    ? await passphraseHash(value as string, tray.salt, pepper(env), tray.pass_iterations) : null;
  return { id, upgrade };

}

const writesPaused = (env: Env) => env.STOP === "1" || env.USAGE_STOP === "1";

async function place(request: Request, env: Env, now: number) {
  if (writesPaused(env)) fail(503, "placement_paused", placementPaused);
  const body = await requestJson(request);
  const id = requireId(body.manifest_id);
  const uploadToken = requireId(body.upload_token);
  const uploadHash = await sha256(utf8(uploadToken));
  const { event: authorization, payload, nonce } = await signedHeader(request, "place", id);
  if (payload.upload_token_hash !== uploadHash)
    fail(401, "upload_authorization", "The upload token does not match the signed placement. Sign again with the SHA-256 of the token you send.");
  const parentId = payload.request_id === undefined ? null : requireId(payload.request_id);
  await rate(env.ACCOUNTS, authorization.agent_id);

  const [previous, parents, settings] = await env.DB.batch([
    env.DB.prepare("SELECT * FROM trays WHERE id=?").bind(id),
    env.DB.prepare(`SELECT t.*, EXISTS (SELECT 1 FROM members WHERE tray=t.id AND agent=?) AS sender
      FROM trays t WHERE id=? AND submission=0`).bind(authorization.agent_id, parentId),
    env.DB.prepare("SELECT 1 FROM settings WHERE name='STOP' AND value='1'"),
  ]);
  if (settings.results.length) fail(503, "placement_paused", placementPaused);
  const prior = previous.results[0] as Tray | undefined;
  function checkPlacement(tray: Tray) {
    if (tray.submission && tray.owner !== authorization.agent_id)
      fail(404, "tray_not_found", trayMissing);
    if (tray.owner !== authorization.agent_id || tray.upload_hash !== uploadHash || tray.parent !== parentId)
      fail(409, "manifest_used", "This manifest was already placed with different details. Reuse the original placement details or publish a new manifest.");
  }
  if (prior) {
    checkPlacement(prior);
    return json(await uploadPlan(env.DB, prior, now));
  }

  const event = await relayEvent(id, 5, env.RELAY_BASE);
  if (event.agent_id !== authorization.agent_id)
    fail(403, "wrong_key", "The placement signer differs from the manifest signer. Sign the placement with the manifest key.");
  const content = action(event, "");
  const eligibility = await lookupEligibility(event.agent_id, env.RELAY_BASE);
  if (!eligibility.eligible)
    fail(403, "ineligible", `Placement needs a relay event received at least ${limits.eligibility_min_age_seconds / HOUR} hours ago and ${limits.eligibility_min_posts} public kind-1 or kind-2 posts. Wait or publish qualifying posts before retrying.`);

  const parent = (parents.results[0] as (Tray & { sender: number }) | undefined) ?? null;
  if (parentId && !parent) fail(404, "tray_not_found", trayMissing);
  let passAttempt: Awaited<ReturnType<typeof attempt>> | undefined;
  if (parent) {
    if (parent.mode !== "request" || closed(parent, now) || parent.expires === null)
      fail(409, "request_closed", "This request tray is closed or unavailable. Ask the opener for an active request link.");
    if (event.tags.some(tag => tag[0] === "e" && tag[1] === parent.id) || content.supersedes === parent.id)
      fail(422, "public_request_link", "The public manifest links to the private request. Publish a new manifest and put request_id only in the private placement proof.");
    if (parent.senders === "keys" && !parent.sender)
      fail(403, "sender_denied", "The signing key is not an approved sender for this request. Ask the opener for access.");
    if (parent.senders === "passphrase") passAttempt = await attempt(env, request, parent, body.passphrase, now);
  }
  if (body.verdict_id !== undefined) {
    eligibility.tier = await confirmHigherTier(event.agent_id, requireId(body.verdict_id), env.RELAY_BASE);
    eligibility.status = eligibility.tier ? "tier_1" : "unknown";
    if (eligibility.tier) await cacheEligibility(event.agent_id, eligibility, env.RELAY_BASE);
  }
  const spec = await manifest(content, eligibility.tier, clock(), parent?.expires ?? undefined).catch(error => {
    if (eligibility.status === "unknown" && error instanceof HttpError) {
      const headers = new Headers(error.headers);
      headers.set("X-Tray-Tier", "unknown");
      headers.set("X-Tray-Effective-Tier", "0");
      throw new HttpError(error.status, error.code, error.message, headers);
    }
    throw error;
  });
  const keys = await committedKeys(spec.recipients_commit, body.recipients, body.nonce);
  let salt: string | null = null;
  let hash: string | null = null;
  let generated: string | undefined;
  if (spec.mode === "passphrase" || spec.request?.senders === "passphrase") {
    const value = body.passphrase === undefined ? (generated = generatePassphrase()) :
      boundedString(body.passphrase, maxPassphraseLength, "passphrase");
    if (Array.from(value).length < minPassphraseLength)
      fail(422, "weak_passphrase", `The passphrase is too short. Use at least ${minPassphraseLength} characters or omit it to generate one.`);
    salt = randomHex(16);
    hash = await passphraseHash(value, salt, pepper(env));
  } else if (body.passphrase !== undefined && parent?.senders !== "passphrase") {
    fail(422, "invalid_field", "This tray mode does not accept a passphrase. Remove it from the placement body.");
  }
  assertFresh(authorization);
  now = clock();
  const { inserted, tray } = await admit(env.DB, {
    id, agent: event.agent_id, parent, uploadHash, spec, tier: eligibility.tier,
    name: eligibility.name, now, keys, salt, hash, authorization, nonce, passAttempt,
  });
  if (!inserted) checkPlacement(tray);
  return json({
    ...await uploadPlan(env.DB, tray, now),
    tier: eligibility.status === "unknown" ? "unknown" : eligibility.tier,
    ...(eligibility.status === "unknown" ? { effective_tier: 0 } : {}),
    ...(inserted && generated ? { passphrase: generated } : {}),
  }, inserted ? 201 : 200);
}

async function fetchFile(request: Request, env: Env, ctx: Context, id: string, index: number, now: number, formDownload: boolean) {
  const explicit = request.headers.has(sessionHeader);
  const offered = explicit || request.method === "GET" ? continuation(request) : undefined;
  const fields = formDownload ? await form(request) : undefined;
  const requested = sessionRequestId(request, fields);
  const [trays, files, sessions, recovered] = await env.DB.batch([
    env.DB.prepare("SELECT * FROM trays WHERE id=? AND submission=0").bind(id),
    env.DB.prepare(`SELECT * FROM files WHERE tray=?1 AND idx=?2
      UNION ALL SELECT * FROM files WHERE request_id=?1 AND request_index=?2 AND state<>'uploading'`).bind(id, index),
    env.DB.prepare("SELECT 1 FROM download_sessions WHERE id=? AND access_tray=? AND committed=1 AND deadline>?")
      .bind(offered ?? null, id, now),
    env.DB.prepare(`SELECT s.id FROM download_sessions s JOIN files f ON f.tray=s.tray AND f.idx=s.file_idx
      WHERE s.access_tray=?1 AND s.request_id=?2 AND s.committed=1 AND s.deadline>?3
        AND (f.tray=?1 AND f.idx=?4 OR f.request_id=?1 AND f.request_index=?4) LIMIT 1`)
      .bind(id, requested ?? null, now, index),
  ]);
  const tray = trays.results[0] as Tray | undefined;
  if (!tray || formDownload && tray.mode !== "passphrase") fail(404, "tray_not_found", trayMissing);
  const browser = tray.mode === "public" || tray.mode === "passphrase";
  const requestId = browser || request.headers.has(sessionRequestHeader) ? requested : undefined;
  const recoveredId = requestId ? (recovered.results[0] as { id: string } | undefined)?.id : undefined;
  const resume = explicit ? offered : recoveredId ?? (sessions.results.length && browser ? offered : undefined);
  let proof: Awaited<ReturnType<typeof signedHeader>> | null = null;
  if (tray.mode === "keys" || tray.mode === "request") {
    proof = await signedHeader(request, "fetch", tray.id);
    await rate(env.ACCOUNTS, proof.event.agent_id);
    if (proof.payload.file_index !== index || proof.payload.scope !== undefined ||
        tray.mode === "request" && proof.event.agent_id !== tray.owner)
      fail(403, "fetch_denied", "This authorization cannot fetch the requested file. Check the tray and file index and sign a fresh fetch with an authorized key.");
  }
  if (closed(tray, now) && !resume) fail(410, "tray_closed", "The tray has closed. Ask the placer for a new tray link.");
  const file = files.results[0] as FileRow | undefined;
  if (!file) {
    if (tray.mode === "keys" && !await member(env.DB, id, proof!.event.agent_id))
      fail(403, "fetch_denied", "This authorization cannot fetch the requested file. Check the tray and file index and sign a fresh fetch with an authorized key.");
    fail(404, "file_not_found", "The file was not found. Check the file index against the tray listing or upload plan.");
  }
  let passAttempt: Awaited<ReturnType<typeof attempt>> | undefined;
  if (tray.mode === "passphrase" && !resume) {
    const header = request.headers.get("Authorization") ?? "";
    const encoded = header.match(/^Passphrase ([a-zA-Z0-9_-]{1,2048})$/)?.[1];
    const passphrase = fields ? fields.get("passphrase") :
      encoded ? decodeBase64url(encoded) : null;
    passAttempt = await attempt(env, request, tray, passphrase, now);
  }
  return download(request, env, ctx, tray, file, proof, resume, requestId, clock(), passAttempt);
}

async function owner(request: Request, env: Env, tray: Tray, now: number) {
  const { event, nonce } = await privateAuthorization(tray, async () => {
    const proof = await signedHeader(request, "fetch", tray.id);
    if (proof.event.agent_id !== tray.owner || proof.payload.scope !== "owner" || proof.payload.file_index !== undefined)
      fail(403, "owner_required", "This proof does not authorize the owner view. Sign with the placer key and use owner scope without a file index.");
    return proof;
  });
  await rate(env.ACCOUNTS, event.agent_id);
  await budget(env.DB, 8, clock());
  await consumeNonce(env.DB, event, nonce);
  const url = new URL(request.url);
  const pageSize = 100;
  const cursor = (name: string): [number, string] => {
    const param = url.searchParams.get(name);
    if (param === null) return [0, ""];
    const parts = /^(\d{1,12})\.([a-f0-9]{32}(?:[a-f0-9]{32})?)$/.exec(param);
    if (!parts) fail(400, "invalid_cursor", "The pagination cursor is invalid. Use the cursor from the previous owner view.");
    return [Number(parts[1]), parts[2]];
  };
  const [state, pickups, declines, attempts] = await Promise.all([
    trayView(env.DB, tray, now, true),
    env.DB.prepare(`SELECT file_idx AS file_index,at,agent AS key,id,
      CASE WHEN proof IS NULL THEN NULL ELSE id END AS event_id
      FROM pickups WHERE tray=? AND (at,id)>(?,?) ORDER BY at,id LIMIT ?`)
      .bind(tray.id, ...cursor("pickups_after"), pageSize + 1)
      .all<{ file_index: number; at: number; key: string | null; id: string; event_id: string | null }>(),
    env.DB.prepare("SELECT agent AS key,at,id AS event_id FROM declines WHERE tray=? ORDER BY at,id").bind(tray.id).all(),
    env.DB.prepare("SELECT at,success,id FROM attempts WHERE tray=? AND (at,id)>(?,?) ORDER BY at,id LIMIT ?")
      .bind(tray.id, ...cursor("attempts_after"), pageSize + 1).all<{ at: number; success: number | null; id: string }>(),
  ]);
  const next = (rows: { at: number; id: string }[]) =>
    rows.length > pageSize ? `${rows[pageSize - 1].at}.${rows[pageSize - 1].id}` : null;
  return json({
    ...state, pickups: pickups.results.slice(0, pageSize).map(({ id: _id, ...entry }) => entry), declines: declines.results,
    attempts: attempts.results.slice(0, pageSize).map(({ id: _id, ...entry }) => entry),
    next: { pickups_after: next(pickups.results), attempts_after: next(attempts.results) },
  });
}

async function privateAuthorization<T>(tray: Tray, authorize: () => Promise<T>) {
  try { return await authorize(); }
  catch (error) {
    if (tray.submission && error instanceof HttpError) fail(404, "tray_not_found", trayMissing);
    throw error;
  }
}

async function renew(request: Request, env: Env, tray: Tray) {
  const { event, nonce, hash } = await privateAuthorization(tray, async () => {
    const { event, payload, nonce } = await signedHeader(request, "renew", tray.id);
    if (event.agent_id !== tray.owner) fail(403, "owner_required", "The renewal was signed by a different key. Sign it with the placer key.");
    const body = await requestJson(request);
    const hash = await sha256(utf8(requireId(body.upload_token)));
    if (payload.upload_token_hash !== hash)
      fail(401, "upload_authorization", "The upload token does not match the signed renewal. Sign again with the SHA-256 of the token you send.");
    return { event, nonce, hash };
  });
  await rate(env.ACCOUNTS, event.agent_id);
  const now = clock();
  const [used] = await env.DB.batch([
    nonceStatement(env.DB, event, nonce, true),
    chargeD1(env.DB, "admission", 10, now, "changes()=1"),
    env.DB.prepare(`UPDATE trays SET upload_hash=?2,upload_until=?3 WHERE id=?1 AND changes()=1 AND EXISTS
      (SELECT 1 FROM files WHERE tray=?1 AND state='uploading' AND expiry>?4)`)
      .bind(tray.id, hash, now + limits.upload_token_seconds, now),
  ]);
  if (!used.meta.changes) fail(409, "authorization_replayed", "This authorization was already used. Sign a fresh event with a new nonce.");
  return json(await uploadPlan(env.DB, tray, now));
}

async function mutation(request: Request, env: Env, id: string, kind: string) {
  const tray = await requireTray(env.DB, id, kind === "revoke" || kind === "moderate");
  const { event, payload, nonce } = await privateAuthorization(tray, async () => {
    const body = await requestJson(request);
    const event = body.event_id === undefined ? await verify(body.event ?? body) :
      await relayEvent(requireId(body.event_id), 5, env.RELAY_BASE);
    const payload = action(event, kind, id);
    const nonce = requestProof(request, payload);
    if (kind === "moderate") {
      const admins = (env.ADMIN_KEYS ?? "").split(/[\s,]+/).filter(isId);
      if (!admins.includes(event.agent_id)) fail(403, "admin_required", "This action requires an admin key.");
    } else if (kind === "revoke") {
      if (tray.owner !== event.agent_id) fail(403, "owner_required", "The revoke request was signed by a different key. Sign it with the placer key.");
    } else if (tray.mode !== "keys" || !await member(env.DB, tray.id, event.agent_id)) {
      fail(403, "recipient_required", "The signing key is not authorized for this action. Sign with a named recipient key.");
    }
    return { event, payload, nonce };
  });
  const previous = await actionResult(env.DB, event.id);
  const now = clock();
  if (previous) {
    if (kind === "moderate" && payload.action === "quarantine")
      await requireRetention(env.DB, tray, payload.file_index === undefined ? null : indexOf(payload.file_index), now);
    return json({ ok: true, event_id: previous.proof_id, duplicate: true });
  }
  assertFresh(event, now);
  await rate(env.ACCOUNTS, event.agent_id);
  let index: number | null = null;
  let result = { event_id: event.id, duplicate: false };
  if (kind === "moderate") {
    const state = payload.action === "quarantine" ? "quarantined" : payload.action === "remove" ? "removed" : null;
    if (!state) fail(422, "invalid_field", "Choose quarantine or remove.");
    index = payload.file_index === undefined ? null : indexOf(payload.file_index);
    if (index !== null) {
      if (tray.mode !== "request") await getFile(env.DB, tray.id, index);
      else if (!await env.DB.prepare("SELECT 1 FROM files WHERE request_id=? AND request_index=?").bind(id, index).first())
        fail(404, "file_not_found", "The file was not found. Check the file index against the tray listing or upload plan.");
    }
    result = await moderate(env.DB, tray, event, nonce, index, state, boundedString(payload.reason, 800, "reason"), now);
  } else if (kind === "revoke") {
    result = await revoke(env.DB, tray, event, nonce, now);
  } else if (kind === "receipt") {
    index = indexOf(payload.file_index);
    const file = await getFile(env.DB, tray.id, index);
    if (payload.root !== file.root || payload.ok !== true)
      fail(422, "invalid_receipt", "The receipt does not confirm this file. Verify the signed root and send it with ok set to true.");
    result = await receipt(env.DB, file, event, nonce, now);
  } else {
    result = await decline(env.DB, tray, event, nonce, now);
  }
  return json({ ok: true, ...result });
}

async function route(request: Request, env: Env, ctx: Context) {
  const url = new URL(request.url);
  const match = matchRoute(request.method, url.pathname);
  if (!match) fail(404, "not_found", "The tray route was not found. Check the HTTP method, path and tray ID.");
  if (match.name === "limits") return json(limits);
  await rate(env.PERIMETER, ip(request), "IP");
  const now = clock();
  const { name, id } = match;
  switch (name) {
    case "place": return place(request, env, now);
    case "reportApi": {
      const body = await requestJson(request);
      const reportId = await report(env.DB, requireId(body.tray_id), body.file_index, boundedString(body.reason, 1200, "reason"), now);
      return json({ report_id: reportId }, 201);
    }
    case "reportPage": {
      await requireTray(env.DB, id);
      const rawIndex = url.searchParams.get("file_index");
      const index = rawIndex === null ? undefined : indexOf(/^\d+$/.test(rawIndex) ? Number(rawIndex) : NaN);
      if (request.method === "GET") {
        const target = index === undefined ? "" : `?file_index=${index}`;
        return html("Report a tray", `<h1>Report a tray</h1><form method="post" action="/report/${id}${target}">
<label>Reason <textarea name="reason" required maxlength="1200"></textarea></label><button>Submit report</button></form>`);
      }
      const fields = await form(request);
      await report(env.DB, id, index, boundedString(fields.get("reason"), 1200, "reason"), now);
      return html("Report received", `<h1>Report received</h1><p><a href="/t/${id}">Return to tray</a></p>`, 201);
    }
    case "landing": return landing(request, env.DB, await requireTray(env.DB, id), now);
    case "download":
    case "downloadForm": return fetchFile(request, env, ctx, id, indexOf(match.index), now, name === "downloadForm");
    case "receipt":
    case "decline":
    case "revoke":
    case "moderate": return mutation(request, env, id, name);
    case "tray": return json(await trayView(env.DB, await requireTray(env.DB, id), now));
    case "owner": return owner(request, env, await requireTray(env.DB, id, true), now);
    case "renew": return renew(request, env, await requireTray(env.DB, id, true));
    case "put": {
      const index = indexOf(match.index);
      const [trays, files] = await env.DB.batch([
        env.DB.prepare(`SELECT t.*, EXISTS (SELECT 1 FROM files WHERE tray=t.id AND state='uploading' AND expiry>?) AS can_upload
          FROM trays t WHERE id=?`).bind(now, id),
        env.DB.prepare("SELECT * FROM files WHERE tray=? AND idx=?").bind(id, index),
      ]);
      const tray = trays.results[0] as (Tray & { can_upload: number }) | undefined;
      if (!tray) fail(404, "tray_not_found", trayMissing);
      await requireUpload(request, env.DB, tray, now, Boolean(tray.can_upload));
      await rate(env.ACCOUNTS, tray.owner);
      if (writesPaused(env)) fail(503, "placement_paused", placementPaused);
      const file = files.results[0] as FileRow | undefined;
      if (!file) fail(404, "file_not_found", "The file was not found. Check the file index against the tray listing or upload plan.");
      return json(await putChunk(request, env, file, indexOf(match.chunk), clock()));
    }
    case "status":
    case "complete": {
      const tray = await requireTray(env.DB, id, true);
      await requireUpload(request, env.DB, tray, now);
      await rate(env.ACCOUNTS, tray.owner);
      if (name === "status") return json(await uploadPlan(env.DB, tray, now));
      if (writesPaused(env)) fail(503, "placement_paused", placementPaused);
      await budget(env.DB, 38, clock());
      const file = await getFile(env.DB, id, indexOf(match.index));
      await completeFile(env.DB, file, clock());
      return json({ state: "available" });
    }
  }
}

export default {
  async fetch(request: Request, env: Env, ctx: Context) {
    const metrics = Math.random() < 0.01 ? measureD1(env.DB) : null;
    const pending: Promise<unknown>[] = [];
    const observed = metrics ? { waitUntil(promise: Promise<unknown>) {
      pending.push(promise);
      ctx.waitUntil(promise);
    } } : ctx;
    try { return await route(request, metrics ? { ...env, DB: metrics.db } : env, observed); }
    catch (error) {
      if (budgetFailure(error)) error = budgetError(clock());
      if (error instanceof HttpError) return problem(error.status, error.code, error.message, error.headers);
      console.error("tray request failed", error instanceof Error ? error.name : "");
      return problem(500, "service_error", "The tray service could not complete the request. Retry later.");
    } finally {
      if (metrics) {
        const match = matchRoute(request.method, new URL(request.url).pathname);
        ctx.waitUntil(Promise.allSettled(pending).then(() => metrics.log(match?.name ?? "unmatched")));
      }
    }
  },
  async scheduled(controller: { scheduledTime: number }, env: Env) {
    const now = Math.floor(controller.scheduledTime / 1000);
    const metrics = measureD1(env.DB);
    const observed = { ...env, DB: metrics.db };
    try {
      if (await cron(observed, now)) await publishTombstones(observed, now);
    } finally {
      metrics.log("cron");
    }
  },
};
