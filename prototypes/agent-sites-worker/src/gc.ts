import { bucketFor, deletePrefix } from "./objects.js";
import { clock, HttpError } from "../../tray-worker/src/http.js";
import type { Env, Sources } from "./platform.js";
import { production } from "./platform.js";
import { day, homeUrl, isHtml, staticHost, staticKey, staticUrl } from "./protocol.js";
import { acknowledgePurge, budget, finish, write } from "./store.js";
import type { Job, JobItem } from "./store.js";

type PurgeFile = { url: string; headers: Record<string, string> };

async function purgeCache(env: Env, sources: Sources, payload: { files: PurgeFile[] } | { prefixes: string[] }) {
  if (!env.CF_ZONE_ID || !env.CF_CACHE_PURGE_TOKEN) throw new Error("Sites cache purge is not configured");
  const endpoint = sources.purgeEndpoint ?? `https://api.cloudflare.com/client/v4/zones/${env.CF_ZONE_ID}/purge_cache`;
  const response = await fetch(endpoint, {
    method: "POST", redirect: "manual", signal: AbortSignal.timeout(6000),
    headers: { Authorization: `Bearer ${env.CF_CACHE_PURGE_TOKEN}`, "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok || !(await response.json() as { success?: boolean }).success)
    throw new Error(`Sites cache purge failed (HTTP ${response.status})`);
}

export async function cleanup(env: Env, sources: Sources, job: Job) {
  try {
    const files: PurgeFile[] = [];
    for (const { path } of job.items) {
      if (isHtml(path)) continue;
      const url = staticUrl(job.label, path);
      files.push({ url, headers: {} }, { url, headers: { Origin: new URL(homeUrl(job.label)).origin } });
    }
    for (let index = 0; index < files.length; index += 30)
      await purgeFiles(env, sources, files.slice(index, index + 30));
    await acknowledgePurge(env.DB, job);
    return true;
  } catch (error) {
    console.error("Sites cache purge deferred", String(error));
    return false;
  }
}

async function purgeFiles(env: Env, sources: Sources, files: PurgeFile[]) {
  for (let attempt = 1; attempt <= 3; attempt++) {
    try {
      await purgeCache(env, sources, { files });
      break;
    } catch (error) {
      if (attempt === 3) throw error;
      await new Promise(resolve => setTimeout(resolve, attempt * 100));
    }
  }
}

// The moderation request disables the label before visiting either bucket.
export async function purge(env: Env, sources: Sources, label: string) {
  const { DB: db } = env;
  const results = await Promise.allSettled([env.SITES, env.STATIC]
    .map(bucket => deletePrefix(bucket, label + "/")));
  await purgeCache(env, sources, { prefixes: [`${staticHost}/${label}/`] });
  for (const result of results) if (result.status === "rejected") throw result.reason;
  await write(db, [
    db.prepare(`INSERT INTO daily(day,writes,puts)
      SELECT unixepoch()/86400, 4+count(*), 0 FROM files WHERE label=?
      ON CONFLICT(day) DO UPDATE SET writes=writes+excluded.writes`).bind(label),
    db.prepare(`UPDATE inventory SET bytes=bytes-
      (SELECT COALESCE(SUM(size),0) FROM files WHERE label=?) WHERE id=1`).bind(label),
    db.prepare("DELETE FROM files WHERE label=?").bind(label),
    db.prepare("UPDATE sites SET purge=NULL WHERE label=?").bind(label),
  ]);
}

async function reconcile(env: Env, job: Job) {
  const applied: JobItem[] = [];
  for (const item of job.items) {
    const object = await bucketFor(env, item.path).head(staticKey(job.label, item.path));
    if (item.sha256 === null ? object === null : object?.customMetadata?.token === item.token)
      applied.push(item);
  }
  await finish(env.DB, job, applied);
}

// 2 queue reads + 3*2 settlements + 3*2 acknowledgements
// + 3*(count + 2 retention) = 23 of 50 SQL statements.
const sweep = { storage: 3, cache: 3 };

export async function collect(env: Env, now = clock(), sources = production) {
  const { DB: db } = env;
  try {
    const jobs = async (cache: number) => {
      const { results } = await db.prepare(`SELECT * FROM jobs
        WHERE cache_pending=? AND expires<=? ORDER BY expires LIMIT ?`).bind(cache, now, cache ? sweep.cache : sweep.storage)
        .all<Omit<Job, "items"> & { items: string }>();
      return results.map(row => ({ ...row, items: JSON.parse(row.items) as JobItem[] }));
    };
    for (const job of await jobs(0)) {
      try {
        await reconcile(env, job);
      } catch (error) {
        console.error("Sites object reconciliation deferred", String(error));
      }
    }
    for (const job of await jobs(1)) await cleanup(env, sources, job);
    const utcDay = Math.floor(now / day);
    const old = [
      ["nonces", "(owner,nonce)", "expires", now, 200],
      ["attempts", "(owner,day)", "day", utcDay - 1, 100],
      ["daily", "day", "day", utcDay - 1, 4],
    ] as const;
    for (const [table, key, column, before, limit] of old) {
      const columns = key.replace(/[()]/g, "");
      const inactive = table === "attempts" ? "AND active='{}'" : "";
      const order = table === "attempts" ? columns : column;
      const select = `SELECT ${columns} FROM ${table} WHERE ${column}<? ${inactive} ORDER BY ${order} LIMIT ?`;
      const count = await db.prepare(`SELECT count(*) AS n FROM (${select})`).bind(before, limit)
        .first<{ n: number }>();
      if (count?.n) await write(db, [
        budget(db, 1 + count.n),
        db.prepare(`DELETE FROM ${table} WHERE ${key} IN (${select})`).bind(before, count.n),
      ]);
    }
    if (env.PAGE_CHANGES_TOKEN) {
      const excess = "SELECT id FROM page_changes WHERE id <= (SELECT max(id)-10000 FROM page_changes) LIMIT 200";
      const expired = await db.prepare(`SELECT count(*) AS n FROM (${excess})`).first<{ n: number }>();
      if (expired?.n) await write(db, [
        budget(db, expired.n + 1),
        db.prepare(`DELETE FROM page_changes WHERE id IN (${excess})`),
      ]);
    }
  } catch (error) {
    if (!(error instanceof HttpError && error.code === "d1_budget")) throw error;
  }
}
