// The example account is built around the clock. Nothing it shows may be in the future, at any
// minute of the hour: the status line once read "Checked 18:45, next 18:09".
import assert from "node:assert/strict";
import { test } from "node:test";

import { aggregate } from "../src/chart.js";
import { demoData } from "../src/demo.js";

const MINUTE = 60_000;
const BASE = Date.UTC(2026, 10, 10, 9, 0, 0);
const moments = [];
for (let minute = 0; minute < 60; minute += 1) moments.push(BASE + minute * MINUTE + 17_000);
moments.push(BASE, BASE + 59 * MINUTE + 59_999, Date.UTC(2027, 0, 1, 0, 0, 1), Date.UTC(2026, 11, 31, 23, 59, 59));

test("the newest check is behind the clock and the next one is ahead of it", () => {
  for (const now of moments) {
    const { agent, config } = demoData(now);
    const label = new Date(now).toISOString();
    assert.ok(agent.last_checked_ms < now, `checked after now at ${label}`);
    assert.ok(agent.next_run_ms > now, `next check not ahead at ${label}`);
    assert.equal(agent.next_run_ms - agent.last_checked_ms, config.plan.decision_interval_s * 1000, label);
    const newest = Math.max(...agent.decisions.map((row) => row.created_ms));
    assert.equal(agent.last_checked_ms, newest, `the first decision is not the newest at ${label}`);
    assert.equal(agent.decisions[0].created_ms, newest, label);
  }
});

test("no time in the example account is in the future", () => {
  for (const now of moments) {
    const { agent, candles, candleSets } = demoData(now);
    const label = new Date(now).toISOString();
    const times = [
      ...Object.values(candleSets).flatMap((set) => set.candles.map(([time]) => time)),
      ...agent.decisions.map((row) => row.created_ms),
      ...agent.trades.flatMap((trade) => [trade.opened_ms, trade.closed_ms]),
      ...agent.performance.points.map(([time]) => time),
      ...agent.market.headlines.map((row) => row.published_ms),
      ...candles.candles.map(([time]) => time),
      agent.position.opened_ms,
      agent.performance.since_ms,
    ];
    for (const time of times) {
      assert.ok(Number.isFinite(time), label);
      assert.ok(time <= now, `${new Date(time).toISOString()} is after ${label}`);
    }
    for (const trade of agent.trades) assert.ok(trade.opened_ms < trade.closed_ms, label);
  }
});

const HOUR = 60 * MINUTE;
const PERIODS = { "1m": MINUTE, "5m": 5 * MINUTE, "15m": 15 * MINUTE, "1h": HOUR, "4h": 4 * HOUR, "1d": 24 * HOUR };
const numbers = (set) => set.candles.map((row) => row.map(Number));
const prices = (rows) => rows.map((row) => row.slice(0, 5));

test("every candle length shows the same history", () => {
  for (const now of [moments[0], moments[14], moments[31], moments[47], moments[60], moments[61]]) {
    const { candles, candleSets } = demoData(now);
    const label = new Date(now).toISOString();
    assert.equal(candles, candleSets["1h"], label);
    for (const [name, period] of Object.entries(PERIODS)) {
      const rows = numbers(candleSets[name]);
      assert.equal(candleSets[name].period_ms, period, `${name} ${label}`);
      assert.ok(rows.length >= 60, `${name} is short at ${label}`);
      rows.forEach((row, index) => {
        assert.equal(row.length, 6, `${name} ${label}`);
        assert.ok(row.every(Number.isFinite), `${name} ${label}`);
        assert.ok(row[2] >= Math.max(row[1], row[4]) && row[3] <= Math.min(row[1], row[4]) && row[5] > 0, `${name} ${index} ${label}`);
        if (index) assert.equal(row[0] - rows[index - 1][0], period, `${name} has a gap at ${label}`);
      });
    }
    const hourly = numbers(candleSets["1h"]);
    assert.equal(hourly.length, 90 * 24, label);
    // The 15-minute candles fold back into the hours they were cut from, the running hour included.
    const folded = aggregate(numbers(candleSets["15m"]), HOUR);
    assert.equal(folded.length, 240, label);
    assert.deepEqual(prices(folded), prices(hourly.slice(-folded.length)), label);
    // The 1- and 5-minute candles fold back into the 5- and 15-minute ones they were cut from.
    for (const [short, long] of [["1m", "5m"], ["5m", "15m"]]) {
      const back = aggregate(numbers(candleSets[short]), PERIODS[long]);
      const whole = back[0][0] === numbers(candleSets[short])[0][0] ? back : back.slice(1);
      assert.deepEqual(prices(whole), prices(numbers(candleSets[long]).slice(-whole.length)), `${short} into ${long} ${label}`);
    }
    for (const name of ["4h", "1d"]) {
      const longer = numbers(candleSets[name]);
      assert.deepEqual(prices(longer), prices(aggregate(hourly, PERIODS[name]).slice(-longer.length)), `${name} ${label}`);
    }
  }
});

test("every trade sits on a candle at the hourly and the 15-minute length", () => {
  for (const now of [moments[3], moments[29], moments[58]]) {
    const { agent, candleSets } = demoData(now);
    const label = new Date(now).toISOString();
    for (const name of ["15m", "1h"]) {
      const rows = numbers(candleSets[name]);
      const holds = (ms, price) => {
        const candle = rows.find((row) => row[0] <= ms && ms < row[0] + PERIODS[name]);
        assert.ok(candle, `${name}: no candle at ${new Date(ms).toISOString()} for ${label}`);
        assert.ok(candle[3] - 0.11 <= price && price <= candle[2] + 0.11, `${name}: ${price} is off its candle ${candle} at ${label}`);
      };
      for (const trade of agent.trades) {
        holds(trade.opened_ms, Number(trade.entry_price));
        holds(trade.closed_ms, Number(trade.exit_price));
      }
      const refused = agent.decisions.find((row) => row.outcome === "rejected");
      holds(refused.created_ms, refused.snapshot.seen.mark);
    }
  }
});
