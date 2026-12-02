// The replay's frames: where the period starts among the bars, what is open and closed at each bar,
// and the account's value at each close, closed trades plus what the open one is worth.
import assert from "node:assert/strict";
import { test } from "node:test";
import { frameAt, replayFrames } from "../src/replay-frames.js";

const HOUR = 3_600_000;
const T0 = Date.UTC(2026, 10, 1);

// Hourly bars from two days before T0, flat at 100 then rising one an hour from T0 + 6 h.
function answer({ hours = 100, days = 2, trades, curve } = {}) {
  const bars = Array.from({ length: hours }, (_, index) => {
    const open = T0 - 48 * HOUR + index * HOUR;
    const close = open < T0 + 6 * HOUR ? 100 : 100 + (open - T0 - 5 * HOUR) / HOUR;
    return [open, String(close - 0.5), String(close + 1), String(close - 1), String(close)];
  });
  return {
    from_ms: T0,
    to_ms: T0 + days * 24 * HOUR,
    start_equity: "200.00",
    bars,
    curve: curve || [[T0, "200.00"], [T0 + 10 * HOUR + 30 * 60_000, "202.00"]],
    trades: trades || [
      { side: "long", opened_ms: T0 + 5 * HOUR + 15 * 60_000, closed_ms: T0 + 10 * HOUR + 30 * 60_000, entry_price: "100.00", exit_price: "104.00", stop_price: "98.00", take_price: "104.00", quantity: "0.5", reason: "take_profit", pnl_usd: "2.0000", r: 2 },
    ],
  };
}

test("the period starts after its two days of lead, and every bar before it has no value", () => {
  const frames = replayFrames(answer());
  assert.equal(frames.period, HOUR);
  assert.equal(frames.start, 48);
  assert.equal(frames.rows[frames.start][0], T0);
  assert.ok(frames.equity.slice(0, 48).every((value) => value === null));
  assert.equal(frames.equity[48], 200);
});

test("the open trade is valued at each close, and its result counts once it closes", () => {
  const frames = replayFrames(answer());
  const hour = (h) => 48 + h; // the bar that opens h hours after T0
  // Opened 5:15, so the bar of 5:00 closes with it open: (100 - 100) x 0.5.
  assert.equal(frames.equity[hour(5)], 200);
  // The bar of 8:00 closes at 103: 200 + 3 x 0.5.
  assert.equal(frames.equity[hour(8)], 201.5);
  // Closed 10:30 at the target: the bar of 10:00 and every one after carry the 202.
  assert.equal(frames.equity[hour(10)], 202);
  assert.equal(frames.equity[hour(30)], 202);
  const during = frameAt(frames, hour(8));
  assert.equal(during.opened.length, 1);
  assert.equal(during.closed.length, 0);
  assert.equal(during.open.entry, 100);
  const after = frameAt(frames, hour(10));
  assert.equal(after.closed.length, 1);
  assert.equal(after.open, null);
  assert.equal(frameAt(frames, hour(4)).opened.length, 0);
});

test("the worst drop is measured on the value the line draws, the open trade included", () => {
  const frames = replayFrames(answer({
    trades: [{ side: "short", opened_ms: T0 + 5 * HOUR + 15 * 60_000, closed_ms: T0 + 12 * HOUR + 10 * 60_000, entry_price: "100.00", exit_price: "106.00", stop_price: "106.00", take_price: "94.00", quantity: "0.5", reason: "stop", pnl_usd: "-3.0000", r: -1 }],
    curve: [[T0, "200.00"], [T0 + 12 * HOUR + 10 * 60_000, "197.00"]],
  }));
  const state = frameAt(frames, 48 + 20);
  assert.equal(state.equity, 197);
  // Worked out again from the drawn values themselves: highest so far, then the deepest fall from it.
  let peak = frames.startEquity;
  let deepest = 0;
  for (let at = frames.start; at <= 48 + 20; at += 1) {
    if (frames.equity[at] === null) continue;
    peak = Math.max(peak, frames.equity[at]);
    deepest = Math.max(deepest, (peak - frames.equity[at]) / peak);
  }
  assert.ok(Math.abs(state.worst - deepest) < 1e-9);
  assert.ok(state.worst >= 3 / 200); // at least the stop's 3 USDC from 200: the open short dipped deeper first
  const before = frameAt(frames, 48 + 10); // the short open and losing, nothing closed yet
  assert.ok(before.worst > 0); // the open trade's loss is on the line, so it counts
  assert.equal(state.closed[0].pnl, -3);
});

test("a long period is played on 4-hour bars", () => {
  const frames = replayFrames(answer({ hours: 48 + 60 * 24, days: 60 }));
  assert.equal(frames.period, 4 * HOUR);
  assert.equal(frames.rows[frames.start][0], T0);
  assert.ok(frames.rows.every((row) => row[0] % (4 * HOUR) === 0));
});

test("an answer without bars has no replay", () => {
  assert.equal(replayFrames({ ...answer(), bars: [] }), null);
  assert.equal(replayFrames({ ...answer(), bars: undefined }), null);
});
