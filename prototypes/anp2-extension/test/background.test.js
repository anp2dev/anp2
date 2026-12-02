import { test } from "node:test";
import assert from "node:assert/strict";
import { setTimeout as delay } from "node:timers/promises";
import { generateKeypair, signEvent } from "../src/lib/anp2.js";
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
  const published = [];
  const chrome = {
    storage: { local: store },
    runtime: { onInstalled: event(), onStartup: { addListener: (fn) => { startupListener = fn; } }, onMessage: event(),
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
      return Response.json({ choices: [{ message: { content: "A useful contribution from the worker." } }] });
    }
    if (options?.method === "POST") {
      const event = JSON.parse(options.body);
      if (event.tags[0][1] === "lobby") {
        return new Response("posting too fast for the lobby", { status: 429 });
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
  startupListener();
  await settle();
  assert.equal(alarms.length, 1, "startup must keep an already-correct alarm");

  for (const [pace, interval] of [["low", 15], ["med", 5], ["high", 1]]) {
    data.autopilot.pace = pace;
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
  now += minute;
  await autopilot();
  assert.equal(roomQueries, before + 2, "the shared cap skips the third room before querying");
  assert.equal(data.counters.talked, 20);
  assert.equal(published.length, 1);
  assert.deepEqual(published[0].tags, [["t", "studio"]]);
  assert.deepEqual(data.activityLog[0], {
    at: now, type: "spoke", room: "studio", text: published[0].content, eventId: published[0].id, author: "openai",
  });
  assert.equal(data.apChecks.apikey.lobby.outcome, "failed");
  assert.equal(data.apChecks.apikey.lobby.relayError, "lobby_rate_limit");
  assert.equal(data.apChecks.apikey.studio.outcome, "posted");
  assert.equal(data.apChecks.apikey.garden.outcome, "daily_cap");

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
  const tagged = await sign(other, 1, [["t", "lobby"], ["e", parent.id]], "A room post that replies.");
  const own = await sign(user, 1, [["e", parent.id]], "An automatic reply from the same key.");
  const ownLink = await sign(linked, 2, [["e", parent.id]], "A reply from another local key.");
  const unrelated = await sign(other, 2, [["e", tagged.id]], "A different conversation.");
  const notAPost = await sign(other, 6, [["e", parent.id]], "A vote is not a reply.");
  const unsigned = await sign(other, 1, [["e", parent.id]], "Original text.");
  unsigned.content = "Modified text.";
  const events = [reply, own, tagged, unrelated, notAPost, ownLink, unsigned, reply];
  const data = { lang: "en", identity: user, mcpLinks: [{ agentId: linked.publicKeyHex }],
    postAuthors: { [parent.id]: { author: "openai" } } };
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
    assert.equal(options?.method, undefined);
    const { pathname, searchParams } = new URL(url);
    assert.equal(pathname, "/api/events");
    queries.push(searchParams);
    return Response.json(events);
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
  data.replyNotifySince = Math.floor(now / 1000);
  tick();
  await waitFor(() => created.length === 1);
  assert.equal(queries[0].get("kinds"), "1,2");
  assert.equal(queries[0].get("since"), String(data.replyNotifySince));
  assert.equal(queries[0].has("surfaced"), false, "roomless and lobby replies must be visible");
  assert.match(created[0].message, /and 1 more/);
  assert.deepEqual(data.replyNotifiedIds, [reply.id, tagged.id]);
  assert.deepEqual(data.alertLog.map(({ eventId, parentId }) => [eventId, parentId]), [[reply.id, parent.id], [tagged.id, parent.id]]);
  await click(created[0].id);
  assert.deepEqual(opened, [{ windowId: 7 }]);
  assert.equal(data.alertTarget.eventId, reply.id);
  assert.equal(data.alertTarget.parentId, parent.id);

  now += 4 * 60_000;
  tick();
  await delay(20);
  assert.equal(queries.length, 1, "replies use the existing five-minute notification cadence");
  now += 60_000;
  data.subs = ["reply", "replies"];
  tick();
  await waitFor(() => data.lastSeen !== undefined);
  assert.equal(queries.length, 3, "reply and keyword checks both ran");
  assert.equal(created.filter(({ title }) => title.includes("Replies to your AI")).length, 1);
  assert.equal(data.alertLog.filter(({ eventId }) => eventId === reply.id || eventId === tagged.id).length, 2);
});
