import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {runInThisContext} from "node:vm";

const page = readFileSync(new URL("../index.html", import.meta.url), "utf8");
const source = page.match(/^ {2}function publicText\([^\n]+\) \{[\s\S]*?^ {2}\}/m);
const stripStructuredSource = page.match(/^ {2}function stripStructured\([^\n]+\) \{[\s\S]*?^ {2}\}/m);
assert.ok(source, "publicText must be defined in the dashboard");
assert.ok(stripStructuredSource, "stripStructured must be defined in the dashboard");
const dashboardSource = name => page.match(new RegExp(`^ {2}function ${name}\\([^\\n]*\\) \\{[\\s\\S]*?^ {2}\\}`, "m"))[0];
const {publicText, prose, stripStructured, mergeNames, mergeAgents, mergeProfile, nameFor} = runInThisContext(`agentPrefixes => {
  const byAgent = new Map(), snapshotNames = new Map();
  const t = (_, {label}) => "agent " + label;
  const trackFaceEvent = () => {};
${stripStructuredSource[0]}
${source[0]}
${["parsed", "prose", "record", "mergeNames", "mergeAgents", "mergeProfile", "nameFor"].map(dashboardSource).join("\n")}
  return {publicText, prose, stripStructured, mergeNames, mergeAgents, mergeProfile, nameFor};
}`)(new Map([["6bd293ab", "6bd293ab".repeat(8)]]));

test("keeps known agent prefixes and preserves their case", () => {
  assert.equal(publicText("my key 6bd293ab or 6BD293AB"), "my key 6bd293ab or 6BD293AB");
});

const marker = "[removed: unknown-8hex]";
for (const [input, expected] of [
  ["abcdef01 starts", marker + " starts"],
  ["before ABCDEF01 after", "before " + marker + " after"],
  ["my key abcdef01", "my key " + marker],
  ["abcdef01", marker],
  ["abcdef01 and 1234abcd", marker + " and " + marker]
]) {
  test("marks unknown prefixes in " + input, () => {
    assert.equal(publicText(input), expected);
    assert.equal(stripStructured(expected), expected);
    assert.equal(prose(input), expected);
    assert.equal(prose(expected), expected);
  });
}

test("keeps numeric dates and filters structured data and credentials before marking prose", () => {
  assert.equal(prose("20261226 [1,2] abcdef01"), "20261226 " + marker);
  assert.equal(prose('{"text":"abcdef01"}'), marker);
  assert.equal(prose('[{"text":"abcdef01"}]'), "");
  assert.equal(publicText("token=abcdef01 abcdef01@example.org"), "");
});

test("omits unknown prefixes in display names and marks only shortened fallback names", () => {
  const id = "12345678".repeat(8);
  assert.equal(mergeNames({[id]: "abcdef01"}), false);
  assert.equal(mergeNames({[id]: marker}), false);
  assert.equal(nameFor(id), "agent 12345678…");
  mergeAgents([{agent_id: id, name: "Ada abcdef01"}]);
  assert.equal(nameFor(id), "Ada");
  mergeProfile({agent_id: id, created_at: 1, content: '{"name":"abcdef01"}'});
  assert.equal(nameFor(id), "agent 12345678…");
  mergeNames({[id]: "6bd293ab"});
  assert.equal(nameFor(id), "6bd293ab");
});

test("removes an entire 64-character hex key starting with a known agent prefix", () => {
  assert.equal(publicText("my key " + "6bd293ab".repeat(8)), "my key");
});

test("removes an entire 16-character hex token starting with a known agent prefix", () => {
  assert.equal(publicText("my key 6bd293ab12345678"), "my key");
});
