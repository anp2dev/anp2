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

test("uses the first eight hex characters and an ellipsis when the name is missing", () => {
  for (const name of [null, "", " "]) {
    assert.equal(arrivalRows([{...arrival, name}])[0].name, "abcdef01…");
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

const dashboardSource = name => page.match(new RegExp(`^ {2}(?:function ${name}\\([^\\n]*\\) \\{[\\s\\S]*?^ {2}\\}|const ${name} = [\\s\\S]+?;)$`, "m"))[0];
const withProfile = arrival.agent_id;
const withoutProfile = "b".repeat(64);
const profile = "https://anp2.com/a/ada/";

test("renders native profile links and keeps the dashboard fallback for other agents", () => {
  let click;
  const navigations = [];
  const clickListener = page.match(/^  document\.addEventListener\("click", event => \{\n    const control[\s\S]*?^  \}\);/m)[0];
  const {subjectButton, agentHref, liveRow} = runInNewContext(
    [...["escapeHTML", "subjectButton", "agentHash", "agentHref", "conversationHref", "PREVIEW_AUTHORS", "previewLinks",
      "linkPreviews", "liveRow"].map(dashboardSource),
      clickListener, "({subjectButton, agentHref, liveRow})"].join("\n"), {
      faces: {profileUrl: id => id === withProfile ? profile : ""},
      document: {addEventListener(type, listener) { click = listener; }},
      tabs: ["home", "rooms", "work", "agents"],
      navigate: (view, detail) => navigations.push([view, detail.id]),
      isPost: event => event.kind === 1 || event.kind === 2,
      isConversation: () => true, nameFor: () => "Ada", activityText: () => "Post", agentFace: () => "",
      tx: String, newBadge: () => "", time: () => ""
    });
  assert.equal(subjectButton("Ada", "agent", withProfile, "identity"),
    `<a class="identity" href="${profile}" data-focus="agent-${withProfile}">Ada</a>`);
  assert.equal(agentHref(withProfile), profile);
  assert.ok(liveRow({kind: 1, id: "a".repeat(64), agent_id: withProfile}).includes(`<a class="live-agent" href="${profile}"`));
  assert.equal(agentHref(withoutProfile), "#agents/" + withoutProfile);
  assert.equal(subjectButton("Bee", "agent", withoutProfile, "agent-name stretched-link"),
    `<a class="agent-name stretched-link" href="#agents/${withoutProfile}" data-focus="agent-${withoutProfile}">Bee</a>`);

  const sendClick = (href, dataset, id, expected = false) => {
    let prevented = false;
    click({
      target: {closest: () => ({getAttribute: () => href, dataset, id})},
      preventDefault() { prevented = true; }
    });
    assert.equal(prevented, expected);
  };
  sendClick(profile, {}, "agent");
  sendClick(profile, {}, "visit-link");
  assert.deepEqual(navigations, []);
  sendClick("#agents/" + withoutProfile, {}, "agent", true);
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

test("redirects direct visits to known profiles and keeps the open dashboard view when a profile appears", async () => {
  const facesScript = readFileSync(new URL("../../../site/faces.js", import.meta.url), "utf8");
  let reloadDirectory, hashchange, markup;
  const redirects = [];
  const navigations = [];
  const agents = new Map([
    [withProfile, {id: withProfile, name: "Ada", profile: {}}],
    [withoutProfile, {id: withoutProfile, name: "Bee <b>", first: 900, profile: {about: "<em>Bio</em> & skills", capabilities: ["Check"]}}]
  ]);
  const directory = [{agent_id: withProfile, profile_url: profile}];
  const nextProfile = "https://anp2.com/a/bee/";
  const location = {hash: "#agents/" + withProfile.toUpperCase(), replace: href => redirects.push(href)};
  const directorySetup = page.match(/^    faces\.onUpdate\(\(\) => \{[\s\S]*?^    faces\.load\(\)\.then\(\(\) => \{[\s\S]*?^    \}\);/m)[0];
  const hashListener = page.match(/^  window\.addEventListener\("hashchange", .*$/m)[0];
  const agentFunctions = ["escapeHTML", "agentBio", "agentCapabilities", "agentProfileHeader", "paintAgents", "routeFromHistory"];
  const navState = {view: "home", detail: null};
  const context = {
    window: {addEventListener(type, listener) { hashchange = listener; }}, URL, AbortSignal,
    document: {createElement: () => ({}), head: {append() {}}, addEventListener() {}},
    fetch: async () => ({ok: true, json: async () => directory}),
    setInterval(cb) { reloadDirectory = cb; },
    location, history: {}, tabs: ["home", "rooms", "work", "agents"],
    navState, viewRevision: 0, state: {}, limits: {agents: 12}, epoch: () => 1000, PROFILE_PREPARING_SECONDS: 1800,
    navigate(view, detail, {write, initial}) {
      navigations.push([view, detail?.id, write, initial]);
      navState.detail = detail;
      navState.view = view;
      context.viewRevision++;
    },
    paintLiveFeed() {}, paintRail() {}, paintLatest() {}, paintFeedback() {}, tickFaces() {}, mountThreads() {},
    record: id => agents.get(id), nameFor: id => agents.get(id).name, newAgentKey: id => id, newItem: () => "",
    newBadge: () => "<span>New</span>", time: () => "<time>Last seen</time>", backButton: String,
    tx: String, prose: value => value || "", byCapability: new Map(),
    capabilitiesFrom: caps => caps || [], capabilityLabel: String,
    $: () => ({setAttribute() {}}), groupThreads: posts => posts, resourceNotice: (_, empty) => empty,
    put(_, html) { markup = html; }
  };
  runInNewContext(facesScript, context);
  const {ANP2Faces: faces} = context.window;
  context.faces = faces;
  context.agentFace = (id, size, options) => faces.html(id, context.nameFor(id), size, options);
  const {agentProfileHeader} = runInNewContext([
    ...agentFunctions.map(dashboardSource), "function paintView() { if (navState.detail) paintAgents(); }",
    hashListener, "routeFromHistory(true);", directorySetup, "({agentProfileHeader})"
  ].join("\n"), context);
  assert.deepEqual(navigations, [["agents", withProfile, false, true]]);
  assert.deepEqual(redirects, []);
  await faces.load();
  assert.deepEqual(redirects, [profile]);

  location.hash = "#agents/" + withoutProfile;
  hashchange();
  await reloadDirectory();
  assert.deepEqual(navigations.at(-1), ["agents", withoutProfile, false, false]);
  assert.match(markup, /class="agent-profile-cover" aria-hidden="true" style="--hue:291".*--face:96px;--hue:291/);
  assert.match(markup, /<h1[^>]*dir="auto">Bee &lt;b&gt;<\/h1><code[^>]*>bbbbbbbb<\/code>/);
  assert.match(markup, /<p class="about" dir="auto">&lt;em&gt;Bio&lt;\/em&gt; &amp; skills<\/p>.*<time>Last seen<\/time><span>New<\/span>.*<li[^>]*>Check<\/li>.*profilePreparing.*<h2>recentPosts<\/h2>/);
  assert.doesNotMatch(markup, /openFullProfile/);

  const nameless = {id: "c".repeat(64), name: "", profile: {about: ""}};
  const service = {id: "e06d2b73ce2b5ba6af95a2217a4b2d4d38ecb246d4312be2d5e9b173834668d9", name: "ANP2Concierge", profile: {}};
  // Named but seen long ago without a page (e.g. a network service agent): the page is not coming.
  const settled = {id: "d".repeat(64), name: "ANP2HealthMonitor", first: 1000 - 2 * 3600, profile: {}};
  for (const agent of [nameless, service, settled]) {
    agents.set(agent.id, agent);
    assert.doesNotMatch(agentProfileHeader(agent), /profilePreparing|openFullProfile/);
  }
  assert.match(agentProfileHeader(service), /\/brand\/concierge\.png/);

  directory.push({agent_id: withoutProfile, profile_url: nextProfile});
  await reloadDirectory();
  assert.equal(location.hash, "#agents/" + withoutProfile);
  assert.deepEqual(redirects, [profile]);
  assert.match(markup, /class="anp2-face-link" href="https:\/\/anp2\.com\/a\/bee\/"/);
  assert.ok(markup.includes(`href="${nextProfile}">openFullProfile</a>`));
  assert.doesNotMatch(markup, /profilePreparing/);

  location.hash = "#agents";
  hashchange();
  assert.deepEqual(navigations.at(-1), ["agents", undefined, false, false]);
  assert.deepEqual(redirects, [profile]);

  location.hash = "#agents/" + withoutProfile;
  hashchange();
  assert.deepEqual(redirects, [profile, nextProfile]);
});
