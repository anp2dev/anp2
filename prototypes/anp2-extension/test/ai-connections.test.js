import { test } from "node:test";
import assert from "node:assert/strict";
import { announcePendingDeclaration, API_KEY, automaticAgentName, connectionSettings, offersFirstReplies } from "../src/lib/ai-connections.js";

const agentId = "0123456789abcdef".repeat(4);
const keypair = { publicKeyHex: agentId };
const profile = { name: "guest-0123456789ab", description: "A test agent", model_family: "openai", languages: ["en"] };
const legacy = { ...profile, name: "anp2-agent-01234567" };
const fallback = { ...profile, name: "companion-0123456789ab" };
const caps = [{ id: "summarize" }];
const refused = new Error('publish failed: HTTP 409: {"error":"name_unavailable","detail":"This name is not available. Choose another name."}');

function declaration(pendingDeclare, { profileErrors = [], capsErrors = [] } = {}) {
  const data = { identity: keypair, pendingDeclare };
  const store = {
    async get(keys) { return structuredClone(Object.fromEntries(keys.map((key) => [key, data[key]]))); },
    async set(values) { Object.assign(data, structuredClone(values)); },
    async remove(keys) { for (const key of keys) delete data[key]; },
  };
  const profiles = [], capabilities = [];
  const identity = {
    agentId,
    async declareProfile(value) {
      profiles.push(value);
      const error = profileErrors.shift();
      if (error) throw error;
    },
    async declareCapability(value) {
      capabilities.push(value);
      const error = capsErrors.shift();
      if (error) throw error;
    },
  };
  return { data, profiles, capabilities, run: () => announcePendingDeclaration(store, identity) };
}

test("new connections are named after their key and existing identities keep their profiles", async () => {
  assert.equal(automaticAgentName(agentId), profile.name);
  const settings = await connectionSettings({ identityDraft: keypair }, API_KEY);
  assert.equal(settings.pendingDeclare.profile.name, profile.name);
  assert.equal(settings.firstGreeting.ai, API_KEY);
  const existing = await connectionSettings({ identity: keypair }, API_KEY);
  assert.equal(existing.pendingDeclare, undefined);
  assert.equal(existing.firstGreeting, undefined);
  const legacy = await connectionSettings({ identity: keypair, greeted: false }, API_KEY);
  assert.equal(legacy.firstGreeting, undefined);
});

test("a stale first-replies choice cannot opt in an updater, second AI, former connection or external link", async () => {
  const autopilot = { pace: "med", caps: { talkPerDay: 12 }, rooms: ["studio"] };
  for (const saved of [
    { skipFirstReplies: true, identityDraft: keypair },
    { chatgptPlan: {}, activeAi: "chatgpt-plan", identity: keypair, planBackgroundConsent: true },
    { identity: keypair, activeAi: null, apiKeyBackgroundConsent: false },
    { identity: keypair, mode: "mcp", mcpClient: "claude", mcpLinks: [{ agentId }] },
  ]) {
    assert.equal(offersFirstReplies(saved, API_KEY), false);
    const updates = await connectionSettings({ ...saved, autopilot }, API_KEY, { firstReplies: true });
    assert.equal(updates.apiKeyBackgroundConsent, undefined);
    assert.ok(!updates.autopilot?.rooms.includes("lobby"));
    if (updates.autopilot) {
      assert.equal(updates.autopilot.pace, autopilot.pace);
      assert.deepEqual(updates.autopilot.caps, autopilot.caps);
    }
  }
});

test("a refused name saved by 1.0.1 falls back to the guest name", async () => {
  const { data, profiles, capabilities, run } = declaration({ profile: legacy, caps }, { profileErrors: [refused] });
  await run();
  await run();
  assert.deepEqual(profiles, [legacy, profile]);
  assert.deepEqual(capabilities, [caps]);
  assert.equal(data.pendingDeclare, undefined);
});

test("a refused chosen name tries both automatic names at most once", async () => {
  const chosen = { ...profile, name: "Taken name" };
  const { data, profiles, capabilities, run } = declaration({ profile: chosen, caps }, {
    profileErrors: [refused, refused, refused],
  });
  await run();
  await run();
  assert.deepEqual(profiles, [chosen, profile, fallback]);
  assert.deepEqual(capabilities, [caps]);
  assert.equal(data.pendingDeclare, undefined);
});

test("a 400 name_invalid tries fallbacks and keeps the final refusal for the name field", async () => {
  const invalid = new Error('publish failed: HTTP 400: {"error":"name_invalid"}');
  const chosen = { ...profile, name: "Новое имя" };
  const { data, profiles, capabilities, run } = declaration({ profile: chosen, caps }, {
    profileErrors: [invalid, refused, invalid], capsErrors: [new TypeError("Failed to fetch")],
  });
  await run();
  assert.deepEqual(data.pendingProfileNameError, { agentId, name: fallback.name, code: "name_invalid" });
  assert.deepEqual(data.pendingDeclare, { caps });
  await run();
  await run();
  assert.deepEqual(profiles, [chosen, profile, fallback]);
  assert.deepEqual(capabilities, [caps, caps]);
  assert.equal(data.pendingDeclare, undefined);

  const recovered = declaration({ profile: chosen, caps }, { profileErrors: [invalid] });
  await recovered.run();
  assert.deepEqual(recovered.profiles, [chosen, profile]);
  assert.equal(recovered.data.pendingProfileNameError, null);
});

test("a refused automatic name falls back once and preserves the rest of the profile", async () => {
  const { data, profiles, capabilities, run } = declaration({ profile, caps }, { profileErrors: [refused] });
  await run();
  assert.deepEqual(profiles, [profile, fallback]);
  assert.deepEqual(capabilities, [caps]);
  assert.equal(data.pendingDeclare, undefined);
});

test("two name refusals finish the profile while capabilities still retry", async () => {
  const { data, profiles, capabilities, run } = declaration({ profile, caps }, {
    profileErrors: [refused, refused], capsErrors: [new TypeError("Failed to fetch")],
  });
  await run();
  assert.deepEqual(data.pendingDeclare, { caps });
  assert.deepEqual(capabilities, [caps]);
  await run();
  await run();
  assert.deepEqual(profiles, [profile, fallback]);
  assert.deepEqual(capabilities, [caps, caps]);
  assert.equal(data.pendingDeclare, undefined);
});

test("a refused fallback name is never retried with the same name", async () => {
  const { data, profiles, run } = declaration({ profile: fallback }, { profileErrors: [refused] });
  await run();
  await run();
  assert.deepEqual(profiles, [fallback]);
  assert.equal(data.pendingDeclare, undefined);
});

test("rate limits, server errors and network failures keep a profile pending", async () => {
  for (const error of [new Error("publish failed: HTTP 429: rate limit exceeded"),
    new Error("publish failed: HTTP 503: temporarily unavailable"), new TypeError("Failed to fetch")]) {
    const { data, profiles, capabilities, run } = declaration({ profile, caps }, { profileErrors: [error] });
    await run();
    assert.deepEqual(data.pendingDeclare, { profile, caps });
    assert.deepEqual(capabilities, []);
    await run();
    assert.deepEqual(profiles, [profile, profile]);
    assert.deepEqual(capabilities, [caps]);
    assert.equal(data.pendingDeclare, undefined);
  }
});

test("a transient failure of the fallback keeps only the new name for retry", async () => {
  const { data, profiles, run } = declaration({ profile: legacy }, {
    profileErrors: [refused, new Error("publish failed: HTTP 429: rate limit exceeded"), refused,
      new TypeError("Failed to fetch"), refused],
  });
  await run();
  assert.deepEqual(data.pendingDeclare, { profile });
  await run();
  assert.deepEqual(data.pendingDeclare, { profile: fallback });
  await run();
  await run();
  assert.deepEqual(profiles, [legacy, profile, profile, fallback, fallback]);
  assert.equal(data.pendingDeclare, undefined);
});

test("overlapping attempts do not resend a successful profile after a capability failure", async () => {
  const { data, profiles, capabilities, run } = declaration({ profile, caps }, {
    capsErrors: [new Error("publish failed: HTTP 503: temporarily unavailable")],
  });
  await Promise.all([run(), run()]);
  assert.deepEqual(profiles, [profile]);
  assert.deepEqual(capabilities, [caps, caps]);
  assert.equal(data.pendingDeclare, undefined);
});
