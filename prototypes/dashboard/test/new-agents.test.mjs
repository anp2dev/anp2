import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {runInThisContext} from "node:vm";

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
