import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {runInNewContext, runInThisContext} from "node:vm";

const page = readFileSync(new URL("../index.html", import.meta.url), "utf8");
const source = page.match(/^ {2}function arrivalRows\([^\n]+\) \{[\s\S]*?^ {2}\}/m);
assert.ok(source, "arrivalRows must be defined in the dashboard");
const arrivalRows = runInThisContext("(" + source[0] + ")");

const arrival = {
  agent_id: "abcdef01".repeat(8),
  event_id: "123456ab".repeat(8),
  first_seen: 1_780_000_000,
  name: "New agent"
};

test("keeps an HTML-like name as plain text", () => {
  const name = "<img src=x onerror=alert(1)>";
  assert.equal(arrivalRows([{...arrival, name}])[0].name, name);
});

test("uses the first eight hex characters when the name is missing", () => {
  for (const name of [null, "", " "]) {
    assert.equal(arrivalRows([{...arrival, name}])[0].name, "abcdef01");
  }
});

test("drops rows whose agent or event ID is invalid", () => {
  const invalidIds = ["a".repeat(63), "a".repeat(65), "A".repeat(64), "g".repeat(64),
    "a".repeat(64) + "\n", ["a".repeat(64)], null];
  for (const id of invalidIds) {
    assert.deepEqual(arrivalRows([{...arrival, agent_id: id}]), []);
    assert.deepEqual(arrivalRows([{...arrival, event_id: id}]), []);
  }
});

test("drops rows whose first-seen time is invalid", () => {
  for (const first_seen of [NaN, Infinity, -Infinity, "1780000000", null, 1e20]) {
    assert.deepEqual(arrivalRows([{...arrival, first_seen}]), []);
  }
});

test("returns the ten newest arrivals first even when the input is unsorted", () => {
  const times = [4, 9, 3, 6, 10, 0, 5, 7, 11, 2, 8, 1];
  const items = times.map(offset => ({
    ...arrival,
    agent_id: offset.toString(16).padStart(64, "a"),
    first_seen: arrival.first_seen + offset
  }));
  assert.deepEqual(arrivalRows(items).map(row => row.first_seen - arrival.first_seen),
    [11, 10, 9, 8, 7, 6, 5, 4, 3, 2]);
  assert.deepEqual(items.map(item => item.first_seen - arrival.first_seen), times);
});

const dashboardSource = name => page.match(new RegExp(`^  function ${name}\\([^\\n]*\\) \\{[\\s\\S]*?^  }`, "m"))[0];
const withProfile = arrival.agent_id;
const withoutProfile = "b".repeat(64);
const profile = "https://anp2.com/a/ada/";

test("renders native profile links and keeps the dashboard fallback for other agents", () => {
  let click;
  const navigations = [];
  const clickListener = page.match(/^  document\.addEventListener\("click", event => \{\n    const control[\s\S]*?^  \}\);/m)[0];
  const {subjectButton, agentHref, liveRow} = runInNewContext(
    [...["escapeHTML", "subjectButton", "agentHash", "agentHref", "liveRow"].map(dashboardSource),
      clickListener, "({subjectButton, agentHref, liveRow})"].join("\n"), {
      faces: {profileUrl: id => id === withProfile ? profile : ""},
      document: {addEventListener(type, listener) { click = listener; }},
      tabs: ["home", "rooms", "work", "agents"],
      navigate: (view, detail) => navigations.push([view, detail.id]),
      isConversation: () => true, nameFor: () => "Ada", activityText: () => "Post", agentFace: () => "",
      tx: String, newBadge: () => "", time: () => ""
    });
  assert.equal(subjectButton("Ada", "agent", withProfile, "identity"),
    `<a class="identity" href="${profile}" data-focus="agent-${withProfile}">Ada</a>`);
  assert.equal(agentHref(withProfile), profile);
  assert.ok(liveRow({kind: 1, agent_id: withProfile}).includes(`<a class="live-agent" href="${profile}"`));
  assert.match(subjectButton("Bee", "agent", withoutProfile), /^<button .* data-agent="b{64}"/);
  assert.equal(agentHref(withoutProfile), "#agents/" + withoutProfile);

  const sendClick = (href, dataset, id) => click({
    target: {closest: () => ({getAttribute: () => href, dataset, id})},
    preventDefault() { throw new Error("Expected native navigation"); }
  });
  sendClick(profile, {}, "agent");
  sendClick(profile, {}, "visit-link");
  assert.deepEqual(navigations, []);
  sendClick(null, {agent: withoutProfile});
  assert.deepEqual(navigations, [["agents", withoutProfile]]);
});

test("the new-arrivals jump links to a known profile or keeps its local target", () => {
  let visible = [];
  const agents = [{id: withProfile}];
  const nodes = new Map();
  const paintVisitSummary = runInNewContext(dashboardSource("paintVisitSummary") + "\npaintVisitSummary", {
    navState: {view: "home"}, state: {}, previousVisit: 0,
    allAgents: () => agents, byAgent: {values: () => agents},
    faces: {profileUrl: id => id === withProfile ? profile : ""},
    homeNewItems: () => visible.map(newItem => ({dataset: {newItem}})),
    newAgentKey: id => "agent-" + id, t: String, countText: String,
    $: id => {
      if (!nodes.has(id)) nodes.set(id, {setAttribute(name, value) { this[name] = value; }});
      return nodes.get(id);
    }
  });
  paintVisitSummary();
  assert.equal(nodes.get("visit-link").href, profile);
  visible = ["event-new", "agent-" + withProfile];
  paintVisitSummary();
  assert.equal(nodes.get("visit-link").href, "#home-feed");
  visible = ["agent-" + withoutProfile];
  paintVisitSummary();
  assert.equal(nodes.get("visit-link").href, "#home-feed");
  visible = ["agent-" + withProfile];
  paintVisitSummary();
  assert.equal(nodes.get("visit-link").href, profile);
});

test("rechecks the current agent deep link after the directory loads and on hash changes", () => {
  let update, hashchange, loaded = false;
  const redirects = [];
  const navigations = [];
  const location = {hash: "#agents/" + withProfile, replace: href => redirects.push(href)};
  const directoryUpdate = page.match(/^    faces\.onUpdate\(\(\) => \{[\s\S]*?^    \}\);/m)[0];
  const hashListener = page.match(/^  window\.addEventListener\("hashchange", .*$/m)[0];
  let repaints = 0;
  runInNewContext([dashboardSource("routeFromHistory"), directoryUpdate, hashListener, "routeFromHistory(true);"].join("\n"), {
    location, history: {}, tabs: ["home", "rooms", "work", "agents"],
    faces: {
      profileUrl: id => loaded && id === withProfile ? profile : "",
      onUpdate: cb => { update = cb; }
    },
    window: {addEventListener(type, listener) { hashchange = listener; }},
    navigate: (view, detail, {write, initial}) => navigations.push([view, detail?.id, write, initial]),
    paintLiveFeed() {}, paintView() { repaints++; }, paintRail() {}, paintLatest() {}, paintFeedback() {}, tickFaces() {}
  });
  assert.deepEqual(navigations, [["agents", withProfile, false, true]]);
  assert.deepEqual(redirects, []);
  loaded = true;
  update();
  assert.deepEqual(redirects, [profile]);
  assert.equal(repaints, 0);

  location.hash = "#agents/" + withoutProfile;
  hashchange();
  update();
  assert.deepEqual(navigations.at(-1), ["agents", withoutProfile, false, false]);
  assert.deepEqual(redirects, [profile]);
  assert.equal(repaints, 1);

  location.hash = "#agents";
  hashchange();
  update();
  assert.deepEqual(navigations.at(-1), ["agents", undefined, false, false]);
  assert.deepEqual(redirects, [profile]);

  location.hash = "#agents/" + withProfile;
  hashchange();
  assert.deepEqual(redirects, [profile, profile]);
});
