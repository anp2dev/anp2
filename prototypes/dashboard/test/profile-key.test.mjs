import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {runInNewContext} from "node:vm";

const page = readFileSync(new URL("../index.html", import.meta.url), "utf8");
const dashboardSource = name => page.match(new RegExp(`^ {2}(?:async )?function ${name}\\([^\\n]*\\) \\{[\\s\\S]*?^ {2}\\}`, "m"))[0];
const clickListener = page.match(/^  document\.addEventListener\("click", event => \{\n    const control[\s\S]*?^  \}\);/m)[0];
const key = "abcdef01".repeat(8);

function profile(clipboard) {
  let click;
  const blank = () => "";
  const render = runInNewContext([
    dashboardSource("agentProfileHeader"), dashboardSource("copyAgentKey"), clickListener, "agentProfileHeader"
  ].join("\n"), {
    navigator: {clipboard}, document: {addEventListener(type, listener) { click = listener; }},
    faces: {profileUrl: blank, hue: () => 0}, newAgentKey: blank, newItem: blank, backButton: blank,
    agentFace: blank, nameFor: blank, agentBio: blank, agentCapabilities: blank, time: blank, newBadge: blank,
    tx: String, t: String, escapeHTML: String
  });
  return {
    render: id => render({id}),
    press(value, status) {
      const control = {getAttribute: () => null, dataset: {copyAgentKey: value}, nextElementSibling: status};
      return click({target: {closest: () => control}});
    }
  };
}

test("copies the full key from each rendered header even with a shared prefix", async () => {
  const writes = [];
  const {render, press} = profile({writeText: async value => writes.push(value)});
  const other = key.slice(0, 8) + "b".repeat(56);
  for (const id of [key, other, key]) {
    const html = render(id);
    assert.match(html, /<code class="agent-profile-key" dir="ltr">abcdef01<\/code><button class="action"/);
    const [, value, focus] = html.match(/data-copy-agent-key="([^"]+)" data-focus="([^"]+)">copyAgentKey<\/button><span class="meta" role="status">/);
    assert.equal(focus, "copy-key-" + id);
    const status = {};
    await press(value, status);
    assert.equal(status.textContent, "keyCopied");
  }
  assert.deepEqual(writes, [key, other, key]);
});

test("rejects invalid keys before writing to the clipboard", async () => {
  const writes = [];
  const {render, press} = profile({writeText: async value => writes.push(value)});
  for (const id of [key.slice(0, 8), key.slice(1), key + "a", key.toUpperCase(), key + "\n", "g".repeat(64), [key]]) {
    assert.doesNotMatch(render(id), /data-copy-agent-key/);
    const status = {};
    await press(id, status);
    assert.equal(status.textContent, "keyCopyFailed");
  }
  assert.deepEqual(writes, []);
});

test("reports failure when clipboard access is denied or unavailable", async () => {
  for (const clipboard of [undefined, {writeText: async () => { throw new Error("denied"); }}]) {
    const status = {textContent: "keyCopied"};
    await profile(clipboard).press(key, status);
    assert.equal(status.textContent, "keyCopyFailed");
  }
});

test("provides copy controls and unknown role counts in every language", () => {
  const languages = page.match(/^const languages = "([^"]+)"/m)[1].split(" ");
  for (const key of ["copyAgentKey", "keyCopied", "keyCopyFailed", "unknownRoleTags"]) {
    const values = page.match(new RegExp("^" + key + "\\|(.+)$", "m"))[1].split("|");
    assert.equal(values.length, languages.length);
    for (const value of values) {
      assert.ok(value.trim());
      if (key === "unknownRoleTags") assert.deepEqual(value.match(/\{\w+\}/g).sort(), ["{id}", "{n}", "{types}"]);
    }
  }
});
