import assert from "node:assert/strict";
import test from "node:test";

import { encodeDraft, readDraft, forkChanges, ruleFields } from "../src/fork-model.js";
import { applyChoice } from "../src/tune.js";

// The menus the server sends for Trend (/onboard/config), cut to what the editor reads.
const spec = {
  options: {
    direction: ["both", "long", "short"],
    stop_atr: [1.5, 2, 3],
    take_profit_atr: [2, 3, 4],
    extend_target: true,
    checks: { higher_timeframe: { toggle: true }, fomc: { toggle: true, hours: [3, 6, 12, 24] }, funding: { toggle: true, bps: [2, 5, 10] } },
    interval_s: [900, 1800, 3600, 14400],
    risk: { per_trade: ["0.005", "0.01", "0.02"], leverage: ["1", "2", "3"], daily_loss: ["0.02", "0.03", "0.06"] },
  },
  defaults: {
    v: 1, direction: "both", stop_atr: 2, take_profit_atr: 3, extend_target: true,
    checks: { higher_timeframe: { on: true }, fomc: { on: true, hours: 6 }, funding: { on: false, bps: 5 } },
    interval_s: 900, risk: { per_trade: "0.02", leverage: "3", daily_loss: "0.06" },
  },
};

test("making one's own offers every rule and how often it checks, never a limit", () => {
  const ids = ruleFields(spec, spec.defaults).map((field) => field.id);
  assert.ok(ids.includes("direction") && ids.includes("stop_atr") && ids.includes("checks.fomc") && ids.includes("interval_s"));
  assert.ok(!ids.some((id) => id.startsWith("risk.")));
  assert.equal(ruleFields(spec, spec.defaults).find((field) => field.id === "interval_s").group, "timing");
});

test("what was changed from the one it came from, in the editor's words", () => {
  const base = applyChoice(spec, spec.defaults, "stop_atr", "1.5");
  assert.deepEqual(forkChanges(spec, base, base), []);
  const mine = applyChoice(spec, applyChoice(spec, base, "direction", "short"), "risk.per_trade", "0.005");
  // A limit is not a change to the strategy.
  assert.deepEqual(forkChanges(spec, base, mine), [
    { field: "direction", label: "Direction", from: "Long and short", to: "Short only", from_value: "both", to_value: "short" },
  ]);
});

import { keepHistory, switchedTuning } from "../src/fork-model.js";

test("another preset keeps direction, timing and the limits, and is that preset otherwise", () => {
  const mine = applyChoice(spec, applyChoice(spec, spec.defaults, "direction", "short"), "interval_s", "3600");
  const reversal = {
    ...spec,
    defaults: { ...spec.defaults, stop_atr: 3, take_profit_atr: 2, extend_target: false, checks: { ...spec.defaults.checks, fomc: { on: true, hours: 12 } } },
  };
  const out = switchedTuning(reversal, mine);
  assert.equal(out.direction, "short");
  assert.equal(out.interval_s, 3600);
  assert.deepEqual(out.risk, mine.risk);
  assert.equal(out.stop_atr, 3);
  assert.equal(out.checks.fomc.hours, 12);
});

test("the page sends back the last turns of the conversation, each cut short", () => {
  const turns = Array.from({ length: 11 }, (_, index) => ({ role: index % 2 ? "assistant" : "user", content: "x".repeat(1200), extra: 1 }));
  const kept = keepHistory(turns);
  assert.equal(kept.length, 8);
  assert.deepEqual(Object.keys(kept[0]), ["role", "content"]);
  assert.equal(kept[0].content.length, 1000);
  assert.equal(kept.at(-1).role, turns.at(-1).role);
});
test("a wallet handoff restores the menus without carrying the wallet's risk settings", () => {
  const mine = applyChoice(spec, applyChoice(spec, spec.defaults, "direction", "long"), "risk.per_trade", "0.005");
  const token = encodeDraft("trend", spec, mine);
  assert.match(token, /^[A-Za-z0-9_-]+$/);
  const restored = readDraft(token, [{ id: "trend", tuning: spec }]);
  assert.deepEqual(restored.tuning, { ...mine, risk: spec.defaults.risk });
  assert.equal(readDraft("invalid!", []), null);
  assert.equal(readDraft(token, []), null);
});
