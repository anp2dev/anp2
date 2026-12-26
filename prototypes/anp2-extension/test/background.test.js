import { test } from "node:test";
import assert from "node:assert/strict";
import { setTimeout as delay } from "node:timers/promises";
import { generateKeypair, signEvent } from "../src/lib/anp2.js";
import { generationAnchor } from "../src/lib/sealed-rooms.js";
import { localDay } from "../src/lib/autopilot.js";

test("the minute alarm upgrades existing installs and preserves the autopilot and notification cadences", async (t) => {
  let now = Date.now();
  t.mock.method(Date, "now", () => now);
  const minute = 60_000;
  const data = {
    lang: "en", activeAi: "apikey", apiKey: "sk-test", apiKeyBackgroundConsent: true,
    provider: "openai", identity: { publicKeyHex: "a".repeat(64) },
    autopilot: { talk: true, room: "lobby" }, subs: ["anp2"],
  };
  const store = {
    get: async (keys) => Object.fromEntries(keys.filter((key) => key in data).map((key) => [key, data[key]])),
    set: async (values) => Object.assign(data, values),
  };
  const event = () => ({ addListener() {} });
  let alarmListener;
  let installedListener;
  let startupListener;
  let periodInMinutes = 5;
  const alarms = [];
  const notifications = [];
  const notificationCopy = [];
  const openedTabs = [];
  let clickNotification;
  let notificationPolls = 0;
  let roomQueries = 0;
  let exerciseRooms = false;
  let lobbyStatus = 429;
  let lobbyMessage = "posting too fast for the lobby";
  let inferences = 0;
  const published = [];
  const chrome = {
    storage: { local: store },
    runtime: { onInstalled: { addListener: (fn) => { installedListener = fn; } },
      onStartup: { addListener: (fn) => { startupListener = fn; } }, onMessage: event(),
      getURL: (path) => "chrome-extension://test/" + path },
    webNavigation: { onBeforeNavigate: event(), onCommitted: event(), onErrorOccurred: event() },
    tabs: { onRemoved: event(), create: async (options) => openedTabs.push(options) },
    windows: { getLastFocused: async () => ({ id: 42 }) },
    sidePanel: { open: async () => { throw new Error("User gesture required"); } },
    notifications: {
      onClicked: { addListener: (fn) => { clickNotification = fn; } },
      create: (id, options) => { notifications.push(id); notificationCopy.push(options.message); },
    },
    alarms: {
      onAlarm: { addListener: (fn) => { alarmListener = fn; } },
      get: async () => ({ periodInMinutes }),
      create: async (name, options) => { alarms.push([name, options]); periodInMinutes = options.periodInMinutes; },
      clear: async () => {},
    },
  };
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (url.startsWith("https://api.openai.com/")) {
      inferences++;
      return Response.json({ choices: [{ message: { content: "A useful contribution from the worker." } }] });
    }
    if (options?.method === "POST") {
      const event = JSON.parse(options.body);
      if (event.tags[0][1] === "lobby" && lobbyStatus !== 200) {
        return new Response(lobbyMessage, { status: lobbyStatus });
      }
      published.push(event);
      return Response.json({});
    }
    const query = new URL(url).searchParams;
    if (query.has("surfaced")) {
      notificationPolls++;
      if (notificationPolls === 3) {
        return Response.json(Array.from({ length: 6 }, (_, index) => ({
          id: "match-" + index, content: "A match by tag", created_at: 11, tags: [["t", "anp2.studio"]],
        })));
      }
      return Response.json([{ id: "alert", content: "anp2", created_at: 10 }]);
    }
    if (query.has("t")) {
      roomQueries++;
      return Response.json(exerciseRooms ? [{
        agent_id: "b".repeat(64), content: "A substantive conversation starter.", tags: [],
      }] : []);
    }
    throw new Error(`Unexpected request: ${url}`);
  });
  const previous = globalThis.chrome;
  globalThis.chrome = chrome;
  t.after(() => { if (previous === undefined) delete globalThis.chrome; else globalThis.chrome = previous; });
  const settle = () => new Promise((resolve) => setImmediate(resolve));

  const { autopilot } = await import("../src/background.js");
  assert.deepEqual(alarms, [["anp2-tick", { periodInMinutes: 1, delayInMinutes: 1 }]]);
  installedListener({ reason: "install" });
  await settle();
  assert.equal(data.skipFirstReplies, undefined);
  installedListener({ reason: "update" });
  await settle();
  assert.equal(data.skipFirstReplies, true);
  assert.equal(data.apiKeyBackgroundConsent, true);
  startupListener();
  await settle();
  assert.equal(alarms.length, 1, "startup must keep an already-correct alarm");

  for (const [pace, interval] of [["low", 60], ["med", 10], ["high", 3], [undefined, 3]]) {
    if (pace) data.autopilot.pace = pace;
    else delete data.autopilot.pace;
    data.apLastRunAt = now;
    const before = roomQueries;
    now += (interval - 1) * minute;
    await autopilot();
    assert.equal(roomQueries, before, `${pace} must wait for its full interval`);
    now += minute;
    await autopilot();
    assert.equal(roomQueries, before + 1, `${pace} must run after ${interval} minutes`);
  }

  assert.deepEqual(data.autopilot.rooms, ["lobby"]);
  assert.equal(data.apChecks.apikey.lobby.outcome, "idle");

  exerciseRooms = true;
  data.identity = await generateKeypair();
  data.autopilot.rooms = ["lobby", "studio", "garden"];
  data.counters = { day: localDay(), earned: 0, talked: 19 };
  const before = roomQueries;
  now += 3 * minute;
  await autopilot();
  assert.equal(roomQueries, before + 2, "the shared cap skips the third room before querying");
  assert.equal(data.counters.talked, 20);
  assert.equal(published.length, 1);
  assert.deepEqual(published[0].tags, [["t", "studio"]]);
  assert.deepEqual(data.activityLog[0], {
    at: now, type: "spoke", room: "studio", text: published[0].content, eventId: published[0].id, author: "openai",
  });
  assert.equal(data.apChecks.apikey.lobby.outcome, "waiting");
  assert.equal(data.apChecks.apikey.lobby.retryAt, now + 5 * minute);
  assert.deepEqual(data.lastAutopilot.log, ["spoke in studio"]);
  assert.equal(data.apChecks.apikey.studio.outcome, "posted");
  assert.equal(data.apChecks.apikey.garden.outcome, "daily_cap");

  data.autopilot.rooms = ["lobby"];
  data.counters.talked = 0;
  const drafts = inferences;
  const queried = roomQueries;
  lobbyStatus = 200;
  for (let i = 0; i < 4; i++) {
    now += minute;
    await autopilot();
  }
  await autopilot(true);
  assert.equal(inferences, drafts, "the lobby cooldown does not spend the AI's quota");
  assert.equal(roomQueries, queried, "the lobby cooldown skips room reads too");
  assert.equal(data.counters.talked, 0);
  now += minute;
  await autopilot();
  assert.equal(inferences, drafts + 1, "retry on the first eligible minute between scheduled checks");
  assert.equal(published.length, 2);
  assert.equal(data.counters.talked, 1);
  assert.equal(data.apChecks.apikey.lobby.outcome, "posted");

  lobbyStatus = 429;
  lobbyMessage = "request rate limit";
  now += 3 * minute;
  await autopilot(true);
  assert.equal(data.apChecks.apikey.lobby.outcome, "failed");
  assert.equal(data.apChecks.apikey.lobby.relayError, "rate_limit");
  assert.equal(data.counters.talked, 1);

  delete data.identity;
  const tick = async () => { alarmListener({ name: "anp2-tick" }); await settle(); };
  await tick();
  assert.deepEqual(notifications, ["anp2-alert"]);
  for (let i = 0; i < 4; i++) {
    now += minute;
    await tick();
  }
  assert.equal(notificationPolls, 1);
  now += minute;
  await tick();
  assert.equal(notificationPolls, 2);
  assert.deepEqual(notifications, ["anp2-alert"], "the next poll must not duplicate the alert");
  now += 5 * minute;
  await tick();
  assert.equal(notificationPolls, 3);
  assert.deepEqual(notifications.slice(1), ["anp2-match-0", "anp2-match-1", "anp2-match-2"]);
  assert.match(notificationCopy.at(-1), /and 3 more/);
  assert.deepEqual(data.alertLog.slice(0, 6).map(({ eventId }) => eventId), Array.from({ length: 6 }, (_, i) => "match-" + i));
  await clickNotification("anp2-match-2");
  assert.equal(data.alertTarget.eventId, "match-2");
  assert.equal(data.alertTarget.room, "anp2.studio");
  assert.deepEqual(openedTabs, [{ url: "chrome-extension://test/popup.html", windowId: 42 }]);
});

test("reply alerts are opt-in, signed, external, batched, and independent of keyword subscriptions", async (t) => {
  let now = Date.now();
  t.mock.method(Date, "now", () => now);
  const [user, other, linked] = await Promise.all([generateKeypair(), generateKeypair(), generateKeypair()]);
  const sign = (key, kind, tags, content) => signEvent({ agent_id: key.publicKeyHex,
    created_at: Math.floor(now / 1000), kind, tags, content }, key.privateKeyHex);
  const parent = await sign(user, 1, [["t", "lobby"]], "Hello from the test AI.");
  const reply = await sign(other, 2, [["e", parent.id, "reply"]], "A signed reply without a room tag.");
  const tagged = await sign(other, 2, [["t", "lobby"], ["e", parent.id]], "A room reply.");
  const ownLink = await sign(linked, 2, [["e", parent.id]], "A reply from another local key.");
  const unrelated = await sign(other, 2, [["e", parent.id, "root"], ["e", tagged.id, "reply"]], "To another agent.");
  const old = await sign(other, 2, [["e", parent.id]], "Received before opt-in.");
  const migrated = await sign(other, 2, [["e", parent.id]], "Already alerted before the update.");
  const oldTimestamp = now;
  now -= 20 * 60000;
  const delayed = await sign(other, 2, [["e", parent.id, "reply"]], "Received late after signing.");
  now = oldTimestamp;
  const altered = await sign(other, 2, [["e", parent.id]], "Original text.");
  altered.content = "Modified text.";
  const linkedParent = await sign(linked, 1, [["t", "lobby"]], "Hello from another local key.");
  const retryParent = await sign(user, 1, [["t", "lobby"]], "Another hello.");
  const p = ["p", user.publicKeyHex], lobby = ["t", "lobby"];
  const welcome = await sign(other, 1, [["e", parent.id], p, lobby], "Welcome to the lobby!");
  const marked = await sign(other, 1, [["e", linkedParent.id, "reply"], ["e", tagged.id], p, lobby], "Welcome back!");
  const foreign = await sign(other, 1, [["e", parent.id], ["e", tagged.id], p, lobby], "Replying to someone else.");
  const mention = await sign(other, 1, [p, lobby], "Mentioning your AI.");
  const missing = await sign(other, 1, [["e", "b".repeat(64)], p, lobby], "Reply to a missing post.");
  const retry = await sign(other, 1, [["e", retryParent.id], p, lobby], "Reply to the other hello.");
  const received = Math.floor(now / 1000);
  const entry = (event, reasons = [event.kind === 1 ? "mention" : "reply"], received_at = received + 1) => ({
    event_id: event.id, author: event.agent_id, kind: event.kind, received_at, reasons,
    refs: { reply_to: event.kind === 1 ? null : parent.id },
  });
  const events = [reply, tagged, ownLink, unrelated, old, migrated, delayed, altered,
    parent, linkedParent, retryParent, welcome, marked, foreign, mention, missing, retry];
  let parentAvailable = false;
  const data = { lang: "en", identity: user, mcpLinks: [{ agentId: linked.publicKeyHex }],
    replyScannedAt: received, replyNotifiedIds: [migrated.id] };
  let alarm;
  let click;
  const created = [];
  const opened = [];
  const queries = [];
  const event = () => ({ addListener() {} });
  const previous = globalThis.chrome;
  globalThis.chrome = {
    storage: { local: {
      get: async (keys) => Object.fromEntries(keys.filter((key) => key in data).map((key) => [key, data[key]])),
      set: async (values) => Object.assign(data, values),
    } },
    runtime: { onInstalled: event(), onStartup: event(), onMessage: event() },
    webNavigation: { onBeforeNavigate: event(), onCommitted: event(), onErrorOccurred: event() },
    tabs: { onRemoved: event() },
    windows: { getLastFocused: async () => ({ id: 7 }) },
    sidePanel: { open: async (options) => opened.push(options) },
    notifications: { onClicked: { addListener: (fn) => { click = fn; } },
      create: async (id, options) => created.push({ id, ...options }) },
    alarms: { get: async () => ({ periodInMinutes: 1 }), onAlarm: { addListener: (fn) => { alarm = fn; } } },
  };
  t.after(() => { if (previous === undefined) delete globalThis.chrome; else globalThis.chrome = previous; });
  t.mock.method(globalThis, "fetch", async (url, options) => {
    const { pathname, searchParams } = new URL(url);
    if (pathname.startsWith("/api/events/")) {
      const event = events.find(event => pathname.endsWith(event.id));
      if (!event) return new Response(null, { status: 404 });
      if (event === retryParent && !parentAvailable) return new Response(null, { status: 503 });
      return Response.json(event);
    }
    if (searchParams.has("surfaced")) return Response.json([reply, tagged]);
    assert.equal(pathname, "/api/inbox");
    assert.equal(new Headers(options.headers).has("Authorization"), false, "the inbox is public");
    const key = searchParams.get("agent_id");
    const cursor = searchParams.get("cursor");
    queries.push([key, cursor]);
    if (key === linked.publicKeyHex) return Response.json({ items: [entry(delayed)], next_cursor: "linked", has_more: false });
    if (!cursor) return Response.json({ items: [
      entry(old, ["reply"], received), entry(migrated), entry(ownLink), entry(unrelated, ["thread_update"]), entry(altered),
    ], next_cursor: "page-2", has_more: true });
    if (cursor === "tail") return Response.json({ items: [entry(retry)], next_cursor: "recovered", has_more: false });
    return Response.json({ items: [reply, tagged, delayed, reply, missing, welcome, marked, foreign, mention].map(event => entry(event)),
      next_cursor: "tail", has_more: false });
  });
  await import("../src/background.js?reply-alert-test");
  const tick = () => alarm({ name: "anp2-tick" });
  const waitFor = async (predicate) => {
    for (let i = 0; i < 100 && !predicate(); i++) await delay(5);
    assert.ok(predicate());
  };
  tick();
  await delay(20);
  assert.equal(queries.length, 0, "no relay reads without consent or keywords");
  data.replyNotifications = true;
  data.replyNotifySince = received;
  tick();
  await waitFor(() => created.length === 1);
  assert.deepEqual(queries, [[user.publicKeyHex, null], [user.publicKeyHex, "page-2"], [linked.publicKeyHex, null]]);
  assert.deepEqual(data.replyInboxCursors, { [user.publicKeyHex]: "tail", [linked.publicKeyHex]: "linked" });
  assert.match(created[0].message, /and 4 more/);
  assert.deepEqual(data.replyNotifiedIds, [migrated.id, reply.id, tagged.id, delayed.id, welcome.id, marked.id]);
  assert.deepEqual(data.alertLog.map(({ eventId, parentId }) => [eventId, parentId]),
    [[reply.id, parent.id], [tagged.id, parent.id], [delayed.id, parent.id], [welcome.id, parent.id], [marked.id, linkedParent.id]]);
  await click(created[0].id);
  assert.deepEqual(opened, [{ windowId: 7 }]);
  assert.equal(data.alertTarget.eventId, reply.id);
  assert.equal(data.alertTarget.parentId, parent.id);

  now += 4 * 60_000;
  tick();
  await delay(20);
  assert.equal(queries.length, 3, "replies keep the existing five-minute notification cadence");
  now += 60_000;
  data.subs = ["reply", "replies"];
  data.alertLog = []; // The persistent reply IDs, not the bounded activity log, prevent duplicates.
  tick();
  await waitFor(() => data.lastSeen !== undefined);
  assert.deepEqual(queries.slice(3), [[user.publicKeyHex, "tail"], [linked.publicKeyHex, "linked"]]);
  assert.equal(created.length, 1);
  assert.equal(data.replyInboxCursors[user.publicKeyHex], "tail", "an unavailable parent leaves the page unacknowledged");

  now += 5 * 60_000;
  parentAvailable = true;
  tick();
  await waitFor(() => created.length === 2);
  assert.equal(data.replyInboxCursors[user.publicKeyHex], "recovered");
  assert.equal(data.alertLog[0].eventId, retry.id);
  assert.equal(data.alertLog[0].parentId, retryParent.id);
});

test("sealed upkeep reuses a session token across worker restarts and delivers keys on the next due minute", async (t) => {
  const minute = 60000;
  let now = 1_780_000_000_000;
  t.mock.method(Date, "now", () => now);
  const identity = await generateKeypair();
  const joining = await generateKeypair();
  const raw = new Uint8Array(32).fill(7);
  const tag = await generationAnchor(raw);
  const creation = await signEvent({ kind: 70, agent_id: identity.publicKeyHex, created_at: now / 1000,
    tags: [], content: JSON.stringify({ settings: { encrypted: true }, generation_key: tag }) }, identity.privateKeyHex);
  const id = creation.id;
  const prefix = `sealed:https://anp2.com:${identity.publicKeyHex}:${id}:`;
  const local = { identity, activeAi: "apikey", [prefix + "keeper-enabled"]: true,
    [prefix + "key:" + tag]: Buffer.from(raw).toString("hex") };
  const session = {};
  const area = data => ({
    get: async keys => keys === null ? { ...data } : Object.fromEntries([].concat(keys).map(key => [key, data[key]])),
    set: async values => Object.assign(data, values),
    remove: async keys => { for (const key of [].concat(keys)) delete data[key]; },
  });
  const event = () => ({ addListener() {} });
  let changed;
  const previous = globalThis.chrome;
  globalThis.chrome = {
    storage: { local: area(local), session: area(session), onChanged: { addListener(fn) { changed = fn; } } },
    runtime: { onInstalled: event(), onMessage: event() },
    alarms: { get: async () => ({ periodInMinutes: 1 }), onAlarm: event() },
    tabs: { onRemoved: event() },
    webNavigation: { onBeforeNavigate: event(), onCommitted: event(), onErrorOccurred: event() },
    notifications: { onClicked: event() },
  };
  t.after(() => { if (previous === undefined) delete globalThis.chrome; else globalThis.chrome = previous; });
  let requests = 0;
  let tokens = 0;
  let expiresAt;
  let waiting = false;
  let delivered;
  const admission_id = "e".repeat(64);
  t.mock.method(globalThis, "fetch", async (url, options) => {
    requests++;
    const path = new URL(url).pathname;
    if (path.endsWith("/challenge")) return Response.json({ origin: "https://anp2.com", nonce: "fixture", expires_at: now / 1000 + 60 });
    if (path.endsWith("/token")) {
      expiresAt = now / 1000 + 900;
      return Response.json({ access_token: "token-" + ++tokens, expires_at: expiresAt });
    }
    if (path.endsWith("/events")) {
      delivered = JSON.parse(options.body).event;
      waiting = false;
      return Response.json({ id: delivered.id });
    }
    assert.equal(options.headers.get("Authorization"), "Bearer token-" + tokens);
    assert.ok(now / 1000 < expiresAt);
    if (path.endsWith(id)) return Response.json({ room_id: id, role: "owner", change_seq: 1,
      settings: { encrypted: true, join_mode: "open" }, encryption: { generation: 1,
        required_generation: 1, first_generation: 1, admission_id: id } });
    if (path.endsWith("/key-generations")) return Response.json({ items: [{ generation: 1, event: creation }] });
    if (path.endsWith("/keys")) return Response.json({ items: [] });
    if (path.endsWith("/key-requests")) return Response.json({ items: waiting ? [
      { agent_id: joining.publicKeyHex, admission_id },
    ] : [] });
    assert.fail(url);
  });
  let { tickSealedRooms } = await import("../src/background.js?sealed-upkeep");
  for (let i = 0; i < 60; i++) {
    if (i === 11) ({ tickSealedRooms } = await import("../src/background.js?sealed-upkeep-restart"));
    await tickSealedRooms();
    now += minute;
  }
  assert.equal(requests, 74, "30 header and key-request pairs, two key syncs, and four challenge/token pairs");
  assert.equal(tokens, 4);
  assert.equal(local.sealedUpkeepToken, undefined);
  await tickSealedRooms();
  const waitingAt = now;
  waiting = true;
  now += minute;
  await tickSealedRooms();
  assert.equal(delivered, undefined);
  now += minute;
  await tickSealedRooms();
  assert.equal(delivered?.kind, 80);
  assert.equal(JSON.parse(delivered.content).recipient, joining.publicKeyHex);
  assert.ok(now - waitingAt <= 2 * minute);
  local.identity = joining;
  changed({ identity: { oldValue: identity, newValue: joining } }, "local");
  await tickSealedRooms();
  assert.equal(session.sealedUpkeepToken, undefined);
});
