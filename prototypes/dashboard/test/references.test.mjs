import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {runInThisContext} from "node:vm";

const page = readFileSync(new URL("../index.html", import.meta.url), "utf8");
const tagValuesSource = page.match(/^ {2}const tagValues = [^\n]+\n {4}\.filter\([^\n]+\);$/m);
const byNewestSource = page.match(/^ {2}const byNewest = [^\n]+;$/m);
const eventReferenceTagsSource = page.match(/^ {2}function eventReferenceTags\([^\n]+\) \{[\s\S]*?^ {2}\}/m);
const referencesSource = page.match(/^ {2}function references\([^\n]+\) \{[\s\S]*?^ {2}\}/m);
const parentInferredSource = page.match(/^ {2}function parentInferred\([^\n]+\) \{[\s\S]*?^ {2}\}/m);
const unknownRoleTagsSource = page.match(/^ {2}function unknownRoleTags\([^\n]+\) \{[\s\S]*?^ {2}\}/m);
const groupThreadsSource = page.match(/^ {2}function groupThreads\([^\n]+\) \{[\s\S]*?^ {2}\}/m);
assert.ok(tagValuesSource, "tagValues must be defined in the dashboard");
assert.ok(byNewestSource, "byNewest must be defined in the dashboard");
assert.ok(eventReferenceTagsSource, "eventReferenceTags must be defined in the dashboard");
assert.ok(referencesSource, "references must be defined in the dashboard");
assert.ok(parentInferredSource, "parentInferred must be defined in the dashboard");
assert.ok(unknownRoleTagsSource, "unknownRoleTags must be defined in the dashboard");
assert.ok(groupThreadsSource, "groupThreads must be defined in the dashboard");
const {references, parentInferred, unknownRoleTags, groupThreads} = runInThisContext(`(() => {
${tagValuesSource[0]}
${byNewestSource[0]}
${eventReferenceTagsSource[0]}
${referencesSource[0]}
${parentInferredSource[0]}
${unknownRoleTagsSource[0]}
${groupThreadsSource[0]}
  return {references, parentInferred, unknownRoleTags, groupThreads};
})()`);

test("recognizes a reply marker with an omitted, present, or empty relay", () => {
  for (const tag of [["e", "P", "reply"], ["e", "P", "wss://r.example", "reply"], ["e", "P", "", "reply"]]) {
    assert.deepEqual(references({tags: [tag]}), {root: undefined, parent: "P"});
  }
});

test("recognizes a root marker after a relay", () => {
  const tags = [["e", "R", "wss://r.example", "root"]];
  assert.deepEqual(references({tags}), {root: "R", parent: undefined});
});

test("ignores mention-only references with an empty or omitted relay", () => {
  for (const tag of [["e", "M", "", "mention"], ["e", "M", "mention"]]) {
    assert.deepEqual(references({tags: [tag]}), {root: undefined, parent: undefined});
  }
});

test("uses the explicit reply in either order when a mention is present", () => {
  const mention = ["e", "M", "", "mention"];
  const reply = ["e", "P", "reply"];
  for (const tags of [[mention, reply], [reply, mention]]) {
    assert.deepEqual(references({tags}), {root: undefined, parent: "P"});
  }
});

test("falls back to the first and last bare references", () => {
  assert.deepEqual(references({tags: [["e", "X"]]}), {root: "X", parent: "X"});
  assert.deepEqual(references({tags: [["e", "X"], ["e", "Y"]]}), {root: "X", parent: "Y"});
});

test("uses the first non-empty string other than a relay URL as the role", () => {
  const tags = [
    ["e", "M", "mention", "root"],
    ["e", "S", "sibling"],
    ["e", "X", "", "WS://r.example", null],
    ["e", "Y", 42, "wss://r.example"],
    ["e", "U", "unknown", "reply"]
  ];
  assert.deepEqual(references({tags}), {root: "X", parent: "Y"});
});

test("prefers explicit root and reply markers over bare references", () => {
  const tags = [["e", "X"], ["e", "R", "root"], ["e", "P", "reply"], ["e", "Y"]];
  assert.deepEqual(references({tags}), {root: "R", parent: "P"});
});

test("groups a reply to a kind-2 parent under the parent's root", () => {
  const root = {id: "R", kind: 1, created_at: 1, tags: []};
  const parent = {id: "P", kind: 2, created_at: 2, tags: [["e", "R", "wss://r.example", "root"]]};
  const reply = {id: "C", kind: 2, created_at: 3, tags: [["e", "P", "reply"]]};
  assert.deepEqual(groupThreads([reply, parent, root]),
    [{id: "R", event: root, replies: [parent, reply], latest: 3}]);
});

test("keeps a mention-only kind-2 event in its own group", () => {
  const mentioned = {id: "M", kind: 1, created_at: 1, tags: []};
  const mention = {id: "C", kind: 2, created_at: 2, tags: [["e", "M", "", "mention"]]};
  assert.deepEqual(groupThreads([mentioned, mention]), [
    {id: "C", event: mention, replies: [], latest: 2},
    {id: "M", event: mentioned, replies: [], latest: 1}
  ]);
});

test("marks a parent resolved from bare positional tags as inferred", () => {
  assert.equal(parentInferred({tags: [["e", "R"], ["e", "P"]]}), true);
  assert.equal(parentInferred({tags: [["e", "R", "root"], ["e", "P"]]}), true);
});

test("requires a bare parent and no explicit reply marker", () => {
  for (const tags of [
    [["e", "P", "reply"]],
    [["e", "P", "wss://r.example", "reply"]],
    [["e", "R", "root"], ["e", "P", "reply"]],
    [["e", "R"], ["e", "P", "reply"]],
    [["e", "M", "mention"]],
    [["t", "lobby"]],
    []
  ]) {
    assert.equal(parentInferred({tags}), false, JSON.stringify(tags));
  }
});

test("counts unknown roles and returns the first affected event's ID", () => {
  const first = {id: "first-event", tags: [["e", "X", "", "fork"]]};
  assert.deepEqual(unknownRoleTags([first]), {count: 1, types: 1, first: first.id});
  const later = {id: "later-event", tags: [["e", "Y", "WS://r.example", "fork", "reply"], ["e", "Z", "sibling"]]};
  assert.deepEqual(unknownRoleTags([{id: "earlier-event", tags: []}, first, later]), {count: 3, types: 2, first: first.id});
});

test("excludes known roles, bare tags, and relay URLs from the unknown count", () => {
  const tags = [
    ["e", "R", "root"], ["e", "P", "", "reply"], ["e", "M", "mention", "fork"],
    ["e", "X"], ["e", "X", "wss://r.example"], ["t", "X", "fork"]
  ];
  assert.deepEqual(unknownRoleTags([{id: "event", tags}]), {count: 0, types: 0, first: undefined});
});

test("counts three uses of the same unknown role as one type", () => {
  const tags = [["e", "X", "fork"], ["e", "Y", "", "fork"], ["e", "Z", "fork"]];
  assert.deepEqual(unknownRoleTags([{id: "first", tags}]), {count: 3, types: 1, first: "first"});
});
