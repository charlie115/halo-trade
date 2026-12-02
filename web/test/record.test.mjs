// The working behind the record page (src/record-model.js): the records are checked against their
// own fingerprints, each fill goes to the run of the decision its order id names, and a fill that
// does not fit its decision is marked, not hidden.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";

import { PREFIX } from "../src/receipt.js";
import { Broken, attribute, checkChain, checkSeal, cidReceipt, fillFromIndexer, newestSeal, readFills, readRecord, sealOf } from "../src/record-model.js";

const SUB = "0xabcdef0000000000000000000000000000000000000000000000000000000001";
const MARKET = `0x${"ab".repeat(32)}`;
const sha = (text) => createHash("sha256").update(text, "utf8").digest("hex");
const manifestOf = (model) => JSON.stringify({ judge: { mode: "ai", model }, kind: "halotrade.strategy", market: "BTC/USDC PERP", network: "testnet", preset: "trend", settings: { direction: "both" }, v: 1 });

// A wallet's records as the server writes them: each names the fingerprint of the one before.
function chain(contents) {
  const rows = [];
  let prev = "0".repeat(64);
  contents.forEach((content, index) => {
    const body = JSON.stringify({ ...content, prev, seq: index + 1, subaccount: SUB, v: 2 });
    const hash = sha(body);
    rows.push({ seq: index + 1, prev, hash, body });
    prev = hash;
  });
  return rows;
}

const start = (run, model = "m") => ({ kind: "halotrade.run.start", run, started_ms: 1000 * run, strategy: sha(manifestOf(model)), manifest: manifestOf(model), equity: "150" });
const stop = (run, reason = "user") => ({ kind: "halotrade.run.stop", run, stopped_ms: 1000 * run + 900, reason, equity: null });
const decision = (run, outcome, extra = {}) => ({
  kind: "halotrade.decision", run, strategy: sha(manifestOf(extra.model || "m")), decided_ms: extra.at ?? 100, closes: extra.closes ?? null,
  decision: { outcome, side: extra.side ?? null, reason: extra.reason ?? "" }, snapshot: extra.quantity === undefined ? null : { server: { quantity: extra.quantity } },
});

// One run stopped by the owner and one still going. Records 3 and 7 are entries.
function aRecord() {
  const first = [start(1), decision(1, "hold"), decision(1, "unknown", { side: "long", quantity: 0.002, reason: "Trend up.", at: 200 })];
  const entry = chain(first)[2].hash;
  return chain([...first, decision(1, "unknown", { closes: entry, at: 300 }), stop(1), start(2, "other"), decision(2, "unknown", { side: "short", quantity: 0.001, model: "other", at: 2100 })]);
}

let nextId = 1;
function fill(cid, { at, buy, price, quantity, pnl = 0, fee = 0, market = MARKET }) {
  nextId += 1;
  return fillFromIndexer({
    cid, marketId: market, subaccountId: SUB, tradeId: `${nextId}_1`, orderHash: "0x1", executedAt: at, isLiquidation: false,
    positionDelta: { tradeDirection: buy ? "buy" : "sell", executionPrice: String(price * 1e6), executionQuantity: String(quantity) }, pnl: String(pnl * 1e6), fee: String(fee * 1e6),
  });
}
const cid = (row, digit) => row.hash.slice(0, 31) + digit;
const near = (actual, expected) => assert.ok(Math.abs(actual - expected) < 1e-9, `${actual} is not ${expected}`);

test("an order id names a record and a leg, and anything else names nothing", () => {
  const hash = sha("x");
  assert.deepEqual(cidReceipt(`${hash.slice(0, 31)}0`), { prefix: hash.slice(0, 31), leg: "entry" });
  assert.deepEqual(["1", "2", "3", "4"].map((digit) => cidReceipt(hash.slice(0, 31) + digit).leg), ["stop", "take", "close", "flatten"]);
  for (const other of [`${hash.slice(0, 31)}9`, "v1-close", "", hash, hash.slice(0, 32).toUpperCase(), null]) assert.equal(cidReceipt(other), null);
});

test("a record that holds together reads into its runs", async () => {
  const rows = aRecord();
  const record = await readRecord(rows);
  assert.equal(record.subaccount, SUB);
  assert.equal(record.receipts, 7);
  assert.deepEqual(record.head, { seq: 7, hash: rows[6].hash });
  const [one, two] = record.runs;
  assert.deepEqual([one.run, one.decisions, one.orders, one.drifted, one.startedMs, one.stoppedMs, one.stopReason, one.startEquity], [1, 3, 2, 0, 1000, 1900, "user", 150]);
  assert.equal(one.strategy, sha(manifestOf("m")));
  assert.equal(one.manifest.judge.model, "m");
  assert.deepEqual([two.run, two.decisions, two.stoppedMs, two.manifest.judge.model], [2, 1, null, "other"]);
  // A decision is found by the start of its fingerprint, and a close by the trade it ended.
  const entry = record.entries.get(rows[2].hash.slice(0, 31));
  assert.deepEqual([entry.seq, entry.run, entry.side, entry.planned, entry.reason, entry.decidedMs], [3, 1, "long", 0.002, "Trend up.", 200]);
  assert.equal(record.closers.get(rows[2].hash).seq, 4);
});

test("a changed, missing or reordered record is refused, and so is a strategy that is not its settings", async () => {
  const rows = aRecord();
  const changed = rows.map((row) => ({ ...row }));
  changed[1].body = changed[1].body.replace('"hold"', '"skipped"');
  await assert.rejects(checkChain(changed), (error) => error instanceof Broken && /Entry 2 has been edited/.test(error.message));
  await assert.rejects(checkChain([rows[0], rows[2]]), /Entry 3 does not follow/);
  await assert.rejects(checkChain(rows.slice(1)), /does not start at its first/);
  await assert.rejects(checkChain([{ ...rows[0], seq: 2 }]), /out of order/);
  // A start whose settings were swapped, with its own fingerprint made to fit.
  const swapped = chain([{ ...start(1), manifest: manifestOf("swapped") }]);
  await assert.rejects(readRecord(swapped), /Run 1 has a settings code that does not match its settings/);
  assert.deepEqual(await checkChain([]), []);
});

test("a decision made after the model changed mid-run is counted as that", async () => {
  const record = await readRecord(chain([start(1), decision(1, "hold"), decision(1, "hold", { model: "newer" })]));
  assert.deepEqual([record.runs[0].decisions, record.runs[0].drifted], [2, 1]);
});

test("Injective's row reads as a fill in the quote currency", () => {
  const row = {
    orderHash: "0x2eaf", subaccountId: SUB, marketId: MARKET, isLiquidation: false, cid: "14aeb302310f80c11b4222b4a02b5125",
    positionDelta: { tradeDirection: "buy", executionPrice: "73811000000", executionQuantity: "0.0001", executionMargin: "0" },
    payout: "3668206.95", fee: "2214.33", executedAt: 1794367323413, tradeId: "148017700_1", pnl: "-18490.55",
  };
  const read = fillFromIndexer(row, 6);
  assert.deepEqual([read.buy, read.price, read.quantity, read.atMs, read.tradeId, read.cid], [true, 73811, 0.0001, 1794367323413, "148017700_1", row.cid]);
  near(read.pnl, -0.01849055);
  near(read.fee, 0.00221433);
  assert.equal(fillFromIndexer({ ...row, cid: undefined }).cid, "");
});

test("each fill goes to the run of the decision its order id names, and the rest are set apart", async () => {
  const rows = aRecord();
  const record = await readRecord(rows);
  const fills = [
    fill(cid(rows[2], "0"), { at: 210, buy: true, price: 60000, quantity: 0.002, fee: 0.036 }),
    fill(cid(rows[2], "3"), { at: 320, buy: false, price: 60500, quantity: 0.002, pnl: 0.964, fee: 0.0363 }),
    fill(cid(rows[6], "0"), { at: 2110, buy: false, price: 61000, quantity: 0.001, fee: 0.0183 }),
    fill("by-hand", { at: 2500, buy: true, price: 60900, quantity: 0.001, pnl: 0.1, fee: 0.018 }),
    fill(`${sha("a stranger").slice(0, 31)}0`, { at: 2600, buy: true, price: 60900, quantity: 0.001, fee: 0.018 }), // the right shape, no such record
    fill("other", { at: 2700, buy: true, price: 3000, quantity: 1, fee: 0.9, market: `0x${"cd".repeat(32)}` }),
  ];
  const view = attribute(record, [...fills].reverse(), { marketId: MARKET });
  const [one, two] = view.runs;
  assert.deepEqual([one.trades.length, one.fills, one.flagged], [1, 2, 0]);
  const trade = one.trades[0];
  assert.deepEqual([trade.side, trade.quantity, trade.entryPrice, trade.exitPrice, trade.state, trade.ended, trade.closedBy], ["long", 0.002, 60000, 60500, "closed", "close", "agent"]);
  assert.deepEqual([trade.openedMs, trade.closedMs, trade.fills.map((item) => item.leg)], [210, 320, ["entry", "close"]]);
  // Injective's figure for the close, less the opening fill's fee. The closing fee is in that figure already.
  near(trade.result, 0.964 - 0.036);
  near(one.result, 0.928);
  // The second run's trade is open: nothing realised yet but its opening fee.
  assert.deepEqual([two.trades[0].state, two.trades[0].side, two.trades[0].exitPrice, two.trades[0].closedMs, two.trades[0].closedBy], ["open", "short", null, null, null]);
  near(two.result, -0.0183);
  assert.equal(view.outside.fills.length, 2);
  near(view.outside.pnl, 0.1);
  near(view.outside.fee, 0.036);
  assert.equal(view.elsewhere, 1);
});

test("how a trade ended is read from the order that closed it", async () => {
  const rows = chain([start(1), decision(1, "unknown", { side: "long", quantity: 0.002, at: 100 }), decision(1, "unknown", { side: "long", quantity: 0.002, at: 500 }), decision(1, "unknown", { side: "short", quantity: 0.002, at: 900 })]);
  const record = await readRecord(rows);
  const open = (row, at) => fill(cid(row, "0"), { at, buy: true, price: 100, quantity: 0.002 });
  const view = attribute(record, [
    open(rows[1], 110), fill(cid(rows[1], "1"), { at: 200, buy: false, price: 90, quantity: 0.002, pnl: -0.02 }),
    open(rows[2], 510), fill(cid(rows[2], "3"), { at: 600, buy: false, price: 110, quantity: 0.001, pnl: 0.01 }),
    open(rows[3], 910), fill(cid(rows[3], "2"), { at: 950, buy: false, price: 120, quantity: 0.001, pnl: 0.02 }), fill(cid(rows[3], "4"), { at: 960, buy: false, price: 119, quantity: 0.001, pnl: 0.019 }),
  ]);
  const [stopped, byOwner, flattened] = view.runs[0].trades;
  assert.deepEqual([stopped.ended, stopped.state, stopped.closedBy], ["stop", "closed", null]);
  // No decision closed this one, so the close was the owner's; half is still open.
  assert.deepEqual([byOwner.ended, byOwner.state, byOwner.closedBy, byOwner.closedMs], ["close", "part", "owner", null]);
  assert.deepEqual([flattened.ended, flattened.state, flattened.fills.map((item) => item.leg)], ["flatten", "closed", ["entry", "take", "flatten"]]);
});

test("fills that do not fit their decision are marked", async () => {
  const rows = chain([start(1), decision(1, "unknown", { side: "long", quantity: 0.002, at: 100 })]);
  const record = await readRecord(rows);
  const flags = (fills) => attribute(record, fills).runs[0].trades[0].flags;
  const entry = (extra = {}) => fill(cid(rows[1], "0"), { at: 110, buy: true, price: 100, quantity: 0.002, ...extra });
  assert.deepEqual(flags([entry()]), []);
  assert.deepEqual(flags([entry({ quantity: 0.0015 })]), []); // a part fill is less, never more
  // Another order under the same id: more than the decision planned.
  assert.deepEqual(flags([entry(), entry({ at: 120, quantity: 0.01 })]), ["overfilled"]);
  assert.deepEqual(flags([entry(), fill(cid(rows[1], "3"), { at: 200, buy: false, price: 101, quantity: 0.005 })]), ["overclosed"]);
  assert.deepEqual(flags([entry({ at: 50 })]), ["early"]);
  assert.equal(attribute(record, [entry(), entry({ at: 120, quantity: 0.01 })]).runs[0].flagged, 1);
});

test("the newest transaction that carried a fingerprint is held to Injective's own memo", async () => {
  const rows = aRecord();
  const seals = [{ seq: 3, tx_hash: "A".repeat(64) }, { seq: 4, tx_hash: "B".repeat(64) }, { seq: 7, tx_hash: "C".repeat(64) }];
  assert.equal(newestSeal(seals).seq, 7);
  assert.equal(newestSeal([]), null);
  assert.deepEqual([sealOf(seals, 1).seq, sealOf(seals, 4).seq, sealOf(seals, 5).seq, sealOf(seals, 8)], [3, 4, 7, null]);

  const tx = (extra = {}) => ({ memo: PREFIX + rows[6].hash, code: 0, height: 9, at_ms: 5000, messages: JSON.stringify([{ subaccount_id: SUB }]), ...extra });
  const check = (readTx) => checkSeal(rows, seals[2], { readTx, prefix: PREFIX, subaccount: SUB });
  assert.deepEqual(await check(async (hash) => (hash === "C".repeat(64) ? tx() : null)), { state: "sealed", atMs: 5000, height: 9 });
  assert.deepEqual(await check(async () => tx({ memo: PREFIX + rows[5].hash })), { state: "broken", detail: "Injective has a different version locked." });
  assert.equal((await check(async () => tx({ code: 5 }))).state, "broken");
  assert.equal((await check(async () => null)).detail, "The transaction that should lock it is not on Injective.");
  assert.equal((await check(async () => tx({ messages: "[]" }))).detail, "That transaction belongs to another account.");
  assert.deepEqual(await check(async () => { throw new Error("down"); }), { state: "unread" });
  assert.equal((await checkSeal(rows, { seq: 9, tx_hash: "D".repeat(64) }, { readTx: async () => tx(), prefix: PREFIX, subaccount: SUB })).state, "broken");
});

test("every fill is read from Injective, a page at a time", async () => {
  const all = Array.from({ length: 5 }, (_, index) => ({ tradeId: `${index}_1` }));
  const asked = [];
  const get = async (url) => {
    asked.push(url);
    const skip = Number(new URL(url).searchParams.get("skip"));
    return { ok: true, json: async () => ({ trades: all.slice(skip, skip + 2), paging: { total: all.length } }) };
  };
  const read = await readFills("https://injective.example/trades", SUB, { fetch: get, limit: 2 });
  assert.deepEqual([read.rows.length, read.complete, asked.length], [5, true, 3]);
  assert.ok(asked[0].startsWith(`https://injective.example/trades?subaccountId=${SUB}&limit=2&skip=0`));
  // An account with no fills: Injective answers with a count and no list.
  assert.deepEqual(await readFills("https://injective.example/trades", SUB, { fetch: async () => ({ ok: true, json: async () => ({ paging: { total: 0 } }) }) }), { rows: [], complete: true });
  // More than this page reads says so; a failed read is a failed read.
  assert.equal((await readFills("https://injective.example/trades", SUB, { fetch: get, limit: 2, most: 4 })).complete, false);
  await assert.rejects(readFills("https://injective.example/trades", SUB, { fetch: async () => ({ ok: false, status: 500 }) }), /fills unreadable: 500/);
});
