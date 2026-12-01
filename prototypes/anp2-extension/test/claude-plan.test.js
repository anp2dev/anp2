import { migrateActiveAi, selectAi } from "../src/lib/ai-connections.js";
import { test } from "node:test";
import assert from "node:assert/strict";
import { runInNewContext } from "node:vm";
import { chat } from "../src/lib/llm.js";
import { CLAUDE_MODELS, createClaudePlan, migrateClaudePlanStorage, pageRequest } from "../src/lib/claude_plan.js";

const origin = "https://claude.ai";
const orgs = [{ uuid: "other", capabilities: ["api"] },
  { uuid: "chat-org", capabilities: ["chat"], account: { email: "operator@example.test", secret: "not exported" } }];

function pageHarness(responseFor) {
  const calls = [];
  // Chrome injects the serialized function into a separate scope.
  const run = runInNewContext(`(${pageRequest.toString()})`, {
    location: { origin }, URL, AbortController, AbortSignal, TextDecoder, setTimeout, clearTimeout,
    crypto: { randomUUID: () => "conversation-id" },
    fetch: async (url, options) => {
      calls.push({ url, ...options });
      return responseFor(url, options);
    },
  });
  return { calls, run: (action = "respond", prompt = "system\n\nprompt", account, model) =>
    run(action, prompt, Date.now() + 90_000, account, model) };
}

function stream(frames) {
  return new Response(new ReadableStream({
    start(controller) {
      for (const frame of frames) controller.enqueue(new TextEncoder().encode(frame));
      controller.close();
    },
  }), { headers: { "Content-Type": "text/event-stream" } });
}

test("Claude plan inference uses its adapter and never falls through to an API key", async () => {
  const result = await chat("sk-test", "a prompt", {
    provider: "claude-plan", system: "instructions", background: true,
    fetchImpl: async () => assert.fail("unexpected key-based request"),
    planRespond: async (input) => {
      assert.deepEqual(input, { system: "instructions", prompt: "a prompt", background: true });
      return "plan reply";
    },
  });
  assert.equal(result, "plan reply");
});

for (const [shape, frames] of [
  ["legacy", ['data: {"completion":"Hello"}\r\n\r', '\n',
    'data: {"completion":" there"}\r\n\r\ndata: [DONE]\r\n\r\n']],
  ["content block", ['event: content_block_delta\ndata: {"delta":{"type":"text_delta","text":"Hello"}}\n\n',
    'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":" there"}}\n\n',
    'data: {"type":"message_stop"}\n\ndata: {"completion":" ignored"}\n\n']],
]) {
  test(`MAIN handles ${shape} SSE and deletes the temporary conversation`, async () => {
    const { run, calls } = pageHarness((url, { method }) => {
      if (method === "GET") return Response.json(orgs);
      if (method === "DELETE") return new Response(null, { status: 204 });
      return url.endsWith("/completion") ? stream(frames) : Response.json({ uuid: "conversation-id" });
    });
    assert.equal((await run()).text, "Hello there");
    const root = origin + "/api/organizations";
    const path = root + "/chat-org/chat_conversations";
    assert.deepEqual(calls.map(({ method, url }) => [method, url]), [
      ["GET", root], ["POST", path], ["POST", path + "/conversation-id/completion"], ["DELETE", path + "/conversation-id"],
    ]);
    assert.deepEqual(JSON.parse(calls[1].body), { uuid: "conversation-id", name: "" });
    assert.equal(calls[2].headers.Accept, "text/event-stream");
    assert.deepEqual(JSON.parse(calls[2].body), { prompt: "system\n\nprompt", timezone: "UTC", attachments: [], files: [] });
    for (const call of calls) {
      assert.equal(call.credentials, "same-origin");
      assert.equal(call.mode, "same-origin");
      assert.equal(call.redirect, "error");
      assert.equal("Cookie" in call.headers, false);
    }
  });
}

test("MAIN connect returns only the display account and creates no conversation", async () => {
  const { run, calls } = pageHarness(() => Response.json(orgs));
  assert.deepEqual({ ...await run("connect") }, { account: "operator@example.test" });
  assert.equal(calls.length, 1);
});

test("MAIN requires reconnecting if the browser switches Claude accounts", async () => {
  const { run, calls } = pageHarness(() => Response.json(orgs));
  assert.deepEqual({ ...await run("respond", "prompt", "other@example.test") }, { error: "account_changed" });
  assert.equal(calls.length, 1);
});

test("Claude sends the selected model on creation and completion", async () => {
  const { run, calls } = pageHarness((url, { method }) => {
    if (method === "GET") return Response.json(orgs);
    if (method === "DELETE") return new Response(null, { status: 204 });
    if (url.endsWith("/completion")) return stream(['data: {"completion":"Hello"}\n\ndata: [DONE]\n\n']);
    return Response.json({ uuid: "conversation-id" });
  });
  const model = CLAUDE_MODELS[0].slug;
  assert.equal((await run("respond", "prompt", orgs[1].account.email, model)).text, "Hello");
  assert.deepEqual(calls.filter(({ method }) => method === "POST").map(({ body }) => JSON.parse(body).model), [model, model]);
});

test("Claude retries once without a rejected model and remembers the choice for later requests", async () => {
  const model = CLAUDE_MODELS[0].slug;
  const { run, calls } = pageHarness((url, { method, body }) => {
    if (method === "GET") return Response.json(orgs);
    if (method === "DELETE") return new Response(null, { status: 204 });
    if (!url.endsWith("/completion")) return Response.json({ uuid: "conversation-id" });
    if (JSON.parse(body).model) return Response.json({ error: { message: "Model not available for this account" } }, { status: 403 });
    return stream(['data: {"completion":"Hello"}\n\ndata: [DONE]\n\n']);
  });
  const data = {
    activeAi: "claude-plan", claudeModel: model, claudePlanConnection: { id: "current", account: orgs[1].account.email },
  };
  const chrome = chromeFixture(data);
  chrome.permissions = { contains: async () => true };
  chrome.tabs.query = async () => [{ id: 1, status: "complete", url: origin + "/" }];
  chrome.scripting = { executeScript: async ({ args: [action, prompt, , account, selected] }) =>
    [{ result: await run(action, prompt, account, selected) }] };
  const { respond } = createClaudePlan({ chromeImpl: chrome });
  assert.equal(await respond({ prompt: "prompt" }), "Hello");
  assert.deepEqual(data.claudeUnavailableModels, [model]);
  assert.deepEqual(calls.filter(({ method }) => method === "POST").map(({ body }) => JSON.parse(body).model),
    [model, model, undefined, undefined]);
  assert.equal(calls.filter(({ method }) => method === "DELETE").length, 2);
  calls.length = 0;
  assert.equal(await respond({ prompt: "prompt" }), "Hello");
  assert.deepEqual(calls.filter(({ method }) => method === "POST").map(({ body }) => JSON.parse(body).model),
    [undefined, undefined]);
});

test("MAIN maps HTTP and SSE errors to the plan status codes", async () => {
  for (const [status, message, code] of [
    [401, "login", "reauth_required"], [403, "denied", "reauth_required"],
    [429, "", "rate_limit"], [400, "rate_limit_error", "rate_limit"],
    [429, '{"error":{"type":"usage_limit_error"}}', "plan_limit"],
    [200, '{"type":"rate_limit_error"}', "rate_limit"],
    [500, "internal error", "plan_unavailable"],
  ]) {
    const { run } = pageHarness(() => new Response(message, { status }));
    assert.deepEqual({ ...await run() }, { error: code });
  }

  const { run, calls } = pageHarness((url, { method }) => {
    if (method === "GET") return Response.json(orgs);
    if (url.endsWith("/completion")) return stream([
      'data: {"completion":"partial"}\n\n',
      'event: error\ndata: {"error":{"type":"rate_limit_error","message":"Please wait"}}\n\n',
    ]);
    return Response.json({});
  });
  assert.deepEqual({ ...await run() }, { error: "rate_limit" });
  assert.equal(calls.at(-1).method, "DELETE");
});

const extensionRoot = "chrome-extension://test/";
const event = () => {
  const listeners = new Set();
  return {
    addListener: (fn) => listeners.add(fn), removeListener: (fn) => listeners.delete(fn),
    emit: (...args) => { for (const fn of listeners) fn(...args); },
  };
};
function chromeFixture(data) {
  const local = {
    get: async (keys) => Object.fromEntries(keys.map((key) => [key, data[key]])),
    set: async (changes) => Object.assign(data, changes),
    remove: async (keys) => { for (const key of keys) delete data[key]; },
  };
  return {
    storage: { local },
    runtime: { getURL: (file) => extensionRoot + file, onInstalled: event(), onMessage: event(), onConnect: event() },
    webNavigation: { onBeforeNavigate: event(), onCommitted: event(), onErrorOccurred: event() },
    alarms: { onAlarm: event() },
    notifications: { onClicked: event() },
    tabs: { onRemoved: event() },
  };
}

test("background stays read-only without exact consent and uses the shipped runner after opt-in", async (t) => {
  const data = { identity: { publicKeyHex: "a".repeat(64) }, provider: "claude-plan",
    claudePlanConnection: { id: "current" }, autopilot: { talk: true, room: "lobby" }, planBackgroundConsent: true };
  const chrome = chromeFixture(data);
  const previous = globalThis.chrome;
  globalThis.chrome = chrome;
  t.after(() => { if (previous === undefined) delete globalThis.chrome; else globalThis.chrome = previous; });

  let relayCalls = 0, inferences = 0;
  t.mock.method(globalThis, "fetch", async (url) => {
    assert.ok(url.startsWith("https://anp2.com/"));
    relayCalls++;
    return Response.json([{ agent_id: "b".repeat(64), content: "A substantive conversation starter", tags: [] }]);
  });
  chrome.tabs.create = async ({ url, active }) => {
    assert.equal(active, false);
    assert.ok(url.startsWith(extensionRoot + "plan-runner.html#"));
    const [path, nonce] = url.split("#");
    const port = {
      name: nonce, sender: { url: path, tab: { id: 79 } }, onMessage: event(), onDisconnect: event(),
      postMessage: (input) => {
        inferences++;
        assert.equal(input.background, true);
        assert.equal(input.connectionId, "current");
        port.onMessage.emit({ value: "SKIP" });
      },
      disconnect() {},
    };
    queueMicrotask(() => chrome.runtime.onConnect.emit(port));
    return { id: 79 };
  };
  chrome.tabs.remove = async (id) => assert.equal(id, 79);

  const { autopilot } = await import("../src/background.js");
  await autopilot(true);
  data.claudePlanBackgroundConsent = "true";
  await autopilot(true);
  assert.deepEqual([relayCalls, inferences], [0, 0]);
  data.claudePlanBackgroundConsent = true;
  await autopilot(true);
  data.autopilot = { talk: true };
  await autopilot(true);
  assert.deepEqual([relayCalls, inferences], [2, 2]);
  data.claudePlanStatus = { code: "reauth_required" };
  await autopilot(true);
  assert.equal(inferences, 2);
});

test("Claude provider separates consent from ChatGPT, checks it after inference, and forgets selection", async () => {
  const data = { provider: "openai", mode: "apikey", apiKey: "sk-test", identity: { publicKeyHex: "a".repeat(64) },
    planBackgroundConsent: true };
  const chrome = chromeFixture(data);
  const host = { origins: ["https://claude.ai/*"] };
  let requests = 0, injections = 0;
  chrome.permissions = {
    request: async (query) => { assert.deepEqual(query, host); requests++; return true; },
    contains: async (query) => { assert.deepEqual(query, host); return true; },
  };
  const readyTab = { id: 42, status: "complete", url: origin + "/", pinned: true };
  let opens = 0;
  chrome.tabs.query = async () => opens ? [readyTab] : [];
  chrome.tabs.create = async (options) => {
    assert.deepEqual(options, { url: origin + "/", active: false, pinned: true });
    opens++;
    return { id: 42, status: "loading" };
  };
  chrome.tabs.onUpdated = event();
  chrome.tabs.get = async () => readyTab;
  chrome.scripting = { executeScript: async (details) => {
    injections++;
    assert.equal(details.world, "MAIN");
    assert.deepEqual(details.target, { tabId: 42 });
    const [action, prompt, , account] = details.args;
    if (action === "connect") return [{ result: { account: "operator@example.test" } }];
    assert.equal(prompt, "system\n\nprompt");
    assert.equal(account, "operator@example.test");
    return [{ result: { text: "text" } }];
  } };

  const plan = createClaudePlan({ chromeImpl: chrome });
  const input = { system: "system", prompt: "prompt" };
  await plan.connect({});
  assert.equal(data.claudePlanConnection.account, "operator@example.test");
  assert.equal(data.claudePlanBackgroundConsent, false);
  assert.equal(data.activeAi, "apikey");
  await assert.rejects(plan.respond(input), { code: "reauth_required" });
  await selectAi(chrome.storage["local"], "claude-plan");
  await assert.rejects(plan.respond({ ...input, background: true }), { code: "consent_required" });
  assert.equal(await plan.respond(input), "text");
  await plan.setConsent(true);
  const execute = chrome.scripting.executeScript;
  chrome.scripting.executeScript = async (details) => {
    const result = await execute(details);
    await plan.setConsent(false);
    return result;
  };
  await assert.rejects(plan.respond({ ...input, background: true }), { code: "consent_required" });
  await plan.signOut();
  assert.equal(data.activeAi, null);
  assert.equal(data.identity.publicKeyHex, "a".repeat(64));
  assert.equal(data.claudePlanConnection, null);
  assert.equal(data.apiKey, "sk-test");
  assert.deepEqual([requests, opens, injections], [1, 1, 3]);
});

test("storage migration preserves existing Claude connections and runs once", async () => {
  const connection = { id: "current", account: "operator@example.test" };
  const status = { code: "plan_limit", until: 123 };
  const previous = { provider: "openai", mode: "apikey", hadIdentity: true };
  const data = { provider: "claude-plan", mode: "claude-plan",
    devPlanConnection: connection, devPlanStatus: status, devPlanPrevious: previous,
    devPlanBackgroundConsent: true, claudePlanBackgroundConsent: false };
  const { storage: { local } } = chromeFixture(data);
  await migrateClaudePlanStorage(local);
  assert.deepEqual(data, { provider: "claude-plan", mode: "claude-plan",
    claudePlanConnection: connection, claudePlanStatus: status, claudePlanPrevious: previous,
    claudePlanBackgroundConsent: false });
  await migrateClaudePlanStorage({ ...local, set: () => assert.fail("unexpected write"),
    remove: () => assert.fail("unexpected removal") });
});

test("legacy API-key selection and reply opt-in migrate without affecting either plan", async () => {
  const data = {
    provider: "openrouter", mode: "apikey", apiKey: "sk-legacy", autopilot: { talk: true, room: "lobby" },
    chatgptPlan: { client_id: "chatgpt" }, claudePlanConnection: { id: "claude" },
  };
  const { storage: { local } } = chromeFixture(data);
  await migrateActiveAi(local);
  assert.equal(data.activeAi, "apikey");
  assert.equal(data.apiProvider, "openrouter");
  assert.equal(data.apiKeyBackgroundConsent, true);
  assert.deepEqual(data.autopilot.rooms, ["lobby"]);
  await selectAi(local, "chatgpt-plan");
  assert.deepEqual(data.autopilot.rooms, []);
  await migrateActiveAi(local);
  assert.equal(data.activeAi, "chatgpt-plan");
  await selectAi(local, "apikey");
  assert.deepEqual(data.autopilot.rooms, ["lobby"]);
});
