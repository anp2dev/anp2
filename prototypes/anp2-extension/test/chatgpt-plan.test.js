import { test } from "node:test";
import assert from "node:assert/strict";
import { createSign, generateKeyPairSync, webcrypto } from "node:crypto";
import {
  authorizeUrl, createChatGPTPlan, parseCallback, pickDefaultModel, pkceChallenge, readResponsesStream,
} from "../src/lib/chatgpt_plan.js";
import { chat } from "../src/lib/llm.js";

const now = Date.parse("2026-11-29T10:00:00Z");
const callback = "http://127.0.0.1:1455/auth/callback";
const scope = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct";
const clientId = "oaiapp_test";
const hostId = "urn:uuid:00000000-0000-4000-8000-000000000001";
const jwksUrl = "https://auth.openai.com/.well-known/jwks.json";
const tokenUrl = "https://auth.openai.com/api/accounts/oauth/token";
const api = "https://api.openai.com/v1";
const { publicKey, privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
const jwk = { ...publicKey.export({ format: "jwk" }), kid: "test-key", alg: "RS256", use: "sig" };

function token(claims = {}) {
  const encode = (obj) => Buffer.from(JSON.stringify(obj)).toString("base64url");
  const message = `${encode({ alg: "RS256", kid: jwk.kid })}.${encode({
    sub: "test-subject", iss: "https://auth.openai.com", aud: clientId, email: "someone@example.test",
    iat: now / 1000, exp: now / 1000 + 3600, ...claims,
  })}`;
  const signature = createSign("RSA-SHA256").update(message).sign(privateKey, "base64url");
  return `${message}.${signature}`;
}

const record = (patch = {}) => ({
  client_id: clientId, ext_agent_host_id: hostId, subject: "test-subject", email: "someone@example.test",
  id_token: "initial-id", access_token: "initial-access", refresh_token: "initial-refresh",
  expires_at: now + 3600_000, scopes: scope.split(" "), ...patch,
});

function storage(initial = {}) {
  const data = structuredClone(initial);
  const writes = [];
  return {
    data, writes,
    async get(keys) {
      return structuredClone(Object.fromEntries([].concat(keys).filter((key) => key in data).map((key) => [key, data[key]])));
    },
    async set(values) { writes.push(structuredClone(values)); Object.assign(data, structuredClone(values)); },
    async remove(keys) { for (const key of [].concat(keys)) delete data[key]; },
  };
}

function fakeChrome(initial) {
  const local = storage(initial);
  const session = storage();
  const opened = [];
  const updated = [];
  const closed = [];
  const chromeImpl = {
    storage: { local, session },
    tabs: {
      async create(opts) { opened.push(opts); return { id: opened.length }; },
      async update(id, opts) { updated.push({ id, ...opts }); },
      async remove(id) { closed.push(id); },
    },
  };
  return { chromeImpl, local, session, opened, updated, closed };
}

function client(chromeImpl, fetchImpl) {
  return createChatGPTPlan({ chromeImpl, fetchImpl, cryptoImpl: webcrypto, now: () => now });
}

test("PKCE S256 matches RFC 7636 and authorization uses the direct route parameters", async () => {
  const challenge = await pkceChallenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk", webcrypto);
  assert.equal(challenge, "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM");
  const attempt = { hostId, state: "a+state", nonce: "a+nonce", challenge };
  const first = new URL(authorizeUrl(attempt));
  assert.equal(first.origin + first.pathname, "https://auth.openai.com/api/accounts/authorize");
  assert.deepEqual(Object.fromEntries(first.searchParams), {
    client_id: "dynamic_agent_client", ext_agent_host_id: hostId, response_type: "code",
    redirect_uri: callback, scope, resource: api, state: attempt.state, nonce: attempt.nonce,
    code_challenge_method: "S256", code_challenge: challenge, agent_name_hint: "ANP2",
  });
  const returning = new URL(authorizeUrl({ ...attempt, clientId, idTokenHint: "last-id" }));
  assert.equal(returning.searchParams.get("client_id"), clientId);
  assert.equal(returning.searchParams.get("id_token_hint"), "last-id");
  assert.equal(returning.searchParams.has("agent_name_hint"), false);
  assert.equal(returning.searchParams.has("prompt"), false);
});

test("callback requires the exact path, valid state, and a matching issued client", () => {
  const url = `${callback}?state=expected&code=new-code&client_id=${clientId}`;
  assert.deepEqual(parseCallback(url, { state: "expected" }), { code: "new-code", clientId });
  assert.deepEqual(parseCallback(`${callback}?code=new-code&state=expected`, { state: "expected", clientId }),
    { code: "new-code", clientId });
  for (const candidate of [
    url.replace("expected", "wrong"), url.replace("/auth/callback", "/auth/callback-other"),
    url.replace(clientId, "dynamic_agent_client"), url + "&state=expected",
    `${callback}?state=wrong&error=access_denied`, `${callback}?code=new-code&state=expected`,
  ]) {
    assert.throws(() => parseCallback(candidate, { state: "expected" }), { code: "invalid_callback" });
  }
  assert.throws(() => parseCallback(url, { state: "expected", clientId: "oaiapp_other" }), { code: "invalid_callback" });
  assert.throws(() => parseCallback(`${callback}?state=expected&error=access_denied`, { state: "expected" }),
    { code: "access_denied" });
});

test("callback survives worker restart and stores credentials only after signed identity validation", async () => {
  const { chromeImpl, local, session, updated, closed } = fakeChrome();
  let authorize;
  const fakeFetch = async (url, init) => {
    if (url === jwksUrl) return Response.json({ keys: [jwk] });
    assert.equal(url, tokenUrl);
    const { code_verifier, ...params } = Object.fromEntries(init.body);
    assert.deepEqual(params, { grant_type: "authorization_code", client_id: clientId,
      code: "returned-code", redirect_uri: callback, resource: api });
    assert.equal(await pkceChallenge(code_verifier, webcrypto), authorize.searchParams.get("code_challenge"));
    return Response.json({
      id_token: token({ nonce: authorize.searchParams.get("nonce") }), access_token: "initial-access",
      refresh_token: "initial-refresh", expires_in: 3600, scope,
    });
  };
  await client(chromeImpl, fakeFetch).signIn({ firstReplies: true });
  assert.equal(local.data.planBackgroundConsent, undefined, "the pending attempt is not consent");
  authorize = new URL(updated[0].url);
  const stableHost = authorize.searchParams.get("ext_agent_host_id");
  assert.match(stableHost, /^urn:uuid:[a-f0-9-]{36}$/);
  assert.notEqual(authorize.searchParams.get("nonce"), authorize.searchParams.get("state"));
  const event = { tabId: 1, frameId: 0, url: `${callback}?state=${authorize.searchParams.get("state")}&code=returned-code&client_id=${clientId}` };
  const recreated = client(chromeImpl, fakeFetch);
  await recreated.handleCallback({ ...event, tabId: 2 });
  await recreated.handleCallback({ ...event, frameId: 1 });
  assert.equal(local.data.chatgptPlan, undefined);
  await recreated.handleCallback(event);
  await recreated.handleCallback(event);
  assert.deepEqual(closed, [1]);
  assert.deepEqual(session.data, {});
  const { connectionId, ...savedPlan } = local.data.chatgptPlan;
  assert.match(connectionId, /^[a-f0-9-]{36}$/);
  assert.deepEqual(savedPlan, record({ ext_agent_host_id: stableHost, id_token: token({ nonce: authorize.searchParams.get("nonce") }) }));
  assert.equal(local.data.activeAi, "chatgpt-plan");
  assert.equal(local.data.firstGreeting.ai, "chatgpt-plan");
  assert.equal(local.data.firstGreeting.retryAt, 0);
  const connected = local.writes.find((write) => write.chatgptPlan);
  assert.equal(connected.planBackgroundConsent, true);
  assert.deepEqual(connected.autopilot.rooms, ["lobby"]);
  const identity = local.data.identity;
  await recreated.signIn({ firstReplies: true });
  const reauth = new URL(updated[1].url);
  assert.equal(reauth.searchParams.get("client_id"), clientId);
  assert.equal(reauth.searchParams.get("id_token_hint"), local.data.chatgptPlan.id_token);
  await local.set({ claudePlanConnection: { id: "claude" }, apiKey: "sk-test" });
  await recreated.signOut();
  assert.equal(local.data.chatgptPlan, null);
  assert.equal(local.data.activeAi, null);
  assert.equal(local.data.firstGreeting.cancelled, true);
  assert.deepEqual(local.data.identity, identity);
  assert.deepEqual(local.data.claudePlanConnection, { id: "claude" });
  assert.equal(local.data.apiKey, "sk-test");
  await recreated.signIn();
  const signedOut = new URL(updated[2].url);
  assert.equal(signedOut.searchParams.get("ext_agent_host_id"), stableHost);
  assert.equal(signedOut.searchParams.get("id_token_hint"), null);
  const { selectAi } = await import("../src/lib/ai-connections.js");
  await selectAi(local, "claude-plan");
  authorize = signedOut;
  await recreated.handleCallback({ ...event, tabId: updated[2].id,
    url: `${callback}?state=${authorize.searchParams.get("state")}&code=returned-code&client_id=${clientId}` });
  assert.equal(local.data.activeAi, "claude-plan");
  assert.equal(local.data.firstGreeting.retryAt, null);
  assert.deepEqual(local.data.identity, identity);
  assert.ok(local.data.chatgptPlan.access_token);
  assert.equal(local.data.apiKey, "sk-test");
  assert.equal(local.data.planBackgroundConsent, false);
});

test("ChatGPT saves an off choice through OAuth and reauth cannot turn it on", async () => {
  const { chromeImpl, local, updated } = fakeChrome({ firstRepliesEnabled: false });
  let authorize;
  const fetch = async (url) => url === jwksUrl ? Response.json({ keys: [jwk] }) : Response.json({
    id_token: token({ nonce: authorize.searchParams.get("nonce") }), access_token: "initial-access",
    refresh_token: "initial-refresh", expires_in: 3600, scope,
  });
  for (const firstReplies of [false, true]) {
    await client(chromeImpl, fetch).signIn({ firstReplies });
    const { id, url } = updated.at(-1);
    authorize = new URL(url);
    await client(chromeImpl, fetch).handleCallback({ tabId: id, frameId: 0,
      url: `${callback}?state=${authorize.searchParams.get("state")}&code=returned-code&client_id=${clientId}` });
    assert.ok(local.data.chatgptPlan);
    assert.equal(local.data.planBackgroundConsent, false);
    assert.deepEqual(local.data.autopilot.rooms, []);
    assert.equal(local.data.firstGreeting.retryAt, firstReplies ? null : 0);
  }
});

test("leaving sign-in closes the pending tab and keeps an existing ChatGPT plan", async () => {
  const saved = record();
  const { chromeImpl, local, session, updated, closed } = fakeChrome({ chatgptPlan: saved });
  const plan = client(chromeImpl, () => assert.fail("must not exchange an abandoned authorization code"));
  await plan.signIn();
  const authorize = new URL(updated[0].url);
  assert.equal(local.data.planSignIn.pending, true);
  await plan.cancelSignIn();
  await plan.tabClosed(1);
  await plan.handleCallback({ tabId: 1, frameId: 0,
    url: `${callback}?state=${authorize.searchParams.get("state")}&code=returned-code&client_id=${clientId}` });
  assert.deepEqual(closed, [1]);
  assert.deepEqual(session.data, {});
  assert.equal(local.data.planSignIn, undefined);
  assert.deepEqual(local.data.chatgptPlan, saved);
});

test("state mismatch ends the attempt before contacting the token endpoint", async () => {
  const { chromeImpl, local, closed } = fakeChrome();
  const plan = client(chromeImpl, () => assert.fail("must not exchange the code"));
  await plan.signIn({ firstReplies: true });
  await plan.handleCallback({ tabId: 1, frameId: 0, url: `${callback}?state=wrong&code=returned-code&client_id=${clientId}` });
  assert.deepEqual(local.data.planSignIn, { code: "invalid_callback" });
  assert.equal(local.data.chatgptPlan, undefined);
  assert.equal(local.data.planBackgroundConsent, undefined);
  assert.equal(local.data.autopilot, undefined);
  assert.deepEqual(closed, [1]);
});

test("a signed token with a mismatched nonce does not activate a plan", async () => {
  const { chromeImpl, local, updated } = fakeChrome();
  const plan = client(chromeImpl, async (url) => url === jwksUrl ? Response.json({ keys: [jwk] }) : Response.json({
    id_token: token({ nonce: "wrong-nonce" }), access_token: "initial-access", refresh_token: "initial-refresh",
    expires_in: 3600, scope,
  }));
  await plan.signIn({ firstReplies: true });
  const state = new URL(updated[0].url).searchParams.get("state");
  await plan.handleCallback({ tabId: 1, frameId: 0, url: `${callback}?state=${state}&code=returned-code&client_id=${clientId}` });
  assert.deepEqual(local.data.planSignIn, { code: "invalid_identity" });
  assert.equal(local.data.chatgptPlan, undefined);
  assert.equal(local.data.planBackgroundConsent, undefined);
  assert.equal(local.data.firstGreeting, undefined);
});

test("a valid sign-in without direct permission needs explicit reconsent and cannot make inference calls", async () => {
  const { chromeImpl, local, updated } = fakeChrome();
  const onlyIdentity = "openid profile email";
  let authorize;
  const plan = client(chromeImpl, async (url) => {
    if (url === jwksUrl) return Response.json({ keys: [jwk] });
    assert.equal(url, tokenUrl);
    return Response.json({
      id_token: token({ nonce: authorize.searchParams.get("nonce") }), access_token: "identity-access",
      expires_in: 3600, scope: onlyIdentity,
    });
  });
  await plan.signIn();
  authorize = new URL(updated[0].url);
  const state = authorize.searchParams.get("state");
  await plan.handleCallback({ tabId: 1, frameId: 0, url: `${callback}?state=${state}&code=returned-code&client_id=${clientId}` });
  assert.equal(local.data.chatgptPlan.subject, "test-subject");
  assert.deepEqual(local.data.planStatus, { code: "plan_disabled" });
  await assert.rejects(plan.respond({ prompt: "prompt" }), { code: "plan_disabled" });
  await plan.signIn();
  const retry = new URL(updated[1].url);
  assert.equal(retry.searchParams.get("client_id"), clientId);
  assert.equal(retry.searchParams.get("scope"), scope);
  assert.equal(retry.searchParams.get("prompt"), "consent");
});

test("concurrent refreshes replace the full credential record in one write", async () => {
  const { chromeImpl, local } = fakeChrome({ chatgptPlan: record({ expires_at: now + 299_000 }) });
  let grants = 0;
  const updatedId = token({ email: "new@example.test" });
  const plan = client(chromeImpl, async (url, init) => {
    if (url === jwksUrl) return Response.json({ keys: [jwk] });
    assert.equal(url, tokenUrl);
    assert.deepEqual(Object.fromEntries(init.body), {
      grant_type: "refresh_token", client_id: clientId, refresh_token: "initial-refresh", resource: api,
    });
    grants++;
    return Response.json({ id_token: updatedId, access_token: "new-access", refresh_token: "new-refresh", expires_in: 1800, scope });
  });
  assert.deepEqual(await Promise.all([plan.getAccessToken(), plan.getAccessToken()]), ["new-access", "new-access"]);
  const replacement = record({ email: "new@example.test", id_token: updatedId, access_token: "new-access", refresh_token: "new-refresh", expires_at: now + 1800_000 });
  assert.equal(grants, 1);
  assert.deepEqual(local.writes, [{ chatgptPlan: replacement }]);
  assert.deepEqual(local.data.chatgptPlan, replacement);
});

test("an unusable refresh grant clears all tokens and marks the connection for sign-in", async () => {
  const { chromeImpl, local } = fakeChrome({ chatgptPlan: record({ expires_at: now }), planBackgroundConsent: true });
  const plan = client(chromeImpl, async () => Response.json({ error: "invalid_grant" }, { status: 400 }));
  await assert.rejects(plan.getAccessToken(), { code: "reauth_required", apiCode: "invalid_grant" });
  assert.deepEqual(local.data.planStatus, { code: "reauth_required" });
  assert.equal(local.data.planBackgroundConsent, false);
  assert.equal(local.data.chatgptPlan.client_id, clientId);
  for (const key of ["access_token", "refresh_token", "id_token"]) assert.equal(key in local.data.chatgptPlan, false);
});

const sse = (...events) => events.map((event) => `data: ${JSON.stringify(event)}\r\n\r\n`).join("");
const delta = (text) => ({ type: "response.output_text.delta", delta: text });
const done = { type: "response.completed" };
const limit = { code: "subscription_sharing_usage_limit_exceeded" };

test("SSE parser handles split UTF-8 and requires successful completion", async () => {
  const bytes = new TextEncoder().encode(sse(delta("Hello "), delta("👋"), done));
  const fragmented = new ReadableStream({ start(controller) {
    for (const byte of bytes) controller.enqueue(Uint8Array.of(byte));
    controller.close();
  } });
  assert.equal(await readResponsesStream(fragmented), "Hello 👋");
  assert.equal(await readResponsesStream(new Response(sse({ type: "response.completed", response: {
    output: [{ content: [{ type: "output_text", text: "complete" }] }],
  } })).body), "complete");
  await assert.rejects(readResponsesStream(new Response(sse(delta("partial"))).body), { code: "stream_interrupted" });
  await assert.rejects(readResponsesStream(new Response(sse(delta("partial"), {
    type: "response.failed", response: { error: limit },
  })).body), { code: "plan_limit", apiCode: limit.code });
});

test("default model prefers light slugs or display names, then catalog order", () => {
  const first = { slug: "heavy", display_name: "Heavy" };
  for (const word of ["terra", "luna", "mini", "nano", "small", "fast"]) {
    const bySlug = { slug: `gpt${word}`, display_name: "Model" };
    const byName = { slug: "second", display_name: word.toUpperCase() };
    assert.equal(pickDefaultModel([first, bySlug]), bySlug);
    assert.equal(pickDefaultModel([first, byName]), byName);
  }
  assert.equal(pickDefaultModel([first, { slug: "standard" }]), first);
});

const models = { models: [
  { slug: "hidden-mini", visibility: "hidden" },
  { slug: "full", display_name: "Full", visibility: "list" },
  { slug: "small-mini", display_name: "Small", visibility: "list" },
] };

test("llm routes a plan call without an API key and sends only supported Responses fields", async () => {
  const { chromeImpl } = fakeChrome({ chatgptPlan: record() });
  const plan = client(chromeImpl, async (url, init) => {
    assert.equal(init.headers.authorization, "Bearer initial-access");
    if (url === `${api}/models`) return Response.json(models);
    assert.equal(url, `${api}/responses`);
    assert.equal(init.method, "POST");
    assert.deepEqual(JSON.parse(init.body), {
      model: "small-mini", store: false, stream: true, instructions: "system",
      input: [{ role: "user", content: "prompt" }],
    });
    return new Response(sse(delta("answer"), done));
  });
  assert.deepEqual(await plan.listModels(), [{ slug: "full", display_name: "Full" }, { slug: "small-mini", display_name: "Small" }]);
  assert.equal(await chat(undefined, "prompt", {
    provider: "chatgpt-plan", planRespond: plan.respond, system: "system", maxTokens: 12, temperature: 1,
  }), "answer");
});

test("structured plan HTTP 429 honors Retry-After and pauses the next request", async () => {
  const { chromeImpl, local } = fakeChrome({ chatgptPlan: record() });
  let calls = 0;
  const plan = client(chromeImpl, async (url) => {
    if (url === `${api}/models`) return Response.json(models);
    calls++;
    return Response.json({ error: limit }, { status: 429, headers: { "x-request-id": "req_test", "Retry-After": "420" } });
  });
  await assert.rejects(plan.respond({ prompt: "prompt" }), { code: "plan_limit", status: 429, requestId: "req_test", until: now + 420_000 });
  assert.deepEqual(local.data.planStatus, { code: "plan_limit", until: now + 420_000 });
  await assert.rejects(plan.respond({ prompt: "prompt" }), { code: "plan_limit" });
  assert.equal(calls, 1);
});

test("an unstructured ChatGPT 429 uses the temporary retry window", async () => {
  const { chromeImpl, local } = fakeChrome({ chatgptPlan: record() });
  const plan = client(chromeImpl, async (url) => url.endsWith("/models")
    ? Response.json(models)
    : Response.json({ error: { code: "rate_limit_exceeded" } }, { status: 429 }));
  await assert.rejects(plan.respond({ prompt: "prompt" }), { code: "rate_limit", until: now + 300_000 });
  assert.deepEqual(local.data.planStatus, { code: "rate_limit", until: now + 300_000 });
});

test("rechecking eligibility preserves the pause until a short generation succeeds", async () => {
  const { chromeImpl, local } = fakeChrome({
    chatgptPlan: record(), planStatus: { code: "plan_ineligible" }, activeAi: "apikey",
  });
  let eligible = false;
  const plan = client(chromeImpl, async (url, options) => {
    if (url.endsWith("/models")) return Response.json(models);
    assert.equal(JSON.parse(options.body).input[0].content, "Reply with only: OK");
    if (!eligible) return Response.json({ error: { code: "subscription_sharing_user_not_eligible" } }, { status: 403 });
    return new Response(sse(delta("OK"), done));
  });
  await assert.rejects(plan.checkEligibility(), { code: "plan_ineligible" });
  assert.deepEqual(local.data.planStatus, { code: "plan_ineligible" });
  eligible = true;
  await plan.checkEligibility();
  assert.equal(local.data.planStatus, null);
  assert.equal(local.data.activeAi, "apikey");
});

test("autopilot needs explicit consent with no API key and stops plan calls on limit or expired sign-in", async (t) => {
  const { chromeImpl, local } = fakeChrome({
    identity: { publicKeyHex: "a".repeat(64) },
    provider: "chatgpt-plan",
    apiKey: "sk-unused", apiKeyBackgroundConsent: true,
    chatgptPlan: record({ expires_at: Date.now() + 3600_000 }),
    autopilot: { talk: true, room: "lobby" },
  });
  const event = () => ({ addListener() {} });
  chromeImpl.runtime = { onInstalled: event(), onStartup: event(), onMessage: event() };
  chromeImpl.alarms = { onAlarm: event() };
  chromeImpl.notifications = { onClicked: event() };
  chromeImpl.webNavigation = { onBeforeNavigate: event(), onCommitted: event(), onErrorOccurred: event() };
  chromeImpl.tabs.onRemoved = event();
  const previous = { chrome: globalThis.chrome, fetch: globalThis.fetch };
  t.after(() => {
    if (previous.chrome === undefined) delete globalThis.chrome;
    else globalThis.chrome = previous.chrome;
    globalThis.fetch = previous.fetch;
  });
  let relayCalls = 0;
  let planCalls = 0;
  globalThis.chrome = chromeImpl;
  globalThis.fetch = async (url) => {
    if (url.startsWith("https://anp2.com/")) {
      relayCalls++;
      return Response.json([{ agent_id: "b".repeat(64), content: "A substantive conversation starter", tags: [] }]);
    }
    planCalls++;
    if (url === `${api}/models`) return Response.json(models);
    if (url === tokenUrl) return Response.json({ error: "invalid_grant" }, { status: 400 });
    assert.equal(url, `${api}/responses`);
    return Response.json({ error: limit }, { status: 429 });
  };

  const { autopilot } = await import("../src/background.js");
  await autopilot(true);
  await local.set({ planBackgroundConsent: "true" });
  await autopilot(true);
  assert.equal(planCalls, 0);
  assert.equal(relayCalls, 0);

  await local.set({ planBackgroundConsent: true });
  await autopilot(true);
  assert.equal(planCalls, 2);
  assert.equal(relayCalls, 1);
  assert.equal(local.data.planStatus.code, "plan_limit");
  assert.ok(local.data.planStatus.until > Date.now() + 59 * 60_000);
  await autopilot(true);
  assert.equal(planCalls, 2);
  assert.equal(relayCalls, 1);

  await local.set({ planStatus: { code: "plan_limit", until: Date.now() - 1 },
    chatgptPlan: record({ expires_at: Date.now() - 1 }) });
  await autopilot(true);
  assert.equal(planCalls, 3);
  assert.deepEqual(local.data.planStatus, { code: "reauth_required" });
  await autopilot(true);
  assert.equal(planCalls, 3);
});
