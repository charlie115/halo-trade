// The chart's indicators, checked against values worked out by hand and against what each must be
// on a flat, a rising and a see-saw market.
import assert from "node:assert/strict";
import { test } from "node:test";
import { bollinger, ema, macd, rsi, sma } from "../src/indicators.js";

const close = (a, b) => Math.abs(a - b) < 1e-9;

test("a plain average waits for its length and then slides", () => {
  assert.deepEqual(sma([1, 2, 3, 4, 5], 3), [null, null, 2, 3, 4]);
  assert.deepEqual(sma([1, 2], 3), [null, null]);
});

test("an exponential average starts from the plain mean and skips another line's warm-up", () => {
  const line = ema([2, 4, 6, 8], 2);
  assert.deepEqual(line.slice(0, 2), [null, 3]);
  assert.ok(close(line[2], (2 / 3) * 6 + (1 / 3) * 3) && close(line[3], (2 / 3) * 8 + (1 / 3) * line[2]));
  assert.deepEqual(ema([null, null, 2, 4], 2), [null, null, null, 3]);
  assert.deepEqual(ema([1], 2), [null]);
});

test("bands close on a flat market and sit two deviations out otherwise", () => {
  const flat = bollinger(new Array(25).fill(100), 20, 2);
  assert.equal(flat.upper[24], 100);
  assert.equal(flat.lower[24], 100);
  assert.equal(flat.upper[18], null);
  const swing = bollinger([1, 3, 1, 3], 4, 2); // mean 2, deviation 1
  assert.equal(swing.middle[3], 2);
  assert.equal(swing.upper[3], 4);
  assert.equal(swing.lower[3], 0);
});

test("strength is 100 on a market that only rises, 0 on one that only falls, and even on a see-saw", () => {
  const rising = rsi(Array.from({ length: 30 }, (_, index) => 100 + index), 14);
  assert.deepEqual(rising.slice(0, 14), new Array(14).fill(null));
  assert.equal(rising[14], 100);
  assert.equal(rising[29], 100);
  assert.equal(rsi(Array.from({ length: 30 }, (_, index) => 100 - index), 14)[29], 0);
  assert.equal(rsi(new Array(20).fill(5), 14)[19], 50);
  const seesaw = rsi(Array.from({ length: 60 }, (_, index) => (index % 2 ? 101 : 100)), 14);
  assert.ok(Math.abs(seesaw[59] - 50) < 4, String(seesaw[59]));
  // Hand-worked: three steps, two up by 1, one down by 1, length 3: average gain 2/3, loss 1/3.
  assert.ok(close(rsi([10, 11, 12, 11], 3)[3], 100 - 100 / (1 + 2)));
});

test("MACD is the gap between the two averages, its signal an average of it, the histogram their gap", () => {
  const flat = macd(new Array(60).fill(100));
  assert.equal(flat.macd[59], 0);
  assert.equal(flat.histogram[59], 0);
  assert.equal(flat.macd[24], null); // the slow average needs 26 closes
  assert.equal(flat.signal[32], null); // the signal needs 9 of those
  const closes = Array.from({ length: 80 }, (_, index) => 100 + Math.sin(index / 5) * 10 + index * 0.3);
  const set = macd(closes);
  const fast = ema(closes, 12);
  const slow = ema(closes, 26);
  assert.ok(close(set.macd[70], fast[70] - slow[70]));
  assert.ok(close(set.histogram[70], set.macd[70] - set.signal[70]));
  assert.ok(set.macd[79] > 0); // a rising market: the fast average sits above the slow one
});
