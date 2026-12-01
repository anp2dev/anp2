/**
 * Browser E2E for the feed-translation feature (run: `npm run e2e`).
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
} finally {
  firstBatch.release();
  lastBatch.release();
  await browser.close();
}

const failed = results.filter((r) => !r.ok);
console.log(`\n${results.length - failed.length}/${results.length} checks passed`);
if (failed.length) { console.error("FAILED:", failed.map((f) => f.name).join("; ")); process.exit(1); }
console.log("E2E OK");
