// "How each check works" is built from the settings the wallet signs. These pin its order (the one
// the server's decision loop runs), who keeps each step, and that every number is the chosen one.
import assert from "node:assert/strict";
import { test } from "node:test";

import { WHO, flowSteps } from "../src/flow.js";

const PLAN = { decision_interval_s: 900, risk_per_trade: "0.03", daily_loss: "0.06", max_drawdown: "0.30", max_leverage: "2" };
const TREND = {
  defaults: {
    v: 1, direction: "both", stop_atr: 2, take_profit_atr: 3, extend_target: true,
    checks: { higher_timeframe: { on: true }, fomc: { on: true, hours: 6 }, funding: { on: false, bps: 5 } },
    interval_s: 900,
    risk: { per_trade: "0.01", leverage: "2", daily_loss: "0.03" },
  },
  options: { take_profit_atr: [2, 3, 4] },
};
const trend = { name: "Trend", summary: "Follows the hourly trend. About one trade a day." };
const clone = (value) => JSON.parse(JSON.stringify(value));

test("the steps run in the server's order, each with who keeps it", () => {
  const steps = flowSteps({ ticker: "BTC/USDC PERP", preset: trend, tuning: TREND.defaults, options: TREND.options, plan: PLAN });
  assert.deepEqual(steps.map((step) => step.who), ["server", "server", "ai", "server", "chain"]);
  assert.deepEqual(steps.map((step) => WHO[step.who]), ["Our server", "Our server", "AI", "Our server", "Injective"]);
  assert.equal(steps[0].title, "Every 15 minutes, it reads the market");
  assert.equal(steps[2].title, "The AI picks one of three");
  assert.equal(steps[4].title, "The order goes to Injective");
  steps.forEach((step) => assert.ok(step.lines.length > 0));
});

test("the rules step names the strategy, the direction and only the filters that are on", () => {
  const [, rules] = flowSteps({ ticker: "BTC/USDC PERP", preset: trend, tuning: TREND.defaults, plan: PLAN });
  assert.deepEqual(rules.lines, [
    "Trend: Follows the hourly trend. About one trade a day.",
    "Long or short, whichever way the rules point.",
    "Not against the 4-hour trend.",
    "Not within 6 hours of a Fed decision.",
    "These rules are code. The AI cannot change them.",
  ]);
  const tuned = clone(TREND.defaults);
  tuned.direction = "long";
  tuned.checks.funding = { on: true, bps: 10 };
  tuned.checks.fomc.on = false;
  const lines = flowSteps({ preset: trend, tuning: tuned, plan: PLAN })[1].lines;
  assert.ok(lines.includes("Long trades only."));
  assert.ok(lines.includes("Not when funding fees are above 0.1%."));
  assert.ok(!lines.some((line) => line.includes("Fed")));
});

test("a reversal's own conditions read as conditions", () => {
  const tuning = {
    direction: "both", stop_atr: 2, take_profit_atr: 2, interval_s: 3600,
    checks: { stretched: { multiple: 6 }, volatility: { above: 1.2 }, fomc: { on: false, hours: 6 }, funding: { on: true, bps: 5 } },
    risk: { per_trade: "0.02", leverage: "1", daily_loss: "0.04" },
  };
  const steps = flowSteps({ preset: { name: "Reversal", summary: "" }, tuning, plan: PLAN });
  assert.equal(steps[0].title, "Every hour, it reads the market");
  assert.deepEqual(steps[1].lines.slice(0, 5), [
    "Reversal's rules decide if a trade may open now, and which way.",
    "Long or short, whichever way the rules point.",
    "Only after a 24-hour move of at least 6× the hourly move.",
    "Only when volatility is above 1.2× normal.",
    "Not when funding fees are above 0.05%.",
  ]);
});

test("the limits are the chosen ones, in USDC once the balance is read", () => {
  const read = flowSteps({ preset: trend, tuning: TREND.defaults, plan: PLAN, balance: 150 })[3].lines;
  assert.equal(read[0], "Sizes the trade so its stop-loss loses at most 1% of the account (about 1.50 USDC).");
  assert.equal(read[1], "Keeps the position within 2× your balance.");
  assert.equal(read[2], "Opens nothing new once a day's losses reach 3% (about 4.50 USDC).");
  assert.ok(read.includes("If the account falls 30% from its high, it opens no more trades."));
  const unread = flowSteps({ preset: trend, tuning: TREND.defaults, plan: PLAN, balance: null })[3].lines;
  assert.equal(unread[0], "Sizes the trade so its stop-loss loses at most 1% of the account.");
});

test("the rest after a loss is said only where the server keeps one", () => {
  const rest = "After a loss it rests before the next trade.";
  const kept = flowSteps({ preset: trend, tuning: TREND.defaults, plan: { ...PLAN, cooldown_windows: 2 }, balance: 150 })[3].lines;
  assert.ok(kept.includes(rest));
  const none = flowSteps({ preset: trend, tuning: TREND.defaults, plan: { ...PLAN, cooldown_windows: 0 }, balance: 150 })[3].lines;
  assert.ok(!none.includes(rest));
});

test("before a strategy is chosen, the server's plan stands in", () => {
  const steps = flowSteps({ ticker: "BTC/USDC PERP", plan: PLAN });
  assert.equal(steps[0].title, "Every 15 minutes, it reads the market");
  assert.equal(steps[1].lines[0], "The strategy you choose decides if a trade may open now, and which way.");
  assert.equal(steps[3].lines[0], "Sizes the trade so its stop-loss loses at most 3% of the account.");
  assert.equal(steps[4].lines[0], "With a stop-loss and a take-profit set by the strategy.");
});

test("the order step gives the exits, the longer target only when there is one, and the grant's reach", () => {
  const order = flowSteps({ ticker: "BTC/USDC PERP", preset: trend, tuning: TREND.defaults, options: TREND.options, plan: PLAN })[4].lines;
  assert.equal(order[0], "With a stop-loss 2× the hourly move away and a take-profit at 3×, or 4× when the 4-hour trend agrees.");
  assert.ok(order.includes("The stop-loss rests on Injective, so it works even if our server is down."));
  assert.ok(order.includes("Injective takes orders only for BTC/USDC PERP, in your one trading account. Nothing can withdraw your funds."));
  const furthest = { ...clone(TREND.defaults), take_profit_atr: 4 };
  assert.equal(flowSteps({ preset: trend, tuning: furthest, options: TREND.options, plan: PLAN })[4].lines[0], "With a stop-loss 2× the hourly move away and a take-profit at 4×.");
  const off = { ...clone(TREND.defaults), extend_target: false };
  assert.equal(flowSteps({ preset: trend, tuning: off, options: TREND.options, plan: PLAN })[4].lines[0], "With a stop-loss 2× the hourly move away and a take-profit at 3×.");
});
