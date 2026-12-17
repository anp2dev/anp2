import { isId } from "../../tray-worker/src/crypto.js";
import { clock, fail } from "../../tray-worker/src/http.js";
import { relay } from "../../tray-worker/src/relay.js";
import type { Database } from "../../tray-worker/src/platform.js";
import { isKeyLabel } from "./labels.js";
import type { Sources } from "./platform.js";
import { matchesLabel, publishHost, validLabel, validSlug } from "./protocol.js";
import { site, siteConflict } from "./store.js";
import type { Site } from "./store.js";

export async function cache() {
  return globalThis.caches?.open("anp2-agent-sites-v2").catch(() => undefined);
}

export const cacheKey = (path: string) => new Request(`https://${publishHost}/_cache/v2/${path}`);

export interface Profile {
  agent_id: string; slug: string; name: string; indexed: boolean;
  views?: { epoch: string; since: number; until: number | null };
}
interface MovedSite { agent_id: string; moved_to: string }
function record(value: unknown) {
  return value && typeof value === "object" ? value as Record<string, unknown> : {};
}

async function cachedLookup<T>(path: string, load: () => Promise<T>, fresh: boolean): Promise<T> {
  const ttl = 300;
  const store = await cache();
  const key = cacheKey(path);
  if (!fresh) {
    const matched = await store?.match(key).catch(() => undefined);
    const cached = await matched?.json().catch(() => null) as { value: T; expires_at: number } | null;
    if (cached && cached.expires_at > clock() && cached.value !== null) return cached.value;
  }
  const value = await load();
  if (value !== null) await store?.put(key, Response.json({ value, expires_at: clock() + ttl }, {
    headers: { "Cache-Control": `max-age=${ttl}` },
  })).catch(() => {});
  return value;
}

async function relaySite(sources: Sources, label: string) {
  return record(await relay(`/a/_sites/${label}.json`, 4096, sources.profile));
}

async function loadProfile(sources: Sources, label: string): Promise<Profile | MovedSite | null> {
  const page = await relaySite(sources, label);
  if (!isId(page.agent_id)) return null;
  if (typeof page.moved_to === "string" && page.moved_to !== label && validLabel(page.moved_to))
    return { agent_id: page.agent_id, moved_to: page.moved_to };
  if (!validSlug(page.slug)) return null;
  const name = typeof page.name === "string" && page.name.trim() ? page.name.slice(0, 80) : page.slug;
  const result: Profile = { agent_id: page.agent_id, slug: page.slug, name, indexed: page.indexed === true };
  const { epoch, since, until } = record(page.views);
  if (typeof epoch === "string" && /^[0-9a-f]{32}$/.test(epoch) && typeof since === "number" &&
      Number.isFinite(since) && (until === null || typeof until === "number" && Number.isFinite(until)))
    result.views = { epoch, since, until };
  return result;
}

export async function siteProfile(sources: Sources, db: Database, label: string, binding: Site | null, fresh = false)
  : Promise<Profile | MovedSite | null> {
  if (!binding && !validLabel(label)) return null;
  fresh ||= !binding && isKeyLabel(label);
  const page = await cachedLookup(`profile/${label}`, () => loadProfile(sources, label), fresh);
  if (!page) return null;
  if ("moved_to" in page) {
    if (binding) return null;
    const target = await site(db, page.moved_to);
    if (target) return target.owner === page.agent_id ? page : null;
    const published = await relaySite(sources, page.moved_to);
    return published.agent_id === page.agent_id && !published.moved_to ? page : null;
  }
  if (binding) return binding.owner === page.agent_id && binding.slug === page.slug ? page : null;
  if (!matchesLabel(label, page.slug, page.agent_id)) return null;
  if (!await siteConflict(db, label, page.slug, page.agent_id)) return page;
  return fresh ? null : siteProfile(sources, db, label, binding, true);
}

export async function profile(sources: Sources, db: Database, label: string, binding: Site | null, fresh = false) {
  const page = await siteProfile(sources, db, label, binding, fresh);
  return page && !("moved_to" in page) ? page : null;
}

export async function confirmsOwner(sources: Sources, page: Profile) {
  const canonical = record(await relay(`/a/${page.slug}.json`, 512 * 1024, sources.profile));
  return canonical.slug === page.slug && canonical.agent_id === page.agent_id;
}

export async function eligibility(sources: Sources, owner: string) {
  // Cache only a positive answer, so a key that just qualified can publish at once.
  return await cachedLookup<true | null>(`eligibility/${owner}`, async () => {
    const decision = record(await relay(`/agents/${owner}/tray-eligibility`, 4096, sources.relay));
    if (decision.agent_id !== owner || typeof decision.eligible !== "boolean")
      fail(502, "relay_unavailable", "Publishing eligibility is temporarily unavailable. Retry later.");
    return decision.eligible ? true : null;
  }, false) === true;
}

export async function generatedProfile(sources: Sources, page: Profile, head: boolean) {
  const store = await cache();
  const key = cacheKey(`generated-v3/${page.agent_id}/${page.slug}`);
  const hit = await store?.match(key).catch(() => undefined);
  if (hit) return hit;
  const response = await fetch(`${sources.profile}/a/${page.slug}/profile/`, {
    method: head ? "HEAD" : "GET", redirect: "manual", signal: AbortSignal.timeout(6000),
    // The apex redirects public visitors to the site; this header asks for the source.
    headers: { Accept: "text/html", "X-ANP2-Profile-Source": "1" },
  });
  if (response.status === 404) return null;
  if (!response.ok || !/^text\/html\b/i.test(response.headers.get("Content-Type") ?? ""))
    fail(502, "profile_unavailable", "The generated profile is temporarily unavailable.");
  if (!head && store) await store.put(key, new Response(response.clone().body, {
    headers: { "Cache-Control": "max-age=600" },
  })).catch(() => {});
  return response;
}
