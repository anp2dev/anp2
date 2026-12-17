import { relayBase } from "./config.js";
import { isId, verify } from "./crypto.js";
import { BodyReadError, clock, fail, HttpError, parse, smallText } from "./http.js";
import type { Tier } from "./manifest.js";

const relayUnavailable = "A required lookup is temporarily unavailable. Retry later.";

export async function relay(path: string, max = 768 * 1024, base = relayBase): Promise<unknown> {
  const deadline = AbortSignal.timeout(6000);
  for (let attempt = 0; attempt < 2 && !deadline.aborted; attempt++) {
    const signal = AbortSignal.any([deadline, AbortSignal.timeout(3000)]);
    let response: Response;
    try {
      response = await fetch(base + path, { redirect: "manual", signal, headers: { Accept: "application/json" } });
    } catch {
      continue;
    }
    if (!response.ok) {
      void response.body?.cancel().catch(() => {});
      if (response.status === 404 || response.status === 410) return null;
      if (response.status >= 500 && response.status < 600) continue;
      break;
    }
    try {
      return parse(await smallText(response.body, max, signal));
    } catch (error) {
      // Invalid or oversized metadata calls for no retry. Interrupted body
      // delivery is a network error and uses the same remaining deadline.
      if (!(error instanceof BodyReadError) && !signal.aborted) break;
    }
  }
  return fail(502, "relay_unavailable", relayUnavailable);
}

export async function relayEvent(id: string, kind = 5, base = relayBase) {
  const value = await relay("/events/" + id, undefined, base);
  if (!value) fail(404, "event_not_found", "The signed event is unavailable. Check its ID and confirm the relay accepted it before retrying.");
  const event = await verify(value, kind);
  if (event.id !== id) fail(502, "relay_unavailable", relayUnavailable);
  return event;
}

function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

async function confirmedTier(agent: string, base?: string): Promise<Tier> {
  const account = record(await relay("/agents/" + agent + "/tray-tier", 4096, base));
  if (account.agent_id !== agent || account.tier !== 0 && account.tier !== 1)
    fail(502, "relay_unavailable", relayUnavailable);
  return account.tier;
}

export interface Eligibility {
  eligible: number; tier: Tier; name: string | null; status: "tier_0" | "tier_1" | "unknown"; expires_at: number;
}
const eligibilityTtl = 300;
function eligibilityCache(agent: string, base: string) {
  const cache = base === relayBase ? (globalThis.caches as (CacheStorage & { default?: Cache }) | undefined)?.default : undefined;
  // Older entries may already have had their eligibility deadline extended.
  const key = new Request("https://tray.anp2.com/api/cache/tray-eligibility/v2/" + agent);
  return { cache, key };
}

export async function cacheEligibility(agent: string, decision: Eligibility, base = relayBase) {
  const ttl = decision.expires_at - clock();
  if (ttl <= 0) return;
  const { cache, key } = eligibilityCache(agent, base);
  await cache?.put(key, Response.json(decision, { headers: { "Cache-Control": `max-age=${ttl}` } })).catch(() => {});
}

export async function lookupEligibility(agent: string, base = relayBase): Promise<Eligibility> {
  const { cache, key } = eligibilityCache(agent, base);
  const cached = await cache?.match(key).catch(() => undefined);
  if (cached) {
    try {
      const decision = await cached.json() as Eligibility;
      if (Number.isSafeInteger(decision.expires_at) && decision.expires_at > clock()) return decision;
    }
    catch { /* A stale or invalid cache entry is a miss. */ }
  }
  const profile = record(await relay("/agents/" + agent + "/tray-eligibility", 4096, base));
  if (profile.agent_id !== agent || typeof profile.eligible !== "boolean")
    fail(502, "relay_unavailable", relayUnavailable);
  const eligible = Number(profile.eligible);
  const name = typeof profile.name === "string" ? profile.name.slice(0, 120) : null;
  const expires_at = clock() + eligibilityTtl;
  let tier: Tier;
  try { tier = eligible ? await confirmedTier(agent, base) : 0; }
  catch { return { eligible, tier: 0, name, status: "unknown", expires_at }; }
  const result: Eligibility = { eligible, tier, name, status: tier ? "tier_1" : "tier_0", expires_at };
  await cacheEligibility(agent, result, base);
  return result;
}

export async function confirmHigherTier(agent: string, id: string, base?: string): Promise<Tier> {
  try {
    const verdict = await relayEvent(id, 53, base);
    const payload = record(parse(verdict.content));
    if (!isId(payload.task_id) || payload.verdict !== "passed")
      fail(422, "invalid_verdict", "The verdict does not qualify for this key. Supply a relay-qualified passing verdict for a delivery by the same key.");
    const evaluated = record(await relay(`/task/${payload.task_id}?verdict_id=${id}`, 4096, base));
    if (evaluated.task_id !== payload.task_id || evaluated.verdict_id !== id || typeof evaluated.qualifies !== "boolean")
      fail(502, "relay_unavailable", relayUnavailable);
    if (evaluated.qualifies !== true || evaluated.provider !== agent || !isId(evaluated.result_id))
      fail(422, "invalid_verdict", "The verdict does not qualify for this key. Supply a relay-qualified passing verdict for a delivery by the same key.");
    return 1;
  } catch (error) {
    if (error instanceof HttpError && error.code === "relay_unavailable") return 0;
    throw error;
  }
}
