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

const checkPulse = runInThisContext(`(state, until) => {
  ${source("day")}
  ${source("freshPulse")}
  return freshPulse(until);
}`);

const now = 500_000 * 3600;
const snapshot = {
  generated_at: now,
  window_seconds: 86_400,
  current: {conversations: 2, agents: 3, replies: 4, hours: Array(24).fill(0), hour_start: now - 23 * 3600},
  previous: {conversations: 1, agents: 2, replies: 3}
};

for (const [endpoint, stateFor] of [
  ["/api/pulse", pulse => ({pulse: {data: pulse}})],
  ["/api/pulse/dashboard", pulse => ({dashboard: {data: {pulse}}})]
]) {
  test(`${endpoint} accepts a pulse with truncated: false`, () => {
    const pulse = {...snapshot, truncated: false};
    assert.equal(checkPulse(stateFor(pulse), now), pulse);
  });

  test(`${endpoint} rejects a pulse with truncated: true`, () => {
    const pulse = {...snapshot, truncated: true};
    assert.equal(checkPulse(stateFor(pulse), now), null);
  });

  test(`${endpoint} rejects a pulse without truncated`, () => {
    assert.equal(checkPulse(stateFor(snapshot), now), null);
  });
}
