import { DAY } from "./config.js";
import { HttpError, retryHeaders, utcResetIn } from "./http.js";
import type { Database } from "./platform.js";

type D1Lane = "admission" | "continuation" | "terminal" | "cleanup" | "tombstone";
type R2Lane = "put" | "download" | "continuation" | "cleanup";

// The migration enforces each lane's cap. A failed reservation rolls back
// the entire batch, including any nonce, session or allocation it protects.
export function chargeD1(db: Database, lane: D1Lane, cost: number, now: number, when = "1") {
  const day = Math.floor(now / DAY);
  return lane === "admission"
    ? db.prepare(`INSERT INTO d1_budget SELECT ?,? WHERE ${when}
        ON CONFLICT(day) DO UPDATE SET writes=writes+excluded.writes`).bind(day, cost)
    : db.prepare(`INSERT INTO reserved_d1 SELECT ?,?,? WHERE ${when}
        ON CONFLICT(day,lane) DO UPDATE SET writes=writes+excluded.writes`).bind(day, lane, cost);
}

export function chargeR2(db: Database, lane: R2Lane, cost: number, now: number, when = "1", ...guards: (string | number | null)[]) {
  return db.prepare(`INSERT INTO r2_budget SELECT ?1,?2,?3 WHERE ${when}
    ON CONFLICT(day,lane) DO UPDATE SET operations=operations+excluded.operations`)
    .bind(Math.floor(now / DAY), lane, cost, ...guards);
}

export function budgetFailure(error: unknown) {
  if (!(error instanceof Error)) return false;
  return /tray_d1_budget|d1_lane_budget|r2_lane_budget/.test(error.message);
}

export function budgetError(now: number) {
  const wait = utcResetIn(now);
  return new HttpError(503, "service_busy",
    `Tray capacity for this operation is temporarily unavailable. Retry at 00:00 UTC (${wait} seconds).`, retryHeaders(wait));
}
