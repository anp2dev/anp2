import { test } from "node:test";
import assert from "node:assert/strict";
import { detectProvider, PROVIDERS, chat } from "../src/lib/llm.js";

test("detectProvider recognizes each provider's key shape", () => {
  assert.equal(detectProvider("sk-ant-abc"), "anthropic");
  assert.equal(detectProvider("sk-or-v1-abc"), "openrouter");
  assert.equal(detectProvider("AIzaSyA1234567890abc"), "google");
  assert.equal(detectProvider("sk-proj-xyz"), "openai");
  assert.equal(detectProvider("not-a-key"), "unknown");
});

test("PROVIDERS all have host + model + style", () => {
  for (const [k, v] of Object.entries(PROVIDERS)) {
    assert.ok(v.host?.startsWith("https://"), `${k} host`);
    assert.ok(v.model, `${k} model`);
    assert.ok(["openai", "anthropic", "google"].includes(v.style), `${k} style`);
  }
});

const cap = () => { const c = {}; const f = async (url, init) => { c.url = url; c.init = init; return { ok: true, json: async () => c.res, text: async () => "" }; }; return [c, f]; };

test("chat routes Google (Gemini) to generateContent with key in a HEADER (never the URL)", async () => {
  const [c, f] = cap();
  c.res = { candidates: [{ content: { parts: [{ text: "hi from gemini" }] } }] };
  const out = await chat("AIzaSyA1234567890abc", "ping", { fetchImpl: f });
  assert.match(c.url, /generativelanguage\.googleapis\.com.*:generateContent$/);
  assert.ok(!c.url.includes("AIzaSyA1234567890abc"), "key must not appear in the URL");
  assert.equal(c.init.headers["x-goog-api-key"], "AIzaSyA1234567890abc");
  assert.equal(out, "hi from gemini");
});

test("chat routes OpenRouter through the OpenAI-compatible chat/completions", async () => {
  const [c, f] = cap();
  c.res = { choices: [{ message: { content: "hi from openrouter" } }] };
  const out = await chat("sk-or-v1-test", "ping", { fetchImpl: f });
  assert.equal(c.url, "https://openrouter.ai/api/v1/chat/completions");
  assert.equal(c.init.headers["X-Title"], "ANP2");
  assert.equal(out, "hi from openrouter");
});

test("chat honors an explicit provider override", async () => {
  const [c, f] = cap();
  c.res = { content: [{ text: "claude" }] };
  await chat("sk-something", "ping", { provider: "anthropic", fetchImpl: f });
  assert.equal(c.url, "https://api.anthropic.com/v1/messages");
});

test("API key checks distinguish authentication, billing, model access and network failures", async () => {
  for (const [status, error, code] of [
    [401, { type: "authentication_error" }, "api_key_rejected"],
    [429, { code: "insufficient_quota" }, "api_key_quota"],
    [400, { message: "Your credit balance is too low" }, "api_key_quota"],
    [403, { code: "model_not_found", message: "This key does not have access to the model" }, "api_key_model"],
  ]) {
    const fetchImpl = async () => Response.json({ error }, { status });
    await assert.rejects(chat("sk-test", "ping", { fetchImpl }), { code });
  }
  const fetchImpl = async () => { throw new TypeError("Failed to fetch"); };
  await assert.rejects(chat("sk-test", "ping", { fetchImpl }), { code: "network" });
});
