import assert from "node:assert/strict";
import test from "node:test";

import { authorFromQuery, chipOf, idFromPath, resultLines, resultView, resultWhen, shortAddress, signedPercent, strategyFromQuery, treeOf, withOwnLimits } from "../src/strategy-model.js";

test("a page path names a strategy only by its 16-character id", () => {
  assert.equal(idFromPath("/strategies/0123456789abcdef"), "0123456789abcdef");
  assert.equal(idFromPath("/strategies/0123456789abcdef/"), "0123456789abcdef");
  assert.equal(idFromPath("/strategies"), null);
  assert.equal(idFromPath("/strategies/0123456789ABCDEF"), null);
  assert.equal(idFromPath("/strategies/0123456789abcdef/about.json"), null);
  assert.equal(idFromPath("/strategies/<script>"), null);
});

test("the query names a strategy to apply, or an author to list, or nothing", () => {
  assert.equal(strategyFromQuery("?strategy=0123456789abcdef"), "0123456789abcdef");
  assert.equal(strategyFromQuery("?strategy=x"), null);
  assert.equal(strategyFromQuery(""), null);
  const wallet = "0x" + "Ab".repeat(20);
  assert.equal(authorFromQuery(`?author=${wallet}`), wallet.toLowerCase());
  assert.equal(authorFromQuery("?author=0x12"), null);
});

test("applying keeps the rules exactly and the wallet's own limits", () => {
  const rules = { v: 1, direction: "short", stop_atr: 1.5, take_profit_atr: 3, checks: { fomc: { on: true, hours: 6 } }, interval_s: 900 };
  const own = { ...rules, direction: "both", risk: { per_trade: "0.005", leverage: "2", daily_loss: "0.02" } };
  const designed = { risk: { per_trade: "0.02", leverage: "3", daily_loss: "0.06" } };
  const applied = withOwnLimits(rules, own, designed);
  assert.deepEqual(applied, { ...rules, risk: own.risk });
  assert.notEqual(applied.checks, rules.checks); // a copy: editing it never changes the page's rules
  assert.deepEqual(withOwnLimits(rules, null, designed).risk, designed.risk);
  assert.deepEqual(withOwnLimits({ ...rules, risk: { per_trade: "0.03" } }, own, designed).risk, own.risk); // a page never sets limits
});

test("the tree hangs each strategy under the one it was made from, back to its preset", () => {
  const presets = [{ id: "steady", name: "Steady" }, { id: "trend", name: "Trend" }];
  const nodes = [
    { id: "b", preset: "trend", parent: "a", published_ms: 2 },
    { id: "a", preset: "trend", parent: null, published_ms: 1 },
    { id: "c", preset: "steady", parent: null, published_ms: 3 },
    { id: "d", preset: "trend", parent: "gone", published_ms: 4 }, // its parent was taken down
    { id: "e", preset: "trend", parent: "a", published_ms: 0 },
  ];
  const roots = treeOf(nodes, presets);
  assert.deepEqual(roots.map((root) => [root.id, root.kids.map((kid) => kid.id)]), [["steady", ["c"]], ["trend", ["a", "d"]]]);
  assert.deepEqual(roots[1].kids[0].kids.map((kid) => kid.id), ["e", "b"]); // oldest first
});

test("words for figures", () => {
  assert.equal(signedPercent(2.345), "+2.3%");
  assert.equal(signedPercent(-0.04), "0.0%");
  assert.equal(signedPercent(-1.25), "−1.3%");
  assert.equal(shortAddress("0x" + "a".repeat(40)), "0xaaaa…aaaa");
});

test("a change is a chip of a few words, from the editor's own values", () => {
  const chip = (field, from_value, to_value) => chipOf({ field, from_value, to_value, label: "L", to: "T" });
  assert.equal(chip("direction", "both", "short"), "Shorts only");
  assert.equal(chip("stop_atr", "2", "1.5"), "Stop 2x → 1.5x");
  assert.equal(chip("take_profit_atr", "3", "4"), "Target 3x → 4x");
  assert.equal(chip("extend_target", "on", "off"), "No longer target");
  assert.equal(chip("interval_s", "900", "3600"), "Checks every 15m → 1h");
  assert.equal(chip("checks.fomc", "6", "12"), "Fed pause 6h → 12h");
  assert.equal(chip("checks.fomc", "6", "off"), "No Fed pause");
  assert.equal(chip("checks.fomc", "off", "3"), "Fed pause 3h");
  assert.equal(chip("checks.funding", "off", "5"), "Funding filter 0.05%");
  assert.equal(chip("checks.funding", "5", "10"), "Funding filter 0.05% → 0.1%");
  assert.equal(chip("checks.higher_timeframe", "on", "off"), "No 4h trend check");
  assert.equal(chip("checks.stretched", "6", "8"), "24h move 6x → 8x");
  assert.equal(chip("checks.volatility", "1.2", "1.5"), "Volatility 1.2x → 1.5x");
  assert.equal(chip("something.new", "a", "b"), "L: T");
});

test("the result card says whether the change helped, against what, over which stretch", () => {
  const result = (mine, theirs, window = "since", trades = [3, 2]) => ({
    window, base_name: "Quick exit trend", base_path: "/strategies/0123456789abcdef",
    this: { net_pct: mine, hold_btc_pct: 3.2, trades: trades[0], max_drawdown_pct: 1.24 }, base: { net_pct: theirs, trades: trades[1], max_drawdown_pct: 0 },
  });
  const better = resultView(result(1.2, 0.4));
  assert.equal(better.say, "Since it was published, its change did better than Quick exit trend.");
  assert.deepEqual(better.rows.map((row) => [row.key, row.pct]), [["this", 1.2], ["base", 0.4], ["hold", 3.2]]);
  assert.deepEqual(better.rows.map((row) => row.detail), ["3 trades, fell at most 1.2%", "2 trades", null]);
  assert.equal(better.rows[1].path, "/strategies/0123456789abcdef");
  assert.equal(resultView(result(-1, 0.4, "recent")).say, "Over the last 30 days, its change did worse than Quick exit trend.");
  assert.equal(resultView(result(0.41, 0.4)).say, "Since it was published, its change made about no difference against Quick exit trend.");
  // Nothing traded on either side: no comparison is drawn from two flat lines.
  const quiet = resultView(result(0, 0, "since", [0, 0]));
  assert.equal(quiet.say, "Since it was published, neither has traded, so the change has not shown yet.");
  assert.deepEqual(quiet.rows.map((row) => row.detail), ["No trades", "No trades", null]);
  assert.equal(resultView(result(0.5, 0, "since", [1, 0])).rows[0].detail, "1 trade, fell at most 1.2%");
  assert.equal(resultView({ error: "BACKTEST_UNAVAILABLE" }).kind, "error");
  assert.equal(resultView(null).kind, "none");
});

test("the line under the card says which prices were replayed, and why when not since publishing", () => {
  const day = (ms) => `D${ms}`;
  const tail = ". Rules replayed on the same prices from 100 USDC each. Not real trades.";
  assert.equal(resultWhen({ window: "since", from_ms: 1, to_ms: 2 }, day), `Since it was published, D1 to D2${tail}`);
  assert.equal(resultWhen({ window: "since", capped: true, from_ms: 1, to_ms: 2 }, day), `Its last 90 days, D1 to D2${tail}`);
  assert.equal(resultWhen({ window: "recent", recent_because: "quiet", since_from_ms: 5, from_ms: 1, to_ms: 2 }, day), `Neither has traded since it was published on D5, so the last 30 days: D1 to D2${tail}`);
  assert.equal(resultWhen({ window: "recent", recent_because: "new", from_ms: 1, to_ms: 2 }, day), `It was published less than an hour ago, so the last 30 days: D1 to D2${tail}`);
});

test("the three lines share one scale", () => {
  const lines = { this: [[0, 100], [10, 110]], base: [[0, 100], [10, 90]], hold: [[0, 100], [10, 100]] };
  const points = resultLines(lines, 600, 120);
  const pairs = (text) => text.split(" ").map((pair) => pair.split(",").map(Number));
  assert.deepEqual(pairs(points.this)[1], [600, 6]); // the highest value at the top, inside the padding
  assert.deepEqual(pairs(points.base)[1], [600, 114]); // the lowest at the bottom
  assert.equal(pairs(points.hold)[0][1], 60); // 100 sits halfway between 90 and 110
  assert.deepEqual(resultLines({}), { this: "", base: "", hold: "" });
});
