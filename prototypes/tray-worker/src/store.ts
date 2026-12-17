import { chargeD1, chargeR2 } from "./budgets.js";
import type { SignedEvent } from "./crypto.js";
import { DAY, HOUR, ioLease, limits, MINUTE, placementPaused } from "./config.js";
import { constantEqual, isId, nonceStatement, randomHex, sha256, utf8 } from "./crypto.js";
import { fail, retryHeaders, utcResetIn } from "./http.js";
import type { Manifest, Mode, Senders, Tier } from "./manifest.js";
import type { Database, Env } from "./platform.js";

export interface Tray {
  id: string; owner: string; parent: string | null; submission: number; mode: Mode; title: string; description: string;
  placer_name: string | null; supersedes: string | null; upload_hash: string | null; upload_until: number | null; peppered: number; revision: number; tombstone_revision: number | null; expires: number | null;
  senders: Senders | null; max_files: number | null; max_file_bytes: number | null; max_total_bytes: number | null;
  salt: string | null; pass_hash: string | null; pass_iterations: number | null; closed: number | null; outcome: string | null;
  reason: string | null; revoke_event: string | null; tombstone_id: string | null; pruned: number;
}

type FileState = "uploading" | "available" | "expired" | "revoked" | "picked_up" | "removed" | "quarantined";
export interface FileRow {
  tray: string; idx: number; request_id: string | null; request_index: number | null; owner: string;
  tier: Tier; name: string; type: string; size: number; chunk_size: number; chunk_count: number; hashes: string | null;
  root: string; declared_sha: string | null; expiry: number; alt: string | null; licence: string | null;
  max_pickups: number | null; pickups: number; pickup_band: string | null; state: FileState;
  terminal: number | null; reason: string | null; released: number;
}

export const chunkKey = (tray: string, file: number, chunk: number, generation: string | null = null) =>
  `${generation?.startsWith("v3-") ? "file" : "tray"}/${tray}/${file}/${chunk}` + (generation === null ? "" : `/${generation}`);
export const ip = (request: Request) => request.headers.get("CF-Connecting-IP") ?? "local";
export const closed = (tray: Pick<Tray, "closed" | "expires">, now: number) => tray.closed !== null || tray.expires !== null && tray.expires <= now;
export const fileState = (file: FileRow, now: number) => {
  if (file.state === "quarantined") return "removed";
  if ((file.state === "available" || file.state === "uploading") && file.expiry <= now) return "expired";
  return file.state;
};

export async function rate(binding: Env["PERIMETER"], subject: string, scope: "IP" | "key" = "key") {
  const limit = scope === "IP" ? limits.perimeter_per_minute : limits.key_per_minute;
  if (!(await binding.limit({ key: subject })).success)
    fail(429, "rate_limit", `The limit is ${limit} requests per ${scope} per ${MINUTE} seconds. Retry in ${MINUTE} seconds.`,
      retryHeaders(MINUTE));
}

export const trayMissing = "The tray was not found. Check the tray ID and credentials.";
export const uploadClosed = "This file is closed for uploads. Check the upload plan and place a new manifest if needed.";

// Reserve estimated rows before normal traffic writes. Costs include index
// maintenance, deferred work and the write of this counter itself.
export async function budget(db: Database, cost: number, now: number) {
  await chargeD1(db, "admission", cost, now).run();
}

export async function getTray(db: Database, id: string) {
  return db.prepare("SELECT * FROM trays WHERE id=?").bind(id).first<Tray>();
}
export async function requireTray(db: Database, id: string, submission = false) {
  const tray = await getTray(db, id);
  if (!tray || (tray.submission && !submission)) fail(404, "tray_not_found", trayMissing);
  return tray;
}
export async function getFile(db: Database, tray: string, index: number) {
  const file = await db.prepare("SELECT * FROM files WHERE tray=? AND idx=?").bind(tray, index).first<FileRow>();
  if (!file) fail(404, "file_not_found", "The file was not found. Check the file index against the tray listing or upload plan.");
  return file;
}

export async function member(db: Database, tray: string, agent: string) {
  return Boolean(await db.prepare("SELECT 1 FROM members WHERE tray=? AND agent=?").bind(tray, agent).first());
}

export async function requireUpload(request: Request, db: Database, tray: Tray, now: number, canUpload?: boolean) {
  const token = request.headers.get("Authorization")?.match(/^Bearer ([0-9a-f]{64})$/)?.[1];
  if (!token || !tray.upload_hash || !constantEqual(tray.upload_hash, await sha256(utf8(token)))) {
    if (tray.submission) fail(404, "tray_not_found", trayMissing);
    fail(401, "upload_authorization", "The upload bearer is missing or invalid. Send the bearer issued for this manifest.");
  }
  if ((tray.upload_until ?? 0) <= now || !(canUpload ?? await db.prepare(
    "SELECT 1 FROM files WHERE tray=? AND state='uploading' AND expiry>? LIMIT 1",
  ).bind(tray.id, now).first())) {
    if (tray.submission) fail(404, "tray_not_found", trayMissing);
    fail(401, "upload_expired", `The upload credential has expired or no files are uploadable. Check the file expiry and renew with a fresh placer signature if the tray is still open. Credentials last up to ${limits.upload_token_seconds / HOUR} hours.`);
  }
}

interface Placement {
  id: string; agent: string; parent: Tray | null; uploadHash: string; spec: Manifest;
  tier: Tier; name: string | null; now: number; keys: string[]; salt: string | null; hash: string | null;
  authorization: SignedEvent; nonce: string; passAttempt?: { id: string; upgrade: string | null };
}

export async function admit(db: Database, p: Placement) {
  const policy = limits.tiers[p.tier];
  const total = p.spec.files.reduce((bytes, file) => bytes + file.size, 0);
  const request = p.spec.request;
  const parentId = p.parent?.id ?? null;
  const maxFile = Math.max(0, ...p.spec.files.map(file => file.size));

  // Admission and allocations share one write transaction, so concurrent
  // trays cannot both claim the same quota or request file indexes.
  const decision = `SELECT CASE
    WHEN EXISTS (SELECT 1 FROM settings WHERE name='STOP' AND value='1') THEN 'paused'
    WHEN EXISTS (SELECT 1 FROM trays WHERE id=?1) THEN 'exists'
    WHEN EXISTS (SELECT 1 FROM auth_nonces WHERE agent=?4 AND nonce=?12) THEN 'replay'
    WHEN COALESCE((SELECT bytes FROM live_allocations WHERE subject='*'),0)+?2>?3 THEN 'global'
    WHEN COALESCE((SELECT bytes FROM live_allocations WHERE subject=?4),0)+?2>?5 THEN 'bytes'
    WHEN (SELECT files FROM live_allocations WHERE subject='*')+?11>${limits.global_live_files} THEN 'files'
    WHEN (SELECT COUNT(*) FROM trays WHERE owner=?4 AND created>=?6)>=?7 THEN 'daily'
    WHEN ?8 IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM trays r WHERE r.id=?8 AND r.mode='request' AND r.closed IS NULL AND r.expires>?9
        AND r.max_file_bytes>=?10
        AND r.max_files>=?11+(SELECT COUNT(*) FROM files WHERE request_id=?8)
        AND r.max_total_bytes>=?2+COALESCE((SELECT SUM(size) FROM files WHERE request_id=?8),0)
    ) THEN 'request'
    ELSE 'ok' END AS result`;
  const guards = [p.id, total, limits.global_live_bytes, p.agent, policy.live_bytes_per_key,
    Math.floor(p.now / DAY) * DAY, policy.trays_per_day, parentId, p.now, maxFile, p.spec.files.length];
  const guard = db.prepare(decision).bind(...guards, p.nonce);
  const insert = db.prepare(`INSERT INTO trays
    (id,owner,parent,submission,mode,title,description,placer_name,supersedes,created,upload_hash,
     expires,senders,max_files,max_file_bytes,max_total_bytes,salt,pass_hash,pass_iterations,upload_until,peppered)
    SELECT ?1,?4,?8,?8 IS NOT NULL,?13,?14,?15,?16,?17,?9,?18,?19,?20,?21,?22,?23,?24,?25,?26,?9+${limits.upload_token_seconds},?25 IS NOT NULL
    WHERE (${decision})='ok'`)
    .bind(...guards, p.nonce, p.spec.mode, p.spec.title, p.spec.description, p.name, p.spec.supersedes, p.uploadHash,
      request?.expires_at ?? null, request?.senders ?? null, request?.max_files ?? null,
      request?.max_bytes_per_file ?? null, request?.max_total_bytes ?? null, p.salt, p.hash,
      p.hash ? limits.passphrase_iterations : null);
  const writeFiles = db.prepare(`INSERT INTO files
    (tray,idx,request_id,request_index,owner,name,type,size,chunk_size,chunk_count,hashes,root,declared_sha,expiry,alt,licence,max_pickups,tier)
    SELECT ?1,CAST(j.key AS INTEGER),?2,
      CASE WHEN ?2 IS NOT NULL THEN (SELECT COALESCE(MAX(request_index)+1,0) FROM files WHERE request_id=?2)+CAST(j.key AS INTEGER) END,
      ?3,j.value->>'name',j.value->>'type',j.value->>'size',j.value->>'chunk_size',
      json_array_length(j.value,'$.chunks'),j.value->'chunks',j.value->>'root',j.value->>'sha256',
      j.value->>'expires_at',j.value->>'alt',j.value->>'licence',?4,?6
    FROM json_each(?5) j WHERE changes()=1`)
    .bind(p.id, parentId, p.agent, p.spec.max_pickups, JSON.stringify(p.spec.files), p.tier);
  // Request trays insert no files. For file trays, changes() is the number
  // of file rows just inserted, and zero on an idempotent replay.
  const writeMembers = db.prepare(`INSERT INTO members SELECT ?,value FROM json_each(?) WHERE changes()>0`)
    .bind(p.id, JSON.stringify(p.keys));
  const dependents = request ? [writeMembers] : [writeFiles, writeMembers];
  const cost = 20 + 18 * p.spec.files.length + 3 * p.keys.length;
  const [checked, inserted, ...rest] = await db.batch([
    guard, insert,
    // No duplicate can pass the guard in this same D1 transaction.
    nonceStatement(db, p.authorization, p.nonce, false, "changes()=1"),
    chargeD1(db, "admission", cost, p.now, "changes()=1"),
    ...dependents,
    ...(p.passAttempt ? [db.prepare("UPDATE attempts SET success=1 WHERE id=?").bind(p.passAttempt.id),
      ...(p.passAttempt.upgrade ? [db.prepare("UPDATE trays SET pass_hash=?,peppered=1 WHERE id=? AND peppered=0")
        .bind(p.passAttempt.upgrade, parentId)] : [])] : []),
    db.prepare("SELECT * FROM trays WHERE id=?").bind(p.id),
  ]);
  const tray = rest.at(-1)!.results[0] as Tray | undefined;
  if (inserted.meta.changes) return { inserted: true, tray: tray! };
  const outcome = (checked.results[0] as { result: string })?.result;
  if (outcome === "exists") return { inserted: false, tray: tray! };
  if (outcome === "replay") fail(409, "authorization_replayed", "This authorization was already used. Sign a fresh event with a new nonce.");
  if (outcome === "paused") fail(503, "placement_paused", placementPaused);
  if (outcome === "files") fail(507, "live_file_limit", `The service is at its limit of ${limits.global_live_files} live files. Retry once files have expired or been removed.`);
  if (outcome === "global") fail(507, "global_live_limit", `The service cannot fit this tray within the shared ${limits.global_live_bytes.toLocaleString("en-US")}-byte live storage limit. Submit fewer or smaller files or retry after files expire.`);
  if (outcome === "bytes") fail(429, "key_live_limit", `This tray would exceed the live storage limit of ${policy.live_bytes_per_key.toLocaleString("en-US")} bytes per key. Revoke an unused tray, submit smaller files or wait for files to expire.`);
  if (outcome === "daily") {
    const wait = utcResetIn(p.now);
    fail(429, "daily_tray_limit",
      `The key has used its ${policy.trays_per_day} trays per UTC day. Retry at 00:00 UTC (${wait} seconds).`, retryHeaders(wait));
  }
  fail(409, "request_limit",
    `The request tray closed or cannot fit this submission. Its limits are ${p.parent!.max_files} files, ${p.parent!.max_file_bytes} bytes per file and ${p.parent!.max_total_bytes} bytes total. Check the tray state and send fewer or smaller files, or ask for a new request.`);
}

export async function uploadPlan(db: Database, tray: Pick<Tray, "id" | "mode" | "submission" | "closed" | "expires" | "outcome">, now: number) {
  const result = await db.prepare(`SELECT f.*, (SELECT json_group_array(c.idx)
    FROM chunks c WHERE c.tray=f.tray AND c.file_idx=f.idx AND c.ready=1) AS present
    FROM files f WHERE f.tray=? ORDER BY f.idx`).bind(tray.id).all<FileRow & { present: string }>();
  return {
    manifest_id: tray.id,
    url: tray.submission ? undefined : `/t/${tray.id}`,
    mode: tray.mode,
    ...(tray.mode === "request" ? { request_state: tray.outcome ?? (closed(tray, now) ? "expired" : "open") } : {}),
    files: result.results.map(file => ({
      file_index: file.idx, state: fileState(file, now), expires_at: file.expiry, chunk_size: file.chunk_size,
      chunks: (JSON.parse(file.hashes ?? "[]") as string[]).map((hash, index) => ({
        index, sha256: hash, size: chunkBytes(file, index),
        url: `/api/trays/${tray.id}/files/${file.idx}/chunks/${index}`,
      })),
      present: (JSON.parse(file.present) as number[]).sort((a, b) => a - b),
      complete: `/api/trays/${tray.id}/files/${file.idx}/complete`,
    })),
  };
}

export function chunkBytes(file: FileRow, chunk: number) {
  return Math.min(file.chunk_size, file.size - chunk * file.chunk_size);
}

export interface WriteReservation {
  token: string; tray: string; file_idx: number; idx: number; deadline: number;
  started: number; settled: number; attempts: number; legacy: number;
}

export async function claimChunk(db: Database, file: FileRow, idx: number, now: number) {
  const token = "v3-" + randomHex(16);
  const bytes = chunkBytes(file, idx);
  const day = Math.floor(now / DAY);
  const pointers = [file.tray, file.idx, idx] as const;
  const decision = `SELECT CASE
    WHEN NOT EXISTS (SELECT 1 FROM files WHERE tray=?1 AND idx=?2 AND state IN ('uploading','available') AND expiry>?4) THEN 'closed'
    WHEN EXISTS (SELECT 1 FROM settings WHERE name='STOP' AND value='1') THEN 'paused'
    WHEN EXISTS (SELECT 1 FROM chunks WHERE tray=?1 AND file_idx=?2 AND idx=?3 AND ready=1) THEN 'ready'
    WHEN ?3<>0 AND NOT EXISTS (SELECT 1 FROM chunks WHERE tray=?1 AND file_idx=?2 AND idx=0 AND ready=1) THEN 'inspect'
    WHEN EXISTS (SELECT 1 FROM write_reservations WHERE tray=?1 AND file_idx=?2 AND idx=?3
      AND (state='pending' OR (started=1 AND settled=0))) THEN 'busy'
    WHEN COALESCE((SELECT bytes FROM daily_upload WHERE day=?5),0)+?6>?7 THEN 'daily'
    WHEN EXISTS (SELECT 1 FROM write_reservations WHERE tray=?1 AND file_idx=?2 AND idx=?3 AND extra=0)
      AND ((SELECT bytes FROM live_allocations WHERE subject='*')+?6>?8
        OR (SELECT bytes FROM live_allocations WHERE subject=?9)+?6>?10) THEN 'overlap'
    ELSE 'ok' END AS outcome`;
  const guards = [...pointers, now, day, bytes, limits.global_daily_upload_bytes,
    limits.global_live_bytes, file.owner, limits.tiers[file.tier ?? 0].live_bytes_per_key];
  const [_, check, claim] = await db.batch([
    db.prepare(`UPDATE write_reservations SET state='garbage',
      next_attempt=CASE WHEN started=1 AND settled=0 THEN deadline+?5 ELSE ?4 END
      WHERE tray=?1 AND file_idx=?2 AND idx=?3 AND state='pending' AND deadline<=?4`).bind(...pointers, now, 2 * DAY),
    db.prepare(decision).bind(...guards),
    db.prepare(`INSERT INTO write_reservations
      (token,tray,file_idx,idx,owner,reserved_day,reserved_bytes,deadline,state,next_attempt,started)
      SELECT ?11,?1,?2,?3,?9,?5,?6,?12,'pending',?12,1
      WHERE (${decision})='ok'`).bind(...guards, token, now + ioLease),
    chargeR2(db, "put", 1, now, "changes()=1"),
    chargeD1(db, "admission", 38, now, "changes()=1"),
    db.prepare(`INSERT INTO daily_upload SELECT ?,? WHERE changes()=1
      ON CONFLICT(day) DO UPDATE SET bytes=daily_upload.bytes+excluded.bytes`).bind(day, bytes),
    db.prepare(`UPDATE write_reservations SET extra=1 WHERE tray=?1 AND file_idx=?2 AND idx=?3
      AND extra=0 AND state='garbage' AND changes()=1`).bind(...pointers),
  ]);
  if (claim.meta.changes) return token;
  switch ((check.results[0] as { outcome: string }).outcome) {
    case "ready": return null;
    case "closed": fail(410, "file_closed", uploadClosed);
    case "inspect": fail(409, "inspect_first", "Chunk 0 is missing. Upload it successfully before sending other chunks.");
    case "busy": fail(409, "chunk_busy", "This chunk has a pending upload. Check the upload plan and retry the same chunk if it is still missing.");
    case "paused": fail(503, "placement_paused", placementPaused);
    case "daily": {
      const wait = utcResetIn(now);
      fail(429, "daily_upload_limit",
        `This chunk exceeds the remaining shared upload budget of ${limits.global_daily_upload_bytes.toLocaleString("en-US")} bytes per UTC day. Retry at 00:00 UTC (${wait} seconds).`,
        retryHeaders(wait));
    }
    default: fail(507, "write_overlap_limit",
      `A pending write still counts toward the storage caps of ${limits.global_live_bytes.toLocaleString("en-US")} bytes shared and ${limits.tiers[file.tier ?? 0].live_bytes_per_key.toLocaleString("en-US")} bytes per key. Check the upload plan and retry after cleanup.`);
  }
}

export async function finishChunk(db: Database, token: string, success: boolean, now: number) {
  const [finalized] = await db.batch([
    db.prepare(`INSERT INTO chunks(tray,file_idx,idx,token,deadline,ready,generation)
      SELECT w.tray,w.file_idx,w.idx,w.token,0,1,w.token FROM write_reservations w
      JOIN files f ON f.tray=w.tray AND f.idx=w.file_idx
      WHERE w.token=?1 AND ?2 AND w.state='pending' AND w.deadline>?3
        AND f.state='uploading' AND f.expiry>?3 ON CONFLICT DO NOTHING`).bind(token, Number(success), now),
    db.prepare("DELETE FROM write_reservations WHERE token=? AND changes()=1").bind(token),
    db.prepare("UPDATE write_reservations SET state='garbage',settled=1,next_attempt=? WHERE token=?").bind(now, token),
  ]);
  return finalized.meta.changes === 1;
}

export async function completeFile(db: Database, file: FileRow, now: number) {
  const result = await db.prepare(`UPDATE files SET state='available'
    WHERE tray=?1 AND idx=?2 AND state='uploading' AND expiry>?3
      AND NOT EXISTS (SELECT 1 FROM settings WHERE name='STOP' AND value='1')
      AND chunk_count=(SELECT COUNT(*) FROM chunks WHERE tray=?1 AND file_idx=?2 AND ready=1)`)
    .bind(file.tray, file.idx, now).run();
  if (result.meta.changes) return;
  const state = fileState(await getFile(db, file.tray, file.idx), now);
  if (state === "available") return;
  if (state !== "uploading") fail(410, "file_closed", uploadClosed);
  if (await db.prepare("SELECT 1 FROM settings WHERE name='STOP' AND value='1'").first())
    fail(503, "placement_paused", placementPaused);
  fail(409, "missing_chunks", "Some chunks are missing. Check the upload plan, send the missing chunks and complete the file again.");
}

export async function report(db: Database, trayId: string, index: unknown, reason: string, now: number) {
  const tray = await requireTray(db, trayId);
  const id = randomHex(16);
  if (index !== undefined && (typeof index !== "number" || !Number.isSafeInteger(index) || index < 0))
    fail(422, "invalid_index", "The file_index is invalid. Use a nonnegative integer from the tray listing.");
  // A report must not give a sender a way to probe request-tray indexes.
  if (tray.mode !== "request" && typeof index === "number") await getFile(db, trayId, index);
  await budget(db, 6, now);
  await db.prepare("INSERT INTO reports VALUES (?,?,?,?,?)").bind(id, trayId,
    typeof index === "number" ? index : null, reason, now).run();
  return id;
}

export const requireId = (id: unknown) => {
  if (!isId(id)) fail(400, "invalid_id", "An ID or token is invalid. Send the full 64-character lowercase hexadecimal value.");
  return id;
};
