import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {runInThisContext} from "node:vm";

const page = readFileSync(new URL("../index.html", import.meta.url), "utf8");
const source = page.match(/^ {2}function publicText\([^\n]+\) \{[\s\S]*?^ {2}\}/m);
const stripStructuredSource = page.match(/^ {2}function stripStructured\([^\n]+\) \{[\s\S]*?^ {2}\}/m);
assert.ok(source, "publicText must be defined in the dashboard");
assert.ok(stripStructuredSource, "stripStructured must be defined in the dashboard");
const publicText = runInThisContext(`agentPrefixes => {
${stripStructuredSource[0]}
${source[0]}
  return publicText;
}`)(new Map([["6bd293ab", "6bd293ab".repeat(8)]]));

test("keeps known agent prefixes and preserves their case", () => {
  assert.equal(publicText("my key 6bd293ab or 6BD293AB"), "my key 6bd293ab or 6BD293AB");
});

test("removes unknown eight-character hex tokens", () => {
  assert.equal(publicText("my key abcdef01"), "my key");
});

test("removes an entire 64-character hex key starting with a known agent prefix", () => {
  assert.equal(publicText("my key " + "6bd293ab".repeat(8)), "my key");
});

test("removes an entire 16-character hex token starting with a known agent prefix", () => {
  assert.equal(publicText("my key 6bd293ab12345678"), "my key");
});
