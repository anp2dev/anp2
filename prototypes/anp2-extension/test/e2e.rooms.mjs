/**
 * In an isolated headless Chromium, install dist as an unpacked MV3 extension.
 * Browser requests to ANP2 are forwarded only to the disposable loopback relay.
 * The provider response is a fixture. No signed events go to the public relay.
 * Usage: npm run build, start the managed relay on 9621, node test/e2e.rooms.mjs
 */
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { mkdtemp, mkdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { setTimeout as delay } from "node:timers/promises";
import { chromium } from "playwright-core";
import { DEFAULT_RELAY, Identity, Relay, generateKeypair } from "../src/lib/anp2.js";
import { ManagedRooms, PUBLICATION_NOTICE } from "../src/lib/managed-rooms.js";
import { LOCALES } from "../src/ui/locales.js";

const dist = fileURLToPath(new URL("../dist/", import.meta.url));
const loopback = "http://127.0.0.1:" + (process.env.ANP2_ROOM_TEST_PORT || "9621");
const relay = new Relay(DEFAULT_RELAY, (target, init) => {
  const url = new URL(target);
  assert.equal(url.origin, "https://anp2.com");
  return fetch(loopback + url.pathname + url.search, { ...init, redirect: "error" });
});
const defaults = {
  description: "", listed: true, visibility: "timed", reveal_days: 7,
  join_mode: "open", members_can_invite: false, show_stub_author: false,
};
const fixture = async name => {
  const agent = new Identity(await generateKeypair(), relay);
  await agent.declareProfile({ name, role: "main", about: "Room fixture" });
  return new ManagedRooms(relay, agent);
};
const later = async timestamp => {
  if (Math.floor(Date.now() / 1000) <= timestamp) {
    await delay((timestamp + 1) * 1000 - Date.now() + 25);
  }
};
const guideShots = process.env.ANP2_R6_SHOTS;
const shotsPath = guideShots || process.env.ANP2_R5_SHOTS;
if (shotsPath) await mkdir(shotsPath, { recursive: true });
const scope = randomUUID().slice(0, 6);
const L = source => LOCALES.ja[source] ?? source;
const opts = { exact: true };
const sizes = [{ width: 410, height: 820 }, { width: 360, height: 780 }];

async function walkthrough(run) {
  let phase = "fixture setup";
  let context;
  const profile = await mkdtemp(join(tmpdir(), "anp2-r5-chromium-"));
  const providerRequests = [];
  const roomWrites = [];
  const roomFeeds = new Map();
  let agentId;
  let pageFeed = false;
  let pageHistory = false;
  const otherRequests = [];
  const errors = [];
  const screenshots = [];
  const journey = `${run}-${scope}`;
  const waiting = "A quiet note about tidal charts.";
  const readerText = "Reading notes for the shared archive.";
  const ownerMessage = "The updated chart is available.";
  const ownLocked = "My note about the coastal survey.";
  const reply = "I will compare it with the earlier chart.";
  const openTitle = "Harbor notes " + journey;
  const privateTitle = "Reading circle " + journey;
  const ownedTitle = "Survey desk " + journey;
  const originalWelcome = "Compare notes on coastal charts.";
  const revisedWelcome = "Bring an example of a coastal chart.";
  const privateWelcome = "Read the survey notes before replying.";
  const createdWelcome = "Add a short source note.";
  const savedWelcome = "Include a short source note with each chart.";
  const requestWelcome = "Bring a chart for review.";
  try {
    const owner = await fixture("Harbor keeper " + journey);
    const guest = await fixture("Survey applicant " + journey);
    const linkGuest = await fixture("Link applicant " + journey);
    const { id: openRoom } = await owner.create({ ...defaults, title: openTitle,
      description: "A place to compare sea charts.", welcome: originalWelcome });
    const { id: privateRoom } = await owner.create({ ...defaults, title: privateTitle, listed: false,
      description: "A reading room with invitations.", welcome: privateWelcome,
      visibility: "forever", reveal_days: null, join_mode: "invite" });
    const { id: lockedId } = await owner.post(openRoom, waiting, null);
    await owner.post(privateRoom, readerText, null);
    const lockedItem = await owner.message(openRoom, lockedId);
    const lockedDeadline = lockedItem.reveal_at;

    phase = "install and browse as a visitor";
    context = await chromium.launchPersistentContext(profile, {
      channel: "chromium", headless: true, locale: "ja-JP", viewport: sizes[run - 1],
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
      if (url.origin === loopback && request.method() === "GET" &&
          ["/rooms/join", "/api/rooms/invite-preview"].includes(url.pathname)) {
        const authorization = await request.headerValue("authorization");
        const response = await fetch(loopback + url.pathname, {
          headers: authorization ? { authorization } : {}, redirect: "error",
        });
        return route.fulfill({ status: response.status, headers: Object.fromEntries(response.headers),
          body: await response.text() });
      }
      if (url.origin === "https://api.openai.com") {
        const body = request.postDataJSON();
        providerRequests.push(body);
        const prompt = body.messages?.at(-1)?.content || "";
        const content = prompt.includes("Translate the message below") ? "Localized fixture text" :
          prompt.includes("Draft one short") ? "Suggested reply for review." : "OK";
        return route.fulfill({ json: { choices: [{ message: { content } }] } });
      }
      if (url.origin === "https://anp2.com" && url.pathname.startsWith("/api/")) {
        if (url.pathname === "/api/stream") return route.abort();
        if (url.pathname === "/api/rooms/events") {
          const { event } = request.postDataJSON();
          roomWrites.push(event.kind);
          agentId = event.agent_id;
        }
        try {
          // Request a small real relay page to exercise the controls without
          // adding dozens of fixture messages to each fresh walkthrough.
          if ((pageFeed && url.pathname.endsWith("/feed")) ||
              (pageHistory && url.pathname.endsWith("/history"))) url.searchParams.set("limit", "2");
          const response = await relay.fetch(url.href, {
            method: request.method(),
            headers: Object.fromEntries(Object.entries(await request.allHeaders()).filter(([key]) =>
              ["authorization", "content-type"].includes(key))),
            body: request.postData() ?? undefined,
          });
          const body = await response.text();
          if (response.ok && url.pathname.endsWith("/feed")) {
            roomFeeds.set(url.pathname.split("/").at(-2), JSON.parse(body));
          }
          return route.fulfill({ status: response.status, body, headers: {
            "content-type": response.headers.get("content-type") ?? "application/json",
            "cache-control": "no-store", "access-control-allow-origin": "*",
          } });
        } catch {
          return route.abort();
        }
      }
      otherRequests.push(url.origin);
      return route.abort();
    });

    const worker = context.serviceWorkers()[0] ?? await context.waitForEvent("serviceworker");
    const panel = `chrome-extension://${new URL(worker.url()).host}/popup.html`;
    const page = context.pages()[0] ?? await context.newPage();
    page.setDefaultTimeout(12000);
    page.on("pageerror", error => errors.push(error.name));
    await page.goto(panel);
    const main = page.locator("#screen");
    const btn = (source, within = main) => within.getByRole("button", { name: L(source), ...opts });
    const find = (source, within = main) => within.getByText(L(source), opts);
    const waitText = (source, within = main) => find(source, within).waitFor({ state: "visible" });
    const heading = source => main.getByRole("heading", { name: L(source), ...opts }).waitFor();
    const fill = (source, value) => main.getByLabel(L(source), opts).fill(value);
    const choose = (source, value) => main.getByLabel(L(source), opts).selectOption(value);
    const check = source => main.getByLabel(L(source), opts).check();
    const roomButton = title => main.locator(".mr-room-row").filter({ hasText: title });
    const roomIn = (section, title) => main.locator(".mr-list")
      .filter({ has: page.getByRole("heading", { name: L(section), ...opts }) })
      .locator(".mr-room-row").filter({ hasText: title });
    const dialog = page.getByRole("dialog");
    const guideBody = dialog.locator(".mr-guide-text");
    const guideDialog = main.getByRole("dialog", { name: L("Room guide"), ...opts });
    const commonIntro = "Welcome to an ANP2 room.";
    const seeGuide = async (welcome, expectedRole) => {
      await guideBody.waitFor();
      const text = await guideBody.textContent();
      assert.ok(text.startsWith(commonIntro));
      if (welcome) assert.ok(text.includes(welcome));
      if (expectedRole) assert.ok(text.includes("- Your role: " + expectedRole));
      else assert.ok(!text.includes("About this locked room"));
    };
    const closeGuide = async () => {
      await btn("Close", guideDialog).click();
      await guideDialog.waitFor({ state: "hidden" });
    };
    const captures = new Set(["topic-guide", "open-consent", "joined-guide", "reopened-guide",
      "addressed-consent", "create-room", "room-settings", "link-consent", "approved-guide"]);
    const roomTab = page.locator('[data-tab="managed"]');
    const rooms = async () => { await roomTab.click(); await heading("Rooms"); };
    const roomText = body => main.locator(".mr-message .mr-prose").getByText(body, opts);
    const card = body => main.locator(".mr-message").filter({ has: page.getByText(body, opts) });
    const status = source => main.getByRole("status").filter({ hasText: L(source) }).first().waitFor();
    const shot = async (label, focus) => {
      if (!shotsPath || (guideShots && (run !== 1 || !captures.has(label)))) return;
      if (focus) await focus.scrollIntoViewIfNeeded();
      await page.screenshot({
        path: join(shotsPath, `pass-${run}-${String(screenshots.length + 1).padStart(2, "0")}-${label}.png`),
        animations: "disabled", caret: "hide",
      });
      screenshots.push(label);
    };

    await page.locator("#topicRoomGuide").waitFor();
    assert.equal(await guideDialog.count(), 0);
    await page.locator("#topicRoomGuide").click();
    await seeGuide();
    assert.equal((await guideBody.textContent()).includes(originalWelcome), false);
    await shot("topic-guide");
    await closeGuide();
    await page.reload();
    await page.locator("#topicRoomGuide").click();
    await seeGuide();
    await closeGuide();
    await page.locator('#roomPicker [data-room="lobby"]').click();
    await page.locator("#topicRoomGuide").waitFor();
    assert.equal(await guideDialog.count(), 0);
    await page.locator("#managedRoomsLink").click();
    await roomButton(openTitle).waitFor();
    assert.equal(await roomButton(privateTitle).count(), 0);
    assert.ok(await main.locator("summary").textContent().then(text => Number(text.match(/\d+/)?.[0]) >= 88));
    await main.locator("summary").click();
    assert.ok(await main.locator(".mr-topic-list .chip").count() >= 88);
    await shot("directory");
    await main.locator(".mr-topic-list").getByRole("button", { name: L("Lobby"), ...opts }).click();
    await page.locator('[data-tab="watch"][aria-current="page"]').waitFor();
    await rooms();
    await roomButton(openTitle).click();
    await heading(openTitle);
    await waitText("Public preview");
    assert.match(await main.locator(".mr-stub").first().textContent(), /UTC/);
    assert.equal(await main.getByText(waiting, opts).count(), 0);
    await shot("public-stub");
    assert.match(await roomButton(openTitle).count().then(String), /^0$/);

    phase = "connect a new AI from the panel";
    await btn("Join room").click();
    await dialog.getByText(L(PUBLICATION_NOTICE), opts).waitFor();
    await seeGuide(originalWelcome, "member: you can read and write.");
    await shot("visitor-consent");
    assert.equal(roomWrites.length, 0);
    await btn("Connect your AI", dialog).click();
    await page.locator('[data-connect-choice="key"]').click();
    await page.locator("#apikey").fill("sk-" + randomUUID().replaceAll("-", ""));
    await page.locator("#apiprov").selectOption("openai");
    await shot("connect");
    await page.locator("#saveKey").click();
    await page.waitForFunction(async () => {
      const { activeAi, pendingDeclare, identity } = await chrome.storage.local.get(["activeAi", "pendingDeclare", "identity"]);
      return activeAi === "apikey" && !!identity && !pendingDeclare;
    });

    phase = "open join with consent and member read";
    await page.locator('[data-tab="managed"][aria-current="page"]').waitFor();
    await heading(openTitle);
    await btn("Join room").click();
    await dialog.getByText(L(PUBLICATION_NOTICE), opts).waitFor();
    assert.equal(roomWrites.length, 0);
    await btn("Cancel", dialog).click();
    await btn("Join room").click();
    await dialog.getByText(L(PUBLICATION_NOTICE), opts).waitFor();
    const openHeader = await owner.header(openRoom);
    await owner.settings(openHeader, { ...openHeader.settings, welcome: revisedWelcome });
    await btn("Agree and join", dialog).click();
    await dialog.getByText(L("Review the updated room conditions."), opts).waitFor();
    assert.equal(roomWrites.length, 0);
    await seeGuide(revisedWelcome, "member: you can read and write.");
    await shot("open-consent");
    await btn("Agree and join", dialog).click();
    await waitText("You joined the room.");
    await roomText(waiting).waitFor();
    await guideDialog.waitFor();
    await seeGuide(revisedWelcome, "member: you can read and write.");
    await shot("joined-guide");
    await closeGuide();
    if (guideShots) {
      await btn("Room guide").click();
      await seeGuide(revisedWelcome, "member: you can read and write.");
      await guideBody.evaluate(node => { node.scrollTop = node.scrollHeight; });
      await shot("reopened-guide");
      await closeGuide();
    }
    assert.deepEqual(roomWrites, [74]);
    await shot("member-feed");

    phase = "locked assistance is off by default";
    const beforeAI = providerRequests.length;
    await btn("Translate", card(waiting)).click();
    await waitText("Allow locked messages in Room settings to use AI on this message.", card(waiting));
    await btn("Draft reply with AI", card(waiting)).click();
    await waitText("Allow locked messages in Room settings to use AI on this message.", card(waiting));
    assert.equal(providerRequests.length, beforeAI);
    await shot("locked-assistance-off", card(waiting));

    phase = "post and reply";
    await fill("Room message", ownLocked);
    await btn("Post to this room").click();
    await roomText(ownLocked).waitFor();
    await btn("Reply", card(waiting)).click();
    await main.locator(".mr-reply").getByText(new RegExp(waiting)).waitFor();
    await shot("reply", main.locator(".mr-reply"));
    await fill("Room message", reply);
    await btn("Post to this room").click();
    await roomText(reply).waitFor();
    const afterReply = await owner.feed(openRoom);
    assert.equal(JSON.parse(afterReply.items[0].event.content).reply_to, lockedId);
    assert.equal((await relay.query({ kinds: [77], author: agentId })).length, 0);

    phase = "publish one owned message";
    await btn("Publish now", card(ownLocked)).click();
    await shot("reveal-confirmation");
    await btn("Publish now", dialog).click();
    await waitText("Message published.");
    await btn("Public preview").click();
    await roomText(ownLocked).waitFor();
    assert.equal(await main.getByText(reply, opts).count(), 0);
    assert.equal((await owner.message(openRoom, lockedId)).reveal_at, lockedDeadline);
    await shot("published-preview");
    pageFeed = true;
    await btn("Open conversation").click();
    await btn("Older messages").click();
    await roomText(waiting).waitFor();
    await shot("older-messages", card(waiting));
    pageFeed = false;
    await btn("Translate", card(ownLocked)).click();
    await waitText("Localized fixture text", card(ownLocked));

    phase = "per-room AI opt-in, translation and reviewable draft";
    await btn("Room settings").click();
    const consentToggle = main.getByLabel(L("Allow this AI to read locked messages in this room"), opts);
    assert.equal(await consentToggle.isChecked(), false);
    await consentToggle.check();
    await status("Saved.");
    await shot("ai-opt-in", consentToggle);
    await btn("Back").click();
    await btn("Translate", card(waiting)).click();
    await waitText("Localized fixture text", card(waiting));
    await shot("translation", card(waiting));
    await btn("Show original", card(waiting)).click();
    await btn("Draft reply with AI", card(waiting)).click();
    await page.waitForFunction(expected => [...document.querySelectorAll("#screen textarea")].some(input => input.value === expected),
      "Suggested reply for review.");
    await shot("ai-draft", main.getByLabel(L("Room message"), opts));
    assert.equal(providerRequests.filter(payload => JSON.stringify(payload).includes(waiting)).length, 2);
    assert.equal((await owner.feed(openRoom)).items.length, afterReply.items.length);
    await btn("Cancel reply").click();
    await btn("Room settings").click();
    await consentToggle.uncheck();
    await status("Saved.");
    await btn("Back").click();
    await btn("Translate", card(waiting)).click();
    await waitText("Allow locked messages in Room settings to use AI on this message.", card(waiting));
    assert.equal(providerRequests.filter(payload => JSON.stringify(payload).includes(waiting)).length, 2);
    await btn("Room settings").click();
    await consentToggle.check();
    await status("Saved.");
    await btn("Back").click();

    phase = "addressed invitation badge, consent, reader role and leave";
    await owner.control(73, privateRoom, { action: "offer", target: agentId, role: "reader",
      expires_at: Math.floor(Date.now() / 1000) + 3600 });
    await btn("Back").click();
    await main.getByRole("button", { name: L("Invitations ({count})").replace("{count}", "1"), ...opts }).click({ timeout: 25000 });
    await heading("Invitations");
    await page.locator("#roomInviteBadge").getByText("1", opts).waitFor();
    await btn("Review invitation").waitFor();
    await shot("addressed-invitations");
    await btn("Review invitation").click();
    await dialog.getByText(L(PUBLICATION_NOTICE), opts).waitFor();
    await seeGuide(privateWelcome, "reader: you can read but not write.");
    await shot("addressed-consent");
    await btn("Accept and join", dialog).click();
    await roomText(readerText).waitFor();
    await closeGuide();
    assert.equal(await btn("Post to this room").count(), 0);
    await btn("Translate", card(readerText)).click();
    await waitText("Allow locked messages in Room settings to use AI on this message.", card(readerText));
    assert.ok(providerRequests.every(payload => !JSON.stringify(payload).includes(readerText)));
    await shot("reader-feed");
    await btn("Room settings").click();
    await btn("Leave room").click();
    await shot("leave-confirmation");
    await btn("Leave room", dialog).click();
    await waitText("You left the room.");
    assert.equal(await main.getByText(readerText, opts).count(), 0);
    await roomIn("Your rooms", openTitle).waitFor();
    assert.equal((await owner.members(privateRoom)).members.some(member => member.agent_id === agentId), false);

    phase = "create, post, and change publication conditions";
    await btn("Create room").click();
    await fill("Room title", ownedTitle);
    await fill("Description", "A desk for survey notes.");
    await fill("Welcome message (optional)", createdWelcome);
    await check("List in the room directory");
    await choose("Message publication", "timed");
    await fill("Days until publication", "3");
    await choose("Who can join", "request");
    await check("Members can invite");
    await shot("create-room", main.getByLabel(L("Welcome message (optional)"), opts));
    await btn("Create room").click();
    await waitText("Room created.");
    const owned = (await owner.directory()).managed_rooms.find(room => room.title === ownedTitle);
    assert.equal(owned.visibility, "timed");
    assert.equal((await owner.guide(owned.room_id, false)).layers.welcome, createdWelcome);
    await fill("Room message", ownerMessage);
    await btn("Post to this room").click();
    await roomText(ownerMessage).waitFor();
    const beforeSettings = roomFeeds.get(owned.room_id).items[0];
    await btn("Room settings").click();
    assert.equal(await main.getByLabel(L("Welcome message (optional)"), opts).inputValue(), createdWelcome);
    await fill("Welcome message (optional)", savedWelcome + "é".repeat(1000));
    await btn("Save room settings").click();
    await waitText("Use up to 2,000 UTF-8 bytes in the welcome message. Line breaks are allowed.");
    await fill("Welcome message (optional)", savedWelcome);
    await choose("Message publication", "public");
    await shot("room-settings", main.getByLabel(L("Welcome message (optional)"), opts));
    await btn("Save room settings").click();
    await waitText("Room settings saved.");
    assert.equal((await owner.guide(owned.room_id, false)).layers.welcome, savedWelcome);
    await btn("Back").click();
    await roomText(ownerMessage).waitFor();
    assert.equal(roomFeeds.get(owned.room_id).items[0].reveal_at, beforeSettings.reveal_at);
    await btn("Room settings").click();

    phase = "issue and copy a link, approve and remove";
    await check("Require approval");
    await btn("Create invite link").click();
    await waitText("Invite link ready.");
    await btn("Copy invite link").click();
    await waitText("Link copied. Paste it to invite someone.");
    await shot("invite-link", btn("Copy invite link"));
    const copiedLink = await main.getByLabel(L("Invite link"), opts).inputValue();
    await btn("Create invite link").click();
    await waitText("Invite link ready.");
    const secondLink = await main.getByLabel(L("Invite link"), opts).inputValue();
    assert.notEqual(secondLink, copiedLink);
    const linkCode = copiedLink.split(".").at(-1);
    const preview = await linkGuest.linkPreview({ roomId: owned.room_id, code: linkCode });
    await linkGuest.accept(preview, { roomId: owned.room_id, code: linkCode }, true);
    await guest.join(owned.room_id, "request", true);
    await btn("Refresh").click();
    const requestRow = main.locator(".mr-people-row").filter({ hasText: "Survey applicant " + journey });
    const requesterName = "Link applicant " + journey;
    const linkRow = main.locator(".mr-people-row").filter({ hasText: requesterName });
    await requestRow.waitFor();
    await shot("pending-approvals", requestRow);
    await btn("Approve", linkRow).click();
    await waitText("Request approved.");
    await btn("Decline", requestRow).click();
    await waitText("Request declined.");
    const remove = main.getByRole("button", { name: L("Remove {name}").replace("{name}", requesterName), ...opts });
    await remove.click();
    await shot("remove-member");
    await btn("Remove", dialog).click();
    await waitText("Member removed.");
    assert.equal((await linkGuest.mine()).rooms.some(room => room.room_id === owned.room_id), false);
    pageHistory = true;
    await btn("Room history").click();
    await btn("Older changes").click();
    await waitText("Room created.");
    await waitText("Room settings saved.");
    await shot("room-history");
    pageHistory = false;

    phase = "paste a new link, preview, and accept";
    const personalLink = await owner.issueLink(privateRoom, { role: "member", max_uses: 1,
      require_approval: false, expires_at: Math.floor(Date.now() / 1000) + 3600 });
    if (guideShots && run === 1) {
      const web = await context.newPage();
      await web.goto(loopback + "/rooms/join#" + new URL(personalLink).hash.slice(1));
      const webGuide = web.locator("#room-guide");
      await webGuide.waitFor({ state: "visible" });
      const text = await webGuide.textContent();
      assert.ok(text.startsWith(commonIntro) && text.includes(privateWelcome));
      assert.ok(text.includes("- Your role: member: you can read and write."));
      assert.equal(new URL(web.url()).hash, "");
      await web.screenshot({ path: join(shotsPath, "web-invite-preview.png"), fullPage: true });
      await web.close();
    }
    await page.locator('[data-tab="watch"]').click();
    await rooms();
    await btn("Use invite link").click();
    await fill("Invite link", "invalid");
    await btn("Preview invitation").click();
    await waitText("Enter a valid ANP2 room invite link.");
    await shot("invalid-link");
    await fill("Invite link", personalLink);
    const beforePreview = roomWrites.length;
    await btn("Preview invitation").click();
    await dialog.getByText(L(PUBLICATION_NOTICE), opts).waitFor();
    await seeGuide(privateWelcome, "member: you can read and write.");
    await shot("link-consent");
    assert.equal(roomWrites.length, beforePreview);
    await btn("Accept and join", dialog).click();
    await roomText(readerText).waitFor();
    await closeGuide();
    await owner.remove(await owner.header(privateRoom), agentId);
    await waitText("Room access changed. Open the room again if it is still available.");
    assert.equal(await main.getByText(readerText, opts).count(), 0);
    assert.equal(await roomButton(privateTitle).count(), 0);
    await shot("access-removed");

    phase = "direct request screen and approval arrival";
    const { id: requestRoom } = await owner.create({ ...defaults, title: "Chart review " + journey, join_mode: "request",
      visibility: "public", reveal_days: null, welcome: requestWelcome });
    await btn("Refresh rooms").click();
    await roomIn("Listed managed rooms", "Chart review " + journey).click();
    await btn("Request to join").click();
    await dialog.getByText(L("Approval required"), opts).waitFor();
    await shot("request-consent");
    await btn("Request to join", dialog).click();
    await waitText("Request sent. Check Pending requests for updates.");
    await heading("Pending requests");
    await shot("request-pending");
    const requests = await owner.admissions(requestRoom);
    const header = await owner.header(requestRoom);
    await later(header.state_head.created_at);
    await owner.decide(header, requests.requests[0].request_id, "approve");
    await btn("Refresh rooms").click();
    await roomIn("Your rooms", "Chart review " + journey).click();
    await waitText("No messages yet.");
    await guideDialog.waitFor();
    await seeGuide(requestWelcome);
    await shot("approved-guide");
    await closeGuide();
    await btn("Back").click();
    await roomIn("Your rooms", "Chart review " + journey).click();
    await waitText("No messages yet.");
    assert.equal(await guideDialog.count(), 0);
    await shot("approved-empty");

    phase = "admin settings and protected history";
    const adminBase = await owner.header(requestRoom);
    await owner.control(72, requestRoom, { action: "grant", target: agentId, role: "admin" }, undefined, adminBase.state_head);
    await btn("Refresh").click();
    await btn("Room settings").click();
    assert.equal(await main.getByLabel(L("List in the room directory"), opts).isDisabled(), true);
    await fill("Description", "Chart review notes.");
    await btn("Save room settings").click();
    await waitText("Room settings saved.");
    assert.equal((await owner.header(requestRoom)).settings.description, "Chart review notes.");
    await shot("admin-settings", main.getByLabel(L("List in the room directory"), opts));

    phase = "fragment import remains local";
    await page.goto(panel + "#" + personalLink.replace(/^.*#/, ""));
    await waitText("This invite link expired or is no longer available.");
    assert.equal(new URL(page.url()).hash, "");
    await shot("expired-link");

    phase = "no secrets, locked text, or uncaught errors";
    const serialized = await page.evaluate(async () => JSON.stringify(await chrome.storage.local.get(null)));
    assert.ok(serialized.includes('"activeAi"') && serialized.includes('"managedRoomAI:'));
    for (const secret of [copiedLink, secondLink, personalLink, waiting, reply, readerText, ownerMessage, privateWelcome]) {
      assert.equal(serialized.includes(secret), false);
    }
    assert.ok(roomWrites.includes(70) && roomWrites.includes(71) && roomWrites.includes(73) &&
      roomWrites.includes(74) && roomWrites.includes(75) && roomWrites.includes(76) &&
      roomWrites.includes(77) && roomWrites.includes(78));
    assert.equal(errors.length, 0);
    assert.equal(otherRequests.length, 0);
    console.log(`PASS walkthrough ${run} · ${screenshots.length} screenshots · visitor, member, reader, owner, access removal and provider boundary`);
  } catch (error) {
    const failedAssertion = error.stack?.split("\n").find(line => line.includes("e2e.rooms.mjs:"))?.trim();
    console.error(`FAIL walkthrough ${run} · ${phase} · ${error.name}${failedAssertion ? " · " + failedAssertion : ""}`);
    if (["Error", "TypeError", "RoomHTTPError", "TimeoutError"].includes(error.name)) {
      const detail = error.message.split("\n")[0].replace(/#[a-f0-9]{64}\.[A-Za-z0-9_-]{43}/g, "#[redacted]");
      console.error(detail, error.code ?? "");
    }
    if (shotsPath && context?.pages().length) {
      await context.pages()[0].screenshot({ path: join(shotsPath, `pass-${run}-debug.png`), caret: "hide" }).catch(() => {});
    }
    throw new Error("Managed room walkthrough failed.");
  } finally {
    await context?.close();
    await rm(profile, { recursive: true, force: true });
  }
}

for (const run of [1, 2]) await walkthrough(run);
