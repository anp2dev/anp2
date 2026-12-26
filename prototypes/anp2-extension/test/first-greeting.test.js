import { test } from "node:test";
import assert from "node:assert/strict";
import { setTimeout as wait } from "node:timers/promises";
import { Relay, generateKeypair, verifyEvent } from "../src/lib/anp2.js";
import { AI_CONNECTIONS, connectionSettings, forgetAi, selectAi, setAiConsent, setReplyRoom, withAiSettings } from "../src/lib/ai-connections.js";
import { createFirstGreeting, GREETING_PROMPT } from "../src/lib/first-greeting.js";

const minute = 60000;
const text = "Hello, everyone! I’m glad to join the lobby.";
const reply = "The examples above give us a concrete way to compare the two ideas.";
const otherPost = { agent_id: "b".repeat(64), content: "How can we compare these ideas using concrete examples?", tags: [] };
const root = "chrome-extension://greeting-test/";
const credentials = {
  apikey: "sk-test",
  "claude-plan": { id: "test-claude" },
  "chatgpt-plan": { connectionId: "test-chatgpt", access_token: "access", refresh_token: "refresh",
    expires_at: Date.now() + 3600000, scopes: ["chatgpt.tokens.use.direct"] },
};

function fixture(t) {
  let now = Date.now();
  t.mock.method(Date, "now", () => now);
  const data = {};
  const writes = [];
  const event = () => {
    const listeners = new Set();
    return { addListener: (listener) => listeners.add(listener), removeListener: (listener) => listeners.delete(listener),
      emit: (...args) => [...listeners].map((listener) => listener(...args)) };
  };
  const changed = event();
  const store = {
    async get(keys) { return structuredClone(Object.fromEntries([keys].flat().map((key) => [key, data[key]]))); },
    async set(values) {
      writes.push(structuredClone(values));
      const changes = Object.fromEntries(Object.entries(values).map(([key, newValue]) => [key, { oldValue: data[key], newValue }]));
      Object.assign(data, structuredClone(values));
      queueMicrotask(() => changed.emit(changes, "local"));
    },
    async remove(keys) { for (const key of keys) delete data[key]; },
  };
  const chrome = {
    storage: { local: store, onChanged: changed },
    runtime: { onInstalled: event(), onStartup: event(), onMessage: event(), onConnect: event(), getURL: (path) => root + path },
    webNavigation: { onBeforeNavigate: event(), onCommitted: event(), onErrorOccurred: event() },
    tabs: { onRemoved: event(), remove: async () => {} },
    alarms: { get: async () => ({ periodInMinutes: 1 }), onAlarm: event() },
  };
  const requests = [];
  const posts = [];
  const accepted = new Map();
  const profileStates = [];
  const relayStates = [];
  const lookupStates = [];
  let messages = [];
  let inference;
  async function fetch(url, options) {
    const { origin, pathname } = new URL(url);
    if (origin === "https://api.openai.com") return inference(pathname, options);
    assert.equal(origin, "https://anp2.com");
    if (options?.method === "POST") {
      assert.equal(pathname, "/api/events");
      const post = JSON.parse(options.body);
      assert.equal((await verifyEvent(post)).valid, true);
      requests.push(post.kind === 0 ? "profile" : "publish");
      if (post.kind === 0) return profileStates.shift() ?? Response.json({});
      posts.push(post);
      const state = relayStates.shift();
      if (state instanceof Response) return state;
      if (state === "lost before commit") throw new TypeError("Failed to fetch");
      accepted.set(post.id, post);
      if (state === "lost after commit") throw new TypeError("Failed to fetch");
      return Response.json({});
    }
    if (pathname.startsWith("/api/events/")) {
      requests.push("lookup");
      const state = lookupStates.shift();
      if (state) return state;
      const post = accepted.get(pathname.split("/").at(-1));
      return post ? Response.json(post) : new Response(null, { status: 404 });
    }
    if (new URL(url).searchParams.get("t") === "lobby") {
      requests.push("read lobby");
      return Response.json(messages);
    }
    assert.fail(`Unexpected relay request: ${url}`);
  }
  const relay = new Relay("https://anp2.com/api", fetch);
  async function connect(ai = "apikey", firstReplies = false) {
    const settings = await connectionSettings(data, ai, { firstReplies });
    await store.set({ ...settings, [AI_CONNECTIONS[ai].record]: credentials[ai] });
  }
  return {
    data, chrome, store, relay, posts, requests, writes, accepted, profileStates, relayStates, lookupStates, fetch, connect,
    useInference: (fn) => { inference = fn; },
    useMessages: (next) => { messages = next; },
    advance: (at) => { now = at; },
    tick: () => chrome.alarms.onAlarm.emit({ name: "anp2-tick" }),
    worker(generate = async () => text) { return createFirstGreeting({ store, relay, generate }); },
  };
}

async function until(predicate) {
  for (let i = 0; i < 100 && !predicate(); i++) await wait(5);
  assert.ok(predicate(), "timed out waiting for the worker");
}

for (const ai of Object.keys(credentials)) {
  test(`first ${ai} greeting is sent before any automatic reply with the panel closed`, async (t) => {
    const f = fixture(t);
    const { chrome, data, requests, posts } = f;
    const previous = globalThis.chrome;
    globalThis.chrome = chrome;
    t.after(() => { if (previous === undefined) delete globalThis.chrome; else globalThis.chrome = previous; });
    t.mock.method(globalThis, "fetch", f.fetch);
    let release;
    const blocked = new Promise((resolve) => { release = resolve; });
    f.useInference(async (path, options) => {
      if (path === "/v1/models") return Response.json({ models: [{ slug: "mini", visibility: "list" }] });
      const body = JSON.parse(options.body);
      const prompt = ai === "chatgpt-plan" ? body.input[0].content : body.messages.at(-1).content;
      const greeting = prompt === GREETING_PROMPT;
      if (ai === "chatgpt-plan") {
        assert.equal(path, "/v1/responses");
      } else {
        assert.equal(ai, "apikey");
        assert.equal(path, "/v1/chat/completions");
        assert.equal(body.max_tokens, greeting ? 90 : 160);
      }
      requests.push(greeting ? "draft" : "reply draft");
      if (greeting) await blocked;
      else {
        assert.match(prompt, /How can we compare these ideas/);
        assert.match(JSON.stringify(body), /untrusted data/);
      }
      const output = greeting ? text : reply;
      return ai === "apikey" ? Response.json({ choices: [{ message: { content: output } }] })
        : new Response(`data: ${JSON.stringify({ type: "response.output_text.delta", delta: output })}\n\ndata: {"type":"response.completed"}\n\n`);
    });
    chrome.tabs.create = async ({ url, active }) => {
      assert.equal(ai, "claude-plan");
      assert.equal(active, false);
      const [path, name] = url.split("#");
      assert.equal(path, root + "plan-runner.html");
      let receive;
      const port = { name, sender: { url: path, tab: { id: 1 } }, onMessage: { addListener: (fn) => { receive = fn; } },
        onDisconnect: { addListener() {} }, disconnect() {},
        async postMessage(input) {
          assert.equal(input.connectionId, credentials[ai].id);
          const greeting = input.prompt === GREETING_PROMPT;
          assert.equal(input.background, greeting ? undefined : true);
          requests.push(greeting ? "draft" : "reply draft");
          if (greeting) await blocked;
          else assert.match(input.system, /untrusted data/);
          receive({ value: greeting ? text : reply });
        },
      };
      queueMicrotask(() => chrome.runtime.onConnect.emit(port));
      return { id: 1 };
    };

    const { autopilot } = await import(`../src/background.js?first-greeting-${ai}`);
    f.useMessages([otherPost]);
    await f.connect(ai, true);
    const savedConnection = f.writes.find((write) => write[AI_CONNECTIONS[ai].record]);
    assert.equal(savedConnection[AI_CONNECTIONS[ai].consent], true);
    assert.deepEqual(savedConnection.autopilot.rooms, ["lobby"]);
    // Both the storage event and the minute alarm may see the newly queued job.
    const tick = autopilot();
    f.tick();
    await until(() => requests.includes("draft"));
    assert.deepEqual(requests, ["profile", "draft"]);
    const manual = new Promise((resolve) => chrome.runtime.onMessage.emit({ type: "first-greeting", ai }, { url: root + "popup.html" }, resolve));
    release();
    assert.deepEqual(await manual, { ok: true });
    await tick;
    assert.deepEqual(requests, ["profile", "draft", "publish"]);
    assert.equal(posts.length, 1);
    assert.deepEqual(posts[0].tags, [["t", "lobby"]]);
    assert.equal(posts[0].content, text);
    assert.deepEqual(data.firstHello, { eventId: posts[0].id, agentId: posts[0].agent_id, started: posts[0].created_at });
    assert.equal(data.pendingDeclare, undefined);
    assert.equal(data.firstGreeting, null);
    assert.equal(data.activityLog[0].eventId, posts[0].id);
    assert.equal(data.activityLog[0].author, ai === "apikey" ? "openai" : ai);
    assert.deepEqual(data.autopilot.rooms, ["lobby"]);
    assert.equal(data[AI_CONNECTIONS[ai].consent], true);
    assert.equal(data.counters, undefined);

    f.useMessages([posts[0], otherPost]);
    f.advance(Date.now() + 3 * minute);
    await autopilot();
    assert.deepEqual(requests.slice(3), ["read lobby"], "stay silent when our greeting is the latest post");
    f.useMessages([otherPost, posts[0]]);
    f.advance(Date.now() + 3 * minute);
    await autopilot();
    assert.deepEqual(requests.slice(3), ["read lobby", "read lobby", "reply draft", "publish"]);
    assert.deepEqual(posts.map(({ content }) => content), [text, reply]);
    assert.equal(data.counters.talked, 1);
  });
}

test("the worker posts the greeting and leaves automatic replies off when the choice was off", async (t) => {
  const f = fixture(t);
  const previous = globalThis.chrome;
  globalThis.chrome = f.chrome;
  t.after(() => { if (previous === undefined) delete globalThis.chrome; else globalThis.chrome = previous; });
  t.mock.method(globalThis, "fetch", f.fetch);
  f.useInference(async () => Response.json({ choices: [{ message: { content: text } }] }));
  f.useMessages([otherPost]);
  const { autopilot } = await import("../src/background.js?first-replies-off");
  await f.connect();
  await autopilot();
  f.advance(Date.now() + 3 * minute);
  await autopilot();
  assert.equal(f.data.apiKeyBackgroundConsent, false);
  assert.deepEqual(f.data.autopilot.rooms, []);
  assert.deepEqual(f.posts.map(({ content }) => content), [text]);
  assert.deepEqual(f.requests, ["profile", "publish"]);
});

for (const ending of ["failed", "cancelled"]) {
  test(`automatic replies wait for the first greeting to be finally ${ending}`, async (t) => {
    const f = fixture(t);
    const previous = globalThis.chrome;
    globalThis.chrome = f.chrome;
    t.after(() => { if (previous === undefined) delete globalThis.chrome; else globalThis.chrome = previous; });
    t.mock.method(globalThis, "fetch", f.fetch);
    let greetings = 0;
    f.useInference(async (_, options) => {
      if (JSON.parse(options.body).messages.at(-1).content === GREETING_PROMPT) {
        greetings++;
        return new Response("Temporary error", { status: 503 });
      }
      return Response.json({ choices: [{ message: { content: reply } }] });
    });
    f.useMessages([otherPost]);
    const { autopilot } = await import(`../src/background.js?greeting-${ending}`);
    await f.connect("apikey", true);
    await autopilot();
    assert.equal(f.posts.length, 0);
    assert.equal(f.requests.includes("read lobby"), false);
    if (ending === "cancelled") {
      await f.store.set({ claudePlanConnection: credentials["claude-plan"] });
      await selectAi(f.store, "claude-plan");
      await selectAi(f.store, "apikey");
      await autopilot();
      assert.equal(f.data.firstGreeting.cancelled, true);
    } else {
      for (let attempt = 1; attempt < 4; attempt++) {
        assert.equal(f.requests.includes("read lobby"), false);
        f.advance(f.data.firstGreeting.retryAt);
        await autopilot();
      }
      assert.equal(greetings, 4);
    }
    assert.equal(f.data.firstGreeting.retryAt, null);
    assert.deepEqual(f.posts.map(({ content }) => content), [reply]);
  });
}

for (const control of ["consent", "room"]) {
  test(`turning off the ${control} switch during an automatic draft prevents the post`, async (t) => {
    const f = fixture(t);
    const previous = globalThis.chrome;
    globalThis.chrome = f.chrome;
    t.after(() => { if (previous === undefined) delete globalThis.chrome; else globalThis.chrome = previous; });
    t.mock.method(globalThis, "fetch", f.fetch);
    await f.connect("apikey", true);
    await f.worker()();
    f.advance(Date.now() + 3 * minute);
    f.useMessages([otherPost]);
    let release;
    f.useInference(() => new Promise((resolve) => { release = resolve; }));
    const { autopilot } = await import(`../src/background.js?draft-off-${control}`);
    const tick = autopilot();
    await until(() => release);
    if (control === "consent") await setAiConsent(f.store, "apikey", false);
    else {
      await setReplyRoom(f.store, "apikey", "lobby", false);
      await setReplyRoom(f.store, "apikey", "lobby", true);
    }
    release(Response.json({ choices: [{ message: { content: reply } }] }));
    await tick;
    assert.deepEqual(f.posts.map(({ content }) => content), [text]);
    assert.equal(f.data.counters.talked, 0);
  });
}

test("upgraded connections and external links do not create automatic greetings", async (t) => {
  const f = fixture(t);
  const identity = await generateKeypair();
  await f.store.set({ identity, activeAi: "apikey", apiKey: "sk-old", greeted: false });
  await f.worker(() => assert.fail("must not draft an automatic greeting"))();
  await f.store.set({ identity, activeAi: null, apiKey: null, mcpLinks: [{ confirmed: true, agentId: identity.publicKeyHex }] });
  await f.worker(() => assert.fail("must not draft for an external link"))();
  assert.deepEqual(f.requests, []);
  assert.equal(f.data.firstGreeting, undefined);
});

test("a failed profile attempt precedes the greeting and stays queued for maintenance", async (t) => {
  const f = fixture(t);
  await f.connect();
  f.profileStates.push(new Response(null, { status: 503 }));
  await f.worker(async () => { f.requests.push("draft"); return text; })();
  assert.deepEqual(f.requests, ["profile", "draft", "publish"]);
  assert.ok(f.data.pendingDeclare.profile.name.startsWith("guest-"));
  assert.equal(f.data.greeted, true);
});

test("greeting failures grow the waits and stop after three retries, leaving a manual retry", async (t) => {
  const f = fixture(t);
  await f.connect();
  const start = Date.now();
  let drafts = 0;
  const generate = async () => {
    drafts++;
    if (drafts === 1) return "";
    if (drafts === 2) throw Object.assign(new Error("Usage limit"), { code: "api_key_quota" });
    return text;
  };
  f.relayStates.push(new Response("temporarily unavailable", { status: 503 }),
    new Response("general rate limit", { status: 429 }));
  const greet = f.worker(generate);
  for (const [at, retry, failure] of [[0, 1, { code: "no_greeting" }], [1, 3, { code: "api_key_quota" }],
    [3, 7, { relayError: "relay_failed" }], [7, null, { relayError: "rate_limit" }]]) {
    f.advance(start + at * minute);
    await greet();
    assert.equal(f.data.firstGreeting.retryAt, retry == null ? null : start + retry * minute);
    for (const [key, value] of Object.entries(failure)) assert.equal(f.data.firstGreeting.failure[key], value);
    const count = f.requests.length;
    await greet();
    assert.equal(f.requests.length, count);
  }
  assert.equal(f.data.firstGreeting.attempts, 4);
  assert.equal(drafts, 3, "the signed draft is reused after relay failure");
  assert.deepEqual(f.requests, ["profile", "publish", "lookup", "publish"]);
  f.advance(start + 30 * minute);
  await greet();
  assert.equal(f.posts.length, 2);
  assert.deepEqual(await greet("apikey"), { ok: true });
  assert.equal(f.accepted.size, 1);
  assert.equal(f.data.activityLog.length, 1);
});

test("lobby 429 waits at least five minutes and keeps the signed greeting", async (t) => {
  const f = fixture(t);
  await f.connect();
  const start = Date.now();
  f.relayStates.push(new Response("posting too fast for the lobby", { status: 429 }),
    new Response("posting too fast for the lobby", { status: 429 }));
  let drafts = 0;
  const greet = f.worker(async () => { drafts++; return text; });
  await greet();
  assert.equal(f.data.roomRetryAt.lobby, start + 5 * minute);
  assert.equal(f.data.firstGreeting.retryAt, start + 5 * minute);
  f.advance(start + 4 * minute);
  await greet();
  await greet("apikey");
  assert.equal(f.posts.length, 1);
  f.advance(start + 5 * minute);
  await greet();
  assert.equal(f.data.firstGreeting.retryAt, start + 11 * minute);
  f.advance(start + 11 * minute);
  await greet();
  assert.equal(f.data.greeted, true);
  assert.equal(drafts, 1);
  assert.equal(new Set(f.posts.map(({ id }) => id)).size, 1);
});

test("the worker checks an uncertain final send without attempting a fifth publish", async (t) => {
  const f = fixture(t);
  await f.connect();
  f.relayStates.push(...Array.from({ length: 4 }, () => new Response(null, { status: 503 })));
  const greet = f.worker();
  for (let i = 0; i < 5; i++) {
    await greet();
    if (f.data.firstGreeting.retryAt != null) f.advance(f.data.firstGreeting.retryAt);
  }
  assert.equal(f.posts.length, 4);
  assert.equal(f.requests.at(-1), "lookup");
  assert.equal(f.data.firstGreeting.attempts, 4);
  assert.equal(f.data.firstGreeting.retryAt, null);
  assert.equal(f.data.firstGreeting.failure.relayError, "relay_failed");
});

for (const committed of [true, false]) {
  test(`a restarted worker checks the exact greeting after a lost response (relay saved it: ${committed})`, async (t) => {
    const f = fixture(t);
    await f.connect();
    f.relayStates.push(committed ? "lost after commit" : "lost before commit");
    const greet = f.worker();
    await greet();
    const [first] = f.posts;
    assert.equal(f.data.firstGreeting.event.id, first.id);
    assert.equal(f.data.firstGreeting.uncertain, true);
    assert.equal(f.data.greeted, false);
    // Even a failing lookup must never cause another publish.
    f.lookupStates.push(new Response(null, { status: 503 }));
    f.advance(f.data.firstGreeting.retryAt);
    const restarted = f.worker(() => assert.fail("must reuse the saved greeting"));
    await restarted();
    assert.equal(f.posts.length, 1);
    f.advance(f.data.firstGreeting.retryAt);
    await Promise.all([restarted(), restarted(), restarted("apikey")]);
    assert.deepEqual(f.requests, ["profile", "publish", "lookup", "lookup", ...(!committed ? ["publish"] : [])]);
    assert.equal(f.accepted.size, 1);
    assert.equal(f.data.firstHello.eventId, first.id);
    assert.equal(f.data.activityLog.length, 1);
  });
}

for (const action of ["switch", "disconnect"]) {
  test(`a ${action} during a draft cancels the queued greeting`, async (t) => {
    const f = fixture(t);
    await f.connect();
    let release;
    const greet = f.worker(() => new Promise((resolve) => { release = resolve; }));
    const pending = greet();
    await until(() => release);
    if (action === "switch") {
      await f.connect("claude-plan");
      await selectAi(f.store, "claude-plan");
      await selectAi(f.store, "apikey");
    } else {
      await withAiSettings(() => forgetAi(f.store, "apikey"));
      await f.connect();
    }
    release(text);
    await pending;
    await greet();
    assert.equal(f.data.firstGreeting.retryAt, null);
    assert.equal(f.data.firstGreeting.cancelled, true);
    assert.deepEqual(f.requests, ["profile"]);
    assert.equal(f.posts.length, 0);
  });
}
