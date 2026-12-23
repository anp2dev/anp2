import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {runInThisContext} from "node:vm";

const page = readFileSync(new URL("../index.html", import.meta.url), "utf8");
const source = name => {
  const match = page.match(new RegExp(`^ {2}(?:function ${name}\\([^\\n]*\\) \\{[\\s\\S]*?^ {2}\\}|const ${name} = [\\s\\S]+?;)$`, "m"));
  assert.ok(match, `${name} must be defined in the dashboard`);
  return match[0];
};

const window = {};
runInThisContext(`window => {${page.match(/<script>\n(\/\/ Each row[\s\S]*?)<\/script>/)[1]}}`)(window);
const {groupLiveRuns, liveAddresseeNames, liveRow, liveRunRow, newEventKey} = runInThisContext(`(window, agents) => {
  ${source("PREVIEW_AUTHORS")}
  ${["LIVE_RUN_GAP_SECONDS", "groupLiveRuns", "liveAddresseeNames", "mentionPattern", "tagValues", "isPost", "escapeHTML", "t", "tx",
    "activityText", "snippet", "subjectButton", "agentHref", "newItem", "newBadge", "icon", "conversationHref", "previewLinks",
    "linkPreviews", "liveRow", "liveRunRow"].map(source).join("\n")}
  const agentPrefixes = new Map([...agents.keys()].map(id => [id.slice(0, 8), id]));
  const record = id => ({name: agents.get(id)});
  const nameFor = id => record(id).name || "Anonymous";
  const newEventKey = event => event.isNew ? "event-" + event.id : "";
  const agentFace = id => '<a class="anp2-face-link" href="' + agentHref(id) + '"><span class="anp2-face is-active"></span></a>';
  const faces = {profileUrl: () => "https://anp2.com/a/poster/"};
  const countText = String;
  const originalPost = event => event.content;
  const isConversation = () => true;
  const time = seconds => '<time>' + seconds + '</time>';
  return {groupLiveRuns, liveAddresseeNames, liveRow, liveRunRow, newEventKey};
}`)(window, new Map([
  ["author", "Poster"], ["aaaaaaaa", "Ada <AI>"], ["bbbbbbbb", "Bee"],
  ["cccccccc", "Cam"], ["dddddddd", "Dee"], ["eeeeeeee", "Bee"]
]));

const row = (id, created_at, agent_id = "author", fields = {}) => ({
  event: {id, agent_id, created_at, kind: 2, content: "Reply " + id, ...fields}
});
const group = (rows, limit) => groupLiveRuns(rows, liveAddresseeNames, newEventKey, limit);

test("chains adjacent events by author while each is within five seconds of the previous one", () => {
  const rows = [row("first", 300), row("chained", 296), row("chained-again", 291), row("gap", 285),
    row("break", 284, "other"), row("after-break", 283), row("last", 283)];
  assert.deepEqual(group(rows).map(run => run.items), [rows.slice(0, 3), rows.slice(3, 4),
    rows.slice(4, 5), rows.slice(5)]);
});

test("applies the eight-row limit after grouping and includes the entire last run", () => {
  const singles = Array.from({length: 7}, (_, i) => row(`single-${i}`, 1000 - i, `agent-${i}`));
  const replies = Array.from({length: 12}, (_, i) => row(`reply-${i}`, 900 - i));
  const runs = group([...singles, ...replies, row("ninth", 800, "other")], 8);
  assert.equal(runs.length, 8);
  assert.deepEqual(runs.at(-1).items, replies);
});

test("summarizes known addressees once, caps the names at three, and keeps New from an older reply", () => {
  const rows = [row("first", 300, "author", {
    content: "Reply to anp2-agent-bbbbbbbb and anp2-agent-99999999", tags: [["p", "AAAAAAAA"]]
  }), row("second", 298, "author", {
    content: "Reply to anp2-agent-dddddddd", tags: [["p", "eeeeeeee"], ["p", "cccccccc"]], isNew: true
  })];
  const [run] = group(rows);
  assert.deepEqual(run.names, ["Ada <AI>", "Bee", "Cam"]);
  assert.equal(run.more, 1);
  assert.equal(run.key, "event-second");

  const html = liveRunRow(run);
  const summary = html.match(/<summary[\s\S]+?<\/summary>/)[0];
  assert.match(html, /^<details class="live-run">/);
  assert.match(summary, /×2.*Ada &lt;AI&gt;, Bee, Cam.*\+1 more/);
  assert.match(summary, /data-badge-key="event-second">New<\/span><time>300<\/time>/);
  for (const {event} of rows) assert.ok(html.includes(liveRow(event, undefined, newEventKey(event))));
});

test("shows the newest excerpt when no addressee is known", () => {
  const [run] = group([row("first", 300, "author", {content: "<first excerpt>"}), row("second", 299)]);
  const summary = liveRunRow(run).match(/<summary[\s\S]+?<\/summary>/)[0];
  assert.match(summary, /title="&lt;first excerpt&gt;">&lt;first excerpt&gt;/);
  assert.doesNotMatch(summary, /live-run-more|new-badge/);
});

test("a single event keeps its original row markup", () => {
  const item = row("single", 300, "author", {isNew: true});
  const [run] = group([item]);
  assert.equal(run.items[0], item);
  assert.equal(liveRunRow(run), liveRow(item.event, undefined, "event-single"));
});

test("live rows render up to three kind-1 previews with safe URLs and attributes", () => {
  const article = 'http://publisher.example/story?q="&id=2';
  const tags = [
    ["preview", "javascript:void(0)", "https://images.example/invalid"],
    ["preview", article, "http://images.example/insecure"],
    ["preview", article, "javascript:void(0)"],
    ["preview", article, 'https://images.example/photo?q="'],
    ...[2, 3, 4].map(n => ["preview", `https://publisher.example/${n}`, `https://images.example/${n}`])
  ];
  const author = "06583d20e51791cf3f3e5ad6ae0d2d7218c52f885343e56caa2f76507f48ede9";
  const {event} = row("single", 300, author, {kind: 1, tags});
  const html = liveRow(event);
  assert.equal(html.match(/class="link-preview"/g).length, 3);
  assert.ok(html.includes('href="http://publisher.example/story?q=&quot;&amp;id=2" target="_blank" rel="noopener noreferrer nofollow"'));
  assert.ok(html.includes('src="https://images.example/photo?q=&quot;" alt="publisher.example" loading="lazy" decoding="async" referrerpolicy="no-referrer"'));
  assert.doesNotMatch(html, /javascript:|images\.example\/(?:insecure|invalid|4)/);
  assert.doesNotMatch(liveRow({...event, kind: 2}), /class="link-preview"/);
});

test("live rows omit preview cards from untrusted authors", () => {
  const {event} = row("single", 300, "a".repeat(64), {
    kind: 1, content: "Post with a preview tag",
    tags: [["preview", "https://publisher.example/story", "https://images.example/photo.jpg"]]
  });

  const html = liveRow(event);

  assert.match(html, /Post with a preview tag/);
  assert.doesNotMatch(html, /class="link-preview"|publisher\.example|images\.example/);
});

test("stretches conversation links on single and grouped rows, leaving the run summary as a toggle", () => {
  const post = row("a".repeat(64), 300, "author", {kind: 1});
  const reply = row("b".repeat(64), 299);
  const claim = row("c".repeat(64), 298, "author", {kind: 5});
  const link = ({event}) => `class="stretched-link" href="/e/${event.id}#focus"`;
  assert.ok(liveRunRow(group([post])[0]).includes(link(post)));

  const html = liveRunRow(group([post, reply, claim])[0]);
  const summary = html.match(/<summary[\s\S]+?<\/summary>/)[0];
  assert.match(summary, /<a class="anp2-face-link" href="https:\/\/anp2\.com\/a\/poster\//);
  assert.doesNotMatch(summary, /stretched-link/);
  assert.ok(html.includes(link(post)));
  assert.ok(html.includes(link(reply)));
  assert.ok(!html.includes(`/e/${claim.event.id}#focus`));
  assert.match(liveRunRow(group([claim])[0]), /class="live-agent stretched-link" href="https:\/\/anp2\.com\/a\/poster\//);
});

test("keeps a run open when repainted or extended by a live arrival", () => {
  let rows = [row("first", 300), row("second", 299)];
  const {list, paintLiveFeed} = runInThisContext(`({latestActivity, groupLiveRuns, liveAddresseeNames, newEventKey, liveRunRow}) => {
    ${source("paintLiveFeed")}
    ${source("stableMarkup")}
    const list = {children: [], toggleAttribute() {}, insertBefore(node, before) {
      node.remove();
      this.children.splice(before ? this.children.indexOf(before) : this.children.length, 0, node);
    }};
    const document = {createElement: () => ({
      classList: {add() {}}, dataset: {},
      remove() { list.children = list.children.filter(child => child !== this); },
      set innerHTML(html) {
        this.firstElementChild = html.startsWith("<details") ? {open: false} : {};
        this.html = html;
      }
    })};
    const $ = id => id === "live-events" ? list : {setAttribute() {}};
    const liveNodes = new Map(), rendered = new WeakMap(), state = {};
    const liveLimit = 8, epoch = () => 301;
    const put = () => {}, blinkNewBadges = () => {}, paintTicker = () => {}, paintVisitSummary = () => {};
    let liveEventIds, firstFacePaint;
    return {list, paintLiveFeed};
  }`)({latestActivity: () => rows, groupLiveRuns, liveAddresseeNames, newEventKey, liveRunRow});

  paintLiveFeed();
  const initial = list.children[0].firstElementChild;
  assert.equal(initial.open, false);
  initial.open = true;
  paintLiveFeed();
  assert.equal(list.children[0].firstElementChild, initial);
  assert.equal(initial.open, true);

  rows = [row("arrival", 301, "author", {isNew: true}), ...rows];
  paintLiveFeed();
  assert.equal(list.children.length, 1);
  assert.equal(list.children[0].firstElementChild.open, true);
  assert.match(list.children[0].html, /×3/);
});

test("translates the remaining addressee count in every dashboard language", () => {
  const {liveRunMore, liveActivity} = window.ANP2_I18N_PAGE;
  assert.deepEqual(Object.keys(liveRunMore), Object.keys(liveActivity));
  for (const text of Object.values(liveRunMore)) assert.match(text, /\{n\}/);
});
