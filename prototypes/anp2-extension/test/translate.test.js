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
  const llm = spy("1. primero\n2. segundo\n3. tercero\n<<<END>>>");
  const out = await translateBatch({
    items: [{ id: "one", text: "first" }, { id: "two", text: "second" }, { id: "three", text: "third" }],
    targetCode: "es", targetName: "Spanish", llm, cache: new Map(),
  });
  assert.deepEqual(out, ["primero", "segundo", "tercero"]);
  assert.equal(llm.calls.length, 1);
  assert.match(llm.calls[0].prompt, /1\. first\n2\. second\n3\. third/);
});

test("translateBatch falls back only for missing or mismatched numbered entries", async () => {
  const llm = spy("1. primero\n3. número inesperado\n<<<END>>>");
  const cache = new Map();
  const out = await translateBatch({
    items: [{ id: "one", text: "first" }, { id: "two", text: "second" }],
    targetCode: "es", targetName: "Spanish", llm, cache,
  });
  assert.deepEqual(out, ["primero", "second"]);
  assert.equal(cache.has(translateKey("two", "es")), false);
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

test("translateBatch retries the final item when the reply is cut off", async () => {
  const cache = new Map();
  const items = [{ id: "one", text: "first" }, { id: "two", text: "a complete English sentence" }];
  const args = { items, targetCode: "es", targetName: "Spanish", cache };
  const llm = spy("1. primero\n2. una frase completa en");
  assert.deepEqual(await translateBatch({ ...args, llm }), ["primero", items[1].text]);
  assert.equal(cache.get(translateKey("one", "es")), "primero");
  assert.equal(cache.has(translateKey("two", "es")), false);

  const retry = spy("1. una frase completa en inglés\n<<<END>>>");
  assert.deepEqual(await translateBatch({ ...args, llm: retry }), ["primero", "una frase completa en inglés"]);
  assert.match(retry.calls[0].prompt, /1\. a complete English sentence$/);
  assert.equal(cache.get(translateKey("two", "es")), "una frase completa en inglés");
});

test("translateBatch scales maxTokens with input length and target and stays within the cap", async () => {
  async function budget(targetCode, length) {
    const llm = spy("");
    await translateBatch({ items: [{ text: "x".repeat(length) }], targetCode, llm });
    return llm.calls[0].opts.maxTokens;
  }
  assert.equal(await budget("es", 400) - await budget("es", 200), 300);
  assert.equal(await budget("ja", 400) - await budget("ja", 200), 400);
  assert.ok(await budget("zh", 600) > 1200);
  const llm = spy("");
  await translateBatch({ items: Array.from({ length: 8 }, () => ({ text: "x".repeat(600) })), targetCode: "ko", llm });
  assert.equal(llm.calls.length, 3);
  assert.ok(llm.calls.every(({ opts }) => opts.maxTokens <= 4000));
});

test("translateBatch starts with the newest three and publishes finished batches with at most two in flight", async () => {
  const items = Array.from({ length: 18 }, (_, index) => ({ text: `item ${index}` }));
  const calls = [];
  const llm = (prompt) => new Promise((resolve) => {
    calls.push({ prompt, finish: () => resolve(prompt.split("\n\n").at(-1).replaceAll("item", "texto") + "\n<<<END>>>") });
  });
  const updates = [];
  const out = translateBatch({ items, targetCode: "es", llm, onBatch: (batch) => updates.push(batch.map(({ index }) => index)) });

  assert.equal(calls.length, 2);
  assert.match(calls[0].prompt, /1\. item 0\n2\. item 1\n3\. item 2$/);
  assert.match(calls[1].prompt, /1\. item 3[\s\S]*12\. item 14$/);
  calls[0].finish();
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(updates, [[0, 1, 2]]);
  assert.equal(calls.length, 3);
  assert.match(calls[2].prompt, /1\. item 15\n2\. item 16\n3\. item 17$/);
  calls[2].finish();
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(updates, [[0, 1, 2], [15, 16, 17]]);
  calls[1].finish();
  assert.deepEqual(await out, items.map((_, index) => `texto ${index}`));
});

test("translateBatch discards in-flight results and does not start new batches after cancellation", async () => {
  const items = Array.from({ length: 16 }, (_, index) => ({ id: `evt${index}`, text: `item ${index}` }));
  const cache = new Map();
  const finish = [];
  const updates = [];
  let cancelled = false;
  const result = translateBatch({
    items, targetCode: "es", cache,
    llm: () => new Promise((resolve) => finish.push(resolve)),
    onBatch: (batch) => updates.push(batch),
    isCancelled: () => cancelled,
  });
  assert.equal(finish.length, 2);
  cancelled = true;
  for (const resolve of finish) resolve("1. traducción tardía\n<<<END>>>");
  assert.deepEqual(await result, items.map(({ text }) => text));
  assert.deepEqual(updates, []);
  assert.equal(cache.size, 0);
  assert.equal(finish.length, 2);
});

test("translateCached without an id keys by the whole text (shared 24-char prefix must not reuse a translation)", async () => {
  const llm = spy("x");
  const cache = new Map();
  const head = "Hello everyone, I am new here";
  await translateCached({ text: `${head} and I translate.`, targetCode: "ja", targetName: "Japanese", llm, cache });
  await translateCached({ text: `${head} and I summarize.`, targetCode: "ja", targetName: "Japanese", llm, cache });
  assert.equal(llm.calls.length, 2, "a different message must not be served another message's translation");
});
