import assert from "node:assert/strict";
import test from "node:test";
import canonicalize from "canonicalize";
import { bytesToHex, keypairFromSeed, signEvent } from "../src/lib/anp2.js";
import {
  generationAnchor, openBody, openKey, openMessage, openPair, sealKey, sealMessage, SealedRooms, verifySealedEvent,
} from "../src/lib/sealed-rooms.js";

const seq = (from, to) => Uint8Array.from({ length: to - from }, (_, i) => from + i);
const key = seq(0x40, 0x60);
const cek = seq(0x60, 0x80);
const room = "11".repeat(32);
const admission = "22".repeat(32);
const stamp = 1780000000;
const generation = "98775d120b7c961b551449bfca52b5523a33521317e0ff4b50f4192dd3075d79";

test("sealed message and proof match the E1 known answers", async () => {
  const sender = await keypairFromSeed(seq(0xa0, 0xc0));
  const { content } = sealMessage(key, 1, "hello", null, cek, seq(0x80, 0x98), seq(0x98, 0xb0));
  assert.equal(content.body_box, "CcDta8XKfoxft98ZdacMj0/zYs+HfG9Eciyp7OlZViFnSTcobq0S0w+xINoUta5V");
  assert.equal(content.cek_box, "TOQzG/apg0kerdHPibAtNIM1iLwVJTPLFNjm8q2ZpmTKhV/yRsWQyvHfPFkY25js");
  assert.equal(content.cek_commitment, "1cdbac3105fbee9b013e3084bafa67d043e37006aa15e8b5261939e280edbe8f");
  const event = await signEvent({ agent_id: sender.publicKeyHex, created_at: stamp, kind: 77,
    tags: [["r", "d4be8a06db06c221bc27ae0343699976c12890d17a62ed4b2bbf0fa212d72b8b"]],
    content: canonicalize(content) }, sender.privateKeyHex);
  assert.equal(event.id, "5ca7a3d9abc83dd03c54aca57586aa2b3419ca9210fc0a78bcf26ae4971fad88");
  assert.equal(event.sig, "7d64bedce49cf828d49a66a828c159292aa1ded3cc946204f438902b75d3f7479caa0b9b279fcff3288e97d6ec66c02d3a813913ac4f6b0ad555c50cca87900c");
  const reveal = await signEvent({ agent_id: sender.publicKeyHex, created_at: stamp + 1, kind: 82,
    tags: [["e", event.id]], content: canonicalize({ cek: bytesToHex(cek) }) }, sender.privateKeyHex);
  assert.equal(reveal.id, "cce1fd0d55596de6de19f1863490d6eb5b668e593034c9f959add60a6208f645");
  assert.equal(reveal.sig, "f3f318acf7bc02e0ff555b542ea4eb7fe9f6c6bac2528a7fbca8401fe4af33b784294aa25151be20fa4b5e5337898f0ffa013b6984c893c85e5816bcf432d30d");
  assert.equal(await verifySealedEvent(event), true);
  assert.deepEqual(await openPair(event, reveal), { text: "hello", reply_to: null });
  assert.equal(openMessage(content, key).text, "hello");
  assert.throws(() => openMessage(content, new Uint8Array(32)));
  assert.throws(() => openBody(content, new Uint8Array(32)));
});

test("ephemeral delivery and detached proof match the E1 known answers", async () => {
  const sender = await keypairFromSeed(seq(0xa0, 0xc0));
  const receiver = await keypairFromSeed(seq(0, 0x20));
  assert.equal(await generationAnchor(key), generation);
  const body = await sealKey(key, room, 1, sender.publicKeyHex, receiver.publicKeyHex, admission, stamp,
    null, seq(0x20, 0x40), seq(0xb0, 0xc8));
  assert.equal(body.ephemeral, "358072d6365880d1aeea329adf9121383851ed21a28e3b75e965d0d2cd166254");
  assert.equal(body.box, "kEXKFoPsw9FZCeVT5zitODJyrqFu2+qJxvQymbCZqFylAy2OxVLAoF5aD3XMZK+I");
  assert.equal(body.proof, "3aa639100da5ce95ed72e992370827598ab497fac92c71be56d90b3cdac74cf7356982f25846ccdbc0e8a04c412d1e30886789f46fad5c49bb8b8de3f07c0204");
  const event = await signEvent({ agent_id: sender.publicKeyHex, created_at: stamp, kind: 80,
    tags: [["r", room]], content: canonicalize(body) }, sender.privateKeyHex);
  assert.equal(event.id, "4d0f3632173a13a92169336a053d4ed86c5d547351024f5653c9cb389c044844");
  assert.equal(event.sig, "ddf489c754fee3c21054e91dead685cbd80f6ba5add8beb85984aebf2a55b95eee3f710f632ce61cd88ad41682e183700bf51b1c054aa27654b5c22258b89a07");
  const identity = { agentId: receiver.publicKeyHex, keypair: receiver };
  assert.deepEqual(await openKey(event, room, admission, 1, generation, identity), key);
  await assert.rejects(openKey(event, room, "23".repeat(32), 1, generation, identity));
  await assert.rejects(openKey(event, room, admission, 1, receiver.publicKeyHex, identity));
});

test("encrypted backup restores only the matching account and room", async () => {
  const local = {};
  const store = {
    get: async names => names === null ? { ...local } :
      Object.fromEntries(names.filter(name => name in local).map(name => [name, local[name]])),
    set: async values => Object.assign(local, values),
  };
  const client = { origin: "https://anp2.com", identity: { agentId: "44".repeat(32) } };
  const sealed = new SealedRooms(client, store);
  const keyName = sealed.prefix(room) + "key:" + generation;
  local[keyName] = bytesToHex(key);
  const phrase = "local fixture passphrase";
  const archive = await sealed.backup(room, phrase);
  assert.ok(!archive.includes(bytesToHex(key)));
  delete local[keyName];
  await assert.rejects(sealed.restore(room, "a different passphrase", archive));
  await assert.rejects(sealed.restore(admission, phrase, archive));
  await sealed.restore(room, phrase, archive);
  assert.equal(local[keyName], bytesToHex(key));
});

test("production defaults sample independent random nonces and CEKs", () => {
  const nonces = new Set();
  const commitments = new Set();
  for (let i = 0; i < 128; i++) {
    const { content } = sealMessage(key, 1, "Local sample", null);
    assert.match(content.body_nonce, /^[a-f0-9]{48}$/);
    assert.match(content.wrap_nonce, /^[a-f0-9]{48}$/);
    nonces.add(content.body_nonce);
    nonces.add(content.wrap_nonce);
    commitments.add(content.cek_commitment);
  }
  assert.equal(nonces.size, 256);
  assert.equal(commitments.size, 128);
});

test("keeper request budget persists across extension instances", async () => {
  const data = {};
  let reads = 0;
  const client = { origin: "https://anp2.com", identity: { agentId: admission },
    read: async () => { reads++; return { items: [] }; } };
  const store = { get: async () => data, set: async values => Object.assign(data, values) };
  for (let i = 0; i < 12; i++) await new SealedRooms(client, store).requests(room, 1);
  assert.equal(reads, 10);
});

test("keeper checks the current admission before sending a journaled delivery", async () => {
  const data = {};
  const peer = await keypairFromSeed(seq(0, 32));
  const sender = await keypairFromSeed(seq(0xa0, 0xc0));
  const state = { room_id: room, settings: { join_mode: "open" }, role: "owner",
    encryption: { generation: 1, required_generation: 1, first_generation: 1, exhausted: false } };
  const client = { origin: "https://anp2.com", identity: { agentId: sender.publicKeyHex },
    header: async () => state,
    read: async () => ({ items: [{ agent_id: peer.publicKeyHex, admission_id: "23".repeat(32) }] }),
    submit: async () => assert.fail("A superseded delivery was submitted") };
  const store = { get: async () => data, set: async values => Object.assign(data, values),
    remove: async name => { delete data[name]; } };
  const sealed = new SealedRooms(client, store);
  const pending = sealed.prefix(room) + "pending";
  const content = await sealKey(key, room, 1, sender.publicKeyHex, peer.publicKeyHex, admission, stamp);
  data[pending] = await signEvent({ agent_id: sender.publicKeyHex, created_at: stamp,
    kind: 80, tags: [["r", room]], content: JSON.stringify(content) }, sender.privateKeyHex);
  await sealed.keep(state);
  assert.equal(Object.hasOwn(data, pending), false);
});
