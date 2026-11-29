import { test } from "node:test";
import assert from "node:assert/strict";
import { linkifyRooms } from "../src/ui/room-linkify.js";

const button = (slug) => `<button class="roomlink" data-goroom="${slug}">#${slug}</button>`;

test("linkifyRooms links valid room slugs at the start, after whitespace, and after brackets", () => {
  assert.equal(
    linkifyRooms("#lobby visit #dev-room (#support) [#help]"),
    `${button("lobby")} visit ${button("dev-room")} (${button("support")}) [${button("help")}]`,
  );
});

test("linkifyRooms ignores invalid room tokens", () => {
  const tooLong = `#${"a".repeat(65)}`;
  const input = `word#lobby #${"a"} #Room #room.name ${tooLong}`;
  assert.equal(linkifyRooms(input), input);
});

test("linkifyRooms preserves already-escaped HTML", () => {
  const input = "&lt;script&gt;#not-a-link&lt;/script&gt; &amp; #safe-room";
  assert.equal(
    linkifyRooms(input),
    `&lt;script&gt;#not-a-link&lt;/script&gt; &amp; ${button("safe-room")}`,
  );
});
