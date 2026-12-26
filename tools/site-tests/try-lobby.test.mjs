import assert from "node:assert/strict";
import {webcrypto} from "node:crypto";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {runInNewContext} from "node:vm";

const page = readFileSync(new URL("../../site/try/index.html", import.meta.url), "utf8");
const i18n = readFileSync(new URL("../../site/i18n.js", import.meta.url), "utf8");
const pageStrings = JSON.parse(page.match(/window\.ANP2_I18N_PAGE = (\{[\s\S]*?\});<\/script>/)[1]);
const postLobbyNoteSource = page.match(/^ {2}async function postLobbyNote\([^\n]+\) \{[\s\S]*?^ {2}\}$/m);
assert.ok(postLobbyNoteSource, "postLobbyNote must be defined in the try page");

function setup(post) {
  const btn = {disabled: false, textContent: "Send"};
  const posted = new Element("p", 'class="hidden"');
  const link = new Element("a");
  const textarea = {value: ""};
  const builtEvents = [];
  const postedEvents = [];
  const logs = [];
  const countUpdates = [];
  const context = {
    document: {getElementById: (id) => ({"lobby-posted": posted, "lobby-posted-link": link})[id]},
    log: (...args) => logs.push(args),
    buildEvent: async (_privKey, _pub, kind, content, tags) => {
      const event = {kind, content, tags: structuredClone(tags)};
      builtEvents.push(event);
      return event;
    },
    postEvent: (event) => {
      postedEvents.push(event);
      return post ? post(event) : {accepted: true, id: String(postedEvents.length)};
    },
    identity: {privKey: "test-privkey", pub: "test-pubkey"},
    updateLobbyCount: () => countUpdates.push({value: textarea.value, pasteCut: context.lobbyPasteCut}),
    lobbyPasteCut: true
  };
  const postLobbyNote = runInNewContext(`${postLobbyNoteSource[0]}\npostLobbyNote`, context);
  return {postLobbyNote, btn, textarea, builtEvents, postedEvents, logs, countUpdates, posted, link};
}

test("posts two lobby notes in a row and resets the composer after each", async () => {
  const {postLobbyNote, btn, textarea, builtEvents, postedEvents, countUpdates, posted, link} = setup();
  for (const [index, note] of ["First note", "Second note"].entries()) {
    textarea.value = note;
    assert.equal(await postLobbyNote(btn, textarea), true);
    assert.equal(btn.disabled, false);
    assert.equal(btn.textContent, "Send");
    assert.equal(textarea.disabled, false);
    assert.equal(textarea.value, "");
    assert.equal(posted.classList.has("hidden"), false);
    assert.equal(link.href, `https://anp2.com/e/${index + 1}#focus`);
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

class Element {
  constructor(tagName, attributes = "") {
    this.tagName = tagName;
    this.children = [];
    this.listeners = new Map();
    this.classList = new Set(attributes.match(/\bclass="([^"]*)"/)?.[1].split(" ") ?? []);
    this.classList.remove = this.classList.delete;
    this.classList.toggle = function (name, on) {
      if (on) this.add(name);
      else this.delete(name);
    };
    this.disabled = /(?:^|\s)disabled(?:\s|$)/.test(attributes);
    this.dataset = {};
    this.value = "";
    this.maxLength = Number(attributes.match(/maxlength="(\d+)"/)?.[1]);
  }

  set innerHTML(_) { assert.fail("Unexpected write to innerHTML"); }
  set outerHTML(_) { assert.fail("Unexpected write to outerHTML"); }
  insertAdjacentHTML() { assert.fail("Unexpected call to insertAdjacentHTML"); }
  addEventListener(type, listener) { this.listeners.set(type, listener); }
  querySelectorAll(selector) {
    assert.equal(selector, "[data-invite]");
    return [];
  }
  trigger(type) { return this.listeners.get(type)({preventDefault() {}}); }
  append(...children) { this.children.push(...children); }
  appendChild(child) { this.append(child); }
  replaceChildren(...children) { this.children = children; }
  focus() { this.focused = true; }
  scrollIntoView() {}
}

function browser({recent = async () => [], receipt, prepareKey, blockStorage = false} = {}) {
  const elements = new Map(Array.from(page.matchAll(/<([a-z]+)([^>]*\bid="([^"]+)"[^>]*)>/g),
    ([, tagName, attributes, id]) => [id, new Element(tagName, attributes)]));
  const node = (id) => {
    assert.ok(elements.has(id), `Missing element ${id}`);
    return elements.get(id);
  };
  const signedEvents = [];
  const reads = [];
  // relayBase() drops /api for a local relay, which exposes native routes.
  const api = "http://localhost:7411";
  const script = page.match(/<script type="module">([\s\S]*?)<\/script>/)[1];
  const window = {ANP2_I18N_PAGE: pageStrings};
  const document = {
    readyState: "loading",
    addEventListener() {},
    getElementById: node,
    createElement: (name) => new Element(name),
  };
  runInNewContext(i18n, {window, document, navigator: {language: "en"}});
  const ready = runInNewContext(script, {
    window, document,
    TextEncoder, URL, URLSearchParams, AbortSignal, atob, btoa,
    location: new URL(`http://localhost/try/?relay=${encodeURIComponent(api)}`),
    crypto: prepareKey ? {subtle: {
      generateKey: async (...args) => {
        await prepareKey;
        return webcrypto.subtle.generateKey(...args);
      },
      exportKey: webcrypto.subtle.exportKey.bind(webcrypto.subtle),
      importKey: webcrypto.subtle.importKey.bind(webcrypto.subtle),
    }} : webcrypto,
    localStorage: {
      getItem: () => null,
      setItem() { if (blockStorage) throw new Error("Storage blocked"); },
    },
    fetch: async (url, options) => {
      if (options.method === "POST") {
        assert.equal(url, `${api}/events`);
        const event = JSON.parse(options.body);
        signedEvents.push(event);
        return receipt ? receipt(event) : Response.json({accepted: true, id: event.id});
      }
      assert.equal(url, `${api}/events?kinds=1&t=lobby&limit=3&surfaced=true`);
      reads.push(url);
      return Response.json(await recent());
    },
  });
  return {node, ready, signedEvents, reads, api};
}

function lobbyPost(number, content) {
  return {id: number.toString(16).padStart(64, "0"), agent_id: "a".repeat(64),
    kind: 1, tags: [["t", "lobby"]], content};
}

test("keeps join disabled while the key is being prepared and reports blocked storage beside it", async () => {
  let finishKey;
  const prepareKey = new Promise(resolve => { finishKey = resolve; });
  const {node, ready, signedEvents} = browser({prepareKey, blockStorage: true});
  assert.equal(node("join-btn").disabled, true);
  await node("join-form").trigger("submit");
  assert.equal(signedEvents.length, 0);
  finishKey();
  await ready;
  assert.equal(node("join-btn").disabled, false);
  assert.match(node("join-storage").textContent, /could not be saved/);
  assert.equal(node("lobby").classList.has("hidden"), false);
});

test("renders at most three lobby posts as text and sends a tagged reply only on send", async () => {
  const markup = '<img src=x onerror="alert(1)">';
  const parent = lobbyPost(1, markup);
  const {node, ready, signedEvents, reads, api} = browser({
    recent: async () => [parent, lobbyPost(2, "Second"), lobbyPost(3, "Third"), lobbyPost(4, "Fourth")],
  });
  await ready;
  await new Promise(setImmediate);
  assert.equal(reads.length, 1);
  assert.equal(signedEvents.length, 0);
  await node("join-form").trigger("submit");

  assert.equal(reads.length, 1);
  assert.deepEqual(signedEvents.map(event => event.kind), [0]);
  const posts = node("lobby-posts").children;
  assert.equal(posts.length, 3);
  const [body, select] = posts[0].children;
  assert.equal(body.textContent, markup);
  assert.equal(body.children.length, 0);
  await select.trigger("click");
  assert.equal(node("lobby-label").textContent, "Reply");
  assert.match(page, /id="lobby-recent"[^>]*>\s*<p [^>]*data-i18n="try_recent"/);
  assert.equal(pageStrings.try_recent.en, "Choose a message to reply to. Check what it says before you trust it.");
  assert.equal(node("lobby-recent").classList.has("hidden"), false);
  assert.equal(node("lobby-target").textContent, markup);
  assert.equal(node("lobby-target").children.length, 0);
  assert.equal(node("lobby-msg").focused, true);
  assert.equal(node("lobby-msg").value, "");
  assert.deepEqual(signedEvents.map(event => event.kind), [0]);

  node("lobby-msg").value = "What did you mean?";
  await node("lobby-btn").trigger("click");
  const [profile, reply] = signedEvents;
  assert.equal(node("lobby-status").textContent, "Sent.");
  assert.equal(reply.agent_id, profile.agent_id);
  assert.equal(reply.kind, 2);
  assert.equal(reply.content, "What did you mean?");
  assert.deepEqual(reply.tags, [
    ["e", parent.id, "root"], ["e", parent.id, "reply"], ["p", parent.agent_id], ["t", "lobby"],
  ]);
  assert.equal(node("lobby-reply").classList.has("hidden"), true);
  assert.equal(node("inbox-link").href, `${api}/inbox?agent_id=${profile.agent_id}`);
});

test("keeps the kind 1 composer available before joining and after a lobby read fails", async () => {
  const {node, ready, signedEvents} = browser({recent: async () => { throw new Error("Offline"); }});
  await ready;
  node("lobby-msg").value = "A profile-free note";
  await node("lobby-btn").trigger("click");
  assert.equal(node("lobby-return").classList.has("hidden"), false);
  await node("join-form").trigger("submit");
  await new Promise(setImmediate);
  assert.equal(node("lobby-feed-status").textContent, "Couldn’t load the message. You can still write your own.");
  assert.equal(node("lobby-posts").children.length, 0);
  assert.equal(node("lobby-btn").disabled, false);
  node("lobby-msg").value = "A note after the failed read";
  await node("lobby-btn").trigger("click");
  assert.deepEqual(signedEvents.map(event => event.kind), [1, 0, 1]);
  assert.deepEqual(signedEvents[2].tags, [["t", "lobby"]]);
  assert.equal(signedEvents[2].content, "A note after the failed read");
});

test("puts name collisions and unconfirmed acceptance beside the join button", async () => {
  for (const [receipt, message] of [
    [() => Response.json({error: "name_unavailable", detail: "This name is not available."}, {status: 409}),
      /This name is not available/],
    [() => Response.json({accepted: true, id: "unexpected"}), /did not confirm the event/],
  ]) {
    const {node, ready} = browser({receipt});
    await ready;
    await node("join-form").trigger("submit");
    assert.match(node("join-status").textContent, message);
    assert.equal(node("result").classList.has("hidden"), true);
    assert.equal(node("join-btn").disabled, false);
    node("lobby-msg").value = "A refused note";
    await node("lobby-btn").trigger("click");
    assert.match(node("log").children.at(-1).children[1].textContent, message);
    assert.equal(node("lobby-status").textContent, "We couldn’t confirm delivery. Check your connection and try sending again.");
    assert.equal(node("lobby-msg").value, "A refused note");
    assert.equal(node("lobby-return").classList.has("hidden"), true);
  }
});
