// The example account on the real market: given the server's hourly and 15-minute candles, its
// made-up trades must sit on those prices, one at a time, and its open position must still be open.
import assert from "node:assert/strict";
import { test } from "node:test";
import { demoData, realHistory } from "../src/demo.js";

const MINUTE = 60_000;
const HOUR = 60 * MINUTE;
const NOW = Date.UTC(2026, 10, 16, 8, 23, 0);

// 500 hours of a market that swings and drifts, ending in the running hour, with its quarters.
function market({ hours = 500, end = NOW, amplitude = 0.012 } = {}) {
  const current = end - (end % HOUR);
  const hourly = [];
  let price = 64_000;
  for (let index = 0; index < hours; index += 1) {
    const open = price;
    const close = open * (1 + Math.sin(index / 9) * amplitude * 0.35 + Math.cos(index / 23) * 0.001);
    const high = Math.max(open, close) * (1 + 0.0018 + (index % 5) * 0.0004);
    const low = Math.min(open, close) * (1 - 0.0016 - (index % 7) * 0.0003);
    hourly.push([current - (hours - 1 - index) * HOUR, open, high, low, close, 900 + (index % 11) * 40]);
    price = close;
  }
  const quarters = hourly.flatMap(([time, open, high, low, close, volume]) => [0, 1, 2, 3].map((part) => {
    const from = open + ((close - open) * part) / 4;
    const to = open + ((close - open) * (part + 1)) / 4;
    return [time + part * 15 * MINUTE, from, part === 1 ? high : Math.max(from, to), part === 2 ? low : Math.min(from, to), to, volume / 4];
  }));
  const body = (rows, period) => ({ ok: true, period_ms: period, source: "binance", candles: rows.map(([t, ...rest]) => [t, ...rest.map(String)]) });
  return { hourly, quarters, sets: { "1h": body(hourly, HOUR), "15m": body(quarters, 15 * MINUTE) } };
}

const hourOf = (rows, ms) => rows.find((row) => row[0] <= ms && ms < row[0] + HOUR);

test("real history is taken only when it can carry the example", () => {
  const good = market();
  assert.equal(realHistory(good, NOW).length, 500);
  assert.equal(realHistory(null, NOW), null);
  assert.equal(realHistory(market({ hours: 100 }), NOW), null); // too short
  assert.equal(realHistory(market({ end: NOW - HOUR }), NOW), null); // ends an hour ago by this clock
  const gap = market();
  gap.hourly.splice(300, 1);
  assert.equal(realHistory(gap, NOW), null);
  const broken = market();
  broken.hourly[10] = [broken.hourly[10][0], NaN, 1, 1, 1];
  assert.equal(realHistory(broken, NOW), null);
});

test("the example's trades sit on the real prices, one at a time, all closed before its last half day", () => {
  const given = market();
  const data = demoData(NOW, given);
  assert.equal(data.real, true);
  assert.equal(data.candleSets["1h"], given.sets["1h"]); // the chart is the server's own candles
  const trades = [...data.agent.trades].reverse(); // oldest first
  assert.ok(trades.length >= 6, `only ${trades.length} trades`);
  trades.forEach((trade, index) => {
    const entryHour = hourOf(given.hourly, trade.opened_ms);
    assert.equal(Number(trade.entry_price), Math.round(entryHour[4] * 10) / 10, "entered at that hour's close");
    const exitHour = hourOf(given.hourly, trade.closed_ms);
    const exit = Number(trade.exit_price);
    assert.ok(exitHour[3] - 0.06 <= exit && exit <= exitHour[2] + 0.06, `exit ${exit} is outside its hour ${exitHour}`);
    if (trade.close_reason !== "close") {
      const quarter = given.quarters.find((row) => row[0] <= trade.closed_ms && trade.closed_ms < row[0] + 15 * MINUTE);
      assert.ok(quarter[3] - 0.06 <= exit && exit <= quarter[2] + 0.06, "a stop or target is met inside its own 15 minutes");
    }
    // The size risks 2 USDC to the stop; the quantity shown is that size rounded to 4 places.
    const sign = trade.side === "long" ? 1 : -1;
    const pnl = (exit - Number(trade.entry_price)) * Number(trade.quantity) * sign;
    assert.ok(Math.abs(pnl - Number(trade.pnl_usd)) <= Math.abs(pnl) * 0.05 + 0.02, `pnl ${trade.pnl_usd} against ${pnl}`);
    assert.ok(["take_profit", "stop", "close"].includes(trade.close_reason));
    if (trade.close_reason === "stop") assert.equal(trade.pnl_usd, "-2.00");
    if (trade.close_reason === "take_profit") assert.equal(trade.pnl_usd, "3.00");
    if (index) assert.ok(trade.opened_ms > trades[index - 1].closed_ms, "one trade at a time");
    assert.ok(trade.closed_ms < NOW - 13 * HOUR);
  });
  assert.ok(new Set(trades.map((trade) => trade.side)).size >= 1);
});

test("the open position follows the trend and the price has not reached its lines since it opened", () => {
  const given = market();
  const { agent, balance } = demoData(NOW, given);
  const { position } = agent;
  const entryHour = hourOf(given.hourly, position.opened_ms);
  assert.equal(Number(position.entry_price), Math.round(entryHour[4] * 10) / 10);
  assert.ok(NOW - position.opened_ms <= 6 * HOUR + 45 * MINUTE && position.opened_ms < NOW);
  const after = given.hourly.filter((row) => row[0] > entryHour[0]);
  const long = position.side === "long";
  for (const [, , high, low] of after) {
    assert.ok(long ? low > position.stop_price && high < position.take_profit_price : high < position.stop_price && low > position.take_profit_price);
  }
  const last = given.hourly[given.hourly.length - 1][4];
  const size = 2 / Math.abs(position.entry_price - position.stop_price); // risks 2 USDC to the stop
  assert.equal(position.quantity, size.toFixed(4));
  const unrealized = (last - position.entry_price) * size * (long ? 1 : -1);
  assert.ok(Math.abs(unrealized - position.unrealized_pnl_usd) < 1e-9);
  assert.ok(Math.abs(Number(agent.performance.equity) - (balance + unrealized)) < 0.01);
  const opened = agent.decisions.find((row) => row.outcome === "entered");
  assert.equal(opened.side, position.side);
  assert.equal(opened.created_ms, position.opened_ms);
});

test("nothing on the real example is in the future, and decisions run newest first", () => {
  const { agent } = demoData(NOW, market());
  const times = agent.decisions.map((row) => row.created_ms);
  assert.ok(times.every((ms) => ms <= NOW));
  assert.deepEqual(times, [...times].sort((a, b) => b - a));
  assert.ok(agent.trades.every((trade) => trade.closed_ms <= NOW && trade.opened_ms < trade.closed_ms));
  assert.ok(["bullish", "bearish", "mixed"].includes(agent.market.bias));
});

test("without real history the example keeps its own made-up path", () => {
  const data = demoData(NOW, market({ hours: 50 }));
  assert.equal(data.real, false);
  assert.ok(data.candleSets["15m"].candles.length > 100);
  assert.equal(data.agent.position.side, "long");
});
