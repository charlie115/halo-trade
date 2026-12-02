// What the record page works out, with no page in it, so the same code runs under Node's tests.
// It trusts no figure from our server. Receipts are checked against their own fingerprints, a run's
// strategy against its manifest, and every amount comes from the fills Injective lists for the
// account. How the server writes these records: src/halo_trade/receipts.py, runs.py, record.py.

import { sha256Hex } from "./receipt.js";

export const KIND = { decision: "halotrade.decision", start: "halotrade.run.start", stop: "halotrade.run.stop" };
// The last digit of an order id says which order of the trade it was (receipts.CID_LEGS).
const LEGS = ["entry", "stop", "take", "close", "flatten"];
const HASH_CHARS = 31;
const NO_PREVIOUS = "0".repeat(64);
const SLACK = 1e-9; // two quantities are the same when they differ by less than this share

/** The record does not hold together. The message is plain enough to show. */
export class Broken extends Error {}

/** What an order id names: `{ prefix, leg }`, or null when it is not one of ours by its shape. */
export function cidReceipt(cid) {
  if (typeof cid !== "string" || !/^[0-9a-f]{32}$/.test(cid)) return null;
  const leg = LEGS[Number(cid[HASH_CHARS])];
  return leg ? { prefix: cid.slice(0, HASH_CHARS), leg } : null;
}

/**
 * rows: the account's receipts from its first, oldest first, `[{ seq, prev, hash, body }]`.
 * Returns each record's content with its fingerprint, or throws `Broken`.
 */
export async function checkChain(rows, { subtle } = {}) {
  const bodies = [];
  let previous = null;
  for (const [index, row] of rows.entries()) {
    const computed = await sha256Hex(row.body, subtle);
    if (computed !== row.hash) throw new Broken(`Entry ${row.seq} has been edited.`);
    let body;
    try {
      body = JSON.parse(row.body);
    } catch {
      throw new Broken(`Entry ${row.seq} cannot be read.`);
    }
    if (body.seq !== row.seq || body.prev !== row.prev) throw new Broken(`Entry ${row.seq} is out of order.`);
    if (index === 0 ? row.seq !== 1 || row.prev !== NO_PREVIOUS : row.seq !== rows[index - 1].seq + 1 || row.prev !== previous) {
      throw new Broken(index === 0 ? "The record does not start at its first entry." : `Entry ${row.seq} does not follow the one before it.`);
    }
    previous = computed;
    bodies.push({ ...body, hash: computed });
  }
  return bodies;
}

const number = (value) => {
  const parsed = typeof value === "string" || typeof value === "number" ? Number(value) : NaN;
  return Number.isFinite(parsed) ? parsed : null;
};

function newRun(run) {
  return {
    run, strategy: null, manifest: null, startedMs: null, startEquity: null, stoppedMs: null, stopReason: null,
    decisions: 0, orders: 0, drifted: 0,
  };
}

/**
 * The account's runs and the decisions whose orders can be found on chain.
 * Returns `{ subaccount, receipts, head, runs, entries, closers }`: `entries` maps the start of a
 * decision's fingerprint to that decision, `closers` an entry's fingerprint to the decision that
 * closed its trade.
 */
export async function readRecord(rows, { subtle } = {}) {
  const bodies = await checkChain(rows, { subtle });
  const runs = new Map();
  const entries = new Map();
  const closers = new Map();
  let subaccount = null;
  for (const body of bodies) {
    subaccount = subaccount || body.subaccount || null;
    if (body.run === null || body.run === undefined) continue; // made outside any run: it has no orders to find
    if (!runs.has(body.run)) runs.set(body.run, newRun(body.run));
    const run = runs.get(body.run);
    if (body.kind === KIND.start) {
      if ((await sha256Hex(String(body.manifest), subtle)) !== body.strategy) throw new Broken(`Run ${body.run} has a settings code that does not match its settings.`);
      Object.assign(run, { strategy: body.strategy, manifest: JSON.parse(body.manifest), startedMs: body.started_ms, startEquity: number(body.equity) });
    } else if (body.kind === KIND.stop) {
      Object.assign(run, { stoppedMs: body.stopped_ms, stopReason: body.reason });
    } else if (body.kind === KIND.decision) {
      const decision = body.decision || {};
      run.decisions += 1;
      if (decision.outcome === "unknown") run.orders += 1; // written as its order was about to go
      if (run.strategy && body.strategy !== run.strategy) run.drifted += 1;
      const server = (body.snapshot && body.snapshot.server) || {};
      entries.set(body.hash.slice(0, HASH_CHARS), {
        seq: body.seq, hash: body.hash, run: body.run, decidedMs: body.decided_ms, side: decision.side || null,
        planned: number(server.quantity), reason: typeof decision.reason === "string" ? decision.reason : "",
      });
      if (typeof body.closes === "string") closers.set(body.closes, { seq: body.seq, hash: body.hash });
    }
  }
  const last = bodies[bodies.length - 1];
  return {
    subaccount, receipts: bodies.length, head: last ? { seq: last.seq, hash: last.hash } : null,
    runs: [...runs.values()].sort((a, b) => a.run - b.run), entries, closers,
  };
}

/** One row of Injective's trade history as a fill, amounts in the quote currency. */
export function fillFromIndexer(row, quoteDecimals = 6) {
  const unit = 10 ** quoteDecimals;
  const delta = row.positionDelta || {};
  return {
    cid: row.cid || "", tradeId: String(row.tradeId || ""), orderHash: row.orderHash || "", marketId: row.marketId || "",
    subaccount: row.subaccountId || "", atMs: Number(row.executedAt), buy: delta.tradeDirection === "buy",
    price: Number(delta.executionPrice) / unit, quantity: Number(delta.executionQuantity),
    pnl: Number(row.pnl || 0) / unit, fee: Number(row.fee || 0) / unit, liquidation: Boolean(row.isLiquidation),
  };
}

const sum = (items, pick) => items.reduce((total, item) => total + pick(item), 0);
const average = (fills) => {
  const quantity = sum(fills, (fill) => fill.quantity);
  return quantity > 0 ? sum(fills, (fill) => fill.price * fill.quantity) / quantity : null;
};

function settle(trade, closers) {
  const opening = trade.fills.filter((fill) => fill.leg === "entry");
  const closing = trade.fills.filter((fill) => fill.leg !== "entry");
  const entryQuantity = sum(opening, (fill) => fill.quantity);
  const closeQuantity = sum(closing, (fill) => fill.quantity);
  const lastClose = closing[closing.length - 1] || null;
  const flags = [];
  if (trade.entry.planned !== null && entryQuantity > trade.entry.planned * (1 + SLACK)) flags.push("overfilled");
  if (closeQuantity > entryQuantity * (1 + SLACK)) flags.push("overclosed");
  if (trade.fills.some((fill) => fill.atMs < trade.entry.decidedMs)) flags.push("early");
  const closed = entryQuantity > 0 && closeQuantity >= entryQuantity * (1 - SLACK);
  return {
    ...trade,
    side: opening.length ? (opening[0].buy ? "long" : "short") : trade.entry.side,
    openedMs: opening.length ? opening[0].atMs : null,
    quantity: entryQuantity,
    entryPrice: average(opening),
    exitPrice: average(closing),
    closedMs: closed && lastClose ? lastClose.atMs : null,
    state: closed ? "closed" : closeQuantity > 0 ? "part" : "open",
    ended: lastClose ? lastClose.leg : null,
    // A close the agent decided has a record that names this trade. One with none was asked for by the owner.
    closedBy: lastClose && lastClose.leg === "close" ? (closers.has(trade.entry.hash) ? "agent" : "owner") : null,
    // Injective's figure for each closing fill, already less that fill's fee, minus the fees of the opening fills.
    pnl: sum(trade.fills, (fill) => fill.pnl),
    entryFee: sum(opening, (fill) => fill.fee),
    result: sum(trade.fills, (fill) => fill.pnl) - sum(opening, (fill) => fill.fee),
    flags,
  };
}

/**
 * Gives each fill to the run of the decision its order id names.
 * record: what `readRecord` returned. fills: `fillFromIndexer` rows, in any order. `marketId`: the
 * agent's market; fills of the same account in another market are only counted (`elsewhere`).
 * Returns `{ runs, outside, elsewhere }`. Each run gains `trades` (oldest first), `fills`, `result`
 * and `flagged`; `outside` is `{ fills, pnl, fee }` for fills that name no decision of a run.
 */
export function attribute(record, fills, { marketId = "" } = {}) {
  const trades = new Map();
  const outside = [];
  let elsewhere = 0;
  const ordered = [...fills].sort((a, b) => a.atMs - b.atMs || a.tradeId.localeCompare(b.tradeId));
  for (const fill of ordered) {
    if (marketId && fill.marketId && fill.marketId.toLowerCase() !== marketId.toLowerCase()) {
      elsewhere += 1;
      continue;
    }
    const named = cidReceipt(fill.cid);
    const entry = named ? record.entries.get(named.prefix) : undefined;
    if (!entry) {
      outside.push(fill);
      continue;
    }
    if (!trades.has(entry.hash)) trades.set(entry.hash, { entry, fills: [] });
    trades.get(entry.hash).fills.push({ ...fill, leg: named.leg });
  }
  const settled = [...trades.values()].map((trade) => settle(trade, record.closers));
  const runs = record.runs.map((run) => {
    const own = settled.filter((trade) => trade.entry.run === run.run).sort((a, b) => (a.openedMs ?? a.entry.decidedMs) - (b.openedMs ?? b.entry.decidedMs));
    return {
      ...run,
      trades: own,
      fills: sum(own, (trade) => trade.fills.length),
      result: sum(own, (trade) => trade.result),
      flagged: own.filter((trade) => trade.flags.length).length,
    };
  });
  return { runs, outside: { fills: outside, pnl: sum(outside, (fill) => fill.pnl), fee: sum(outside, (fill) => fill.fee) }, elsewhere };
}

/** The transaction whose memo first carried record `seq` or a later one: `seals` are oldest first. */
export function sealOf(seals, seq) {
  return seals.find((seal) => seal.seq >= seq) || null;
}

/** The newest record Injective holds, by our list of sealing transactions, or null. */
export function newestSeal(seals) {
  return seals.reduce((best, seal) => (best === null || seal.seq >= best.seq ? seal : best), null);
}

/**
 * Reads one sealing transaction from Injective and holds its memo to our record.
 * rows: the checked chain from its first record. readTx: `txReader(...)` from receipt.js.
 * Returns `{ state: "sealed", atMs, height }`, `{ state: "broken", detail }` or `{ state: "unread" }`.
 */
export async function checkSeal(rows, seal, { readTx, prefix, subaccount }) {
  const row = rows[seal.seq - 1];
  if (!row || row.seq !== seal.seq) return { state: "broken", detail: "The entry that transaction should lock is missing." };
  let tx;
  try {
    tx = await readTx(seal.tx_hash);
  } catch {
    return { state: "unread" };
  }
  if (!tx) return { state: "broken", detail: "The transaction that should lock it is not on Injective." };
  if (tx.code !== 0) return { state: "broken", detail: "The transaction that should lock it failed on Injective." };
  if (tx.memo !== prefix + row.hash) return { state: "broken", detail: "Injective has a different version locked." };
  if (subaccount && !String(tx.messages || "").toLowerCase().includes(String(subaccount).toLowerCase())) {
    return { state: "broken", detail: "That transaction belongs to another account." };
  }
  return { state: "sealed", atMs: tx.at_ms, height: tx.height };
}

/** Every fill Injective lists for the account, newest first as it sends them, read 100 at a time. */
export async function readFills(tradesApi, subaccount, { fetch: get = (...args) => globalThis.fetch(...args), limit = 100, most = 5000 } = {}) {
  const rows = [];
  for (let skip = 0; skip < most; skip += limit) {
    const response = await get(`${tradesApi}?subaccountId=${encodeURIComponent(subaccount)}&limit=${limit}&skip=${skip}`, { headers: { Accept: "application/json" } });
    if (!response.ok) throw new Error(`fills unreadable: ${response.status}`);
    const body = await response.json();
    const page = Array.isArray(body.trades) ? body.trades : [];
    rows.push(...page);
    const total = Number(body.paging && body.paging.total);
    if (page.length < limit || (Number.isFinite(total) && rows.length >= total)) return { rows, complete: true };
  }
  return { rows, complete: false };
}
