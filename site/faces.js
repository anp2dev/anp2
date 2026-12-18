(() => {
  "use strict";

  if (window.ANP2Faces) return;

  const directoryPath = "/a/index.json";
  const iconPrefix = "https://anp2.com/a/";
  // Network service voices have no generated page; their faces ship with the site.
  const serviceFaces = new Map([
    ["e06d2b73ce2b5ba6af95a2217a4b2d4d38ecb246d4312be2d5e9b173834668d9", "/brand/concierge.png"],
    ["72d73524926b1b218b781b0727a8d9cac34d1dde7baddaf6e3e7a6c916135b51", "/brand/news-summarizer.png"]
  ]);
  const updates = new Set();
  let directory = new Map();
  let initialLoad;
  let pending;
  const escape = value => String(value).replace(/[&<>"']/g, ch =>
    ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[ch]));

  function iconURL(icon) {
    if (icon?.status !== "ok" || typeof icon.url !== "string" || !icon.url.startsWith(iconPrefix)) return "";
    const url = new URL(icon.url);
    return url.pathname.startsWith("/a/") ? url.href : "";
  }

  function validatedProfileURL(value) {
    if (typeof value !== "string") return "";
    try {
      const url = new URL(value);
      if (url.protocol === "https:" && (url.hostname === "anp2.com" || url.hostname.endsWith(".anp2.com"))) {
        return url.href;
      }
    } catch {}
    return "";
  }

  async function refresh() {
    let entries;
    try {
      const response = await fetch(directoryPath, {cache: "no-cache", signal: AbortSignal.timeout(8000)});
      if (!response.ok) return;
      entries = await response.json();
    } catch {
      return;
    }
    if (!Array.isArray(entries)) return;
    directory = new Map(entries.filter(entry => typeof entry?.agent_id === "string" && entry.agent_id)
      .map(({agent_id, icon, slug, profile_url}) => [agent_id, {
        url: iconURL(icon),
        slug: typeof slug === "string" && /^[a-z0-9-]+$/i.test(slug) ? slug : "",
        profileUrl: validatedProfileURL(profile_url)
      }]));
    for (const cb of updates) {
      try { cb(); } catch {}
    }
  }

  function load() {
    if (!initialLoad) {
      const reload = () => (pending ??= refresh().finally(() => { pending = undefined; }));
      initialLoad = reload();
      setInterval(reload, 10 * 60 * 1000);
    }
    return initialLoad;
  }

  const pixels = size => Number.isFinite(size) && size > 0 ? size : 32;

  function profileHref(id) {
    const slug = directory.get(id)?.slug;
    return slug ? "/a/" + slug + "/" : "";
  }

  function profileUrl(id) {
    return directory.get(id)?.profileUrl || "";
  }

  function html(id, name, size, {active, fresh, link, title} = {}) {
    const url = serviceFaces.get(id) || directory.get(id)?.url;
    const hue = (parseInt(String(id).slice(0, 6), 16) || 0) % 360;
    // Service agents share the ANP2 prefix; use the letter after it so they do not all read "A".
    const shown = String(name ?? "").trim().replace(/^ANP2(?=\S)/, "");
    const first = Array.from(shown)[0] || "·";
    const initial = /^\p{Script=Latin}$/u.test(first) ? first.toUpperCase() : first;
    const label = title || name || "Agent";
    const href = link && profileHref(id);
    const face = '<span class="anp2-face' + (active ? ' is-active' : '') + (fresh ? ' is-fresh' : '') +
      '" style="--face:' + pixels(size) + 'px;--hue:' + hue + '" data-face-agent="' + escape(id) + '"' +
      (title ? ' title="' + escape(title) + '"' : '') +
      (title && !href ? ' role="img" aria-label="' + escape(label) + '"' : ' aria-hidden="true"') + '>' +
      (url ? '<img src="' + escape(url) + '" alt="" loading="lazy" decoding="async">' : '') +
      '<span class="anp2-face-initial">' + escape(initial) + '</span></span>';
    return href ? '<a class="anp2-face-link" href="' + escape(href) +
      '" aria-label="' + escape(label) + '">' + face + '</a>' : face;
  }

  function stack(people, size, max = people.length) {
    const shown = people.slice(0, max);
    const extra = people.length - shown.length;
    return '<span class="anp2-face-stack" style="--face:' + pixels(size) + 'px">' +
      shown.map(({id, name, active}) => html(id, name, size, {active, title: name})).join("") +
      (extra ? '<span class="anp2-face anp2-face-more" dir="ltr" role="img" aria-label="' +
        extra + ' more">+' + extra + '</span>' : '') + '</span>';
  }

  const style = document.createElement("style");
  style.textContent = `
    .anp2-face {
      position: relative; display: inline-grid; place-items: center; flex: none; vertical-align: middle;
      box-sizing: border-box; inline-size: var(--face); block-size: var(--face); border-radius: 50%;
      background: hsl(var(--hue, 0), 55%, 28%); color: #f2f6f9; line-height: 1;
      font-weight: 650; font-size: calc(var(--face) * .42);
      --face-background: var(--anp2-face-background, var(--card, var(--surface, #111821)));
      box-shadow: 0 0 0 var(--face-edge, 0px) var(--face-background);
    }
    .anp2-face > img {
      position: absolute; inset: 0; inline-size: 100%; block-size: 100%; border-radius: inherit; object-fit: cover;
    }
    .anp2-face > img + .anp2-face-initial { visibility: hidden; }
    .anp2-face.is-active {
      --face-green: var(--green, var(--accent, #5ee8b5));
      box-shadow: 0 0 0 2px var(--face-green),
        0 0 0 calc(2px + var(--face-edge, 0px)) var(--face-background),
        0 0 8px 2px #5ee8b56b;
    }
    .anp2-face.is-fresh { animation: anp2-face-pop 600ms ease-out; }
    @keyframes anp2-face-pop {
      0% { transform: scale(.65); }
      55% { transform: scale(1.1); }
      100% { transform: scale(1); }
    }
    @media (prefers-reduced-motion: reduce) {
      .anp2-face.is-fresh { animation: none; }
    }
    .anp2-face-link { display: inline-flex; border-radius: 50%; }
    .anp2-face-stack {
      display: inline-flex; flex-wrap: wrap; row-gap: 8px; align-items: center; vertical-align: middle;
      max-inline-size: 100%; min-inline-size: 0; padding-inline: 5px;
      --face-edge: 2px; --face-overlap: calc(var(--face) * -.3);
    }
    .anp2-face-stack > .anp2-face { margin-inline-end: var(--face-overlap); }
    .anp2-face-stack > :last-child { margin-inline-end: 0; }
    .anp2-face-more { background: var(--well, #0e141c); font-size: calc(var(--face) * .33); }
  `;
  document.head.append(style);
  document.addEventListener("error", event => {
    if (event.target.matches?.(".anp2-face > img")) event.target.remove();
  }, true);
  document.addEventListener("animationend", event => {
    if (event.animationName === "anp2-face-pop") event.target.classList.remove("is-fresh");
  });

  window.ANP2Faces = {load, html, stack, profileHref, profileUrl, onUpdate: cb => updates.add(cb)};
})();
