import { budgetFailure, chargeD1 } from "./budgets.js";
import { DAY, relayBase } from "./config.js";
import { hex, sha256, unhex, utf8 } from "./crypto.js";
import type { SignedEvent } from "./crypto.js";
import { HttpError, parse, smallText } from "./http.js";
import { backoff, pickupBand, tombstoneReady } from "./lifecycle.js";
import type { Env } from "./platform.js";
import { relayEvent } from "./relay.js";
import { fileState } from "./store.js";
import type { FileRow, Tray } from "./store.js";

async function publish(event: SignedEvent, now: number, base = relayBase) {
  // A lost response can leave a signed event already on the relay. Its
  // deterministic ID makes a retry safe and supplies evidence of acceptance.
  try {
    const response = await fetch(base + "/events", {
      method: "POST", redirect: "manual", signal: AbortSignal.timeout(4000),
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(event),
    });
    if (response.ok) {
      const result = parse(await smallText(response.body, 8192)) as { id?: string; accepted?: boolean };
      if (result.accepted && result.id === event.id) return "confirmed";
    } else {
      void response.body?.cancel().catch(() => {});
    }
  } catch {
    // The next lookup checks whether the relay received the event.
  }
  try {
    await relayEvent(event.id, 5, base);
    return "confirmed";
  } catch (error) {
    if (now - event.created_at >= 6 * DAY && error instanceof HttpError && error.code === "event_not_found")
      return "refresh";
    return "retry";
  }
}

export async function publishTombstones(env: Env, now: number) {
  if (!env.TOMBSTONE_PRIVATE_JWK) return;
  try {
    const jwk = JSON.parse(env.TOMBSTONE_PRIVATE_JWK) as JsonWebKey;
    const pub = jwk.x;
    if (jwk.kty !== "OKP" || jwk.crv !== "Ed25519" || !jwk.d || !pub || !/^[A-Za-z0-9_-]{43}$/.test(pub))
      throw new Error("Invalid Ed25519 signing key");
    const agent = hex(Uint8Array.from(atob(pub.replace(/-/g, "+").replace(/_/g, "/")), c => c.charCodeAt(0)));
    const key = await crypto.subtle.importKey("jwk", jwk, "Ed25519", false, ["sign"]);
    const pending = await env.DB.prepare(`SELECT t.id,t.closed,t.mode,t.outcome,t.reason,t.revision,t.tombstone_id,
      j.attempts,j.envelope,j.revision AS queued_revision FROM tombstone_jobs j JOIN trays t ON t.id=j.tray
      WHERE j.next_attempt<=? AND ${tombstoneReady}
      ORDER BY j.next_attempt,j.tray LIMIT 3`).bind(now).all<Pick<Tray, "id" | "closed" | "mode" | "outcome" | "reason" |
        "revision" | "tombstone_id"> & { attempts: number; envelope: string | null; queued_revision: number | null }>();
    if (!pending.results.length) return;
    await chargeD1(env.DB, "tombstone", 25, now).run();
    for (const tray of pending.results) {
      try {
        let event: SignedEvent;
        let revision: number;
        if (tray.envelope && tray.queued_revision !== null) {
          event = JSON.parse(tray.envelope) as SignedEvent;
          revision = tray.queued_revision;
        } else {
          const files = tray.mode === "request" ? [] : (await env.DB.prepare(`
            SELECT idx,state,root,expiry,pickups,pickup_band,reason FROM files WHERE tray=? ORDER BY idx`)
            .bind(tray.id).all<FileRow>()).results;
          const content = JSON.stringify({
            manifest_id: tray.id, closed_at: tray.closed, outcome: tray.outcome,
            ...(tray.reason ? { reason: tray.reason } : {}),
            ...(tray.tombstone_id ? { supersedes: tray.tombstone_id } : {}),
            files: files.map(file => ({
              file_index: file.idx, state: fileState(file, now), root: file.root, expires_at: file.expiry,
              pickup_band: file.pickup_band ?? pickupBand(file.pickups),
              ...(file.reason ? { reason: file.reason } : {}),
            })),
          });
          const tags = [["s", "anp2.tray_tombstone.v0"], ["e", tray.id]];
          const id = await sha256(utf8(JSON.stringify([agent, now, 5, tags, content])));
          const sig = hex(new Uint8Array(await crypto.subtle.sign("Ed25519", key, unhex(id))));
          event = { id, sig, agent_id: agent, created_at: now, kind: 5, tags, content };
          revision = tray.revision;
          const saved = await env.DB.prepare(`UPDATE tombstone_jobs SET envelope=?2,revision=?3 WHERE tray=?1
            AND envelope IS NULL AND EXISTS (SELECT 1 FROM trays WHERE id=?1 AND revision=?3)`)
            .bind(tray.id, JSON.stringify(event), revision).run();
          if (!saved.meta.changes) continue;
        }
        const status = await publish(event, now, env.RELAY_BASE);
        if (status === "refresh") {
          await env.DB.prepare(`UPDATE tombstone_jobs SET envelope=NULL,revision=NULL,attempts=0,next_attempt=?3
            WHERE tray=?1 AND envelope->>'id'=?2`).bind(tray.id, event.id, now + 300).run();
          continue;
        }
        if (status === "retry") throw new Error("Relay did not confirm tombstone");
        await env.DB.batch([
          env.DB.prepare(`UPDATE trays SET tombstone_id=?2,tombstone_at=?3,tombstone_revision=?4 WHERE id=?1 AND EXISTS
            (SELECT 1 FROM tombstone_jobs WHERE tray=?1 AND envelope->>'id'=?2)`).bind(tray.id, event.id, event.created_at, revision),
          env.DB.prepare(`DELETE FROM tombstone_jobs WHERE tray=?1 AND envelope->>'id'=?2
            AND EXISTS (SELECT 1 FROM trays WHERE id=?1 AND revision=?3)`).bind(tray.id, event.id, revision),
          env.DB.prepare(`UPDATE tombstone_jobs SET envelope=NULL,revision=NULL,attempts=0,next_attempt=?3
            WHERE tray=?1 AND envelope->>'id'=?2`).bind(tray.id, event.id, now),
        ]);
      } catch (error) {
        console.error("tray tombstone retry scheduled", error instanceof Error ? error.name : "");
        await env.DB.prepare(`UPDATE tombstone_jobs SET attempts=attempts+1,next_attempt=?2 WHERE tray=?1 AND attempts=?3`)
          .bind(tray.id, now + backoff(tray.attempts), tray.attempts).run()
          .catch(() => console.error("tray could not defer tombstone publication"));
      }
    }
  } catch (error) {
    if (budgetFailure(error)) console.warn("tray tombstone daily reserve exhausted");
    else console.error("tray tombstone publication failed", error instanceof Error ? error.name : "");
  }
}
