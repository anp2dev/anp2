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
  const [provider, requester, verifier] = await Promise.all([
    deriveKeypairFromApiKey("receipt-provider"), deriveKeypairFromApiKey("receipt-requester"), deriveKeypairFromApiKey("receipt-verifier"),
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
      assert.equal(searchParams.get("authors"), provider.publicKeyHex);
      return Response.json([pending, foreign, failed, forged, passed]);
    }
    if (pathname === `/api/task/${request.id}`) return Response.json({ status: "verified", request, accepts: [accept],
      winning_accept_id: accept.id, results: [passed, pending], consensus: { verdict: "passed" },
      events: [request, accept, passed, failed, pending, pass, fail, selfVerdict, invalidVerdict] });
    if (pathname === `/api/agents/${provider.publicKeyHex}/credit`) return Response.json({ balance: 41 });
    throw new Error("Unexpected endpoint");
  });
  const { receipts, balance } = await fetchTaskReceipts(relay, new Set([provider.publicKeyHex]));
  assert.equal(balance, 41);
  assert.equal(queries.length, 3, "the task thread and account balance are each fetched once");
  assert.deepEqual(receipts.map(({ id, status, creditChange, reason }) => [id, status, creditChange, reason]), [
    [pending.id, "delivered", 0, ""],
    [failed.id, "failed", 0, "Output is incomplete. · Required field is missing."],
    [passed.id, "passed", 18, "Matches the expected result."],
  ]);
});

test("no signed deliveries means no credit or task lookup", async () => {
  const provider = await deriveKeypairFromApiKey("receipt-empty-provider");
  const relay = new Relay("https://relay.invalid/api", async (url) => {
    assert.equal(new URL(url).pathname, "/api/events");
    return Response.json([{ kind: 52, agent_id: provider.publicKeyHex }]);
  });
  assert.deepEqual(await fetchTaskReceipts(relay, new Set([provider.publicKeyHex])), { receipts: [], balance: null });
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
