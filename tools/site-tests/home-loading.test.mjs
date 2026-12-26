import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {runInNewContext} from "node:vm";

const page = readFileSync(new URL("../../site/index.html", import.meta.url), "utf8");

function source(name) {
  const match = page.match(new RegExp(`^ {2}(?:async )?function ${name}\\([^\\n]*\\) \\{[\\s\\S]*?^ {2}\\}`, "m"));
  assert.ok(match, name);
  return match[0];
}

test("network numbers keep their first-load placeholders until the stats request finishes", async () => {
  assert.doesNotMatch(page, /data-i18n="v2_not_fetched"/);
  const fields = new Map();
  const node = (busy = false, textContent = "") => {
    const attributes = new Map(busy ? [["aria-busy", "true"]] : []);
    return {
      textContent,
      hasAttribute: name => attributes.has(name),
      getAttribute: name => attributes.get(name),
      setAttribute: (name, value) => attributes.set(name, value),
      removeAttribute: name => attributes.delete(name),
      toggleAttribute() {}
    };
  };
  for (const name of ["events", "keys", "verdicts", "last", "tokens"]) {
    const html = page.match(new RegExp(`<dl[^>]*data-stat="${name}"[^>]*>.*?</dl>`))[0];
    fields.set(name, new Map([
      ["[data-value]", node(html.includes('data-value aria-busy="true"'), html.includes("Loading…") ? "Loading…" : "none")],
      ["[data-stamp]", node()],
      ["[data-qualified]", node(true, "Loading…")]
    ]));
  }
  let finish;
  const context = {
    stat: name => ({querySelector: selector => fields.get(name).get(selector)}),
    $: () => node(),
    T: key => key,
    fmt: String,
    count: value => Number.isSafeInteger(value) && value >= 0,
    stamp: (_at, ready) => ready ? "as of" : "unavailable as of",
    unavailable: () => "unavailable",
    opened: 1,
    read: () => new Promise(resolve => { finish = resolve; })
  };
  const {paintStats, refreshStats} = runInNewContext([
    "let stats, statsAt, ledger, creditsAt, latestPass, verificationsAt;",
    ...["paintStat", "paintStats", "refreshStats"].map(source),
    "({paintStats, refreshStats})"
  ].join("\n"), context);
  const pending = refreshStats();
  paintStats();
  for (const name of ["events", "keys", "verdicts", "last"]) {
    const field = fields.get(name).get("[data-value]");
    assert.equal(field.textContent, "Loading…");
    assert.equal(field.getAttribute("aria-busy"), "true");
  }

  finish(null);
  await pending;
  for (const name of ["events", "keys", "verdicts"]) {
    const field = fields.get(name).get("[data-value]");
    assert.equal(field.textContent, "v2_unavailable");
    assert.equal(field.getAttribute("aria-busy"), "false");
  }
  assert.equal(fields.get("last").get("[data-value]").getAttribute("aria-busy"), "true");
  assert.equal(fields.get("verdicts").get("[data-qualified]").getAttribute("aria-busy"), "true");
});
