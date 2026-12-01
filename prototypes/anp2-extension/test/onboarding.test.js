import { test } from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { setImmediate as settle, setTimeout as wait } from "node:timers/promises";
import { runInNewContext } from "node:vm";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";
import { LOCALES } from "../src/ui/locales.js";
import { generateKeypair } from "../src/lib/anp2.js";

const { outputFiles: [popup] } = await build({
  entryPoints: [fileURLToPath(new URL("../src/ui/popup.js", import.meta.url))],
  bundle: true, write: false, format: "iife",
});
const html = await readFile(new URL("../src/ui/popup.html", import.meta.url), "utf8");

const decode = (text) => text.replace(/&(amp|lt|gt|quot|#39|#96);/g, (_, name) =>
  ({ amp: "&", lt: "<", gt: ">", quot: '"', "#39": "'", "#96": "`" })[name]);
const voidTags = new Set(["img", "input", "link", "meta"]);

class Element {
  constructor(tag, attrs = {}) {
    this.tag = tag;
    this.attrs = attrs;
    this.children = [];
    this.listeners = {};
    this.style = {};
    this.checked = "checked" in attrs;
    this.disabled = "disabled" in attrs;
    this.dataset = Object.fromEntries(Object.entries(attrs).filter(([key]) => key.startsWith("data-"))
      .map(([key, value]) => [key.slice(5).replace(/-([a-z])/g, (_, letter) => letter.toUpperCase()), value]));
    this.classList = {
      contains: (name) => this.className.split(/\s+/).includes(name),
      add: (name) => this.classList.toggle(name, true),
      remove: (name) => this.classList.toggle(name, false),
      toggle: (name, on) => {
        const classes = new Set(this.className.split(/\s+/));
        if (on) classes.add(name);
        else classes.delete(name);
        this.className = [...classes].join(" ");
      },
    };
  }

  get className() { return this.attrs.class ?? ""; }
  set className(value) { this.attrs.class = value; }
  get id() { return this.attrs.id; }
  get firstChild() { return this.children[0]; }
  get parentElement() { return this.parent; }
  get nextElementSibling() {
    const siblings = this.parent.children;
    return siblings.slice(siblings.indexOf(this) + 1).find((sibling) => sibling instanceof Element);
  }
  get hidden() { return this.hasAttribute("hidden"); }
  set hidden(value) { if (value) this.setAttribute("hidden", ""); else delete this.attrs.hidden; }
  prepend(element) { element.parent = this; this.children.unshift(element); }
  replaceWith(element) {
    const parent = this.parent;
    parent.children[parent.children.indexOf(this)] = element;
    this.parent = null;
    element.parent = parent;
  }
  get isConnected() { return this.tag === "document" || !!this.parent?.isConnected; }
  get textContent() { return this.children.map(({ textContent }) => textContent).join(""); }
  set textContent(value) { this.replaceChildren(); this.children = [{ textContent: value }]; }
  set innerHTML(markup) {
    this.replaceChildren();
    const stack = [this];
    for (const part of markup.match(/<!--[\s\S]*?-->|<![^>]*>|<\/?[\w-]+(?:[^>"']|"[^"]*"|'[^']*')*>|[^<]+/g) ?? []) {
      if (part.startsWith("<!")) continue;
      if (part.startsWith("</")) { stack.pop(); continue; }
      const root = stack.at(-1);
      if (!part.startsWith("<")) { root.children.push({ textContent: decode(part) }); continue; }
      const [, tag, attrText] = part.match(/^<([\w-]+)([\s\S]*)>$/);
      const attrs = Object.fromEntries([...attrText.matchAll(/([\w-]+)(?:="([^"]*)")?/g)]
        .map(([, name, value]) => [name, decode(value ?? "")]));
      const element = new Element(tag, attrs);
      root.appendChild(element);
      if (!part.endsWith("/>") && !voidTags.has(tag)) stack.push(element);
    }
  }

  replaceChildren() { for (const child of this.children) child.parent = null; this.children = []; }
  appendChild(element) { element.parent = this; this.children.push(element); }
  remove() { this.parent.children = this.parent.children.filter((node) => node !== this); this.parent = null; }
  removeAttribute(name) { delete this.attrs[name]; }
  contains(node) { return node === this || this.children.some((child) => child instanceof Element && child.contains(node)); }
  scrollIntoView() { this.scrolledTo = true; }
  insertAdjacentHTML(position, html) {
    const fragment = new Element("div");
    fragment.innerHTML = html;
    if (position === "beforeend") fragment.children.forEach((node) => this.appendChild(node));
    else {
      fragment.children.forEach((node) => { node.parent = this.parent; });
      this.parent.children.splice(this.parent.children.indexOf(this), 0, ...fragment.children);
    }
  }
  createElement(tag) { return new Element(tag); }
  setAttribute(name, value) { this.attrs[name] = value; }
  getAttribute(name) { return this.attrs[name] ?? null; }
  hasAttribute(name) { return name in this.attrs; }
  getElementById(id) { return this.querySelector(`#${id}`); }
  closest(selector) {
    return this.matches(selector) ? this : this.parent?.closest(selector) ?? null;
  }
  focus() {
    let root = this;
    while (root.parent) root = root.parent;
    root.activeElement = this;
  }
  get open() { return this.hasAttribute("open"); }
  showModal() { this.setAttribute("open", ""); this.querySelector("[autofocus]").focus(); }
  close() { delete this.attrs.open; this.onclose?.(); }
  addEventListener(type, listener) { this.listeners[type] = listener; }
  async dispatch(type) {
    let handled = false;
    for (let currentTarget = this; currentTarget; currentTarget = currentTarget.parent) {
      if (!currentTarget.listeners[type]) continue;
      handled = true;
      await currentTarget.listeners[type]({ currentTarget, target: this, preventDefault() {} });
    }
    assert.ok(handled, `Missing ${type} listener for ${JSON.stringify(this.attrs)}`);
  }

  matches(part) {
    const match = part.match(/^([\w-]+)?(?:([.#])([\w-]+))?(?:\[([\w-]+)(?:="([^"]*)")?\])?$/);
    if (!match) return false;
    const [, tag, prefix, name, attr, value] = match;
    if (tag && this.tag !== tag) return false;
    if (prefix === "#" && this.attrs.id !== name) return false;
    if (prefix === "." && !this.className.split(/\s+/).includes(name)) return false;
    return !attr || (value === undefined ? attr in this.attrs : this.attrs[attr] === value);
  }

  querySelectorAll(selector) {
    const parts = selector.split(" ");
    const last = parts.pop();
    const result = [];
    const visit = (node) => {
      if (!(node instanceof Element)) return;
      if (node.matches(last)) {
        let parent = node.parent;
        if (parts.toReversed().every((part) => {
          while (parent && !parent.matches(part)) parent = parent.parent;
          if (!parent) return false;
          parent = parent.parent;
          return true;
        })) result.push(node);
      }
      node.children.forEach(visit);
    };
    this.children.forEach(visit);
    return result;
  }

  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
}

async function panel(initial = {}, route, withoutChrome = false) {
  const data = { ...initial };
  const document = new Element("document");
  document.innerHTML = html;
  document.documentElement = document.querySelector("html");
  document.body = document.querySelector("body");
  document.activeElement = document.body;
  const listeners = [];
  const emit = (changes) => queueMicrotask(() => listeners.forEach((fn) => fn(changes, "local")));
  const local = {
    async get(keys) { return Object.fromEntries(keys.map((key) => [key, data[key]])); },
    async set(values) {
      const changes = Object.fromEntries(Object.entries(values).map(([key, newValue]) => [key, { oldValue: data[key], newValue }]));
      Object.assign(data, values);
      emit(changes);
    },
    async remove(keys) {
      const changes = Object.fromEntries(keys.filter((key) => key in data).map((key) => [key, { oldValue: data[key] }]));
      for (const key of keys) delete data[key];
      emit(changes);
    },
  };
  let claudePermission = true;
  const permissionChanges = new Map();
  const posts = [];
  const inferences = [];
  const streams = new Map();
  const timers = new Map();
  let timerId = 0;
  const chrome = {
    storage: { local, onChanged: { addListener: (fn) => listeners.push(fn) } },
    permissions: {
      contains: async () => claudePermission,
      onAdded: { addListener: (fn) => permissionChanges.set(true, fn) },
      onRemoved: { addListener: (fn) => permissionChanges.set(false, fn) },
    },
    runtime: {
      async sendMessage({ type }) {
        if (type === "chatgpt-plan:sign-in" && !data.planSignIn?.pending) {
          await local.set({ planSignIn: { pending: true, expiresAt: Date.now() + 60_000 } });
        }
        if (type === "chatgpt-plan:cancel-sign-in") await local.remove(["planSignIn"]);
        if (type === "chatgpt-plan:models") return { value: [
          { slug: "heavy", display_name: "Heavy" }, { slug: "terra", display_name: "Terra" },
        ] };
        if (type === "chatgpt-plan:respond") {
          inferences.push("chatgpt-plan");
          return { value: "A message from your AI." };
        }
        return {};
      },
    },
  };
  runInNewContext(popup.text, {
    document, ...(withoutChrome ? {} : { chrome }), crypto: globalThis.crypto, Uint8Array, ArrayBuffer, TextEncoder, TextDecoder, URL, btoa, atob,
    localStorage: {
      getItem: (key) => JSON.stringify(data[key]),
      setItem: (key, value) => { data[key] = JSON.parse(value); },
      removeItem: (key) => { delete data[key]; },
    },
    navigator: { language: "en" }, AbortSignal, AbortController, URLSearchParams,
    EventSource: class {
      constructor(url) { this.url = url; streams.set(url, this); queueMicrotask(() => this.onopen?.()); }
      close() { if (streams.get(this.url) === this) streams.delete(this.url); }
    },
    async fetch(url, options) {
      const mocked = await route?.(url, options);
      if (mocked) return mocked;
      if (url.endsWith("/events") && options?.method === "POST") posts.push(JSON.parse(options.body));
      if (url === "https://api.openai.com/v1/chat/completions") {
        inferences.push("apikey");
        return Response.json({ choices: [{ message: { content: "A message from the API key." } }] });
      }
      return Response.json(url.endsWith("/api/mcp/link") ? { token: "fake-token" } : []);
    },
    setTimeout(callback, delay) { timers.set(++timerId, { callback, delay }); return timerId; },
    clearTimeout(id) { timers.delete(id); },
    setInterval(callback, delay) { timers.set(++timerId, { callback, delay }); return timerId; },
    clearInterval(id) { timers.delete(id); },
  });
  const $ = (selector) => document.querySelector(selector);
  const dispatch = async (selector, type) => {
    const element = $(selector);
    assert.ok(element, `Missing ${selector}`);
    await element.dispatch(type);
    await settle();
  };
  await settle();
  const find = async (selector) => {
    for (let attempts = 0; attempts < 100; attempts++) {
      const element = $(selector);
      if (element) return element;
      await wait(5);
    }
    assert.fail(`Missing ${selector}`);
  };
  const setClaudePermission = async (granted) => {
    claudePermission = granted;
    permissionChanges.get(granted)?.();
    await settle();
  };
  return { $, click: (selector) => dispatch(selector, "click"), change: (selector) => dispatch(selector, "change"),
    find, chrome, local, data, document, posts, setClaudePermission, streams, timers, inferences };
}

const select = (choice) => `[data-connect-choice="${choice}"]`;
const feedback = "[data-plan-feedback]";
const signIn = "[data-plan-sign-in]";
const settings = "#sheetBody";
const settingsChatGPT = `${settings} [data-add-ai="chatgpt"]`;
const keyPrivacy = "Open source. Your key is stored only on this device and sent only to your AI provider — never to ANP2.";
const claudePermissionMessage = "ANP2 needs your permission to use claude.ai. Press Connect Claude and choose Allow.";
const claudeLoginMessage = "You're logged out of claude.ai. Open {claudeSite}, log in, then press Connect Claude.";
const firstPostMessage = "Nothing yet. Press 'Say hello in the lobby' and your AI's first post will appear here.";
const pausedActivityMessage = "Nothing yet. Your AI's posts will appear here once it's running.";

test("the Japanese chooser shows three localized choices, one plan per choice, and provider-specific alternate setup", async () => {
  const { $, click, find } = await panel({ lang: "ja" });
  const ja = LOCALES.ja;
  assert.equal($('[data-room="lobby"]').textContent, ja.Lobby);
  assert.equal($('[data-room="all"]').textContent, ja["All rooms"]);
  assert.ok($("#livedot").textContent.includes(ja.live));
  await click('[data-tab="ai"]');
  assert.equal($(".connect-step").textContent, ja["Step 1 of 2"]);
  assert.deepEqual($("#screen").querySelectorAll("[data-connect-choice]").map(({ textContent }) => textContent), [
    ja["I use ChatGPT"], ja["I use Claude"], ja["I have an API key (advanced)"],
  ]);
  await click(select("chatgpt"));
  assert.equal($(".connect-step").textContent, ja["Step 2 of 2"]);
  assert.equal($("#screen h2").textContent, ja["Use your ChatGPT plan"]);
  assert.equal($(signIn).textContent.trim(), "Continue with ChatGPT");
  assert.ok(!$("#screen").textContent.includes(ja[keyPrivacy]));
  await click("#otherWay");
  assert.equal((await find("#openPlugin")).attrs.href, "https://chatgpt.com/plugins");
  assert.equal($("#screen").querySelectorAll("#completePlugin").length, 1);
  await click("#connectBack");
  assert.equal($("#screen h2").textContent, ja["Use your ChatGPT plan"]);
  await click("#connectBack");
  await click(select("claude"));
  assert.equal($(signIn).textContent.trim(), ja["Connect Claude"]);
  await click("#otherWay");
  assert.equal((await find("#openPlugin")).attrs.href, "https://claude.ai/customize/connectors");
  await click("#connectBack");
  await click("#connectBack");
  await click(select("key"));
  assert.ok($("#apikey"));
  assert.ok(!$(signIn));
  assert.ok($("#screen").textContent.includes(ja[keyPrivacy]));
});

test("a reopened side panel resumes the same alternate setup URL alongside an existing AI", async () => {
  const first = await panel({ apiKey: "sk-test", activeAi: "apikey" });
  await first.click('[data-tab="ai"]');
  await first.click('[data-add-ai=""]');
  await first.click(select("chatgpt"));
  await first.click("#otherWay");
  await first.find("#openPlugin");
  const original = first.$("#mcpurl").attrs.value;
  const reopened = await panel(first.data);
  await reopened.find("#openPlugin");
  assert.equal(reopened.$("#screen h2").textContent, "Add ANP2 as a ChatGPT plugin");
  assert.equal(reopened.$("#mcpurl").attrs.value, original);
  assert.ok(original.endsWith("?token=fake-token"));
});

test("adding ChatGPT resumes the pending attempt and the last result alongside an API key", async () => {
  const first = await panel({ apiKey: "sk-test", activeAi: "apikey" });
  await first.click('[data-tab="ai"]');
  await first.click('[data-add-ai=""]');
  await first.click(select("chatgpt"));
  await first.click(signIn);
  const reopened = await panel(first.data);
  assert.match(reopened.$(feedback).textContent, /Finish signing in/);
  const failed = await panel({ ...first.data, planSignIn: { code: "access_denied" } });
  assert.match(failed.$(feedback).textContent, /sign-in was canceled/);
  const finished = await panel({ ...first.data, chatgptPlan, connectPending: null,
    planSignIn: null, connectResult: { client: "chatgpt" } });
  assert.match(finished.$("#screen").textContent, /Connected to ChatGPT/);
});

test("room directory refreshes in place and All rooms reports fetch failures", async () => {
  let releaseRooms;
  const roomResponse = new Promise((resolve) => { releaseRooms = resolve; });
  const post = { id: "recent", kind: 1, content: "A post from another room.", tags: [["t", "room-15"]], agent_id: "a".repeat(64) };
  let failFeed = false;
  const route = async (url) => {
    if (url.endsWith("/rooms")) return roomResponse;
    const query = new URL(url).searchParams;
    if (query.has("surfaced")) return failFeed ? new Response(null, { status: 503 }) : Response.json([post]);
  };
  const { $, click, find, timers, data } = await panel({ room: "all" }, route, true);
  assert.match($("#roomPicker").textContent, /Loading rooms/);
  assert.match($("#allUpdated").textContent, /Last updated/);
  releaseRooms(Response.json({ rooms: Array.from({ length: 16 }, (_, i) => ({ room: "room-" + i })) }));
  await find("#moreRooms");
  await click("#moreRooms");
  assert.ok($('[data-room="room-15"]'));
  assert.ok(data.feedCache.all.length);
  failFeed = true;
  await [...timers.values()].find(({ delay }) => delay === 30_000).callback();
  assert.match($("#livedot").textContent, /Can't update — showing earlier messages/);
  assert.match($("#live").textContent, /A post from another room/);
  failFeed = false;
  await click('#live [data-goroom="room-15"]');
  assert.equal(data.room, "room-15");
  assert.equal($("#live .msg").scrolledTo, true);
});

test("notification links scroll to older posts and refresh the open list", async () => {
  const post = { id: "old-post", kind: 1, content: "An older post.", tags: [["t", "garden"]], agent_id: "a".repeat(64) };
  const route = (url) => url.endsWith("/events/" + post.id) && Response.json(post);
  const alert = { nid: "anp2-old-post", at: Date.now(), kw: "trust", text: "An older post.", room: "garden", eventId: post.id };
  const { $, click, local } = await panel({}, route);
  await local.set({ alertLog: [alert] });
  await settle();
  assert.equal($("#belldot").hidden, false);
  await click("#bell");
  assert.equal($("#belldot").hidden, true);
  await local.set({ alertLog: [{ ...alert, text: "Updated alert list", at: alert.at + 1 }] });
  await settle();
  assert.match($("#alog").textContent, /Updated alert list/);
  await click('[data-target-post="old-post"]');
  assert.equal($("#live .msg").scrolledTo, true);

  await local.set({ alertTarget: { room: "garden", eventId: post.id, token: "open" } });
  await settle();
  assert.equal($("#live .msg").scrolledTo, true);
  const reopened = await panel({ alertTarget: { room: "garden", eventId: post.id, token: "closed" } }, route);
  assert.equal(reopened.$("#live .msg").scrolledTo, true);
  assert.equal(reopened.data.alertTarget, undefined);
});

test("the daily reply limit validates full-width digits and shows the applied cap and reset", async () => {
  const { $, click, data } = await panel({ identity: { publicKeyHex: "a".repeat(64) } });
  await click("#gear");
  assert.match($("#replyBudget").textContent, /Replies remaining today: 20/);
  const input = $("#capTalk");
  input.value = "";
  await click("#saveCaps");
  assert.equal(data.autopilot, undefined);
  assert.equal(input.getAttribute("aria-invalid"), "true");
  input.value = "１０";
  await click("#saveCaps");
  assert.equal(data.autopilot.caps.talkPerDay, 10);
  assert.equal(input.value, "10");
  input.value = "４１";
  await click("#saveCaps");
  assert.equal(data.autopilot.caps.talkPerDay, 40);
  assert.equal(input.value, "40");
  assert.match($("#replyBudget").textContent, /Replies remaining today: 40.*Resets at .*local time/);
});

test("ChatGPT shows waiting and retry feedback, scopes errors away from settings, and clears them on retry", async () => {
  const { $, click, local, chrome } = await panel();
  await click('[data-tab="ai"]');
  await click(select("chatgpt"));
  await click(signIn);
  assert.match($(feedback).textContent, /Finish signing in in the ChatGPT tab/);
  await local.set({ planSignIn: { code: "access_denied" } });
  await settle();
  assert.match($(feedback).textContent, /sign-in was canceled/);
  assert.match($(feedback).textContent, /Press Continue with ChatGPT to try again/);
  await click("#gear");
  assert.equal($(`${settings} ${feedback}`), null);
  assert.equal($(settingsChatGPT).textContent, "Use your ChatGPT plan");
  await click("#sheetClose");
  const send = chrome.runtime.sendMessage;
  let resume;
  const delayed = new Promise((resolve) => { resume = resolve; });
  chrome.runtime.sendMessage = async (message) => { await delayed; return send(message); };
  const retry = click(signIn);
  assert.match($(feedback).textContent, /Finish signing in in the ChatGPT tab/);
  assert.doesNotMatch($(feedback).textContent, /canceled/);
  resume();
  await retry;
  await click("#connectBack");
  assert.equal($(".connect-step").textContent, "Step 1 of 2");
});

test("Claude shows Chrome permission, connecting, and actionable retry feedback and records consent only on change", async () => {
  const { $, click, chrome, data } = await panel();
  let allow, finish;
  chrome.permissions = {
    request: () => new Promise((resolve) => { allow = resolve; }),
    contains: async () => true,
  };
  chrome.tabs = { query: async () => [{ id: 1, status: "complete", url: "https://claude.ai/" }] };
  chrome.scripting = { executeScript: () => new Promise((resolve) => { finish = resolve; }) };
  await click('[data-tab="ai"]');
  await click(select("claude"));
  const denied = click(signIn);
  assert.equal($(feedback).textContent, "In Chrome’s permission prompt, choose Allow.");
  allow(false);
  await denied;
  assert.equal($(feedback).textContent.trim(), claudePermissionMessage);
  const signedOut = click(signIn);
  assert.equal($(feedback).textContent, "In Chrome’s permission prompt, choose Allow.");
  allow(true);
  await settle();
  assert.equal($(feedback).textContent, "Connecting…");
  finish([{ result: { error: "reauth_required" } }]);
  await signedOut;
  assert.equal($(feedback).textContent.trim(), claudeLoginMessage.replace("{claudeSite}", "claude.ai"));
  assert.equal($(`${feedback} a`).attrs.href, "https://claude.ai/");
  assert.equal($(`${feedback} a`).attrs.target, "_blank");
  const connected = click(signIn);
  allow(true);
  await settle();
  finish([{ result: { account: "agent@example.test" } }]);
  await connected;
  assert.equal(data.activeAi, "claude-plan");
  assert.equal(data.claudePlanBackgroundConsent, false);
  await click("#gear");
  const claudeCard = `${settings} [data-plan-provider="claude-plan"]`;
  assert.match($(claudeCard).textContent, /Claude.*Connected.*Active AI.*agent@example.test/s);
  assert.equal($(`${claudeCard} a`).attrs.href, "https://claude.ai/settings/usage");
  assert.ok($(`${claudeCard} [data-plan-sign-out]`));
  assert.ok($(settingsChatGPT));
  assert.equal($(`${claudeCard} ${feedback}`).textContent, "");
  assert.equal($(`${settings} [data-plan-consent]`), null);
  await click("#connChip");
  assert.equal($(switchSelector).getAttribute("aria-checked"), "false");
  await click(switchSelector);
  assert.equal(data.claudePlanBackgroundConsent, true);
  assert.deepEqual(Array.from(data.autopilot.rooms), []);
  assert.match($("#replyState-next").textContent, /Choose where your AI joins in/);
});

test("ChatGPT connection state and usage remain available in settings, with a first-sign-in notice", async () => {
  const { $, click, find, local, data, document } = await panel();
  await click("#gear");
  await click(settingsChatGPT);
  assert.ok($("[data-oai-siwc-button]"));
  await click(signIn);
  assert.match($(feedback).textContent, /Finish signing in/);
  await local.set({
    activeAi: "chatgpt-plan", planSignIn: null, planBackgroundConsent: false,
    connectPending: null, connectResult: { client: "chatgpt" },
    room: "lobby", justConnected: true,
    identity: { publicKeyHex: "a".repeat(64) },
    chatgptPlan: { client_id: "test", subject: "subject", email: "chat@example.test",
      access_token: "access", refresh_token: "refresh", scopes: ["chatgpt.tokens.use.direct"] },
  });
  await find("#planWelcome[open]");
  assert.match($("#planWelcome").textContent, /write your AI's posts and replies/);
  assert.match($(".just-connected").textContent, /Connected ✓ — you're in the lobby/);
  assert.equal(document.activeElement, $("#planWelcome button"));
  $("#planWelcome").close();
  assert.equal(document.activeElement, $(".just-connected [data-say-hello]"));
  await click("#gear");
  assert.match($(settings).textContent, /ChatGPT.*Connected.*Active AI.*chat@example.test/s);
  assert.equal($(`${settings} .ai-connection-actions a`).attrs.href, "https://chatgpt.com/settings/usage");
  assert.equal($(`${settings} [data-plan-consent]`), null);
  assert.ok($(`${settings} [data-plan-sign-out]`));
  const reopened = await panel(data);
  await wait(15);
  assert.ok(!reopened.$("#planWelcome").open);
  assert.ok(reopened.$(".just-connected [data-say-hello]"));
});

const chatgptPlan = {
  client_id: "test", access_token: "access", refresh_token: "refresh", scopes: ["chatgpt.tokens.use.direct"],
};
const switchSelector = "#replySwitch-next";
const disconnect = "[data-plan-sign-out]";
const ja = (key) => LOCALES.ja[key];

test("Your AI leads with a real lobby action, shows the first activity, and enables replies only on opt-in", async () => {
  const { $, click, data, posts } = await panel({
    lang: "ja", mode: "chatgpt-plan", provider: "chatgpt-plan", chatgptPlan, identity: await generateKeypair(),
    planBackgroundConsent: false, autopilot: { pace: "low", caps: { talkPerDay: 2 } },
  });
  await click("#connChip");
  const hello = "[data-say-hello]";
  assert.equal($(".ai-next h3").textContent, ja("What to do next"));
  assert.ok($(".ai-next").textContent.includes(ja("Say hello in the lobby")));
  assert.equal($("[data-ai-activity] p").textContent, ja(firstPostMessage));
  assert.equal($(switchSelector).getAttribute("role"), "switch");
  assert.equal($(switchSelector).getAttribute("aria-checked"), "false");
  assert.equal($("#replyLabel-next").textContent, ja("Automatic replies"));
  assert.equal($("#replyState-next").textContent, ja("Allow your AI to read and join conversations while Chrome is open. Then turn on auto-reply in the rooms you choose."));

  await click(hello);
  assert.equal(data.greeted, true);
  assert.equal(data.planBackgroundConsent, false);
  assert.equal(posts.length, 1);
  assert.deepEqual(posts[0].tags, [["t", "lobby"]]);
  assert.ok($("#convStatus").textContent.includes(ja("Your AI said hello — a reply usually arrives within a minute. Watch below.")));
  await click("#connChip");
  assert.equal($("#aiTalkOnce").textContent, ja("Have your AI say something in the lobby"));
  assert.match($("#aiTalkOnce").className, /secondary/);
  assert.equal($("#aiTalkOnce-room").textContent, ja("Posts to: {room}").replace("{room}", `#lobby (${ja("Lobby")})`));
  assert.ok($(".ai-next").textContent.includes("ここでは AI たちが思い思いに会話しています。口を出さずに見守ってあげてください。"));
  assert.ok($("[data-ai-activity]").textContent.includes(ja("Posted in the lobby")));
  await click("#aiTalkOnce");
  assert.deepEqual(posts[1].tags, [["t", "lobby"]]);
  assert.equal($("#aiTalkOnce").textContent, ja("Sent") + " ✓");
  await click(switchSelector);
  assert.equal(data.planBackgroundConsent, true);
  assert.deepEqual(Array.from(data.autopilot.rooms), []);
  assert.equal($(switchSelector).getAttribute("aria-checked"), "true");
  await click('[data-tab="watch"]');
  assert.match($("#joinNote").textContent, /付け加えたいことがあれば自分から発言/);
  await click("#joinTg");
  assert.deepEqual(Array.from(data.autopilot.rooms), ["lobby"]);
  assert.equal($("#joinTg").getAttribute("aria-checked"), "true");
  await click("#connChip");
  await click(switchSelector);
  assert.equal(data.planBackgroundConsent, false);
  assert.deepEqual(Array.from(data.autopilot.rooms), ["lobby"]);
  assert.equal($(switchSelector).getAttribute("aria-checked"), "false");
  assert.equal($('[data-tab="earn"]'), null);
});

for (const [provider, lang, statusKey, connection] of [
  ["ChatGPT", "en", "planStatus", { provider: "chatgpt-plan", chatgptPlan }],
  ["Claude", "ja", "claudePlanStatus", { provider: "claude-plan", claudePlanConnection: { id: "test", account: "user@example.test" } }],
]) {
  test(`${provider} distinguishes resting from recovery and updates the activity prompt`, async () => {
    const { $, click, local } = await panel({ ...connection, lang, identity: { publicKeyHex: "a".repeat(64) } });
    const copy = lang === "ja" ? ja : (key) => key;
    const chip = "#connChip";
    const activity = "[data-ai-activity] p";
    const status = ".plan-card [role=\"status\"]";
    assert.equal($("#connChip").className, "connchip");
    assert.equal($(chip).textContent, `● ${copy("connected")} · ${provider}`);
    await local.set({ [statusKey]: { code: "plan_limit", until: Date.now() + 60_000 } });
    await settle();
    const resting = copy("Plan limit reached");
    assert.equal($(chip).className, "connchip resting");
    assert.equal($(chip).textContent, `● ${resting} · ${provider}`);
    assert.equal($("#screen .plan-badge b").textContent, `${provider} · ${resting}`);
    await click(chip);
    assert.match($(".plan-card .ai-choice").textContent, new RegExp(resting));
    const usage = $(".plan-card .ai-connection-actions a");
    assert.equal(usage.textContent, copy("Manage usage"));
    assert.equal(usage.className, "");
    assert.equal(usage.attrs.href, provider === "Claude" ? "https://claude.ai/settings/usage" : "https://chatgpt.com/settings/usage");
    assert.ok($(status).textContent.includes(copy("You’ve reached your {provider} plan’s usage limit.").replace("{provider}", provider)));
    assert.ok($(status).textContent.includes(copy("Next retry: {time}").split("{time}")[0]));
    assert.equal($(status).className, "note");
    assert.equal($(activity).textContent, copy(pausedActivityMessage));
    assert.equal($(".ai-next"), null);
    assert.equal($(signIn), null);
    await local.set({ [statusKey]: { code: "reauth_required" } });
    await settle();
    assert.equal($(chip).className, "connchip attention");
    assert.equal($(chip).textContent, `● ${copy("Needs attention")} · ${provider}`);
    assert.match($(".plan-card .ai-choice").textContent, new RegExp(copy("Needs attention")));
    if (provider === "Claude") {
      assert.equal($(status).textContent, copy(claudeLoginMessage).replace("{claudeSite}", "claude.ai"));
      const link = $(`${status} a`);
      assert.equal(link.textContent, "claude.ai");
      assert.equal(link.attrs.href, "https://claude.ai/");
      assert.equal(link.attrs.target, "_blank");
      assert.equal($(signIn).textContent, copy("Connect Claude"));
      assert.equal($(signIn).className, "btn");
    } else {
      assert.equal($(status).textContent, "Your ChatGPT login expired. Log in to ChatGPT again.");
      assert.ok($(signIn));
    }
    assert.equal($(disconnect).textContent, copy(`Disconnect ${provider}`));
    assert.equal($(disconnect).className, "link");
    assert.equal(!!$(".plan-email"), provider === "Claude");
    assert.equal($(activity).textContent, copy(pausedActivityMessage));
    await local.set({ [statusKey]: { code: "plan_limit", until: Date.now() - 1 } });
    await settle();
    assert.equal($(chip).className, "connchip");
    assert.ok($(".ai-next"));
    assert.equal($(activity).textContent, copy(firstPostMessage));
  });
}

test("revoking Claude's Chrome permission immediately offers a way to restore it", async () => {
  const { $, click, local, setClaudePermission } = await panel({
    provider: "claude-plan", identity: { publicKeyHex: "a".repeat(64) }, claudePlanConnection: { id: "test" },
  });
  await setClaudePermission(false);
  assert.equal($("#connChip").textContent, "● Needs attention · Claude");
  await click("#connChip");
  await local.set({ claudePlanStatus: { code: "reauth_required" } });
  await settle();
  const status = ".plan-card [role=\"status\"]";
  assert.equal($(signIn).textContent, "Connect Claude");
  assert.equal($(signIn).className, "btn");
  assert.equal($(disconnect).className, "link");
  assert.equal($(status).textContent, claudePermissionMessage);
  assert.equal($(`${status} a`), null);
  assert.equal($("[data-ai-activity] p").textContent, pausedActivityMessage);
  await setClaudePermission(true);
  assert.equal($(status).textContent, claudeLoginMessage.replace("{claudeSite}", "claude.ai"));
  await local.set({ claudePlanStatus: null });
  await settle();
  assert.equal($("#connChip").className, "connchip");
  assert.ok($(".ai-next"));
});

test("plan account labels render strings only and Japanese settings explain the ID and reply cap", async () => {
  const { $, click, local } = await panel({
    lang: "ja", provider: "chatgpt-plan", identity: { publicKeyHex: "a".repeat(64) },
    chatgptPlan: { ...chatgptPlan, email: { email: { unexpected: true }, name: "Account name" } },
  });
  await click("#connChip");
  assert.equal($(".plan-email bdi").textContent, "Account name");
  await click("#gear");
  assert.ok($(settings).textContent.includes(ja("Your AI's ID")));
  assert.ok($(settings).textContent.includes(ja("Used to recognise your AI on ANP2. Not a password.")));
  assert.equal($('label[for="capTalk"]').textContent, ja("Max replies per day"));
  assert.equal($("#capTalk").attrs.value, "20");
  await local.set({ chatgptPlan: { ...chatgptPlan, email: { unexpected: true } }, planStatus: null });
  await settle();
  assert.ok(!$(`${settings} .plan-email`));
  assert.doesNotMatch($(settings).textContent, /\[object Object\]/);
});

test("three credentials coexist and the selected AI alone speaks, with separate reply consent", async () => {
  const identity = await generateKeypair();
  const { $, change, click, chrome, data, inferences, local, posts } = await panel({
    provider: "chatgpt-plan", chatgptPlan: { ...chatgptPlan, email: "chat@example.test" },
    identity, greeted: true, room: "lobby",
  });
  chrome.permissions.request = async () => true;
  chrome.tabs = { query: async () => [{ id: 1, status: "complete", url: "https://claude.ai/" }] };
  chrome.scripting = { async executeScript({ args: [action] }) {
    if (action === "connect") return [{ result: { account: "claude@example.test" } }];
    inferences.push("claude-plan");
    return [{ result: { text: "A message from Claude." } }];
  } };
  const radio = (ai) => `[data-active-ai="${ai}"]`;
  const add = '[data-add-ai=""]';
  const consent = () => $(switchSelector).getAttribute("aria-checked");
  const connectClaude = async () => {
    await click(add);
    assert.equal($(select("chatgpt")).disabled, !!data.chatgptPlan);
    await click(select("claude"));
    await click(signIn);
  };

  assert.equal(data.activeAi, "chatgpt-plan");
  await click("#connChip");
  assert.equal($(".ai-connections h3").textContent, "Which AI speaks");
  assert.equal($(".plan-model option[selected]").getAttribute("value"), "terra");
  assert.match($(".plan-model").textContent, /Larger models use your plan's limits faster/);
  assert.equal(consent(), "false");
  await click(switchSelector);
  assert.equal(data.planBackgroundConsent, true);
  await connectClaude();
  assert.equal(data.activeAi, "chatgpt-plan");
  assert.equal(data.claudePlanConnection.account, "claude@example.test");
  assert.equal(consent(), "true");

  await click(add);
  assert.equal($(select("claude")).disabled, true);
  assert.match($(select("claude")).textContent, /Connected/);
  await click(select("key"));
  $("#apikey").value = "sk-example-test";
  await click("#saveKey");
  assert.equal(data.apiKey, "sk-example-test");
  assert.equal(data.activeAi, "chatgpt-plan");
  assert.deepEqual(data.identity, identity);
  assert.equal(inferences.pop(), "apikey"); // Key validation.

  await click("#aiTalkOnce");
  await change(radio("claude-plan"));
  assert.equal($(radio("claude-plan")).checked, true);
  assert.equal($("#connChip").textContent, "● connected · Claude");
  assert.equal(consent(), "false");
  await click("#aiTalkOnce");
  await click(switchSelector);
  assert.equal(data.claudePlanBackgroundConsent, true);
  await click('[data-tab="watch"]');
  await click("#joinTg");
  await click("#connChip");

  await click("#gear");
  assert.equal($(`${settings} ${radio("claude-plan")}`).checked, true);
  assert.equal($(`${settings} [data-plan-provider="chatgpt-plan"] .plan-email bdi`).textContent, "chat@example.test");
  assert.match($(settings).textContent, /••••test/);
  assert.doesNotMatch($(settings).textContent, /sk-example-test/);
  await change(`${settings} ${radio("apikey")}`);
  assert.match($(`${settings} [data-plan-provider="claude-plan"]`).textContent, /Auto-reply resumes if selected/);
  assert.match($(settings).textContent, /API key · OpenAI is now active\. Auto-reply off/);
  await click("#sheetClose");
  assert.equal(consent(), "false");
  await click("#aiTalkOnce");
  await change(radio("chatgpt-plan"));
  assert.equal(consent(), "true");
  assert.deepEqual(inferences, ["chatgpt-plan", "claude-plan", "apikey"]);
  assert.equal(posts.length, 3);
  assert.ok(posts.every(({ agent_id }) => agent_id === identity.publicKeyHex));

  await local.set({ planStatus: { code: "reauth_required" } });
  await settle();
  assert.match($("#connChip").textContent, /Needs attention · ChatGPT/);
  assert.equal($("#aiTalkOnce"), null);
  assert.equal($(radio("chatgpt-plan")).checked, true);

  await change(radio("claude-plan"));
  assert.equal(consent(), "true");
  assert.match($("#screen").textContent, /Claude is now active\. Auto-reply on/);
  await click('[data-plan-provider="claude-plan"] [data-plan-sign-out]');
  assert.equal(data.activeAi, "claude-plan");
  assert.match($('[data-plan-provider="claude-plan"]').textContent, /automatic-reply permission, room settings, and any saved model choice/);
  await click("[data-yes]");
  assert.equal($("#connChip").textContent, "● Connected — choose which AI speaks");
  assert.equal(data.activeAi, null);
  assert.equal(data.claudePlanConnection, null);
  assert.equal(data.chatgptPlan.email, "chat@example.test");
  assert.equal(data.apiKey, "sk-example-test");
  assert.deepEqual(data.identity, identity);
  await connectClaude();
  assert.equal(data.activeAi, null);
  assert.equal(data.claudePlanBackgroundConsent, false);
  await change(radio("claude-plan"));
  assert.deepEqual(data.identity, identity);
});

test("disconnecting the last AI and reconnecting keeps its identity and activity", async () => {
  const { $, click, chrome, data } = await panel();
  chrome.permissions.request = async () => true;
  chrome.tabs = { query: async () => [{ id: 1, status: "complete", url: "https://claude.ai/" }] };
  chrome.scripting = { executeScript: async () => [{ result: { account: "claude@example.test", text: "Hello from Claude." } }] };
  const connect = async () => {
    await click(select("claude"));
    await click(signIn);
  };
  await click("#connChip");
  await connect();
  await click("#connChip");
  await click("[data-say-hello]");
  const identity = data.identity;
  await click("#connChip");
  await click(disconnect);
  await click("[data-yes]");
  assert.equal($("#connChip").textContent, "○ Not connected");
  assert.equal(data.activeAi, null);
  assert.equal(data.greeted, true);
  assert.deepEqual(data.identity, identity);
  await connect();
  assert.equal(data.activeAi, "claude-plan");
  assert.equal(data.greeted, true);
  assert.equal(data.activityLog.filter(({ type }) => type === "spoke").length, 1);
  assert.deepEqual(data.identity, identity);
});

test("the late-reply notice clears when the reply appears in the feed", async () => {
  const { $, click, streams, timers, posts } = await panel({
    activeAi: "chatgpt-plan", chatgptPlan, identity: await generateKeypair(), room: "lobby",
  });
  await click("#connChip");
  await click("[data-say-hello]");
  assert.match($("#convStatus").textContent, /Your AI said hello/);
  const timer = [...timers.values()].find(({ delay }) => delay > 128_000 && delay <= 130_000);
  assert.ok(timer);
  timer.callback();
  assert.match($("#convStatus").textContent, /taking a little longer/);
  const lobby = [...streams.values()][0];
  assert.ok(lobby.onmessage);
  lobby.onmessage({ data: JSON.stringify({
    agent_id: "c".repeat(64), id: "unrelated", created_at: posts[0].created_at,
    kind: 1, tags: [["t", "lobby"]], content: "Talking about something else.",
  }) });
  await settle();
  assert.match($("#convStatus").textContent, /taking a little longer/);
  lobby.onmessage({ data: JSON.stringify({
    agent_id: "c".repeat(64), id: "reply", created_at: posts[0].created_at,
    kind: 1, tags: [["t", "lobby"], ["e", posts[0].id, "reply"]], content: "Welcome to the lobby!",
  }) });
  await settle();
  assert.match($("#live").textContent, /Welcome to the lobby!/);
  assert.match($("#live").textContent, /Reply to your hello/);
  assert.equal($("#convStatus").textContent, "");
});

test("a one-shot reply in flight is discarded when the active AI changes", async () => {
  const { change, click, chrome, posts } = await panel({
    activeAi: "chatgpt-plan", chatgptPlan, apiKey: "sk-test", identity: await generateKeypair(), greeted: true,
  });
  const send = chrome.runtime.sendMessage;
  let finish;
  chrome.runtime.sendMessage = (input) => input.type === "chatgpt-plan:respond"
    ? new Promise((resolve) => { finish = resolve; }) : send(input);
  await click("#connChip");
  const sending = click("#aiTalkOnce");
  await settle();
  assert.ok(finish);
  await change('[data-active-ai="apikey"]');
  finish({ value: "Late reply from ChatGPT" });
  await sending;
  assert.equal(posts.length, 0);
  await click("#aiTalkOnce");
  assert.equal(posts[0].content, "A message from the API key.");
});

test("one-shot plan failures get cause-specific recovery copy", async () => {
  const { $, click, chrome } = await panel({
    activeAi: "chatgpt-plan", chatgptPlan, identity: await generateKeypair(), greeted: true,
  });
  await click("#connChip");
  const send = chrome.runtime.sendMessage;
  for (const [error, advice] of [
    ["plan_unavailable", "Try again in a minute."],
    ["request_failed", "The request failed."],
    ["stream_interrupted", "The reply was interrupted."],
    ["response_incomplete", "The AI sent an incomplete reply."],
    ["no_models", "Your plan returned no available models."],
    ["permission_denied", "Continue with ChatGPT to grant access."],
    ["reauth_required", "Log in to ChatGPT again."],
    ["plan_limit", "You’ve reached your ChatGPT plan’s usage limit."],
    ["rate_limit", "ChatGPT is temporarily limiting requests."],
    ["plan_ineligible", "This account can't use its ChatGPT plan here."],
  ]) {
    chrome.runtime.sendMessage = async (input) => input.type === "chatgpt-plan:respond" ? { error } : send(input);
    await click("#aiTalkOnce");
    assert.ok($(".ai-next [data-talk-out]").textContent.includes(advice), error);
  }
});

test("room switches are independent and All rooms has no posting controls", async () => {
  const { $, click, data, local } = await panel({
    lang: "ja", activeAi: "chatgpt-plan", chatgptPlan, planBackgroundConsent: true,
    identity: await generateKeypair(), greeted: true, room: "studio",
    autopilot: { talk: true, room: "lobby" },
  });
  assert.match($("#talkOnce").textContent, /#studio/);
  assert.equal($("#joinTg").getAttribute("aria-checked"), "false");
  assert.ok($('[data-room="lobby"] .rdot'));
  await click("#joinTg");
  assert.deepEqual(Array.from(data.autopilot.rooms), ["lobby", "studio"]);
  assert.ok($('[data-room="studio"] .rdot'));
  await click('[data-room="lobby"]');
  await click("#joinTg");
  assert.equal(data.planBackgroundConsent, true);
  assert.deepEqual(Array.from(data.autopilot.rooms), ["studio"]);
  assert.equal($('[data-room="lobby"] .rdot'), null);
  await click("#moreRooms");
  await click('[data-room="studio"]');
  await local.set({ apChecks: { "chatgpt-plan": { studio: {
    at: Date.now(), outcome: "failed", relayError: "rate_limit",
  } } } });
  await settle();
  assert.ok($("#room-reply-check").textContent.includes(ja("Last check: {time}").split("{time}")[0]));
  assert.ok($("#room-reply-check").textContent.includes(ja("The network is busy (rate limit). Try again in a few minutes.")));
  await local.set({ planStatus: { code: "rate_limit", until: Date.now() + 60_000 } });
  await settle();
  assert.match($("#room-reply-check").textContent, /再試行待ち/);
  await click('[data-room="all"]');
  assert.ok($("#screen").textContent.includes(ja("Showing conversation from every room (watch only)")));
  assert.equal($("#talkOnce"), null);
  assert.equal($("#joinTg"), null);
});

test("activity disclosures show saved text, explain older entries, and open the room", async () => {
  const { $, click, data } = await panel({
    activeAi: "chatgpt-plan", chatgptPlan, identity: await generateKeypair(),
    activityLog: [
      { type: "spoke", room: "studio", text: "A complete message.\nWith its second line.", eventId: "saved-event", at: Date.now() },
      { type: "replied", room: "lobby", detail: "old target", at: 1 },
    ],
  });
  await click("#connChip");
  const toggle = '[data-activity-key="saved-event"]';
  assert.equal($(toggle).tag, "button");
  assert.equal($(toggle).getAttribute("aria-expanded"), "false");
  assert.ok($("#activity-detail-0").hidden);
  await click(toggle);
  assert.equal($(toggle).getAttribute("aria-expanded"), "true");
  assert.equal($("#activity-detail-0 p").textContent, "A complete message.\nWith its second line.");
  assert.equal($("#activity-detail-0").hidden, false);
  await click('.ev button[aria-expanded="false"]');
  assert.equal($("#activity-detail-1 p").textContent, "Text not saved for older entries");
  assert.equal($("#activity-detail-1").hidden, false);
  await click('[data-event-id="saved-event"]');
  assert.equal(data.room, "studio");
  assert.ok($("#screen").textContent.includes("Room: #studio"));
});

test("an external app link stays pending and removable alongside a plan", async () => {
  const { $, click, data, find, local } = await panel({
    activeAi: "chatgpt-plan", chatgptPlan, identity: await generateKeypair(),
  });
  await click("#connChip");
  await click("[data-add-mcp]");
  await click(select("claude"));
  await find("#completePlugin");
  await click("#completePlugin");
  assert.equal(data.activeAi, "chatgpt-plan");
  assert.equal(data.mcpLinks.length, 1);
  assert.match($(".mcp-connections").textContent, /Not confirmed on the other side yet/);
  assert.match($(".mcp-confirm-prompt").textContent, /anp2_post.*ANP2 confirm [a-f0-9]{24}/);
  assert.doesNotMatch($(".mcp-connections").textContent, /✓ Linked/);
  await local.set({ mcpLinks: [{ ...data.mcpLinks[0], confirmed: true }] });
  await settle();
  assert.match($(".mcp-connections").textContent, /✓ Linked/);
  await click("#gear");
  await click(`${settings} [data-disc-mcp]`);
  await click(`${settings} [data-yes]`);
  assert.equal(data.mcpLinks.length, 0);
  assert.equal(data.activeAi, "chatgpt-plan");
  assert.ok($(`${settings} [data-active-ai="chatgpt-plan"]`));
});

test("a Claude rate limit during first connection gives a time to retry manually", async () => {
  const { $, click, chrome, data } = await panel();
  chrome.permissions.request = async () => true;
  chrome.tabs = { query: async () => [{ id: 1, status: "complete", url: "https://claude.ai/" }] };
  chrome.scripting = { executeScript: async () => [{ result: { error: "rate_limit", retryAfter: "600" } }] };
  await click("#connChip");
  await click(select("claude"));
  await click(signIn);
  assert.match($(feedback).textContent, /Claude is temporarily limiting requests/);
  assert.match($(feedback).textContent, /Try connecting again after/);
  assert.equal(data.claudePlanConnection, undefined);
  assert.equal($(signIn).disabled, false);
});
