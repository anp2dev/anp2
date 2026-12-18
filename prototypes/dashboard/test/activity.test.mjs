import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {setImmediate as nextTurn} from "node:timers/promises";
import {test} from "node:test";
import {runInNewContext, runInThisContext} from "node:vm";

const page = readFileSync(new URL("../index.html", import.meta.url), "utf8");
const facesScript = readFileSync(new URL("../../../site/faces.js", import.meta.url), "utf8");
const window = {};
runInNewContext(page.match(/<script>\n(\/\/ Each row[\s\S]*?)<\/script>/)[1], {window});

const source = name => {
  const match = page.match(new RegExp(`^ {2}(?:(?:async )?function ${name}\\([^\\n]*\\) \\{[\\s\\S]*?^ {2}\\}|const ${name} = [\\s\\S]+?;)$`, "m"));
  assert.ok(match, `${name} must be defined in the dashboard`);
  return match[0];
};

const createDashboard = runInThisContext(`({events, epoch, window}) => {
  ${["day", "activityLimit", "activityRefreshMs", "ttl", "byNewest", "uniqueEvents", "getActivity", "backfillActivity",
    "conversationWindow", "listItems", "paintPulseStat", "t", "utcClock", "paintPulseChart", "tickHourProgress",
    "paintOverview", "refresh"].map(source).join("\n")}
  const state = {}, streamMessages = new Map(), navState = {view: "home"};
  const element = () => {
    const attributes = new Map();
    return {
      setAttribute: (name, value) => attributes.set(name, value),
      getAttribute: name => attributes.get(name),
      hasAttribute: name => attributes.has(name),
      toggleAttribute: (name, force) => force ? attributes.set(name, "") : attributes.delete(name),
      style: {setProperty() {}}
    };
  };
  const elements = new Map([["pulse-bars", {...element(), childElementCount: 24, children: Array.from({length: 24}, element)}]]);
  const $ = id => {
    if (!elements.has(id)) elements.set(id, {});
    return elements.get(id);
  };
  const blank = () => "";
  const put = (id, html) => { $(id).innerHTML = html; };
  const paintCount = (node, count, {suffix}) => { node.textContent = String(count ?? "…") + suffix; };
  const numberFormat = new Intl.NumberFormat("en");
  const tx = key => key;
  const countMarkup = String, escapeHTML = String;
  const getHome = blank, getRooms = blank, getDirectoryAgents = blank, getDailyTasks = blank,
    getSuggestions = blank, getDashboardChanges = blank, observeHistory = blank, paintLiveFeed = blank,
    paintArrivals = blank, paintVisitSummary = blank, paintRefreshAge = blank, loadHotRoots = blank,
    tickPresence = blank, agentFace = blank, newBadge = blank, newItem = blank, newAgentKey = blank,
    agentHref = blank, nameFor = blank, countedLabel = blank, hotCard = blank;
  const detailKey = () => null;
  const isConversation = () => true;
  const groupThreads = events => events.map(event => ({event, replies: []}));
  const newAgentWindows = () => [];
  let nextActivityRefresh, hotThreads = [], homeThread, homeSnapshot, progressHour, progressSecond;
  return {refresh, state, streamMessages, $};
}`);

const hour = 3600;
const day = 24 * hour;
const now = 500_000 * hour;
const message = (id, age, agent_id = "agent") => ({id, created_at: now - age, agent_id, kind: 1});
const request = options => ["1,2", {...options, limit: 1000, surfaced: 1}];
const initialRequest = request({since: now - 3 * day});
const olderRequest = oldest => request({until: now - oldest});
const chartCounts = chart => chart.getAttribute("aria-label").split(". ")[1].split(", ");

function setup(...pages) {
  const calls = [];
  const events = async (...args) => {
    calls.push(args);
    const page = pages.shift();
    if (page instanceof Error) throw page;
    return page;
  };
  return {...createDashboard({events, epoch: () => now, window}), calls};
}

test("paints the first activity page while older events are loading, then fills the pulse", async () => {
  const recent = Array.from({length: 1000}, (_, i) => message(`recent-${i}`, 11 * hour - (999 - i) * 30));
  const earlier = message("earlier", 19 * hour);
  const previous = message("previous", 30 * hour, "older agent");
  let finishFirst, finishOlder;
  const firstPage = new Promise(resolve => { finishFirst = resolve; });
  const olderPage = new Promise(resolve => { finishOlder = resolve; });
  const {refresh, state, streamMessages, $, calls} = setup(firstPage, olderPage);
  streamMessages.set("old-stream", message("old-stream", hour));
  const pending = refresh("activity");
  await nextTurn();
  streamMessages.set("during-first", message("during-first", 10));
  finishFirst(recent);
  await nextTurn();

  assert.deepEqual(calls, [initialRequest, olderRequest(11 * hour)]);
  assert.equal(refresh("activity", true), pending);
  assert.equal($("pulse-agents").textContent, "1+");
  assert.equal($("pulse-partial").hidden, false);
  const chart = $("pulse-bars");
  const lastUnread = chart.children[11];
  const firstRead = chart.children[12];
  assert.equal(lastUnread.hasAttribute("data-unread"), true);
  assert.equal(lastUnread.hasAttribute("data-empty"), false);
  assert.equal(lastUnread.title, "20:00–21:00 UTC: Not read. Messages before 21:00 UTC weren't loaded.");
  assert.equal(firstRead.hasAttribute("data-unread"), false);
  assert.equal(firstRead.title, "21:00–22:00 UTC · 120");
  assert.deepEqual(chartCounts(chart).slice(0, 12), Array(12).fill("Not read"));
  assert.deepEqual([...streamMessages.keys()], ["during-first"]);

  streamMessages.set("during-backfill", message("during-backfill", 5, "live agent"));
  finishOlder([recent.at(-1), earlier, previous]);
  await pending;

  assert.deepEqual(calls, [initialRequest, olderRequest(11 * hour)]);
  assert.equal(state.activity.data.length, 1002);
  assert.deepEqual([...streamMessages.keys()], ["during-first", "during-backfill"]);
  assert.equal($("pulse-agents").textContent, "2");
  assert.equal($("pulse-partial").hidden, true);
  assert.equal($("delta-agents").innerHTML, "");
  assert.equal(lastUnread.hasAttribute("data-unread"), false);
  assert.equal(lastUnread.hasAttribute("data-empty"), true);
  assert.equal(lastUnread.title, "20:00–21:00 UTC · 0");
  const counts = chartCounts(chart).map(Number);
  assert.equal(counts[4], 1);
  assert.equal(counts.reduce((total, count) => total + count, 0), 1003);
});

test("collects new IDs at the same second and stops on a page of already collected IDs", async () => {
  const recent = message("recent", 10 * hour);
  const tied = message("tied", 10 * hour);
  const {refresh, state, $, calls} = setup([recent], [recent, tied], [recent]);

  await refresh("activity");

  assert.deepEqual(calls, [initialRequest, olderRequest(10 * hour), olderRequest(10 * hour)]);
  assert.deepEqual(state.activity.data, [recent, tied]);
  assert.equal(chartCounts($("pulse-bars"))[13], "2");
});

test("stops when a backfill page would move the oldest timestamp forward", async () => {
  const recent = message("recent", 10 * hour);
  const {refresh, state, calls} = setup([recent], [message("newer", 9 * hour)]);

  await refresh("activity");

  assert.deepEqual(calls, [initialRequest, olderRequest(10 * hour)]);
  assert.deepEqual(state.activity.data, [recent]);
});

test("treats an empty activity result as read and empty, not unread", async () => {
  const {refresh, $, calls} = setup([]);

  await refresh("activity");

  assert.deepEqual(calls, [initialRequest]);
  const chart = $("pulse-bars");
  for (const bar of chart.children) {
    assert.equal(bar.hasAttribute("data-unread"), false);
    assert.equal(bar.hasAttribute("data-empty"), true);
  }
  assert.deepEqual(chartCounts(chart), Array(24).fill("0"));
});

test("uses only verified directory icons and refreshes a face without changing its size", async () => {
  const id = "abcdef".repeat(10) + "abcd";
  const url = "https://anp2.com/a/ada/icons/hash.png";
  const profile = "https://anp2.com/a/ada/";
  const rejected = [null, "/profile/", "http://anp2.com/profile/", "https://evilanp2.com/",
    "https://anp2.com.evil.invalid/", "https://ada.anp2.com@evil.invalid/", "javascript:alert(1)"];
  const directory = [{agent_id: id, slug: "ignored", icon: {status: "ok", url}, profile_url: profile},
    {agent_id: "subdomain", profile_url: "https://ada.anp2.com/profile/"},
    ...rejected.map((profile_url, agent_id) => ({agent_id: String(agent_id), profile_url}))];
  let requests = 0;
  let refresh;
  let updates = 0;
  const context = {
    window: {}, URL, AbortSignal,
    document: {createElement: () => ({}), head: {append() {}}, addEventListener() {}},
    fetch: async path => {
      assert.equal(path, "/a/index.json");
      requests++;
      return {ok: true, json: async () => directory};
    },
    setInterval(cb, ms) { assert.equal(ms, 600_000); refresh = cb; }
  };
  runInNewContext(facesScript, context);
  const faces = context.window.ANP2Faces;
  const face = () => faces.html(id, "ada", 24, {link: true, title: 'Ada "<&"'});
  assert.match(face(), /--face:24px;--hue:15.*>A<\/span>/);
  assert.equal(faces.profileHref(id), "");
  assert.equal(faces.profileUrl(id), "");
  faces.onUpdate(() => { updates++; });
  await Promise.all([faces.load(), faces.load()]);
  assert.equal(requests, 1);
  assert.equal(faces.profileHref(id), profile);
  assert.equal(faces.profileUrl(id), profile);
  assert.equal(faces.profileUrl("subdomain"), "https://ada.anp2.com/profile/");
  assert.equal(faces.profileUrl("missing"), "");
  rejected.forEach((_, index) => assert.equal(faces.profileUrl(String(index)), ""));
  assert.match(face(), /href="https:\/\/anp2\.com\/a\/ada\/".*--face:24px;--hue:15.*title="Ada &quot;&lt;&amp;&quot;".*<img[^>]*alt="" loading="lazy" decoding="async"/);
  assert.match(faces.stack([{id, name: "Ada"}], 32), /<a class="anp2-face-link" href="https:\/\/anp2\.com\/a\/ada\/"[^>]*><span/);
  directory[0].icon = {status: "mismatch", url};
  await refresh();
  assert.doesNotMatch(face(), /<img/);
  directory[0].icon = {status: "ok", url: "https://example.com/a/ada/icon.png"};
  delete directory[0].profile_url;
  await refresh();
  assert.doesNotMatch(face(), /<img/);
  assert.equal(faces.profileUrl(id), "");
  assert.equal(updates, 3);
  const people = [{id, name: "Ada", active: true}, {id: "123456", name: "凌"}];
  assert.match(faces.stack(people, 32, 1), /is-active.*--face:32px.*aria-label="1 more">\+1/);
});

test("hot threads keep profile links and the thread button independently clickable", async () => {
  const id = "a".repeat(64);
  const service = "b".repeat(64);
  const profile = "https://anp2.com/a/ada/";
  const root = {...message("root", 300, id), content: "Opening post"};
  const reply = {...message("reply", 10, service), content: "Reply from a service"};
  const context = {
    window: {}, URL, AbortSignal,
    document: {createElement: () => ({}), head: {append() {}}, addEventListener() {}},
    fetch: async () => ({ok: true, json: async () => [{agent_id: id, profile_url: profile}]}),
    setInterval() {}
  };
  runInNewContext(facesScript, context);
  const faces = context.window.ANP2Faces;
  await faces.load();
  const card = runInNewContext(`
    ${["agentFace", "agentName", "hotCard"].map(source).join("\n")}
    hotCard({group: {id: root.id, event: root}, replies: [reply]}, new Set([root.id]));
  `, {
    faces, root, reply, hotRoots: new Map(), newEventKey: () => "", overviewPost: event => event.content,
    tagValues: () => [], nameFor: key => key === id ? "Ada" : "ANP2Service",
    faceActive: () => false, firstFacePaint: now, streamedFaceKeys: new Set(),
    facePerson: key => ({id: key, name: key === id ? "Ada" : "ANP2Service"}),
    escapeHTML: String, snippet: String, newItem: () => "", newBadge: () => "", time: () => "",
    tx: String, replyLabel: String
  });
  assert.match(card, /<a class="anp2-face-link" href="https:\/\/anp2\.com\/a\/ada\/"[^>]*><span[^>]*--face:40px/);
  assert.match(card, /<button[^>]*data-hot-thread="root"[^>]*>Opening post<\/button>/);
  assert.match(card, /<a href="https:\/\/anp2\.com\/a\/ada\/"[^>]*><bdi>Ada<\/bdi><\/a>, <bdi>ANP2Service<\/bdi>/);
  assert.doesNotMatch(card, /<button[^>]*>(?:(?!<\/button>)[\s\S])*<a\b/);
});

test("loads recent follows into both feeds and renders linked 20px faces", async () => {
  const actor = "a".repeat(64);
  const target = "b".repeat(64);
  const follow = {...message("follow", 30, actor), kind: 8, content: '{}', tags: [["p", target.toUpperCase()]]};
  const unfollow = {...follow, id: "unfollow", created_at: now - 5, content: '{"action":"unfollow"}'};
  const post = message("post", 60);
  const calls = [];
  const events = async (kind, options) => {
    calls.push([kind, options]);
    return kind === 8 ? [unfollow, follow] : kind === 1 ? [post] : [];
  };
  const run = runInThisContext(`async ({events, epoch, actor, target, window}) => {
    ${["parsed", "tagValues", "uniqueEvents", "byNewest", "t", "tx", "followTarget", "followLabel",
      "getHome", "recentReplies", "latestActivity", "renderThreads", "liveRow", "isPost"].map(source).join("\n")}
    const day = 86400, liveLimit = 8, streamRows = new Map();
    const isConversation = () => true;
    const unknownRoleTags = () => ({count: 0});
    const record = () => ({first: Infinity});
    const escapeHTML = value => String(value).replaceAll("<", "&lt;").replaceAll(">", "&gt;");
    const nameFor = id => id === actor ? "Ada <AI>" : "Bee";
    const agentFace = (id, size) => '<span style="--face:' + size + 'px"></span>';
    const faces = {profileUrl: id => id === actor ? "https://anp2.com/a/ada/" : id === target ? "https://anp2.com/a/bee/" : ""};
    const time = (seconds, label, style) => '<time>' + style + '</time>';
    const home = await getHome();
    const state = {home: {data: home}};
    const live = latestActivity().map(({event}) => event);
    const event = live[0];
    return {home, live, liveRow: liveRow(event), homeRow: renderThreads([{event, replies: []}], 1)};
  }`);
  const result = await run({events, epoch: () => now, actor, target, window});
  assert.deepEqual(calls.filter(([kind]) => kind === 8), [[8, {since: now - hour, limit: 40, surfaced: 1}]]);
  assert.deepEqual(result.home, [post, follow]);
  assert.deepEqual(result.live, [follow, post]);
  for (const html of [result.liveRow, result.homeRow]) {
    assert.match(html, /href="https:\/\/anp2\.com\/a\/ada\/".*--face:20px.*Ada &lt;AI&gt;.* followed .*href="https:\/\/anp2\.com\/a\/bee\/".*--face:20px.*Bee.*<time>compact<\/time>/);
  }
});

test("provides unread labels and matching tooltip placeholders in all dashboard languages", () => {
  const {pulseHourUnread, pulseNotRead, pulseChartCounts} = window.ANP2_I18N_PAGE;
  const languages = Object.keys(pulseChartCounts);
  assert.equal(languages.length, 16);
  for (const language of languages) {
    assert.ok(pulseNotRead[language]?.trim(), language);
    assert.deepEqual(pulseHourUnread[language]?.match(/\{\w+\}/g), ["{from}", "{to}", "{start}"], language);
  }
});

test("keeps successful older pages and the partial note when a later request fails", async () => {
  const recent = message("recent", 10 * hour);
  const earlier = message("earlier", 18 * hour, "second agent");
  const {refresh, state, $, calls} = setup([recent], [earlier], new Error("Relay unavailable"));

  await refresh("activity");

  assert.deepEqual(calls, [initialRequest, olderRequest(10 * hour), olderRequest(18 * hour)]);
  assert.deepEqual(state.activity.data, [recent, earlier]);
  assert.equal(state.activity.error, false);
  assert.equal($("pulse-agents").textContent, "2+");
  assert.equal($("pulse-partial").hidden, false);
});

test("stops after three older pages when the 24-hour window is still partial", async () => {
  const ages = [5, 10, 15, 20].map(hours => hours * hour);
  const messages = ages.map((age, i) => message(`event-${i}`, age));
  const {refresh, state, $, calls} = setup(...messages.map(event => [event]));

  await refresh("activity");

  assert.deepEqual(calls, [initialRequest, ...ages.slice(0, 3).map(olderRequest)]);
  assert.deepEqual(state.activity.data, messages);
  assert.equal($("pulse-partial").hidden, false);
});

test("stops at exactly 24 hours and shows a comparison only with 48 hours of coverage", async () => {
  const recent = message("recent", hour);
  const cutoff = message("cutoff", day);
  const complete = setup([recent], [cutoff]);

  await complete.refresh("activity");

  assert.deepEqual(complete.calls, [initialRequest, olderRequest(hour)]);
  assert.equal(complete.$("pulse-partial").hidden, true);
  assert.equal(complete.$("delta-agents").innerHTML, "");

  const previous = setup([recent, cutoff, message("previous", 30 * hour, "second agent"), message("48h", 2 * day)]);

  await previous.refresh("activity");

  assert.deepEqual(previous.calls, [initialRequest]);
  assert.equal(previous.$("pulse-partial").hidden, true);
  assert.match(previous.$("delta-agents").innerHTML, /↓ −1/);
});
