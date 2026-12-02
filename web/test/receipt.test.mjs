import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";

import { PREFIX, checkReceipt, sha256Hex, txReader } from "../src/receipt.js";

const SUB = "0xABCDEF0000000000000000000000000000000000000000000000000000000001";
const sha = (text) => createHash("sha256").update(text, "ascii").digest("hex");

// A wallet's chain as the server writes it: each body names the hash before it.
function chainOf(count) {
  const rows = [];
  let prev = "0".repeat(64);
  for (let seq = 1; seq <= count; seq += 1) {
    const body = JSON.stringify({ decision: { outcome: "hold" }, kind: "halotrade.decision", prev, seq, subaccount: SUB, v: 1 });
    const hash = sha(body);
    rows.push({ seq, prev, hash, body });
    prev = hash;
  }
  return rows;
}

const reader = (rows) => async (from, to) => rows.filter((row) => row.seq >= from && row.seq <= to);
const txFor = (hash, extra = {}) => ({
  memo: PREFIX + hash,
  code: 0,
  height: 123,
  timestamp: "2026-11-17T01:00:00Z",
  messages: JSON.stringify([{ sender: "inj1x", orders: [{ subaccount_id: SUB.toLowerCase() }] }]),
  ...extra,
});

test("sha256Hex matches Node's own SHA-256", async () => {
  assert.equal(await sha256Hex('{"a":1}'), sha('{"a":1}'));
});

test("a receipt sealed by a later transaction checks out through the whole chain", async () => {
  const rows = chainOf(3);
  const receipt = { seq: 1, hash: rows[0].hash, sealed: { tx_hash: "A".repeat(64), seq: 3 } };
  const asked = [];
  const answer = await checkReceipt(receipt, {
    readChain: reader(rows),
    readTx: async (hash) => (asked.push(hash), txFor(rows[2].hash)),
  });
  assert.equal(answer.state, "sealed");
  assert.equal(answer.record.seq, 1);
  assert.equal(answer.tx.height, 123);
  assert.deepEqual(asked, ["A".repeat(64)]);
});

test("a receipt not yet on chain is checked against its fingerprint only", async () => {
  const rows = chainOf(1);
  const answer = await checkReceipt({ seq: 1, hash: rows[0].hash, sealed: null }, {
    readChain: reader(rows),
    readTx: () => assert.fail("no transaction to read"),
  });
  assert.equal(answer.state, "fixed");
});

test("any changed record, gap or foreign memo is caught", async () => {
  const sealed = (rows) => ({ seq: 1, hash: rows[0].hash, sealed: { tx_hash: "B".repeat(64), seq: rows.length } });

  // A record edited after the fact no longer matches its fingerprint.
  let rows = chainOf(2);
  rows[0] = { ...rows[0], body: rows[0].body.replace("hold", "enter") };
  let answer = await checkReceipt(sealed(chainOf(2)), { readChain: reader(rows), readTx: async () => txFor(rows[1].hash) });
  assert.equal(answer.state, "broken");
  assert.equal(answer.headline, "This record was changed after it was saved.");
  assert.match(answer.detail, /has been edited/);

  // A record rewritten with a fresh hash breaks the link to the one after it.
  rows = chainOf(2);
  const body = rows[0].body.replace("hold", "enter");
  const forged = [{ ...rows[0], body, hash: sha(body) }, rows[1]];
  answer = await checkReceipt({ ...sealed(rows), hash: forged[0].hash }, { readChain: reader(forged), readTx: async () => txFor(rows[1].hash) });
  assert.equal(answer.state, "broken");
  assert.match(answer.detail, /follow/);

  // A receipt missing from the middle.
  rows = chainOf(3);
  answer = await checkReceipt(sealed(rows), { readChain: reader([rows[0], rows[2]]), readTx: async () => txFor(rows[2].hash) });
  assert.equal(answer.state, "broken");

  // The record differs from the one the page showed.
  rows = chainOf(1);
  answer = await checkReceipt({ seq: 1, hash: "f".repeat(64), sealed: null }, { readChain: reader(rows) });
  assert.equal(answer.state, "broken");

  // The chain's memo names another fingerprint, the tx failed, or is for another account.
  rows = chainOf(2);
  for (const [tx, detail] of [
    [txFor("c".repeat(64)), /different version locked/],
    [txFor(rows[1].hash, { code: 5 }), /failed/],
    [txFor(rows[1].hash, { messages: "[]" }), /another account/],
    [null, /not on Injective/],
  ]) {
    answer = await checkReceipt(sealed(rows), { readChain: reader(rows), readTx: async () => tx });
    assert.equal(answer.state, "broken");
    assert.equal(answer.headline, "Injective does not match this record.");
    assert.match(answer.detail, detail);
  }
});

test("an unreachable server or node says to try again, not that the record is wrong", async () => {
  const rows = chainOf(1);
  const receipt = { seq: 1, hash: rows[0].hash, sealed: { tx_hash: "C".repeat(64), seq: 1 } };
  let answer = await checkReceipt(receipt, { readChain: async () => Promise.reject(new Error("down")) });
  assert.equal(answer.state, "unread");
  answer = await checkReceipt(receipt, { readChain: reader(rows), readTx: async () => Promise.reject(new Error("down")) });
  assert.equal(answer.state, "unread");
  assert.match(answer.headline, /Try again/);
});

// A fake network: each URL answers with a status and a body, or throws when it is "down".
function network(routes) {
  const asked = [];
  const fetch = async (url) => {
    asked.push(url);
    const answer = routes[url];
    if (answer === undefined || answer === "down") throw new Error("unreachable");
    return { ok: answer.status === 200, status: answer.status, json: async () => answer.body };
  };
  return { fetch, asked };
}

const EXPLORER = "https://explorer.example/api/explorer/v1";
const REST = "https://lcd.example";
const TX = "A1".repeat(32);
const explorerTx = { data: { hash: `0x${TX.toLowerCase()}`, memo: "halo:r1:x", code: 0, block_number: 148017591, block_unix_timestamp: 1794367263142, messages: [{ subaccount_id: SUB }] } };
const nodeTx = { tx: { body: { memo: "halo:r1:y", messages: [{ subaccount_id: SUB }] } }, tx_response: { code: 0, height: "148975000", timestamp: "2026-11-17T01:00:00Z" } };
const missing = { status: 404, body: { name: "not_found" } };

test("a transaction is read from the explorer, which keeps every one", async () => {
  const { fetch, asked } = network({ [`${EXPLORER}/txs/${TX}`]: { status: 200, body: explorerTx } });
  const tx = await txReader({ explorer: EXPLORER, rest: REST, fetch })(TX);
  assert.deepEqual(tx, { memo: "halo:r1:x", code: 0, height: 148017591, at_ms: 1794367263142, messages: JSON.stringify([{ subaccount_id: SUB }]) });
  assert.deepEqual(asked, [`${EXPLORER}/txs/${TX}`]);
});

test("a transaction the explorer has not indexed yet is read from the node", async () => {
  const { fetch } = network({ [`${EXPLORER}/txs/${TX}`]: missing, [`${REST}/cosmos/tx/v1beta1/txs/${TX}`]: { status: 200, body: nodeTx } });
  const tx = await txReader({ explorer: EXPLORER, rest: REST, fetch })(TX);
  assert.equal(tx.memo, "halo:r1:y");
  assert.equal(tx.height, 148975000);
  assert.equal(tx.at_ms, Date.parse("2026-11-17T01:00:00Z"));
});

test("a transaction neither has is not on chain; one that cannot be read says try again", async () => {
  let reader = txReader({ explorer: EXPLORER, rest: REST, fetch: network({ [`${EXPLORER}/txs/${TX}`]: missing, [`${REST}/cosmos/tx/v1beta1/txs/${TX}`]: missing }).fetch });
  assert.equal(await reader(TX), null);
  // Explorer away and the node has pruned the block (it keeps about a day): not "missing", unread.
  const pruned = { status: 500, body: { code: 2, message: "height 148017591 is not available" } };
  reader = txReader({ explorer: EXPLORER, rest: REST, fetch: network({ [`${EXPLORER}/txs/${TX}`]: "down", [`${REST}/cosmos/tx/v1beta1/txs/${TX}`]: pruned }).fetch });
  await assert.rejects(reader(TX));
  // Explorer away and the node says 404: the explorer may still have it, so unread too.
  reader = txReader({ explorer: EXPLORER, rest: REST, fetch: network({ [`${EXPLORER}/txs/${TX}`]: "down", [`${REST}/cosmos/tx/v1beta1/txs/${TX}`]: missing }).fetch });
  await assert.rejects(reader(TX));
  assert.equal(await reader("not-a-hash"), null);
});
