import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {runInNewContext, runInThisContext} from "node:vm";

const page = readFileSync(new URL("../index.html", import.meta.url), "utf8");
const source = page.match(/^ {2}function oneEventNewAgents\([^\n]+\) \{[\s\S]*?^ {2}\}/m);
assert.ok(source, "oneEventNewAgents must be defined in the dashboard");
const oneEventNewAgents = runInThisContext("(" + source[0] + ")");

const until = 1_780_000_000;
const day = 86_400;

test("counts only agents that signed one event and first appeared in the last 24 hours", () => {
  assert.equal(oneEventNewAgents([
    {first_seen: until, event_count: 1},
    {first_seen: until - day + 1, event_count: 1},
    {first_seen: until - 1, event_count: 2},
    {first_seen: until - day, event_count: 1},
    {first_seen: until - day - 1, event_count: 1},
    {first_seen: until + 1, event_count: 1}
  ], until), 2);
});

test("ignores items whose first_seen is not a finite number", () => {
  const list = [String(until), NaN, Infinity, -Infinity, null].map(first_seen => ({first_seen, event_count: 1}));
  assert.equal(oneEventNewAgents(list, until), 0);
});

test("returns undefined for a non-array and zero for an empty array", () => {
  for (const list of [undefined, null, {}, ""]) assert.equal(oneEventNewAgents(list, until), undefined);
  assert.equal(oneEventNewAgents([], until), 0);
});

test("returns null for any non-integer event count in the window", () => {
  for (const event_count of ["1", null, NaN, Infinity, 1.5]) {
    assert.equal(oneEventNewAgents([
      {first_seen: until - 1, event_count: 1},
      {first_seen: until, event_count}
    ], until), null);
  }
  assert.equal(oneEventNewAgents([{first_seen: until}], until), null);
});

test("returns a number when all event counts in the window are integers", () => {
  const agent = {first_seen: until, event_count: 2};
  assert.equal(oneEventNewAgents([agent], until), 0);
  assert.equal(oneEventNewAgents([agent, {first_seen: until - day, event_count: "1"}], until), 0);
});

test("ignores missing and string event counts outside the window", () => {
  assert.equal(oneEventNewAgents([
    {first_seen: until - day},
    {first_seen: until - day - 1, event_count: "1"},
    {first_seen: until + 1},
    {first_seen: until, event_count: 1}
  ], until), 1);
});

test("includes the one-event count only with directory-derived totals", () => {
  const windowsSource = page.match(/^ {2}function newAgentWindows\([^\n]+\) \{[\s\S]*?^ {2}\}/m);
  assert.ok(windowsSource, "newAgentWindows must be defined in the dashboard");
  const state = {digest: {data: {generated_at: until, window_seconds: day, new_agents: {count_in_window: 9}}}};
  const newAgentWindows = runInNewContext("(" + windowsSource[0] + ")", {state, day, oneEventNewAgents});
  const data = [{agent_id: "a", first_seen: until, event_count: 1}];

  assert.deepEqual([...newAgentWindows(until)], [9]);
  state.agentList = {data, error: true};
  assert.deepEqual([...newAgentWindows(until)], [9]);
  state.agentList = {data: [...data, {agent_id: "b"}]};
  assert.deepEqual([...newAgentWindows(until)], [9]);
  state.agentList = {data, error: false};
  assert.deepEqual([...newAgentWindows(until)], [1, 0, 1]);
});

test("the one-event label has a placeholder in every dashboard language", () => {
  const newAgents = page.match(/^pulseNewAgents\|[^\n]+/m);
  const oneEvent = page.match(/^pulseNewAgentsOneEvent\|[^\n]+/m);
  assert.ok(newAgents, "pulseNewAgents row must exist");
  assert.ok(oneEvent, "pulseNewAgentsOneEvent row must exist");
  const [key, ...translations] = oneEvent[0].split("|");
  assert.equal(translations.length + 1, newAgents[0].split("|").length);
  for (const translation of translations) assert.match(translation, /\{n\}/, key);
});
