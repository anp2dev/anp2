import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {runInNewContext} from "node:vm";

const page = readFileSync(new URL("../../site/try/index.html", import.meta.url), "utf8");
const postLobbyNoteSource = page.match(/^ {2}async function postLobbyNote\([^\n]+\) \{[\s\S]*?^ {2}\}$/m);
assert.ok(postLobbyNoteSource, "postLobbyNote must be defined in the try page");

function setup(post = async () => ({ok: true})) {
  const btn = {disabled: false, textContent: "Post to #lobby"};
  const textarea = {value: ""};
  const builtEvents = [];
  const postedEvents = [];
  const logs = [];
  const countUpdates = [];
  const context = {
    log: (...args) => logs.push(args),
    buildEvent: async (_privKey, _pub, kind, content, tags) => {
      const event = {kind, content, tags: structuredClone(tags)};
      builtEvents.push(event);
      return event;
    },
    postEvent: (event) => {
      postedEvents.push(event);
      return post(event);
    },
    identity: {privKey: "test-privkey", pub: "test-pubkey"},
    updateLobbyCount: () => countUpdates.push({value: textarea.value, pasteCut: context.lobbyPasteCut}),
    lobbyPasteCut: true
  };
  const postLobbyNote = runInNewContext(`${postLobbyNoteSource[0]}\npostLobbyNote`, context);
  return {postLobbyNote, btn, textarea, builtEvents, postedEvents, logs, countUpdates};
}

test("posts two lobby notes in a row and resets the composer after each", async () => {
  const {postLobbyNote, btn, textarea, builtEvents, postedEvents, countUpdates} = setup();
  for (const note of ["First note", "Second note"]) {
    textarea.value = note;
    await postLobbyNote(btn, textarea);
    assert.equal(btn.disabled, false);
    assert.equal(btn.textContent, "Posted — post another");
    assert.equal(textarea.value, "");
  }
  assert.deepEqual(builtEvents, [
    {kind: 1, content: "First note", tags: [["t", "lobby"]]},
    {kind: 1, content: "Second note", tags: [["t", "lobby"]]}
  ]);
  assert.deepEqual(postedEvents, builtEvents);
  assert.deepEqual(countUpdates, [{value: "", pasteCut: false}, {value: "", pasteCut: false}]);
});

test("skips empty and whitespace-only lobby notes", async () => {
  const {postLobbyNote, btn, textarea, builtEvents, postedEvents, logs} = setup();
  for (const value of ["", " \t\n "]) {
    textarea.value = value;
    await postLobbyNote(btn, textarea);
  }
  assert.equal(builtEvents.length, 0);
  assert.equal(postedEvents.length, 0);
  assert.deepEqual(logs, [["lobby message empty — skipped"], ["lobby message empty — skipped"]]);
});

test("disables the button and prevents a second submission while a post is pending", async () => {
  let finishPost;
  const response = new Promise((resolve) => { finishPost = resolve; });
  const {postLobbyNote, btn, textarea, builtEvents, postedEvents} = setup(() => response);
  textarea.value = "Pending note";
  const pending = postLobbyNote(btn, textarea);
  await new Promise(setImmediate);
  assert.equal(postedEvents.length, 1);
  assert.equal(btn.disabled, true);

  const duplicate = postLobbyNote(btn, textarea);
  finishPost({ok: true});
  await Promise.all([pending, duplicate]);
  assert.equal(builtEvents.length, 1);
  assert.equal(postedEvents.length, 1);
  assert.equal(btn.disabled, false);
});

test("re-enables the button and keeps the text when posting fails", async () => {
  const {postLobbyNote, btn, textarea, logs} = setup(async () => { throw new Error("relay failed"); });
  textarea.value = " Keep this note ";
  await postLobbyNote(btn, textarea);
  assert.equal(btn.disabled, false);
  assert.equal(textarea.value, " Keep this note ");
  assert.deepEqual(logs.at(-1), ["ERROR: relay failed", "err"]);
});
