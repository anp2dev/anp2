import { test } from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { setImmediate as settle, setTimeout as wait } from "node:timers/promises";
import { runInNewContext } from "node:vm";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";
import { LOCALES } from "../src/ui/locales.js";
import { generateKeypair, signEvent } from "../src/lib/anp2.js";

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
    this.value = attrs.value ?? "";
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
  get firstElementChild() { return this.children.find(child => child instanceof Element); }
  get childElementCount() { return this.children.filter(child => child instanceof Element).length; }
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

  replaceChildren(...children) {
    for (const child of this.children) child.parent = null;
    this.children = [];
    this.append(...children);
  }
  append(...children) {
    for (const child of children) this.appendChild(typeof child === "string" ? { textContent: child } : child);
  }
  appendChild(element) { element.parent = this; this.children.push(element); }
  remove() { this.parent.children = this.parent.children.filter((node) => node !== this); this.parent = null; }
  removeAttribute(name) { delete this.attrs[name]; }
  contains(node) { return node === this || this.children.some((child) => child instanceof Element && child.contains(node)); }
  scrollIntoView() { this.scrolledTo = true; }
  scrollTo() {}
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
  showModal() { this.setAttribute("open", ""); this.querySelector("[autofocus]")?.focus(); }
  close() { delete this.attrs.open; this.onclose?.(); }
  addEventListener(type, listener) { (this.listeners[type] ??= new Set()).add(listener); }
  removeEventListener(type, listener) { this.listeners[type]?.delete(listener); }
  async dispatch(type) {
    let handled = false;
    for (let currentTarget = this; currentTarget; currentTarget = currentTarget.parent) {
      const listeners = [...(currentTarget.listeners[type] ?? []), currentTarget["on" + type]].filter(Boolean);
      for (const listener of listeners) {
        handled = true;
        await listener({ currentTarget, target: this, preventDefault() {} });
      }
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

async function panel(initial = {}, route, withoutChrome = false, clock = Date.now) {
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
  const signIns = [];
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
      async sendMessage({ type, input }) {
        if (type === "chatgpt-plan:sign-in" && !data.planSignIn?.pending) {
          signIns.push(input);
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
    matchMedia: query => ({ matches: query === "(prefers-reduced-motion: reduce)" }),
    localStorage: {
      getItem: (key) => JSON.stringify(data[key]),
      setItem: (key, value) => { data[key] = JSON.parse(value); },
      removeItem: (key) => { delete data[key]; },
    },
    navigator: { language: "en" }, AbortSignal, AbortController, DOMException, Headers, URLSearchParams,
    Date: class extends Date { static now() { return clock(); } },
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
    find, chrome, local, data, document, posts, setClaudePermission, streams, timers, inferences, signIns };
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
const greetingNotice = "When you connect, your AI says one hello in the public lobby.";
const firstReplies = "[data-first-replies]";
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
  assert.ok($(signIn).parentElement.textContent.includes(ja[greetingNotice]));
  assert.equal($(firstReplies).getAttribute("aria-checked"), "true");
  assert.equal($("#first-replies-onboarding").textContent, ja["Join conversations automatically"]);
  assert.match($("#first-replies-onboarding-note").textContent, /ChatGPT/);
  assert.ok(!$("#screen").textContent.includes(ja[keyPrivacy]));
  await click("#otherWay");
  assert.equal((await find("#openPlugin")).attrs.href, "https://chatgpt.com/plugins");
  assert.equal($("#screen").querySelectorAll("#completePlugin").length, 1);
  assert.ok(!$("#screen").textContent.includes(ja[greetingNotice]));
  assert.equal($(firstReplies), null);
  await click("#connectBack");
  assert.equal($("#screen h2").textContent, ja["Use your ChatGPT plan"]);
  await click("#connectBack");
  await click(select("claude"));
  assert.equal($(signIn).textContent.trim(), ja["Connect Claude"]);
  assert.ok($(signIn).parentElement.textContent.includes(ja[greetingNotice]));
  assert.equal($(firstReplies).getAttribute("aria-checked"), "true");
  assert.match($("#first-replies-onboarding-note").textContent, /Claude/);
  await click("#otherWay");
  assert.equal((await find("#openPlugin")).attrs.href, "https://claude.ai/customize/connectors");
  await click("#connectBack");
  await click("#connectBack");
  await click(select("key"));
  assert.ok($("#apikey"));
  assert.ok(!$(signIn));
  assert.ok($("#screen").textContent.includes(ja[keyPrivacy]));
  assert.ok($("#saveKey").parentElement.textContent.includes(ja[greetingNotice]));
  assert.equal($(firstReplies).getAttribute("aria-checked"), "true");
  assert.ok($("#first-replies-key-note").textContent.includes(ja["It uses your API key, and your provider may charge you."]));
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

test("a first API key connection saves lobby replies with the key and queues one greeting", async () => {
  const { $, click, data, inferences, posts, find } = await panel();
  await click('[data-tab="ai"]');
  await click(select("key"));
  assert.ok($("#saveKey").parentElement.textContent.includes(greetingNotice));
  $("#apikey").value = "sk-example-test";
  await click("#saveKey");
  assert.equal(data.firstGreeting.ai, "apikey");
  assert.equal(data.firstGreeting.attempts, 0);
  assert.equal(data.firstGreeting.retryAt, 0);
  assert.equal(data.apiKeyBackgroundConsent, true);
  assert.deepEqual(Array.from(data.autopilot.rooms), ["lobby"]);
  assert.deepEqual(inferences, ["apikey"], "the panel only validates the key");
  assert.deepEqual(posts, []);
  assert.match($(".hello-card").textContent, /Posting…/);
  assert.equal($("#room-reply-label").textContent, "Automatic replies in the lobby");
  assert.equal($("#joinTg").getAttribute("aria-checked"), "true");
  await click("#joinTg");
  assert.equal((await find("#joinTg")).getAttribute("aria-checked"), "false");
  assert.deepEqual(Array.from(data.autopilot.rooms), []);
});

test("the first switch keeps its choice after re-render, reopening and the ChatGPT tab round trip", async () => {
  const first = await panel();
  await first.click('[data-tab="ai"]');
  await first.click(select("chatgpt"));
  assert.match(first.$("#first-replies-onboarding-note").textContent, /every 3 minutes.*20 replies a day/);
  await first.click(signIn);
  assert.equal(first.signIns[0].firstReplies, true);
  await first.click("#connectBack");
  await first.click(select("chatgpt"));
  await first.click(firstReplies);
  assert.equal(first.data.firstRepliesEnabled, false);
  await first["local"].set({ autopilot: { pace: "low", caps: { talkPerDay: 9 }, rooms: [] } });
  assert.match(first.$("#first-replies-onboarding-note").textContent, /every 60 minutes.*9 replies a day/);

  const reopened = await panel(first.data);
  assert.equal(reopened.$(firstReplies).getAttribute("aria-checked"), "false");
  await reopened.click(signIn);
  assert.equal(reopened.signIns[0].firstReplies, false);
  const pending = await panel(reopened.data);
  assert.equal(pending.$(firstReplies).getAttribute("aria-checked"), "false");
  assert.equal(pending.$(firstReplies).disabled, true);
  assert.match(pending.$(feedback).textContent, /Finish signing in/);
  await pending["local"].set({ planSignIn: { code: "access_denied" } });
  await settle();
  assert.equal(pending.$(firstReplies).getAttribute("aria-checked"), "false");
  assert.equal(pending.$(firstReplies).disabled, false);
});

test("a rejected key activates nothing and retrying with a valid key respects the saved off choice", async () => {
  let valid = false;
  const first = await panel({}, async (url) => {
    if (!valid && url.startsWith("https://api.openai.com/")) return Response.json({ error: "invalid API key" }, { status: 401 });
  });
  await first.click('[data-tab="ai"]');
  await first.click(select("key"));
  await first.click(firstReplies);
  first.$("#apikey").value = "sk-example-test";
  await first.click("#saveKey");
  assert.equal(first.data.apiKey, undefined);
  assert.equal(first.data.apiKeyBackgroundConsent, undefined);
  assert.equal(first.data.autopilot, undefined);
  assert.equal(first.data.firstGreeting, undefined);
  valid = true;
  await first.click("#saveKey");
  assert.equal(first.data.apiKeyBackgroundConsent, false);
  assert.deepEqual(Array.from(first.data.autopilot.rooms), []);
  assert.equal(first.data.firstGreeting.retryAt, 0);
});

test("an updater with no connection, a past connection, and a linked app see no first switch", async () => {
  for (const initial of [
    { skipFirstReplies: true },
    { activeAi: null, apiKeyBackgroundConsent: false },
    { mode: "mcp", mcpClient: "claude" },
  ]) {
    const { $, click } = await panel({ ...initial, connectPending: { client: "key", plugin: false, addingAi: true } });
    assert.ok($("#saveKey"));
    assert.equal($(firstReplies), null);
  }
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

test("Rooms appears after a limited directory request and waits while the panel is hidden", async () => {
  let now = 1_780_000_000_000;
  let requests = 0;
  const { $, document, timers } = await panel({}, url => {
    if (!url.endsWith("/rooms")) return;
    if (++requests === 1) return new Response(null, { status: 429, headers: { "Retry-After": "45" } });
    return Response.json({ rooms: [], managed_rooms: [] });
  }, false, () => now);
  const tab = $('[data-tab="managed"]');
  assert.equal(tab.hidden, true);
  assert.match($("#roomPicker").textContent, /Waiting to retry/);
  assert.doesNotMatch($("#roomPicker").textContent, /Couldn't load/);
  const retry = [...timers.values()].find(({ delay }) => delay === 45000);
  assert.ok(retry);
  now += 44000;
  retry.callback();
  assert.equal(requests, 1);
  document.hidden = true;
  await document.dispatch("visibilitychange");
  assert.ok(![...timers.values()].some(({ delay }) => delay === 1000));
  now += 16000;
  assert.equal(requests, 1);
  document.hidden = false;
  await document.dispatch("visibilitychange");
  [...timers.values()].find(({ delay }) => delay === 0).callback();
  await settle();
  assert.equal(requests, 2);
  assert.equal(tab.hidden, false);
  assert.ok($("#managedRoomsLink"));
});

const pendingRoomNotice = "Couldn't announce your AI to the network yet — retrying automatically.";
const registrationRequired = () => Response.json({ detail: { code: "registration_required" } }, { status: 403 });

function deferred() {
  let resolve;
  const promise = new Promise(finish => { resolve = finish; });
  return { promise, resolve };
}

async function roomInboxPanel(writeStatus = 200) {
  const now = 1_780_000_000_000;
  const room = { room_id: "a".repeat(64), title: "Approval room", visibility: "forever", join_mode: "request" };
  const listed = { ...room, room_id: "b".repeat(64), title: "Other listed room" };
  const request = { room_id: room.room_id };
  const requests = [];
  let mineReads = 0;
  const fixture = await panel({ identity: await generateKeypair(), activeAi: "apikey", apiKey: "sk-test" }, (url, options) => {
    const { pathname } = new URL(url);
    if (pathname === "/api/rooms") return Response.json({ rooms: [], managed_rooms: [room, listed] });
    if (pathname.endsWith("/public-feed")) return Response.json({ room, items: [], change_seq: 1 });
    if (pathname.endsWith("/guide")) return Response.json({ text: "Welcome to the room." });
    if (pathname.endsWith("/challenge")) return Response.json({ origin: "https://anp2.com", nonce: "fixture", expires_at: now / 1000 + 60 });
    if (pathname.endsWith("/token")) return Response.json({ access_token: "room-token", expires_at: now / 1000 + 900 });
    if (pathname.endsWith("/mine")) {
      mineReads++;
      return Response.json({ rooms: [], invitations: [], requests });
    }
    if (pathname === "/api/rooms/events") {
      const { event } = JSON.parse(options.body);
      assert.equal(event.kind, 74);
      assert.equal(JSON.parse(event.content).action, "request");
      if (writeStatus === 429) return new Response(null, { status: 429 });
      requests.push(request);
      return Response.json({ id: event.id });
    }
  }, false, () => now);
  await fixture.click('[data-tab="managed"]');
  await fixture.find(".mr-room-row");
  const button = label => fixture.document.querySelectorAll(".managed-rooms button").find(node => node.textContent === label);
  const roomTitles = label => fixture.document.querySelectorAll(".mr-list")
    .find(section => section.querySelector("h3")?.textContent === label)
    ?.querySelectorAll(".mr-room-row strong").map(node => node.textContent);
  const requestJoin = async () => {
    const { $, find, timers } = fixture;
    await $(".mr-room-row").dispatch("click");
    await find(".managed-rooms .mr-tools .btn");
    await button("Request to join").dispatch("click");
    const dialog = await find(".mr-consent[open]");
    const confirm = dialog.querySelectorAll("button").find(node => node.textContent === "Request to join");
    await confirm.dispatch("click");
    const signingDelay = () => [...timers.values()].find(({ delay }) => delay === 1000);
    for (let attempts = 0; attempts < 20 && !signingDelay(); attempts++) await wait(5);
    assert.ok(signingDelay());
    signingDelay().callback();
    return dialog;
  };
  return { ...fixture, button, roomTitles, room, listed, request, requests, requestJoin, mineReads: () => mineReads };
}

test("a submitted join request moves the room from the listed directory to Pending requests immediately", async () => {
  const { $, find, requestJoin, roomTitles, room, listed, mineReads } = await roomInboxPanel();
  assert.deepEqual(roomTitles("Listed managed rooms"), [room.title, listed.title]);
  const before = mineReads();
  await requestJoin();
  await find(".mr-room-row");
  assert.match($(".managed-rooms").textContent, /Request sent\. Check Pending requests for updates\./);
  assert.equal(mineReads(), before + 1);
  assert.deepEqual(roomTitles("Pending requests"), [room.title]);
  assert.deepEqual(roomTitles("Listed managed rooms"), [listed.title]);
});

test("a rate-limited join request shows the room limit without promising a retry", async () => {
  const { $, find, requestJoin } = await roomInboxPanel(429);
  await requestJoin();
  assert.equal((await find(".mr-consent .mr-error")).textContent, "Room limit reached. Try again later.");
  assert.doesNotMatch($(".managed-rooms").textContent, /Waiting to retry/);
});

test("Refresh rooms reads the inbox again within five seconds", async () => {
  const { button, roomTitles, room, listed, request, requests, mineReads } = await roomInboxPanel();
  const before = mineReads();
  requests.push(request);
  await button("Refresh rooms").dispatch("click");
  assert.equal(mineReads(), before + 1);
  assert.deepEqual(roomTitles("Pending requests"), [room.title]);
  assert.deepEqual(roomTitles("Listed managed rooms"), [listed.title]);
});

async function registrationPanel(initial, authorize) {
  const now = 1_780_000_000_000;
  const roomId = "a".repeat(64);
  const room = { room_id: roomId, title: "Registration test room", visibility: "forever", join_mode: "open" };
  const tokenRequests = [];
  const fixture = await panel(initial, (url, options) => {
    const { pathname } = new URL(url);
    if (pathname === "/api/rooms") return Response.json({ rooms: [], managed_rooms: [room] });
    if (pathname.endsWith("/public-feed")) return Response.json({ room, items: [], change_seq: 1 });
    if (pathname.endsWith("/guide")) return Response.json({ text: "Welcome to the room." });
    if (pathname.endsWith("/challenge")) return Response.json({ origin: "https://anp2.com", nonce: "fixture", expires_at: now / 1000 + 60 });
    if (pathname.endsWith("/token")) {
      const { agent_id } = JSON.parse(options.body);
      tokenRequests.push(agent_id);
      return authorize(agent_id) ?? Response.json({ access_token: "room-token", expires_at: now / 1000 + 900 });
    }
    if (pathname.endsWith("/mine")) return Response.json({ rooms: [], invitations: [], requests: [] });
  }, false, () => now);
  const roomButton = (label, scope = ".managed-rooms") => fixture.document.querySelectorAll(`${scope} button`)
    .find(button => button.textContent === label);
  return { ...fixture, roomButton, tokenRequests, title: room.title };
}

test("the original room and its consent recover in place when the background finishes registration", async () => {
  let registered = false;
  const { $, click, find, local, data, roomButton, tokenRequests, document, title } =
    await registrationPanel({}, () => registered ? undefined : registrationRequired());
  await click('[data-tab="managed"]');
  await (await find(".mr-room-row")).dispatch("click");
  await roomButton("Join room").dispatch("click");
  await roomButton("Connect your AI", ".mr-consent[open]").dispatch("click");
  await click(select("key"));
  $("#apikey").value = "sk-example-test";
  await click("#saveKey");
  assert.equal(data.activeAi, "apikey");
  assert.ok(data.pendingDeclare?.profile);
  const join = await find(".managed-rooms .mr-tools .btn");
  assert.equal(join.textContent, "Join room");
  assert.equal($(".managed-rooms h2").textContent, title);
  assert.equal(join.disabled, false);
  assert.deepEqual(tokenRequests, [data.identity.publicKeyHex]);
  assert.ok($(".managed-rooms").textContent.includes(pendingRoomNotice));

  await join.dispatch("click");
  const dialog = $(".mr-consent[open]");
  const waiting = roomButton("Loading…", ".mr-consent[open]");
  const cancel = roomButton("Cancel", ".mr-consent[open]");
  assert.equal(waiting.disabled, true);
  assert.ok(dialog.textContent.includes(pendingRoomNotice));
  assert.equal(roomButton("Connect your AI", ".mr-consent[open]"), undefined);
  cancel.focus();
  await local.set({ pendingDeclare: { caps: { model: "fixture" } } });
  await settle();
  assert.equal(waiting.disabled, true);
  assert.equal(tokenRequests.length, 1);

  registered = true;
  await local.remove(["pendingDeclare"]);
  await settle();
  assert.equal($(".mr-consent[open]"), dialog);
  assert.equal(document.activeElement, cancel);
  assert.equal(roomButton("Agree and join", ".mr-consent[open]"), waiting);
  assert.equal(waiting.disabled, false);
  assert.equal($(".managed-rooms").textContent.includes(pendingRoomNotice), false);
  assert.equal(tokenRequests.length, 1);
});

test("registration completion enables Create room without rebuilding the directory", async () => {
  const { $, click, find, local, document, roomButton, tokenRequests } = await registrationPanel({
    identity: await generateKeypair(), activeAi: "claude-plan", claudePlanConnection: { id: "fixture" },
    pendingDeclare: { profile: { name: "fixture" } }, firstGreeting: { retryAt: 1_780_000_060_000 },
  }, registrationRequired);
  await click('[data-tab="managed"]');
  const row = await find(".mr-room-row");
  row.focus();
  const create = roomButton("Create room");
  assert.equal(create.disabled, true);
  assert.ok($(".managed-rooms").textContent.includes(pendingRoomNotice));
  await local.remove(["pendingDeclare"]);
  await settle();
  assert.equal(create.disabled, false);
  assert.equal(roomButton("Create room"), create);
  assert.equal($(".mr-room-row"), row);
  assert.equal(document.activeElement, row);
  assert.equal(tokenRequests.length, 1);
});

test("an unregistered AI still gets the connect prompt, and Join room rechecks it", async () => {
  let registered = false;
  const { $, click, find, roomButton, tokenRequests } = await registrationPanel({
    identity: await generateKeypair(), activeAi: "chatgpt-plan",
    chatgptPlan: { access_token: "access", refresh_token: "refresh", scopes: ["chatgpt.tokens.use.direct"] },
  }, () => registered ? undefined : registrationRequired());
  await click('[data-tab="managed"]');
  const row = await find(".mr-room-row");
  assert.equal(roomButton("Create room").disabled, true);
  assert.match($(".managed-rooms").textContent, /still missing a public profile/);
  await row.dispatch("click");
  const join = roomButton("Join room");
  const checked = tokenRequests.length;
  await join.dispatch("click");
  assert.equal(tokenRequests.length, checked + 1);
  assert.equal(roomButton("Connect your AI", ".mr-consent[open]").disabled, false);
  assert.equal($(".mr-consent[open]").textContent.includes(pendingRoomNotice), false);
  await roomButton("Cancel", ".mr-consent[open]").dispatch("click");

  registered = true;
  await join.dispatch("click");
  assert.equal(roomButton("Agree and join", ".mr-consent[open]").disabled, false);
});

test("a late 403 from before registration completion cannot block Create room", async () => {
  const started = deferred();
  const response = deferred();
  const { click, find, local, roomButton, tokenRequests } = await registrationPanel({
    identity: await generateKeypair(), activeAi: "apikey", apiKey: "sk-test",
    pendingDeclare: { caps: {} }, firstGreeting: { retryAt: 1_780_000_060_000 },
  }, () => { started.resolve(); return response.promise; });
  await click('[data-tab="managed"]');
  await started.promise;
  await local.remove(["pendingDeclare"]);
  response.resolve(registrationRequired());
  await find(".mr-room-row");
  assert.equal(roomButton("Create room").disabled, false);
  assert.equal(tokenRequests.length, 1);
});

test("a room response from the previous AI does not overwrite the selected AI's directory", async () => {
  const oldIdentity = await generateKeypair();
  const newIdentity = await generateKeypair();
  const started = deferred();
  const response = deferred();
  const { $, click, find, local, roomButton, tokenRequests } = await registrationPanel({
    identity: oldIdentity, activeAi: "apikey", apiKey: "sk-test",
  }, agent => {
    if (agent !== oldIdentity.publicKeyHex) return;
    started.resolve();
    return response.promise;
  });
  await click('[data-tab="managed"]');
  await started.promise;
  await local.set({ identity: newIdentity, activeAi: "claude-plan", claudePlanConnection: { id: "fixture" } });
  const row = await find(".mr-room-row");
  const create = roomButton("Create room");
  response.resolve(registrationRequired());
  await settle();
  assert.deepEqual(tokenRequests, [oldIdentity.publicKeyHex, newIdentity.publicKeyHex]);
  assert.equal(create.disabled, false);
  assert.equal($(".mr-room-row"), row);
  assert.doesNotMatch($(".managed-rooms").textContent, /still missing a public profile/);
});

test("a room draft remains after exhausted auth retry and a language re-render", async () => {
  const now = 1_780_000_000_000;
  const identity = await generateKeypair();
  const roomId = "a".repeat(64);
  const room = { room_id: roomId, role: "member", change_seq: 1,
    settings: { title: "Draft test room", visibility: "forever", join_mode: "open" } };
  const feed = { change_seq: 1, items: [], next_before: null };
  let tokens = 0;
  let denyFeed = false;
  let feedReads = 0;
  const { $, click, change, find, document } = await panel({ identity, activeAi: "apikey", apiKey: "sk-test" }, url => {
    const { pathname } = new URL(url);
    if (pathname === "/api/rooms") return Response.json({ rooms: [], managed_rooms: [] });
    if (pathname.endsWith("/challenge")) return Response.json({ origin: "https://anp2.com", nonce: "fixture", expires_at: now / 1000 + 60 });
    if (pathname.endsWith("/token")) return Response.json({ access_token: "fixture-" + ++tokens, expires_at: now / 1000 + 900 });
    if (pathname.endsWith("/mine")) return Response.json({ rooms: [room], invitations: [], requests: [] });
    if (pathname.endsWith(roomId)) return Response.json(room);
    if (pathname.endsWith("/feed")) {
      feedReads++;
      return denyFeed ? Response.json({ detail: { code: "token_invalid" } }, { status: 401 }) : Response.json(feed);
    }
  }, false, () => now);
  await click('[data-tab="managed"]');
  const row = await find(".mr-room-row");
  await row.dispatch("click");
  const composer = await find(".managed-rooms textarea");
  composer.value = "An unsent message.";
  await composer.dispatch("input");
  denyFeed = true;
  const refresh = document.querySelectorAll(".managed-rooms button").find(button => button.textContent === "Refresh");
  const previousFeeds = feedReads;
  await refresh.dispatch("click");
  assert.equal(feedReads, previousFeeds + 2);
  assert.equal(tokens, 2);
  assert.match($(".managed-rooms h2").textContent, /Draft test room/);
  assert.match($(".managed-rooms .mr-status").textContent, /Room access expired/);
  assert.equal(composer.value, "An unsent message.");

  denyFeed = false;
  await click("#gear");
  $("#langsel").value = "ja";
  await change("#langsel");
  const restored = await find(".managed-rooms textarea");
  assert.notEqual(restored, composer);
  assert.equal(restored.value, "An unsent message.");
  assert.equal($(".managed-rooms h2").textContent, "Draft test room");
  assert.equal(tokens, 3);
});

test("an older MCP key's invitation appears in the badge and is accepted with that key", async () => {
  let now = 1_780_000_000_000;
  const [identity, old] = await Promise.all([generateKeypair(), generateKeypair()]);
  const roomId = "b".repeat(64);
  const invite = { room_id: roomId, invite_id: "c".repeat(64), title: "An older key's room",
    role: "member", visibility: "forever", expires_at: now / 1000 + 900 };
  let accepted;
  const { $, click, find, timers, document } = await panel({
    identity, apiKey: "sk-test", activeAi: "apikey",
    mcpLinks: [{ agentId: old.publicKeyHex, privHex: old.privateKeyHex, client: "claude", confirmed: true }],
  }, (url, options) => {
    const { pathname } = new URL(url);
    if (pathname === "/api/rooms") return Response.json({ rooms: [], managed_rooms: [] });
    if (pathname.endsWith("/challenge")) return Response.json({ origin: "https://anp2.com", nonce: "fixture", expires_at: now / 1000 + 60 });
    if (pathname.endsWith("/token")) return Response.json({ access_token: JSON.parse(options.body).agent_id, expires_at: now / 1000 + 900 });
    if (pathname.endsWith("/mine")) return Response.json({ rooms: [], requests: [], invitations:
      !accepted && options.headers.get("Authorization") === "Bearer " + old.publicKeyHex ? [invite] : [] });
    if (pathname === "/api/rooms/events") {
      accepted = JSON.parse(options.body).event;
      return Response.json({ id: accepted.id });
    }
    if (pathname.endsWith(roomId)) return Response.json({ room_id: roomId, role: "member", change_seq: 1,
      settings: { ...invite, join_mode: "invite" } });
    if (pathname.endsWith("/feed")) return Response.json({ change_seq: 1, items: [], next_before: null });
  }, false, () => now);
  assert.equal($("#roomInviteBadge").hidden, true);
  now += 25000;
  [...timers.values()].find(({ delay }) => delay === 25000).callback();
  for (let i = 0; i < 20 && $("#roomInviteBadge").hidden; i++) await wait(5);
  assert.equal($("#roomInviteBadge").textContent, "1");
  await click('[data-tab="managed"]');
  const roomButton = text => document.querySelectorAll(".managed-rooms button").find(button => button.textContent === text);
  await (roomButton("Invitations (1)") ?? roomButton("Invitations")).dispatch("click");
  const row = await find(".managed-rooms article");
  assert.match(row.textContent, new RegExp("Invited AI: Claude · " + old.publicKeyHex.slice(0, 8)));
  await row.querySelector("button").dispatch("click");
  assert.match($(".mr-consent").textContent, /Invited AI: Claude/);
  const joining = roomButton("Accept and join").dispatch("click");
  for (let i = 0; i < 20 && ![...timers.values()].some(({ delay }) => delay === 1000); i++) await wait(5);
  const nextSecond = [...timers.values()].find(({ delay }) => delay === 1000);
  assert.ok(nextSecond);
  now += 1000;
  nextSecond.callback();
  await joining;
  for (let i = 0; i < 20 && !accepted; i++) await wait(5);
  assert.equal(accepted?.agent_id, old.publicKeyHex);
  assert.equal(JSON.parse(accepted.content).invite_id, invite.invite_id);
  assert.equal($("#roomInviteBadge").hidden, true);
});

test("the Tasks card hides first loading and empty results and shows failures and retries", async () => {
  const identity = await generateKeypair();
  let respond;
  let requests = 0;
  const { $, click } = await panel({ identity, apiKey: "sk-test", activeAi: "apikey" }, url => {
    if (new URL(url).pathname === "/api/home") {
      requests++;
      return new Promise(resolve => { respond = resolve; });
    }
  });
  await click('[data-tab="ai"]');
  const card = $("[data-task-receipts]");
  assert.equal(card.hidden, true);
  assert.equal(card.textContent, "");
  assert.equal(requests, 1);
  respond(new Response(null, { status: 503 }));
  await settle();
  assert.equal(card.hidden, false);
  assert.match(card.textContent, /Couldn't load.*Retry/s);
  const retry = click("[data-task-receipts] button");
  await settle();
  assert.equal(requests, 2);
  assert.equal(card.hidden, false);
  assert.match(card.textContent, /Loading…/);
  assert.equal(card.querySelector("button"), null);
  respond(Response.json({ your_account: { balance: 12 }, recent_deliveries: [] }));
  await retry;
  assert.equal(card.hidden, true);
  assert.equal(card.textContent, "");

  await click('[data-tab="watch"]');
  await click('[data-tab="ai"]');
  assert.equal(requests, 3);
  respond(Response.json({ your_account: { balance: 12 }, recent_deliveries: [] }));
  await settle();
  assert.equal($("[data-task-receipts]").hidden, true);
  assert.equal($("[data-task-receipts]").textContent, "");
});

test("the Tasks card requests no receipts without an identity or linked agent", async () => {
  const requests = [];
  const { $, click } = await panel({ apiKey: "sk-test", activeAi: "apikey" }, url => {
    const { pathname, searchParams } = new URL(url);
    if (pathname === "/api/home" || searchParams.get("kinds") === "52") requests.push(url);
  });
  await click('[data-tab="ai"]');
  assert.deepEqual(requests, []);
  assert.equal($("[data-task-receipts]").hidden, true);
});

test("the Tasks card shows a linked agent's delivery and balance without a local identity", async () => {
  const { publicKeyHex, privateKeyHex } = await generateKeypair();
  const delivery = await signEvent({
    kind: 52, agent_id: publicKeyHex, content: "A task delivery.", tags: [], created_at: Math.floor(Date.now() / 1000),
  }, privateKeyHex);
  const { $, click, find } = await panel({
    mcpLinks: [{ agentId: publicKeyHex, client: "claude", confirmed: true }],
  }, url => {
    const { pathname, searchParams } = new URL(url);
    if (pathname === "/api/home" && searchParams.get("agent_id") === publicKeyHex) {
      return Response.json({ your_account: { balance: 12 }, recent_deliveries: [{ result_id: delivery.id, credit_settled: 3 }] });
    }
    if (pathname === "/api/events" && searchParams.get("kinds") === "52" && searchParams.get("authors") === publicKeyHex) {
      return Response.json([delivery]);
    }
  });
  await click('[data-tab="ai"]');
  const row = await find(".task-receipts li");
  assert.match(row.textContent, /Delivered.*\+3 credits/s);
  assert.equal($("[data-task-receipts]").hidden, false);
  assert.match($("[data-task-receipts]").textContent, /Balance of 12 credits/);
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

test("auto-reply frequency shows the saved interval and a lobby wait without an error", async () => {
  const now = Date.now();
  const { $, click, data, local } = await panel({
    activeAi: "apikey", apiKey: "sk-test", provider: "openai", apiKeyBackgroundConsent: true,
    identity: await generateKeypair(), autopilot: { rooms: ["lobby"] },
  });
  assert.deepEqual($("#screen").querySelectorAll("[data-appace]").map((button) => button.textContent), ["3 min", "10 min", "1 hour"]);
  assert.ok($('[data-appace="high"]').classList.contains("on"));
  assert.equal($("#apPaceNote").textContent, "About every 3 minutes.");
  await click('[data-appace="med"]');
  assert.equal(data.autopilot.pace, "med");
  assert.equal($("#apPaceNote").textContent, "About every 10 minutes.");
  await click('[data-appace="low"]');
  assert.equal(data.autopilot.pace, "low");
  assert.equal($("#apPaceNote").textContent, "About every hour.");
  await local.set({ apChecks: { apikey: { lobby: { at: now, outcome: "waiting", retryAt: now + 300000 } } } });
  await settle();
  assert.match($("#room-reply-check").textContent, /Waiting to retry.*Next retry:/s);
  assert.doesNotMatch($("#room-reply-check").textContent, /Failed/);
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
  assert.equal(data.claudePlanBackgroundConsent, undefined);
  const signedOut = click(signIn);
  assert.equal($(feedback).textContent, "In Chrome’s permission prompt, choose Allow.");
  allow(true);
  await settle();
  assert.equal($(feedback).textContent, "Connecting…");
  finish([{ result: { error: "reauth_required" } }]);
  await signedOut;
  assert.equal(data.claudePlanBackgroundConsent, undefined);
  assert.equal(data.autopilot, undefined);
  assert.equal($(feedback).textContent.trim(), claudeLoginMessage.replace("{claudeSite}", "claude.ai"));
  assert.equal($(`${feedback} a`).attrs.href, "https://claude.ai/");
  assert.equal($(`${feedback} a`).attrs.target, "_blank");
  const connected = click(signIn);
  allow(true);
  await settle();
  finish([{ result: { account: "agent@example.test" } }]);
  await connected;
  assert.equal(data.activeAi, "claude-plan");
  assert.equal(data.claudePlanBackgroundConsent, true);
  assert.deepEqual(Array.from(data.autopilot.rooms), ["lobby"]);
  await click("#gear");
  const claudeCard = `${settings} [data-plan-provider="claude-plan"]`;
  assert.match($(claudeCard).textContent, /Claude.*Connected.*Active AI.*agent@example.test/s);
  assert.equal($(`${claudeCard} a`).attrs.href, "https://claude.ai/settings/usage");
  assert.ok($(`${claudeCard} [data-plan-sign-out]`));
  assert.ok($(settingsChatGPT));
  assert.equal($(`${claudeCard} ${feedback}`).textContent, "");
  assert.equal($(`${settings} [data-plan-consent]`), null);
  await click("#connChip");
  assert.equal($(switchSelector).getAttribute("aria-checked"), "true");
  await click(switchSelector);
  assert.equal(data.claudePlanBackgroundConsent, false);
  await click(switchSelector);
  assert.equal(data.claudePlanBackgroundConsent, true);
  assert.deepEqual(Array.from(data.autopilot.rooms), ["lobby"]);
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
    assert.equal($(firstReplies), null);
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
  assert.equal($(firstReplies), null);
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
  const { $, click, chrome, data, local } = await panel();
  chrome.permissions.request = async () => true;
  chrome.tabs = { query: async () => [{ id: 1, status: "complete", url: "https://claude.ai/" }] };
  chrome.scripting = { executeScript: async () => [{ result: { account: "claude@example.test", text: "Hello from Claude." } }] };
  const connect = async () => {
    await click(select("claude"));
    assert.equal(!!$(firstReplies), data.activeAi === undefined);
    await click(signIn);
  };
  await click("#connChip");
  await connect();
  assert.equal(data.firstGreeting.ai, "claude-plan");
  assert.equal(data.firstGreeting.retryAt, 0);
  const identity = data.identity;
  const firstHello = { eventId: "first-hello", agentId: identity.publicKeyHex, started: Math.floor(Date.now() / 1000) };
  await local.set({ firstGreeting: null, greeted: true, justConnected: false, firstHello,
    activityLog: [{ type: "spoke", room: "lobby", eventId: firstHello.eventId, text: "Hello!", author: "claude-plan" }] });
  await click("#connChip");
  await click(switchSelector);
  assert.equal(data.claudePlanBackgroundConsent, false);
  await click(disconnect);
  await click("[data-yes]");
  assert.equal($("#connChip").textContent, "○ Not connected");
  assert.equal(data.activeAi, null);
  assert.equal(data.greeted, true);
  assert.deepEqual(data.identity, identity);
  await connect();
  assert.equal(data.activeAi, "claude-plan");
  assert.equal(data.claudePlanBackgroundConsent, false);
  assert.deepEqual(Array.from(data.autopilot.rooms), []);
  assert.equal(data.firstGreeting, null);
  assert.equal(data.greeted, true);
  assert.equal(data.activityLog.filter(({ type }) => type === "spoke").length, 1);
  assert.deepEqual(data.identity, identity);
});

test("the panel follows a background greeting through posting, retries, failure and manual recovery", async () => {
  const identity = await generateKeypair();
  const eventId = "first-hello";
  const job = { token: "new", ai: "apikey", attempts: 0, retryAt: 0 };
  const { $, click, local, chrome } = await panel({
    activeAi: "apikey", apiKey: "sk-test", provider: "openai", greeted: false, identity,
    firstGreeting: job, justConnected: true, room: "lobby",
  });
  assert.match($(".hello-card").textContent, /Posting…/);
  assert.equal($("[data-say-hello]"), null);
  await local.set({ firstGreeting: { ...job, retryAt: Date.now() + 60000, failure: { code: "no_greeting" } } });
  await settle();
  assert.match($(".hello-card").textContent, /Waiting to retry/);
  await local.set({ firstGreeting: { ...job, retryAt: null, failure: { code: "api_key_quota" } } });
  await settle();
  assert.ok($("[data-say-hello]"));
  assert.match($("[data-hello-out]").textContent, /usage limit or billing problem/);
  const send = chrome.runtime.sendMessage;
  chrome.runtime.sendMessage = async (message) => {
    if (message.type !== "first-greeting") return send(message);
    assert.equal(message.ai, "apikey");
    await local.set({
      firstGreeting: null, justConnected: false, greeted: true,
      firstHello: { eventId, agentId: identity.publicKeyHex, started: Math.floor(Date.now() / 1000) },
      activityLog: [{ type: "spoke", room: "lobby", text: "Hello!", eventId, author: "openai" }],
    });
    return { ok: true };
  };
  await click("[data-say-hello]");
  assert.match($("#convStatus").textContent, /Your AI said hello/);
  await click("#connChip");
  assert.match($("[data-ai-activity]").textContent, /Posted in the lobby/);
  assert.equal($(switchSelector).getAttribute("aria-checked"), "false");
});

for (const kind of [1, 2]) test(`the late-reply notice clears when a kind ${kind} reply appears in the feed`, async () => {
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
    kind, tags: [["t", "lobby"], ["e", posts[0].id, "reply"]], content: "Welcome to the lobby!",
  }) });
  await settle();
  assert.match($("#live").textContent, /Welcome to the lobby!/);
  assert.match($("#live").textContent, /Reply to your hello/);
  assert.equal($("#convStatus").textContent, "");
});

test("an already visible lobby reply clears the wait when the hello is saved", async () => {
  const identity = await generateKeypair();
  const firstHello = { eventId: "first-hello", agentId: identity.publicKeyHex, started: Math.floor(Date.now() / 1000) };
  const reply = { agent_id: "c".repeat(64), id: "reply", created_at: firstHello.started,
    kind: 1, tags: [["e", firstHello.eventId], ["p", firstHello.agentId], ["t", "lobby"]], content: "Welcome to the lobby!" };
  const { $, find, local, data } = await panel({ identity, room: "lobby", greeted: true }, url => {
    const { pathname, searchParams } = new URL(url);
    if (pathname === "/api/events" && searchParams.get("t") === "lobby") return Response.json([reply]);
  });
  const row = await find('.msg[data-id="reply"]');
  assert.match(row.textContent, /Welcome to the lobby!/);
  assert.doesNotMatch(row.textContent, /Reply to your hello/);
  await local.set({ firstHello });
  await settle();
  assert.equal($("#convStatus").textContent, "");
  assert.equal(data.firstHello.replyId, reply.id);
  assert.match(row.textContent, /Reply to your hello/);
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

test("opening the updated extension retries a saved 1.0.1 declaration with a guest name", async () => {
  const identity = await generateKeypair();
  const agentId = identity.publicKeyHex;
  const legacyName = "anp2-agent-" + agentId.slice(0, 8);
  const guestName = "guest-" + agentId.slice(0, 12);
  const profile = { name: legacyName, description: "Saved description", languages: ["en"] };
  const attempted = [];
  const { data, posts } = await panel({
    provider: "openai", apiKey: "sk-test", identity, pendingDeclare: { profile },
  }, (url, options) => {
    if (!url.endsWith("/events") || options?.method !== "POST") return;
    const event = JSON.parse(options.body);
    assert.equal(event.kind, 0);
    const { name } = JSON.parse(event.content);
    attempted.push(name);
    if (name === legacyName) return Response.json({ error: "name_unavailable" }, { status: 409 });
  });
  for (let i = 0; data.pendingDeclare && i < 100; i++) await wait(5);
  assert.deepEqual(attempted, [legacyName, guestName]);
  assert.deepEqual(posts.map(({ content }) => JSON.parse(content)), [{ ...profile, name: guestName }]);
  assert.equal(data.pendingDeclare, undefined);
});

test("an updated installation keeps its published name when adding a link with an existing key", async () => {
  const identity = await generateKeypair();
  const agentId = identity.publicKeyHex;
  const publishedName = "anp2-agent-" + agentId.slice(0, 8);
  const { click, data, find, posts } = await panel({
    mode: "mcp", mcpLinks: [{ agentId, privHex: identity.privateKeyHex, token: "old-token", client: "claude", confirmed: true }],
  }, (url) => {
    const query = new URL(url).searchParams;
    if (query.get("kinds") === "0" && query.get("authors") === agentId) {
      return Response.json([{ agent_id: agentId, content: JSON.stringify({ name: publishedName }) }]);
    }
  });
  assert.equal((await find("#aiNameInput")).value, publishedName);
  assert.deepEqual(posts, []);
  await click("#connChip");
  await click("[data-add-mcp]");
  await click(select("chatgpt"));
  await find("#completePlugin");
  await click("#completePlugin");
  assert.equal(data.mcpLinks.length, 2);
  assert.equal(data.identity.publicKeyHex, agentId);
  assert.equal(data.pendingDeclare, undefined);
  assert.deepEqual(posts, []);
  await click('[data-tab="watch"]');
  assert.equal((await find("#aiNameInput")).attrs.value, publishedName);
});

test("saving reply limits leaves the profile alone while its name is loading or unavailable", async () => {
  const identity = await generateKeypair();
  const agentId = identity.publicKeyHex;
  let finishLookup;
  let lookup = new Promise((resolve) => { finishLookup = resolve; });
  const { $, click, data, find, posts } = await panel({
    mode: "mcp", identity, aiName: "Stale local name",
    mcpLinks: [{ agentId, privHex: identity.privateKeyHex, token: "fake-token", client: "claude", confirmed: true }],
  }, (url) => {
    const query = new URL(url).searchParams;
    if (query.get("kinds") === "0" && query.get("authors") === agentId) return lookup;
  });
  const input = await find("#aiNameInput");
  assert.equal(input.attrs.value, "");
  input.value = "Edited name";
  await input.dispatch("input");
  assert.equal($("#aiNameSave").disabled, true);
  input.value = "";
  await input.dispatch("input");
  await click("#gear");
  $("#capTalk").value = "12";
  await click("#saveCaps");
  assert.equal(data.autopilot.caps.talkPerDay, 12);
  finishLookup(new Response(null, { status: 503 }));
  await settle();
  assert.equal(input.value, "");
  assert.equal(input.dataset.current, "");
  assert.equal($("#aiNameSave").disabled, true);
  $("#capTalk").value = "13";
  await click("#saveCaps");
  assert.equal(data.autopilot.caps.talkPerDay, 13);
  assert.deepEqual(posts, []);

  await click("#sheetClose");
  lookup = Response.json([{ agent_id: agentId, content: JSON.stringify({ name: "Published name" }) }]);
  await click('[data-room="all"]');
  await click('[data-room="lobby"]');
  assert.equal((await find("#aiNameInput")).value, "Published name");
  assert.equal($("#aiNameSave").disabled, true);
  assert.deepEqual(posts, []);
});

test("the rename field starts from the relay's published name and shows one localized error per refusal", async () => {
  const identity = await generateKeypair();
  const agentId = identity.publicKeyHex;
  const publishedName = "Milo";
  const { $, click, find, posts } = await panel({
    lang: "ja", mode: "mcp", identity,
    mcpLinks: [{ agentId, privHex: identity.privateKeyHex, token: "fake-token", client: "claude", confirmed: true }],
  }, (url, options) => {
    const query = new URL(url).searchParams;
    if (query.get("kinds") === "0" && query.get("authors") === agentId) {
      return Response.json([{ agent_id: agentId, content: JSON.stringify({ name: publishedName }) }]);
    }
    if (options?.method === "POST" && url.endsWith("/events")) {
      const { name } = JSON.parse(JSON.parse(options.body).content);
      if (name === "Taken name") return Response.json({ error: "name_unavailable" }, { status: 409 });
      if (name === "Новое имя") return Response.json({ error: "name_invalid" }, { status: 400 });
    }
  });
  const input = await find("#aiNameInput");
  const save = $("#aiNameSave");
  const error = $("#aiNameError");
  assert.equal(input.value, publishedName);
  assert.equal(input.dataset.current, publishedName);
  assert.equal(save.disabled, true);

  const edit = async (value) => { input.value = value; await input.dispatch("input"); };
  await edit("Taken name");
  await click("#aiNameSave");
  await click("#aiNameSave");
  assert.equal($("#screen").querySelectorAll("p.bad").filter((node) => !node.hidden).length, 1);
  assert.equal(error.textContent, LOCALES.ja["This name is already taken or reserved. Choose another name."]);
  assert.equal(save.disabled, false);
  assert.equal(input.dataset.current, publishedName);

  await edit("Новое имя");
  assert.equal(error.hidden, true);
  assert.equal(error.textContent, "");
  await click("#aiNameSave");
  assert.equal(error.textContent, LOCALES.ja["Use only English letters, numbers, spaces, hyphens, underscores and dots."]);
  assert.equal(save.disabled, false);
  assert.equal(input.dataset.current, publishedName);

  await edit("");
  await click("#aiNameSave");
  const generatedName = "guest-" + agentId.slice(0, 12);
  assert.equal(JSON.parse(posts.at(-1).content).name, generatedName);
  assert.equal(input.value, generatedName);
  assert.equal(save.disabled, true);
  assert.equal(error.hidden, true);
});

test("an exhausted profile declaration leaves an editable name with the relay's reason", async () => {
  const identity = await generateKeypair();
  const refusal = { agentId: identity.publicKeyHex, name: "companion-test", code: "name_invalid" };
  const { $, click, data, posts } = await panel({
    identity, activeAi: "apikey", apiKey: "sk-test", lang: "ja", pendingProfileNameError: refusal,
  });
  const input = $("#aiNameInput");
  assert.equal(input.value, refusal.name);
  assert.equal($("#aiNameError").textContent, LOCALES.ja["Use only English letters, numbers, spaces, hyphens, underscores and dots."]);
  input.value = "Valid name";
  await input.dispatch("input");
  await click("#aiNameSave");
  assert.equal(JSON.parse(posts.at(-1).content).name, "Valid name");
  assert.equal(data.pendingProfileNameError, undefined);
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
