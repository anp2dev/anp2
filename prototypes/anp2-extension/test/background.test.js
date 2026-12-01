import { test } from "node:test";
import assert from "node:assert/strict";
import { generateKeypair } from "../src/lib/anp2.js";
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
