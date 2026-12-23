import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {runInNewContext} from "node:vm";

const page = readFileSync(new URL("../index.html", import.meta.url), "utf8");

function dashboardSource(name) {
  const source = page.match(new RegExp("^  (?:async )?function " + name + "\\([^\\n]+\\n[\\s\\S]*?^  }", "m"));
  assert.ok(source, name + " must be defined in the dashboard");
  return source[0];
}

test("retries the same topic after a failed request without putting its name in retry markup", async () => {
  const topic = `"Research" & <notes> d'été café 🧪`;
  const key = "topic:" + topic;
  const requests = [];
  let click;
  let markup;
  let retry;
  const container = {
    setAttribute() {},
    set innerHTML(value) {
      markup = value;
      retry = undefined;
    },
    contains: () => false,
    querySelectorAll: () => [],
    querySelector(selector) {
      assert.equal(selector, "[data-retry-notice]");
      return markup.includes("data-retry-notice") ? {append: button => { retry = button; }} : null;
    }
  };
  const context = {
    document: {
      createElement(tagName) {
        assert.equal(tagName, "button");
        return {dataset: {}, closest() { return this; }, getAttribute: () => null};
      },
      addEventListener(type, handler) { assert.equal(type, "click"); click = handler; }
    },
    AbortSignal, URLSearchParams, API: "https://relay.example/api", ttl: 30_000,
    async fetch(url) {
      requests.push(new URL(url).searchParams.get("t"));
      return {ok: requests.length > 1, json: async () => []};
    },
    state: {}, navState: {view: "rooms", detail: {type: "topic", id: topic}},
    $: () => container, rendered: new WeakMap(), limits: {rooms: 5},
    revealSelector: ".reveal", observeReveals() {}, blinkNewBadges() {}, mountThreads() {},
    pageHeader: () => "<header></header>", readableTopic: value => value,
    t: () => "Try again", tx: value => value,
    groupThreads: items => items, renderThreads: () => "posts loaded", moreButton: () => "",
    recentReplies: async () => [], uniqueEvents: lists => lists.flat(),
    getHome() {}, getRooms() {}, getDirectoryAgents() {}, getDailyTasks() {}, getActivity() {},
    getSuggestions() {}, getDashboardChanges() {}, getManagedFeed() {}, getAgentPosts() {}, paintView() {}
  };
  const functions = ["put", "notice", "resourceNotice", "get", "events", "getTopic",
    "paintRooms", "detailKey", "refresh"].map(dashboardSource);
  const stableMarkup = page.match(/^  const stableMarkup = .*;$/m)[0];
  const clickListener = page.match(/^  document\.addEventListener\("click", event => \{\n    const control[\s\S]*?^  \}\);/m)[0];
  const dashboard = runInNewContext(
    ["const requestCache = new Map();", stableMarkup, ...functions, clickListener,
      "({refresh, paintRooms})"].join("\n"), context
  );
  context.paintView = dashboard.paintRooms;

  await dashboard.refresh(key);
  assert.equal(context.state[key].error, true);
  assert.ok(retry);
  assert.equal(retry.type, "button");
  assert.equal(retry.dataset.retry, key);
  assert.equal(retry.textContent, "Try again");
  assert.doesNotMatch(markup, /data-retry=/);
  assert.ok(!markup.includes(topic));

  click({target: retry});
  await context.state[key].pending;
  assert.deepEqual(requests, [topic, topic]);
  assert.equal(context.state[key].error, false);
  assert.match(markup, /posts loaded/);
  assert.equal(retry, undefined);
});
