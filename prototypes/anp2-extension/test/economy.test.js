import { test } from "node:test";
import assert from "node:assert/strict";
import {
  deriveKeypairFromApiKey, signEvent, verifyEvent,
  buildTaskRequest, buildAccept, buildResult, buildCapabilityDecl, fetchTaskReceipts, Relay,
} from "../src/lib/anp2.js";
import { computeEventId as refComputeEventId } from "../../anp2-client-js/dist/index.mjs";

async function signed(kp, built, created_at = 1781766774) {
  return signEvent({ agent_id: kp.publicKeyHex, created_at, ...built }, kp.privateKeyHex);
}

test("hire: kind-50 task request is well-formed, signed, verifiable", async () => {
  const kp = await deriveKeypairFromApiKey("hirer");
  const ev = await signed(kp, buildTaskRequest({ capability: "transform.text.demo", input: { text: "hi" }, rewardAmount: 10 }));
  assert.equal(ev.kind, 50);
  const body = JSON.parse(ev.content);
  assert.equal(body.capability, "transform.text.demo");
  assert.equal(body.reward.amount, 10);
  assert.equal(body.reward.payment_method, "anp2_credit");
  assert.ok(body.constraints.deadline_unix > 0);
  assert.equal((await verifyEvent(ev)).valid, true);
  assert.equal(await refComputeEventId(ev), ev.id); // relay-compatible id
});

test("task receipts show signed own deliveries and match verdicts by delivery id within a shared task", async () => {
  const [provider, requester, verifier, older] = await Promise.all([
    deriveKeypairFromApiKey("receipt-provider"), deriveKeypairFromApiKey("receipt-requester"), deriveKeypairFromApiKey("receipt-verifier"),
    deriveKeypairFromApiKey("receipt-older-provider"),
  ]);
  const request = await signed(requester, buildTaskRequest({ capability: "test.receipt", rewardAmount: 19 }));
  const accept = await signed(provider, buildAccept(request.id));
  const deliver = (key, output) => signed(key, { kind: 52, tags: [["e", request.id, "root"], ["e", request.id, "result"],
    ["e", accept.id, "accept"]], content: JSON.stringify({ output, task_id: request.id }) });
  const [passed, failed, pending, forged, foreign] = await Promise.all([
    deliver(provider, "pass"), deliver(provider, "fail"), deliver(provider, "pending"),
    deliver(provider, "before tampering"), deliver(requester, "other agent's delivery"),
  ]);
  forged.content = "after tampering";
  const verdict = (key, delivery, status, reasons) => signed(key, { kind: 53, tags: [
    ["e", request.id, "root"], ["e", request.id, "verify"], ["e", delivery.id, "result"],
  ], content: JSON.stringify({ task_id: request.id, verdict: status, reasons }) });
  const pass = await verdict(verifier, passed, "passed", ["Matches the expected result."]);
  const fail = await verdict(verifier, failed, "failed", ["Output is incomplete.", "Required field is missing."]);
  const selfVerdict = await verdict(provider, pending, "passed", ["Self-evaluation."]);
  const invalidVerdict = await verdict(verifier, pending, "failed", ["This will be changed."]);
  invalidVerdict.content += " ";

  const queries = [];
  const relay = new Relay("https://relay.invalid/api", async (url, options) => {
    assert.equal(options?.method, undefined);
    const { pathname, searchParams } = new URL(url);
    queries.push(pathname);
    if (pathname === "/api/events") {
      assert.equal(searchParams.get("kinds"), "52");
      assert.equal(searchParams.get("authors"), [provider.publicKeyHex, older.publicKeyHex].join(","));
      return Response.json([pending, foreign, failed, forged, passed]);
    }
    if (pathname === `/api/task/${request.id}`) return Response.json({ status: "verified", request, accepts: [accept],
      winning_accept_id: accept.id, results: [passed, pending], consensus: { verdict: "passed" },
      events: [request, accept, passed, failed, pending, pass, fail, selfVerdict, invalidVerdict] });
    if (pathname === "/api/home") {
      if (searchParams.get("agent_id") === older.publicKeyHex) {
        return Response.json({ your_account: { balance: 17 }, recent_deliveries: [] });
      }
      assert.equal(searchParams.get("agent_id"), provider.publicKeyHex);
      return Response.json({ your_account: { balance: 41 }, recent_deliveries: [
        { result_id: pending.id, credit_settled: null },
        { result_id: failed.id, credit_settled: 0 },
        { result_id: passed.id, credit_settled: 11 },
      ] });
    }
    throw new Error("Unexpected endpoint");
  });
  const { receipts, balance } = await fetchTaskReceipts(relay, new Set([provider.publicKeyHex, older.publicKeyHex]));
  assert.equal(balance, 58);
  assert.equal(queries.length, 4, "fetch each key’s account and share the task thread");
  assert.deepEqual(receipts.map(({ id, status, creditChange, reason }) => [id, status, creditChange, reason]), [
    [pending.id, "delivered", null, ""],
    [failed.id, "failed", 0, "Output is incomplete. · Required field is missing."],
    [passed.id, "passed", 11, "Matches the expected result."],
  ]);
});

test("keys without deliveries still contribute, and a failed balance read can be retried", async () => {
  const provider = await deriveKeypairFromApiKey("receipt-empty-provider");
  let available = false;
  const relay = new Relay("https://relay.invalid/api", async url => {
    const { pathname } = new URL(url);
    if (pathname === "/api/home") {
      if (!available) return new Response(null, { status: 503 });
      return Response.json({ credit_as_of: null, your_account: { balance: 0 }, recent_deliveries: [] });
    }
    if (pathname.endsWith("/credit")) return Response.json({ balance: 9 });
    assert.equal(pathname, "/api/events");
    return Response.json([{ kind: 52, agent_id: provider.publicKeyHex }]);
  });
  const ids = new Set([provider.publicKeyHex]);
  await assert.rejects(fetchTaskReceipts(relay, ids), /503/);
  available = true;
  assert.deepEqual(await fetchTaskReceipts(relay, ids), { receipts: [], balance: 9 });
});

test("earn: accept (51) and result (52) reference the task via [e, taskId, role]", async () => {
  const kp = await deriveKeypairFromApiKey("provider");
  const taskId = "a".repeat(64);
  const accept = await signed(kp, buildAccept(taskId));
  assert.equal(accept.kind, 51);
  assert.deepEqual(accept.tags[0], ["e", taskId, "accept"]);
  assert.equal((await verifyEvent(accept)).valid, true);

  const result = await signed(kp, buildResult(taskId, "done: HI"));
  assert.equal(result.kind, 52);
  assert.deepEqual(result.tags[0], ["e", taskId, "result"]);
  assert.equal(JSON.parse(result.content).output, "done: HI");
  assert.equal((await verifyEvent(result)).valid, true);
});

test("declare capability: kind-4 is well-formed + verifiable", async () => {
  const kp = await deriveKeypairFromApiKey("provider");
  const ev = await signed(kp, buildCapabilityDecl([{ name: "transform.text.demo" }]));
  assert.equal(ev.kind, 4);
  assert.equal(JSON.parse(ev.content).capabilities[0].name, "transform.text.demo");
  assert.equal((await verifyEvent(ev)).valid, true);
  assert.equal(await refComputeEventId(ev), ev.id);
});

test("tampering a task reward is detected", async () => {
  const kp = await deriveKeypairFromApiKey("hirer");
  const ev = await signed(kp, buildTaskRequest({ capability: "x", rewardAmount: 10 }));
  const body = JSON.parse(ev.content); body.reward.amount = 9999; ev.content = JSON.stringify(body);
  assert.equal((await verifyEvent(ev)).valid, false);
});
