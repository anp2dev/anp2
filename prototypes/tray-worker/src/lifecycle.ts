import { budgetFailure, chargeD1, chargeR2 } from "./budgets.js";
import { DAY, d1CleanupRowsPerDay, HOUR, limits } from "./config.js";
import { nonceStatement } from "./crypto.js";
import type { SignedEvent } from "./crypto.js";
import { fail, HttpError } from "./http.js";
import type { Database, Env, Statement } from "./platform.js";
import { chunkKey } from "./store.js";
import type { FileRow, Tray, WriteReservation } from "./store.js";

export const pickupBand = (count: number) => count === 0 ? "0" : count < 5 ? "1-4" : "5+";
const increment = `UPDATE files SET pickups=pickups+1,
  state=CASE WHEN pickups+1>=max_pickups THEN 'picked_up' ELSE state END,
  terminal=CASE WHEN pickups+1>=max_pickups THEN ?4 ELSE terminal END,
  cleanup_next=CASE WHEN pickups+1>=max_pickups THEN expiry ELSE cleanup_next END
  WHERE tray=?1 AND idx=?2 AND EXISTS (SELECT 1 FROM pickups WHERE id=?3)`;

export function actionResult(db: Database, id: string) {
  return db.prepare("SELECT proof_id FROM action_results WHERE id=?").bind(id).first<{ proof_id: string }>();
}

async function applyAction(db: Database, event: SignedEvent, nonce: string, now: number,
  statements: Statement[], result = db.prepare("INSERT INTO action_results VALUES (?,?,?)").bind(event.id, now, event.id),
  charge = chargeD1(db, "admission", 45, now)) {
  try {
    return await db.batch([nonceStatement(db, event, nonce), ...statements, result,
      charge]);
  } catch (error) {
    if (!(error instanceof Error) || !error.message.includes("UNIQUE constraint failed: auth_nonces.agent, auth_nonces.nonce"))
      throw error;
    if (await actionResult(db, event.id)) return null;
    fail(409, "authorization_replayed", "This authorization was already used. Sign a fresh event with a new nonce.");
  }
}

export async function receipt(db: Database, file: FileRow, event: SignedEvent, nonce: string, now: number) {
  // The signed proof is retained privately, including receipts sent inline.
  // An already counted key can retry even after its receipt closed the file.
  const results = await applyAction(db, event, nonce, now, [
    db.prepare(`INSERT OR IGNORE INTO pickups (id,tray,file_idx,subject,agent,at,proof)
      SELECT ?1,?2,?3,?4,?4,?5,?6 WHERE
        EXISTS (SELECT 1 FROM files WHERE tray=?2 AND idx=?3 AND state='available' AND expiry>?5)
        AND NOT EXISTS (SELECT 1 FROM declines WHERE tray=?2 AND agent=?4)
        AND EXISTS (SELECT 1 FROM members WHERE tray=?2 AND agent=?4)
        AND EXISTS (SELECT 1 FROM downloaded WHERE tray=?2 AND file_idx=?3 AND agent=?4)`)
      .bind(event.id, file.tray, file.idx, event.agent_id, now, JSON.stringify(event)),
    // This statement immediately follows the insert. Checking the proof ID
    // alone would increment on replay.
    db.prepare(increment + " AND changes()=1").bind(file.tray, file.idx, event.id, now),
  ], db.prepare(`INSERT INTO action_results SELECT ?1,?2,id FROM pickups
    WHERE tray=?3 AND file_idx=?4 AND agent=?5`).bind(event.id, now, file.tray, file.idx, event.agent_id));
  const stored = await actionResult(db, event.id);
  if (!stored) fail(409, "receipt_unavailable", "The receipt has no matching download. Fetch the file with the recipient key and verify its root before sending a receipt.");
  return { event_id: stored.proof_id, duplicate: !results?.[1].meta.changes };
}

export async function decline(db: Database, tray: Tray, event: SignedEvent, nonce: string, now: number) {
  const id = tray.id;
  const agent = event.agent_id;
  const result = await applyAction(db, event, nonce, now, [
    db.prepare(`INSERT OR IGNORE INTO declines SELECT ?1,?2,?3,?4,?5 WHERE
      EXISTS (SELECT 1 FROM trays WHERE id=?1 AND closed IS NULL)
      AND EXISTS (SELECT 1 FROM files WHERE tray=?1 AND terminal IS NULL AND expiry>?4)
      AND EXISTS (SELECT 1 FROM members WHERE tray=?1 AND agent=?2)
      AND NOT EXISTS (SELECT 1 FROM download_sessions WHERE tray=?1 AND agent=?2 AND deadline>?4)
      AND NOT EXISTS (SELECT 1 FROM opened WHERE tray=?1 AND agent=?2)
      AND NOT EXISTS (SELECT 1 FROM pickups WHERE tray=?1 AND agent=?2)`)
      .bind(id, agent, event.id, now, JSON.stringify(event)),
    db.prepare(`UPDATE files SET state=CASE WHEN expiry<=?2 THEN 'expired' ELSE 'removed' END, terminal=?2
      WHERE tray=?1 AND terminal IS NULL AND changes()=1
        AND NOT EXISTS (SELECT 1 FROM members m WHERE m.tray=?1 AND NOT EXISTS
          (SELECT 1 FROM declines d WHERE d.tray=m.tray AND d.agent=m.agent))`).bind(id, now),
  ], db.prepare(`INSERT INTO action_results SELECT ?1,?2,id FROM declines WHERE tray=?3 AND agent=?4`)
    .bind(event.id, now, id, agent), chargeD1(db, "admission", 160, now));
  const stored = await actionResult(db, event.id);
  if (!stored) fail(409, "decline_unavailable", "This tray was already opened or has closed. Decline only an open tray you have not opened.");
  return { event_id: stored.proof_id, duplicate: !result?.[1].meta.changes };
}

// A terminal transition only moves to a higher-ranked outcome. Expiry also
// invalidates sessions of picked-up files without changing their signed outcome.
const predecessors = {
  expired: "'uploading','available'",
  revoked: "'uploading','available','picked_up','expired'",
  quarantined: "'uploading','available','picked_up','expired','revoked'",
  removed: "'uploading','available','picked_up','expired','revoked','quarantined'",
};

function terminalCharge(db: Database, tray: string, index: number | null, now: number) {
  return db.prepare(`INSERT INTO reserved_d1(day,lane,writes)
    VALUES (?3,'terminal',16+10*(SELECT count(*) FROM files WHERE
      (tray=?1 AND (?2 IS NULL OR idx=?2) OR request_id=?1 AND (?2 IS NULL OR request_index=?2))))
    ON CONFLICT(day,lane) DO UPDATE SET writes=writes+excluded.writes`)
    .bind(tray, index, Math.floor(now / DAY));
}

export async function revoke(db: Database, tray: Tray, event: SignedEvent, nonce: string, now: number) {
  const applied = await applyAction(db, event, nonce, now, [
    db.prepare(`UPDATE trays SET closed=COALESCE(closed,?2),outcome='revoked',revoke_event=?3
      WHERE id=?1 AND outcome IS NOT 'quarantined' AND outcome IS NOT 'removed' AND revoke_event IS NULL
        AND (mode='request' OR EXISTS (SELECT 1 FROM files WHERE tray=?1 AND state IN (${predecessors.revoked})))`)
      .bind(tray.id, now, event.id),
    db.prepare(`UPDATE files SET state='revoked',terminal=COALESCE(terminal,?2),cleanup_next=0
      WHERE (tray=?1 OR request_id=?1) AND state IN (${predecessors.revoked})`).bind(tray.id, now),
  ], undefined, terminalCharge(db, tray.id, null, now));
  return { event_id: event.id, duplicate: !applied?.[1].meta.changes && !applied?.[2].meta.changes };
}

const scope = "(f.tray=?1 AND (?2 IS NULL OR f.idx=?2) OR f.request_id=?1 AND (?2 IS NULL OR f.request_index=?2))";
const unavailable = `SELECT 1 FROM files f WHERE ${scope} AND (f.state='removed' OR f.released=1 OR f.expiry<=?3 OR
  EXISTS (SELECT 1 FROM deletion_claims d WHERE d.tray=f.tray AND d.idx=f.idx))
  UNION ALL SELECT 1 FROM trays WHERE id=?1 AND ?2 IS NULL AND outcome='removed' LIMIT 1`;

function retentionConflict(): never {
  fail(409, "retention_unavailable", "Quarantine retention is unavailable after removal, a deletion claim, or file expiry.");
}

export async function requireRetention(db: Database, tray: Tray, index: number | null, now: number) {
  if (await db.prepare(unavailable).bind(tray.id, index, now).first()) retentionConflict();
}

export async function moderate(db: Database, tray: Tray, event: SignedEvent, nonce: string, index: number | null,
  state: "quarantined" | "removed", reason: string, now: number) {
  const applied = await applyAction(db, event, nonce, now, [
    db.prepare(unavailable).bind(tray.id, index, now),
    db.prepare(`INSERT OR IGNORE INTO moderation SELECT ?4,?1,?5,?3
      WHERE ?6<>'quarantined' OR NOT EXISTS (${unavailable})`)
      .bind(tray.id, index, now, event.id, JSON.stringify(event), state),
    db.prepare(`UPDATE files AS f SET state=?3,reason=?4,terminal=COALESCE(terminal,?5),
      cleanup_next=CASE WHEN ?3='quarantined' THEN expiry ELSE 0 END
      WHERE ${scope} AND state IN (${predecessors[state]}) AND changes()=1`).bind(tray.id, index, state, reason, now),
    db.prepare(`UPDATE trays SET outcome=?2,reason=?3,closed=COALESCE(closed,?4)
      WHERE id=?1 AND outcome IS NOT 'removed' AND (outcome IS NOT ?2 OR reason IS NOT ?3)
        AND ?5 IS NULL AND EXISTS (SELECT 1 FROM moderation WHERE id=?6)`)
      .bind(tray.id, state, reason, now, index, event.id),
  ], db.prepare(`INSERT INTO action_results SELECT ?,?,id FROM moderation WHERE id=?`).bind(event.id, now, event.id),
  terminalCharge(db, tray.id, index, now)).catch(async error => {
    if (state === "quarantined" && error instanceof HttpError && error.code === "authorization_replayed")
      await requireRetention(db, tray, index, now);
    throw error;
  });
  if (state === "quarantined") {
    if (applied?.[1].results.length) retentionConflict();
    if (!applied) await requireRetention(db, tray, index, now);
  }
  return { event_id: event.id, duplicate: !applied?.[3].meta.changes && !applied?.[4].meta.changes };
}

export const backoff = (attempts: number) => Math.min(6 * HOUR, 300 * 2 ** Math.min(attempts, 7));

const writeDue = "state='garbage' AND next_attempt<=?1";

export async function sweepWrites(env: Env, now: number) {
  const db = env.DB;
  const due = await db.prepare(`SELECT * FROM write_reservations WHERE ${writeDue}
    ORDER BY next_attempt LIMIT 6`).bind(now).all<WriteReservation>();
  const uncertain = due.results.filter(write => write.started && !write.settled);
  if (due.results.length) await db.batch([
    chargeD1(db, "cleanup", 8 * due.results.length, now),
    ...(uncertain.length ? [chargeR2(db, "cleanup", uncertain.length, now)] : []),
  ]);
  for (const write of due.results) {
    const key = chunkKey(write.tray, write.file_idx, write.idx, write.legacy ? null : write.token);
    try {
      // A one-shot PUT has at most the write lease plus two days to settle.
      // Earlier checks of an absent key cannot fence an outstanding writer.
      if (write.started && !write.settled && now < write.deadline + 2 * DAY) {
        await db.prepare("UPDATE write_reservations SET next_attempt=? WHERE token=? AND settled=0")
          .bind(write.deadline + 2 * DAY, write.token).run();
        continue;
      }
      if (write.started && (write.settled || await env.TRAY.head(key))) await env.TRAY.delete([key]);
      await db.prepare("DELETE FROM write_reservations WHERE token=? AND state='garbage'").bind(write.token).run();
    } catch (error) {
      console.error("tray write cleanup failed", error instanceof Error ? error.name : "");
      await db.prepare(`UPDATE write_reservations SET attempts=attempts+1,next_attempt=? WHERE token=?
        AND attempts=?`).bind(now + backoff(write.attempts), write.token, write.attempts).run();
    }
  }
}

const deletable = `f.released=0 AND f.terminal IS NOT NULL AND f.cleanup_next<=?1
  AND (f.state NOT IN ('quarantined','picked_up') OR f.expiry<=?1)
  AND NOT EXISTS (SELECT 1 FROM write_reservations w WHERE w.tray=f.tray AND w.file_idx=f.idx)`;

const deleteFileLimit = 40;
const deleteKeyLimit = 1000;
// A request-linked file can cost 9 rows, 2 per chunk and 2 for owner release.
const maxDeletionFileCost = 11 + 2 * limits.max_chunks_per_file;
type DeletionFile = { tray: string; idx: number; keys: string; cleanup_attempts: number };

export async function deleteBytes(env: Env, now: number) {
  const db = env.DB;
  const day = Math.floor(now / DAY);
  const daily = await db.prepare("SELECT writes FROM reserved_d1 WHERE day=? AND lane='cleanup'")
    .bind(day).first<{ writes: number }>();
  // Size the batch using the allowance left after other cleanup. The SQL
  // charge still enforces the cap if another invocation spends it first.
  const remaining = d1CleanupRowsPerDay - (daily?.writes ?? 0);
  const limit = Math.min(deleteFileLimit, Math.floor((remaining - 1) / maxDeletionFileCost));
  if (limit < 1) return;
  const candidates = `SELECT f.tray,f.idx,f.owner,f.request_id FROM files f WHERE ${deletable}
    ORDER BY f.cleanup_next,f.terminal,f.rowid LIMIT ${limit}`;
  // Account for the claim, allocation updates, partial file indexes, and
  // chunk rows plus their index. Include the owner row deletion when due.
  const batch = await db.batch([
    db.prepare(`INSERT INTO reserved_d1(day,lane,writes)
      SELECT ?2,'cleanup',1+SUM(cost) FROM (
        SELECT SUM(7+2*(c.request_id IS NOT NULL)+2*(SELECT count(*) FROM chunks WHERE tray=c.tray AND file_idx=c.idx))
          +CASE WHEN count(*)>=(SELECT files FROM live_allocations WHERE subject=c.owner) THEN 2 ELSE 0 END AS cost
        FROM (${candidates}) c GROUP BY c.owner
      ) HAVING count(*)>0
      ON CONFLICT(day,lane) DO UPDATE SET writes=writes+excluded.writes`).bind(now, day),
    db.prepare(`INSERT OR IGNORE INTO deletion_claims(tray,idx,claimed_at)
      SELECT c.tray,c.idx,?1 FROM (${candidates}) c`).bind(now),
    db.prepare(`SELECT f.tray,f.idx,f.cleanup_attempts,
      (SELECT json_group_array(json_array(idx,generation)) FROM chunks WHERE tray=f.tray AND file_idx=f.idx) AS keys
      FROM (${candidates}) c JOIN files f ON f.tray=c.tray AND f.idx=c.idx
      JOIN deletion_claims d ON d.tray=f.tray AND d.idx=f.idx`).bind(now),
  ]);

  const deleted: [string, number][] = [];
  const retry: [string, number, number, number][] = [];
  const groups: { keys: string[]; files: DeletionFile[] }[] = [];
  let group = { keys: [] as string[], files: [] as DeletionFile[] };
  for (const file of batch[2].results as DeletionFile[]) {
    const chunks = JSON.parse(file.keys) as [number, string | null][];
    if (!chunks.length) {
      deleted.push([file.tray, file.idx]);
      continue;
    }
    // Keep each file in one R2 request so its allocation can be released
    // as soon as that request succeeds, even if another group fails.
    if (group.keys.length + chunks.length > deleteKeyLimit) {
      groups.push(group);
      group = { keys: [], files: [] };
    }
    group.files.push(file);
    for (const [idx, generation] of chunks) group.keys.push(chunkKey(file.tray, file.idx, idx, generation));
  }
  if (group.keys.length) groups.push(group);

  for (const { keys, files } of groups) {
    try {
      await env.TRAY.delete(keys);
      for (const file of files) deleted.push([file.tray, file.idx]);
    } catch (error) {
      console.error("tray file cleanup failed", error instanceof Error ? error.name : "");
      for (const file of files) retry.push([file.tray, file.idx, file.cleanup_attempts, now + backoff(file.cleanup_attempts)]);
    }
  }

  const finish: Statement[] = [];
  if (deleted.length) {
    const ids = JSON.stringify(deleted);
    finish.push(
      db.prepare(`DELETE FROM chunks WHERE rowid IN (SELECT c.rowid FROM json_each(?) j
        JOIN chunks c ON c.tray=j.value->>0 AND c.file_idx=j.value->>1)`).bind(ids),
      db.prepare(`UPDATE files SET released=1 WHERE released=0 AND rowid IN (SELECT f.rowid FROM json_each(?) j
        JOIN files f ON f.tray=j.value->>0 AND f.idx=j.value->>1)`).bind(ids),
    );
  }
  if (retry.length) finish.push(db.prepare(`UPDATE files AS f SET cleanup_attempts=cleanup_attempts+1,cleanup_next=j.value->>3
    FROM json_each(?) j WHERE f.tray=j.value->>0 AND f.idx=j.value->>1
      AND f.released=0 AND f.cleanup_attempts=j.value->>2`).bind(JSON.stringify(retry)));
  if (finish.length) {
    // A lost D1 result leaves either a completed release or a durable claim
    // whose immutable keys can be deleted again on the next pass.
    await db.batch(finish).catch(error => console.error("tray file cleanup commit failed", error instanceof Error ? error.name : ""));
  }
}

const retainable = `t.closed<=?2 AND t.pruned=0
  AND NOT EXISTS (SELECT 1 FROM files WHERE tray=t.id AND released=0)
  AND NOT EXISTS (SELECT 1 FROM files WHERE request_id=t.id AND released=0)`;
const scrubFile = `UPDATE files SET hashes=NULL,alt=NULL,licence=NULL,request_id=NULL,request_index=NULL,
  pickup_band=COALESCE(pickup_band,CASE WHEN pickups=0 THEN '0' WHEN pickups<5 THEN '1-4' ELSE '5+' END),pickups=0`;
const privateFile = `(hashes IS NOT NULL OR alt IS NOT NULL OR licence IS NOT NULL OR request_id IS NOT NULL
  OR request_index IS NOT NULL OR pickup_band IS NULL OR pickups<>0)`;
const pruneSlices = [
  ...["members", "opened", "downloaded", "pickups", "declines", "attempts", "reports", "moderation"].map(table => ({
    table, column: "tray", edit: `DELETE FROM ${table}`, filter: "1", limit: 32,
  })),
  { table: "files", column: "tray", edit: scrubFile, filter: privateFile, limit: 32 },
  { table: "files", column: "request_id", edit: scrubFile, filter: "1", limit: 32 },
  { table: "trays", column: "parent", edit: "UPDATE trays SET parent=NULL", filter: "1", limit: 32 },
];
const prunePages = pruneSlices.map(({ table, column, filter, limit }) =>
  `SELECT rowid FROM ${table} WHERE ${column} IN (SELECT tray FROM prune_cursor) AND ${filter} LIMIT ${limit}`);
const finishedPruning = pruneSlices.map(({ table, column, filter }) =>
  `NOT EXISTS (SELECT 1 FROM ${table} WHERE ${column}=t.id AND ${filter})`).join(" AND ");
const pruneCost = prunePages.map(page => `6*(SELECT count(*) FROM (${page}))`).join("+");

// Keep up to eight trays on the durable cursor. Each indexed slice spans
// the work set and advances by deleting or scrubbing at most 32 rows.
async function prune(db: Database, now: number) {
  await db.batch([
    db.prepare(`INSERT INTO prune_cursor SELECT t.id FROM trays t WHERE ${retainable}
      AND t.id NOT IN (SELECT tray FROM prune_cursor) ORDER BY t.closed
      LIMIT (8-(SELECT count(*) FROM prune_cursor))`).bind(now, now - limits.private_retention_seconds),
    db.prepare(`INSERT INTO reserved_d1(day,lane,writes)
      SELECT ?,'cleanup',1+8*count(*)+${pruneCost} FROM prune_cursor HAVING count(*)>0
      ON CONFLICT(day,lane) DO UPDATE SET writes=writes+excluded.writes`).bind(Math.floor(now / DAY)),
    ...pruneSlices.map(({ edit }, index) => db.prepare(`${edit} WHERE rowid IN (${prunePages[index]})`)),
    db.prepare(`UPDATE trays AS t SET salt=NULL,pass_hash=NULL,pass_iterations=NULL,upload_hash=NULL,parent=NULL,pruned=1
      WHERE t.id IN (SELECT tray FROM prune_cursor) AND ${finishedPruning}`),
    db.prepare("DELETE FROM prune_cursor WHERE tray IN (SELECT t.id FROM trays t JOIN prune_cursor c ON t.id=c.tray WHERE t.pruned=1)"),
  ]);
}

const queue = [
  ["files", "expiry<=?1 AND state IN ('uploading','available')", "expiry", deleteFileLimit,
    "UPDATE files SET state='expired',terminal=expiry", 4],
  ["trays", "mode='request' AND expires<=?1 AND closed IS NULL", "expires", 16,
    "UPDATE trays SET closed=expires,outcome='expired'", 10],
  ["download_sessions", "deadline<=?1", "deadline", 32, "DELETE FROM download_sessions", 4],
  ["read_leases", "deadline<=?1", "deadline", 16, "DELETE FROM read_leases", 4],
  ["auth_nonces", "expires<?1", "expires", 64, "DELETE FROM auth_nonces", 3],
  ["action_results", "at<=?2", "at", 16, "DELETE FROM action_results", 3],
  ["write_reservations", "state='pending' AND deadline<=?1", "deadline", 16,
    `UPDATE write_reservations SET state='garbage',next_attempt=CASE WHEN started=1 AND settled=0 THEN deadline+${2*DAY} ELSE ?1 END`, 7],
  ["d1_budget", "day<?3", "day", 4, "DELETE FROM d1_budget", 2],
  ["reserved_d1", "day<?3", "day", 4, "DELETE FROM reserved_d1", 2],
  ["r2_budget", "day<?3", "day", 4, "DELETE FROM r2_budget", 2],
  ["daily_upload", `day<?3 AND NOT EXISTS (SELECT 1 FROM write_reservations w WHERE w.reserved_day=daily_upload.day
    AND (w.state='pending' OR (w.started=1 AND w.settled=0)))`,
    "day", 4, "DELETE FROM daily_upload", 2],
  ["rate", "hour<?4", "hour", 16, "DELETE FROM rate", 3],
  ["reports", "at<=?2", "at", 16, "DELETE FROM reports", 4],
  ["moderation", "at<=?2", "at", 16, "DELETE FROM moderation", 4],
  ["eligibility", "fresh_until<=?1", "fresh_until", 16, "DELETE FROM eligibility", 3],
] as const;

const queueSelect = queue.map(([table, where, order, limit]) =>
  `SELECT rowid FROM ${table} WHERE ${where} ORDER BY ${order} LIMIT ${limit}`);

export const tombstoneReady = `(j.envelope IS NOT NULL OR (
  NOT EXISTS (SELECT 1 FROM files WHERE tray=j.tray AND released=0)
  AND NOT EXISTS (SELECT 1 FROM files WHERE request_id=j.tray AND released=0)))`;

export async function cron(env: Env, now: number) {
  const db = env.DB;
  const stamp = [now, now - limits.private_retention_seconds, Math.floor(now / DAY) - 1, Math.floor(now / HOUR) - 1];
  const due = await db.prepare(`SELECT
    ${queueSelect.map((query, index) => `(SELECT json_group_array(rowid) FROM (${query})) AS q${index}`).join(",")},
    EXISTS(SELECT 1 FROM write_reservations WHERE ${writeDue}) AS writes,
    EXISTS(SELECT 1 FROM files f WHERE ${deletable}) AS files,
    (EXISTS(SELECT 1 FROM prune_cursor) OR EXISTS(SELECT 1 FROM trays t WHERE ${retainable})) AS prune,
    EXISTS(SELECT 1 FROM tombstone_jobs j WHERE next_attempt<=?1 AND ${tombstoneReady}) AS tombstones`).bind(...stamp)
    .first<Record<string, number | string>>();
  if (!due) return false;
  const statements: Statement[] = [];
  let cost = 0;
  queue.forEach(([, , , , edit, estimate], index) => {
    const ids = due["q" + index] as string;
    if (ids === "[]") return;
    cost += estimate * (JSON.parse(ids) as number[]).length + 1;
    // Due sets are immutable or monotonic except pending generations, which
    // can disappear on finalize. Recheck the predicate at mutation time.
    const condition = queue[index][1];
    statements.push(db.prepare(`${edit} WHERE rowid IN (SELECT value FROM json_each(?5)) AND (${condition})`)
      .bind(...stamp, ids));
  });
  try {
    if (statements.length) {
      // Expiry edits the file and three indexes. Reserve tray, index and
      // tombstone-job writes once for each tray this slice can close.
      const expiryCharge = due.q0 === "[]" ? [] : [db.prepare(`INSERT INTO reserved_d1(day,lane,writes)
        SELECT ?2,'cleanup',12*count(DISTINCT f.tray)+1 FROM json_each(?1) q JOIN files f ON f.rowid=q.value
        JOIN trays t ON t.id=f.tray WHERE t.closed IS NULL AND NOT EXISTS (
          SELECT 1 FROM files pending WHERE pending.tray=t.id AND pending.terminal IS NULL
          AND pending.rowid NOT IN (SELECT value FROM json_each(?1))
        ) HAVING count(*)>0
        ON CONFLICT(day,lane) DO UPDATE SET writes=writes+excluded.writes`).bind(due.q0, Math.floor(now / DAY))];
      await db.batch([chargeD1(db, "cleanup", cost, now), ...expiryCharge, ...statements]);
    }
    if (due.writes || due.q6 !== "[]") await sweepWrites(env, now);
    if (due.files || due.q0 !== "[]" || due.writes) await deleteBytes(env, now);
    if (due.prune) await prune(db, now);
    return Boolean(env.TOMBSTONE_PRIVATE_JWK && (due.tombstones || due.files || due.writes || due.q0 !== "[]" || due.q1 !== "[]"));
  } catch (error) {
    if (!budgetFailure(error)) throw error;
    console.warn("tray cleanup daily reserve exhausted");
    return Boolean(env.TOMBSTONE_PRIVATE_JWK && due.tombstones);
  }
}
