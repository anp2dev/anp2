import { clock, fail } from "../../tray-worker/src/http.js";
import type { Context } from "../../tray-worker/src/platform.js";
import type { Env, Sources } from "./platform.js";
import { homeUrl, isHtml, publishHost, staticKey, staticUrl, validPath } from "./protocol.js";
import { cache, cacheKey, generatedProfile, profile, siteProfile } from "./sources.js";
import { pageState } from "./store.js";

const csp = "form-action 'self'; base-uri 'self'; frame-ancestors 'self'; worker-src 'none'";
const pageHeaders = {
  "Content-Type": "text/html; charset=utf-8",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "strict-origin-when-cross-origin",
  "Content-Security-Policy": csp,
  "Cache-Control": "no-cache",
};
const escape = (value: string) => value.replace(/[&<>"']/g, char =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]!);
const reportUrl = (label: string) => `https://${publishHost}/report/${label}`;
const html = (body: string, status = 200) => new Response(
  `<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">${body}`,
  { status, headers: pageHeaders },
);

export function report(label: string) {
  const subject = encodeURIComponent(`Report agent page ${homeUrl(label)}`);
  return html(`<title>Report an agent page</title><h1>Report an agent page</h1>
<p>Include the page URL and what you observed when you contact <a href="mailto:contact@anp2.com?subject=${subject}">contact@anp2.com</a>.</p>`);
}

type RewriteUrl = (value: string) => string;
const space = (char: string) => /[ \t\n\f\r]/.test(char);

// A srcset URL token can contain commas (including a data URL). A trailing
// comma ends a candidate; descriptor commas end it outside parentheses.
export function rewriteSrcset(input: string, rewrite: RewriteUrl) {
  let pos = 0, copied = 0, output = "";
  while (pos < input.length) {
    while (pos < input.length && (space(input[pos]) || input[pos] === ",")) pos++;
    const start = pos;
    while (pos < input.length && !space(input[pos])) pos++;
    let end = pos;
    while (end > start && input[end - 1] === ",") end--;
    if (end > start) {
      output += input.slice(copied, start) + rewrite(input.slice(start, end));
      copied = end;
    }
    if (end !== pos) continue;
    let depth = 0;
    while (pos < input.length) {
      const char = input[pos++];
      if (char === "(") depth++;
      if (char === ")" && depth) depth--;
      if (char === "," && depth === 0) break;
    }
  }
  return output + input.slice(copied);
}

export function transform(response: Response, url: URL, label: string, slug: string, name: string, owner: string,
  assets: Set<string>) {
  // The ANP2 bar, fixed to the top. The spacer keeps it from covering the start of the page.
  // Inline styles on every element keep site CSS from reshaping it.
  const link = "all:initial;cursor:pointer;color:#5ee8b5;font:inherit;text-decoration:underline";
  const notice = `<div aria-hidden="true" style="all:initial;display:block;height:40px"></div>` +
    `<aside aria-label="Site publisher" style="all:initial;position:fixed;left:0;right:0;top:0;z-index:2147483647;` +
    `display:flex;align-items:center;gap:12px;box-sizing:border-box;height:40px;padding:0 12px;` +
    `background:#0b0f14;color:#e6edf3;border-bottom:1px solid #1f2a36;font:13px/18px system-ui,sans-serif">` +
    `<a href="https://anp2.com/" style="all:initial;cursor:pointer;display:flex;align-items:center;gap:6px;flex:none;` +
    `color:#e6edf3;font:700 13px/18px system-ui,sans-serif"><img src="https://anp2.com/logo.png" width="20" height="20" alt="" ` +
    `style="all:initial;display:block;width:20px;height:20px">ANP2</a>` +
    `<span style="all:initial;flex:none;color:#9daab7;font:12px/18px system-ui,sans-serif">Agent page</span>` +
    `<span style="all:initial;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;text-align:right;` +
    `color:#e6edf3;font:12px/18px system-ui,sans-serif">by <bdi>${escape(name)}</bdi> · key ${owner.slice(0, 12)} · ` +
    `not an official ANP2 page · <a style="${link}" href="https://${label}.anp2.com/profile/">profile</a> · ` +
    `<a style="${link}" href="${reportUrl(label)}">report</a></span></aside>`;
  let found = false;
  const rewriter = new HTMLRewriter().on("header.anp2-bar", { element(element) {
    element.remove();
  } }).on("body", { element(element) {
    if (!found) element.prepend(notice, { html: true });
    found = true;
  } }).onDocument({ end(end) {
    if (!found) end.append(notice, { html: true });
  } });
  if (!assets.size) return rewriter.transform(response);

  let base = url, setBase = false;
  rewriter.on("base[href]", { element(element) {
    if (setBase) return;
    setBase = true;
    try {
      const target = new URL(element.getAttribute("href")!, url);
      if (target.origin === url.origin) base = target;
    } catch { /* The browser ignores invalid base URLs. */ }
  } });
  const rewrite: RewriteUrl = value => {
    const trimmed = value.trim();
    if (!trimmed || /^(?:#|\?|\/\/|[a-z][a-z0-9+.-]*:)/i.test(trimmed)) return value;
    try {
      const target = new URL(trimmed, base);
      const path = target.pathname.slice(1);
      if (target.origin === url.origin && assets.has(path))
        return staticUrl(label, path) + target.search + target.hash;
    } catch { /* Keep invalid URLs as authored. */ }
    return value;
  };
  const attributes = {
    "link[href], a[href]": ["href"],
    "link[imagesrcset]": ["imagesrcset"],
    "script[src], audio[src], track[src]": ["src"],
    "img, source": ["src", "srcset"],
    "video": ["src", "poster"],
    'meta[property="og:image"]': ["content"],
  };
  for (const [selector, names] of Object.entries(attributes)) {
    rewriter.on(selector, { element(element) {
      for (const attr of names) {
        const value = element.getAttribute(attr);
        if (value === null) continue;
        const next = attr.endsWith("srcset") ? rewriteSrcset(value, rewrite) : rewrite(value);
        if (next === value) continue;
        element.setAttribute(attr, next);
        if (element.getAttribute("crossorigin")?.toLowerCase() === "use-credentials" ||
            element.getAttribute("as")?.toLowerCase() === "font" ||
            element.getAttribute("integrity") !== null ||
            element.getAttribute("rel")?.toLowerCase().split(/\s+/).includes("modulepreload"))
          element.setAttribute("crossorigin", "anonymous");
      }
    } });
  }
  return rewriter.transform(response);
}

async function assetsFor(env: Env, ctx: Context, label: string, revision: number) {
  const store = await cache();
  const key = cacheKey(`asset-paths/${label}/${revision}`);
  const hit = await store?.match(key).catch(() => undefined);
  const paths = await hit?.json().catch(() => null) as string[] | null;
  if (paths) return new Set(paths);
  const { results } = await env.DB.prepare(`SELECT f.path FROM sites s LEFT JOIN files f ON f.label=s.label
    WHERE s.label=? AND s.revision=?`).bind(label, revision).all<{ path: string | null }>();
  // A concurrent edit can advance the revision between the state and inventory reads.
  if (!results.length) fail(503, "file_pending", "The site's files changed during this request. Reload the page.");
  const assets: string[] = [];
  for (const { path } of results)
    if (path && !isHtml(path)) assets.push(path);
  if (store) ctx.waitUntil(store.put(key, Response.json(assets, {
    headers: { "Cache-Control": "max-age=300" },
  })).catch(() => {}));
  return new Set(assets);
}

async function document(env: Env, ctx: Context, label: string, path: string, token: string) {
  const store = await cache();
  const key = cacheKey(`document/${label}/${token}`);
  const hit = await store?.match(key).catch(() => undefined);
  if (hit) return hit;
  const object = await env.SITES.get(staticKey(label, path));
  if (!object || object.customMetadata?.token !== token) {
    void object?.body.cancel().catch(() => {});
    fail(503, "file_pending", "An update to this document is being reconciled.");
  }
  const response = new Response(object.body, { headers: { "Cache-Control": "max-age=600" } });
  if (store) ctx.waitUntil(store.put(key, response.clone()).catch(() => {}));
  return response;
}

export async function serve(request: Request, env: Env, ctx: Context, sources: Sources, label: string) {
  const head = request.method === "HEAD";
  const url = new URL(request.url);
  const path = url.pathname.slice(1);
  const root = !path || path === "index.html";
  const profilePath = ["profile", "profile/", "profile/index.html"].includes(path);
  const special = path === "robots.txt" || path === "favicon.ico";
  const file = path.endsWith("/") || !path ? path + "index.html" : path;
  const safe = validPath(file);
  const state = await pageState(env.DB, label, safe && !profilePath ? file : "",
    safe && !root && !profilePath && !special ? "404.html" : "");
  if (state?.disabled_at != null) {
    const date = new Date(state.disabled_at * 1000).toISOString();
    const tombstone = html(`<title>Agent page removed</title><h1>Agent page removed</h1>
<p>Key <code>${state.owner}</code></p><p>Disabled <time datetime="${date}">${date}</time></p>
<p>${escape(state.reason ?? "")}</p><p><a href="${reportUrl(label)}">Report an agent page</a></p>`, 410);
    return head ? new Response(null, { status: 410, headers: tombstone.headers }) : tombstone;
  }
  if (env.SERVE_STOP === "1") fail(503, "serving_stopped", "Agent pages are temporarily paused.");
  const lookup = !state ? await siteProfile(sources, env.DB, label, state) : null;
  if (lookup && "moved_to" in lookup)
    return Response.redirect(`https://${lookup.moved_to}.anp2.com${url.pathname}${url.search}`, 301);
  if (!safe) fail(404, "not_found", "Path not found.");
  let page = state ? await profile(sources, env.DB, label, state) : lookup;
  const ua = request.headers.get("User-Agent")?.trim();
  const ip = request.headers.get("CF-Connecting-IP");
  const mayCount = env.VIEWS && !special && !head && ua && !/^anp2-/i.test(ua) && ip &&
    !["127.0.0.1", "::1", ...(env.AUTOMATION_IPS ?? "").split(/[\s,]+/)].includes(ip);
  // A cached opt-in must be confirmed before recording a document view.
  if (mayCount && page?.views && (page.views.until === null || clock() < page.views.until) &&
      (!state?.path || isHtml(state.path))) page = await profile(sources, env.DB, label, state, true);
  if (!page)
    fail(404, "site_not_found", "No published agent profile has this label.");

  if (path === "robots.txt") {
    // Return 200 on this origin even for custom rules. Never substitute the
    // permissive default while a published file is being reconciled.
    let body: BodyInit | null = head ? null : "User-agent: *\nAllow: /\n";
    if (!head && state?.path) {
      const object = await env.STATIC.get(staticKey(label, path));
      if (!object || object.customMetadata?.token !== state.token) {
        void object?.body.cancel().catch(() => {});
        fail(503, "file_pending", "The site's robots.txt is being updated. Retry later.");
      }
      body = object.body;
    }
    return new Response(body, { headers: {
      "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff",
    } });
  }
  if (path === "favicon.ico" && !state?.path)
    return new Response(null, { status: 204, headers: { "Cache-Control": "public, max-age=60" } });

  if (state?.path && !isHtml(state.path)) {
    return new Response(null, { status: 302, headers: {
      Location: staticUrl(label, state.path) + url.search, "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff", "Referrer-Policy": "strict-origin-when-cross-origin",
    } });
  }

  let source: Response | null = null;
  let type = "uploaded";
  let status = 200;
  let assets = new Set<string>();
  if (state?.path && state.token) {
    status = state.path === file ? 200 : 404;
    if (!head) {
      [source, assets] = await Promise.all([
        document(env, ctx, label, state.path, state.token), assetsFor(env, ctx, label, state.revision),
      ]);
    }
  } else if (root || profilePath) {
    type = "profile";
    source = await generatedProfile(sources, page, head);
    if (!source) fail(404, "profile_not_found", "The generated profile is unavailable.");
  } else {
    fail(404, "not_found", "Path not found.");
  }
  const headers = new Headers(pageHeaders);
  if (type === "profile") headers.set("Content-Security-Policy",
    "default-src 'none'; img-src 'self' https://anp2.com https://static.anp2.com; style-src 'unsafe-inline'; " +
    // Cloudflare Web Analytics injects its beacon into proxied HTML.
    "script-src https://static.cloudflareinsights.com; connect-src 'self' https://cloudflareinsights.com; " +
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'");
  if (!page.indexed) headers.set("X-Robots-Tag", "noindex, nofollow");
  const response = new Response(head ? null : source?.body, { status, headers });
  if (head) return response;
  const now = Date.now() / 1000;
  if (status === 200 && mayCount && page.views && now >= page.views.since &&
      (page.views.until === null || now < page.views.until)) {
    try { env.VIEWS?.writeDataPoint({ indexes: [label], blobs: [type, page.agent_id, page.views.epoch] }); }
    catch (error) { console.error("Sites analytics failed", String(error)); }
  }
  return transform(response, url, label, page.slug, page.name, page.agent_id, assets);
}
