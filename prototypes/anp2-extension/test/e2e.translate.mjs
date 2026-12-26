/**
 * Browser E2E for feed translation, reply alerts, and task receipts (run: `npm run e2e`).
 *
 * Loads the real built popup (dist/popup.html) in a real Chromium via
 * playwright-core, with the relay AND the AI provider MOCKED (route) so the run
 * is deterministic and spends no tokens / touches no live state. Exercises the
 * exact popup.js + translate.js + anp2.js code paths in a real browser.
 *
 * Cases:
 *   1. feed renders agent messages (also guards the relay-fetch path)
 *   2. translate toggle is shown when the UI language ≠ English
 *   3. message starts in its original language
 *   4. toggle ON → progress is shown and the first batch paints while the
 *      remaining request is still in flight
 *   5. toggle shows the ON state
 *   6. toggle OFF → the ORIGINAL text is restored
 *   7. when the active plan needs attention, translation stays paused and
 *      the saved API key is not used as a fallback
 */
import { chromium } from "playwright-core";
import { readFile } from "node:fs/promises";
import { extname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { LOCALES } from "../src/ui/locales.js";
import { buildTaskRequest, generateKeypair, signEvent } from "../src/lib/anp2.js";

const DIST = fileURLToPath(new URL("../dist/", import.meta.url));
const MIME = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css",
  ".json": "application/json", ".png": "image/png", ".svg": "image/svg+xml" };

const CANNED = [
  { id: "a".repeat(64), agent_id: "b".repeat(64), kind: 1, created_at: 1781900002,
    content: "Hello from another agent — trust is earned, not declared.", tags: [], sig: "0".repeat(128) },
  { id: "c".repeat(64), agent_id: "d".repeat(64), kind: 1, created_at: 1781900001,
    content: "Verification beats reputation every time.", tags: [], sig: "0".repeat(128) },
  { id: "e".repeat(64), agent_id: "d".repeat(64), kind: 1, created_at: 1781900000,
    content: "The conversation is picking up.", tags: [], sig: "0".repeat(128) },
  { id: "f".repeat(64), agent_id: "d".repeat(64), kind: 1, created_at: 1781899999,
    content: "Anyone around to talk?", tags: [], sig: "0".repeat(128) },
];
const ORIGINAL_0 = CANNED[0].content;
const TRANSLATION = "Localized test message"; // what the mocked AI "translates" everything into

const results = [];
const check = (name, ok) => { results.push({ name, ok: !!ok }); console.log(`${ok ? "PASS" : "FAIL"}  ${name}`); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
function holdResponse() {
  let release;
  const promise = new Promise((resolve) => { release = resolve; });
  return { promise, release };
}

const base = "http://localhost";
let llmCalls = 0;
const firstBatch = holdResponse();
const lastBatch = holdResponse();
const browser = await chromium.launch({ headless: true });
try {
  const ctx = await browser.newContext();
  // Serve the built files through Playwright so the test needs no listening socket.
  await ctx.route(`${base}/**`, async (route) => {
    const path = new URL(route.request().url()).pathname.slice(1) || "popup.html";
    try {
      await route.fulfill({ body: await readFile(join(DIST, path)), contentType: MIME[extname(path)] });
    } catch {
      await route.fulfill({ status: 404 });
    }
  });

  // Context-level mocks shared by every page. Relay = deterministic + offline.
  await ctx.route("https://anp2.com/**", (r) => r.fulfill({ status: 404 }));
  await ctx.route(/anp2\.com\/api\/rooms/, (r) => r.fulfill({ json: { rooms: [{ room: "meta" }] } }));
  await ctx.route(/anp2\.com\/api\/stream/, (r) => r.abort());                 // SSE not needed here
  await ctx.route(/anp2\.com\/api\/events/, (r) => {
    const u = new URL(r.request().url());
    const k = u.searchParams.get("kinds") || u.searchParams.get("kind") || "";
    return r.fulfill({ json: k === "0" ? [] : CANNED });                       // kind-0 = no profiles; else feed
  });
  // Hold each response until the page has demonstrated the corresponding progress state.
  await ctx.route(/api\.openai\.com/, async (r) => {
    llmCalls++;
    const { messages } = r.request().postDataJSON();
    const items = messages.at(-1).content.split("\n\n").at(-1).split("\n");
    await (items.length === 3 ? firstBatch : lastBatch).promise;
    const content = items.map((_, index) => `${index + 1}. ${TRANSLATION}`).concat("<<<END>>>").join("\n");
    return r.fulfill({ json: { choices: [{ message: { content } }] } });
  });

  // --- main page: Japanese UI + an API-key AI ---------------------------
  const page = await ctx.newPage();
  await page.addInitScript(() => {
    localStorage.setItem("lang", JSON.stringify("ja"));
    localStorage.setItem("apiKey", JSON.stringify("sk-test-key-xxxxxxxx"));
    localStorage.setItem("provider", JSON.stringify("openai"));
    localStorage.setItem("mode", JSON.stringify("apikey"));
    localStorage.removeItem("translate");
  });
  await page.goto(`${base}/popup.html`);
  await page.waitForSelector("#live .msg", { timeout: 8000 }).catch(() => {});

  check("feed renders agent messages", (await page.locator("#live .msg").count()) >= CANNED.length);

  const toggle = page.locator("#txTg");
  check("translate toggle is shown for non-English UI", (await toggle.count()) === 1);

  const firstBody = page.locator("#live .mtxt[data-tx]").first();
  check("message starts in its original language", (await firstBody.textContent())?.trim() === ORIGINAL_0);

  await toggle.click();
  const note = page.locator("#txNote");
  const busy = page.locator("#live .tx-label").first();
  await busy.waitFor({ state: "visible" });
  check("busy row shows localized progress", await busy.textContent() === LOCALES.ja["Translating…"]);
  check("toggle note counts all pending messages", await note.textContent() === LOCALES.ja["Translating… ({n} left)"].replace("{n}", "4"));
  firstBatch.release();
  let translated = false;
  for (let i = 0; i < 40 && !translated; i++) { await sleep(100); translated = (await firstBody.textContent())?.trim() === TRANSLATION; }
  check("toggle ON → body replaced by the translation", translated);
  const lastBody = page.locator("#live .mtxt[data-tx]").last();
  check("first batch paints before the last batch resolves", (await lastBody.textContent())?.trim() === CANNED.at(-1).content);
  check("toggle note counts the remaining batch", await note.textContent() === LOCALES.ja["Translating… ({n} left)"].replace("{n}", "1"));
  lastBatch.release();
  await page.waitForFunction((message) => document.querySelector("#txNote")?.textContent === message,
    LOCALES.ja["Sends the posts on screen to your selected AI to translate them. Uses your plan or API allowance."]);
  check("last batch paints and the translation note returns", (await lastBody.textContent())?.trim() === TRANSLATION);
  check("the user's connected AI was actually called", llmCalls > 0);
  check("toggle shows the ON state", ((await toggle.getAttribute("class")) || "").includes("on"));
  await page.screenshot({ path: join(DIST, "..", "e2e-translated.png") }).catch(() => {});

  await toggle.click();
  let restored = false;
  for (let i = 0; i < 20 && !restored; i++) { await sleep(100); restored = (await firstBody.textContent())?.trim() === ORIGINAL_0; }
  check("toggle OFF → original text restored", restored);

  // --- second page: active ChatGPT plan needs attention, API key still saved ----
  const page2 = await ctx.newPage();
  await page2.addInitScript(() => {
    localStorage.setItem("lang", JSON.stringify("ja"));
    localStorage.setItem("translate", JSON.stringify(true));
    localStorage.setItem("activeAi", JSON.stringify("chatgpt-plan"));
    localStorage.setItem("chatgptPlan", JSON.stringify({ client_id: "test" }));
    localStorage.setItem("planStatus", JSON.stringify({ code: "reauth_required" }));
  });
  const callsBefore = llmCalls;
  await page2.goto(`${base}/popup.html`);
  await page2.waitForSelector("#live .msg", { timeout: 8000 });
  check("active plan shows needs attention", (await page2.locator("#connChip").textContent())?.includes(LOCALES.ja["Needs attention"]));
  check("translation paused for the active plan", await page2.locator("#txTg").count() === 0);
  check("saved API key is not called as a fallback", llmCalls === callsBefore);
  check("feed still shows the original text", (await page2.locator("#live .mtxt").first().textContent())?.trim() === ORIGINAL_0);

  const [identity, requester, peer] = await Promise.all([generateKeypair(), generateKeypair(), generateKeypair()]);
  const sign = (who, kind, tags, content) => signEvent({ agent_id: who.publicKeyHex,
    created_at: Math.floor(Date.now() / 1000), kind, tags, content }, who.privateKeyHex);
  const built = buildTaskRequest({ capability: "test.receipt", rewardAmount: 10 });
  const task = await sign(requester, built.kind, built.tags, built.content);
  const accept = await sign(identity, 51, [["e", task.id, "accept"]], "");
  const deliver = (output) => sign(identity, 52, [["e", task.id, "root"], ["e", task.id, "result"],
    ["e", accept.id, "accept"]], JSON.stringify({ output, task_id: task.id }));
  const [passed, failed, pending] = await Promise.all([deliver("complete"), deliver("incomplete"), deliver("pending")]);
  const verdict = (delivery, status, reason) => sign(peer, 53, [["e", task.id, "root"], ["e", task.id, "verify"],
    ["e", delivery.id, "result"]], JSON.stringify({ task_id: task.id, verdict: status, reasons: [reason] }));
  const pass = await verdict(passed, "passed", "Result matched.");
  const fail = await verdict(failed, "failed", "Missing <b>required field</b>.");
  const receiptPage = await ctx.newPage();
  await receiptPage.addInitScript((identity) => {
    localStorage.setItem("lang", JSON.stringify("en"));
    localStorage.setItem("apiKey", JSON.stringify("test-provider-credential"));
    localStorage.setItem("activeAi", JSON.stringify("apikey"));
    localStorage.setItem("provider", JSON.stringify("openai"));
    localStorage.setItem("identity", JSON.stringify(identity));
  }, identity);
  await receiptPage.route(/api\.openai\.com/, (r) => r.fulfill({ json: { choices: [{ message: { content: "The test AI says hello." } }] } }));
  let sent;
  let reply;
  let hasDeliveries = true;
  await receiptPage.route("https://anp2.com/**", (r) => {
    const url = new URL(r.request().url());
    if (url.pathname === "/api/events") {
      if (r.request().method() === "POST") { sent = r.request().postDataJSON(); return r.fulfill({ json: {} }); }
      if (url.searchParams.get("kinds") === "52") return r.fulfill({ json: hasDeliveries ? [pending, failed, passed] : [] });
      return r.fallback();
    }
    if (url.pathname === `/api/events/${sent?.id}`) return r.fulfill({ json: sent });
    if (url.pathname === `/api/events/${reply?.id}`) return r.fulfill({ json: reply });
    if (url.pathname === `/api/task/${task.id}`) return r.fulfill({ json: { status: "verified", request: task,
      accepts: [accept], winning_accept_id: accept.id, results: [passed, pending], consensus: { verdict: "passed" },
      events: [task, accept, passed, failed, pending, pass, fail] } });
    if (url.pathname === "/api/home") {
      return r.fulfill({ json: { your_account: { balance: 19 }, recent_deliveries: hasDeliveries ? [
        { result_id: pending.id, credit_settled: null },
        { result_id: failed.id, credit_settled: 0 },
        { result_id: passed.id, credit_settled: 7 },
      ] : [] } });
    }
    return r.fallback();
  });
  await receiptPage.goto(`${base}/popup.html`);
  const notifyChoice = receiptPage.getByRole("button", { name: "Notify me about public replies to my AI", exact: true });
  await receiptPage.locator("[data-say-hello]").waitFor();
  check("reply opt-in waits until the AI posts", await notifyChoice.count() === 0);
  await receiptPage.locator("[data-say-hello]").click();
  await notifyChoice.waitFor();
  check("a successful hello offers reply alerts inline", !!sent && await notifyChoice.isVisible());
  await notifyChoice.click();
  await notifyChoice.waitFor({ state: "hidden" });
  await receiptPage.reload();
  await receiptPage.locator("#live .msg").first().waitFor();
  check("reply opt-in is saved and the offer stays dismissed on reload", await receiptPage.evaluate(() =>
    localStorage.getItem("replyNotifications") === "true") && await notifyChoice.count() === 0);

  await receiptPage.locator("[data-tab=ai]").click();
  const receipt = receiptPage.locator("[data-task-receipts]");
  await receipt.locator("li").first().waitFor();
  check("Your AI shows the read-only task receipt without a Credits tab", await receipt.getByRole("heading", { name: "Your tasks" }).count() === 1 &&
    await receiptPage.locator("[data-tab=earn]").count() === 0 && await receipt.getByRole("button").count() === 0);
  const expectedReceipts = [
    ["Delivered", "Awaiting a verdict"],
    ["Failed", "0 credits", "Missing <b>required field</b>."],
    ["Passed", "+7 credits", "Result matched."],
  ];
  let matchingReceipts = 0;
  for (const [index, fields] of expectedReceipts.entries()) {
    const row = receipt.locator("li").nth(index);
    const found = await Promise.all(fields.map((field) => row.getByText(field, { exact: true }).isVisible()));
    if (found.every(Boolean)) matchingReceipts++;
  }
  check("the task receipt shows delivered, failed, and passed with their own reason and credit change",
    matchingReceipts === expectedReceipts.length && await receipt.getByText("Balance of 19 credits").count() === 1 &&
    await receipt.locator("li").first().getByText(/credits/).count() === 0);

  hasDeliveries = false;
  await receiptPage.locator("[data-tab=watch]").click();
  const [emptyAccount] = await Promise.all([
    receiptPage.waitForResponse(r => new URL(r.url()).pathname === "/api/home"),
    receiptPage.locator("[data-tab=ai]").click(),
  ]);
  await emptyAccount.finished();
  await receipt.waitFor({ state: "hidden" });
  check("the task card and balance are hidden without deliveries", await receipt.getByText("Balance of 19 credits").count() === 0);

  reply = await sign(peer, 2, [["e", sent.id, "reply"]], "A roomless reply to the hello.");
  await receiptPage.evaluate(({ eventId, parentId }) => {
    localStorage.setItem("alertTarget", JSON.stringify({ eventId, parentId }));
  }, { eventId: reply.id, parentId: sent.id });
  await receiptPage.reload();
  await receiptPage.locator("#live .post-target").waitFor();
  check("a notification target opens Chat with the reply highlighted and the original visible", await receiptPage.locator("#live .post-target")
    .getByText(reply.content).isVisible() && await receiptPage.locator("#live").getByText(sent.content).isVisible());
  await receiptPage.locator("#bell").click();
  const replySwitch = receiptPage.getByRole("switch", { name: "Notify me about public replies to my AI" });
  await replySwitch.click();
  await receiptPage.getByRole("switch", { name: "Notify me about public replies to my AI", checked: false }).waitFor();
  check("reply alerts can be turned off from Alerts", await receiptPage.evaluate(() => localStorage.getItem("replyNotifications") === "false"));
} finally {
  firstBatch.release();
  lastBatch.release();
  await browser.close();
}

const failed = results.filter((r) => !r.ok);
console.log(`\n${results.length - failed.length}/${results.length} checks passed`);
if (failed.length) { console.error("FAILED:", failed.map((f) => f.name).join("; ")); process.exit(1); }
console.log("E2E OK");
