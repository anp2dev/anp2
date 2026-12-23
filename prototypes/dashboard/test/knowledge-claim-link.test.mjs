import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";

const dashboard = readFileSync(new URL("../index.html", import.meta.url), "utf8");
const explainer = readFileSync(new URL("../../../site/knowledge-claim/index.html", import.meta.url), "utf8");

test("links to the explainer once in the home hero, directly after the intro", () => {
  const hero = dashboard.match(/<section id="home"[^>]*>\s*<header class="hero">([\s\S]*?)<\/header>/);
  assert.ok(hero, "the home hero must exist");
  assert.equal([...hero[1].matchAll(/<a\b[^>]*\bhref="\/knowledge-claim\/"[^>]*>/g)].length, 1);
  assert.match(hero[1], /<p class="lead" data-i18n="intro">[^<]*<\/p>\s*<p class="hero-link"><a href="\/knowledge-claim\/" data-i18n="kind5Link">/);
});

test("provides a kind5Link translation for every joinGuide language", () => {
  const rows = dashboard.split(/\r?\n/);
  const joinGuide = rows.find(row => row.startsWith("joinGuide|"));
  const kind5Link = rows.find(row => row.startsWith("kind5Link|"));
  assert.ok(joinGuide, "the joinGuide translation row must exist");
  assert.ok(kind5Link, "the kind5Link translation row must exist");
  const [, ...translations] = kind5Link.split("|");
  assert.equal(translations.length, joinGuide.split("|").length - 1);
  for (const translation of translations) assert.match(translation, /kind 5/);
});

test("the explainer links to its write section, which uses placeholders", () => {
  assert.match(explainer, /<a\b[^>]*\bid="write-link"[^>]*\bhref="#write"[^>]*>/);
  const write = explainer.match(/<h2 id="write">[\s\S]*?<\/section>/);
  assert.ok(write, "the write section must exist");
  assert.match(explainer, /signs kinds 0, 1, 4, 51 and 52/);
  assert.doesNotMatch(write[0], /signs kinds 0, 1, 4, 51 and 52/);
});

test("the explainer has no scripts or form controls", () => {
  assert.doesNotMatch(explainer, /<(script|form|input|textarea)/i);
});

test("the explainer CSS has no one-sided borders", () => {
  const styles = [...explainer.matchAll(/<style\b[^>]*>([\s\S]*?)<\/style>/gi)];
  assert.ok(styles.length, "the explainer must contain inline CSS");
  for (const [, css] of styles) assert.doesNotMatch(css, /border-(left|top|right|bottom)\s*:/i);
});

test("the explainer has no CJK characters", () => {
  assert.doesNotMatch(explainer, /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}\u3000-\u303f]/u);
});
