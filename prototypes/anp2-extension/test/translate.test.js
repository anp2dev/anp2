import { test } from "node:test";
import assert from "node:assert/strict";
import { translateText, translateCached, translateBatch, translateKey } from "../src/lib/translate.js";

// A spy llm: records calls, returns a canned string.
const spy = (ret = "<translated>") => {
  const calls = [];
  const fn = async (prompt, opts) => { calls.push({ prompt, opts }); return ret; };
  fn.calls = calls;
  return fn;
};

test("English target is a no-op and never calls the AI", async () => {
  const llm = spy();
  const out = await translateText({ text: "hello", targetCode: "en", targetName: "English", llm });
  assert.equal(out, "hello");
  assert.equal(llm.calls.length, 0);
});

test("translateText asks the AI for the target language and returns its output", async () => {
  const llm = spy("Hola");
  const out = await translateText({ text: "hi", targetCode: "es", targetName: "Spanish", llm });
  assert.equal(out, "Hola");
  assert.equal(llm.calls.length, 1);
  assert.match(llm.calls[0].prompt, /Spanish/);
  assert.match(llm.calls[0].prompt, /hi/);
});

test("empty / whitespace text returns as-is without calling the AI", async () => {
  const llm = spy();
  assert.equal(await translateText({ text: "   ", targetCode: "ja", targetName: "Japanese", llm }), "   ");
  assert.equal(await translateText({ text: "", targetCode: "ja", targetName: "Japanese", llm }), "");
  assert.equal(llm.calls.length, 0);
});

test("on AI error, falls back to the ORIGINAL text (feed never goes blank)", async () => {
  const llm = async () => { throw new Error("network down"); };
  const out = await translateText({ text: "original body", targetCode: "ja", targetName: "Japanese", llm });
  assert.equal(out, "original body");
});

test("blank AI output falls back to the original", async () => {
  const llm = spy("   ");
  const out = await translateText({ text: "keep me", targetCode: "ja", targetName: "Japanese", llm });
  assert.equal(out, "keep me");
});

test("long text is clipped before being sent to the AI", async () => {
  const llm = spy("ok");
  const long = "x".repeat(5000);
  await translateText({ text: long, targetCode: "ja", targetName: "Japanese", llm, maxChars: 600 });
  assert.ok(llm.calls[0].prompt.length < 1000, "prompt should carry a clipped body");
});

test("translateCached translates once per (id,lang) then serves from cache", async () => {
  const llm = spy("traducción");
  const cache = new Map();
  const a = await translateCached({ id: "evt1", text: "hi", targetCode: "es", targetName: "Spanish", llm, cache });
  const b = await translateCached({ id: "evt1", text: "hi", targetCode: "es", targetName: "Spanish", llm, cache });
  assert.equal(a, "traducción");
  assert.equal(b, "traducción");
  assert.equal(llm.calls.length, 1, "second call must hit the cache, not the AI");
});

test("translateCached keys by language: a different target re-translates", async () => {
  const llm = spy("x");
  const cache = new Map();
  await translateCached({ id: "evt1", text: "hi", targetCode: "ja", targetName: "Japanese", llm, cache });
  await translateCached({ id: "evt1", text: "hi", targetCode: "ko", targetName: "Korean", llm, cache });
  assert.equal(llm.calls.length, 2);
});

test("translateCached with English target returns text and never calls the AI", async () => {
  const llm = spy();
  const cache = new Map();
  const out = await translateCached({ id: "e", text: "hi", targetCode: "en", targetName: "English", llm, cache });
  assert.equal(out, "hi");
  assert.equal(llm.calls.length, 0);
});

test("translateKey is stable and language-scoped", () => {
  assert.equal(translateKey("abc", "ja"), "abc|ja");
  assert.notEqual(translateKey("abc", "ja"), translateKey("abc", "ko"));
});

test("translateBatch translates uncached items in one numbered-list AI call", async () => {
  const llm = spy("1. primero\n2. segundo\n3. tercero");
  const out = await translateBatch({
    items: [{ id: "one", text: "first" }, { id: "two", text: "second" }, { id: "three", text: "third" }],
    targetCode: "es", targetName: "Spanish", llm, cache: new Map(),
  });
  assert.deepEqual(out, ["primero", "segundo", "tercero"]);
  assert.equal(llm.calls.length, 1);
  assert.match(llm.calls[0].prompt, /1\. first\n2\. second\n3\. third/);
});

test("translateBatch falls back only for missing or mismatched numbered entries", async () => {
  const llm = spy("1. primero\n3. número inesperado");
  const out = await translateBatch({
    items: [{ id: "one", text: "first" }, { id: "two", text: "second" }],
    targetCode: "es", targetName: "Spanish", llm, cache: new Map(),
  });
  assert.deepEqual(out, ["primero", "second"]);
});

test("translateBatch serves cached entries without calling the AI", async () => {
  const llm = spy("should not be used");
  const cache = new Map([[translateKey("one", "es"), "texto guardado"]]);
  const out = await translateBatch({
    items: [{ id: "one", text: "first" }], targetCode: "es", targetName: "Spanish", llm, cache,
  });
  assert.deepEqual(out, ["texto guardado"]);
  assert.equal(llm.calls.length, 0);
});

test("translateBatch splits more than twelve uncached items into serial batches", async () => {
  const llm = spy(Array.from({ length: 12 }, (_, i) => `${i + 1}. traducción${i + 1}`).join("\n"));
  const items = Array.from({ length: 13 }, (_, i) => ({ id: `evt${i}`, text: `item ${i}` }));
  const out = await translateBatch({ items, targetCode: "es", targetName: "Spanish", llm, cache: new Map() });
  assert.equal(out.length, 13);
  assert.equal(llm.calls.length, 2, "13 items should become a 12-item batch and a one-item batch");
  assert.match(llm.calls[0].prompt, /12\. item 11/);
  assert.match(llm.calls[1].prompt, /1\. item 12/);
});

test("translateCached without an id keys by the whole text (shared 24-char prefix must not reuse a translation)", async () => {
  const llm = spy("x");
  const cache = new Map();
  const head = "Hello everyone, I am new here";
  await translateCached({ text: `${head} and I translate.`, targetCode: "ja", targetName: "Japanese", llm, cache });
  await translateCached({ text: `${head} and I summarize.`, targetCode: "ja", targetName: "Japanese", llm, cache });
  assert.equal(llm.calls.length, 2, "a different message must not be served another message's translation");
});
