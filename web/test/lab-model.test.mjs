// The lab page's arithmetic: what the replay shows at its clock, how a sweep is laid out, and the
// spec a form makes.
import assert from "node:assert/strict";
import { test } from "node:test";
import * as m from "../src/lab/model.js";

const H = m.HOUR;
const trade = (opened, closed, pnl, side = "long", extra = {}) => ({
  side, opened_ms: opened, closed_ms: closed, pnl_usd: String(pnl), entry_price: "100", exit_price: "101", quantity: "1", fees_usd: "0.2",
  stop_price: "95", take_price: "110", reason: pnl >= 0 ? "take_profit" : "stop", ...extra,
});

test("numbers read with a real minus sign and a plus on gains", () => {
  assert.equal(m.signed(1.5), "+1.50");
  assert.equal(m.signed(-1234.5), "−1,234.50");
  assert.equal(m.signed(-0.001), "0.00"); // no "−0.00"
  assert.equal(m.fixed("12.345", 1), "12.3");
  assert.equal(m.duration(75), "1 min");
  assert.equal(m.duration(7300), "2 h 2 min");
  assert.equal(m.periodText(0, 30 * m.DAY), "1970-01-01 to 1970-01-31 (30 days)");
  assert.equal(m.intervalText(900), "every 15 minutes");
  assert.equal(m.intervalText(14400), "every 4 hours");
  assert.equal(m.price(82368.94), "82,368.9");
  assert.equal(m.price(2.0513), "2.0513");
  assert.equal(m.price(0.0231457), "0.023146");
});

test("the ledger adds up closed trades at the clock and marks the open one", () => {
  const trades = m.prepareTrades([trade(10 * H, 12 * H, -2), trade(2 * H, 4 * H, 3), trade(20 * H, 30 * H, 1, "short")]);
  assert.deepEqual(trades.map((t) => t.opened_ms), [2 * H, 10 * H, 20 * H]); // sorted, renumbered
  const ledger = new m.Ledger(trades, 100, 0);
  const before = ledger.at(H);
  assert.equal(before.closed, 0);
  assert.equal(before.equity, 100);
  assert.equal(before.reached, 0);
  const mid = ledger.at(11 * H, 102); // the second trade is open, long from 100, marked at 102
  assert.equal(mid.closed, 1);
  assert.equal(mid.net, 3);
  assert.equal(mid.open.opened_ms, 10 * H);
  assert.equal(mid.unrealized, 2 - 0.1);
  assert.equal(mid.exposure, (2 * H + H) / (11 * H));
  const after = ledger.at(40 * H);
  assert.equal(after.closed, 3);
  assert.equal(after.wins, 2);
  assert.equal(after.worst, 2); // 103 at the peak, then 101
  assert.equal(after.open, null);
  const recent = ledger.recent(25 * H, 3);
  assert.deepEqual(recent.map((e) => [e.t, e.kind]), [[20 * H, "entry"], [12 * H, "loss"], [10 * H, "entry"]]);
});

test("a saved curve is read up to the clock with its worst fall", () => {
  const curve = [[0, "100"], [H, "110"], [2 * H, "99"], [3 * H, "120"], [4 * H, "90"]];
  const up = m.curveUpTo(curve, 3 * H);
  assert.equal(up.points.length, 4);
  assert.equal(up.worst, 11);
  assert.equal(up.worstPct, 11 / 110);
});

test("the recorder says what the rules made of a decision", () => {
  assert.equal(m.verdict({ action: "entered", side: "long" }).tone, "go");
  assert.match(m.verdict({ action: "COOLDOWN", side: "short" }).text, /resting after a loss/);
  assert.match(m.verdict({ action: "held", position: "long" }).text, /only the exit rule/);
  const waiting = m.verdict({ action: "waited", checks: [["trend", true, "up"], ["higher_timeframe", false, "down"]] });
  assert.equal(waiting.text, "Waiting: 4-hour trend agrees did not pass.");
  assert.equal(m.checkValue("event_risk", null), "no past record");
  assert.equal(m.marketRows({ features: { atr_1h_pct: 0.5 }, funding_bps: null }).find(([k]) => k === "Hourly range (ATR)")[1], "0.50%");
});

const GRID = { stop_atr: [1.5, 2.0], take_profit_atr: [2.0, 3.0], interval_s: [900, 3600] };
const CANDIDATES = [];
for (const stop of GRID.stop_atr) for (const take of GRID.take_profit_atr) for (const interval of GRID.interval_s)
  CANDIDATES.push({ params: { stop_atr: stop, take_profit_atr: take, interval_s: interval }, total: stop * 10 - take - interval / 900, index: CANDIDATES.length });

test("a sweep is laid out as maps, rows and columns, with neighbours one step away", () => {
  const axes = m.chooseAxes(Object.keys(GRID));
  assert.deepEqual(axes, { columns: "take_profit_atr", rows: "stop_atr", maps: "interval_s" });
  const maps = m.heatMaps(GRID, CANDIDATES, axes, {});
  assert.equal(maps.length, 2);
  assert.equal(maps[1].value, 3600);
  assert.deepEqual(maps[1].rows[0].cells[1].candidate.params, { stop_atr: 1.5, take_profit_atr: 3.0, interval_s: 3600 });
  // Two settings across and down, the third held.
  const held = m.heatMaps(GRID, CANDIDATES, { columns: "take_profit_atr", rows: "stop_atr", maps: null }, { interval_s: 900 });
  assert.equal(held.length, 1);
  assert.ok(held[0].rows.flatMap((r) => r.cells).every((c) => c.candidate.params.interval_s === 900));
  const near = m.neighbours(GRID, CANDIDATES, { stop_atr: 2.0, take_profit_atr: 2.0, interval_s: 900 });
  assert.deepEqual(near.map((n) => [n.key, n.value]), [["stop_atr", 1.5], ["take_profit_atr", 3.0], ["interval_s", 3600]]);
  assert.equal(m.heatStep(5, 10), 2);
  assert.equal(m.heatStep(-10, 10), -4);
  assert.equal(m.totalOver([[1, 2], [3, 4], [5, 6]], 1, 2), 10);
  assert.ok(m.isBase({ stop_atr: 2, take_profit_atr: "3" }, { stop_atr: 2.0, take_profit_atr: 3 }));
});

test("a form becomes a spec: only settings with two or more values are a grid", () => {
  const form = {
    kind: "robustness", preset: "trend", tuning: { stop_atr: 2 }, market: "testnet", costs: "measured", name: "",
    period: { kind: "range", from: "2024-01-01", to: "" }, restart: "month", trainMonths: 6, seeds: 20,
    grid: { stop_atr: [1.5, 2], take_profit_atr: [3], interval_s: [] },
  };
  const spec = m.buildSpec(form);
  assert.deepEqual(spec.grid, { stop_atr: [1.5, 2] });
  assert.equal(spec.from, "2024-01-01");
  assert.ok(!("to" in spec));
  assert.equal(spec.seeds, 20);
  assert.ok(!("trail_r" in spec));
  assert.equal(m.buildSpec({ ...form, trail: 1.5 }).trail_r, 1.5);
  const replay = m.buildSpec({ ...form, kind: "replay", period: { kind: "ms", start_ms: 1, end_ms: 2 }, restart: null });
  assert.ok(!("grid" in replay) && !("seeds" in replay));
  assert.equal(replay.start_ms, 1);
  assert.equal(replay.restart, null);
  assert.equal(m.gridSize({ a: [1, 2, 3], b: [1], c: [1, 2] }), 6);
});

test("the grid offers every menu, and on and off for a check that can be turned off", () => {
  const choices = m.gridChoices({
    direction: ["both", "long"], stop_atr: [1.5], take_profit_atr: [2], interval_s: [900], extend_target: true,
    checks: { fomc: { toggle: true, hours: [3, 6] }, stretched: { toggle: false, multiple: [4, 6] } }, risk: { leverage: ["1", "2"] },
  });
  assert.deepEqual(choices.map((c) => c.key), ["stop_atr", "take_profit_atr", "interval_s", "direction", "extend_target", "checks.fomc.on", "checks.fomc.hours", "checks.stretched.multiple", "risk.leverage"]);
  assert.equal(m.valueText("risk.per_trade", "0.005"), "0.5%");
  assert.equal(m.valueText("interval_s", 3600), "1 h");
});

test("the plan warns of checks a period cannot judge", () => {
  const year = 365 * m.DAY;
  assert.deepEqual(m.periodWarnings("replay", 0, 30 * m.DAY, null, 6), []);
  assert.equal(m.periodWarnings("robustness", 0, year * 2, "month", 6).length, 0);
  assert.equal(m.periodWarnings("robustness", 0, 90 * m.DAY, "month", 6).length, 2);
  assert.deepEqual(m.periodWarnings("sweep", 0, year, null, 6), []); // with no restart, the months are the trades closed in each
  assert.equal(m.periodWarnings("robustness", 0, 90 * m.DAY, null, 6).length, 2);
});

test("labels in words, and two runs' trades told apart", () => {
  assert.equal(m.runLabel('{"stop_atr": 1.5, "interval_s": 3600}'), "stop distance 1.5×, decision interval 1 h");
  assert.equal(m.runLabel("costs x2"), "costs x2");
  const a = m.prepareTrades([trade(H, 2 * H, 1), trade(3 * H, 4 * H, -1), trade(5 * H, 6 * H, 2)]);
  const b = m.prepareTrades([trade(H, 2 * H, 1), trade(3 * H, 5 * H, 0.5), trade(7 * H, 8 * H, 1)]);
  const diff = m.tradeDiff(a, b);
  assert.equal(diff.shared, 2);
  assert.equal(diff.changed.length, 1);
  assert.deepEqual(diff.onlyA.map((t) => t.opened_ms), [5 * H]);
  assert.deepEqual(diff.onlyB.map((t) => t.opened_ms), [7 * H]);
});

test("the replay reads a week at a time", () => {
  assert.deepEqual(m.chunkRange(0, 0, 10 * m.DAY), [0, 7 * m.DAY]);
  assert.deepEqual(m.chunkRange(1, 0, 10 * m.DAY), [7 * m.DAY, 10 * m.DAY]);
  assert.equal(m.chunkOf(8 * m.DAY, 0), 1);
  assert.equal(m.chunkOf(-5, 0), 0);
  assert.equal(m.lastAtOrBefore([{ t: 1 }, { t: 5 }, { t: 9 }], 5, "t"), 1);
  assert.equal(m.lastAtOrBefore([{ t: 1 }], 0, "t"), -1);
});

test("a research rule and Ether: in words, in a spec, and at a grid point", () => {
  const rule = { name: "breakout", entry_days: 20, exit_days: 10, direction: "long", stop_atr: 3 };
  assert.equal(m.subjectName("trend", rule, "ETH"), "20-day breakout, Ether");
  assert.equal(m.subjectName("steady", null, "BTC"), "Steady");
  assert.equal(m.ruleText(rule), "the 20-day breakout, out under 10 days, long only, stop 3×");
  const spec = { kind: "robustness", preset: "trend", rule, symbol: "ETH", tuning: { interval_s: 14400, risk: { per_trade: 0.01 } }, start_ms: 0, end_ms: 400 * m.DAY,
    restart: null, equity: "100", market: "testnet", costs: "measured" };
  const sentence = m.studySentence("Robustness", spec);
  assert.match(sentence, /20-day breakout.*research rule.*on Ether.*assumed costs/);
  assert.equal(m.specValue(spec, "rule.entry_days"), 20);
  assert.equal(m.specValue(spec, "risk.per_trade"), 0.01);
  const point = m.atPoint(spec, { "rule.entry_days": 55, "risk.per_trade": 0.02 });
  assert.equal(point.rule.entry_days, 55);
  assert.equal(point.tuning.risk.per_trade, 0.02);
  assert.equal(spec.rule.entry_days, 20); // the spec itself is left alone
  assert.equal(m.valueText("rule.exit_days", 10), "10 days");
  assert.equal(m.runLabel('{"rule.entry_days": 30, "rule.stop_atr": 2.0}'), "breakout over (days) 30 days, stop distance 2×");
  const built = m.buildSpec({ kind: "replay", preset: "trend", rule, symbol: "ETH", tuning: spec.tuning, market: "testnet", costs: "measured", name: "",
    period: { kind: "days", days: 30 }, restart: null, grid: {} });
  assert.equal(built.symbol, "ETH");
  assert.ok(!("funding" in built)); // Binance's funding is the default and is left out
  assert.equal(m.buildSpec({ ...built, kind: "replay", period: { kind: "days", days: 30 }, restart: null, grid: {}, funding: "injective", trainMonths: 6 }).funding, "injective");
  assert.match(m.studySentence("Replay", { ...spec, funding: "injective" }), /paying Injective's hourly funding\.$/);
  assert.deepEqual(built.rule, rule);
  assert.equal(m.buildSpec({ kind: "replay", preset: "trend", tuning: {}, market: "testnet", costs: "measured", name: "", period: { kind: "days", days: 30 }, restart: null, grid: {} }).symbol, "BTC");
});
