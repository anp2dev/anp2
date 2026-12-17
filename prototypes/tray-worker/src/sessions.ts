import { chargeD1, chargeR2 } from "./budgets.js";
import { isId, nonceStatement, randomHex } from "./crypto.js";
import type { SignedEvent } from "./crypto.js";
import { fail } from "./http.js";
import type { Database } from "./platform.js";
import type { FileRow, Tray } from "./store.js";

export const sessionHeader = "X-Tray-Session";
export const sessionRequestHeader = "X-Tray-Session-Request";
const cookieName = "__Host-anp2-download";
const requestCookieName = "__Host-anp2-download-request";
const cookie = (request: Request, name: string) =>
  (request.headers.get("Cookie") ?? "").match(new RegExp(`(?:^|;\\s*)${name}=([0-9a-f]{64})(?:;|$)`))?.[1];

const fileScope = (request: Request) => {
  const match = /^\/t\/([0-9a-f]{64})\/(\d+)$/.exec(new URL(request.url).pathname);
  return match ? `${match[1]}-${Number(match[2])}` : undefined;
};
const hostCookie = (name: string, id: string, seconds: number) =>
  `${name}=${id}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=${Math.max(0, seconds)}`;

export const browserSessionRequest = (request: Request, tray: string) => cookie(request, `${requestCookieName}-${tray}`);
export const sessionRequestCookie = (tray: string, id: string, seconds: number) =>
  hostCookie(`${requestCookieName}-${tray}`, id, seconds);

export function sessionRequestId(request: Request, fields?: URLSearchParams) {
  const tray = fileScope(request)?.split("-", 1)[0];
  const value = request.headers.get(sessionRequestHeader) ?? fields?.get("session_request") ??
    (request.method === "GET" && tray ? browserSessionRequest(request, tray) : undefined);
  if (value !== undefined && !isId(value))
    fail(400, "invalid_session_request", "The session request ID is invalid. Send a random 32-byte value encoded as lowercase hex.");
  return value;
}

export function continuation(request: Request) {
  const scope = fileScope(request);
  const value = request.headers.get(sessionHeader) ?? (scope ? cookie(request, `${cookieName}-${scope}`) : undefined);
  if (value !== undefined && !/^[0-9a-f]{64}$/.test(value))
    fail(401, "invalid_session", "The download session is invalid. Resend the 64-character lowercase hex session from the download response.");
  return value;
}

export const sessionCookie = (request: Request, id: string, seconds: number) =>
  hostCookie(`${cookieName}-${fileScope(request)!}`, id, seconds);

export interface FetchProof { event: SignedEvent; nonce: string }

export async function authorizeDownload(db: Database, file: FileRow, access: Tray, proof: FetchProof | null,
  resume: string | undefined, requestId: string | undefined, now: number, first: number, last: number,
  passAttempt?: { id: string; upgrade: string | null }) {
  const id = resume ?? randomHex(32);
  const agent = proof?.event.agent_id ?? null;
  const counted = Number(access.mode === "public" || access.mode === "passphrase");
  const isResume = Number(resume !== undefined);
  const guards = [file.tray, file.idx, access.id, agent, now, id, counted, isResume, proof?.nonce ?? null, requestId ?? null];
  const decision = `SELECT CASE
    WHEN t.mode='keys' AND NOT EXISTS (SELECT 1 FROM members WHERE tray=t.id AND agent=?4) THEN 'denied'
    WHEN t.mode='request' AND t.owner IS NOT ?4 THEN 'denied'
    WHEN ?9 IS NOT NULL AND EXISTS (SELECT 1 FROM auth_nonces WHERE agent=?4 AND nonce=?9) THEN 'replay'
    WHEN f.expiry<=?5 OR (t.mode='request' AND (t.closed IS NOT NULL OR t.expires<=?5)) THEN 'closed'
    WHEN ?8=1 AND f.state IN ('available','picked_up') AND EXISTS (
      SELECT 1 FROM download_sessions WHERE id=?6 AND tray=f.tray AND file_idx=f.idx
        AND access_tray=t.id AND agent IS ?4 AND deadline>?5 AND committed=1) THEN 'ok'
    WHEN ?8=0 AND ?10 IS NOT NULL AND f.state IN ('available','picked_up') AND EXISTS (
      SELECT 1 FROM download_sessions WHERE access_tray=t.id AND request_id=?10 AND tray=f.tray AND file_idx=f.idx
        AND deadline>?5) THEN 'pending'
    WHEN ?8=0 AND f.state='available'
      AND NOT EXISTS (SELECT 1 FROM declines WHERE tray=f.tray AND agent=?4)
      AND (?7=0 OR f.max_pickups IS NULL OR f.pickups + (
        SELECT COUNT(*) FROM download_sessions WHERE tray=f.tray AND file_idx=f.idx
          AND committed=0 AND counted=1 AND deadline>?5) < f.max_pickups) THEN 'ok'
    ELSE 'closed' END AS outcome
    FROM files f JOIN trays t ON t.id=?3 WHERE f.tray=?1 AND f.idx=?2`;
  const block = last - first + 1;
  const sqlGuard = `(${decision.replace(/\?(\d+)/g, (_, n) => "?" + (Number(n) + 3))})='ok'`;
  const [checked, reserved, , ...results] = await db.batch([
    db.prepare(decision).bind(...guards),
    chargeR2(db, isResume ? "continuation" : "download", block, now, sqlGuard, ...guards),
    chargeD1(db, isResume ? "continuation" : "admission", isResume ? (proof ? 8 : 4) : 32, now, "changes()=1"),
    ...(proof ? [nonceStatement(db, proof.event, proof.nonce, false, "changes()=1")] : []),
    ...(!isResume ? [db.prepare(`INSERT INTO download_sessions(id,tray,file_idx,access_tray,agent,deadline,counted,request_id)
      SELECT ?,?,?,?,?,?,?,? WHERE changes()=1`).bind(id, file.tray, file.idx, access.id, agent, now + 120, counted,
        requestId ?? null)] : []),
    ...(passAttempt ? [db.prepare("UPDATE attempts SET success=1 WHERE id=?").bind(passAttempt.id),
      ...(passAttempt.upgrade ? [db.prepare("UPDATE trays SET pass_hash=?,peppered=1 WHERE id=? AND peppered=0")
        .bind(passAttempt.upgrade, access.id)] : [])] : []),
    db.prepare(`SELECT idx,generation FROM chunks WHERE tray=? AND file_idx=? AND idx BETWEEN ? AND ? AND ready=1
      ORDER BY idx`).bind(file.tray, file.idx, first, last),
  ]);
  const outcome = (checked.results[0] as { outcome: string } | undefined)?.outcome;
  if (outcome === "denied") fail(403, "fetch_denied", "This authorization cannot fetch the requested file. Check the tray and file index and sign a fresh fetch with an authorized key.");
  if (outcome === "replay") fail(409, "authorization_replayed", "This authorization was already used. Sign a fresh event with a new nonce.");
  if (outcome === "pending") fail(409, "session_request_pending", "The first download is still being prepared. Retry with the same session request ID.");
  if (!reserved.meta.changes) {
    const cap = !resume && counted && file.max_pickups !== null ? ` This file allows ${file.max_pickups} pickups.` : "";
    fail(410, "file_closed", `The file or download session is unavailable.${cap} Use your active session if you have one or ask the placer for a new link.`);
  }
  return { id, chunks: results.at(-1)!.results as { idx: number; generation: string | null }[] };
}

export async function commitSession(db: Database, id: string, file: FileRow, access: Tray, now: number) {
  const [updated] = await db.batch([
    db.prepare(`UPDATE download_sessions AS s SET committed=1,deadline=?3 WHERE s.id=?1 AND s.committed=0 AND s.deadline>?2
      AND EXISTS (SELECT 1 FROM files f JOIN trays t ON t.id=s.access_tray
        WHERE f.tray=s.tray AND f.idx=s.file_idx AND f.expiry>?2 AND f.state='available'
          AND (t.mode<>'request' OR (t.closed IS NULL AND t.expires>?2)))`).bind(id, now, file.expiry),
    db.prepare(`INSERT INTO pickups(id,tray,file_idx,subject,at)
      SELECT id,tray,file_idx,'session',?2 FROM download_sessions WHERE id=?1 AND counted=1 AND changes()=1`).bind(id, now),
    db.prepare(`UPDATE files SET pickups=pickups+1,
      state=CASE WHEN pickups+1>=max_pickups THEN 'picked_up' ELSE state END,
      terminal=CASE WHEN pickups+1>=max_pickups THEN ?4 ELSE terminal END,
      cleanup_next=CASE WHEN pickups+1>=max_pickups THEN expiry ELSE cleanup_next END
      WHERE tray=?1 AND idx=?2 AND changes()=1 AND EXISTS (SELECT 1 FROM pickups WHERE id=?3)`)
      .bind(file.tray, file.idx, id, now),
    db.prepare(`INSERT OR IGNORE INTO opened SELECT tray,agent FROM download_sessions WHERE id=?
      AND agent IS NOT NULL AND committed=1 AND ?='keys'`).bind(id, access.mode),
    db.prepare(`INSERT OR IGNORE INTO downloaded SELECT tray,file_idx,agent FROM download_sessions WHERE id=?
      AND agent IS NOT NULL AND committed=1 AND ?='keys'`).bind(id, access.mode),
  ]);
  return Boolean(updated.meta.changes);
}

export function rollbackSession(db: Database, id: string) {
  return db.prepare("DELETE FROM download_sessions WHERE id=? AND committed=0").bind(id).run();
}
