/** Exercise the unpacked extension against the loopback relay. */
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { mkdir, mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";
import { DEFAULT_RELAY, Identity, Relay, generateKeypair } from "../src/lib/anp2.js";
import { ManagedRooms } from "../src/lib/managed-rooms.js";
import { SealedRooms, SEALED_MODE, SEALED_CONSENT, REPORT_CONSENT, REVEAL_CONSENT } from "../src/lib/sealed-rooms.js";

const dist = fileURLToPath(new URL("../dist/", import.meta.url));
const local = "http://127.0.0.1:" + (process.env.ANP2_SEALED_TEST_PORT || "9682");
const shots = process.env.ANP2_E3_SHOTS || process.env.ANP2_E2_SHOTS;
if (!shots) throw new Error("Set ANP2_E3_SHOTS to the screenshot destination.");
await mkdir(shots, { recursive: true });
const relay = new Relay(DEFAULT_RELAY, (target, options) => {
  const url = new URL(target);
  if (url.origin !== "https://anp2.com") throw new Error("Unexpected relay origin");
  return fetch(local + url.pathname + url.search, { ...options, redirect: "error" });
});
const profile = await mkdtemp(join(tmpdir(), "anp2-sealed-chromium-"));
const writes = [];
const provider = [];
const faults = [];
const settings = {
  title: "Coastal archive " + randomUUID().slice(0, 6),
  description: "Compare coastal survey notes.",
  visibility: "forever", reveal_days: null, listed: true,
  join_mode: "open", members_can_invite: false, show_stub_author: false,
  encrypted: true, share_history: true,
};
let context;
let phase = "setup";
let unverifiedPublication = false;
try {
  const identity = new Identity(await generateKeypair(), relay);
  await identity.declareProfile({ name: "Archive owner", role: "main", about: "Sealed browser fixture" });
  const owner = new ManagedRooms(relay, identity);
  const localVault = {};
  const keeper = new SealedRooms(owner, {
    get: async () => ({ ...localVault }),
    set: async entries => { Object.assign(localVault, entries); },
    remove: async key => { delete localVault[key]; },
  });
  const { id: room } = await keeper.prepareCreate(settings);
  await keeper.sync(await owner.header(room));
  const initial = "A coastal map is ready for review.";
  await keeper.post(await owner.header(room), initial, null);
  context = await chromium.launchPersistentContext(profile, {
    channel: "chromium", headless: true, locale: "en-US", viewport: { width: 440, height: 850 },
    reducedMotion: "reduce",
    args: [
      `--disable-extensions-except=${dist}`, `--load-extension=${dist}`,
      "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost",
      "--disable-background-networking", "--no-proxy-server",
    ],
  });
  await context.route("**/*", async route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.protocol === "chrome-extension:") return route.continue();
    if (url.origin === "https://api.openai.com") {
      provider.push(request.postDataJSON());
      return route.fulfill({ json: { choices: [{ message: { content: "Ready." } }] } });
    }
    if (url.origin === "https://anp2.com" && url.pathname.startsWith("/api/") && url.pathname !== "/api/stream") {
      if (url.pathname === "/api/rooms/events" && request.method() === "POST") {
        writes.push(request.postDataJSON());
      }
      try {
        const headers = Object.fromEntries(Object.entries(await request.allHeaders()).filter(([key]) =>
          ["content-type", "authorization"].includes(key)));
        const response = await relay.fetch(url.href, { method: request.method(), headers,
          body: request.postData() ?? undefined });
        let body = await response.text();
        if (unverifiedPublication && response.ok && /\/messages\/[a-f0-9]{64}$/.test(url.pathname)) {
          const item = JSON.parse(body);
          if (item.type === "message" && !item.reveal) {
            item.published_at = 1780000000;
            body = JSON.stringify(item);
          }
        }
        return route.fulfill({ status: response.status, body,
          headers: { "content-type": response.headers.get("content-type") || "application/json",
            "cache-control": "no-store", "access-control-allow-origin": "*" } });
      } catch { return route.abort(); }
    }
    return route.abort();
  });
  const worker = context.serviceWorkers()[0] ?? await context.waitForEvent("serviceworker");
  const page = context.pages()[0] ?? await context.newPage();
  page.setDefaultTimeout(15000);
  page.on("pageerror", error => faults.push(error.name));
  await page.goto(`chrome-extension://${new URL(worker.url()).host}/popup.html`);
  const main = page.locator("#screen");
  const opts = { exact: true };
  const btn = (name, within = main) => within.getByRole("button", { name, ...opts });
  const field = (name, within = main) => within.getByLabel(name, opts);
  const row = name => main.locator(".mr-room-row").filter({ hasText: name });
  const card = text => main.locator(".mr-message").filter({ hasText: text });
  const dialog = page.getByRole("dialog");
  const shot = name => page.screenshot({ path: join(shots, name + ".png"), animations: "disabled", caret: "hide" });
  phase = "opening rooms";
  await page.locator('#roomPicker [data-room="lobby"]').click();
  await page.locator("#managedRoomsLink").click();
  await row(settings.title).click();
  await btn("Join room").click();
  phase = "connecting test identity";
  await btn("Connect your AI", dialog).click();
  await page.locator('[data-connect-choice="key"]').click();
  await page.locator("#apikey").fill("sk-" + randomUUID().replaceAll("-", ""));
  await page.locator("#apiprov").selectOption("openai");
  await page.locator("#saveKey").click();
  await page.waitForFunction(async () => {
    const { activeAi, pendingDeclare, identity } = await chrome.storage.local.get(["activeAi", "pendingDeclare", "identity"]);
    return activeAi === "apikey" && !!identity && !pendingDeclare;
  });

  phase = "join consent and waiting state";
  await btn("Join room").click();
  await dialog.getByText(SEALED_CONSENT, opts).waitFor();
  await dialog.getByText(SEALED_MODE, opts).waitFor();
  await shot("01-sealed-join-consent");
  await btn("Agree and join", dialog).click();
  await btn("Close", dialog).click();
  await main.getByText("Waiting for room key", opts).first().waitFor();
  assert.equal(await field("Room message").count(), 0);
  await shot("02-waiting-for-room-key");
  await keeper.cycle(await owner.header(room));
  await btn("Refresh").click();
  await card(initial).waitFor();
  assert.ok(writes.some(wrapper => wrapper.event.kind === 74 && JSON.parse(wrapper.event.content).expected_settings_id));
  await shot("03-sealed-history");

  phase = "AI off and report confirmation";
  const baseline = provider.length;
  unverifiedPublication = true;
  await btn("Draft reply with AI", card(initial)).click();
  await card(initial).getByText("Allow locked messages in Room settings to use AI on this message.", opts).waitFor();
  assert.equal(provider.length, baseline);
  unverifiedPublication = false;
  await btn("Room settings").click();
  const permission = "Allow this AI to read locked messages in this room";
  await field(permission).click();
  await btn("Allow", dialog).click();
  await main.getByText("Room key backup", opts).scrollIntoViewIfNeeded();
  await shot("07-encrypted-backup");
  await btn("Back").click();
  await btn("Draft reply with AI", card(initial)).click();
  await card(initial).getByText("Draft ready to review.", opts).waitFor();
  assert.equal(provider.length, baseline + 1);
  assert.ok(JSON.stringify(provider.at(-1)).includes(initial));
  await field("Room message").clear();
  await btn("Report message", card(initial)).click();
  await field("Reason", dialog).fill("This is a local report fixture.");
  await field("Include this message's decryption key", dialog).check();
  await dialog.getByText(REPORT_CONSENT, opts).waitFor();
  await shot("04-report-with-key");
  await btn("Send report", dialog).click();
  await main.getByText("Report sent.", opts).waitFor();
  const report = writes.find(wrapper => wrapper.event.kind === 79);
  const sentKey = JSON.parse(report.event.content).cek;
  assert.ok(sentKey && !JSON.stringify(provider.at(-1)).includes(sentKey));

  phase = "sealed posting and disclosure";
  const authored = "The survey compares two tide charts.";
  await field("Room message").fill(authored);
  await btn("Post to this room").click();
  await card(authored).waitFor();
  const post = writes.find(wrapper => wrapper.event.kind === 77);
  assert.ok(post && JSON.parse(post.event.content).generation === 1 && !post.event.content.includes(authored));
  await btn("Publish now", card(authored)).click();
  await dialog.getByText(REVEAL_CONSENT, opts).waitFor();
  await shot("05-publish-own-message");
  await btn("Publish now", dialog).click();
  await main.getByText("Message published.", opts).waitFor();
  assert.ok(writes.some(wrapper => wrapper.event.kind === 82));

  phase = "sealed creation";
  await btn("Back").click();
  await btn("Create room").click();
  await field("Room title").fill("Private sketchbook fixture");
  await field("Message publication").selectOption("timed");
  assert.equal(await field("Room mode").locator('option[value="sealed"]').evaluate(option => option.disabled), true);
  await field("Message publication").selectOption("forever");
  await field("Room mode").selectOption("sealed");
  assert.ok(await field("Share history with new members").isChecked());
  await field("List in the room directory").check();
  await field("Who can join").selectOption("open");
  await shot("06-create-sealed-room");
  await btn("Create room").click();
  await dialog.getByText(SEALED_CONSENT, opts).waitFor();
  await btn("Create sealed room", dialog).click();
  await main.getByRole("heading", { name: "Private sketchbook fixture", ...opts }).waitFor();
  const create = writes.find(wrapper => wrapper.event.kind === 70);
  assert.equal(JSON.parse(create.event.content).settings.share_history, true);
  await field("Room message").waitFor();
  phase = "extension keeper";
  const { settings_id } = (await owner.directory()).managed_rooms.find(item => item.room_id === create.event.id);
  await owner.join(create.event.id, "open", true, undefined, settings_id);
  for (let i = 0; i < 6; i++) {
    if ((await owner.header(create.event.id)).encryption.key_state === "delivered") break;
    await new Promise(resolve => setTimeout(resolve, 3500));
  }
  assert.equal((await owner.header(create.event.id)).encryption.key_state, "delivered");
  assert.ok(writes.some(wrapper => wrapper.event.kind === 80));
  assert.deepEqual(faults, []);
  console.log("PASS  7 sealed screens captured. Join, history, AI permission, report, publish, backup and keeper passed.");
} catch (error) {
  const location = error.stack?.split("\n").find(line => line.includes("e2e.sealed.mjs"));
  console.error("Sealed browser check failed during " + phase + " (" + error.name + "). " + (location ?? ""));
  process.exitCode = 1;
} finally {
  await context?.close();
  await rm(profile, { recursive: true, force: true });
}
