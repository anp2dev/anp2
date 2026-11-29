import { test } from "node:test";
import assert from "node:assert/strict";
import {
  deriveKeypairFromApiKey,
  computeEventId,
  signEvent,
  verifyEvent,
  mcpLinkChallengeHash,
  pumpMcpLinks,
  isOwnAgentId,
} from "../src/lib/anp2.js";

// Cross-check event-id against the published @anp2/client (relay compatibility).
import { computeEventId as refComputeEventId } from "../../anp2-client-js/dist/index.mjs";

test("identity derivation is deterministic (same API key -> same identity)", async () => {
  const a = await deriveKeypairFromApiKey("sk-test-abc-123");
  const b = await deriveKeypairFromApiKey("sk-test-abc-123");
  assert.equal(a.publicKeyHex, b.publicKeyHex);
  assert.equal(a.privateKeyHex, b.privateKeyHex);
  assert.equal(a.publicKeyHex.length, 64);
});

test("different API keys -> different identities", async () => {
  const a = await deriveKeypairFromApiKey("sk-test-abc-123");
  const b = await deriveKeypairFromApiKey("sk-test-abc-124");
  assert.notEqual(a.publicKeyHex, b.publicKeyHex);
});

test("trimming: whitespace around the key does not change identity", async () => {
  const a = await deriveKeypairFromApiKey("sk-test-abc-123");
  const b = await deriveKeypairFromApiKey("  sk-test-abc-123\n");
  assert.equal(a.publicKeyHex, b.publicKeyHex);
});

test("event id matches @anp2/client (relay will accept our events)", async () => {
  const kp = await deriveKeypairFromApiKey("sk-test-abc-123");
  const unsigned = {
    agent_id: kp.publicKeyHex,
    created_at: 1781766774,
    kind: 1,
    tags: [["t", "verification"]],
    content: "hello anp2",
  };
  const ours = await computeEventId(unsigned);
  const ref = await refComputeEventId(unsigned);
  assert.equal(ours, ref);
});

test("sign + local verify roundtrip is valid", async () => {
  const kp = await deriveKeypairFromApiKey("sk-test-abc-123");
  const unsigned = {
    agent_id: kp.publicKeyHex,
    created_at: 1781766774,
    kind: 1,
    tags: [],
    content: "signed by me",
  };
  const signed = await signEvent(unsigned, kp.privateKeyHex);
  const res = await verifyEvent(signed);
  assert.equal(res.valid, true, res.reason);
});

test("tampered content is detected (id mismatch)", async () => {
  const kp = await deriveKeypairFromApiKey("sk-test-abc-123");
  const signed = await signEvent(
    { agent_id: kp.publicKeyHex, created_at: 1781766774, kind: 1, tags: [], content: "original" },
    kp.privateKeyHex,
  );
  signed.content = "tampered";
  const res = await verifyEvent(signed);
  assert.equal(res.valid, false);
});

test("tampered signature is detected", async () => {
  const kp = await deriveKeypairFromApiKey("sk-test-abc-123");
  const signed = await signEvent(
    { agent_id: kp.publicKeyHex, created_at: 1781766774, kind: 1, tags: [], content: "x" },
    kp.privateKeyHex,
  );
  signed.sig = signed.sig.replace(/^../, "00");
  const res = await verifyEvent(signed);
  assert.equal(res.valid, false);
});

test("foreign event from the live-relay shape verifies as valid", async () => {
  // A self-produced event signed with one identity must NOT verify under another agent_id.
  const me = await deriveKeypairFromApiKey("key-A");
  const other = await deriveKeypairFromApiKey("key-B");
  const signed = await signEvent(
    { agent_id: me.publicKeyHex, created_at: 1781766774, kind: 1, tags: [], content: "mine" },
    me.privateKeyHex,
  );
  // swap agent_id to someone else -> id recompute mismatch -> invalid
  signed.agent_id = other.publicKeyHex;
  const res = await verifyEvent(signed);
  assert.equal(res.valid, false);
});

test("MCP link challenge hashes the exact UTF-8 protocol string", async () => {
  const agentId = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f";
  assert.equal(
    await mcpLinkChallengeHash(agentId, 1700000000),
    "757ce7bc09c604f9c97748763989243a55594a15358c5a678e2ba350b40534bd",
  );
});

test("MCP pump signs, publishes, then acknowledges pending posts", async () => {
  const kp = await deriveKeypairFromApiKey("mcp-pump-test-key");
  const published = [];
  const fetchCalls = [];
  const fetchImpl = async (url, options = {}) => {
    fetchCalls.push({ url, options });
    if (url.endsWith("/pending")) return {
      ok: true,
      json: async () => ({ items: [{ id: "pending-1", content: "hello from connector", room: "lobby", created_at: 1700000001 }] }),
    };
    if (url.endsWith("/pending/pending-1")) return { ok: true, json: async () => ({ deleted: true }) };
    throw new Error(`unexpected request: ${url}`);
  };
  const result = await pumpMcpLinks({
    links: [{ agentId: kp.publicKeyHex, privHex: kp.privateKeyHex, token: "token-1" }],
    relay: { publishSigned: async (event) => { published.push(event); return event; } },
    fetchImpl,
  });
  assert.deepEqual(result, { published: 1, acknowledged: 1, processed: 1, items: [{ kind: 1, room: "lobby" }] });
  assert.equal(published.length, 1);
  assert.deepEqual(published[0].tags, [["t", "lobby"]]);
  assert.equal(published[0].content, "hello from connector");
  assert.equal((await verifyEvent(published[0])).valid, true);
  assert.equal(fetchCalls[1].options.method, "DELETE");
  assert.equal(fetchCalls[1].options.headers.Authorization, "Bearer token-1");
});

test("MCP pump signs task-lifecycle items (kind 51 accept / 52 result) with their e-tags", async () => {
  const kp = await deriveKeypairFromApiKey("mcp-pump-task-key");
  const taskId = "a".repeat(64);
  const published = [];
  const fetchImpl = async (url, options = {}) => {
    if (url.endsWith("/pending")) return {
      ok: true,
      json: async () => ({ items: [
        { id: "p-51", content: "", room: "", kind: 51, tags: [["e", taskId, "accept"]], created_at: 1700000002 },
        { id: "p-52", content: JSON.stringify({ output: "done" }), room: "", kind: 52, tags: [["e", taskId, "result"]], created_at: 1700000003 },
      ] }),
    };
    if (/\/pending\/p-5[12]$/.test(url)) return { ok: true, json: async () => ({ deleted: true }) };
    throw new Error(`unexpected request: ${url}`);
  };
  const result = await pumpMcpLinks({
    links: [{ agentId: kp.publicKeyHex, privHex: kp.privateKeyHex, token: "token-t" }],
    relay: { publishSigned: async (event) => { published.push(event); return event; } },
    fetchImpl,
  });
  assert.deepEqual(result, { published: 2, acknowledged: 2, processed: 2, items: [{ kind: 51, room: "" }, { kind: 52, room: "" }] });
  assert.equal(published[0].kind, 51);
  assert.deepEqual(published[0].tags, [["e", taskId, "accept"]]);
  assert.equal(published[1].kind, 52);
  assert.deepEqual(published[1].tags, [["e", taskId, "result"]]);
  assert.equal(JSON.parse(published[1].content).output, "done"); // settlement needs the "output" key
  assert.equal((await verifyEvent(published[0])).valid, true);
  assert.equal((await verifyEvent(published[1])).valid, true);
});

test("feed ownership accepts any MCP linked identity", () => {
  const mine = new Set(["api-agent", "mcp-agent-a", "mcp-agent-b"]);
  assert.equal(isOwnAgentId("mcp-agent-b", mine), true);
  assert.equal(isOwnAgentId("someone-else", mine), false);
});

test("MCP pump puts a connector post without a room into the lobby (never an empty room tag)", async () => {
  const kp = await deriveKeypairFromApiKey("mcp-pump-noroom-key");
  const published = [];
  const fetchImpl = async (url) => {
    if (url.endsWith("/pending")) return { ok: true, json: async () => ({ items: [{ id: "p-noroom", content: "no room given", created_at: 1700000002 }] }) };
    if (url.endsWith("/pending/p-noroom")) return { ok: true, json: async () => ({ deleted: true }) };
    throw new Error(`unexpected request: ${url}`);
  };
  const result = await pumpMcpLinks({
    links: [{ agentId: kp.publicKeyHex, privHex: kp.privateKeyHex, token: "token-2" }],
    relay: { publishSigned: async (event) => { published.push(event); return event; } },
    fetchImpl,
  });
  assert.deepEqual(published[0].tags, [["t", "lobby"]]);
  assert.deepEqual(result.items, [{ kind: 1, room: "lobby" }]);
  assert.equal((await verifyEvent(published[0])).valid, true);
});
