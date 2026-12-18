import { randomHex } from "../../tray-worker/src/crypto.js";
import { HOUR } from "../../tray-worker/src/config.js";
import { clock, fail, HttpError, retryHeaders, utcResetIn } from "../../tray-worker/src/http.js";
import type { Database, Statement } from "../../tray-worker/src/platform.js";
import type { EarlySlot } from "./icons.js";
import { eligibilityDetail } from "./icons.js";
import { collisionKey, matchesLabel, validSlug } from "./labels.js";
import { authAge, isHtml, fileTooLarge, fresh, publishingPaused, staleProof } from "./protocol.js";
import type { Proof } from "./protocol.js";

// These caps are enforced by the database schema. Keep SQL error matching
// and the user-facing limits together.
const siteBytes = 300_000_000;
const siteFiles = 256;
const storageBytes = 5_000_000_000;
const keyWrites = 300;
const dailyWrites = 77_600;
const publishingWrites = 71_000;
const dailyClassA = 2000;
const errors = [
  ["authorization_replayed", 409, "authorization_replayed", "This authorization was already used. Sign a fresh event with a new nonce."],
  ["stale_signature", 401, "stale_signature", staleProof],
  ["file_busy", 409, "file_busy", "This file has a pending change. Check the file listing and sign a fresh request once the path is clear."],
  ["owner_mismatch", 403, "owner_mismatch", "This site is owned by another key. Sign with the site owner's key or use your own site label."],
  ["sites.owner", 403, "owner_mismatch", "This key already owns a site. Publish to its current label."],
  ["sites.slug", 403, "owner_mismatch", "This name is not available."],
  ["NOT NULL constraint failed: sites.label", 403, "owner_mismatch", "This name is not available."],
  ["registry_permanent", 403, "owner_mismatch", "This name is not available."],
  ["publishing_stopped", 503, "publishing_stopped", publishingPaused],
  ["pilot_owner_required", 403, "pilot_owner_required", "The key is outside the publishing pilot. Request access before retrying."],
  ["version_conflict", 412, "version_conflict", "The file no longer matches the signed precondition. Refresh the listing and sign with the current digest or confirmed absence."],
  ["site_disabled", 410, "site_disabled", "This site has been taken down. Contact support if you think this is an error."],
  ["file_too_large", 413, "file_too_large", fileTooLarge],
  ["site_quota", 507, "site_quota", `A site can hold at most ${siteBytes / 1_000_000} MB and ${siteFiles} files. Delete unused files or shrink this upload.`],
  ["key_quota", 429, "key_quota", `The key has used its ${keyWrites} writes per UTC day.`],
  [`writes <= ${dailyWrites}`, 429, "d1_budget", `The service has reached its daily publishing capacity of ${publishingWrites} write units.`],
  [`puts <= ${dailyClassA}`, 429, "r2_budget", `The service has reached its R2 budget of ${dailyClassA} uploads per UTC day.`],
  ["storage_full", 507, "storage_full", `Publishing has reached its shared ${storageBytes / 1_000_000_000} GB storage limit. Free space by deleting files or retry with a smaller upload.`],
] as const;

export async function write(db: Database, statements: Statement[]) {
  try { return await db.batch(statements); }
  catch (error) {
    const message = String(error).replace("nonces.owner", "authorization_replayed");
    const known = errors.find(([text]) => message.includes(text));
    if (!known) throw error;
    const [, status, code, detail] = known;
    if (status === 429) {
      const wait = utcResetIn(clock());
      fail(status, code, `${detail} Retry at 00:00 UTC (${wait} seconds).`, retryHeaders(wait));
    }
    throw new HttpError(status, code, detail);
  }
}

// A day can change while a stream, purge or cron invocation is running.
// Charge against the database clock in the transaction doing the work.
export function budget(db: Database, rows: number, puts = 0) {
  return db.prepare(`INSERT INTO daily(day,writes,puts) VALUES (unixepoch()/86400,?,?) ON CONFLICT(day) DO UPDATE SET
    writes=writes+excluded.writes,puts=puts+excluded.puts RETURNING day`).bind(rows, puts);
}

function nonce(db: Database, proof: Proof, now: number) {
  if (!fresh(proof.event.created_at, now)) fail(401, "stale_signature", staleProof);
  return db.prepare("INSERT INTO nonces VALUES (?,?,?)")
    .bind(proof.event.agent_id, proof.nonce, proof.event.created_at + authAge);
}

export interface Site {
  label: string; owner: string; slug: string; revision: number; disabled_at: number | null; reason: string | null;
}
export interface FileEntry { path: string; sha256: string; size: number; token: string }
export interface Change { path: string; sha256: string | null; size: number; expect?: string | null }
export interface JobItem extends Change { token: string; previous?: string | null }
export interface Job { label: string; owner: string; token: string; items: JobItem[]; day: number; expires: number }

export function site(db: Database, label: string) {
  return db.prepare("SELECT label,owner,slug,revision,disabled_at,reason FROM sites WHERE label=?")
    .bind(label).first<Site>();
}

export async function earlySlotEnabled(db: Database, slot: EarlySlot) {
  const setting = await db.prepare("SELECT value FROM settings WHERE name=?")
    .bind(`${slot.toUpperCase()}_EARLY`).first<{ value: string }>();
  return setting?.value !== "0";
}

const conflictingSite = `SELECT 1 FROM sites WHERE (label=?1 OR owner=?2 OR slug=?3 OR
  rtrim(replace(label,'-',''),'0123456789')=?4 OR rtrim(replace(slug,'-',''),'0123456789')=?4)
  AND NOT (label=?1 AND owner=?2 AND slug=?3)`;

function nameForLookup(label: string, slug: string) {
  return label === slug ? collisionKey(label) : null;
}

export function siteConflict(db: Database, label: string, slug: string, owner: string) {
  return db.prepare(conflictingSite + " LIMIT 1").bind(label, owner, slug, nameForLookup(label, slug)).first();
}

function bindSite(db: Database, label: string, slug: string, owner: string) {
  // A matching import is grandfathered. New bindings are checked inside the
  // write batch, so an intervening claim cannot invalidate an earlier read.
  return db.prepare(`INSERT INTO sites(label,owner,slug)
    SELECT CASE WHEN EXISTS (SELECT 1 FROM sites WHERE label=?1 AND owner=?2 AND slug=?3)
      OR (?5 AND NOT EXISTS (${conflictingSite})) THEN ?1 END, ?2, ?3 WHERE 1
    ON CONFLICT(label) DO NOTHING`).bind(label, owner, slug, nameForLookup(label, slug),
    Number(validSlug(slug) && matchesLabel(label, slug, owner)));
}

export const filesFor = (db: Database, label: string, owner: string) =>
  db.prepare(`SELECT path,sha256,size FROM files WHERE label=?1 AND EXISTS
    (SELECT 1 FROM sites WHERE label=?1 AND owner=?2 AND disabled_at IS NULL) ORDER BY path`).bind(label, owner);

export function pageState(db: Database, label: string, path: string, notFound: string) {
  return db.prepare(`SELECT s.label,s.owner,s.slug,s.revision,s.disabled_at,s.reason,
    f.path,f.sha256,f.size,f.token FROM sites s
    LEFT JOIN files f ON f.label=s.label AND f.path=COALESCE(
      (SELECT path FROM files WHERE label=?1 AND path=?2),
      (SELECT path FROM files WHERE label=?1 AND path=?3)
    ) WHERE s.label=?1`).bind(label, path, notFound).first<Site & {
      path: string | null; sha256: string | null; token: string | null; size: number | null;
    }>();
}

export async function admit(db: Database, label: string, slug: string, changes: Change[], proof: Proof,
  earlySlot?: EarlySlot): Promise<Job> {
  // Internal metadata identifies a lost reply and keys the private document cache.
  const items = changes.map(item => ({ ...item, token: randomHex(16), asset: !isHtml(item.path) }));
  const owner = proof.event.agent_id;
  const token = randomHex(16);
  const admission = db.prepare(`INSERT INTO admission
      SELECT ?1,?2,?3,EXISTS(SELECT 1 FROM sites WHERE label=?1 AND owner=?2 AND slug=?3)
        OR (?5 AND NOT EXISTS (${conflictingSite})),?6,?7,?8,
        json_group_array(json_object('token',i.value->>'token','previous',f.token,'path',i.value->>'path','sha256',i.value->>'sha256',
          'size',i.value->>'size','conditional',json_type(i.value,'$.expect') IS NOT NULL,
          'expected',i.value->>'expect','slot',i.value->>'sha256' IS NOT NULL AND f.path IS NULL,
          'listed',i.value->>'sha256' IS NOT NULL OR f.path IS NOT NULL,
          'delta',(i.value->>'size')-coalesce(f.size,0),
          'bytes',max(0,(i.value->>'size')-coalesce(f.size,0)))),
          max(f.path IS NOT NULL AND i.value->>'asset')
      FROM json_each(?9) i LEFT JOIN files f ON f.label=?1 AND f.path=i.value->>'path'`)
      .bind(label, owner, slug, nameForLookup(label, slug), Number(validSlug(slug) && matchesLabel(label, slug, owner)),
        proof.nonce, proof.event.created_at, token, JSON.stringify(items));
  const job = db.prepare("SELECT day,expires,items FROM jobs WHERE owner=? AND token=?").bind(owner, token);
  const cooldown = earlySlot === "cover" ? "early_cover_until" : "early_icon_until";
  const statements = earlySlot ? [
    db.prepare(`INSERT INTO attempts(day,owner,count,${cooldown}) VALUES (unixepoch()/86400,?,0,unixepoch()+?)
      ON CONFLICT(day,owner) DO UPDATE SET ${cooldown}=excluded.${cooldown}`).bind(owner, HOUR),
    admission,
    // Charge the cooldown row and this budget update against the publishing cap.
    db.prepare(`UPDATE daily SET writes=CASE WHEN writes+2>? THEN ? ELSE writes+2 END WHERE day=unixepoch()/86400`)
      .bind(publishingWrites, dailyWrites + 1),
    job,
  ] : [admission, job];
  const result = await write(db, statements).catch(async error => {
    if (!earlySlot) throw error;
    const message = String(error);
    if (message.includes(`early_${earlySlot}_disabled`)) fail(403, "not_eligible", eligibilityDetail);
    if (message.includes(`early_${earlySlot}_rate_limited`)) {
      const row = await db.prepare(`SELECT max(${cooldown})-unixepoch() AS wait FROM attempts
        WHERE owner=? AND day BETWEEN unixepoch()/86400-1 AND unixepoch()/86400`).bind(owner).first<{ wait: number | null }>();
      const wait = Math.max(1, row?.wait ?? HOUR);
      fail(429, "rate_limited", `A named key can make 1 early ${earlySlot} write per hour. Retry in ${wait} seconds.`, retryHeaders(wait));
    }
    throw error;
  });
  const saved = result.at(-1)!.results[0] as { day: number; expires: number; items: string };
  return { label, owner, token, items: JSON.parse(saved.items), day: saved.day, expires: saved.expires };
}

export function begin(db: Database, label: string, slug: string, path: string, proof: Proof, put: boolean) {
  return admit(db, label, slug, [{ path, sha256: put ? proof.sha256 : null, size: proof.size, expect: proof.expect }], proof);
}

export const needsPurge = (item: JobItem) => item.previous && !isHtml(item.path);

export async function finish(db: Database, job: Job, applied: JobItem[] | boolean) {
  const changes = typeof applied === "boolean" ? (applied ? job.items : []) : applied;
  const paths = changes.map(item => item.path);
  const retired = changes.filter(needsPurge).map(item => item.path);
  const match = "FROM completion WHERE day=?1 AND owner=?2 AND token=?3";
  const enabled = "EXISTS (SELECT 1 FROM sites WHERE sites.label=completion.label AND disabled_at IS NULL)";
  // Jobs admitted before a takedown still release their reservations.
  const result = await write(db, [
    db.prepare(`SELECT ${enabled} AS enabled ${match}`).bind(job.day, job.owner, job.token),
    db.prepare(`INSERT INTO completion SELECT day,owner,token,label,items,
      CASE WHEN ${enabled} THEN ?4 ELSE '[]' END,CASE WHEN ${enabled} THEN ?5 ELSE '[]' END ${match}`)
      .bind(job.day, job.owner, job.token, JSON.stringify(paths), JSON.stringify(retired)),
  ]);
  return result[0].results[0] as { enabled: number } | undefined;
}

export async function acknowledgePurge(db: Database, job: Job) {
  const params = [job.day, job.owner, "$." + job.token] as const;
  const match = "day=?1 AND owner=?2 AND json_extract(active,?3||'.cache')=1";
  await write(db, [
    db.prepare(`INSERT INTO daily(day,writes,puts) SELECT unixepoch()/86400,2,0 FROM attempts
      WHERE ${match} AND day<>unixepoch()/86400
      ON CONFLICT(day) DO UPDATE SET writes=writes+excluded.writes`).bind(...params),
    db.prepare(`UPDATE attempts SET active=json_remove(active,?3) WHERE ${match}`).bind(...params),
  ]);
}

export async function moderate(db: Database, label: string, slug: string, owner: string, proof: Proof, reason: string) {
  const now = clock();
  const result = await write(db, [
    db.prepare(`INSERT INTO daily(day,writes,puts) SELECT unixepoch()/86400,
      4+5*(NOT EXISTS(SELECT 1 FROM sites WHERE label=?)),0 WHERE 1
      ON CONFLICT(day) DO UPDATE SET writes=writes+excluded.writes`).bind(label),
    nonce(db, proof, now),
    bindSite(db, label, slug, owner),
    db.prepare(`UPDATE sites SET disabled_at=?2,reason=?3,moderator=?4,purge=?2
      WHERE label=?1 AND disabled_at IS NULL RETURNING label`).bind(label, now, reason, proof.event.agent_id),
  ]);
  return result[3].results.length !== 0;
}
