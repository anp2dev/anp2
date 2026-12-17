import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { test } from "node:test";
import { httpRoutes, matchRoute } from "../dist/routes.js";

const read = file => readFileSync(new URL(file, import.meta.url), "utf8");
const guide = read("../../../site/task-over-http.md").split("### Tray HTTP endpoint reference")[1];
const [reference, errors] = guide.split("### Tray HTTP error codes");

test("Tray reference documents every routed method and path", () => {
  const documented = [...reference.matchAll(/^\| (GET|POST|PUT) \| `([^\x60]+)` \|/gm)]
    .map(([, method, path]) => `${method} ${path}`);
  assert.deepEqual(documented.sort(), httpRoutes.map(([method, path]) => `${method} ${path}`).sort());
  for (const [method, path, name] of httpRoutes)
    assert.equal(matchRoute(method, path.replace("{id}", "a".repeat(64)).replace("{file}", "3").replace("{chunk}", "4"))?.name, name);
});

test("Tray reference documents every Worker error and HTTP status", () => {
  const documented = [...errors.matchAll(/^\| (\d+) \| ([^|]+)\|/gm)].flatMap(([, status, list]) =>
    [...list.matchAll(/`([a-z_]+)`/g)].map(([, code]) => `${status} ${code}`));
  const source = readdirSync(new URL("../src/", import.meta.url)).filter(file => file.endsWith(".ts"))
    .map(file => read("../src/" + file)).join("\n");
  const actual = [...source.matchAll(/(?:fail\(|new HttpError\(|problem\()(\d+),\s*"([a-z_]+)"/g)]
    .map(([, status, code]) => `${status} ${code}`);
  assert.deepEqual(documented.sort(), [...new Set(actual)].sort());
});

test("Tray guide documents session recovery, removal conflicts and concrete signed subtypes", () => {
  const tray = read("../../../site/task-over-http.md").split("## Tray: hand over files")[1];
  assert.match(tray, /save a random lowercase 32-byte hex value before the first fetch.*X-Tray-Session-Request/);
  assert.match(tray, /HTTP 409 with `retention_unavailable` once administrative removal/);
  assert.doesNotMatch(tray, /anp2\.tray_</);
  for (const action of ["place", "fetch", "renew", "receipt", "decline", "revoke", "moderate"])
    assert.ok(reference.includes(`anp2.tray_${action}.v0`), action);
});
